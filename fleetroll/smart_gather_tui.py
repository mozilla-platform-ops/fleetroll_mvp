"""Display primitives for the smart gather watcher."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from curses import error as curses_error
from dataclasses import dataclass
from datetime import datetime
from textwrap import wrap
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .smart_gather import GithubSummary

# FIGlet font: double_blocky (two rows).
LOGO = (
    " ▄▀▀ █▄░▄█ ▄▀█ █▀█ ▀█▀  █▀▀ ▄▀█ ▀█▀ █░█ █▀▀ █▀█",
    " ▄██ █░▀░█ █▀█ █▀▄ ░█░  █▄█ █▀█ ░█░ █▀█ ██▄ █▀▄",
)
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
STATUS_FIELD_WIDTH = 32


def logo_status_column(width: int, status: str) -> int:
    """Center a stable-width status field in the space beside the logo."""
    start = max(map(len, LOGO)) + 3
    field_width = (
        max(STATUS_FIELD_WIDTH, len(status)) if status and status[0] in SPINNER else len(status)
    )
    return start + max(0, (width - start - field_width) // 2)


def refresh_screen(screen) -> None:
    """Keep an unavoidable terminal cursor away from dashboard content."""
    height, width = screen.getmaxyx()
    if height > 0 and width > 0:
        with suppress(curses_error):
            screen.move(0, width - 1)
    screen.refresh()


@dataclass(frozen=True)
class DashboardCell:
    label: str
    last: datetime | None = None
    next: datetime | None = None
    severity: str | None = None
    frequency: str = "-"
    observed: int | None = None
    total: int | None = None
    failing: int | None = None
    github_summary: GithubSummary | None = None


@dataclass(frozen=True)
class DashboardRow:
    population: str
    host: DashboardCell
    tc: DashboardCell | None = None


@dataclass(frozen=True)
class ScheduleDetail:
    population: str
    source: str
    normal: str
    override: str
    retry: str
    last: datetime | None
    next: datetime | None
    state: str


@dataclass(frozen=True)
class HostCoverage:
    population: str
    observed: int
    total: int
    failing: int
    never_observed: int
    due: int


def schedule_detail_lines(
    details: Sequence[ScheduleDetail], coverage: Sequence[HostCoverage], now: datetime
) -> list[str]:
    """Render all schedules without truncation; the view handles scrolling."""
    result = [
        "POPULATION  TYPE    NORMAL    OVERRIDE  RETRY       LAST   NEXT   STATE",
    ]
    result.extend(
        f"{row.population:<11} {row.source:<7} {row.normal:<9} {row.override:<9} "
        f"{row.retry:<11} {_age(row.last, now):<6} {_age(row.next, now, future=True):<6} {row.state}"
        for row in details
    )
    result.extend(["", "HOST COVERAGE  OBSERVED    FAILING  NEVER OBSERVED  DUE NOW"])
    result.extend(
        f"{row.population:<14} {f'{row.observed}/{row.total}':<11} "
        f"{row.failing:<8} {row.never_observed:<15} {row.due}"
        for row in coverage
    )
    result.extend(
        [
            "",
            "Host NEXT is the earliest eligible attempt; hosts have individual schedules.",
            "TC NEXT is the earliest eligible host; LAST is the most recent batch.",
            "Observed means a successful smart-gather host scan; other observations are not counted.",
            "Observed and failing can overlap. Retries back off after consecutive failures.",
            "LAST for hosts is the most recent batch attempt, not a complete fleet scan.",
        ]
    )
    return result


def draw_schedule_screen(
    screen,
    lines: Sequence[str],
    vertical: int,
    horizontal: int,
    *,
    bar_attr: int | None = None,
    state: str = "",
) -> None:
    """Draw a full-screen schedule table, clipping only at the viewport."""
    height, width = screen.getmaxyx()
    screen.erase()
    if height <= 0 or width <= 1:
        refresh_screen(screen)
        return
    heading = (
        f" SCHEDULE DETAILS  |  {state}  |  all populations"
        if state
        else " SCHEDULE DETAILS  |  all populations"
    )
    footer = " Esc/s back  ↑/↓ scroll  ←/→ columns  r refresh focus  Space pause/resume  q quit"
    for row, text in enumerate(
        [
            heading,
            *lines[vertical : vertical + max(0, height - 2)],
            *([""] * max(0, height - 2 - len(lines[vertical : vertical + max(0, height - 2)]))),
            *([footer] if height > 1 else []),
        ]
    ):
        with suppress(curses_error):
            if row in (0, height - 1) and bar_attr is not None:
                screen.addstr(row, 0, text[: width - 1].ljust(width - 1), bar_attr)
            else:
                screen.addstr(row, 0, text[horizontal : horizontal + width - 1])
    refresh_screen(screen)


def draw_events_screen(
    screen,
    events: Sequence[str],
    scroll: int,
    horizontal: int,
    *,
    bar_attr: int | None = None,
) -> None:
    """Draw the full event history, following the newest events by default."""
    height, width = screen.getmaxyx()
    screen.erase()
    if height <= 0 or width <= 1:
        refresh_screen(screen)
        return
    capacity = max(0, height - 2)
    end = max(0, len(events) - max(0, scroll))
    selected = events[max(0, end - capacity) : end]
    heading = " EVENTS  |  " + ("SCROLLED" if scroll else "FOLLOWING")
    footer = " Esc/e back  ↑/↓ scroll  ←/→ columns  End follow  r refresh focus  Space pause/resume  q quit"
    lines = [heading, *selected, *("" for _ in range(capacity - len(selected)))]
    if height > 1:
        lines.append(footer)
    for row, line in enumerate(lines):
        with suppress(curses_error):
            if row in (0, height - 1):
                if bar_attr is not None:
                    screen.addstr(row, 0, line[: width - 1].ljust(width - 1), bar_attr)
                else:
                    screen.addstr(row, 0, line[: width - 1])
            else:
                screen.addstr(row, 0, line.replace("\n", " ")[horizontal : horizontal + width - 1])
    refresh_screen(screen)


def _age(value: datetime | None, now: datetime, *, future: bool = False) -> str:
    if value is None:
        return "-"
    seconds = int((value - now if future else now - value).total_seconds())
    if seconds <= 0:
        return "now" if future else "<1m"
    if seconds < 60:
        return f"{seconds}s" if future else "<1m"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def watcher_header(
    now: datetime,
    rows: Sequence[DashboardRow],
    *,
    paused: bool,
    active: bool,
    target: tuple[str, str] | None,
    failure: str | None,
    frame: int,
) -> str:
    """Describe the actual watcher state without animating a paused watcher."""
    if failure:
        return f"STOPPED · {failure}"
    if paused:
        return "|| PAUSING · current scan finishing" if active else "|| PAUSED"
    spinner = SPINNER[frame % len(SPINNER)]
    if active:
        name = (
            target[0]
            if target and target[0] == target[1]
            else " ".join(target)
            if target
            else "scan"
        )
        return f"{spinner} RUNNING · scanning {name}"
    due = [cell.next for row in rows for cell in (row.host, row.tc) if cell and cell.next]
    if not due:
        return f"{spinner} RUNNING · waiting for schedule"
    next_scan = _age(min(due), now, future=True)
    return f"{spinner} RUNNING · next scan {'now' if next_scan == 'now' else f'in {next_scan}'}"


def dashboard_cell_label(cell: DashboardCell, width: int, *, host: bool = False) -> str:
    """Keep failed counts legible when the host column is narrow."""
    label = cell.label
    if host and len(label) > width:
        label = label.replace(" seen ", " ").removesuffix(" seen")
    return label[:width]


def dashboard_host_value(cell: DashboardCell, width: int) -> str:
    if cell.label in ("scanning", "batch err"):
        return cell.label[:width]
    if cell.observed is not None and cell.total is not None:
        return f"{cell.observed}/{cell.total}"[:width]
    return dashboard_cell_label(cell, width, host=True)


def dashboard_cell_kind(cell: DashboardCell) -> str:
    label = cell.label.lower()
    if label == "scanning":
        return "active"
    return cell.severity or (
        "active"
        if "partial" in label
        else "failed"
        if "fail" in label
        else "ok"
        if label == "ok"
        else "unknown"
    )


def dashboard_lines(rows: Sequence[DashboardRow], width: int, now: datetime) -> list[str]:
    """Render platform rows and a separate GitHub status line."""
    widths, tc_index, wide = dashboard_columns(width)
    headings = (
        [
            "",
            "OBSERVED",
            "FAILING",
            "FREQ",
            "LAST",
            "NEXT",
            "OBSERVED",
            "FAILING",
            "FREQ",
            "LAST",
            "NEXT",
        ]
        if wide
        else [
            "",
            "OBSERVED",
            "FAILING",
            "H-FREQ",
            "H-NEXT",
            "TC-OBS",
            "TC-FAIL",
            "TC-FREQ",
            "TC-NXT",
        ]
        if width >= 72
        else ["", "OBS", "FAIL", "H-FRQ", "H-NXT", "TC-OBS", "FAIL", "T-FRQ", "T-NXT"]
    )

    def line(fields: Sequence[str]) -> str:
        return " ".join(
            f"{value:<{size}.{size}}" for value, size in zip(fields, widths, strict=True)
        )[:width]

    result = []
    if wide:
        host_col = widths[0] + 1
        tc_col = sum(widths[:tc_index]) + tc_index
        host_heading = " HOST ".center(tc_col - host_col - 1, "─")
        tc_width = sum(widths[tc_index:]) + len(widths[tc_index:]) - 1
        tc_heading = " TASKCLUSTER ".center(tc_width, "─")
        result.append(" " * host_col + host_heading + " " + tc_heading)
    result.append(line(headings))
    populations = [row for row in rows if row.population != "github"]
    github_rows = [row for row in rows if row.population == "github"]
    for row in populations:
        host = row.host
        tc = row.tc or DashboardCell("-")
        host_label = dashboard_host_value(host, widths[1])
        failing = str(host.failing) if host.failing is not None else "-"
        if wide:
            fields = [
                row.population,
                host_label,
                failing,
                host.frequency,
                _age(host.last, now),
                _age(host.next, now, future=True),
                dashboard_host_value(tc, widths[tc_index]),
                str(tc.failing) if tc.failing is not None else "-",
                tc.frequency,
                _age(tc.last, now),
                _age(tc.next, now, future=True),
            ]
        else:
            fields = [
                row.population,
                host_label,
                failing,
                host.frequency,
                _age(host.next, now, future=True),
                dashboard_host_value(tc, widths[tc_index]),
                str(tc.failing) if tc.failing is not None else "-",
                tc.frequency,
                _age(tc.next, now, future=True),
            ]
        result.append(line(fields))
    if github_rows:
        result.append("")
        for row in github_rows:
            result.extend(github_dashboard_lines(row.host, width, now))
    return result


def github_dashboard_lines(cell: DashboardCell, width: int, now: datetime) -> list[str]:
    """Describe the last GitHub attempt without mixing different units."""
    summary = cell.github_summary
    if summary and summary.refs_found is not None and summary.refs_requested is not None:
        refs = f"refs {summary.refs_found}/{summary.refs_requested} fetched"
    else:
        refs = "refs unknown"
    parts = ["GitHub", refs]
    if summary and summary.unknown_overrides is not None:
        parts.append(f"{summary.unknown_overrides} overrides unknown")
    else:
        parts.append("override coverage unknown")
    if summary and summary.missing_artifacts:
        parts.append(f"{summary.missing_artifacts} cached overrides missing")
    if summary and summary.pools_ok is False:
        parts.append("Windows pools failed")
    elif cell.label == "failed" and (not summary or summary.refs_requested is None):
        parts.append("fetch failed")
    last = _age(cell.last, now)
    next_due = _age(cell.next, now, future=True)
    schedule = (
        f"· normal every {cell.frequency} · "
        + (f"last attempt {last} ago" if cell.last else "last attempt unknown")
        + " · "
        + (
            "next attempt unknown"
            if cell.next is None
            else "next attempt now"
            if next_due == "now"
            else f"next attempt in {next_due}"
        )
    )
    safe_width = max(1, width)
    indent = "         " if safe_width > 18 else ""
    return [
        *wrap(" · ".join(parts), width=safe_width, subsequent_indent=indent),
        *wrap(schedule, width=safe_width, initial_indent=indent, subsequent_indent=indent),
    ]


def dashboard_row_indices(rows: Sequence[DashboardRow], width: int) -> list[int]:
    """Map source rows to rendered rows, accounting for headings and the separator."""
    header_count = 2 if dashboard_columns(width)[2] else 1
    population_count = sum(row.population != "github" for row in rows)
    population_index = github_index = 0
    result = []
    for row in rows:
        if row.population == "github":
            result.append(header_count + population_count + 1 + github_index)
            github_index += 1
        else:
            result.append(header_count + population_index)
            population_index += 1
    return result


def dashboard_columns(width: int) -> tuple[list[int], int, bool]:
    """Return field widths and the TC field index for the current layout."""
    if width >= 96:
        return [11, 9, 7, 7, 5, 5, 9, 7, 7, 5, 5], 6, True
    if width >= 72:
        return [7, 9, 7, 6, 6, 9, 7, 7, 6], 5, False
    return [7, 7, 4, 5, 5, 7, 4, 5, 5], 5, False


@dataclass
class ViewState:
    """Current event-log position, counting backward from the newest event."""

    scroll: int = 0
    dashboard_scroll: int = 0
    focus: str = "events"
    last_event_sequence: int | None = None

    def sync_events(self, sequence: int, event_count: int) -> None:
        """Keep a manually scrolled view anchored as new events arrive."""
        if self.last_event_sequence is not None and self.scroll:
            added = max(0, sequence - self.last_event_sequence)
            self.scroll = min(self.scroll + added, max(0, event_count - 1))
        self.last_event_sequence = sequence

    def key(
        self,
        key: int,
        *,
        up: int,
        down: int,
        end: int,
        event_count: int,
        dashboard_count: int = 0,
        event_visible: int = 1,
        dashboard_visible: int = 1,
    ) -> bool:
        """Update the viewport; return false when the operator asks to quit."""
        dashboard_limit = max(0, dashboard_count - max(1, dashboard_visible))
        event_limit = max(0, event_count - max(1, event_visible))
        if key in (ord("q"), ord("Q")):
            return False
        if key == ord("\t"):
            self.focus = "dashboard" if self.focus == "events" else "events"
            return True
        if key == ord("["):
            self.dashboard_scroll = max(0, self.dashboard_scroll - 1)
        elif key == ord("]"):
            self.dashboard_scroll = min(self.dashboard_scroll + 1, dashboard_limit)
        if key == end:
            self.focus = "events"
            self.scroll = 0
        elif self.focus == "dashboard":
            if key in (up, ord("k")):
                self.dashboard_scroll = max(0, self.dashboard_scroll - 1)
            elif key in (down, ord("j")):
                self.dashboard_scroll = min(self.dashboard_scroll + 1, dashboard_limit)
        elif key in (up, ord("k")):
            self.scroll = min(self.scroll + 1, event_limit)
        elif key in (down, ord("j")):
            self.scroll = max(0, self.scroll - 1)
        return True


def framed_lines(
    status: str,
    events: Sequence[str],
    height: int,
    width: int,
    view: ViewState,
    dashboard: Sequence[str],
    paused: bool | None,
) -> tuple[list[str], int, int, int]:
    """Build two bordered panes and report dashboard positions for coloring."""
    if height < 9 or width < 36:
        lines = screen_lines(
            status,
            events,
            height,
            width,
            scroll=0,
            dashboard=dashboard[view.dashboard_scroll :],
            paused=paused,
        )
        return lines, 1, 0, 0
    body_width = width - 4
    state, _, activity = status.partition(" · ")
    logo_width = max(map(len, LOGO))
    use_logo = (
        bool(dashboard) and logo_width + 3 + len(state) <= width and height >= len(LOGO) + 3 + 3 + 1
    )
    if use_logo and logo_width + 3 + len(status) > width and height < 10:
        use_logo = False
    if use_logo:
        fits = logo_width + 3 + len(status) <= width
        column = logo_status_column(width, status)
        header = [LOGO[0], LOGO[1].ljust(column) + (status if fits else state)]
        if not fits and activity:
            header.append(("  " + activity)[:width])
    else:
        prefix = "✦ SMART GATHER  |  "
        if activity and len(prefix) + len(status) > width and height >= 9:
            header = [(prefix + state)[:width], activity[:width]]
        else:
            header = [(prefix + status)[:width]]
    # Keep the population table visible first; use remaining space for events.
    wanted_events = 3 + max(0, height - 24) // 8
    max_dashboard_height = height - len(header) - 4
    available_rows = max(0, max_dashboard_height - 2)
    shown = list(dashboard[view.dashboard_scroll : view.dashboard_scroll + available_rows])
    top_height = 2 + len(shown)
    top_height = max(3, top_height)
    event_capacity = min(wanted_events, height - len(header) - 1 - top_height - 2)
    top_height = height - len(header) - 1 - event_capacity - 2

    def border(title: str) -> str:
        label = f" {title} "
        return "┌─" + label + "─" * max(0, width - len(label) - 3) + "┐"

    def inside(line: str) -> str:
        return "│ " + line[:body_width].ljust(body_width) + " │"

    bottom = "└" + "─" * (width - 2) + "┘"
    result = [*header, "┌" + "─" * (width - 2) + "┐"]
    result.extend(inside(line) for line in shown)
    result.extend(inside("") for _ in range(top_height - 2 - len(shown)))
    result.extend([bottom, border("Recent events")])
    selected = events[max(0, len(events) - event_capacity) :]
    result.extend(inside(line.replace("\n", " ")) for line in selected)
    result.extend(inside("") for _ in range(event_capacity - len(selected)))
    result.append(bottom)
    help_line = (
        (
            ("Space resume" if paused else "Space pause")
            + "  q quit  r refresh focus  s schedule  e events  ↑/↓ groups  [/] groups"
        )
        if paused is not None
        else "q quit"
    )
    result.append(help_line[:width])
    return result, len(header) + 1, len(shown), len(LOGO) if use_logo else 0


def screen_lines(
    status: str,
    events: Sequence[str],
    height: int,
    width: int,
    *,
    scroll: int = 0,
    dashboard: Sequence[str] = (),
    paused: bool | None = None,
) -> list[str]:
    """Lay out fixed status and key lines around a scrollable event log.

    ``scroll`` counts lines back from the latest event. Small terminals retain
    the status first and the key line when at least two rows are available.
    """
    if height <= 0 or width <= 0:
        return []
    result = [status[:width]]
    if height == 1:
        return result
    visible_dashboard = list(dashboard[: max(0, height - 2)])
    result.extend(line[:width] for line in visible_dashboard)
    log_height = height - 2 - len(visible_dashboard)
    if dashboard and log_height > 0:
        result.append(("─ EVENTS " + "─" * width)[:width])
        log_height -= 1
    end = max(0, len(events) - max(0, scroll))
    start = max(0, end - log_height)
    selected = events[start:end] if log_height else ()
    result.extend(line.replace("\n", " ")[:width] for line in selected)
    result.extend([""] * (log_height - len(selected)))
    help_line = (
        "q quit  ↑/↓ scroll  End latest"
        if paused is None
        else ("Space resume" if paused else "Space pause")
        + "  q quit  r refresh focus  s schedule  e events  ↑/↓ groups  [/] groups"
    )
    result.append(help_line[:width])
    return result


def draw_screen(
    screen,
    status: str,
    events: Sequence[str],
    view: ViewState,
    *,
    dashboard: Sequence[str] = (),
    paused: bool | None = None,
    bar_attr: int | None = None,
    dashboard_rows: Sequence[DashboardRow] = (),
    cell_attrs: dict[str, int] | None = None,
    logo_attr: int | None = None,
    accent_attr: int | None = None,
    status_attr: int | None = None,
) -> None:
    """Draw one frame, tolerating terminals resized while drawing."""
    height, width = screen.getmaxyx()
    screen.erase()
    # Avoid the terminal's bottom-right cell, where curses commonly raises.
    text_width = max(0, width - 1)
    framed = height >= 9 and text_width >= 36
    lines, dashboard_start, shown_count, logo_count = framed_lines(
        status, events, height, text_width, view, dashboard, paused
    )
    for row, line in enumerate(lines):
        with suppress(curses_error):
            if bar_attr is not None and row == height - 1:
                screen.addstr(row, 0, line.ljust(max(0, width - 1)), bar_attr)
            else:
                screen.addstr(row, 0, line)
    if framed and logo_attr is not None:
        for index in range(logo_count):
            with suppress(curses_error):
                screen.addstr(index, 0, LOGO[index], logo_attr)
    if status_attr is not None:
        state = status.partition(" · ")[0]
        status_row = 1 if logo_count else 0
        status_col = (
            logo_status_column(text_width, status)
            if logo_count
            else len("✦ SMART GATHER  |  ")
            if framed
            else 0
        )
        highlight = state[:1] if state and state[0] in SPINNER else state
        with suppress(curses_error):
            screen.addstr(
                status_row,
                status_col,
                highlight[: max(0, text_width - status_col)],
                status_attr,
            )
    if framed and accent_attr is not None:
        focused_row = dashboard_start - 1
        with suppress(curses_error):
            screen.addstr(
                focused_row,
                0,
                lines[focused_row],
                accent_attr,
            )
    if cell_attrs:
        content_width = max(0, text_width - 4) if framed else text_width
        x_offset = 2 if framed else 0
        widths, tc_index, _ = dashboard_columns(content_width)
        host_col = x_offset + widths[0] + 1
        failing_col = host_col + widths[1] + 1
        tc_col = x_offset + sum(widths[:tc_index]) + tc_index
        tc_failing_col = tc_col + widths[tc_index] + 1
        row_indices = dashboard_row_indices(dashboard_rows, content_width)
        for index, item in zip(row_indices, dashboard_rows, strict=True):
            row = dashboard_start + index - view.dashboard_scroll
            if (
                not dashboard_start
                <= row
                < min(
                    height - 1,
                    dashboard_start
                    + (shown_count if framed else len(dashboard) - view.dashboard_scroll),
                )
            ):
                continue
            host = item.host
            if item.population == "github":
                cells = [(x_offset, "GitHub", dashboard_cell_kind(host))]
            else:
                cells = []
                if host.observed is None or host.total is None or host.label == "scanning":
                    cells.append(
                        (host_col, dashboard_host_value(host, widths[1]), dashboard_cell_kind(host))
                    )
                if host.failing:
                    cells.append((failing_col, str(host.failing), dashboard_cell_kind(host)))
                if item.tc is not None:
                    tc = item.tc
                    if (
                        tc.observed is None
                        or tc.total is None
                        or tc.label in ("scanning", "batch err")
                    ):
                        cells.append(
                            (
                                tc_col,
                                dashboard_host_value(tc, widths[tc_index]),
                                dashboard_cell_kind(tc),
                            )
                        )
                    if tc.failing:
                        cells.append((tc_failing_col, str(tc.failing), dashboard_cell_kind(tc)))
            for col, label, kind in cells:
                attr = cell_attrs.get(kind)
                if attr is not None:
                    with suppress(curses_error):
                        screen.addstr(
                            row,
                            col,
                            label[: max(0, text_width - col - (2 if framed else 0))],
                            attr,
                        )
    refresh_screen(screen)
