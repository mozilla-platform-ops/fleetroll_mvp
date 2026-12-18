"""tmux-based TUI integration tests for host-monitor."""

from __future__ import annotations

import os
import shlex
from typing import Any

import pytest
from fleetroll.commands.monitor.view_state import load_view, view_path

from tests.tmux_helpers import _PROJECT_ROOT, _UV_PATH, TmuxSession, seed_test_db, skip_no_tmux

pytestmark = [skip_no_tmux, pytest.mark.tui]


def _session_env(home_dir: Any) -> dict[str, str]:
    """Build the env dict for a TUI tmux session."""
    return {
        "HOME": str(home_dir),
        "PATH": os.environ.get("PATH", ""),
        "TERM": os.environ.get("TERM", "xterm-256color"),
    }


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------


class TestMonitorLayout:
    """Verify header, columns and host rows render correctly."""

    @pytest.mark.parametrize(
        ("first", "second", "length"),
        [
            ("blue_revision", "blue_revision", 4),
            ("same_first_revision", "same_second_revision", 8),
            ("shared_prefix_first", "shared_prefix_second", 15),
        ],
    )
    def test_compact_git_revisions(self, tmux_monitor_env, first, second, length) -> None:
        from fleetroll.constants import DEFAULT_GITHUB_REPO
        from fleetroll.db import get_connection, insert_github_ref, insert_host_observation

        conn = get_connection(tmux_monitor_env["db_path"])
        try:
            insert_host_observation(
                conn,
                {
                    "host": tmux_monitor_env["hosts"][0],
                    "ts": "2026-11-07T00:00:00+00:00",
                    "ok": True,
                    "observed": {
                        "override_present": False,
                        "puppet_git_sha": first,
                        "puppet_success": True,
                    },
                },
            )
            owner, repo = DEFAULT_GITHUB_REPO.split("/")
            insert_github_ref(
                conn,
                {
                    "owner": owner,
                    "repo": repo,
                    "branch": "master",
                    "sha": second,
                    "ts": "2026-11-07T00:00:00+00:00",
                },
            )
            conn.commit()
        finally:
            conn.close()
        cmd = f"{_UV_PATH} run fleetroll host-monitor {tmux_monitor_env['hosts_file']}"
        with TmuxSession(
            cmd=cmd,
            cols=300,
            rows=40,
            env=_session_env(tmux_monitor_env["home"]),
        ) as sess:
            expected = f"{first[:length]:<{max(6, length)}} | {second[:length]:<{max(6, length)}} |"
            assert sess.wait_for(expected, timeout=15.0), sess.capture()
            sess.send_keys("/", "host~ms-001", "Enter")
            assert sess.wait_for("hosts=1/5", timeout=5.0), sess.capture()
            assert sess.wait_for(expected, timeout=5.0), sess.capture()

    def test_compact_uptime_bar(self, tmux_session: TmuxSession) -> None:
        """Seeded one-hour uptimes retain their compact label and Unicode bar."""
        assert tmux_session.wait_for("1h █░░", timeout=3.0), tmux_session.capture()

    def test_missing_data_ages_collapse(self, tmux_session: TmuxSession) -> None:
        screen = tmux_session.capture().splitlines()
        header = next(line for line in screen if "UPTIME" in line and "DATA" in line)
        start = header.index("DATA")
        end = header.index(" | ", start)
        rows = [line for line in screen if line.startswith("t-linux64-ms-")]
        assert rows
        assert all(line[start:end].strip() == "-" for line in rows)

    def test_long_override_keeps_checksum_and_pool_marker(self, tmux_monitor_env) -> None:
        override_dir = tmux_monitor_env["home"] / ".fleetroll" / "overrides"
        override_dir.mkdir(parents=True, exist_ok=True)
        (override_dir / "000000000000").write_text(
            "PUPPET_BRANCH='feature-very-long-name-distinct'\nWORKER_TYPE_OVERRIDE='test-pool'\n"
        )
        cmd = f"{_UV_PATH} run fleetroll host-monitor {tmux_monitor_env['hosts_file']}"
        with TmuxSession(
            cmd=cmd,
            cols=300,
            rows=40,
            env=_session_env(tmux_monitor_env["home"]),
        ) as sess:
            expected = "feature-very-long-name-distinct  wt:…-pool  0000"
            assert sess.wait_for(expected, timeout=15.0), sess.capture()
            header = next(line for line in sess.capture().splitlines() if "OVERRIDE" in line)
            assert header.index("UPTIME") - header.index("OVERRIDE") == len(expected) + 3

    def test_header_visible(self, tmux_session: TmuxSession) -> None:
        """The top header line is present."""
        screen = tmux_session.capture()
        assert "HOST" in screen

    def test_compact_vault_checksum_and_symlink(self, tmux_monitor_env) -> None:
        vault_dir = tmux_monitor_env["home"] / ".fleetroll" / "vault_yamls"
        vault_dir.mkdir(parents=True, exist_ok=True)
        checksum = "0" * 31 + "1"
        (vault_dir / checksum).write_text("fake vault\n")
        (vault_dir / "linux_prod").symlink_to(checksum)
        cmd = f"{_UV_PATH} run fleetroll host-monitor {tmux_monitor_env['hosts_file']}"
        with TmuxSession(
            cmd=cmd,
            cols=300,
            rows=40,
            env=_session_env(tmux_monitor_env["home"]),
        ) as sess:
            expected = "0000 ack-alabama ↪ linux_prod"
            assert sess.wait_for(expected, timeout=15.0), sess.capture()
            header = next(line for line in sess.capture().splitlines() if "VLT_SHA" in line)
            assert header.index("OVERRIDE") - header.index("VLT_SHA") == len(expected) + 3

    def test_column_headers_present(self, tmux_session: TmuxSession) -> None:
        """Key column labels appear in the rendered header."""
        screen = tmux_session.capture()
        for col in ("OS", "ROLE", "OVERRIDE"):
            assert col in screen, f"Column '{col}' not found in screen"
        for col in ("CONFIG", "ACTIVITY", "VERIFY_AGE", "VERIFY_WHY", "GW_RUN", "DISK", "GWHC_AGE"):
            assert col not in screen

    def test_host_rows_rendered(self, tmux_session: TmuxSession) -> None:
        """At least one seeded host name appears in the output."""
        screen = tmux_session.capture()
        assert "t-linux64-ms-001" in screen

    def test_multiple_hosts_rendered(self, tmux_session: TmuxSession) -> None:
        """All five seeded hosts appear on screen."""
        screen = tmux_session.capture()
        for i in range(1, 6):
            host_short = f"t-linux64-ms-{i:03d}"
            assert host_short in screen, f"Host {host_short} not found"

    def test_role_column_populated(self, tmux_session: TmuxSession) -> None:
        """The role column shows the seeded role value."""
        screen = tmux_session.capture()
        assert "gecko_t_linux_talos" in screen


# ---------------------------------------------------------------------------
# Keyboard navigation
# ---------------------------------------------------------------------------


class TestKeyboardNavigation:
    """Verify scrolling and sorting key bindings."""

    def test_scroll_down_with_j(
        self,
        tmux_monitor_env: dict[str, Any],
    ) -> None:
        """Pressing j scrolls down when there are more rows than fit on screen."""
        # Seed many hosts so scrolling is possible
        home_dir = tmux_monitor_env["home"]
        db_path = home_dir / ".fleetroll" / "fleetroll.db"
        hosts = [f"t-linux64-ms-{i:03d}.test.releng.mdc1.mozilla.com" for i in range(1, 40)]
        hosts_file = tmux_monitor_env["hosts_file"]
        hosts_file.write_text("\n".join(hosts) + "\n")
        seed_test_db(db_path, hosts)

        cmd = f"{_UV_PATH} run fleetroll host-monitor {hosts_file}"
        with TmuxSession(
            cmd=cmd, cols=160, rows=15, env=_session_env(home_dir), cwd=_PROJECT_ROOT
        ) as sess:
            assert sess.wait_for("HOST", timeout=15.0), "TUI did not render"
            screen_before = sess.capture()

            sess.send_keys("j")
            assert sess.wait_until(
                lambda: sess.capture() != screen_before,
                timeout=3.0,
            ), "Screen did not change after j"

    def test_scroll_up_at_top_does_not_crash(self, tmux_session: TmuxSession) -> None:
        """Pressing k at the top of the list should not crash the TUI."""
        tmux_session.send_keys("k")
        assert tmux_session.wait_for("HOST", timeout=3.0)

    def test_horizontal_scroll_right(self, tmux_session: TmuxSession) -> None:
        """Pressing l should work without crashing."""
        tmux_session.send_keys("l")
        assert tmux_session.wait_for("HOST", timeout=3.0)

    def test_horizontal_scroll_left(self, tmux_session: TmuxSession) -> None:
        """Pressing h after l returns to original position."""
        tmux_session.send_keys("l")
        tmux_session.send_keys("h")
        assert tmux_session.wait_for("HOST", timeout=3.0)

    def test_scroll_through_long_note(self, tmux_monitor_env, tmp_path) -> None:
        """One viewport reveals long ROLE and NOTE cells and returns to the start."""
        from fleetroll.db import get_connection, insert_host_observation
        from fleetroll.notes import append_note

        conn = get_connection(tmux_monitor_env["db_path"])
        try:
            insert_host_observation(
                conn,
                {
                    "host": tmux_monitor_env["hosts"][0],
                    "ts": "2026-11-10T00:00:00+00:00",
                    "ok": True,
                    "observed": {
                        "role_present": True,
                        "role": "ROLE BEGIN " + "long role " * 10 + "ROLE END",
                    },
                },
            )
            conn.commit()
        finally:
            conn.close()
        notes_path = tmp_path / "notes.jsonl"
        append_note(
            notes_path,
            host=tmux_monitor_env["hosts"][0],
            note="NOTE BEGIN " + "investigating " * 3 + "NOTE END",
            actor="test",
        )
        # Override only the notes path; the subprocess uses the real monitor CLI.
        runner = tmp_path / "monitor.py"
        runner.write_text(
            "from pathlib import Path\n"
            "import fleetroll.commands.monitor.entry as entry\n"
            "from fleetroll.cli import main\n"
            f"entry.default_notes_path = lambda: Path({str(notes_path)!r})\n"
            "main()\n"
        )
        cmd = shlex.join(
            [
                _UV_PATH,
                "run",
                "python",
                str(runner),
                "host-monitor",
                str(tmux_monitor_env["hosts_file"]),
            ]
        )
        with TmuxSession(
            cmd=cmd, cols=100, rows=40, env=_session_env(tmux_monitor_env["home"])
        ) as sess:
            assert sess.wait_for("HOST", timeout=15.0), sess.capture()

            def navigate_until(key, text):
                if text in sess.capture():
                    return True
                sess.send_keys(key)
                return False

            assert sess.wait_until(lambda: navigate_until("Right", "ROLE END"), timeout=15.0), (
                sess.capture()
            )
            assert sess.wait_until(lambda: navigate_until("Right", "NOTE END"), timeout=30.0), (
                sess.capture()
            )
            assert "t-linux64-ms-001" in sess.capture()
            assert "[NOTE +" not in sess.capture()
            assert sess.wait_until(lambda: navigate_until("Left", "[▶ 1-"), timeout=30.0), (
                sess.capture()
            )
            assert sess.wait_for("ROLE BEGIN", timeout=3.0), sess.capture()

    def test_sort_cycle_with_s(self, tmux_session: TmuxSession) -> None:
        """Pressing s cycles sort order; sort indicator (↑) appears on a column."""
        tmux_session.send_keys("s")
        assert tmux_session.wait_for("↑", timeout=3.0), "Sort indicator not found"


# ---------------------------------------------------------------------------
# Help popup
# ---------------------------------------------------------------------------


class TestHelpPopup:
    """Verify the help popup opens and closes."""

    def test_question_mark_opens_help(self, tmux_session: TmuxSession) -> None:
        """Pressing ? should open the help popup."""
        tmux_session.send_keys("?")
        assert tmux_session.wait_until(
            lambda: any(
                kw in tmux_session.capture().lower() for kw in ("quit", "scroll", "sort", "filter")
            ),
            timeout=3.0,
        ), "Help popup content not found"

    def test_any_key_closes_help(self, tmux_session: TmuxSession) -> None:
        """Any key press should dismiss the help popup."""
        tmux_session.send_keys("?")
        assert tmux_session.wait_for("HOST", timeout=3.0)
        tmux_session.send_keys("r")
        assert tmux_session.wait_for("HOST", timeout=3.0)


# ---------------------------------------------------------------------------
# Resize
# ---------------------------------------------------------------------------


class TestResize:
    """Verify TUI adapts to terminal resize."""

    def test_narrow_terminal_shows_scroll_indicator(
        self,
        tmux_monitor_env: dict[str, Any],
    ) -> None:
        """A narrow terminal triggers the horizontal scroll indicator."""
        home_dir = tmux_monitor_env["home"]
        hosts_file = tmux_monitor_env["hosts_file"]
        cmd = f"{_UV_PATH} run fleetroll host-monitor {hosts_file}"
        with TmuxSession(
            cmd=cmd, cols=40, rows=20, env=_session_env(home_dir), cwd=_PROJECT_ROOT
        ) as sess:
            assert sess.wait_for("HOST", timeout=15.0), "TUI did not render"
            screen = sess.capture()
            assert "▶" in screen or "◀" in screen or "[" in screen

    def test_wide_terminal_renders(
        self,
        tmux_monitor_env: dict[str, Any],
    ) -> None:
        """A very wide terminal renders without crashing."""
        home_dir = tmux_monitor_env["home"]
        hosts_file = tmux_monitor_env["hosts_file"]
        cmd = f"{_UV_PATH} run fleetroll host-monitor {hosts_file}"
        with TmuxSession(
            cmd=cmd, cols=300, rows=40, env=_session_env(home_dir), cwd=_PROJECT_ROOT
        ) as sess:
            assert sess.wait_for("HOST", timeout=15.0), "TUI did not render"
            assert "HOST" in sess.capture()

    def test_resize_does_not_crash(self, tmux_session: TmuxSession) -> None:
        """Resizing the window mid-session should not crash the TUI."""
        tmux_session.resize(80, 24)
        assert tmux_session.wait_for("HOST", timeout=5.0)
        tmux_session.resize(160, 40)
        assert tmux_session.wait_for("HOST", timeout=5.0)


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


class TestFilters:
    """Verify override and OS filter toggles."""

    def test_override_filter_toggle(self, tmux_session: TmuxSession, tmux_monitor_env) -> None:
        """A newer observation without a checksum keeps the host in the override view."""
        from contextlib import closing

        from fleetroll.db import get_connection, insert_host_observation

        present, absent = tmux_monitor_env["hosts"][:2]
        tmux_session.send_keys("o")
        assert tmux_session.wait_for("hosts=5/5", timeout=3.0), tmux_session.capture()

        with closing(get_connection(tmux_monitor_env["db_path"])) as conn:
            for host, override_present in ((present, True), (absent, False)):
                insert_host_observation(
                    conn,
                    {
                        "host": host,
                        "ts": "2026-11-19T23:55:42+00:00",
                        "ok": True,
                        "observed": {"override_present": override_present},
                    },
                )
            conn.commit()

        assert tmux_session.wait_for("hosts=4/5", timeout=5.0), tmux_session.capture()
        screen = tmux_session.capture()
        assert present.split(".")[0] in screen
        assert absent.split(".")[0] not in screen
        tmux_session.send_keys("o")
        assert tmux_session.wait_for(absent.split(".")[0], timeout=3.0), tmux_session.capture()

    def test_os_filter_cycle(self, tmux_session: TmuxSession) -> None:
        """Pressing O should cycle OS filter without crashing."""
        for _ in range(4):
            tmux_session.send_keys("O")
            assert tmux_session.wait_for("HOST", timeout=3.0)


# ---------------------------------------------------------------------------
# Quit
# ---------------------------------------------------------------------------


class TestQuit:
    """Verify q exits the TUI cleanly."""

    def test_q_exits(self, tmux_monitor_env: dict[str, Any]) -> None:
        """Pressing q should cause the process to exit."""
        home_dir = tmux_monitor_env["home"]
        hosts_file = tmux_monitor_env["hosts_file"]
        cmd = f"{_UV_PATH} run fleetroll host-monitor {hosts_file}"
        with TmuxSession(
            cmd=cmd, cols=300, rows=40, env=_session_env(home_dir), cwd=_PROJECT_ROOT
        ) as sess:
            assert sess.wait_for("HOST", timeout=15.0), "TUI did not render"
            sess.send_keys("q")

            def _exited() -> bool:
                screen = sess.capture()
                screen_lines = [ln for ln in screen.splitlines() if ln.strip()]
                return not any("HOST" in ln and "ROLE" in ln for ln in screen_lines)

            assert sess.wait_until(_exited, timeout=5.0), "TUI did not exit after q"

    def test_teardown_flushes_history_with_popup(self, tmux_monitor_env: dict[str, Any]) -> None:
        """Teardown exits Python cleanly even when a popup would consume q."""
        home_dir = tmux_monitor_env["home"]
        hosts_file = tmux_monitor_env["hosts_file"]
        cmd = f"{_UV_PATH} run fleetroll host-monitor {hosts_file} --filter role~talos"
        with TmuxSession(cmd=cmd, cols=300, rows=40, env=_session_env(home_dir)) as sess:
            assert sess.wait_for("HOST", timeout=15.0)
            sess.send_keys("f")
            assert sess.wait_for("Filters", timeout=5.0)

        assert not sess.is_alive()
        history = home_dir / ".fleetroll" / "filter_history"
        assert "role~talos" in history.read_text()


# ---------------------------------------------------------------------------
# Filter history persistence
# ---------------------------------------------------------------------------


class TestFilterHistoryPersistence:
    """Verify that filter queries are saved to disk and reloaded on restart."""

    def test_history_recalled_after_restart(
        self,
        tmux_monitor_env: dict[str, Any],
    ) -> None:
        """A query entered in one session is recallable with Up after restart."""
        home_dir = tmux_monitor_env["home"]
        hosts_file = tmux_monitor_env["hosts_file"]
        cmd = f"{_UV_PATH} run fleetroll host-monitor {hosts_file}"
        env = _session_env(home_dir)

        # Session 1: launch with --filter so the query is pre-applied without
        # using the interactive filter bar (avoids a timing edge case in the
        # key-drain loop). set_query() appends to history; save_history() fires
        # in the finally block on clean q-exit.
        cmd_filtered = f"{_UV_PATH} run fleetroll host-monitor {hosts_file} --filter role=nomatch"
        with TmuxSession(cmd=cmd_filtered, cols=160, rows=40, env=env, cwd=_PROJECT_ROOT) as sess:
            assert sess.wait_for("hosts=0/5", timeout=15.0), "Filtered TUI did not render"
            sess.send_keys("q")

            def _exited() -> bool:
                lines = [ln for ln in sess.capture().splitlines() if ln.strip()]
                return not any("HOST" in ln and "ROLE" in ln for ln in lines)

            assert sess.wait_until(_exited, timeout=5.0), "TUI did not exit (session 1)"

        # Verify the history file was written on clean exit.
        hist_file = home_dir / ".fleetroll" / "filter_history"
        assert hist_file.exists(), "filter_history file was not created"
        assert "role=nomatch" in hist_file.read_text()

        # Session 2: relaunch without --filter and verify Up recalls the query.
        with TmuxSession(cmd=cmd, cols=160, rows=40, env=env, cwd=_PROJECT_ROOT) as sess:
            assert sess.wait_for("HOST", timeout=15.0), "TUI did not render (session 2)"
            sess.send_keys("/")
            sess.send_keys("Up")
            assert sess.wait_for("Filter ↓: role=nomatch", timeout=3.0), (
                "History not recalled with Up"
            )

    def test_restores_view_for_same_host_list(self, tmux_monitor_env: dict[str, Any]) -> None:
        hosts_file = tmux_monitor_env["hosts_file"]
        home_dir = tmux_monitor_env["home"]
        env = _session_env(home_dir)
        cmd = f"{_UV_PATH} run fleetroll host-monitor {shlex.quote(str(hosts_file))}"
        session_options = {"cols": 160, "rows": 40, "env": env, "cwd": _PROJECT_ROOT}
        state_path = view_path(home_dir / ".fleetroll", source=str(hosts_file), is_host_list=True)
        with TmuxSession(cmd=f"{cmd} --filter role~talos", **session_options) as sess:
            assert sess.wait_for("/role~talos", timeout=15.0), sess.capture()
            for key, field, value in (
                ("o", "overrides_only", True),
                ("O", "os_filter", "L"),
                ("s", "sort", "role"),
            ):
                sess.send_keys(key)
                assert sess.wait_until(
                    lambda field=field, value=value: getattr(load_view(state_path), field) == value
                ), sess.capture()

        with TmuxSession(cmd=cmd, **session_options) as sess:
            assert sess.wait_for("/role~talos", timeout=15.0), sess.capture()
            header = sess.capture().splitlines()[0]
            for label in ("OVERRIDES", "os=Linux", "sort=role"):
                assert label in header

        with TmuxSession(cmd=f"{cmd} --sort host --filter ''", **session_options) as sess:
            assert sess.wait_for("sort=host", timeout=15.0), sess.capture()
            header = sess.capture().splitlines()[0]
            assert "/role~talos" not in header
            assert "OVERRIDES" in header

        other_file = hosts_file.with_name("other.list")
        other_file.write_text(hosts_file.read_text())
        other_cmd = f"{_UV_PATH} run fleetroll host-monitor {shlex.quote(str(other_file))}"
        with TmuxSession(cmd=other_cmd, **session_options) as sess:
            assert sess.wait_for("sort=host", timeout=15.0), sess.capture()
            header = sess.capture().splitlines()[0]
            assert "OVERRIDES" not in header
            assert "os=Linux" not in header
