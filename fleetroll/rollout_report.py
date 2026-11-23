"""Report master and override health within a host population.

Runs once. Uses recorded host configuration and fetches recent Taskcluster jobs
live. Refresh host observations with `fr gather all` before running. Host
observations older than --max-observation-gap (default one hour) prevent worker
job queries; this command does not refresh host observations.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import textwrap
from collections import Counter, defaultdict
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

import click

from .audit import iter_audit_records
from .commands.fleet_status import build_report as build_fleet_status
from .configuration_history import read_evidence, state_payload
from .constants import DEFAULT_TC_PROVISIONER, OVERRIDES_DIR_NAME
from .db import get_db_path
from .queue_counts import collect_queue_counts, render_queue_counts
from .rollout_history import (
    WRITE_ACTIONS,
    Configuration,
    Interval,
    WorkerIdentity,
    build_history,
    classify_run,
    parse_timestamp,
    verified_configuration,
    verified_puppet_configuration,
    worker_identity,
)
from .task_name_cache import enrich_task_names
from .taskcluster import create_tc_clients, load_tc_credentials
from .utils import default_audit_log_path, is_host_file, parse_host_list, parse_worker_type

OUTCOMES = ("completed", "failed", "exception", "running", "pending", "unknown")
RECENT_TASK_LIMIT = 20
SCHEMA_VERSION = 1


def iso(value: dt.datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def cohort_id(config: Configuration) -> str:
    return json.dumps(config.cohort, separators=(",", ":"))


def configuration_json(config: Configuration) -> dict[str, Any]:
    return {
        "id": cohort_id(config),
        "role": config.role,
        "repository": config.repository,
        "branch": config.branch,
        "override_sha256": config.override_sha,
        "git_sha": config.git_sha,
        "vault_sha256": config.vault_sha,
        "scope": list(config.scope),
        "kind": "override" if config.override_sha else "master",
    }


def load_evidence(
    db_path: Path,
    *,
    audit_log: Path,
    until: dt.datetime,
    observation_files: list[Path] | None = None,
    history_metadata: dict[str, Any] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], set[tuple[str, str]], list[str]]:
    """Read retained observations and audit events without initializing/writing the DB."""
    records: dict[str, list[dict[str, Any]]] = defaultdict(list)
    warnings: list[str] = []
    # URI mode=ro also prevents accidentally creating a database for a typo.
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        for (data,) in conn.execute("SELECT data FROM host_observations"):
            record = {
                key: value for key, value in json.loads(data).items() if not key.startswith("_")
            }
            stamp = parse_timestamp(record.get("ts"))
            if stamp and stamp <= until:
                records[record["host"]].append(record)
        refs = {
            (f"{owner}/{repo}", sha)
            for owner, repo, sha, stamp in conn.execute(
                "SELECT owner, repo, sha, ts FROM github_refs WHERE branch='master'"
            )
            if (parsed := parse_timestamp(stamp)) and parsed <= until
        }
        compact, metadata = read_evidence(conn, until=until)
        if history_metadata is not None:
            history_metadata.update(metadata)
        for record in compact:
            records[record["host"]].append(record)
        if metadata["available"]:
            warnings.append(
                f"Compact configuration history: {metadata['spans']} spans; "
                f"retention cutoff {metadata['cutoff']}. Unsupported continuity remains unknown."
            )
    finally:
        conn.close()
    for path in observation_files or []:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(snapshot, dict):
            if isinstance(snapshot.get("host"), str):
                snapshot = [snapshot]
            elif "results" in snapshot:
                snapshot = snapshot["results"]
            else:
                snapshot = list(snapshot.values())
        if not isinstance(snapshot, list):
            raise TypeError(f"{path}: expected gather host or host monitor observation JSON")
        for entry in snapshot:
            stamp = parse_timestamp(entry.get("ts")) if isinstance(entry, dict) else None
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("host"), str)
                or not isinstance(entry.get("observed"), dict)
                or stamp is None
            ):
                raise ValueError(f"{path}: invalid host observation record")
            if stamp <= until:
                records[entry["host"]].append(
                    {key: value for key, value in entry.items() if not key.startswith("_")}
                )
        warnings.append(f"Additional historical observations loaded from {path}.")
    aliases: dict[str, list[str]] = defaultdict(list)
    for host in records:
        aliases[host.split(".")[0]].append(host)
    if not audit_log.exists():
        warnings.append("Audit log unavailable; configuration history may have additional gaps.")
    for record in iter_audit_records(audit_log):
        if not isinstance(record, dict):
            continue
        if record.get("action") not in {"host.audit", *WRITE_ACTIONS}:
            continue
        host, stamp = record.get("host"), parse_timestamp(record.get("ts"))
        if not isinstance(host, str) or stamp is None or stamp > until:
            continue
        targets = [host] if host in records else aliases.get(host, [])
        for target in targets:
            records[target].append(
                {
                    **{key: value for key, value in record.items() if not key.startswith("_")},
                    "host": target,
                }
            )
    # Audit and DB copies of the same observation are common.
    for host, entries in records.items():
        entries = merge_compact_observations(
            entries, overrides_dir=audit_log.parent / OVERRIDES_DIR_NAME, master_refs=refs
        )
        unique = {json.dumps(entry, sort_keys=True): entry for entry in entries}
        records[host] = sorted(unique.values(), key=lambda entry: parse_timestamp(entry["ts"]))
    return dict(records), refs, warnings


def merge_compact_observations(entries, *, overrides_dir, master_refs):
    """Deduplicate matching raw/compact endpoints without hiding contradictions."""
    from .rollout_history import applied_time

    groups = defaultdict(list)
    events = []
    pinned = {
        json.dumps(state_payload(entry), sort_keys=True): entry["_configuration_proof"]
        for entry in entries
        if entry.get("_configuration_proof") and not entry.get("_compact_invalidated")
    }
    for entry in entries:
        if entry.get("action", "host.audit") != "host.audit":
            events.append(entry)
            continue
        state_key = json.dumps(state_payload(entry), sort_keys=True)
        if "_compact_unverified" not in entry and state_key in pinned:
            # This adds descriptor proof, never observation continuity. Recent
            # raw anchors remain useful when override caches/master refs expire.
            entry = {**entry, "_configuration_proof": pinned[state_key]}
        key = (
            parse_timestamp(entry["ts"]),
            state_key,
            applied_time(entry.get("observed") or {}),
        )
        groups[key].append(entry)
    for copies in groups.values():
        compact = [item for item in copies if "_compact_unverified" in item]
        raw = [item for item in copies if "_compact_unverified" not in item]
        if not compact:
            events.extend(raw)
            continue
        retained = compact[-1]
        if raw:
            if retained.get("_compact_invalidated"):
                events.extend([*raw, retained])
                continue
            if (
                not retained.get("_configuration_proof")
                and verified_puppet_configuration(
                    raw[-1], overrides_dir=overrides_dir, master_refs=master_refs
                )[0]
            ):
                events.extend(raw)
                continue
            retained = {
                **raw[-1],
                **{key: value for key, value in retained.items() if key.startswith("_")},
            }
        events.append(retained)
    return events


def history_gaps(intervals, *, since, until, task_intervals=None):
    gaps = []
    cursor = since
    bounds = [(interval.start, interval.end) for interval in intervals]
    for interval in task_intervals or []:
        start, end = parse_timestamp(interval["start"]), parse_timestamp(interval["end"])
        if start is not None and end is not None:
            bounds.append((start, end))
    for start, end in sorted(bounds):
        if end < since or start > until:
            continue
        if start > cursor:
            gaps.append({"start": iso(cursor), "end": iso(min(start, until))})
        cursor = max(cursor, end)
    if cursor < until:
        gaps.append({"start": iso(cursor), "end": iso(until)})
    return gaps


def latest_observation(records: list[dict[str, Any]]) -> dict[str, Any]:
    audits = [record for record in records if record.get("action", "host.audit") == "host.audit"]
    return audits[-1] if audits else {}


def last_known_role(records: list[dict[str, Any]]) -> str | None:
    return next(
        (
            role
            for record in reversed(records)
            if (role := (record.get("observed") or {}).get("role"))
        ),
        None,
    )


def select_hosts(
    records: dict[str, list[dict[str, Any]]],
    *,
    role: str | None,
    worker_type: str | None,
    provisioner: str,
    requested: list[str],
    overrides_dir: Path,
    worker_group: str,
) -> tuple[list[str], list[str]]:
    selected: set[str] = set()
    errors: list[str] = []
    if requested:
        for name in requested:
            matches = [
                host
                for host in records
                if host == name or ("." not in name and host.split(".")[0] == name)
            ]
            if len(matches) == 1:
                selected.add(matches[0])
            else:
                errors.append(f"{name}: host is unknown or short name is ambiguous")
    else:
        for host, entries in records.items():
            if role:
                if last_known_role(entries) == role:
                    selected.add(host)
                continue
            # Failed latest observations still belong in the requested population;
            # old identity is used only for selection, never for querying/attribution.
            for entry in reversed(entries):
                identity, _ = worker_identity(
                    entry, overrides_dir=overrides_dir, worker_group=worker_group
                )
                if identity:
                    if (identity.provisioner, identity.pool) == (provisioner, worker_type):
                        selected.add(host)
                    break
    return sorted(selected), errors


def fetch_task_run(
    clients: Any, ref: dict[str, Any], *, identity: WorkerIdentity
) -> dict[str, Any]:
    task_id = ref.get("taskId") if isinstance(ref, dict) else None
    run_id = ref.get("runId") if isinstance(ref, dict) else None
    job = {
        "task_id": task_id,
        "run_id": run_id,
        "outcome": "unknown",
        "started": None,
        "resolved": None,
        "reason_resolved": None,
        "name": None,
        "name_error": None,
        "query_error": None,
        "identity_evidence": None,
    }
    try:
        if not isinstance(task_id, str) or type(run_id) is not int:
            raise ValueError("invalid recent-task reference")
        status = clients.queue.status(task_id).get("status") or {}
        runs = [
            item
            for item in status.get("runs", [])
            if (type(item.get("runId")) is int and item["runId"] == run_id)
        ]
        if len(runs) != 1:
            raise ValueError("task run missing or ambiguous in Queue status")
        run = runs[0]
        if (
            status.get("provisionerId") != identity.provisioner
            or status.get("workerType") != identity.pool
            or run.get("workerGroup") != identity.worker_group
            or run.get("workerId") != identity.worker_id
        ):
            raise ValueError("Queue task run does not match the queried worker identity")
        outcome = run.get("state", "unknown")
        job.update(
            started=run.get("started"),
            resolved=run.get("resolved"),
            reason_resolved=run.get("reasonResolved"),
            outcome=outcome if outcome in OUTCOMES else "unknown",
            identity_evidence={
                "source": "queue.status",
                "task_id": task_id,
                "run_id": run_id,
                "identity": {
                    "provisionerId": status["provisionerId"],
                    "workerType": status["workerType"],
                    "workerGroup": run["workerGroup"],
                    "workerId": run["workerId"],
                },
            },
        )
    except Exception as exc:
        job["query_error"] = str(exc)
    return job


def attribute_job(
    job: dict[str, Any],
    *,
    intervals: list[Interval],
    identity: WorkerIdentity,
    since: dt.datetime,
    until: dt.datetime,
    task_intervals: list[Interval] | None = None,
) -> dict[str, Any]:
    started, resolved = parse_timestamp(job.get("started")), parse_timestamp(job.get("resolved"))
    end = resolved or (until if job["outcome"] in {"running", "pending"} else None)
    result = {
        **job,
        "configuration": None,
        "exclusion_reason": None,
        "in_window": True,
        "attribution_evidence": None,
    }
    if started and (started < since or started > until or (end and end > until)):
        result.update(in_window=False, exclusion_reason="outside report window")
        return result
    if job.get("query_error"):
        result["exclusion_reason"] = "task query/identity unresolved"
        return result
    config, reason = classify_run(intervals, started=started, ended=end)
    if config and config.identity != identity:
        config, reason = None, "historical worker identity differs from queried identity"
    if config is not None:
        result["attribution_evidence"] = {"method": "host_configuration_history"}
    expected_evidence = {
        "source": "queue.status",
        "task_id": job.get("task_id"),
        "run_id": job.get("run_id"),
        "identity": {
            "provisionerId": identity.provisioner,
            "workerType": identity.pool,
            "workerGroup": identity.worker_group,
            "workerId": identity.worker_id,
        },
    }
    if (
        config is None
        and task_intervals
        and not identity.legacy
        and job.get("identity_evidence") == expected_evidence
    ):
        config, partial_reason = classify_run(task_intervals, started=started, ended=end)
        if config is not None and started is not None and end is not None:
            interval = next(
                item
                for item in task_intervals
                if (
                    item.configuration == config
                    and started is not None
                    and end is not None
                    and item.start <= started <= end <= item.end
                )
            )
            # Identity proof belongs to this exact Queue run, not the surrounding
            # Puppet-only interval. Expose only the run's own supported range.
            result["attribution_evidence"] = {
                "method": "queue_run_identity_and_puppet_history",
                "identity": job["identity_evidence"],
                "puppet_interval": {"start": iso(interval.start), "end": iso(interval.end)},
                "interval": {
                    "start": iso(started),
                    "end": iso(end),
                    "source": interval.source,
                    "identity_source": "queue.status",
                    "max_observation_gap_s": interval.max_gap_s,
                    "retention_cutoff": iso(interval.retention_cutoff)
                    if interval.retention_cutoff
                    else None,
                },
            }
            reason = None
        elif partial_reason:
            reason = partial_reason
    result["configuration"] = configuration_json(config) if config else None
    result["exclusion_reason"] = reason
    return result


def observation_status(record, *, until, max_gap, historical_cutoffs):
    """Describe retained evidence age without treating compaction as an outage."""
    stamp = parse_timestamp(record.get("ts"))
    if stamp is None:
        return "missing"
    if not record.get("ok"):
        return "failed"
    if until - stamp <= max_gap:
        return "fresh"
    if historical_cutoffs:
        return "historical_detail_unavailable"
    return "stale"


def collect_host(
    host: str,
    *,
    records: list[dict[str, Any]],
    master_refs: set[tuple[str, str]],
    overrides_dir: Path,
    since: dt.datetime,
    until: dt.datetime,
    max_gap: dt.timedelta,
    worker_group: str,
    clients: Any,
    historical_cutoffs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    latest = latest_observation(records)
    stamp = parse_timestamp(latest.get("ts"))
    historical_cutoffs = historical_cutoffs or []
    status = observation_status(
        latest, until=until, max_gap=max_gap, historical_cutoffs=historical_cutoffs
    )
    stale_reason = "latest host observation is stale or missing"
    if status == "historical_detail_unavailable" and stamp is not None:
        span = historical_cutoffs[-1]
        span_status = (
            "invalidated"
            if span["invalidated"]
            else "verified"
            if span["verified"]
            else "unverified"
        )
        stale_reason = (
            "historical observation detail unavailable after compaction: "
            f"cutoff {iso(until)}, retained observation {iso(stamp)}, "
            f"span {span['span_start']} to {span['span_end']} "
            f"({span_status}; maximum polling gap {span['max_observation_gap_s']:g}s, "
            f"requested bound {max_gap.total_seconds():g}s). "
            "This does not establish a collection outage. Supply saved observations "
            "with --observations-file or run a current-window report; gathering again "
            "cannot restore past observation timestamps."
        )
    intervals = build_history(
        records,
        overrides_dir=overrides_dir,
        master_refs=master_refs,
        max_gap=max_gap,
        worker_group=worker_group,
    )
    current, reason = verified_configuration(
        latest, overrides_dir=overrides_dir, master_refs=master_refs, worker_group=worker_group
    )
    if stamp is None or until - stamp > max_gap:
        current, reason = None, stale_reason
    # A write event after the latest observation invalidates its current state.
    if any(
        entry.get("action") in WRITE_ACTIONS
        and (event_time := parse_timestamp(entry.get("ts")))
        and (stamp is None or event_time > stamp)
        for entry in records
    ):
        current, reason = None, "configuration write after latest observation; gather host required"
    if current and not any(
        item.end == stamp and item.configuration == current for item in intervals
    ):
        current, reason = (
            None,
            "latest observation has conflicting or unverified transition evidence",
        )
    result: dict[str, Any] = {
        "host": host,
        "recorded_host": host,
        "role": last_known_role(records),
        "observation_ts": latest.get("ts"),
        "observation_age_s": (until - stamp).total_seconds() if stamp else None,
        "observation_status": status,
        "configuration": configuration_json(current) if current else None,
        "configuration_reason": reason,
        "intervals": [
            {
                "start": iso(item.start),
                "end": iso(item.end),
                "configuration": configuration_json(item.configuration),
                "source": item.source,
                "max_observation_gap_s": item.max_gap_s,
                "retention_cutoff": iso(item.retention_cutoff) if item.retention_cutoff else None,
            }
            for item in intervals
            if item.end >= since and item.start <= until
        ],
        "history_window": 0,
        "history_may_be_truncated": False,
        "query_ok": False,
        "query_identity_evidence": None,
        "jobs": [],
        "error": None,
        "warnings": [],
        "configuration_evidence": [
            {
                "observation_ts": entry["ts"],
                "provenance": (entry.get("_configuration_proof") or {}).get("provenance"),
                "unknown_reason": entry.get("_compact_reason"),
                "proof_version": (entry.get("_configuration_proof") or {}).get("version"),
                "worker_identity_reason": (entry.get("_configuration_proof") or {}).get(
                    "identity_reason"
                ),
            }
            for entry in records
            if "_compact_unverified" in entry
        ],
        "configuration_gaps": history_gaps(intervals, since=since, until=until),
        "historical_cutoffs": historical_cutoffs,
        "max_observation_gap_s": max_gap.total_seconds(),
    }
    identity, identity_reason = worker_identity(
        latest, overrides_dir=overrides_dir, worker_group=worker_group
    )
    if identity is None or stamp is None or until - stamp > max_gap:
        result["error"] = identity_reason or stale_reason
        return result
    result["scope"] = [result["role"], identity.provisioner, identity.pool, identity.worker_group]
    result["query_identity_evidence"] = {
        "source": "legacy_role_override_mapping"
        if identity.legacy
        else "host_collected_configuration",
        "observation_ts": latest.get("ts"),
        "identity": {
            "provisionerId": identity.provisioner,
            "workerType": identity.pool,
            "workerGroup": identity.worker_group,
            "workerId": identity.worker_id,
        },
    }
    if identity.legacy:
        result["warnings"].append(
            "Legacy role/override worker identity fallback; refresh gather host."
        )
    try:
        worker = clients.worker_manager.getWorker(
            identity.provisioner, identity.pool, identity.worker_group, identity.worker_id
        )
        refs = worker.get("recentTasks") or []
        if not isinstance(refs, list):
            raise TypeError("worker recentTasks is not a list")
        # Deduplicate runs without dropping unresolved malformed references.
        unique = {json.dumps(ref, sort_keys=True): ref for ref in refs}
        refs = list(unique.values())[:RECENT_TASK_LIMIT]
        result["history_window"] = len(refs)
        result["history_may_be_truncated"] = len(refs) >= RECENT_TASK_LIMIT
        task_intervals = (
            build_history(
                records,
                overrides_dir=overrides_dir,
                master_refs=master_refs,
                max_gap=max_gap,
                worker_group=worker_group,
                task_identity=identity,
            )
            if refs
            else []
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            futures = [
                executor.submit(fetch_task_run, clients, ref, identity=identity) for ref in refs
            ]
            for future in concurrent.futures.as_completed(futures):
                job = attribute_job(
                    future.result(),
                    intervals=intervals,
                    identity=identity,
                    since=since,
                    until=until,
                    task_intervals=task_intervals,
                )
                evidence = job.get("attribution_evidence") or {}
                if evidence.get("method") == "queue_run_identity_and_puppet_history":
                    evidence["host_association"] = result["query_identity_evidence"]
                result["jobs"].append(job)
        result["jobs"].sort(key=lambda job: (job.get("started") or "", job.get("task_id") or ""))
        result["query_ok"] = True
        qualified = []
        for job in result["jobs"]:
            evidence = job.get("attribution_evidence") or {}
            if evidence.get("method") == "queue_run_identity_and_puppet_history":
                qualified.append({**evidence["interval"], "configuration": job["configuration"]})
        unique = {json.dumps(item, sort_keys=True): item for item in qualified}
        result["intervals"].extend(unique.values())
        result["intervals"].sort(key=lambda item: (item["start"], item["end"]))
        result["configuration_gaps"] = history_gaps(
            intervals, since=since, until=until, task_intervals=qualified
        )
        if qualified:
            result["warnings"].append(
                f"{len(qualified)} run(s) use Queue-verified identity with independent Puppet history; "
                "identity coverage is limited to those run windows."
            )
    except Exception as exc:
        result["error"] = str(exc)
    return result


def outcome_summary(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(job["outcome"] for job in jobs)
    finished = sum(counts[key] for key in ("completed", "failed", "exception"))
    return {
        "jobs": len(jobs),
        "outcomes": {key: counts[key] for key in OUTCOMES},
        "finished": finished,
        "rate_denominator": finished,
        "success_rate": counts["completed"] / finished if finished else None,
        "failure_rate": counts["failed"] / finished if finished else None,
        "exception_rate": counts["exception"] / finished if finished else None,
    }


def summarize_worker_progress(host, *, since, until, role, worker_type, provisioner):
    """Use Queue-verified runs for worker activity, independent of Puppet attribution."""
    if not host["query_ok"]:
        return None
    host_role, host_provisioner, host_pool, _ = host["scope"]
    if role and host_role != role:
        return None
    if worker_type and (host_provisioner, host_pool) != (provisioner, worker_type):
        return None

    latest_claim = last_completion = None
    expired = None
    omitted = host.get("out_of_scope_history", {}).get("jobs", [])
    for in_scope, jobs in ((True, host["jobs"]), (False, omitted)):
        for job in jobs:
            if not job["identity_evidence"]:
                continue
            started = parse_timestamp(job["started"])
            resolved = parse_timestamp(job["resolved"])
            if started and started <= until and (latest_claim is None or started > latest_claim):
                latest_claim = started
            if not resolved or resolved > until:
                continue
            if job["outcome"] == "completed" and (
                last_completion is None or resolved > last_completion
            ):
                last_completion = resolved
            if (
                in_scope
                and job["outcome"] == "exception"
                and job["reason_resolved"] == "claim-expired"
                and since <= resolved
                and started
                and started <= resolved
                and (expired is None or (started, resolved) > expired[:2])
            ):
                expired = (started, resolved, job["task_id"], job["run_id"])

    last_activity = max(filter(None, (latest_claim, last_completion)), default=None)
    return {
        "worker_pool": f"{host_provisioner}/{host_pool}",
        "last_task_start": iso(latest_claim) if latest_claim else None,
        "last_successful_completion": iso(last_completion) if last_completion else None,
        "activity_age_s": (until - last_activity).total_seconds() if last_activity else None,
        "suspected_stall": {
            "task_id": expired[2],
            "run_id": expired[3],
            "resolved": iso(expired[1]),
        }
        if expired is not None and expired[0] == latest_claim
        else None,
    }


def scope_host_history(
    host: dict[str, Any],
    *,
    role: str | None = None,
    worker_type: str | None = None,
    provisioner: str | None = None,
) -> dict[str, Any]:
    """Partition verified evidence without guessing the scope of unknown jobs.

    Attribution has already checked the full timeline, so filtering cannot bridge
    transitions or turn an unknown run into verified work.
    """
    if not role and not worker_type:
        return host

    def matches(config: dict[str, Any]) -> bool:
        if role:
            return config["role"] == role
        return config["scope"][1:3] == [provisioner, worker_type]

    omitted: dict[str, Any] = {"intervals": [], "jobs": [], "configuration": None}
    result: dict[str, Any] = {**host, "intervals": [], "jobs": [], "out_of_scope_history": omitted}
    for interval in host["intervals"]:
        target = result if matches(interval["configuration"]) else omitted
        target["intervals"].append(interval)
    for job in host["jobs"]:
        config = job["configuration"]
        target = result if config is None or matches(config) else omitted
        target["jobs"].append(job)
    if host["configuration"] and not matches(host["configuration"]):
        omitted["configuration"] = host["configuration"]
        result["configuration"] = None
        result["configuration_reason"] = "verified current configuration outside report selection"
    return result


def coverage(
    jobs: list[dict[str, Any]], *, out_of_scope_jobs: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    omitted = out_of_scope_jobs or []
    candidates = [job for job in jobs if job["in_window"]]
    classified = [job for job in candidates if job["configuration"] is not None]
    return {
        "fetched": len(jobs) + len(omitted),
        "in_window": len(candidates),
        "outside_window": sum(not job["in_window"] for job in [*jobs, *omitted]),
        "out_of_scope": sum(job["in_window"] for job in omitted),
        "classified": len(classified),
        "excluded": len(candidates) - len(classified),
        "unresolved": sum(bool(job.get("query_error")) for job in candidates),
        "fraction": len(classified) / len(candidates) if candidates else None,
        "exclusion_reasons": dict(
            Counter(job["exclusion_reason"] for job in candidates if not job["configuration"])
        ),
    }


def assess_cohort_health(cohort, *, min_finished: int) -> dict[str, Any]:
    """Describe this cohort's verified sample independently of controls or rollout direction."""
    outcomes = cohort["outcomes"]
    if outcomes["failed"] and outcomes["exception"]:
        status = "failures and exceptions observed"
    elif outcomes["failed"]:
        status = "failures observed"
    elif outcomes["exception"]:
        status = "exceptions observed"
    elif outcomes["unknown"]:
        status = "unknown outcomes"
    elif cohort["finished"] < min_finished:
        status = "insufficient sample"
    else:
        status = "healthy in verified sample"
    return {
        "status": status,
        "sample_status": "sufficient" if cohort["finished"] >= min_finished else "insufficient",
        "minimum_finished": min_finished,
        "basis": "verified tasks in report window",
        "warnings": ["Sample spans multiple applied revisions."]
        if len(cohort["applied_revisions"]) > 1
        else [],
    }


def summarize(hosts: list[dict[str, Any]], *, min_finished: int = 20) -> dict[str, Any]:
    groups: dict[str, dict[str, Any]] = {}
    patterns: dict[tuple[tuple[str, ...], str], dict[str, Any]] = {}
    for host in hosts:
        configs = [item["configuration"] for item in host["intervals"]]
        if host["configuration"]:
            configs.append(host["configuration"])
        for config in configs:
            groups.setdefault(
                config["id"],
                {
                    "configuration": config,
                    "current_hosts": set(),
                    "contributing_hosts": set(),
                    "jobs": [],
                    "revisions": Counter(),
                },
            )
        if host["configuration"]:
            groups[host["configuration"]["id"]]["current_hosts"].add(host["host"])
        for job in host["jobs"]:
            config = job["configuration"]
            if not config or not job["in_window"]:
                continue
            group = groups[config["id"]]
            group["jobs"].append(job)
            group["contributing_hosts"].add(host["host"])
            group["revisions"][config["git_sha"]] += 1
            if job["outcome"] in {"failed", "exception", "unknown"}:
                name = job["name"] or str(job["task_id"])
                pattern = patterns.setdefault(
                    (tuple(config["scope"]), name),
                    {
                        "name": name,
                        "scope": config["scope"],
                        "cohorts": Counter(),
                        "hosts": set(),
                        "example_task": job["task_id"],
                    },
                )
                pattern["cohorts"][config["id"]] += 1
                pattern["hosts"].add(host["host"])
    cohorts = [
        {
            "configuration": group["configuration"],
            "current_hosts": sorted(group["current_hosts"]),
            "contributing_hosts": sorted(group["contributing_hosts"]),
            "applied_revisions": dict(group["revisions"]),
            **outcome_summary(group["jobs"]),
        }
        for _, group in sorted(groups.items())
    ]
    for cohort in cohorts:
        cohort["health"] = assess_cohort_health(cohort, min_finished=min_finished)
    for pattern in patterns.values():
        pattern["cohorts"] = dict(pattern["cohorts"])
        pattern["hosts"] = sorted(pattern["hosts"])
        pattern["seen_on_master"] = any(
            groups[key]["configuration"]["kind"] == "master" for key in pattern["cohorts"]
        )
    jobs = [job for host in hosts for job in host["jobs"]]
    omitted_jobs = [
        job for host in hosts for job in host.get("out_of_scope_history", {}).get("jobs", [])
    ]
    return {
        "requested_hosts": len(hosts),
        "queried_hosts": sum(host["query_ok"] for host in hosts),
        "unverified_hosts": [host["host"] for host in hosts if not host["configuration"]],
        "empty_task_hosts": [
            host["host"] for host in hosts if host["query_ok"] and not host["history_window"]
        ],
        "truncated_hosts": [host["host"] for host in hosts if host["history_may_be_truncated"]],
        "coverage": coverage(jobs, out_of_scope_jobs=omitted_jobs),
        "all_observed_outcomes": outcome_summary(
            [job for job in [*jobs, *omitted_jobs] if job["in_window"]]
        ),
        "out_of_scope_outcomes": outcome_summary([job for job in omitted_jobs if job["in_window"]]),
        "unattributed_outcomes": outcome_summary(
            [job for job in jobs if job["in_window"] and job["configuration"] is None]
        ),
        "cohorts": cohorts,
        "failure_patterns": list(patterns.values()),
    }


def comparison_jobs(hosts, *, config_id, start, end):
    return [
        job
        for host in hosts
        for job in host["jobs"]
        if job["configuration"]
        and job["configuration"]["id"] == config_id
        and (stamp := parse_timestamp(job["started"]))
        and start <= stamp <= end
        and (resolved := parse_timestamp(job["resolved"]))
        and resolved <= end
    ]


def cohort_candidates(hosts, *, config_id, start, end):
    """Keep unclassified runs on potentially contributing hosts in the denominator."""
    candidates = []
    for host in hosts:
        ids = {item["configuration"]["id"] for item in host["intervals"]}
        if host["configuration"]:
            ids.add(host["configuration"]["id"])
        if config_id not in ids:
            continue
        for job in host["jobs"]:
            if not job["in_window"]:
                continue
            config = job["configuration"]
            if config and config["id"] != config_id:
                continue
            stamp = parse_timestamp(job["started"])
            if stamp is None or start <= stamp <= end:
                candidates.append(job)
    return candidates


def assess_host_queries(queried: int, *, requested: int, minimum: float) -> dict[str, Any]:
    """Allow partial host evidence, while retaining an explicit population bound."""
    fraction = queried / requested if requested else None
    reasons, warnings = [], []
    if fraction is None or fraction < minimum:
        reasons.append(
            f"host query coverage {percentage(fraction)} below required {percentage(minimum)}"
        )
    if queried < requested:
        warnings.append(
            f"{requested - queried}/{requested} hosts not queried; their task counts are unknown"
        )
    return {
        "queried_hosts": queried,
        "requested_hosts": requested,
        "fraction": fraction,
        "minimum_fraction": minimum,
        "reasons": reasons,
        "warnings": warnings,
    }


def assess_attribution(fraction: float | None, *, threshold: float) -> dict[str, Any]:
    limited = fraction is None or fraction < threshold
    return {
        "status": "limited" if limited else "meets threshold",
        "fraction": fraction,
        "warning_threshold": threshold,
        "warnings": [
            f"configuration attribution coverage {percentage(fraction)} "
            f"below warning threshold {percentage(threshold)}"
        ]
        if limited
        else [],
    }


def observed_comparison_result(master, *, override, comparable: bool) -> str:
    """Describe the verified sample without claiming significance or rollout approval."""
    if not comparable:
        return "comparison unavailable"
    if override["failure_rate"] > master["failure_rate"]:
        return "higher override failure rate observed"
    if override["exception_rate"] > master["exception_rate"]:
        return "higher override exception rate observed"
    return "no regression observed in verified tasks"


def unattributed_failures(hosts, *, start, end):
    """Keep failed/exception runs fully inside the shared window visible as unknown evidence."""
    return [
        {"host": host["host"], **job}
        for host in hosts
        for job in host["jobs"]
        if job["in_window"]
        and job["configuration"] is None
        and job["outcome"] in {"failed", "exception"}
        and (started := parse_timestamp(job["started"])) is not None
        and (resolved := parse_timestamp(job["resolved"])) is not None
        and start <= started <= resolved <= end
    ]


def compare_cohorts(
    hosts, *, summary, since, until, min_finished, min_coverage, min_host_coverage=0.8
):
    comparisons = []
    by_scope = defaultdict(list)
    for group in summary["cohorts"]:
        by_scope[tuple(group["configuration"]["scope"])].append(group)
    for scope, groups in sorted(by_scope.items()):
        master = next(
            (group for group in groups if group["configuration"]["kind"] == "master"), None
        )
        overrides = [group for group in groups if group["configuration"]["kind"] == "override"]
        if master is None or not overrides:
            comparisons.append(
                {
                    "scope": list(scope),
                    "status": "unavailable",
                    "observed_result": "comparison unavailable",
                    "sample_status": "unavailable",
                    "reasons": ["master or override cohort absent"],
                    "window": None,
                }
            )
            continue
        for override in overrides:
            configs = [master["configuration"]["id"], override["configuration"]["id"]]
            ranges = [
                [
                    item
                    for host in hosts
                    for item in host["intervals"]
                    if item["configuration"]["id"] == config_id
                ]
                for config_id in configs
            ]
            if any(not items for items in ranges):
                comparisons.append(
                    {
                        "scope": list(scope),
                        "master": configs[0],
                        "override": configs[1],
                        "status": "unavailable",
                        "observed_result": "comparison unavailable",
                        "sample_status": "unavailable",
                        "reasons": ["no verified intervals in the requested window"],
                        "window": None,
                    }
                )
                continue
            start = max(
                since,
                *(
                    min(dt.datetime.fromisoformat(item["start"]) for item in items)
                    for items in ranges
                ),
            )
            end = min(
                until,
                *(
                    max(dt.datetime.fromisoformat(item["end"]) for item in items)
                    for items in ranges
                ),
            )
            reasons = []
            if start >= end:
                comparisons.append(
                    {
                        "scope": list(scope),
                        "master": configs[0],
                        "override": configs[1],
                        "status": "unavailable",
                        "observed_result": "comparison unavailable",
                        "sample_status": "unavailable",
                        "reasons": ["no overlapping verified time window"],
                        "window": None,
                    }
                )
                continue
            pair_jobs = [
                comparison_jobs(hosts, config_id=config_id, start=start, end=end)
                for config_id in configs
            ]
            stats = [outcome_summary(jobs) for jobs in pair_jobs]
            relevant = [
                host
                for host in hosts
                if host.get("scope") == list(scope)
                or (host["role"] == scope[0] and not host.get("scope"))
                or any(item["configuration"]["scope"] == list(scope) for item in host["intervals"])
            ]
            candidates = [
                job
                for host in relevant
                for job in host["jobs"]
                if job["in_window"]
                and ((stamp := parse_timestamp(job["started"])) is None or start <= stamp <= end)
            ]
            pair_coverage = coverage(candidates)
            side_coverage = [
                coverage(cohort_candidates(hosts, config_id=config_id, start=start, end=end))
                for config_id in configs
            ]
            attribution = assess_attribution(pair_coverage["fraction"], threshold=min_coverage)
            host_coverage = assess_host_queries(
                sum(host["query_ok"] for host in relevant),
                requested=len(relevant),
                minimum=min_host_coverage,
            )
            reasons.extend(host_coverage["reasons"])
            warnings = list(host_coverage["warnings"])
            unverified = sum(not host["configuration"] for host in relevant)
            if unverified:
                warnings.append(f"{unverified} current host configuration(s) unverified")
            for label, jobs, stat, evidence in zip(
                ("master", "override"), pair_jobs, stats, side_coverage, strict=True
            ):
                if stat["finished"] < min_finished:
                    reasons.append(f"{label}: fewer than {min_finished} finished tasks")
                if evidence["fraction"] is None or evidence["fraction"] < min_coverage:
                    attribution["status"] = "limited"
                    attribution["warnings"].append(
                        f"{label}: configuration attribution coverage "
                        f"{percentage(evidence['fraction'])} below warning threshold {percentage(min_coverage)}"
                    )
                if len({job["configuration"]["git_sha"] for job in jobs}) > 1:
                    reasons.append(f"{label}: multiple applied revisions in the comparison")
            warnings.extend(attribution["warnings"])
            excluded_failures = unattributed_failures(relevant, start=start, end=end)
            for outcome, label in (("failed", "failure"), ("exception", "exception")):
                count = sum(job["outcome"] == outcome for job in excluded_failures)
                if count:
                    warnings.append(
                        f"{count} unattributed {label}{'' if count == 1 else 's'} "
                        "inside the comparison window"
                    )
            if any(job.get("query_error") or job["outcome"] == "unknown" for job in candidates):
                reasons.append("unresolved task queries or outcomes")
            differences = {}
            for rate in ("success_rate", "failure_rate", "exception_rate"):
                left, right = stats[0][rate], stats[1][rate]
                differences[f"{rate}_difference_pp"] = (
                    (right - left) * 100 if left is not None and right is not None else None
                )
            comparisons.append(
                {
                    "scope": list(scope),
                    "master": configs[0],
                    "override": configs[1],
                    "window": {"since": iso(start), "until": iso(end)},
                    "master_results": stats[0],
                    "override_results": stats[1],
                    "coverage": pair_coverage,
                    "master_coverage": side_coverage[0],
                    "override_coverage": side_coverage[1],
                    "host_query_coverage": host_coverage,
                    "sample_status": "sufficient"
                    if all(stat["finished"] >= min_finished for stat in stats)
                    else "insufficient",
                    "minimum_finished": min_finished,
                    "observed_result": observed_comparison_result(
                        stats[0], override=stats[1], comparable=not reasons
                    ),
                    "attribution": attribution,
                    "unattributed_failures": excluded_failures,
                    "status": "insufficient evidence" if reasons else "comparable",
                    "reasons": reasons,
                    "warnings": warnings,
                    **differences,
                }
            )
    return comparisons


def evidence_status(summary, *, min_finished, min_coverage, min_host_coverage=0.8):
    host_coverage = assess_host_queries(
        summary["queried_hosts"],
        requested=summary["requested_hosts"],
        minimum=min_host_coverage,
    )
    reasons = list(host_coverage["reasons"])
    warnings = list(host_coverage["warnings"])
    if summary["unverified_hosts"]:
        warnings.append(
            f"{len(summary['unverified_hosts'])} current host configuration(s) unverified"
        )
    fraction = summary["coverage"]["fraction"]
    attribution = assess_attribution(fraction, threshold=min_coverage)
    warnings.extend(attribution["warnings"])
    small_sample = not summary["cohorts"] or any(
        group["finished"] < min_finished for group in summary["cohorts"]
    )
    if small_sample:
        reasons.append(f"fewer than {min_finished} finished tasks in at least one cohort")
    if summary["coverage"]["unresolved"]:
        reasons.append("unresolved task queries")
    return {
        "status": "insufficient evidence" if reasons else "sample available",
        "sample_status": "insufficient" if small_sample else "sufficient",
        "minimum_finished": min_finished,
        "attribution": attribution,
        "reasons": reasons,
        "warnings": warnings,
        "host_query_coverage": host_coverage,
    }


def percentage(value):
    return f"{value * 100:.1f}%" if value is not None else "—"


def report_color_enabled():
    return sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"


def compact_host_names(hosts):
    """Compress consecutive numeric hostnames without combining distinct domains."""
    groups = defaultdict(set)
    plain = set()
    for host in hosts:
        match = re.fullmatch(r"(.*?)(\d+)(\..*)?", host)
        if match:
            prefix, digits, suffix = match.groups()
            groups[(prefix, suffix or "", len(digits))].add(int(digits))
        else:
            plain.add(host)
    formatted = sorted(plain)
    for (prefix, suffix, width), numbers in sorted(groups.items()):
        runs = []
        for number in sorted(numbers):
            if runs and number == runs[-1][1] + 1:
                runs[-1][1] = number
            else:
                runs.append([number, number])
        parts = [
            f"{start:0{width}d}-{end:0{width}d}" if start != end else f"{start:0{width}d}"
            for start, end in runs
        ]
        formatted.append(f"{prefix}[{', '.join(parts)}]{suffix}")
    return ", ".join(formatted)


def print_issues(report, *, style, verbose=False):
    known_hosts = {host["host"] for host in report["hosts"]}
    recent_failed = {
        f"{host['host']}: {host['error']}"
        for host in report["hosts"]
        if host["error"] == "latest host observation failed"
        and host["observation_age_s"] is not None
        and 0 <= host["observation_age_s"] <= 300
    }
    groups = defaultdict(list)
    for level, messages in (("warning", report["warnings"]), ("error", report["errors"])):
        for message in messages:
            host, separator, reason = message.partition(": ")
            if message in recent_failed:
                level_for_message = "warning"
                reason += "; recent failure may be a reboot. Worker jobs were not queried; refresh gather host."
            else:
                level_for_message = level
            if separator and host in known_hosts:
                groups[(level_for_message, reason)].append(host)
            else:
                label = "⚠ WARNING" if level_for_message == "warning" else "✕ ERROR"
                print(
                    f"{style(label, fg='yellow' if level_for_message == 'warning' else 'red', bold=True)}: {message}"
                )
    for (level, reason), hosts in groups.items():
        label = "⚠ WARNING" if level == "warning" else "✕ ERROR"
        prefix = style(label, fg="yellow" if level == "warning" else "red", bold=True)
        if verbose:
            for host in hosts:
                print(f"{prefix}: {host}: {reason}")
        else:
            print(f"{prefix}: {len(hosts)} host(s): {reason}")
            print(
                textwrap.fill(
                    compact_host_names(hosts),
                    width=100,
                    initial_indent="  ",
                    subsequent_indent="  ",
                    break_long_words=False,
                    break_on_hyphens=False,
                )
            )


def print_observed_outcomes(summary):
    """Show all retrieved outcomes separately from configuration attribution."""
    observed = summary["all_observed_outcomes"]
    counts = observed["outcomes"]
    print(f"  All observed in-window runs: {observed['jobs']} (across configurations)")
    print(
        f"    Completed: {counts['completed']}  ·  Failed: {counts['failed']}  ·  "
        f"Exceptions: {counts['exception']}"
    )
    print(
        f"    Running: {counts['running']}  ·  Pending: {counts['pending']}  ·  "
        f"Unknown: {counts['unknown']}"
    )
    attributed = {
        outcome: sum(group["outcomes"][outcome] for group in summary["cohorts"])
        for outcome in OUTCOMES
    }
    print(f"  Attributed runs: {summary['coverage']['classified']}")
    print(
        f"    Completed: {attributed['completed']}  ·  Failed: {attributed['failed']}  ·  "
        f"Exceptions: {attributed['exception']}"
    )
    print(
        f"    Running: {attributed['running']}  ·  Pending: {attributed['pending']}  ·  "
        f"Unknown: {attributed['unknown']}"
    )
    print("  These outcomes include runs whose configuration could not be attributed.")
    omitted = summary.get("out_of_scope_outcomes", {})
    if omitted.get("jobs"):
        counts = omitted["outcomes"]
        print(
            f"  Known out-of-scope runs: {omitted['jobs']} "
            f"({counts['failed']} failed, {counts['exception']} exceptions, "
            f"{counts['unknown']} unknown); omitted from assessment and coverage."
        )
    reasons = summary["coverage"]["exclusion_reasons"]
    if reasons:
        print("  Excluded from configuration attribution:")
        for reason, count in sorted(reasons.items(), key=lambda item: (-item[1], str(item[0]))):
            print(f"    {count}: {reason or 'reason unavailable'}")


def fleet_override_status(records, *, selected, role, worker_type, overrides_dir):
    """Summarize last successful observed override state at the report horizon."""
    latest, successful, writes = {}, {}, {}
    for host, entries in records.items():
        for entry in entries:
            action = entry.get("action", "host.audit")
            if action == "host.audit":
                latest[host] = entry
                if entry.get("ok"):
                    successful[host] = entry
            elif action in WRITE_ACTIONS:
                stamp = parse_timestamp(entry.get("ts"))
                if stamp is None:
                    continue
                key = host.split(".")[0].lower()
                if key not in writes or stamp > writes[key]:
                    writes[key] = stamp
    return build_fleet_status(
        hosts=list(records) if role or worker_type else selected,
        latest=latest,
        successful=successful,
        writes=writes,
        role=role,
        worker_type=worker_type,
        overrides_dir=overrides_dir,
        scoped=not (role or worker_type),
    )


def print_fleet_override_status(status):
    print(f"  Matching hosts with recorded membership: {status['matching_hosts']}")
    for state, label in (
        ("present", "Override present"),
        ("absent", "No override"),
        ("unknown", "Override unknown"),
    ):
        value = status["override_totals"][state]
        percent = f"{value['percentage']:.1f}%" if value["percentage"] is not None else "—"
        print(f"  {label}: {value['count']} ({percent})")
    print("  Latest successful observations; override presence does not prove Puppet applied it.")
    observed = status["observation_range"]
    print(f"  Observed: {observed['earliest'] or 'unknown'} to {observed['latest'] or 'unknown'}")
    print(f"  Membership unresolved: {len(status['unresolved_hosts'])}")
    print(
        f"  Newer failed gathers: {len(status['newer_failed_gathers'])}; "
        f"writes awaiting verification: {len(status['unverified_writes'])}"
    )


def print_unverified_hosts(report, *, details):
    """Summarize configuration uncertainty and optionally list affected hosts."""
    errors = set(report["errors"])
    grouped = defaultdict(list)
    for host in report["hosts"]:
        reason = host["configuration_reason"]
        if reason and f"{host['host']}: {reason}" not in errors:
            grouped[reason].append(host["host"])
    if not grouped:
        return
    print("\nUnverified host configurations:")
    for reason, names in sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0])):
        print(f"  {len(names)} host(s): {reason}")
        if details:
            for name in sorted(names):
                print(f"    {name}")
    if not details:
        print("  Use --details or --verbose for host names.")


def cohort_labels(cohorts):
    """Keep branch names readable and disambiguate repeated names within a population."""
    counts = Counter(
        (tuple(group["configuration"]["scope"]), group["configuration"]["branch"])
        for group in cohorts
        if group["configuration"]["kind"] != "master"
    )
    seen = Counter()
    labels = {}
    for group in cohorts:
        config = group["configuration"]
        key = (tuple(config["scope"]), config["branch"])
        label = "master" if config["kind"] == "master" else config["branch"]
        if config["kind"] != "master" and counts[key] > 1:
            seen[key] += 1
            label += f" [{seen[key]}]"
        labels[config["id"]] = label
    return labels


def display_time_range(start, end):
    """Use UTC seconds in the overview; details retain the original timestamps."""
    left, right = parse_timestamp(start), parse_timestamp(end)
    if left is None or right is None:
        return f"{start} to {end}"
    if left == right:
        return f"{left:%Y-%m-%d %H:%M:%S} UTC"
    if left.date() == right.date():
        return f"{left:%Y-%m-%d %H:%M:%S} to {right:%H:%M:%S} UTC"
    return f"{left:%Y-%m-%d %H:%M:%S} → {right:%Y-%m-%d %H:%M:%S} UTC"


def population_label(scope, *, show_group=False):
    role, provisioner, pool, group = scope
    return f"{role}: {provisioner}/{pool}" + (f" [{group}]" if show_group else "")


def print_cohort_table(cohorts, *, labels, width):
    cohorts = sorted(cohorts, key=lambda group: group["configuration"]["kind"] != "master")
    print("COHORT HEALTH · verified tasks across the full report window")
    unknown = any(group["outcomes"]["unknown"] for group in cohorts)
    columns = ["Hosts", "Done", "Failed", "Exceptions"] + (["Unknown"] if unknown else [])
    sizes = [max(len(name), 5) for name in columns]
    label_width = min(
        max(20, *(len(labels[group["configuration"]["id"]]) for group in cohorts)),
        46,
        width - sum(sizes) - 2 * len(sizes) - 4,
    )
    table = width >= 72 and label_width >= 20
    if table:
        print(
            "  "
            + "Cohort".ljust(label_width)
            + "  "
            + "  ".join(name.rjust(size) for name, size in zip(columns, sizes, strict=True))
        )
    for group in cohorts:
        outcomes = group["outcomes"]
        values = [
            len(group["current_hosts"]),
            outcomes["completed"],
            outcomes["failed"],
            outcomes["exception"],
        ] + ([outcomes["unknown"]] if unknown else [])
        label = labels[group["configuration"]["id"]]
        if table:
            lines = textwrap.wrap(label, width=label_width, break_on_hyphens=False) or [""]
            for line in lines[:-1]:
                print("  " + line)
            print(
                "  "
                + lines[-1].ljust(label_width)
                + "  "
                + "  ".join(
                    str(value).rjust(size) for value, size in zip(values, sizes, strict=True)
                )
            )
        else:
            print("  " + label)
            print(
                "    "
                + " · ".join(
                    f"{name}: {value}" for name, value in zip(columns, values, strict=True)
                )
            )
    minimum = cohorts[0]["health"]["minimum_finished"]
    small = [
        labels[group["configuration"]["id"]]
        for group in cohorts
        if group["health"]["sample_status"] == "insufficient"
    ]
    if small:
        subjects = "All cohorts" if len(small) == len(cohorts) else ", ".join(small)
        print(f"  Insufficient sample: {subjects}; minimum {minimum} finished per cohort.")
    if all(
        not any(group["outcomes"][key] for key in ("failed", "exception", "unknown"))
        for group in cohorts
    ):
        print("  No failures in verified tasks." if small else "  Healthy in verified sample.")
    for group in cohorts:
        label = labels[group["configuration"]["id"]]
        if group["health"]["status"] not in {"insufficient sample", "healthy in verified sample"}:
            print(f"  ⚠ {label}: {group['health']['status'].capitalize()}")
        if len(group["applied_revisions"]) > 1:
            print(f"  {label}: sample spans {len(group['applied_revisions'])} applied revisions.")


def comparison_statements(comparison):
    """Describe differences in either direction without assuming rollout direction."""
    if comparison["status"] != "comparable":
        if comparison.get("sample_status") == "insufficient":
            return ["Comparison unavailable: insufficient shared-window sample"]
        return ["Comparison unavailable"]
    master, override = comparison["master_results"], comparison["override_results"]
    statements = []
    for key, label in (("failure_rate", "failure"), ("exception_rate", "exception")):
        if master[key] != override[key]:
            higher = "Master" if master[key] > override[key] else "Override"
            statements.append(f"{higher} {label} rate higher in verified tasks")
        elif key == "failure_rate":
            statements.append("Same observed failure rate")
    if statements == ["Same observed failure rate"]:
        statements[0] = "Same observed failure and exception rates"
    return statements


def print_compact_comparison(comparison, *, labels, details):
    label = labels.get(comparison.get("override"))
    print("\nCOMPARISON" + (f" · master ↔ {label}" if label else ""))
    for statement in comparison_statements(comparison):
        prefix = "⚠ " if "rate higher" in statement else ""
        print(f"  {prefix}{statement}")
    window = comparison["window"]
    if window:
        print(f"  Shared window: {display_time_range(window['since'], window['until'])}")
        minimum = comparison["minimum_finished"]
        left, right = comparison["master_results"], comparison["override_results"]
        print(
            f"  Finished tasks: master {left['finished']} · override {right['finished']} · "
            f"minimum {minimum} per side"
        )
        if left["finished"] < minimum or right["finished"] < minimum:
            print("  Adjust the sample minimum with --min-finished.")
        if comparison["status"] == "comparable":
            print(
                f"  Failure rates: master {percentage(left['failure_rate'])} · "
                f"override {percentage(right['failure_rate'])} "
                f"(difference {comparison['failure_rate_difference_pp']:+.2f} pp)"
            )
            if left["outcomes"]["exception"] or right["outcomes"]["exception"]:
                print(
                    f"  Exception rates: master {percentage(left['exception_rate'])} · "
                    f"override {percentage(right['exception_rate'])}"
                )
        attribution = comparison["attribution"]
        limited = attribution["status"] == "limited"
        print(
            f"  Attribution: master {percentage(comparison['master_coverage']['fraction'])} · "
            f"override {percentage(comparison['override_coverage']['fraction'])} · "
            f"overall {percentage(attribution['fraction'])}"
            + (
                f"; below {percentage(attribution['warning_threshold'])} warning threshold"
                if limited
                else ""
            )
        )
    for reason in comparison["reasons"]:
        if window and "finished tasks" in reason:
            continue  # The per-side sample counts already state the shortfall.
        print(f"  • {reason}")
    for warning in comparison.get("warnings", []):
        if warning in comparison.get("attribution", {}).get("warnings", []):
            continue
        if "current host configuration(s) unverified" in warning:
            continue  # Report-wide evidence lists these configurations once.
        print(f"  ⚠ {warning}")
    if details:
        print_unattributed_failure_details(comparison)


def print_unattributed_failure_details(comparison):
    for job in comparison.get("unattributed_failures", []):
        print(
            f"  Unattributed {job['outcome']}: {job['host']} · "
            f"https://firefox-ci-tc.services.mozilla.com/tasks/{job['task_id']}"
        )


def print_out_of_scope_summary(report):
    evidence = report["summary"]["coverage"]
    omitted_intervals = sum(
        len(host.get("out_of_scope_history", {}).get("intervals", [])) for host in report["hosts"]
    )
    if omitted_intervals or evidence.get("out_of_scope"):
        print(
            f"  Historical evidence outside selection omitted: {omitted_intervals} intervals, "
            f"{evidence['out_of_scope']} in-window runs. Use --details or --verbose for history."
        )


def print_out_of_scope_history(host):
    omitted = host.get("out_of_scope_history", {})
    scopes = {tuple(item["configuration"]["scope"]) for item in omitted.get("intervals", [])}
    for scope in sorted(scopes):
        print(f"  {host['host']}: omitted historical population: {' / '.join(scope)}")
    for job in omitted.get("jobs", []):
        print(
            f"    Outside selection: {job['outcome']}: {job['task_id']} "
            f"run {job['run_id']} ({'in' if job['in_window'] else 'outside'} report window)"
        )


def print_compact_queue(report):
    counts = report.get("queue_counts")
    if counts is None:
        return
    print("\nCURRENT QUEUE · approximate pending tasks; whole pool")
    for pool in counts["pools"]:
        pending = pool["pending_tasks"]
        value = f"{pending:,} pending" if pending is not None else "unavailable"
        symbol = "⚠ " if pending == 0 or pending is None else ""
        suffix = " — no new work queued" if pending == 0 else ""
        print(f"  {symbol}{pool['worker_pool']}: {value}{suffix}")
    if not counts["pools"]:
        print("  ⚠ Unavailable: no resolved worker pools.")
    for key, label in (
        ("unresolved_hosts", "Worker pool unresolved"),
        ("legacy_mapped_hosts", "Legacy pool mapping used"),
    ):
        if counts[key]:
            print(f"  ⚠ {label}: {len(counts[key])} host(s)")


def print_worker_activity(progress):
    started = progress["last_task_start"] or "unobserved"
    completed = progress["last_successful_completion"] or "unobserved"
    age = progress["activity_age_s"]
    age_text = "unknown" if age is None else str(dt.timedelta(seconds=int(age)))
    print(f"    Last task start: {started} · Last successful completion: {completed}")
    print(f"    Taskcluster activity age at report end: {age_text}")


def print_suspected_stalls(report):
    stalled = [
        (host["host"], progress)
        for host in report["hosts"]
        if (progress := host.get("worker_progress")) and progress["suspected_stall"]
    ]
    if not stalled:
        return
    print(f"\nWORKER PROGRESS · {len(stalled)} suspected stall(s)")
    print(
        "  ⚠ claim-expired; no later claim observed in retrieved runs. Process health unverified."
    )
    for host, progress in stalled:
        print(f"  {host} ({progress['worker_pool']})")
        print_worker_activity(progress)


def print_evidence_limits(report):
    summary = report["summary"]
    coverage = summary["coverage"]
    evidence = summary["evidence"]
    attribution = evidence["attribution"]
    print("\nEVIDENCE LIMITS")
    limited = attribution["status"] == "limited"
    print(
        f"  Configuration coverage: {coverage['classified']}/{coverage['in_window']} "
        f"in-window recent runs ({percentage(coverage['fraction'])})"
        + (
            f"; below {percentage(attribution['warning_threshold'])} warning threshold."
            if limited
            else "."
        )
    )
    print_attribution_hint(report)
    excluded = summary["unattributed_outcomes"]["outcomes"]
    if coverage["excluded"]:
        marker = "⚠ " if any(excluded[key] for key in ("failed", "exception", "unknown")) else ""
        print(
            f"  {marker}Full report window: {coverage['excluded']} excluded "
            f"({excluded['failed']} failed, {excluded['exception']} exceptions, "
            f"{excluded['unknown']} unknown outcomes)."
        )
    if coverage["unresolved"]:
        print(f"  ⚠ {coverage['unresolved']} task queries unresolved; their outcomes are unknown.")
    host_coverage = evidence["host_query_coverage"]
    print(
        f"  Hosts queried: {summary['queried_hosts']}/{summary['requested_hosts']}"
        + (
            f"; {summary['requested_hosts'] - summary['queried_hosts']} hosts not queried."
            if summary["queried_hosts"] < summary["requested_hosts"]
            else "."
        )
    )
    if (
        host_coverage["fraction"] is None
        or host_coverage["fraction"] < host_coverage["minimum_fraction"]
    ):
        print(
            f"  ⚠ Host query coverage: {percentage(host_coverage['fraction'])}; "
            f"minimum {percentage(host_coverage['minimum_fraction'])}"
        )
    stamps = [host["observation_ts"] for host in report["hosts"] if host["observation_ts"]]
    if stamps:
        print(f"  Host observations: {display_time_range(min(stamps), max(stamps))}")
    if summary["unverified_hosts"]:
        print(f"  ⚠ {len(summary['unverified_hosts'])} current host configuration(s) unverified")
    print_out_of_scope_summary(report)
    omitted = summary.get("out_of_scope_outcomes", {})
    if omitted.get("jobs"):
        counts = omitted["outcomes"]
        print(
            f"  Known out-of-scope runs: {omitted['jobs']} ({counts['failed']} failed, "
            f"{counts['exception']} exceptions, {counts['unknown']} unknown); "
            "omitted from assessment and coverage."
        )
    print_override_difference(report)
    print_indented(print_unverified_hosts, indent=2, report=report, details=False)


def print_attribution_hint(report):
    """Suggest the threshold flag only for measured coverage it can silence."""
    attribution = report["summary"]["evidence"]["attribution"]
    checks = [(attribution["fraction"], attribution["warning_threshold"])]
    for comparison in report["comparisons"]:
        attribution = comparison.get("attribution")
        if attribution:
            checks.extend(
                (comparison[key]["fraction"], attribution["warning_threshold"])
                for key in ("coverage", "master_coverage", "override_coverage")
            )
    if any(fraction is not None and fraction < threshold for fraction, threshold in checks):
        print(
            "  Adjust attribution warnings with --min-coverage "
            "(0 suppresses warnings for measured coverage)."
        )


def print_override_difference(report):
    status = report["fleet_override_status"]
    cohorts = report["summary"]["cohorts"]
    verified_override = sum(
        len(group["current_hosts"])
        for group in cohorts
        if group["configuration"]["kind"] == "override"
    )
    verified_master = sum(
        len(group["current_hosts"])
        for group in cohorts
        if group["configuration"]["kind"] == "master"
    )
    totals = status["override_totals"]
    if (
        (totals["present"]["count"], totals["absent"]["count"], totals["unknown"]["count"])
        != (verified_override, verified_master, 0)
        or status["unverified_writes"]
        or status["newer_failed_gathers"]
    ):
        print(
            f"  Override files: {totals['present']['count']} present · "
            f"{totals['absent']['count']} absent · {totals['unknown']['count']} unknown; "
            "override presence does not prove Puppet applied it."
        )
    if status["unverified_writes"] or status["newer_failed_gathers"]:
        print(
            f"  ⚠ Writes awaiting verification: {len(status['unverified_writes'])}; "
            f"newer failed gathers: {len(status['newer_failed_gathers'])}"
        )


def print_report_details(report, *, labels, verbose):
    print("\nDETAILS")
    print(f"  Exact report window: {report['window']['since']} to {report['window']['until']}")
    print_observed_outcomes(report["summary"])
    for group in report["summary"]["cohorts"]:
        config = group["configuration"]
        suffix = f" ({config['override_sha256'][:12]})" if config["kind"] == "override" else ""
        print(f"\n  {labels[config['id']]}{suffix}")
        print(f"    {population_label(config['scope'], show_group=True)}")
        revisions = {sha[:12]: count for sha, count in group["applied_revisions"].items()}
        print(f"    Applied revisions (classified tasks): {revisions or 'no classified tasks'}")
        print(
            f"    Success: {percentage(group['success_rate'])}; "
            f"failure rate: {percentage(group['failure_rate'])}; "
            f"exception rate: {percentage(group['exception_rate'])}"
        )
        outcomes = group["outcomes"]
        print(
            f"    Running: {outcomes['running']} · Pending: {outcomes['pending']} · "
            f"Unknown: {outcomes['unknown']}"
        )
    print("\n  Fleet override status")
    print_fleet_override_status(report["fleet_override_status"])
    if "queue_counts" in report:
        print("\n  Queue lookup details")
        for line in render_queue_counts(report["queue_counts"], color=False):
            print("  " + line)
    for pattern in report["summary"]["failure_patterns"]:
        print(f"\n  Failure pattern: {pattern['name']}; {len(pattern['hosts'])} host(s)")
        counts = {labels[key]: count for key, count in pattern["cohorts"].items()}
        print(f"    Cohort counts: {counts}; observed on master: {pattern['seen_on_master']}")
        print(f"    https://firefox-ci-tc.services.mozilla.com/tasks/{pattern['example_task']}")
    print_indented(print_unverified_hosts, indent=2, report=report, details=True)
    print("\n  Host details")
    for host in report["hosts"]:
        print_out_of_scope_history(host)
        jobs = host["jobs"]
        classified = sum(job["configuration"] is not None and job["in_window"] for job in jobs)
        in_window = sum(job["in_window"] for job in jobs)
        print(
            f"  {host['host']}: {classified}/{in_window} in-window runs classified; "
            f"{len(host['configuration_gaps'])} unknown configuration range(s); "
            f"observed {host['observation_ts']}"
        )
        if progress := host.get("worker_progress"):
            if not progress["suspected_stall"]:
                print_worker_activity(progress)
        if verbose:
            for gap in host["configuration_gaps"]:
                print(f"    Unknown configuration: {gap['start']} to {gap['end']}")
            for job in jobs:
                detail = job["exclusion_reason"] or "classified"
                evidence = job.get("attribution_evidence") or {}
                if evidence.get("method") == "queue_run_identity_and_puppet_history":
                    detail += (
                        "; Queue-verified identity + Puppet history "
                        f"({evidence['interval']['source']})"
                    )
                reason = job.get("reason_resolved")
                outcome = job["outcome"]
                if outcome == "exception" and reason:
                    outcome = f"{outcome} ({reason})"
                print(f"    {outcome}: {job['task_id']} run {job['run_id']}: {detail}")
    print("  Rates use completed + failed + exception; running/pending/unknown are not passes.")


def display_issues(report, *, details, verbose):
    # Supporting metadata and caveats already represented by coverage are not
    # independent default warnings. Keep the full diagnostics in details/JSON.
    quiet = ("Compact configuration history:", "Excluded jobs are unknown configuration evidence,")
    candidates = [
        warning for warning in report["warnings"] if not warning.startswith(quiet) or details
    ]
    warnings = []
    for warning in candidates:
        if warning.startswith(quiet) or re.match(
            r"\d+ host\(s\) have a full 20-task window;", warning
        ):
            print(f"Note: {warning}")
        else:
            warnings.append(warning)
    print_issues(
        {**report, "warnings": warnings}, style=lambda value, **kwargs: str(value), verbose=verbose
    )


def print_indented(render, *, indent, **kwargs):
    """Compose a section while keeping its indentation relative to its parent."""
    output = StringIO()
    with redirect_stdout(output):
        render(**kwargs)
    print(textwrap.indent(output.getvalue(), " " * indent), end="")


def write_report_text(value, *, stream, width, color, population_headings=(), line_style=None):
    """Wrap before styling; explicit CRLF works even when a TTY has OPOST/ONLCR off."""
    lines = []
    for line in value.splitlines():
        indent = len(line) - len(line.lstrip())
        wrapped = (
            textwrap.wrap(
                line,
                width=width,
                subsequent_indent=" " * min(indent + 2, width // 2),
                break_long_words=True,
                break_on_hyphens=False,
                replace_whitespace=False,
                drop_whitespace=True,
            )
            if len(line) > width
            else [line]
        )
        for physical in wrapped:
            if color:
                if line_style is not None:
                    physical = line_style(physical, original=line)
                elif "✕ ERROR" in line:
                    physical = click.style(physical, fg="red", bold=True)
                elif "⚠" in line:
                    physical = click.style(physical, fg="yellow")
                elif line.strip() in population_headings or line.lstrip().startswith(
                    ("◈", "WORKER PROGRESS", "CURRENT QUEUE", "EVIDENCE LIMITS", "DETAILS")
                ):
                    physical = click.style(physical, fg="cyan", bold=True)
                elif line.lstrip().startswith(("COHORT HEALTH", "COMPARISON")):
                    physical = click.style(physical, bold=True)
            lines.append(physical)
    tty = stream.isatty()
    newline = "\r\n" if tty else "\n"
    stream.write(("\r" if tty else "") + newline.join(lines) + newline)
    stream.flush()


def print_report(report, *, details=False, verbose=False, color=None, width=None):
    """Render one concise assessment, with supporting evidence available on request."""
    if color is None:
        color = report_color_enabled()
    width = max(20, width or min(shutil.get_terminal_size(fallback=(100, 24)).columns, 120))
    labels = cohort_labels(report["summary"]["cohorts"])
    population_headings = set()
    output = StringIO()
    with redirect_stdout(output):
        print("◈ FLEETROLL / ROLLOUT REPORT")
        print(
            f"  Report window: {display_time_range(report['window']['since'], report['window']['until'])}"
        )
        print(f"  {report['summary']['requested_hosts']} selected hosts")
        print_indented(print_suspected_stalls, indent=2, report=report)
        print_indented(print_compact_queue, indent=2, report=report)
        scopes = {tuple(group["configuration"]["scope"]) for group in report["summary"]["cohorts"]}
        show_group = len({scope[3] for scope in scopes}) > 1
        for scope in sorted(scopes):
            heading = population_label(scope, show_group=show_group)
            population_headings.add(heading)
            print("\n  " + heading)
            cohorts = [
                group
                for group in report["summary"]["cohorts"]
                if tuple(group["configuration"]["scope"]) == scope
            ]
            print_indented(
                print_cohort_table, indent=4, cohorts=cohorts, labels=labels, width=width - 4
            )
            for comparison in report["comparisons"]:
                if tuple(comparison["scope"]) == scope:
                    print_indented(
                        print_compact_comparison,
                        indent=4,
                        comparison=comparison,
                        labels=labels,
                        details=details or verbose,
                    )
        if not scopes:
            selection = report.get("selection", {})
            if selection.get("role"):
                heading = f"Role: {selection['role']}"
                population_headings.add(heading)
                print(f"\n  {heading}")
            elif selection.get("worker_type"):
                heading = f"Pool: {selection['provisioner']}/{selection['worker_type']}"
                population_headings.add(heading)
                print(f"\n  {heading}")
            print("\n    COHORT HEALTH")
            print("      ⚠ No verified cohorts available to assess.")
            print("      Comparison unavailable")
        print_indented(print_evidence_limits, indent=2, report=report)
        print_indented(
            display_issues, indent=4, report=report, details=details or verbose, verbose=verbose
        )
        if details or verbose:
            print_indented(
                print_report_details, indent=2, report=report, labels=labels, verbose=verbose
            )
        print("\n  Observed results only; not automatic rollout approval.")
        if not details and not verbose:
            print(
                "  Use --details for revisions, task breakdowns, and history; --verbose for individual runs."
            )
    write_report_text(
        output.getvalue(),
        stream=sys.stdout,
        width=width,
        color=color,
        population_headings=population_headings,
    )


def cli_timestamp(value: str) -> dt.datetime:
    stamp = parse_timestamp(value)
    if stamp is None:
        raise argparse.ArgumentTypeError("expected an ISO 8601 timestamp")
    return stamp


def add_report_options(parser):
    """Shared evidence, window, output and sample controls for rollout commands."""
    parser.add_argument(
        "--worker-group",
        default="mdc1",
        help="Legacy fallback group (observed identities take precedence).",
    )
    parser.add_argument("--db", type=Path, default=get_db_path())
    parser.add_argument("--audit-log", type=Path, default=default_audit_log_path())
    parser.add_argument(
        "--observations-file",
        type=Path,
        action="append",
        default=[],
        help="Additional saved gather host/host monitor JSON evidence (repeatable, read-only).",
    )
    parser.add_argument(
        "--since", type=cli_timestamp, help="ISO 8601 start, default: 24 hours before --until."
    )
    parser.add_argument("--until", type=cli_timestamp, help="ISO 8601 end, default: now.")
    parser.add_argument(
        "--max-observation-gap",
        type=float,
        default=3600,
        help="Maximum observation age/continuity gap in seconds (default 3600).",
    )
    parser.add_argument(
        "--min-finished",
        type=int,
        default=20,
        help="Minimum finished tasks per comparison side (default 20).",
    )
    parser.add_argument(
        "--min-coverage",
        type=float,
        default=80,
        help="Attribution coverage warning threshold percent (default 80); "
        "0 suppresses warnings for measured coverage. Does not veto comparison.",
    )
    parser.add_argument(
        "--min-host-coverage",
        type=float,
        default=80,
        help="Minimum successfully queried host percent (default 80); missing hosts remain warnings.",
    )
    parser.add_argument(
        "--workers", type=int, default=4, help="Concurrent host queries (1-20, default 4)."
    )
    parser.add_argument(
        "--details",
        action="store_true",
        help="Add revisions, outcome breakdowns, queue timestamps, and per-host evidence.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Include all details plus individual task results and configuration gaps.",
    )
    parser.add_argument(
        "--metadata-workers",
        type=int,
        choices=range(1, 21),
        default=12,
        metavar="1-20",
        help="Concurrent task-name lookups (default 12); independent of --workers.",
    )
    parser.add_argument(
        "--no-task-name-cache",
        action="store_true",
        help="Fetch task names without reading or writing the persistent metadata cache.",
    )
    parser.add_argument("--json", action="store_true")


def parse_args(argv=None, *, prog=None):
    parser = argparse.ArgumentParser(description=__doc__, prog=prog)
    parser.add_argument("hosts", nargs="*", help="Hostnames or one host-list file.")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--role",
        help="Select current hosts and assess historical evidence only in this Puppet role.",
    )
    selection.add_argument(
        "--worker-type",
        help="Select current hosts and assess history only in this worker type or "
        "provisioner/worker-type (default provisioner: releng-hardware).",
    )
    parser.add_argument(
        "--provisioner",
        default=None,
        help="Provisioner for a bare worker type (default releng-hardware).",
    )
    add_report_options(parser)
    args = parser.parse_args(argv)
    if bool(args.hosts) + bool(args.role) + bool(args.worker_type) != 1:
        parser.error("pass exactly one of hostnames/file, --role, or --worker-type")
    if args.provisioner is not None and not args.worker_type:
        parser.error("--provisioner requires --worker-type")
    if args.worker_type:
        try:
            provisioner, pool = parse_worker_type(
                args.worker_type, default_provisioner=args.provisioner or DEFAULT_TC_PROVISIONER
            )
        except ValueError as exc:
            parser.error(f"--worker-type: {exc}")
        if (
            "/" in args.worker_type
            and args.provisioner is not None
            and args.provisioner != provisioner
        ):
            parser.error("--provisioner conflicts with --worker-type")
        args.provisioner, args.worker_type = provisioner, pool
    else:
        args.provisioner = DEFAULT_TC_PROVISIONER
    return validate_report_options(args, parser=parser)


def validate_report_options(args, *, parser):
    """Resolve one fixed window and validate shared report controls."""
    if (
        not 1 <= args.workers <= 20
        or not math.isfinite(args.max_observation_gap)
        or not 0 < args.max_observation_gap <= 366 * 86400
        or args.min_finished < 1
        or not 0 <= args.min_coverage <= 100
        or not 0 <= args.min_host_coverage <= 100
    ):
        parser.error("invalid workers, observation gap, minimum finished, or coverage threshold")
    now = dt.datetime.now(dt.UTC)
    until: dt.datetime = args.until or now
    if until > now:
        parser.error("--until must be a valid timestamp no later than now")
    since: dt.datetime = args.since or until - dt.timedelta(days=1)
    if since >= until:
        parser.error("--since must be a valid timestamp before --until")
    args.until, args.since = until, since
    return args


def refresh_report_summary(result, *, args):
    """Rebuild name-dependent summaries after optional deferred enrichment."""
    hosts = result["hosts"]
    summary = summarize(hosts, min_finished=args.min_finished)
    summary["evidence"] = evidence_status(
        summary,
        min_finished=args.min_finished,
        min_coverage=args.min_coverage / 100,
        min_host_coverage=args.min_host_coverage / 100,
    )
    result["summary"] = summary
    result["comparisons"] = compare_cohorts(
        hosts,
        summary=summary,
        since=args.since,
        until=args.until,
        min_finished=args.min_finished,
        min_coverage=args.min_coverage / 100,
        min_host_coverage=args.min_host_coverage / 100,
    )


def build_report(args, *, clients=None, progress=None, include_task_names=True) -> dict[str, Any]:
    """Collect a report without rendering; callers own presentation and exit policy."""
    overrides_dir = args.audit_log.parent / OVERRIDES_DIR_NAME
    history_metadata: dict[str, Any] = {}
    if progress:
        progress("Loading recorded host evidence")
    try:
        records, refs, warnings = load_evidence(
            args.db,
            audit_log=args.audit_log,
            until=args.until,
            observation_files=args.observations_file,
            history_metadata=history_metadata,
        )
        requested = (
            parse_host_list(Path(args.hosts[0]))
            if len(args.hosts) == 1 and is_host_file(args.hosts[0])
            else args.hosts
        )
        selected, errors = select_hosts(
            records,
            role=args.role,
            worker_type=args.worker_type,
            provisioner=args.provisioner,
            requested=requested,
            overrides_dir=overrides_dir,
            worker_group=args.worker_group,
        )
        if not selected:
            raise ValueError("no matching recorded hosts; refresh gather host or check selection")
        if clients is None:
            clients = create_tc_clients(load_tc_credentials())
    except (OSError, ValueError, TypeError, sqlite3.Error, RuntimeError) as exc:
        raise ValueError(str(exc)) from exc
    hosts = []
    if progress:
        progress("Processing workers and task outcomes", completed=0, total=len(selected))
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(
                collect_host,
                host,
                records=records[host],
                master_refs=refs,
                overrides_dir=overrides_dir,
                since=args.since,
                until=args.until,
                max_gap=dt.timedelta(seconds=args.max_observation_gap),
                worker_group=args.worker_group,
                clients=clients,
                historical_cutoffs=[
                    span
                    for span in history_metadata.get("historical_cutoffs", [])
                    if span["host"] == host
                ],
            ): host
            for host in selected
        }
        for future in concurrent.futures.as_completed(futures):
            hosts.append(future.result())
            if progress:
                progress(
                    "Processing workers and task outcomes",
                    completed=len(hosts),
                    total=len(selected),
                    detail=f"{sum(host['query_ok'] for host in hosts)} successful, "
                    f"{sum(bool(host['error']) for host in hosts)} errors",
                )
            elif sys.stderr.isatty():
                print(
                    f"\rChecking workers {len(hosts)}/{len(selected)}",
                    end="",
                    file=sys.stderr,
                    flush=True,
                )
    if progress:
        progress("Attributing tasks and summarizing outcomes")
    elif sys.stderr.isatty():
        print(end="\r\n", file=sys.stderr)
    hosts.sort(key=lambda host: host["host"])
    hosts = [
        scope_host_history(
            host, role=args.role, worker_type=args.worker_type, provisioner=args.provisioner
        )
        for host in hosts
    ]
    for host in hosts:
        host["worker_progress"] = summarize_worker_progress(
            host,
            since=args.since,
            until=args.until,
            role=args.role,
            worker_type=args.worker_type,
            provisioner=args.provisioner,
        )
    metadata = None
    if include_task_names:
        metadata = enrich_task_names(
            hosts,
            clients=clients,
            workers=args.metadata_workers,
            progress=progress,
            cache_path=None
            if args.no_task_name_cache
            else args.db.with_suffix(".task-names.sqlite3"),
        )
        warnings.extend(metadata["warnings"])
        if metadata["failed"]:
            warnings.append(
                f"{metadata['failed']} task metadata name queries unavailable; "
                "outcomes and attribution retained."
            )
    for host in hosts:
        if host["error"]:
            errors.append(f"{host['host']}: {host['error']}")
        for job in host["jobs"]:
            if job.get("query_error"):
                errors.append(f"{host['host']}: task {job['task_id']}: {job['query_error']}")
        warnings.extend(f"{host['host']}: {warning}" for warning in host["warnings"])
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "selection": {
            "role": args.role,
            "worker_type": args.worker_type,
            "provisioner": args.provisioner if args.worker_type else None,
        },
        "configuration_history": history_metadata,
        "fleet_override_status": fleet_override_status(
            records,
            selected=selected,
            role=args.role,
            worker_type=f"{args.provisioner}/{args.worker_type}" if args.worker_type else None,
            overrides_dir=overrides_dir,
        ),
        "window": {"since": iso(args.since), "until": iso(args.until)},
        "hosts": hosts,
        "errors": errors,
        "warnings": warnings,
    }
    refresh_report_summary(report, args=args)
    summary = report["summary"]
    if summary["truncated_hosts"]:
        warnings.append(
            f"{len(summary['truncated_hosts'])} host(s) have a full 20-task window; earlier jobs may be omitted."
        )
    if summary["coverage"]["excluded"]:
        warnings.append("Excluded jobs are unknown configuration evidence, not successful work.")
    if metadata is not None:
        report["task_name_lookups"] = metadata
    successful = {
        host: entry
        for host, entries in records.items()
        for entry in entries
        if entry.get("action", "host.audit") == "host.audit" and entry.get("ok")
    }
    if progress:
        progress("Checking pool queue depth")
    report["queue_counts"] = collect_queue_counts(
        report["fleet_override_status"],
        observations=successful,
        overrides_dir=overrides_dir,
        queue=clients.queue,
    )
    return report


def main(argv=None, *, prog=None) -> int:
    args = parse_args(argv, prog=prog)
    try:
        report = build_report(args)
    except (OSError, ValueError, TypeError, sqlite3.Error, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_report(report, details=args.details, verbose=args.verbose)
    failed = any(
        group["outcomes"][outcome]
        for group in report["summary"]["cohorts"]
        for outcome in ("failed", "exception", "unknown")
    )
    return int(bool(report["errors"] or failed))
