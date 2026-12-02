"""Durable, bounded historical worker identity evidence; never reset authorization."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .configuration_history import STATE_FIELDS, database_path
from .constants import OVERRIDES_DIR_NAME
from .rollout_history import parse_timestamp

if TYPE_CHECKING:
    import sqlite3

    from .commands.monitor.cache import ShaInfoCache

IDENTITY_FIELDS = {
    "provisioner": "provisionerId",
    "worker_type": "workerType",
    "worker_group": "workerGroup",
    "worker_id": "workerId",
}
OVERRIDE_ACTIONS = {"host.set_override", "host.unset_override"}


def collected_identity(record: dict) -> dict | None:
    """Only successful, complete host collections qualify; never infer identity."""
    observed = record.get("observed") or {}
    raw = observed.get("tc_worker_identity")
    if not record.get("ok") or observed.get("tc_worker_identity_status") != "ok":
        return None
    if not isinstance(raw, dict):
        return None
    identity = {key: raw.get(field) for key, field in IDENTITY_FIELDS.items()}
    return identity if all(isinstance(v, str) and v.strip() for v in identity.values()) else None


def load_history(conn: sqlite3.Connection, *, hosts: list[str]) -> dict[str, dict]:
    if not hosts:
        return {}
    placeholders = ",".join("?" for _ in hosts)
    return {
        host: json.loads(data)
        for host, data in conn.execute(
            f"SELECT host,data FROM worker_identity_history WHERE host IN ({placeholders})",  # noqa: S608 - placeholders only
            hosts,
        )
    }


def _save(conn: sqlite3.Connection, *, host: str, state: dict) -> None:
    conn.execute(
        "INSERT INTO worker_identity_history VALUES (?,?) "
        "ON CONFLICT(host) DO UPDATE SET data=excluded.data",
        (host, json.dumps(state, sort_keys=True)),
    )


def _stamp(record: dict | None) -> datetime:
    return parse_timestamp((record or {}).get("ts")) or datetime.min.replace(tzinfo=UTC)


def _override(record: dict) -> tuple:
    observed = record.get("observed") or {}
    return observed.get("override_present"), observed.get("override_sha256")


def _boundary(state: dict) -> dict | None:
    return max((state.get("override_write"), state.get("override_change")), key=_stamp)


def _matches_target(record: dict, *, boundary: dict) -> bool:
    present, sha = _override(record)
    target_sha = boundary.get("override_sha256")
    if not isinstance(present, bool) or present is not boundary.get("override_present"):
        return False
    if present and (not isinstance(sha, str) or not sha):
        return False
    if not present and sha is not None:
        return False
    return (
        _stamp(record) > _stamp(boundary)
        and _stamp(record) >= _stamp({"ts": boundary.get("evidence_ts")})
        and (not target_sha or sha == target_sha)
    )


def _verification_snapshot(record: dict, *, identity: dict) -> dict:
    present, sha = _override(record)
    return {
        "identity": identity,
        "override_present": present,
        "override_sha256": sha,
        "role": record["observed"].get("role"),
    }


def _update_verification(
    state: dict, *, record: dict, sha_cache: ShaInfoCache, allow_proof: bool = True
) -> None:
    from .commands.monitor.json_output import build_configured_worker_type

    boundary = _boundary(state)
    if not boundary or not record.get("ok") or _stamp(record) <= _stamp(boundary):
        return
    proof = state.get("verified_override")
    if proof and proof["boundary"] != boundary:
        state.pop("verified_override")
        proof = None
    if proof and _stamp(record) < _stamp(proof):
        return
    observed = record.get("observed") or {}
    identity = collected_identity(record)
    snapshot = _verification_snapshot(record, identity=identity) if identity else None
    if proof and (
        not allow_proof
        or observed.get("tc_worker_identity_status") == "missing"
        or (snapshot is not None and snapshot != proof["configuration"])
    ):
        state.pop("verified_override")
    if not allow_proof or not identity or observed.get("puppet_success") is not True:
        return
    if not _matches_target(record, boundary=boundary):
        return
    context = build_configured_worker_type(
        record["host"], record=record, sha_cache=sha_cache, now=_stamp(record)
    )
    if _confirms_destination(context, identity=identity):
        state["verified_override"] = {
            "ts": record["ts"],
            "boundary": boundary,
            "configuration": snapshot,
        }


def _confirms_destination(context: dict, *, identity: dict) -> bool:
    return context["application_status"] == "applied" and _matches_destination(
        context, identity=identity
    )


def _matches_destination(context: dict, *, identity: dict) -> bool:
    return context["status"] == "resolved" and all(
        context[key] == identity[key] for key in ("provisioner", "worker_type")
    )


def _verification_cache(
    conn: sqlite3.Connection, *, overrides_dir: Path | None = None
) -> ShaInfoCache:
    from .commands.monitor.cache import ShaInfoCache

    directory = database_path(conn).parent
    return ShaInfoCache(overrides_dir or directory / OVERRIDES_DIR_NAME, directory / "vault_yamls")


def record_observation(
    conn: sqlite3.Connection, *, record: dict, overrides_dir: Path | None = None
) -> None:
    """Update before raw pruning, in the observation's existing transaction."""
    host = record["host"]
    if parse_timestamp(record.get("ts")) is None:
        return
    state = load_history(conn, hosts=[host]).get(host, {})
    before = json.dumps(state, sort_keys=True)
    if "." in host:
        short_state = load_history(conn, hosts=[host.split(".")[0]]).get(host.split(".")[0], {})
        if _stamp(short_state.get("override_write")) > _stamp(state.get("override_write")):
            state["override_write"] = short_state["override_write"]
    compact: dict[str, Any] = {
        "host": host,
        "ts": record["ts"],
        "ok": bool(record.get("ok")),
        "observed": {
            key: value
            for key, value in (record.get("observed") or {}).items()
            if key in STATE_FIELDS
        },
    }
    # Whitelist the four identity fields even for malformed/untrusted imported records.
    raw = compact["observed"].get("tc_worker_identity")
    if isinstance(raw, dict):
        compact["observed"]["tc_worker_identity"] = {
            key: raw.get(key) for key in IDENTITY_FIELDS.values()
        }
    previous = state.get("latest_success")
    if (
        previous
        and compact["ok"]
        and _stamp(compact) == _stamp(previous)
        and compact["observed"] != previous["observed"]
    ):
        state["observation_conflict"] = {"ts": compact["ts"]}
    if compact["ok"] and _stamp(compact) >= _stamp(previous):
        if previous and _override(previous) != _override(compact):
            # A remotely observed change is also a boundary, even without a local write.
            # Retain the previous audit time: this audit may itself prove convergence.
            change = {
                "ts": previous["ts"],
                "evidence_ts": compact["ts"],
                "source": "observed_override_change",
                "override_present": compact["observed"].get("override_present"),
                "override_sha256": compact["observed"].get("override_sha256"),
            }
            if _stamp(change) > _stamp(state.get("override_change")):
                state["override_change"] = change
        state["latest_success"] = compact
        if compact["observed"].get("tc_worker_identity_status") == "missing":
            state["missing_configuration"] = {"ts": compact["ts"]}
        if _boundary(state):
            cache = _verification_cache(conn, overrides_dir=overrides_dir)
            conflict = state.get("observation_conflict")
            if (
                previous
                and _stamp(previous) < _stamp(compact)
                and not state.get("verified_override")
            ):
                _update_verification(
                    state,
                    record=previous,
                    sha_cache=cache,
                    allow_proof=_stamp(previous) != _stamp(conflict),
                )
            _update_verification(
                state,
                record=compact,
                sha_cache=cache,
                allow_proof=_stamp(compact) != _stamp(conflict),
            )
    if collected_identity(compact) and _stamp(compact) >= _stamp(state.get("baseline")):
        state["baseline"] = compact
    if state and json.dumps(state, sort_keys=True) != before:
        _save(conn, host=host, state=state)


def record_write(conn: sqlite3.Connection, *, record: dict) -> None:
    """Retain the latest known override write even with no baseline or later audit."""
    if record.get("action") not in OVERRIDE_ACTIONS or parse_timestamp(record.get("ts")) is None:
        return
    observed = record.get("observed") or {}
    if record.get("ok") is True and (
        record.get("no_change") is True
        or observed.get("content_changed") is False
        or observed.get("removed") is False
    ):
        return
    host = record.get("host")
    if not isinstance(host, str):
        return
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    targets = [host]
    if "." not in host:
        targets += [
            row[0]
            for row in conn.execute(
                "SELECT host FROM worker_identity_history WHERE host LIKE ?", (host + ".%",)
            )
        ]
    for target in targets:
        state = load_history(conn, hosts=[target]).get(target, {})
        event = {
            "ts": record["ts"],
            "source": record["action"],
            "override_present": record["action"] == "host.set_override",
            "override_sha256": (record.get("parameters") or {}).get("sha256"),
        }
        previous = state.get("override_write")
        if _stamp(event) > _stamp(previous):
            state["override_write"] = event
            _save(conn, host=target, state=state)
        elif (
            previous
            and _stamp(event) == _stamp(previous)
            and event["source"] == previous.get("source")
        ):
            # Older summaries retained only source and timestamp. Recover fields
            # from the matching audit event without replacing known target evidence.
            recovered = {**event, **previous}
            if recovered != previous:
                state["override_write"] = recovered
                _save(conn, host=target, state=state)


def _retained_observations(conn: sqlite3.Connection) -> list[dict]:
    events = [json.loads(row[0]) for row in conn.execute("SELECT data FROM host_observations")]
    # Use real audit endpoints only. Invalidated spans cannot supply verification.
    for data, first_ts, last_ts in conn.execute(
        "SELECT s.data,p.first_ts,p.last_ts FROM configuration_states s "
        "JOIN configuration_spans p ON p.state_id=s.id WHERE p.invalidated=0"
    ):
        events.extend(
            {**json.loads(data), "ts": datetime.fromtimestamp(stamp, UTC).isoformat()}
            for stamp in {first_ts, last_ts}
        )
    return events


def _backfill_verification(
    conn: sqlite3.Connection, *, events: list[dict], overrides_dir: Path
) -> None:
    cache = _verification_cache(conn, overrides_dir=overrides_dir)
    candidates: dict[str, dict[datetime, list[dict]]] = {}
    for event in events:
        host = event.get("host")
        stamp = parse_timestamp(event.get("ts"))
        if isinstance(host, str) and stamp is not None and event.get("ok"):
            candidates.setdefault(host, {}).setdefault(stamp, []).append(event)
    for host, data in conn.execute("SELECT host,data FROM worker_identity_history").fetchall():
        state = json.loads(data)
        if not _boundary(state):
            continue
        latest = state.get("latest_success")
        if not latest:
            continue
        previous_proof = state.get("verified_override")
        by_stamp = candidates.get(host, {})
        by_stamp.setdefault(_stamp(latest), []).append(latest)
        for stamp, records in sorted(by_stamp.items()):
            if stamp > _stamp(latest):
                break
            # Compact and raw records may carry different unrelated metadata.
            fields = (
                "role",
                "override_present",
                "override_sha256",
                "puppet_success",
                "puppet_override_sha_applied",
                "tc_worker_identity_status",
            )
            observed = records[0].get("observed") or {}
            conflict = stamp == _stamp(state.get("observation_conflict")) or any(
                collected_identity(record) != collected_identity(records[0])
                or any(
                    (record.get("observed") or {}).get(key, ...) != observed.get(key, ...)
                    for key in fields
                )
                for record in records[1:]
            )
            _update_verification(
                state, record=records[0], sha_cache=cache, allow_proof=not conflict
            )
        if state.get("verified_override") != previous_proof:
            _save(conn, host=host, state=state)


def initialize(conn: sqlite3.Connection, *, audit_log: Path) -> None:
    """Bootstrap once from recoverable evidence; replay writes idempotently thereafter."""
    from .audit import iter_audit_records

    created = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_identity_history'"
        ).fetchone()
        is None
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS worker_identity_history (host TEXT PRIMARY KEY, data TEXT NOT NULL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS worker_identity_history_meta (key TEXT PRIMARY KEY)")
    # Acquire a writer lock before reading/updating summaries.
    migrate_verification = conn.execute(
        "INSERT OR IGNORE INTO worker_identity_history_meta VALUES ('override_verification_v1')"
    ).rowcount
    events = [
        event
        for event in iter_audit_records(audit_log)
        if isinstance(event, dict)
        and (
            event.get("action") in OVERRIDE_ACTIONS
            or ((created or migrate_verification) and event.get("action") == "host.audit")
        )
    ]
    if created or migrate_verification:
        events.extend(_retained_observations(conn))
    overrides_dir = audit_log.parent / OVERRIDES_DIR_NAME
    events.sort(key=_stamp)
    for event in events:
        if event.get("action") in OVERRIDE_ACTIONS:
            record_write(conn, record=event)
        elif created and isinstance(event.get("host"), str):
            record_observation(conn, record=event, overrides_dir=overrides_dir)
    if migrate_verification and not created:
        _backfill_verification(
            conn,
            events=[event for event in events if event.get("action") not in OVERRIDE_ACTIONS],
            overrides_dir=overrides_dir,
        )


def render_history(state: dict | None, *, sha_cache: ShaInfoCache, now: datetime) -> dict[str, Any]:
    """Qualify retained source evidence using available metadata, without updating age."""
    from .commands.monitor.json_output import _freshness, build_configured_worker_type

    state = state or {}
    baseline = state.get("baseline")
    identity = collected_identity(baseline or {})
    latest = state.get("latest_success") or baseline
    failure_ts = None
    if latest and latest["observed"].get("puppet_success") is False:
        failure_ts = latest["ts"]
    result: dict[str, Any] = {
        **(identity or dict.fromkeys(IDENTITY_FIELDS)),
        "status": "present" if identity else "missing",
        "observation_ts": (baseline or {}).get("ts"),
        "freshness": _freshness((baseline or {}).get("ts"), now=now),
        "collection_status": "ok" if identity else "not_collected",
        "source": "host_configuration" if identity else "unknown",
        "provenance": None,
        "override_verified_ts": None,
        "latest_puppet_failure_ts": failure_ts,
        "contradiction_status": "unknown",
        "reasons": [],
    }
    if not baseline or not identity or not latest:
        return result
    context = build_configured_worker_type(
        baseline["host"], record=baseline, sha_cache=sha_cache, now=now
    )
    # Exclude derived freshness from pinned provenance; time passing must not change its identity.
    context.pop("freshness", None)
    result["provenance"] = {
        "identity": identity,
        "observation_ts": baseline["ts"],
        "source": "host_configuration",
        "override_present": baseline["observed"].get("override_present"),
        "configured_worker_type": context,
    }
    reasons = []

    def reason(code: str, *, status: str, ts: str) -> None:
        reasons.append({"code": code, "status": status, "evidence_ts": ts})

    if not collected_identity(latest):
        missing = latest["observed"].get("tc_worker_identity_status") == "missing"
        reason(
            "worker_configuration_missing" if missing else "identity_collection_unusable",
            status="contradicted" if missing else "uncertain",
            ts=latest["ts"],
        )
    missing_configuration = state.get("missing_configuration")
    if missing_configuration and _stamp(missing_configuration) >= _stamp(baseline):
        if not any(r["code"] == "worker_configuration_missing" for r in reasons):
            reason(
                "worker_configuration_missing",
                status="contradicted",
                ts=missing_configuration["ts"],
            )
    conflict = state.get("observation_conflict")
    if conflict and _stamp(conflict) >= _stamp(baseline):
        reason("observation_conflict", status="uncertain", ts=conflict["ts"])
    current = build_configured_worker_type(
        latest["host"], record=latest, sha_cache=sha_cache, now=now
    )
    if current["status"] != "resolved":
        reason("configured_destination_unresolved", status="uncertain", ts=latest["ts"])
    current_identity = collected_identity(latest)
    if (
        current_identity
        and current["status"] == "resolved"
        and not _matches_destination(current, identity=current_identity)
    ):
        reason("configured_destination_mismatch", status="contradicted", ts=latest["ts"])
    boundary = _boundary(state)
    proof = state.get("verified_override")
    if proof and proof["boundary"] == boundary:
        result["override_verified_ts"] = proof["ts"]
    retained_verification = (
        proof
        and proof["boundary"] == boundary
        and failure_ts
        and current_identity
        and current_identity == identity
        and _matches_destination(current, identity=current_identity)
        and _stamp(latest) > _stamp(proof)
        and _stamp(proof) > max(_stamp(missing_configuration), _stamp(conflict))
        and _verification_snapshot(latest, identity=current_identity) == proof["configuration"]
        and "puppet_override_sha_applied" in latest["observed"]
        and latest["observed"]["puppet_override_sha_applied"]
        == proof["configuration"]["override_sha256"]
    )
    if current["application_status"] != "applied" and not retained_verification:
        reason("override_application_unconfirmed", status="uncertain", ts=latest["ts"])
    clears = retained_verification or (
        boundary
        and _matches_target(baseline, boundary=boundary)
        and _confirms_destination(context, identity=identity)
    )
    if boundary and not clears:
        reason(
            "override_change_unverified",
            status="contradicted",
            ts=boundary.get("evidence_ts", boundary["ts"]),
        )
    result["reasons"] = reasons
    result["contradiction_status"] = (
        "contradicted"
        if any(r["status"] == "contradicted" for r in reasons)
        else "uncertain"
        if reasons
        else "none_known"
    )
    return result
