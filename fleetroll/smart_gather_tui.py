"""Display primitives for the smart gather watcher."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from curses import error as curses_error
from dataclasses import dataclass


@dataclass
class ViewState:
    """Current event-log position, counting backward from the newest event."""

    scroll: int = 0

    def key(self, key: int, *, up: int, down: int, end: int, event_count: int) -> bool:
        """Update the viewport; return false when the operator asks to quit."""
        if key in (ord("q"), ord("Q")):
            return False
        if key in (up, ord("k")):
            self.scroll = min(self.scroll + 1, max(0, event_count - 1))
        elif key in (down, ord("j")):
            self.scroll = max(0, self.scroll - 1)
        elif key == end:
            self.scroll = 0
        return True


def screen_lines(
    status: str, events: Sequence[str], height: int, width: int, *, scroll: int = 0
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
    log_height = height - 2
    end = max(0, len(events) - max(0, scroll))
    start = max(0, end - log_height)
    selected = events[start:end] if log_height else ()
    result.extend(line.replace("\n", " ")[:width] for line in selected)
    result.extend([""] * (log_height - len(selected)))
    result.append("q quit  ↑/↓ scroll  End latest"[:width])
    return result


def draw_screen(screen, status: str, events: Sequence[str], view: ViewState) -> None:
    """Draw one frame, tolerating terminals resized while drawing."""
    height, width = screen.getmaxyx()
    screen.erase()
    # Avoid the terminal's bottom-right cell, where curses commonly raises.
    for row, line in enumerate(
        screen_lines(status, events, height, max(0, width - 1), scroll=view.scroll)
    ):
        with suppress(curses_error):
            screen.addstr(row, 0, line)
    screen.refresh()
