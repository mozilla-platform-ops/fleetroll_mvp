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


@dataclass(frozen=True)
class DashboardCell:
    label: str
    last: datetime | None = None
    next: datetime | None = None
    severity: str | None = None


@dataclass(frozen=True)
class DashboardRow:
    population: str
    host: DashboardCell
    tc: DashboardCell | None = None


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
    title = " ✦ SMART GATHER  |  "
    if failure:
        return f"{title}STOPPED · {failure}"
    if paused:
        return f"{title}|| PAUSING · current scan finishing" if active else f"{title}|| PAUSED"
    spinner = SPINNER[frame % len(SPINNER)]
    if active:
        name = (
            target[0]
            if target and target[0] == target[1]
            else " ".join(target)
            if target
            else "scan"
        )
        return f"{title}{spinner} RUNNING · scanning {name}"
    due = [cell.next for row in rows for cell in (row.host, row.tc) if cell and cell.next]
    if not due:
        return f"{title}{spinner} RUNNING · evaluating schedule"
    return f"{title}{spinner} RUNNING · next scan {_age(min(due), now, future=True)} · next evaluation ~1s"


def dashboard_lines(rows: Sequence[DashboardRow], width: int, now: datetime) -> list[str]:
    """Render population rows, adding last-attempt ages on wide terminals."""
    wide = width >= 94
    compact = width < 72
    if wide:
        header = f"{'POPULATION':<12} {'HOST':<22} {'LAST':>5} {'NEXT':>5}  {'TC':<18} {'LAST':>5} {'NEXT':>5}"
    elif compact:
        header = f"{'GROUP':<9} {'HOST':<16} {'NEXT':>4} {'TC':<8} {'NEXT':>4}"
    else:
        header = f"{'POPULATION':<12} {'HOST':<22} {'NEXT':>5}  {'TC':<18} {'NEXT':>5}"
    result = [header[:width]]
    for row in rows:
        host = row.host
        tc = row.tc or DashboardCell("-")
        if wide:
            line = (
                f"{row.population:<12} {host.label:<22.22} {_age(host.last, now):>5} "
                f"{_age(host.next, now, future=True):>5}  {tc.label:<18.18} "
                f"{_age(tc.last, now):>5} {_age(tc.next, now, future=True):>5}"
            )
        elif compact:
            line = (
                f"{row.population:<9.9} {host.label:<16.16} {_age(host.next, now, future=True):>4} "
                f"{tc.label:<8.8} {_age(tc.next, now, future=True):>4}"
            )
        else:
            line = (
                f"{row.population:<12} {host.label:<22.22} {_age(host.next, now, future=True):>5}  "
                f"{tc.label:<18.18} {_age(tc.next, now, future=True):>5}"
            )
        result.append(line[:width])
    return result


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
        self, key: int, *, up: int, down: int, end: int, event_count: int, dashboard_count: int = 0
    ) -> bool:
        """Update the viewport; return false when the operator asks to quit."""
        if key in (ord("q"), ord("Q")):
            return False
        if key == ord("\t"):
            self.focus = "dashboard" if self.focus == "events" else "events"
            return True
        if key == ord("["):
            self.dashboard_scroll = max(0, self.dashboard_scroll - 1)
        elif key == ord("]"):
            self.dashboard_scroll += 1
        if key == end:
            self.focus = "events"
            self.scroll = 0
        elif self.focus == "dashboard":
            if key in (up, ord("k")):
                self.dashboard_scroll = max(0, self.dashboard_scroll - 1)
            elif key in (down, ord("j")):
                self.dashboard_scroll = min(self.dashboard_scroll + 1, max(0, dashboard_count - 1))
        elif key in (up, ord("k")):
            self.scroll = min(self.scroll + 1, max(0, event_count - 1))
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
            scroll=view.scroll,
            dashboard=dashboard[view.dashboard_scroll :],
            paused=paused,
        )
        return lines, 1, 0, 0
    body_width = width - 4
    max_dashboard_height = height - 5  # two bars, plus a three-row event pane
    use_logo = (
        bool(dashboard)
        and all(len(line) <= body_width for line in LOGO)
        and (2 + len(LOGO) + len(dashboard) <= max_dashboard_height)
    )
    logo = list(LOGO) if use_logo else []
    available_rows = max(0, max_dashboard_height - 2 - len(logo))
    shown = list(dashboard[view.dashboard_scroll : view.dashboard_scroll + available_rows])
    top_height = 2 + len(logo) + len(shown)
    top_height = max(3, top_height)
    event_height = height - 2 - top_height

    def border(title: str) -> str:
        label = f" {title} "
        return "┌─" + label + "─" * max(0, width - len(label) - 3) + "┐"

    def inside(line: str) -> str:
        return "│ " + line[:body_width].ljust(body_width) + " │"

    bottom = "└" + "─" * (width - 2) + "┘"
    result = [status[:width], border("Smart Gather")]
    result.extend(inside(line) for line in logo)
    result.extend(inside(line) for line in shown)
    result.extend(inside("") for _ in range(top_height - 2 - len(logo) - len(shown)))
    result.extend([bottom, border("Events" if view.scroll == 0 else "Events (paused)")])
    event_capacity = event_height - 2
    end = max(0, len(events) - max(0, view.scroll))
    selected = events[max(0, end - event_capacity) : end]
    result.extend(inside(line.replace("\n", " ")) for line in selected)
    result.extend(inside("") for _ in range(event_capacity - len(selected)))
    result.append(bottom)
    help_line = (
        (
            ("Space resume" if paused else "Space pause")
            + "  q quit  Tab pane  ↑/↓ scroll  [/] groups  End follow"
        )
        if paused is not None
        else "q quit"
    )
    result.append(help_line[:width])
    return result, 2 + len(logo), len(shown), len(logo)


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
        + "  q quit  ↑/↓ events  [/] groups  End latest"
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
            if bar_attr is not None and (row == 0 or row == height - 1):
                screen.addstr(row, 0, line.ljust(max(0, width - 1)), bar_attr)
            else:
                screen.addstr(row, 0, line)
    if framed and logo_attr is not None:
        for index in range(logo_count):
            with suppress(curses_error):
                screen.addstr(2 + index, 2, LOGO[index], logo_attr)
    if framed and accent_attr is not None:
        focused_row = (
            1
            if view.focus == "dashboard"
            else next(
                (index for index, line in enumerate(lines) if line.startswith("┌─ Events")), 1
            )
        )
        with suppress(curses_error):
            screen.addstr(
                focused_row,
                2,
                " Smart Gather "
                if view.focus == "dashboard"
                else (" Events " if view.scroll == 0 else " Events (paused) "),
                accent_attr,
            )
    if cell_attrs:
        content_width = max(0, text_width - 4) if framed else text_width
        x_offset = 2 if framed else 0
        host_col = x_offset + (10 if content_width < 72 else 13)
        tc_col = x_offset + (32 if content_width < 72 else 49 if content_width >= 94 else 43)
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
            host_width = 16 if content_width < 72 else 22
            tc_width = 8 if content_width < 72 else 18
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
                            cell.label[: min(text_width - col - (2 if framed else 0), cell_width)],
                            attr,
                        )
    screen.refresh()
