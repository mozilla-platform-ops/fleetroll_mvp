"""Terminal smoke coverage for smart gather with mocked collectors."""

import shlex
import subprocess

import pytest

from tests.tmux_helpers import TmuxSession, skip_no_tmux

pytestmark = [pytest.mark.tui, skip_no_tmux]


def mocked_command(tmp_path):
    hosts = tmp_path / "hosts.list"
    hosts.write_text("example.invalid\n")
    runner = tmp_path / "mocked_watcher.py"
    runner.write_text("""
from fleetroll import smart_gather_runtime as runtime
from fleetroll.commands.gather_tc import TcFetchResult
from fleetroll.github import GithubFetchResult
from fleetroll.cli import main
from pathlib import Path
import os

def hosts_scan(hosts, args):
    (Path(os.environ["HOME"]) / "host-scan-called").touch()
    return {"results": [{"host": host, "ok": True, "observed": {}} for host in hosts]}

def tc_scan(args, **kwargs):
    count = len(args.hosts)
    return TcFetchResult(count, count, 0, 0, 0, (), tuple(args.hosts), ())

runtime.cmd_host_audit_batch = hosts_scan
runtime.cmd_tc_fetch = tc_scan
runtime.do_github_fetch = lambda **kwargs: GithubFetchResult(
    skipped=False, branches_requested=5, branches_found=4, pools_found=1,
    errors=("missing branch",), unknown_scope=3, unknown_overrides=3, missing_artifacts=0,
)
main()
""")
    return (
        f"uv run python {shlex.quote(str(runner))} gather smart --focus linux --infrequent '' "
        f"--inventory {shlex.quote(f'linux={hosts}')}"
    )


def test_starts_running_with_dashboard_and_colored_status(tmp_path):
    command = mocked_command(tmp_path)
    with TmuxSession(command, cols=110, rows=14, env={"HOME": str(tmp_path)}) as session:
        assert session.wait_for("RUNNING", timeout=10)
        assert session.wait_for("linux", timeout=10)
        assert session.wait_for("FREQ", timeout=10)
        assert session.wait_for("OBSERVED", timeout=10)
        assert session.wait_for("FAILING", timeout=10)
        assert session.wait_for("Space pause", timeout=10)
        assert session.wait_for("Recent events", timeout=10)
        assert session.wait_until(lambda: (tmp_path / "host-scan-called").exists(), timeout=10)
        assert session.wait_until(
            lambda: any(
                "linux" in line and line.count("1/1") >= 2
                for line in session.capture().splitlines()
            ),
            timeout=10,
        )
        display = session.capture()
        assert "GitHub" in display
        assert "TASKCLUSTER" in display
        assert any("GitHub" in line and "refs" in line for line in display.splitlines())
        assert session.wait_for("refs 4/5 fetched", timeout=10)
        assert session.wait_for("3 overrides unknown", timeout=10)
        assert "▄▀▀ █▄░▄█" in display.splitlines()[0]
        assert "RUNNING" in display.splitlines()[1]
        assert "next evaluation" not in display
        cursor = subprocess.run(
            session._tmux("display-message", "-p", "-t", session.name, "#{cursor_flag}"),  # noqa: SLF001
            check=True,
            capture_output=True,
            text=True,
        )
        assert cursor.stdout.strip() == "0"
        assert "\x1b[" in session.capture(with_escapes=True)
        assert not (tmp_path / ".fleetroll" / "fleetroll.db").exists()
        session.send_keys("Down", "]")
        session.send_keys("e")
        assert session.wait_for("EVENTS  |  FOLLOWING", timeout=10)
        assert session.wait_for("Esc/e back", timeout=10)
        session.send_keys(*(["Space"] * 12))
        assert session.wait_until(lambda: session.capture().count("watcher ") >= 8, timeout=10)
        session.send_keys("Up")
        assert session.wait_for("EVENTS  |  SCROLLED", timeout=10)
        session.send_keys("End")
        assert session.wait_for("EVENTS  |  FOLLOWING", timeout=10)
        session.send_keys("Escape")
        assert session.wait_for("Recent events", timeout=10)
        assert "linux" in session.capture()
        assert "GitHub" in session.capture()
        session.send_keys("e")
        assert session.wait_for("EVENTS  |  FOLLOWING", timeout=10)
        session.send_keys("e")
        assert session.wait_for("Recent events", timeout=10)
        session.send_keys("Space")
        assert session.wait_for("PAUSED", timeout=10)
        session.send_keys("s")
        assert session.wait_for("SCHEDULE DETAILS", timeout=10)
        assert session.wait_for("HOST COVERAGE", timeout=10)
        schedule = session.capture()
        assert "PAUSED" in schedule.splitlines()[0]
        assert "linux" in schedule
        assert "github" in schedule
        session.send_keys("Escape")
        assert session.wait_for("Recent events", timeout=10)
        session.send_keys("q")


def test_bordered_panes_and_logo_on_large_terminal(tmp_path):
    command = mocked_command(tmp_path)
    with TmuxSession(command, cols=110, rows=20, env={"HOME": str(tmp_path)}) as session:
        assert session.wait_for("TASKCLUSTER", timeout=10)
        assert session.wait_for("Recent events", timeout=10)
        assert session.wait_for("linux", timeout=10)
        frame = session.capture()
        assert "▄▀▀ █▄░▄█" in frame
        assert "Space pause" in frame
        assert not (tmp_path / ".fleetroll" / "fleetroll.db").exists()
        session.send_keys("q")


def test_refresh_focus_key_queues_while_paused_and_runs_after_resume(tmp_path):
    command = mocked_command(tmp_path)
    with TmuxSession(command, cols=110, rows=20, env={"HOME": str(tmp_path)}) as session:
        assert session.wait_until(lambda: (tmp_path / "host-scan-called").exists(), timeout=10)
        session.send_keys("Space")
        assert session.wait_for("PAUSED", timeout=10)
        session.send_keys("r")
        assert session.wait_for("focus refresh queued", timeout=10)
        assert "starts on resume" in session.capture()
        session.send_keys("Space")
        assert session.wait_for("focus refresh complete: 1/1 hosts attempted", timeout=10)
        session.send_keys("q")


def test_short_terminal_can_scroll_to_separated_github_line(tmp_path):
    command = mocked_command(tmp_path)
    with TmuxSession(command, cols=110, rows=12, env={"HOME": str(tmp_path)}) as session:
        assert session.wait_for("linux", timeout=10)
        session.send_keys("]")
        assert session.wait_until(
            lambda: any(
                "GitHub" in line and "refs" in line for line in session.capture().splitlines()
            ),
            timeout=10,
        )
        session.send_keys("q")
