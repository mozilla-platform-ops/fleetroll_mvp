"""Data loading, filtering, and aggregation for monitor command."""

from __future__ import annotations

import contextlib
import datetime as dt
import re
import sqlite3
import time
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from ...constants import DEFAULT_GITHUB_REPO
from ...gwhc import recorded_signals
from ...humanhash import humanize
from ...utils import natural_sort_key
from .cache import abbreviate_checksum

if TYPE_CHECKING:
    from .cache import ShaInfoCache


def record_matches(
    record: dict[str, Any],
    *,
    hosts: set[str],
) -> bool:
    """Return True if record is a host audit for the requested host."""
    if record.get("action") != "host.audit":
        return False
    return record.get("host") in hosts


def strip_fqdn(hostname: str) -> str:
    """Strip FQDN to get short hostname."""
    return hostname.split(".")[0]


def override_branch_sort_key(branch: str) -> tuple[str, str]:
    """Group dated branches by name, then order each group by date."""
    normalized = branch.lower()
    name = re.sub(r"^\d{8}[-_](?=.)", "", normalized)
    return name, normalized


def get_host_sort_key(
    hostname: str,
    *,
    sort_field: str,
    latest: dict[str, dict[str, Any]],
    latest_ok: dict[str, dict[str, Any]] | None = None,
    sha_cache: ShaInfoCache | None = None,
) -> tuple:
    """Generate sort key for a host based on sort field.

    Args:
        hostname: Hostname to generate key for
        sort_field: Sort field ("host", "role", or "ovr_bch")
        latest: Dictionary of latest records by hostname
        latest_ok: Dictionary of last successful records (fallback for failed audits)

    Returns:
        Sort key tuple for stable multi-level sorting
    """
    if sort_field == "host":
        return (natural_sort_key(hostname),)

    # Use same fallback logic as build_row_values
    host_data = latest.get(hostname, {})

    # If current record failed, fall back to last_ok (matches display logic)
    if host_data and not host_data.get("ok"):
        if latest_ok:
            last_ok_data = latest_ok.get(hostname)
            if last_ok_data and last_ok_data.get("ok"):
                host_data = last_ok_data

    observed = host_data.get("observed", {}) if host_data else {}

    if sort_field == "role":
        # Extract role from observed data (same logic as build_row_values)
        role_present = observed.get("role_present")
        role = observed.get("role", "") if role_present else "missing"

        # Sort hosts with roles first (0), then hosts without roles (1)
        # Treat special values ("-", "?", "missing", "") as no role
        # This puts hosts without roles at the end
        has_role = 0 if (role and role not in ("-", "?", "missing")) else 1

        return (has_role, role, natural_sort_key(hostname))

    if sort_field == "ovr_bch":
        if not host_data.get("ok"):
            observed = {}
        branch = resolve_override_branch(observed, sha_cache=sha_cache)
        return (
            not bool(branch),
            override_branch_sort_key(branch),
            (observed.get("override_sha256") or "") if branch else "",
            natural_sort_key(hostname),
            hostname,
        )

    # Default to hostname if unknown sort field
    return (natural_sort_key(hostname),)


def detect_common_fqdn_suffix(hosts: list[str]) -> str | None:
    """Detect the longest common FQDN suffix across all hosts.

    Returns the longest common suffix (e.g., '.releng.mdc1.mozilla.com') shared
    by all hosts, or None if there is no common suffix or hosts have no FQDN.
    Hosts with different intermediate subdomains are handled by finding the
    deepest shared ancestor (e.g., hosts in .test.releng... and .wintest2.releng...
    share .releng...).
    """
    if not hosts:
        return None

    all_parts: list[list[str]] = []
    for host in hosts:
        parts = host.split(".")
        if len(parts) < 2:
            return None  # No FQDN, can't strip
        all_parts.append(parts)

    # Find longest common suffix by comparing reversed domain labels,
    # excluding the first label (the hostname itself).
    ref_reversed = list(reversed(all_parts[0][1:]))
    common_len = len(ref_reversed)

    for parts in all_parts[1:]:
        cand_reversed = list(reversed(parts[1:]))
        matched = 0
        for i in range(min(common_len, len(cand_reversed))):
            if ref_reversed[i] == cand_reversed[i]:
                matched += 1
            else:
                break
        common_len = matched
        if common_len == 0:
            return None

    common_parts = list(reversed(ref_reversed[:common_len]))
    return "." + ".".join(common_parts)


def humanize_age(ts_value: str) -> str:
    """Return a humanized age string for an ISO timestamp."""
    if not ts_value or ts_value == "?":
        return "?"
    try:
        delta_s = age_seconds(ts_value)
        if delta_s is None:
            return ts_value
        buckets = [
            (60, "<1m ago"),
            (3 * 60, "<3m ago"),
            (5 * 60, "<5m ago"),
            (15 * 60, "<15m ago"),
            (30 * 60, "<30m ago"),
            (45 * 60, "<45m ago"),
            (60 * 60, "<1h ago"),
            (2 * 60 * 60, "<2h ago"),
            (4 * 60 * 60, "<4h ago"),
            (8 * 60 * 60, "<8h ago"),
            (12 * 60 * 60, "<12h ago"),
            (24 * 60 * 60, "<1d ago"),
            (2 * 24 * 60 * 60, "<2d ago"),
            (3 * 24 * 60 * 60, "<3d ago"),
            (7 * 24 * 60 * 60, "<1w ago"),
            (14 * 24 * 60 * 60, "<2w ago"),
            (30 * 24 * 60 * 60, "<1mo ago"),
            (90 * 24 * 60 * 60, "<3mo ago"),
            (180 * 24 * 60 * 60, "<6mo ago"),
            (365 * 24 * 60 * 60, "<1y ago"),
        ]
        for limit_s, label in buckets:
            if delta_s < limit_s:
                return label
        return ">=1y ago"
    except ValueError:
        return ts_value


def most_recent_ok_ts(latest_ok: dict[str, dict]) -> str | None:
    """Return the most recent ok=1 timestamp across all hosts, or None if none exist."""
    timestamps = [r.get("ts") for r in latest_ok.values() if r.get("ts")]
    return max(timestamps, default=None) if timestamps else None


def age_seconds(ts_value: str) -> int | None:
    """Return age in seconds for an ISO timestamp."""
    if not ts_value or ts_value == "?":
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts_value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        now = dt.datetime.now(dt.UTC)
        return max(int((now - parsed).total_seconds()), 0)
    except ValueError:
        return None


def humanize_duration(seconds_value: int | None, *, min_unit: str = "s") -> str:
    """Return a humanized duration from seconds.

    Args:
        seconds_value: Duration in seconds
        min_unit: Minimum unit to display ("s" for seconds, "m" for minutes).
                  If "m" and value < 60s, shows "<1m" instead of seconds.
    """
    if seconds_value is None:
        return "-"
    seconds_value = max(seconds_value, 0)
    if seconds_value < 60:
        if min_unit == "m":
            return "<1m"
        return f"{seconds_value}s"
    minutes, seconds = divmod(seconds_value, 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours:02d}h"


def compact_duration(seconds_value: int | None, *, min_unit: str = "s") -> str:
    """Return a whole-unit label of at most three characters (saturating at 99y)."""
    if seconds_value is None:
        return "-"
    seconds_value = max(seconds_value, 0)
    if min_unit == "m" and seconds_value < 60:
        return "<1m"
    for unit, size, limit in (
        ("s", 1, 60),
        ("m", 60, 60),
        ("h", 3600, 24),
        ("d", 86400, 100),
        ("w", 7 * 86400, 100),
        ("y", 365 * 86400, None),
    ):
        count = seconds_value // size
        if limit is None or count < limit:
            return f"{min(count, 99)}{unit}"
    raise AssertionError("year unit always matches")


_DURATION_RE = re.compile(r"(\d+)\s*([smhd])", re.IGNORECASE)


def parse_duration(s: str) -> int | None:
    """Parse a duration string to seconds. Returns None if unparseable.

    Accepts filter-style input: "20h", "5m", "1d", "30s", "1h30m"
    Also accepts humanize_duration output: "2h 30m", "1d 04h"
    Handles pp_last FAIL suffix: "30m FAIL" -> 1800
    Handles tc_j_sf in-progress suffix: "5m -" -> 300
    For "<Xunit" values (DATA column), returns X*unit_seconds - 1.
    """
    if not s or s in ("-", "?", "--"):
        return None
    # Strip known suffixes before parsing
    s = s.split(" FAIL")[0].strip()
    if s.endswith(" -"):
        s = s[:-2].strip()
    has_lt = s.startswith("<")
    if has_lt:
        s = s[1:]
    total = 0
    matched = False
    for m in _DURATION_RE.finditer(s):
        matched = True
        value = int(m.group(1))
        unit = m.group(2).lower()
        if unit == "s":
            total += value
        elif unit == "m":
            total += value * 60
        elif unit == "h":
            total += value * 3600
        elif unit == "d":
            total += value * 86400
    if not matched:
        return None
    if has_lt:
        total = max(total - 1, 0)
    return total


def format_ts_with_age(ts_value: str) -> str:
    """Return timestamp with humanized age."""
    if not ts_value or ts_value == "?":
        return "?"
    return f"{ts_value} ({humanize_age(ts_value)})"


def vault_checksum_match(observed: dict[str, Any]) -> str:
    """Compare full recorded vault checksums without equating missing values.

    This is a file comparison, not proof of a successful Puppet run or fresh
    collection. The caller must qualify it with the other health requirements.
    """
    if observed.get("vault_present") is False:
        return "-"
    deployed = observed.get("vault_sha256")
    applied = observed.get("puppet_vault_sha_applied")
    if not isinstance(deployed, str) or not isinstance(applied, str):
        return "-"
    if not all(re.fullmatch(r"[0-9a-fA-F]{64}", value) for value in (deployed, applied)):
        return "-"
    return "Y" if deployed.lower() == applied.lower() else "N"


def resolve_override_branch(observed: dict[str, Any], *, sha_cache: ShaInfoCache | None) -> str:
    """Resolve only structured branch evidence, never a human-readable label.

    Unavailable branches are empty; the independent override presence field
    distinguishes absent files, unresolved present files, and unknown evidence.
    """
    if observed.get("override_present") is not True or sha_cache is None:
        return ""
    details = sha_cache.get_override_details(observed.get("override_sha256") or "")
    branch = details.get("branch") if details else None
    return branch if isinstance(branch, str) else ""


def build_ok_row_values(
    host: str,
    record: dict[str, Any],
    *,
    tc_data: dict[str, Any] | None = None,
    fqdn_suffix: str | None = None,
    sha_cache: ShaInfoCache | None = None,
    github_refs: dict[str, dict[str, Any]] | None = None,
    windows_pools: dict[str, dict[str, Any]] | None = None,
    notes_data: dict[str, str] | None = None,
    git_checksums: set[str] | None = None,
) -> dict[str, str]:
    """Build string values for an OK monitor row."""
    # Strip common FQDN suffix if provided
    display_host = host
    if fqdn_suffix and host.endswith(fqdn_suffix):
        display_host = host[: -len(fqdn_suffix)]

    observed = record.get("observed") or {}
    role_present = observed.get("role_present")
    role = observed.get("role") if role_present else "missing"
    os_type_raw = observed.get("os_type")
    # Map OS type to single-character abbreviation
    if os_type_raw == "Darwin":
        os_type = "M"
    elif os_type_raw == "Linux":
        os_type = "L"
    elif os_type_raw == "Windows":
        os_type = "W"
    elif os_type_raw:
        os_type = os_type_raw[0].upper()  # First letter for unknown OS
    else:
        os_type = "-"
    override_present = observed.get("override_present")
    override_state = (
        "present" if override_present is True else "absent" if override_present is False else "?"
    )
    sha_full = observed.get("override_sha256") or ""
    raw_vault_sha = observed.get("vault_sha256")
    vault_sha_full = raw_vault_sha if isinstance(raw_vault_sha, str) else ""
    sha = sha_full[:8] if sha_full else "-"
    vault_sha = vault_sha_full[:8] if vault_sha_full else "-"
    vlt_mnemonic = ""
    if vault_sha_full:
        # Malformed legacy evidence has no mnemonic or positive match.
        with contextlib.suppress(ValueError):
            vlt_mnemonic = humanize(vault_sha_full, words=2)
        if vlt_mnemonic:
            vault_sha = f"{vault_sha} {vlt_mnemonic}"

    # Structured sub-fields for web UI popover (TUI uses the formatted strings below)
    ovr_branch = resolve_override_branch(observed, sha_cache=sha_cache)
    vlt_symlink = ""

    # Append human-readable info to SHA columns
    if sha_cache:
        if sha_full:
            ovr_info = sha_cache.get_override_info(sha_full)
            if ovr_info != "-":
                sha = f"{ovr_info} ({sha})"
        if vault_sha_full:
            vlt_info = sha_cache.get_vault_info(vault_sha_full)
            if vlt_info != "-":
                vlt_symlink = vlt_info
                vault_sha = f"{vault_sha} ({vlt_info})"

    # WT_OVR: does the override set a Taskcluster worker pool?
    #   "Y" override sets WORKER_TYPE_OVERRIDE, "N" override present but doesn't,
    #   "-" no override. Preserve the legacy *wt suffix in the raw SHA field.
    wt_ovr = "-"
    ovr_wt = ""
    if override_present:
        wt_ovr = "N"
        if sha_cache:
            details = sha_cache.get_override_details(sha_full)
            if details and details.get("worker_type_override"):
                wt_ovr = "Y"
                ovr_wt = details["worker_type_override"] or ""
                sha = f"{sha} *wt"

    meta = observed.get("override_meta") or {}
    mtime = meta.get("mtime_epoch") if override_present else "-"

    # Puppet fields
    puppet_last_run_epoch = observed.get("puppet_last_run_epoch")
    puppet_success = observed.get("puppet_success")
    puppet_state_ts = observed.get("puppet_state_ts")
    puppet_git_sha = observed.get("puppet_git_sha")

    # Keep legacy values for filters/JSON/browser; terminal callers opt into
    # collision-aware abbreviations using the shared expected/applied inventory.
    pp_sha = "-"
    if puppet_git_sha:
        pp_sha = puppet_git_sha[:7]

    # PP_LAST: time since last puppet run (relative to audit time) + FAIL indicator
    # Prefer puppet_state_ts (new) over puppet_last_run_epoch (old) for backward compat
    pp_last = "--"

    if puppet_state_ts:
        # New path: use puppet_state_ts
        audit_ts = record.get("ts")
        if audit_ts:
            try:
                audit_dt = dt.datetime.fromisoformat(audit_ts)
                puppet_dt = dt.datetime.fromisoformat(puppet_state_ts)
                if puppet_dt.tzinfo is None:
                    puppet_dt = puppet_dt.replace(tzinfo=dt.UTC)
                if audit_dt.tzinfo is None:
                    audit_dt = audit_dt.replace(tzinfo=dt.UTC)
                pp_age_s = max(int((audit_dt - puppet_dt).total_seconds()), 0)
                pp_last = humanize_duration(pp_age_s)
            except (ValueError, AttributeError):
                pp_last = "--"
    elif puppet_last_run_epoch is not None:
        # Fallback path: use puppet_last_run_epoch
        audit_ts = record.get("ts")
        if audit_ts:
            try:
                audit_dt = dt.datetime.fromisoformat(audit_ts)
                audit_epoch = int(audit_dt.timestamp())
                pp_age_s = max(audit_epoch - puppet_last_run_epoch, 0)
                pp_last = humanize_duration(pp_age_s)
            except (ValueError, AttributeError):
                pp_last = "--"

    if puppet_success is False and pp_last != "--":
        pp_last = f"{pp_last} FAIL"

    # PP_EXP: expected puppet SHA from GitHub branch data
    # PP_MATCH: SHA-based comparison against GitHub branch data
    pp_match = "-"
    pp_exp = "-"
    github_sha = ""
    puppet_git_sha = observed.get("puppet_git_sha")

    if github_refs:
        # Determine expected branch
        ref_key = None
        if override_present and sha_cache:
            details = sha_cache.get_override_details(sha_full)
            if details and details.get("user") and details.get("repo") and details.get("branch"):
                ref_key = f"{details['user']}/{details['repo']}:{details['branch']}"
        else:
            # No override: check against default repo master
            ref_key = f"{DEFAULT_GITHUB_REPO}:master"

        if ref_key:
            ref_record = github_refs.get(ref_key)
            if ref_record:
                github_sha = ref_record.get("sha", "")
                if github_sha:
                    pp_exp = github_sha[:7]
                if puppet_git_sha:
                    if puppet_git_sha == github_sha and puppet_success is True:
                        pp_match = "Y"
                    else:
                        pp_match = "N"
            # else: branch not in github_refs, fall through to "-"

    if git_checksums is not None:
        known = git_checksums | {puppet_git_sha or ""}
        known.update(ref.get("sha") or "" for ref in (github_refs or {}).values())
        if puppet_git_sha:
            pp_sha = abbreviate_checksum(puppet_git_sha, known=known)
        if pp_exp != "-":
            pp_exp = abbreviate_checksum(github_sha, known=known)

    # HEALTHY: pp_match AND TC_ACT < 1 hour
    healthy = "-"
    tc_act_s = None
    if tc_data:
        last_date_active = tc_data.get("last_date_active")
        if last_date_active:
            try:
                last_active_dt = dt.datetime.fromisoformat(last_date_active)
                if last_active_dt.tzinfo is None:
                    last_active_dt = last_active_dt.replace(tzinfo=dt.UTC)
                tc_act_s = max(int((dt.datetime.now(dt.UTC) - last_active_dt).total_seconds()), 0)
            except (ValueError, AttributeError):
                pass

    # HEALTHY: PP_MATCH=Y AND TC_ACT < 1 hour
    # (Now applies to both override and non-override hosts since PP_MATCH can be computed for both)
    if pp_match == "-":
        healthy = "-"
    else:
        healthy = "N"
        if pp_match == "Y" and tc_act_s is not None and tc_act_s < 3600:
            healthy = "Y"

    # Narrow legacy positives: a successful revision/activity comparison alone
    # cannot establish that Puppet used the deployed vault. Keep PP_MATCH as a
    # revision-only signal. Windows uses its own pool-hash contract below.
    if os_type != "W" and healthy == "Y":
        healthy = vault_checksum_match(observed)

    # Windows hosts don't run Puppet the same way; suppress pp_last,
    # but try to compute PP_EXP/PP_MATCH from windows_pools hash data.
    if os_type == "W":
        pp_last = "-"
        if windows_pools and role and role not in ("-", "?", "missing"):
            for pool_name, pool_data in windows_pools.items():
                if pool_name.replace("-", "") == role:
                    pool_hash = pool_data.get("hash", "")
                    if pool_hash:
                        pp_exp = pool_hash[:7]
                    if puppet_git_sha and pool_hash:
                        if puppet_git_sha.startswith(pool_hash) or pool_hash.startswith(
                            puppet_git_sha[:7]
                        ):
                            # puppet_success is always None for Windows (not reported);
                            # treat None as unknown (not a failure), only block on False
                            pp_match = "N" if puppet_success is False else "Y"
                        else:
                            pp_match = "N"
                    break
        else:
            pp_exp = "-"
            pp_match = "-"
        # Recompute healthy for Windows based on pp_match
        if pp_match != "-":
            healthy = "N"
            if pp_match == "Y" and tc_act_s is not None and tc_act_s < 3600:
                healthy = "Y"
        else:
            healthy = "-"

    # Add TaskCluster fields
    tc_quar = "-"
    tc_act = "-"
    tc_j_sf = "-"
    tc_ts_age = None
    # POOL: actual TC worker pool the host is registered in (ground truth from
    # gather-tc, which already applies WORKER_TYPE_OVERRIDE). Filter field.
    pool = (tc_data.get("worker_type") or "-") if tc_data else "-"

    if tc_data:
        # TC data scan age (for combined DATA column)
        tc_scan_ts = tc_data.get("ts")
        if tc_scan_ts:
            tc_ts_age = age_seconds(tc_scan_ts)

        # TC_QUAR: Quarantine status (only if quarantine time is in the future)
        quarantine_until = tc_data.get("quarantine_until")
        if quarantine_until:
            try:
                parsed = dt.datetime.fromisoformat(quarantine_until)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt.UTC)
                now = dt.datetime.now(dt.UTC)
                if parsed > now:
                    tc_quar = "YES"
            except (ValueError, AttributeError):
                pass

        # Calculate ages relative to scan time, not current time
        scan_ts = tc_data.get("ts")

        # TC_ACT: Last date active (relative to now, so it ages continuously)
        last_date_active = tc_data.get("last_date_active")
        if last_date_active:
            try:
                last_active_dt = dt.datetime.fromisoformat(last_date_active)
                if last_active_dt.tzinfo is None:
                    last_active_dt = last_active_dt.replace(tzinfo=dt.UTC)
                now = dt.datetime.now(dt.UTC)
                delta_s = max(int((now - last_active_dt).total_seconds()), 0)
                tc_act = humanize_duration(delta_s)
            except (ValueError, AttributeError):
                pass

        # TC_T_DUR: Task duration (completed) or time since start (in progress)
        task_started = tc_data.get("task_started")
        task_resolved = tc_data.get("task_resolved")
        if task_started and scan_ts:
            try:
                scan_dt = dt.datetime.fromisoformat(scan_ts)
                if scan_dt.tzinfo is None:
                    scan_dt = scan_dt.replace(tzinfo=dt.UTC)
                task_started_dt = dt.datetime.fromisoformat(task_started)
                if task_started_dt.tzinfo is None:
                    task_started_dt = task_started_dt.replace(tzinfo=dt.UTC)

                if task_resolved:
                    # Completed: show duration (resolved - started)
                    task_resolved_dt = dt.datetime.fromisoformat(task_resolved)
                    if task_resolved_dt.tzinfo is None:
                        task_resolved_dt = task_resolved_dt.replace(tzinfo=dt.UTC)
                    duration_s = max(int((task_resolved_dt - task_started_dt).total_seconds()), 0)
                    tc_j_sf = humanize_duration(duration_s)
                else:
                    # In progress: show time since start with trailing dash
                    start_age_s = max(int((scan_dt - task_started_dt).total_seconds()), 0)
                    tc_j_sf = f"{humanize_duration(start_age_s)} -"
            except (ValueError, AttributeError):
                pass

    # DATA: Combined audit/tc ages (use minutes as minimum unit)
    audit_age = age_seconds(record.get("ts", "?"))
    audit_str = humanize_duration(audit_age, min_unit="m") if audit_age is not None else "-"
    tc_str = humanize_duration(tc_ts_age, min_unit="m") if tc_ts_age is not None else "-"
    data = f"{audit_str}/{tc_str}"

    uptime_s = observed.get("uptime_s")
    uptime: str = humanize_duration(uptime_s if isinstance(uptime_s, int) else None)

    note = notes_data.get(host, "-") if notes_data else "-"

    # Dict values are strings at runtime (validated by tests), but type checker
    # sees some as potentially Any due to dict.get() returning Any type
    return {  # type: ignore[invalid-return-type]
        "status": "OK",
        **diagnostic_row_values(record),
        "host": display_host,
        "uptime": uptime,
        "override": override_state,
        "role": role,
        "os": os_type,
        "sha": sha,
        "vlt_sha": vault_sha,
        "ovr_branch": ovr_branch,
        "ovr_wt": ovr_wt,
        "ovr_sha_full": sha_full,
        "vlt_sha_full": vault_sha_full,
        "vlt_mnemonic": vlt_mnemonic,
        "vlt_symlink": vlt_symlink,
        "mtime": str(mtime),
        "err": "-",
        "tc_quar": tc_quar,
        "tc_act": tc_act,
        "tc_j_sf": tc_j_sf,
        "pp_last": pp_last,
        "pp_sha": pp_sha,
        "pp_exp": pp_exp,
        "pp_match": pp_match,
        "healthy": healthy,
        "pool": pool,
        "wt_ovr": wt_ovr,
        "data": data,
        "note": note,
    }


def _build_legacy_row_values(
    host: str,
    record: dict[str, Any] | None,
    *,
    last_ok: dict[str, Any] | None = None,
    tc_data: dict[str, Any] | None = None,
    fqdn_suffix: str | None = None,
    sha_cache: ShaInfoCache | None = None,
    github_refs: dict[str, dict[str, Any]] | None = None,
    windows_pools: dict[str, dict[str, Any]] | None = None,
    notes_data: dict[str, str] | None = None,
    git_checksums: set[str] | None = None,
) -> dict[str, str]:
    """Build string values for a monitor row."""
    # Strip common FQDN suffix if provided
    display_host = host
    if fqdn_suffix and host.endswith(fqdn_suffix):
        display_host = host[: -len(fqdn_suffix)]

    note = notes_data.get(host, "-") if notes_data else "-"

    if record is None:
        tc_str = "-"
        pool = "-"
        if tc_data:
            tc_ts = tc_data.get("ts")
            if tc_ts and isinstance(tc_ts, str):
                tc_str = humanize_duration(age_seconds(tc_ts), min_unit="m")
            pool = tc_data.get("worker_type") or "-"
        return {
            "status": "UNK",
            **diagnostic_row_values(None),
            "host": display_host,
            "uptime": "?",
            "override": "?",
            "role": "?",
            "os": "?",
            "sha": "?",
            "vlt_sha": "?",
            "ovr_branch": "",
            "ovr_wt": "",
            "ovr_sha_full": "",
            "vlt_sha_full": "",
            "vlt_mnemonic": "",
            "vlt_symlink": "",
            "mtime": "?",
            "err": "?",
            "tc_quar": "-",
            "tc_act": "-",
            "tc_j_sf": "-",
            "pp_last": "?",
            "pp_sha": "?",
            "pp_exp": "?",
            "pp_match": "?",
            "healthy": "?",
            "pool": pool,
            "wt_ovr": "-",
            "data": f"?/{tc_str}",
            "note": note,
        }

    if not record.get("ok"):
        err = record.get("error") or record.get("stderr") or "error"
        if last_ok and last_ok.get("ok"):
            values = build_ok_row_values(
                host,
                last_ok,
                tc_data=tc_data,
                fqdn_suffix=fqdn_suffix,
                sha_cache=sha_cache,
                github_refs=github_refs,
                windows_pools=windows_pools,
                notes_data=notes_data,
                git_checksums=git_checksums,
            )
            values["status"] = "FAIL"
            values.update(diagnostic_row_values(last_ok, latest_failed=True))
            values["err"] = err
            return values
        tc_str = "-"
        pool = "-"
        if tc_data:
            tc_ts = tc_data.get("ts")
            if tc_ts and isinstance(tc_ts, str):
                tc_str = humanize_duration(age_seconds(tc_ts), min_unit="m")
            pool = tc_data.get("worker_type") or "-"
        audit_str = "-"
        return {
            "status": "FAIL",
            **diagnostic_row_values(record),
            "host": display_host,
            "uptime": "-",
            "override": "-",
            "role": "-",
            "os": "-",
            "sha": "-",
            "vlt_sha": "-",
            "ovr_branch": "",
            "ovr_wt": "",
            "ovr_sha_full": "",
            "vlt_sha_full": "",
            "vlt_mnemonic": "",
            "vlt_symlink": "",
            "mtime": "-",
            "err": err,
            "tc_quar": "-",
            "tc_act": "-",
            "tc_j_sf": "-",
            "pp_last": "-",
            "pp_sha": "-",
            "pp_exp": "-",
            "pp_match": "-",
            "healthy": "-",
            "pool": pool,
            "wt_ovr": "-",
            "data": f"{audit_str}/{tc_str}",
            "note": note,
        }

    return build_ok_row_values(
        host,
        record,
        tc_data=tc_data,
        fqdn_suffix=fqdn_suffix,
        sha_cache=sha_cache,
        github_refs=github_refs,
        windows_pools=windows_pools,
        notes_data=notes_data,
        git_checksums=git_checksums,
    )


def resolve_last_ok_ts(
    record: dict[str, Any] | None, *, last_ok: dict[str, Any] | None
) -> str | None:
    """Resolve the timestamp to use for LAST_OK field coloring."""
    if record is None:
        return None
    if record.get("ok"):
        return record.get("ts")
    if last_ok and last_ok.get("ok"):
        return last_ok.get("ts")
    return record.get("ts")


def load_latest_records(
    conn: sqlite3.Connection, *, hosts: list[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load the latest matching audit record per host.

    Reads from SQLite host_observations table.
    """
    from ...db import get_latest_host_observations

    return get_latest_host_observations(conn, hosts)


def load_tc_worker_data_from_db(
    conn: sqlite3.Connection, *, hosts: list[str]
) -> dict[str, dict[str, Any]]:
    """Load latest TC worker data from SQLite, keyed by short hostname.

    Args:
        conn: Database connection
        hosts: List of hostnames to query

    Returns:
        Dict mapping short hostname to most recent worker record
    """
    from ...db import get_latest_tc_workers

    raw = get_latest_tc_workers(conn, hosts)
    # Re-key by short hostname to match existing consumer expectations
    return {strip_fqdn(host): data for host, data in raw.items()}


def load_github_refs_from_db(
    conn: sqlite3.Connection,
) -> dict[str, dict[str, Any]]:
    """Load latest GitHub ref data from SQLite.

    Args:
        conn: Database connection

    Returns:
        Dict mapping 'owner/repo:branch' to most recent ref record
    """
    from ...db import get_latest_github_refs

    return get_latest_github_refs(conn)


def load_windows_pools_from_db(
    conn: sqlite3.Connection,
) -> dict[str, dict[str, Any]]:
    """Load latest Windows pool hash data from SQLite.

    Args:
        conn: Database connection

    Returns:
        Dict mapping pool_name to most recent pool record
    """
    from ...db import get_latest_windows_pools

    return get_latest_windows_pools(conn)


def tail_audit_log(
    conn: sqlite3.Connection,
    *,
    hosts: list[str],
    latest: dict[str, dict[str, Any]] | None = None,
    poll_interval_s: float = 0.5,
) -> Iterable[dict[str, Any]]:
    """Yield matching host observation records as they appear in SQLite.

    Polls the database for new records since the last seen timestamp.
    """
    from ...db import get_observations_since

    last_ts = ""
    if latest:
        for record in latest.values():
            ts = record.get("ts", "")
            last_ts = max(last_ts, ts)

    while True:
        new_records = get_observations_since(conn, hosts=hosts, after_ts=last_ts)
        for record in new_records:
            ts = record.get("ts", "")
            last_ts = max(last_ts, ts)
            yield record
        if not new_records:
            time.sleep(poll_interval_s)


class AuditLogTailer:
    """Non-blocking tailer for host observations via SQLite polling."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        hosts: list[str],
    ) -> None:
        self.conn = conn
        self.hosts = hosts
        self._buffer: list[tuple[int, dict[str, Any]]] = []

        # Initialize high-water mark using max rowid for these hosts
        from ...db import get_max_observation_rowid

        self._last_rowid = get_max_observation_rowid(conn, hosts=hosts)

    def poll(self) -> dict[str, Any] | None:
        """Return one new record if available; otherwise None."""
        if not self._buffer:
            from ...db import get_observations_since_rowid

            # Commit to end any stale read transaction and see latest writes
            self.conn.commit()
            self._buffer = get_observations_since_rowid(
                self.conn, hosts=self.hosts, after_rowid=self._last_rowid
            )

        if not self._buffer:
            return None

        rowid, record = self._buffer.pop(0)
        self._last_rowid = rowid
        return record


def diagnostic_row_values(
    record: dict[str, Any] | None,
    *,
    latest_failed: bool = False,
) -> dict[str, str]:
    """String row/query contract shared by CLI, TUI and web."""
    signals = recorded_signals(record, latest_failed=latest_failed)
    parts = []
    for disk in signals["disks"]:
        text = "?" if disk["free_gib"] is None else f"{disk['free_gib']:g}GiB"
        if disk["free_pct"] is not None:
            text += f"({disk['free_pct']:g}%)"
        parts.append(f"{disk['path']}:{text}")
    details = " ".join(parts)
    prefix = signals["disk_status"].upper()
    return {
        "gwhc_worker": signals["worker_status"],
        "gwhc_disk": f"{prefix} {details}".strip(),
        "gwhc_disk_alert": signals["disk_status"],
        "gwhc_age": humanize_duration(signals["age_seconds"], min_unit="m"),
        "gwhc_ts": signals["observation_ts"] or "-",
        "gwhc_source": signals["source"],
    }


def build_row_values(
    host: str,
    record: dict[str, Any] | None,
    *,
    last_ok: dict[str, Any] | None = None,
    tc_data: dict[str, Any] | None = None,
    fqdn_suffix: str | None = None,
    sha_cache: ShaInfoCache | None = None,
    github_refs: dict[str, dict[str, Any]] | None = None,
    windows_pools: dict[str, dict[str, Any]] | None = None,
    notes_data: dict[str, str] | None = None,
    git_checksums: set[str] | None = None,
    verification: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Keep legacy fallback rows while evaluating new signals from latest evidence."""
    from .verification import evaluate_host

    values = _build_legacy_row_values(
        host,
        record,
        last_ok=last_ok,
        tc_data=tc_data,
        fqdn_suffix=fqdn_suffix,
        sha_cache=sha_cache,
        github_refs=github_refs,
        windows_pools=windows_pools,
        notes_data=notes_data,
        git_checksums=git_checksums,
    )
    result = verification or evaluate_host(
        record,
        now=dt.datetime.now(dt.UTC),
        refs=github_refs,
        sha_cache=sha_cache,
        tc_record=tc_data,
    )
    # A retained TC record must not turn a failed lookup or an old observation
    # into a current activity verdict. Legacy records without lookup metadata
    # remain usable while their TC observation is fresh.
    tc_fresh = result["freshness"]["tc_observation"]["state"] == "fresh"
    lookup = result["components"]["tc_lookup"]["provenance"]
    status = lookup.get("lookup_status")
    linked = status is None or (
        status == "success"
        and lookup.get("successful_observation_ts") == (tc_data or {}).get("ts")
        and lookup.get("successful_observation_ts") is not None
    )
    activity_known = result["freshness"]["tc_activity"]["state"] != "unknown"
    historical_lookup = lookup.get("resolution_source") == "historical_worker_identity"
    if values["pp_match"] == "Y" and (
        not tc_fresh or not linked or not activity_known or historical_lookup
    ):
        source = record if record and record.get("ok") else last_ok
        observed = (source or {}).get("observed") or {}
        vault_mismatch = (
            observed.get("os_type") != "Windows" and vault_checksum_match(observed) == "N"
        )
        if not vault_mismatch:
            values["healthy"] = "-"
    values.update(verification_row_values(result))
    return values


def verification_row_values(result: dict[str, Any]) -> dict[str, str]:
    """Project the shared evaluator into queryable strings without changing policy."""
    configuration, components = result["configuration"], result["components"]
    reasons = list(configuration["reasons"])
    for name in ("puppet", "revision", "override", "vault"):
        component = components[name]
        if component["state"] in ("failed", "mismatch"):
            reasons.append(f"{name}:{component['state']}")
        reasons.extend(
            f"{name}:{reason}"
            for reason in component["reasons"]
            if reason not in configuration["reasons"]
        )
    ages = [
        result["freshness"][name]["age_seconds"]
        for name in ("host", "capture", "puppet", "override", "vault", "reference")
    ]
    age = max(ages) if all(value is not None for value in ages) else None
    return {
        "config": configuration["state"],
        "verify_why": ";".join(dict.fromkeys(reasons)) or "-",
        "verify_age": humanize_duration(int(age) if age is not None else None, min_unit="m"),
        "activity": components["activity"]["state"],
        "activity_reasons": ";".join(components["activity"]["reasons"]) or "-",
        "puppet_result": components["puppet"]["state"],
        "revision_match": components["revision"]["state"],
        "override_match": components["override"]["state"],
        "vault_match": components["vault"]["state"],
        "tc_lookup": components["tc_lookup"]["state"],
        "workload": components["workload"]["state"],
        "host_fresh": result["freshness"]["host"]["state"],
        "reference_fresh": result["freshness"]["reference"]["state"],
        "tc_fresh": result["freshness"]["tc_observation"]["state"],
    }
