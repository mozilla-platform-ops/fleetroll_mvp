"""Text rendering and layout for monitor command."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .data import build_row_values, compact_duration, parse_duration, strip_fqdn
from .uptime import format_uptime

if TYPE_CHECKING:
    from .cache import ShaInfoCache


def clip_cell(value: str, width: int) -> str:
    """Clip and pad a cell to width using ASCII ellipsis."""
    if width <= 0:
        return ""
    if len(value) <= width:
        return value.ljust(width)
    if width <= 3:
        return value[:width]
    return f"{value[: width - 3]}..."


def register_checksum_observations(
    sha_cache: ShaInfoCache | None,
    *,
    latest: dict[str, dict[str, Any]],
    latest_ok: dict[str, dict[str, Any]],
    github_refs: dict[str, dict[str, Any]] | None = None,
) -> set[str]:
    """Include the unfiltered observation population in checksum uniqueness checks."""
    git_checksums = {
        record.get("observed", {}).get("puppet_git_sha")
        for records in (latest, latest_ok)
        for record in records.values()
        if record.get("observed", {}).get("puppet_git_sha")
    }
    git_checksums.update(ref["sha"] for ref in (github_refs or {}).values() if ref.get("sha"))
    if sha_cache is not None:
        sha_cache.git_checksums.update(git_checksums)
        sha_cache.register_override_checksums(
            record.get("observed", {}).get("override_sha256", "") or ""
            for records in (latest, latest_ok)
            for record in records.values()
        )
        sha_cache.register_vault_checksums(
            record.get("observed", {}).get("vault_sha256", "") or ""
            for records in (latest, latest_ok)
            for record in records.values()
        )
        return sha_cache.git_checksums
    return git_checksums


def override_cell_parts(value: str, *, checksum: str | None = None) -> tuple[str, str, str]:
    """Return the complete branch, abbreviated checksum, and optional pool marker."""
    marker = "*wt" if value.endswith(" *wt") else ""
    core = value.removesuffix(" *wt")
    branch, separator, raw_checksum = core.rpartition(" (")
    if not separator or not raw_checksum.endswith(")"):
        return "", checksum if checksum is not None else core[:4], marker
    checksum = checksum if checksum is not None else raw_checksum[:-1][:4]
    return branch, checksum, marker


def format_override_cell(value: str, *, checksum: str | None = None, worker_type: str = "") -> str:
    """Drop checksum parentheses while retaining the complete branch name."""
    branch, checksum, _marker = override_cell_parts(value, checksum=checksum)
    return "  ".join(
        part for part in (branch, f"wt:{worker_type}" if worker_type else "", checksum) if part
    )


def expand_override_worker_type(
    value: str, *, checksum: str | None, worker_type: str, full_worker_type: str, width: int
) -> str:
    """Use spare cell space to show more of an abbreviated worker type."""
    if not worker_type.startswith("…-") or not full_worker_type:
        return worker_type
    spare = max(
        width - len(format_override_cell(value, checksum=checksum, worker_type=worker_type)), 0
    )
    available = len(worker_type) + spare
    if len(full_worker_type) <= available:
        return full_worker_type
    return "…" + full_worker_type[-(available - 1) :]


def vault_cell_parts(value: str, *, checksum: str | None = None) -> tuple[str, str, str]:
    """Return abbreviated checksum and full mnemonic/symlink names."""
    raw_checksum, _, rest = value.partition(" ")
    mnemonic, separator, symlink = rest.partition(" (")
    return (
        checksum if checksum is not None else raw_checksum[:4],
        mnemonic,
        symlink[:-1] if separator and symlink.endswith(")") else "",
    )


def format_vault_cell(value: str, *, checksum: str | None = None) -> str:
    """Remove vault-name parentheses and shorten only the checksum."""
    checksum, mnemonic, symlink = vault_cell_parts(value, checksum=checksum)
    return " ".join(
        part for part in (checksum, mnemonic, f"↪ {symlink}" if symlink else "") if part
    )


def format_data_cell(value: str) -> str:
    """Compact audit/TC ages for display while preserving missing source positions."""
    parts = [
        part if part in ("-", "?") else compact_duration(parse_duration(part), min_unit="m")
        for part in value.split("/")
    ]
    if len(parts) == 2 and parts[0] == parts[1]:
        return parts[0]
    return "/".join(parts)


def render_cell_text(
    col_name: str,
    value: str,
    width: int,
    *,
    include_marker: bool = True,
    override_checksum: str | None = None,
    vault_checksum: str | None = None,
    override_worker_type: str = "",
    override_worker_type_full: str = "",
) -> str:
    """Render a padded cell for a column."""
    if col_name == "uptime" and include_marker:
        return clip_cell(format_uptime(parse_duration(value)), width)
    if col_name == "data" and include_marker:
        return clip_cell(format_data_cell(value), width)
    if col_name == "sha" and include_marker:
        override_worker_type = expand_override_worker_type(
            value,
            checksum=override_checksum,
            worker_type=override_worker_type,
            full_worker_type=override_worker_type_full,
            width=width,
        )
        return clip_cell(
            format_override_cell(
                value, checksum=override_checksum, worker_type=override_worker_type
            ),
            width,
        )
    if col_name == "vlt_sha" and include_marker:
        return clip_cell(format_vault_cell(value, checksum=vault_checksum), width)
    if include_marker and col_name == "role" and width >= 2:
        return clip_cell(f"# {value}", width)
    return clip_cell(value, width)


def render_row_cells(
    values: dict[str, str],
    *,
    columns: list[str],
    widths: dict[str, int],
    include_marker: bool = True,
    override_checksum: str | None = None,
    vault_checksum: str | None = None,
    override_worker_type: str = "",
    override_worker_type_full: str = "",
) -> list[str]:
    """Render padded cell strings for a row."""
    return [
        render_cell_text(
            col,
            values[col],
            widths[col],
            include_marker=include_marker,
            override_checksum=override_checksum,
            vault_checksum=vault_checksum,
            override_worker_type=override_worker_type,
            override_worker_type_full=override_worker_type_full,
        )
        for col in columns
    ]


def compute_columns_and_widths(
    *,
    hosts: list[str],
    latest: dict[str, dict[str, Any]],
    latest_ok: dict[str, dict[str, Any]] | None = None,
    tc_data: dict[str, dict[str, Any]] | None = None,
    max_width: int,
    cap_widths: bool = True,
    sep_len: int = 1,
    fqdn_suffix: str | None = None,
    sha_cache: ShaInfoCache | None = None,
    github_refs: dict[str, dict[str, Any]] | None = None,
    windows_pools: dict[str, dict[str, Any]] | None = None,
    notes_data: dict[str, str] | None = None,
    verifications: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[str], dict[str, int]]:
    """Compute columns and widths that fit within max_width."""
    columns = [
        "host",
        "os",
        "role",
        "vlt_sha",
        "sha",
        "uptime",
        "pp_last",
        "pp_exp",
        "pp_sha",
        "pp_match",
        "tc_act",
        "tc_j_sf",
        "tc_quar",
        "data",
        "healthy",
        "config",
        "activity",
        "verify_age",
        "verify_why",
        "gwhc_worker",
        "gwhc_disk",
        "gwhc_age",
        "note",
    ]
    labels = {
        "host": "HOST",
        "uptime": "UPTIME",
        "role": "ROLE",
        "os": "OS",
        "sha": "OVERRIDE",
        "vlt_sha": "VLT_SHA",
        "note": "NOTE",
        "tc_quar": "TC_QUAR",
        "tc_act": "TC_ACT",
        "tc_j_sf": "TC_T_DUR",
        "pp_last": "PP_LAST",
        "pp_exp": "PP_EXP",
        "pp_sha": "PP_SHA",
        "pp_match": "PP_MATCH",
        "healthy": "HEALTHY",
        "config": "CONFIG",
        "activity": "ACTIVITY",
        "verify_age": "VERIFY_AGE",
        "verify_why": "VERIFY_WHY",
        "data": "DATA",
        "gwhc_worker": "GW_RUN",
        "gwhc_disk": "DISK",
        "gwhc_age": "GWHC_AGE",
    }
    caps = {
        "host": 80,
        "uptime": 7,
        "role": 40,
        "os": 1,
        "vlt_sha": 40,
        "note": 20,
        "tc_quar": 8,
        "tc_act": 12,
        "tc_j_sf": 20,
        "pp_last": 12,
        "pp_match": 8,
        "healthy": 7,
        "config": 12,
        "activity": 10,
        "verify_age": 12,
        "verify_why": 80,
        "data": 7,
        "gwhc_worker": 7,
        "gwhc_disk": 80,
        "gwhc_age": 8,
    }
    if cap_widths and max_width > 0:
        caps["host"] = min(caps["host"], max_width)
        caps["role"] = min(80, max_width)
    widths = {col: len(labels[col]) for col in columns}
    widths["uptime"] = 7
    tc_data = tc_data or {}
    git_checksums = register_checksum_observations(
        sha_cache, latest=latest, latest_ok=latest_ok or {}, github_refs=github_refs
    )
    for host in hosts:
        short_host = strip_fqdn(host)
        values = build_row_values(
            host,
            latest.get(host),
            verification=(verifications or {}).get(host),
            last_ok=latest_ok.get(host) if latest_ok else None,
            tc_data=tc_data.get(short_host),
            fqdn_suffix=fqdn_suffix,
            sha_cache=sha_cache,
            github_refs=github_refs,
            windows_pools=windows_pools,
            notes_data=notes_data,
            git_checksums=git_checksums,
        )
        for col in columns:
            if col == "uptime":
                continue
            value = format_data_cell(values[col]) if col == "data" else values[col]
            if col == "sha":
                checksum = (
                    sha_cache.abbreviate_override(values["ovr_sha_full"])
                    if sha_cache is not None and values.get("ovr_sha_full")
                    else None
                )
                wt = values.get("ovr_wt", "")
                value = format_override_cell(
                    value,
                    checksum=checksum,
                    worker_type=sha_cache.abbreviate_worker_type(wt) if sha_cache and wt else wt,
                )
            if col == "vlt_sha":
                checksum = (
                    sha_cache.abbreviate_vault(values["vlt_sha_full"])
                    if sha_cache is not None and values.get("vlt_sha_full")
                    else None
                )
                value = format_vault_cell(value, checksum=checksum)
            widths[col] = max(widths[col], len(value))
    if cap_widths:
        for col in columns:
            if col in ("sha", "vlt_sha", "pp_sha", "pp_exp"):
                continue
            widths[col] = min(widths[col], caps[col])

    if max_width <= 0:
        return columns, widths

    drop_order = [
        "note",
        "verify_why",
        "verify_age",
        "activity",
        "config",
        "gwhc_age",
        "gwhc_disk",
        "gwhc_worker",
        "vlt_sha",
        "sha",
        "role",
        "os",
        "uptime",
        "pp_exp",
        "tc_quar",
        "tc_j_sf",
        "tc_act",
        "data",
    ]
    while True:
        separators = (len(columns) - 1) * sep_len
        total = sum(widths[col] for col in columns) + separators
        if total <= max_width:
            return columns, widths
        for drop in drop_order:
            if drop in columns and len(columns) > 2:
                columns.remove(drop)
                widths.pop(drop, None)
                break
        else:
            break

    if "host" in widths and max_width > 0:
        fixed = sum(widths[col] for col in columns if col != "host")
        separators = (len(columns) - 1) * sep_len
        host_width = max_width - fixed - separators
        if cap_widths:
            widths["host"] = min(caps["host"], max(host_width, 0))
        else:
            widths["host"] = max(host_width, 0)
    return columns, widths


def format_monitor_row(
    host: str,
    record: dict[str, Any] | None,
    *,
    last_ok: dict[str, Any] | None = None,
    tc_data: dict[str, Any] | None = None,
    columns: list[str],
    widths: dict[str, int],
    col_sep: str = " ",
    fqdn_suffix: str | None = None,
    sha_cache: ShaInfoCache | None = None,
    github_refs: dict[str, dict[str, Any]] | None = None,
    windows_pools: dict[str, dict[str, Any]] | None = None,
    notes_data: dict[str, str] | None = None,
    verifications: dict[str, dict[str, Any]] | None = None,
    git_checksums: set[str] | None = None,
) -> str:
    """Format a single table row for a host."""
    values = build_row_values(
        host,
        record,
        verification=(verifications or {}).get(host),
        last_ok=last_ok,
        tc_data=tc_data,
        fqdn_suffix=fqdn_suffix,
        sha_cache=sha_cache,
        github_refs=github_refs,
        windows_pools=windows_pools,
        notes_data=notes_data,
        git_checksums=(
            git_checksums
            if git_checksums is not None
            else sha_cache.git_checksums
            if sha_cache is not None
            else set()
        ),
    )
    override_checksum = (
        sha_cache.abbreviate_override(values["ovr_sha_full"])
        if sha_cache is not None and values.get("ovr_sha_full")
        else None
    )
    vault_checksum = (
        sha_cache.abbreviate_vault(values["vlt_sha_full"])
        if sha_cache is not None and values.get("vlt_sha_full")
        else None
    )
    wt = values.get("ovr_wt", "")
    override_worker_type = sha_cache.abbreviate_worker_type(wt) if sha_cache and wt else wt
    parts = [
        render_cell_text(
            col,
            values[col],
            widths[col],
            include_marker=(col in ("uptime", "data", "sha", "vlt_sha")),
            override_checksum=override_checksum,
            vault_checksum=vault_checksum,
            override_worker_type=override_worker_type,
            override_worker_type_full=wt,
        )
        for col in columns
    ]
    return col_sep.join(parts)


def render_monitor_lines(
    *,
    hosts: list[str],
    latest: dict[str, dict[str, Any]],
    latest_ok: dict[str, dict[str, Any]] | None = None,
    tc_data: dict[str, dict[str, Any]] | None = None,
    max_width: int,
    cap_widths: bool = True,
    col_sep: str = " ",
    start: int = 0,
    limit: int | None = None,
    fqdn_suffix: str | None = None,
    sha_cache: ShaInfoCache | None = None,
    github_refs: dict[str, dict[str, Any]] | None = None,
    windows_pools: dict[str, dict[str, Any]] | None = None,
    notes_data: dict[str, str] | None = None,
    verifications: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, list[str]]:
    """Render monitor header + lines in the provided host order."""
    tc_data = tc_data or {}
    git_checksums = register_checksum_observations(
        sha_cache, latest=latest, latest_ok=latest_ok or {}, github_refs=github_refs
    )
    columns, widths = compute_columns_and_widths(
        hosts=hosts,
        latest=latest,
        latest_ok=latest_ok,
        tc_data=tc_data,
        max_width=max_width,
        cap_widths=cap_widths,
        sep_len=len(col_sep),
        fqdn_suffix=fqdn_suffix,
        sha_cache=sha_cache,
        github_refs=github_refs,
        windows_pools=windows_pools,
        notes_data=notes_data,
        verifications=verifications,
    )
    labels = {
        "host": "HOST",
        "uptime": "UPTIME",
        "role": "ROLE",
        "os": "OS",
        "sha": "OVERRIDE",
        "vlt_sha": "VLT_SHA",
        "note": "NOTE",
        "tc_quar": "TC_QUAR",
        "tc_act": "TC_ACT",
        "tc_j_sf": "TC_T_DUR",
        "pp_last": "PP_LAST",
        "pp_exp": "PP_EXP",
        "pp_sha": "PP_SHA",
        "pp_match": "PP_MATCH",
        "healthy": "HEALTHY",
        "config": "CONFIG",
        "activity": "ACTIVITY",
        "verify_age": "VERIFY_AGE",
        "verify_why": "VERIFY_WHY",
        "data": "DATA",
        "gwhc_worker": "GW_RUN",
        "gwhc_disk": "DISK",
        "gwhc_age": "GWHC_AGE",
    }
    header_parts = [clip_cell(labels[col], widths[col]) for col in columns]
    header = col_sep.join(header_parts)

    if limit is None:
        host_slice = hosts[start:]
    else:
        host_slice = hosts[start : start + limit]
    lines = [
        format_monitor_row(
            host,
            latest.get(host),
            last_ok=latest_ok.get(host) if latest_ok else None,
            tc_data=tc_data.get(strip_fqdn(host)),
            columns=columns,
            widths=widths,
            col_sep=col_sep,
            fqdn_suffix=fqdn_suffix,
            sha_cache=sha_cache,
            github_refs=github_refs,
            windows_pools=windows_pools,
            notes_data=notes_data,
            git_checksums=git_checksums,
            verifications=verifications,
        )
        for host in host_slice
    ]
    return header, lines
