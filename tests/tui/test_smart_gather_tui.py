"""Terminal smoke coverage for the paused smart gather dashboard."""

import shlex

import pytest

from tests.tmux_helpers import TmuxSession, skip_no_tmux

pytestmark = [pytest.mark.tui, skip_no_tmux]


def test_starts_paused_with_dashboard_and_colored_status(tmp_path):
    hosts = tmp_path / "hosts.list"
    hosts.write_text("example.invalid\n")
    command = (
        "uv run fleetroll gather smart --focus linux --infrequent '' "
        f"--inventory {shlex.quote(f'linux={hosts}')}"
    )
    with TmuxSession(command, cols=110, rows=12, env={"HOME": str(tmp_path)}) as session:
        session.wait_for("PAUSED", timeout=10)
        session.wait_for("linux", timeout=10)
        session.wait_for("FREQ", timeout=10)
        session.wait_for("Space resume", timeout=10)
        session.wait_for("Events", timeout=10)
        display = session.capture()
        assert "github" in display
        assert "SMART GATHER  |  || PAUSED" in display.splitlines()[0]
        assert "watcher paused" in display
        assert "linux" not in display.splitlines()[0]
        assert "\x1b[" in session.capture(with_escapes=True)
        assert not (tmp_path / ".fleetroll" / "fleetroll.db").exists()
        session.send_keys("s")
        session.wait_for("SCHEDULE DETAILS", timeout=10)
        session.wait_for("HOST COVERAGE", timeout=10)
        schedule = session.capture()
        assert "PAUSED" in schedule.splitlines()[0]
        assert "linux" in schedule
        assert "github" in schedule
        session.send_keys("Escape")
        session.wait_for("Events", timeout=10)
        session.send_keys("q")


def test_bordered_panes_and_logo_on_large_terminal(tmp_path):
    hosts = tmp_path / "hosts.list"
    hosts.write_text("example.invalid\n")
    command = (
        "uv run fleetroll gather smart --focus linux --infrequent '' "
        f"--inventory {shlex.quote(f'linux={hosts}')}"
    )
    with TmuxSession(command, cols=110, rows=20, env={"HOME": str(tmp_path)}) as session:
        session.wait_for("Smart Gather", timeout=10)
        session.wait_for("Events", timeout=10)
        session.wait_for("linux", timeout=10)
        frame = session.capture()
        assert "▄▀▀ █▄░▄█" in frame
        assert "Space resume" in frame
        assert not (tmp_path / ".fleetroll" / "fleetroll.db").exists()
        session.send_keys("q")
