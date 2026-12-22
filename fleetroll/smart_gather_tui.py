"""Display primitives for the smart gather watcher."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from curses import error as curses_error
from dataclasses import dataclass
from datetime import datetime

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
    footer = " Esc/s back  ↑/↓ scroll  ←/→ columns  Space pause/resume  q quit"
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
    footer = " Esc/e back  ↑/↓ scroll  ←/→ columns  End follow  Space pause/resume  q quit"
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


def dashboard_lines(rows: Sequence[DashboardRow], width: int, now: datetime) -> list[str]:
    """Render population rows, adding last-attempt ages on wide terminals."""
    widths, tc_index, wide = dashboard_columns(width)
    headings = (
        ["POPULATION", "HOST", "FREQ", "LAST", "NEXT", "TC", "FREQ", "LAST", "NEXT"]
        if wide
        else ["GROUP", "HOST", "FREQ", "NEXT", "TC", "FREQ", "NEXT"]
    )

    def line(fields: Sequence[str]) -> str:
        return " ".join(
            f"{value:<{size}.{size}}" for value, size in zip(fields, widths, strict=True)
        )[:width]

    result = [line(headings)]
    for row in rows:
        host = row.host
        tc = row.tc or DashboardCell("-")
        host_label = dashboard_cell_label(host, widths[1], host=True)
        if wide:
            fields = [
                row.population,
                host_label,
                host.frequency,
                _age(host.last, now),
                _age(host.next, now, future=True),
                tc.label,
                tc.frequency,
                _age(tc.last, now),
                _age(tc.next, now, future=True),
            ]
        else:
            fields = [
                row.population,
                host_label,
                host.frequency,
                _age(host.next, now, future=True),
                tc.label,
                tc.frequency,
                _age(tc.next, now, future=True),
            ]
        result.append(line(fields))
    return result


def dashboard_columns(width: int) -> tuple[list[int], int, bool]:
    """Return field widths and the TC field index for the current layout."""
    if width >= 96:
        return [10, 20, 8, 5, 5, 12, 8, 5, 5], 5, True
    if width >= 72:
        return [9, 18, 8, 5, 10, 8, 5], 4, False
    return [7, 15, 7, 4, 7, 7, 4], 4, False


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
            + "  q quit  s schedule  e events  ↑/↓ groups  [/] groups"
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
        + "  q quit  s schedule  e events  ↑/↓ groups  [/] groups"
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
        tc_col = x_offset + sum(widths[:tc_index]) + tc_index
        for index, item in enumerate(dashboard_rows, start=1):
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
            host_width = widths[1]
            tc_width = widths[tc_index]
            for col, cell, cell_width in (
                (host_col, item.host, host_width),
                (tc_col, item.tc, tc_width),
            ):
                if cell is None or col >= text_width:
                    continue
                label = cell.label.lower()
                kind = cell.severity or (
                    "active"
                    if "partial" in label
                    else "failed"
                    if "fail" in label
                    else "active"
                    if label == "scanning"
                    else "ok"
                    if label == "ok"
                    else "unknown"
                )
                attr = cell_attrs.get(kind)
                if attr is not None:
                    with suppress(curses_error):
                        screen.addstr(
                            row,
                            col,
                            dashboard_cell_label(cell, cell_width, host=col == host_col)[
                                : min(text_width - col - (2 if framed else 0), cell_width)
                            ],
                            attr,
                        )
    refresh_screen(screen)
