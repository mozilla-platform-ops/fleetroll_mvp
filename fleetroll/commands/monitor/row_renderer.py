"""Row rendering for the monitor display."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .curses_colors import CursesColors
    from .viewport import HorizontalViewport

from .data import age_seconds, build_row_values, parse_duration, resolve_last_ok_ts, strip_fqdn
from .formatting import (
    expand_override_worker_type,
    override_cell_parts,
    render_row_cells,
    vault_cell_parts,
)


class RowRenderer:
    """Renders individual host rows for the monitor display.

    This class encapsulates the complex row rendering logic, including:
    - Computing all render data (timestamps, colors, states)
    - Column-specific coloring (DATA, TC_ACT, PP_LAST, etc.)
    - Categorical coloring (role markers, SHA prefixes, vault humanhash)
    """

    def __init__(
        self,
        *,
        safe_addstr: Callable[[int, int, str, int], None],
        colors: CursesColors,
    ) -> None:
        """Initialize the row renderer.

        Args:
            safe_addstr: Callable to write text to screen (row, col, text, attr)
            colors: CursesColors instance for color attributes
        """
        self.safe_addstr = safe_addstr
        self.colors = colors

    def compute_row_render_data(
        self,
        host: str,
        *,
        latest: dict[str, dict[str, Any]],
        latest_ok: dict[str, dict[str, Any]],
        tc_data: dict[str, dict[str, Any]],
        fqdn_suffix: str | None,
        sha_cache,
        github_refs: dict[str, dict[str, Any]],
        windows_pools: dict[str, dict[str, Any]] | None = None,
        notes_data: dict[str, str] | None = None,
        git_checksums: set[str] | None = None,
        verification: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compute all data needed to render a single host row.

        Args:
            host: Hostname to render
            latest: Latest audit records by hostname
            latest_ok: Latest successful audit records by hostname
            tc_data: TaskCluster worker data by short hostname
            fqdn_suffix: Optional common FQDN suffix
            sha_cache: Optional SHA cache
            github_refs: GitHub reference data

        Returns:
            Dictionary containing:
            - values: Cell values from build_row_values()
            - ts_value: Timestamp for coloring DATA column
            - tc_ts_value: TC timestamp for coloring
            - tc_worker_data: TC worker data dict
            - tc_act_s: TC last active in seconds for coloring
            - tc_task_state: TaskCluster task state for coloring TC_T_DUR
            - pp_age_s: Puppet age in seconds for coloring
            - pp_failed: Whether puppet run failed
        """
        short_host = strip_fqdn(host)
        tc_worker_data = tc_data.get(short_host)
        values = build_row_values(
            host,
            latest.get(host),
            verification=verification,
            last_ok=latest_ok.get(host),
            tc_data=tc_worker_data,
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
        ts_value = resolve_last_ok_ts(latest.get(host), last_ok=latest_ok.get(host))
        tc_ts_value = tc_worker_data.get("ts") if tc_worker_data else None
        # Calculate TC_ACT in seconds for coloring (relative to now, so it ages continuously)
        tc_act_s = None
        if tc_worker_data:
            last_date_active = tc_worker_data.get("last_date_active")
            if last_date_active:
                try:
                    last_active_dt = dt.datetime.fromisoformat(last_date_active)
                    if last_active_dt.tzinfo is None:
                        last_active_dt = last_active_dt.replace(tzinfo=dt.UTC)
                    tc_act_s = max(
                        int((dt.datetime.now(dt.UTC) - last_active_dt).total_seconds()), 0
                    )
                except (ValueError, AttributeError):
                    pass

        # Extract TC task state for coloring TC_T_DUR
        tc_task_state = tc_worker_data.get("task_state") if tc_worker_data else None

        # Calculate puppet data for coloring (relative to audit time)
        host_record = latest_ok.get(host) or latest.get(host) or {}
        observed = host_record.get("observed", {})
        pp_epoch = observed.get("puppet_last_run_epoch")
        pp_success = observed.get("puppet_success")
        pp_age_s = None
        if pp_epoch is not None:
            audit_ts = host_record.get("ts")
            if audit_ts:
                try:
                    audit_dt = dt.datetime.fromisoformat(audit_ts)
                    audit_epoch = int(audit_dt.timestamp())
                    pp_age_s = max(audit_epoch - pp_epoch, 0)
                except (ValueError, AttributeError):
                    pass

        return {
            "host": host,
            "values": values,
            "override_worker_type": (
                sha_cache.abbreviate_worker_type(values["ovr_wt"])
                if sha_cache is not None and values.get("ovr_wt")
                else values.get("ovr_wt", "")
            ),
            "override_checksum": (
                sha_cache.abbreviate_override(values["ovr_sha_full"])
                if sha_cache is not None and values.get("ovr_sha_full")
                else None
            ),
            "vault_checksum": (
                sha_cache.abbreviate_vault(values["vlt_sha_full"])
                if sha_cache is not None and values.get("vlt_sha_full")
                else None
            ),
            "ts_value": ts_value,
            "tc_ts_value": tc_ts_value,
            "tc_worker_data": tc_worker_data,
            "tc_act_s": tc_act_s,
            "tc_task_state": tc_task_state,
            "pp_age_s": pp_age_s,
            "pp_failed": pp_success is False,
        }

    def draw_host_row(
        self,
        row: int,
        *,
        render_data: dict[str, Any],
        columns: list[str],
        widths: dict[str, int],
        color_maps: dict[str, dict[str, int]],
        viewport: HorizontalViewport | None = None,
    ) -> None:
        """Draw a single host row with appropriate coloring.

        Args:
            row: Screen row number to draw at
            render_data: Pre-computed render data from compute_row_render_data()
            columns: Ordered list of columns to display
            widths: Column name to width mapping
            color_maps: Categorical color mappings (sha, vlt_sha, role)
        """
        values = render_data["values"]
        draw = viewport.wrap(self.safe_addstr) if viewport is not None else self.safe_addstr
        ts_value = render_data["ts_value"]
        tc_ts_value = render_data["tc_ts_value"]
        tc_act_s = render_data["tc_act_s"]
        tc_task_state = render_data["tc_task_state"]
        pp_age_s = render_data["pp_age_s"]
        pp_failed = render_data["pp_failed"]

        sha_colors = color_maps["sha"]
        vlt_sha_colors = color_maps["vlt_sha"]
        role_colors = color_maps["role"]

        row_cells = render_row_cells(
            values,
            columns=columns,
            widths=widths,
            override_checksum=render_data.get("override_checksum"),
            vault_checksum=render_data.get("vault_checksum"),
            override_worker_type=render_data.get("override_worker_type", ""),
            override_worker_type_full=values.get("ovr_wt", ""),
        )
        col = 0
        for col_name, cell in zip(columns, row_cells):
            if col_name != columns[0]:
                draw(row, col, " | ", 0)
                col += 3
            if col_name == "data":
                raw_parts = values["data"].split("/")
                audit_age_s = (
                    age_seconds(ts_value) if parse_duration(raw_parts[0]) is not None else None
                )
                tc_age_s = (
                    age_seconds(tc_ts_value)
                    if len(raw_parts) > 1 and parse_duration(raw_parts[1]) is not None
                    else None
                )
                if "/" in cell:
                    audit_text, tc_text = cell.split("/", 1)
                    draw(row, col, audit_text, self.colors.last_ok_attr(audit_age_s))
                    draw(row, col + len(audit_text), "/", 0)
                    draw(
                        row, col + len(audit_text) + 1, tc_text, self.colors.last_ok_attr(tc_age_s)
                    )
                else:
                    ages = [age for age in (audit_age_s, tc_age_s) if age is not None]
                    attr = self.colors.last_ok_attr(max(ages) if ages else None)
                    draw(row, col, cell, attr)
                col += len(cell)
                continue
            if col_name == "tc_act":
                # Apply color based on TC last active time
                attr = self.colors.tc_act_attr(tc_act_s)
                draw(row, col, cell, attr)
                col += len(cell)
                continue
            if col_name == "pp_last":
                attr = self.colors.pp_last_attr(pp_age_s, failed=pp_failed)
                draw(row, col, cell, attr)
                col += len(cell)
                continue
            if col_name == "pp_match":
                attr = self.colors.pp_match_attr(values.get("pp_match", "-"))
                draw(row, col, cell, attr)
                col += len(cell)
                continue
            if col_name == "config":
                attr = self.colors.ro_health_attr(
                    {"verified": "Y", "not_verified": "N"}.get(values.get("config", ""), "-")
                )
                draw(row, col, cell, attr)
                col += len(cell)
                continue
            if col_name == "gwhc_disk":
                attr = self.colors.ro_health_attr(
                    "N" if values.get("gwhc_disk_alert") == "alert" else "-"
                )
                draw(row, col, cell, attr)
                col += len(cell)
                continue
            if col_name == "healthy":
                attr = self.colors.ro_health_attr(values.get("healthy", "-"))
                draw(row, col, cell, attr)
                col += len(cell)
                continue
            if col_name == "tc_quar":
                attr = self.colors.tc_quar_attr(values.get("tc_quar", "-"))
                draw(row, col, cell, attr)
                col += len(cell)
                continue
            if col_name == "tc_j_sf":
                # Color TC_T_DUR based on task completion state
                attr = self.colors.tc_j_sf_attr(tc_task_state)
                draw(row, col, cell, attr)
                col += len(cell)
                continue
            if col_name == "note":
                note_val = values.get("note", "-")
                if (
                    note_val
                    and note_val != "-"
                    and self.colors.color_enabled
                    and self.colors.curses_mod
                ):
                    attr = self.colors.curses_mod.color_pair(5)  # YELLOW
                else:
                    attr = 0
            elif col_name == "uptime":
                attr = self.colors.uptime_attr(parse_duration(values.get("uptime", "-")))
            else:
                attr = 0
            if col_name == "role" and cell.startswith("# "):
                marker_attr = role_colors.get(values.get("role", ""), 0)
                role_text = cell[2:].rstrip()
                padding = " " * (len(cell) - len(role_text))
                draw(row, col, role_text, marker_attr)
                col += len(role_text)
                if padding:
                    draw(row, col, padding, 0)
                    col += len(padding)
            elif col_name == "sha":
                full_value = values.get("sha", "")
                if full_value not in ("-", "?"):
                    marker_attr = sha_colors.get(full_value, 0)
                    branch, checksum, _marker = override_cell_parts(
                        full_value, checksum=render_data.get("override_checksum")
                    )
                    wt = expand_override_worker_type(
                        full_value,
                        checksum=render_data.get("override_checksum"),
                        worker_type=render_data.get("override_worker_type", ""),
                        full_worker_type=values.get("ovr_wt", ""),
                        width=len(cell),
                    )
                    parts = [
                        (branch, marker_attr),
                        (f"wt:{wt}" if wt else "", marker_attr),
                        (checksum, 0 if branch or wt else marker_attr),
                    ]
                    offset = 0
                    for text, part_attr in parts:
                        if not text or offset >= len(cell):
                            continue
                        if offset:
                            draw(row, col + offset, "  ", 0)
                            offset += 2
                        visible = text[: max(len(cell) - offset, 0)]
                        if visible:
                            draw(row, col + offset, visible, part_attr)
                            offset += len(visible)
                    if offset < len(cell):
                        draw(row, col + offset, " " * (len(cell) - offset), 0)
                    col += len(cell)
                else:
                    draw(row, col, cell, attr)
                    col += len(cell)
            elif col_name == "vlt_sha":
                full_value = values.get("vlt_sha", "")
                checksum, mnemonic, symlink = vault_cell_parts(
                    full_value, checksum=render_data.get("vault_checksum")
                )
                parts = [
                    (checksum, 0),
                    (mnemonic, vlt_sha_colors.get(full_value, 0)),
                    (f"↪ {symlink}" if symlink else "", 0),
                ]
                offset = 0
                for text, part_attr in parts:
                    if not text or offset >= len(cell):
                        continue
                    if offset:
                        draw(row, col + offset, " ", 0)
                        offset += 1
                    visible = text[: max(len(cell) - offset, 0)]
                    if visible:
                        draw(row, col + offset, visible, part_attr)
                        offset += len(visible)
                if offset < len(cell):
                    draw(row, col + offset, " " * (len(cell) - offset), 0)
                col += len(cell)
            else:
                draw(row, col, cell, attr)
                col += len(cell)
