"""Header rendering for the monitor display."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import version as get_version
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .curses_colors import CursesColors
    from .viewport import HorizontalViewport

from .formatting import clip_cell, render_row_cells
from .types import os_filter_label

_SORT_INDICATORS = (" ↑", " ↓", " *")
_STALE_SUFFIX = " [stale]"
_OVERRIDES_BADGE = "[OVERRIDES]"


def _split_stale_suffix(text: str) -> tuple[str, str]:
    """Split off _STALE_SUFFIX from text end. Returns (main, stale_text)."""
    if text.endswith(_STALE_SUFFIX):
        return text[: -len(_STALE_SUFFIX)], _STALE_SUFFIX
    pos = text.rfind(" [freshness: ")
    if pos >= 0 and text.endswith("]"):
        return text[:pos], text[pos:]
    return text, ""


def _find_sort_indicator(text: str) -> tuple[int, int] | None:
    """Return (position, length) of the sort indicator in text, or None."""
    for ind in _SORT_INDICATORS:
        pos = text.find(ind)
        if pos >= 0:
            return pos, len(ind)
    return None


@dataclass
class HeaderInfo:
    """Display state parameters for header rendering.

    This dataclass bundles the display-state parameters needed for header rendering
    to avoid long parameter lists.

    Attributes:
        sort_field: Current sort field ("host", "role", or "ovr_bch")
        show_only_overrides: Whether override filter is active
        os_filter: OS filter value (None, "L", or "M")
        fqdn_suffix: Optional common FQDN suffix
        host_source: Source of host list (filename or identifier)
        total_hosts: Total number of hosts in the source
        log_size_warnings: List of log size warning strings
    """

    sort_field: str
    show_only_overrides: bool
    os_filter: str | None
    fqdn_suffix: str | None
    host_source: str
    total_hosts: int
    log_size_warnings: list[str]
    query_text: str = ""  # active /query string (empty means no query)


class HeaderRenderer:
    """Renders header sections (top banner and column labels) for the monitor display.

    This class encapsulates the complex header rendering logic, including:
    - Two-line vs single-line layout decisions
    - Colored sections (fleetroll brand, data sections, warnings)
    - Sort indicators and filter status
    - Pagination and scroll indicators
    """

    def __init__(
        self,
        *,
        safe_addstr: Callable[[int, int, str, int], None],
        colors: CursesColors,
    ) -> None:
        """Initialize the header renderer.

        Args:
            safe_addstr: Callable to write text to screen (row, col, text, attr)
            colors: CursesColors instance for color attributes
        """
        self.safe_addstr = safe_addstr
        self.colors = colors

    def draw_column_header(
        self,
        *,
        labels: dict[str, str],
        columns: list[str],
        widths: dict[str, int],
        header_row: int = 1,
        viewport: HorizontalViewport | None = None,
    ) -> None:
        """Render the column header labels with separators.

        Args:
            labels: Column name to label text mapping
            columns: Ordered list of columns to display
            widths: Column name to width mapping
            header_row: Row number for the column header (default 1)
        """
        # Colored asterisk attribute (yellow to stand out from magenta headers)
        draw = viewport.wrap(self.safe_addstr) if viewport is not None else self.safe_addstr
        asterisk_attr = self.colors.curses_mod.color_pair(2) if self.colors.color_enabled else 0

        header_parts = render_row_cells(
            labels, columns=columns, widths=widths, include_marker=False
        )
        header_line = " | ".join(header_parts)
        if " | " in header_line:
            parts = header_line.split(" | ")
            col = 0
            for idx, part in enumerate(parts):
                if idx:
                    draw(header_row, col, " | ", 0)
                    col += 3
                # Check if this part contains the sort indicator (strip padding first)
                found = _find_sort_indicator(part)
                if found:
                    ind_pos, ind_len = found
                    base_part = part[:ind_pos]
                    indicator = part[ind_pos : ind_pos + ind_len]
                    padding = part[ind_pos + ind_len :]
                    draw(header_row, col, base_part, self.colors.attrs.column_attr)
                    col += len(base_part)
                    draw(header_row, col, indicator, asterisk_attr)
                    col += ind_len
                    if padding:
                        draw(header_row, col, padding, self.colors.attrs.column_attr)
                        col += len(padding)
                else:
                    draw(header_row, col, part, self.colors.attrs.column_attr)
                    col += len(part)
        # Single column case
        elif _find_sort_indicator(header_line):
            ind_pos, ind_len = _find_sort_indicator(header_line)  # type: ignore[misc]
            base_line = header_line[:ind_pos]
            indicator = header_line[ind_pos : ind_pos + ind_len]
            padding = header_line[ind_pos + ind_len :]
            draw(header_row, 0, base_line, self.colors.attrs.column_attr)
            draw(header_row, len(base_line), indicator, asterisk_attr)
            if padding:
                draw(header_row, len(base_line) + ind_len, padding, self.colors.attrs.column_attr)
        else:
            draw(header_row, 0, header_line, self.colors.attrs.column_attr)

    def render_header_line(
        self,
        text: str,
        *,
        row: int,
        is_right_side: bool = False,
        start_col: int = 0,
        log_size_warnings: list[str],
        freshness_attr: int | None = None,
    ) -> None:
        """Render a single header line with appropriate coloring.

        Args:
            text: The text to render
            row: The row number to render on
            is_right_side: Whether this is the right side (data) section
            start_col: Starting column position (for right-alignment)
            log_size_warnings: List of log size warning strings
        """
        if freshness_attr is None:
            freshness_attr = self.colors.attrs.stale_attr
        if is_right_side:
            # Right side: color fqdn=/source= sections
            right_start = "fqdn=" if "fqdn=" in text else "source="
            if right_start in text:
                # Handle log warnings on the right side
                if log_size_warnings and "⚠ Large logs:" in text:
                    # Split: warning | data
                    if " | " in text:
                        warning_part, data_part = text.split(" | ", 1)
                        col = start_col
                        # Write warning in yellow
                        if warning_part:
                            self.safe_addstr(row, col, warning_part, self.colors.attrs.warning_attr)
                            col += len(warning_part)
                            self.safe_addstr(row, col, " | ", 0)
                            col += 3
                        # Write data part
                        if right_start in data_part:
                            before_data, after_data = data_part.split(right_start, 1)
                            self.safe_addstr(row, col, before_data, 0)
                            col += len(before_data)
                            self.safe_addstr(
                                row, col, right_start, self.colors.attrs.header_data_attr
                            )
                            col += len(right_start)
                            main_after, stale_text = _split_stale_suffix(after_data)
                            self.safe_addstr(
                                row, col, main_after, self.colors.attrs.header_data_attr
                            )
                            if stale_text:
                                col += len(main_after)
                                self.safe_addstr(row, col, stale_text, freshness_attr)
                        else:
                            self.safe_addstr(row, col, data_part, 0)
                    else:
                        self.safe_addstr(row, start_col, text, 0)
                else:
                    # No warning, just color the data section
                    left_part, right_part = text.rsplit(right_start, 1)
                    main_data, stale_text = _split_stale_suffix(right_part)
                    self.safe_addstr(row, start_col, left_part, 0)
                    col = start_col + len(left_part)
                    self.safe_addstr(row, col, right_start, self.colors.attrs.header_data_attr)
                    col += len(right_start)
                    self.safe_addstr(row, col, main_data, self.colors.attrs.header_data_attr)
                    if stale_text:
                        col += len(main_data)
                        self.safe_addstr(row, col, stale_text, freshness_attr)
            else:
                self.safe_addstr(row, start_col, text, 0)
        # Left side: color "fleetroll X.Y.Z" — end at " [" to avoid matching colons in query text
        elif text.startswith("fleetroll"):
            bracket_pos = text.find(" [")
            fleetroll_with_version = text[:bracket_pos] if bracket_pos > 0 else "fleetroll"
            self.safe_addstr(row, 0, fleetroll_with_version, self.colors.attrs.fleetroll_attr)
            self.safe_addstr(
                row, len(fleetroll_with_version), text[len(fleetroll_with_version) :], 0
            )
        else:
            self.safe_addstr(row, 0, text, 0)

    def draw_top_header(
        self,
        *,
        header_info: HeaderInfo,
        total_pages: int,
        current_page: int,
        scroll_indicator: str,
        updated: str,
        usable_width: int,
        filtered_host_count: int | None = None,
        data_is_stale: bool = False,
        freshness: dict[str, dict[str, Any]] | None = None,
    ) -> int:
        """Render the top information banner with metadata.

        Args:
            header_info: Display state parameters
            total_pages: Total number of pagination pages
            current_page: Current page number (1-indexed)
            scroll_indicator: Column scroll status text
            updated: Human-readable last update time
            usable_width: Available screen width
            filtered_host_count: Optional filtered host count

        Returns:
            Number of rows used by the header (1 or 2)
        """
        try:
            ver = get_version("fleetroll")
        except Exception:
            ver = "?"
        # Fixed-position OVERRIDES badge right after "[? for help]" so it pops
        # consistently when combined with queries or other filters.
        base = f"fleetroll {ver} [? for help]"
        if header_info.show_only_overrides:
            base_with_badge = f"{base} {_OVERRIDES_BADGE}"
            badge_col = len(base) + 1
        else:
            base_with_badge = base
            badge_col = -1
        # Suppress sort= when the /query has its own sort clause
        if "sort:" in header_info.query_text.lower():
            left = base_with_badge
        else:
            left = f"{base_with_badge} sort={header_info.sort_field}"
        os_label = os_filter_label(header_info.os_filter)
        if os_label is not None:
            left = f"{left}, os={os_label}"
        if header_info.query_text:
            left = f"{left}, /{header_info.query_text}"
        if total_pages > 1:
            # Add page indicator with up/down arrows
            arrows = ""
            if current_page > 1:
                arrows += "▲ "
            if current_page < total_pages:
                arrows += "▼"
            page_indicator = f" [{arrows.strip()} {current_page}/{total_pages}]"
            left = f"{left}{page_indicator}"
        if scroll_indicator:
            left = f"{left}{scroll_indicator}"

        # Build right section with optional log size warning
        fqdn_part = f"fqdn={header_info.fqdn_suffix}, " if header_info.fqdn_suffix else ""
        if filtered_host_count is not None:
            hosts_display = f"{filtered_host_count}/{header_info.total_hosts}"
        else:
            hosts_display = str(header_info.total_hosts)
        right = (
            f"{fqdn_part}source={header_info.host_source}, hosts={hosts_display}, updated={updated}"
        )
        if header_info.log_size_warnings:
            warnings_text = ", ".join(header_info.log_size_warnings)
            right = f"⚠ Large logs: {warnings_text} (run 'fleetroll maintain') | {right}"
        freshness_attr = self.colors.attrs.stale_attr
        if freshness is not None:
            parts = [
                f"{name} no data"
                if result["status"] == "no_data"
                else f"{name} {result['fresh_pct']:g}%"
                for name, result in freshness.items()
            ]
            right += f" [freshness: {' '.join(parts)}]"
            statuses = {result["status"] for result in freshness.values()}
            if "no_data" in statuses:
                freshness_attr = self.colors.attrs.stale_attr
            elif "stale" in statuses:
                freshness_attr = self.colors.attrs.warning_attr
            else:
                freshness_attr = self.colors.attrs.header_data_attr
        elif data_is_stale:
            right = f"{right}{_STALE_SUFFIX}"
        # Determine if we need two-line mode
        use_two_lines = usable_width > 0 and len(left) + 1 + len(right) > usable_width

        if use_two_lines:
            # Two-line mode: left on row 0, right on row 1 (right-aligned)
            # Truncate left only if it exceeds usable_width on its own
            if len(left) > usable_width:
                left = clip_cell(left, usable_width).rstrip()
            # Truncate right only if it exceeds usable_width on its own
            if len(right) > usable_width:
                main, warning = _split_stale_suffix(right)
                if warning and len(warning) < usable_width:
                    right = clip_cell(main, usable_width - len(warning)).rstrip() + warning
                else:
                    right = clip_cell(right, usable_width).rstrip()
            # Render left on row 0, right on row 1 (right-aligned)
            self.render_header_line(left, row=0, log_size_warnings=header_info.log_size_warnings)
            right_start_col = max(usable_width - len(right), 0)
            self.render_header_line(
                right,
                row=1,
                is_right_side=True,
                start_col=right_start_col,
                log_size_warnings=header_info.log_size_warnings,
                freshness_attr=freshness_attr,
            )
            self._apply_overrides_overlay(
                show=header_info.show_only_overrides,
                badge_col=badge_col,
                left_text=left,
                right_text=right,
                right_row=1,
                right_start_col=right_start_col,
                hosts_display=hosts_display,
                usable_width=usable_width,
            )
            return 2

        # Single-line mode: fit both on one line
        if usable_width > 0:
            padding = max(usable_width - len(left) - len(right), 1)
            header = f"{left}{' ' * padding}{right}"
        else:
            padding = 0
            header = left

        # Render single-line header on row 0
        if header.startswith("fleetroll"):
            # Color "fleetroll X.Y.Z" — end at " [" to avoid matching colons in query text
            bracket_pos = header.find(" [")
            fleetroll_with_version = header[:bracket_pos] if bracket_pos > 0 else "fleetroll"
            self.safe_addstr(0, 0, fleetroll_with_version, self.colors.attrs.fleetroll_attr)
            header_offset = len(fleetroll_with_version)
            # Handle warning section separately if present
            if header_info.log_size_warnings and "⚠ Large logs:" in header:
                # Split into left part, warning, and data part
                middle = header[header_offset:]  # After "fleetroll X.Y.Z"
                if " | " in middle:
                    warning_part, data_part = middle.split(" | ", 1)
                    # Find where data starts (fqdn= or source=)
                    right_start = "fqdn=" if "fqdn=" in data_part else "source="
                    if right_start in data_part:
                        before_data, after_data = data_part.split(right_start, 1)
                        col = header_offset
                        # Write left part before warning
                        if warning_part:
                            self.safe_addstr(0, col, before_data, 0)
                            col += len(before_data)
                        # Write warning in yellow
                        warning_text = warning_part.strip()
                        if warning_text:
                            self.safe_addstr(0, col, warning_text, self.colors.attrs.warning_attr)
                            col += len(warning_text)
                            self.safe_addstr(0, col, " | ", 0)
                            col += 3
                        # Write data part in header color
                        self.safe_addstr(0, col, right_start, self.colors.attrs.header_data_attr)
                        col += len(right_start)
                        main_after, stale_text = _split_stale_suffix(after_data)
                        self.safe_addstr(0, col, main_after, self.colors.attrs.header_data_attr)
                        if stale_text:
                            col += len(main_after)
                            self.safe_addstr(0, col, stale_text, freshness_attr)
                    else:
                        self.safe_addstr(0, header_offset, middle, 0)
                else:
                    self.safe_addstr(0, header_offset, middle, 0)
            else:
                # No warning, original logic
                right_start = "fqdn=" if "fqdn=" in header else "source="
                if right_start in header:
                    left_part, right_part = header[header_offset:].rsplit(right_start, 1)
                    main_data, stale_text = _split_stale_suffix(right_part)
                    self.safe_addstr(0, header_offset, left_part, 0)
                    col = header_offset + len(left_part)
                    self.safe_addstr(0, col, right_start, self.colors.attrs.header_data_attr)
                    col += len(right_start)
                    self.safe_addstr(0, col, main_data, self.colors.attrs.header_data_attr)
                    if stale_text:
                        col += len(main_data)
                        self.safe_addstr(0, col, stale_text, freshness_attr)
                else:
                    self.safe_addstr(0, header_offset, header[header_offset:], 0)
        else:
            self.safe_addstr(0, 0, header, 0)
        self._apply_overrides_overlay(
            show=header_info.show_only_overrides,
            badge_col=badge_col,
            left_text=left,
            right_text=right if usable_width > 0 else "",
            right_row=0,
            right_start_col=len(left) + padding,
            hosts_display=hosts_display,
            usable_width=usable_width,
        )
        return 1

    def _apply_overrides_overlay(
        self,
        *,
        show: bool,
        badge_col: int,
        left_text: str,
        right_text: str,
        right_row: int,
        right_start_col: int,
        hosts_display: str,
        usable_width: int,
    ) -> None:
        """Recolor the [OVERRIDES] badge and hosts= count when overrides filter is active.

        The base rendering writes [OVERRIDES] and hosts=N/M with default attributes; this
        pass overwrites those exact spans with the reverse-video badge attr and the
        yellow hosts attr so the visual cue is consistent no matter what other filters or
        queries are combined with the overrides toggle.
        """
        if not show:
            return
        # Badge overlay — only draw if it fully fits in the visible left text.
        if badge_col >= 0 and badge_col + len(_OVERRIDES_BADGE) <= len(left_text):
            self.safe_addstr(0, badge_col, _OVERRIDES_BADGE, self.colors.attrs.overrides_badge_attr)
        # Hosts count overlay — tint the "hosts=N/M" span yellow on the right-hand text.
        hosts_needle = f"hosts={hosts_display}"
        pos = right_text.find(hosts_needle)
        if pos < 0:
            return
        abs_col = right_start_col + pos
        end_col = abs_col + len(hosts_needle)
        if usable_width > 0 and end_col > usable_width:
            return
        self.safe_addstr(right_row, abs_col, hosts_needle, self.colors.attrs.overrides_hosts_attr)
