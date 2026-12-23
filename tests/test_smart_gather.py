"""Tests of smart gather scheduling decisions."""

from datetime import UTC, datetime, timedelta

import pytest
from fleetroll.smart_gather import (
    GithubSummary,
    HostSchedule,
    Priority,
    ScanSummary,
    SchedulePolicy,
    ScheduleStore,
    format_compact_scan_summary,
    format_scan_summary,
    load_inventories,
    schedule_host,
)
from fleetroll.smart_gather_runtime import Watcher
from fleetroll.smart_gather_tui import (
    LOGO,
    DashboardCell,
    DashboardRow,
    ViewState,
    _age,
    dashboard_cell_label,
    dashboard_lines,
    draw_events_screen,
    draw_schedule_screen,
    draw_screen,
    framed_lines,
    logo_status_column,
    screen_lines,
    watcher_header,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
POLICY = SchedulePolicy()


def test_focus_refresh_queues_bounded_batches_and_respects_pause():
    linux = [f"linux-{n}" for n in range(23)]
    watcher = Watcher({"linux": linux, "mac": ["mac-1"]}, {"linux"}, POLICY, start_paused=True)
    batches = []
    watcher.host_scan = lambda store, platform, hosts: batches.append((platform, hosts))

    watcher.request_focus_refresh()
    assert "starts on resume" in watcher.events[-1]
    watcher.request_focus_refresh()
    assert "already queued" in watcher.events[-1]
    assert not watcher.run_focus_batch(None, "linux")
    assert not batches

    watcher.toggle_pause()
    assert watcher.run_focus_batch(None, "linux")
    assert watcher.refresh_done == 20
    assert watcher.run_focus_batch(None, "linux")
    assert [len(hosts) for _, hosts in batches] == [20, 3]
    assert [host for _, hosts in batches for host in hosts] == linux
    assert not watcher.refresh_pending
    assert "23/23 hosts attempted" in watcher.events[-1]


def test_focus_refresh_includes_all_focused_platforms_and_deduplicates():
    watcher = Watcher(
        {"linux": ["a", "a"], "mac": ["b"], "windows": ["c"]},
        {"linux", "mac"},
        POLICY,
    )
    watcher.request_focus_refresh()
    assert watcher.refresh_pending == {"linux": ["a"], "mac": ["b"]}
    assert watcher.refresh_total == 2


def test_unseen_hosts_are_due_for_both_priorities():
    for priority in Priority:
        decision = schedule_host(HostSchedule(priority), NOW, POLICY)
        assert decision.due_at == NOW
        assert decision.reason == "never attempted"


@pytest.mark.parametrize(
    ("priority", "override", "interval"),
    [
        (Priority.FOCUS, True, timedelta(minutes=3)),
        (Priority.FOCUS, False, timedelta(minutes=10)),
        (Priority.FOCUS, None, timedelta(minutes=10)),
        (Priority.INFREQUENT, True, timedelta(days=1)),
    ],
)
def test_successful_hosts_follow_platform_and_override_policy(priority, override, interval):
    host = HostSchedule(priority, last_attempt=NOW, override_present=override)
    assert schedule_host(host, NOW, POLICY).due_at == NOW + interval


@pytest.mark.parametrize(("failures", "minutes"), [(1, 10), (2, 20), (3, 40), (100, 60)])
def test_failures_back_off_even_with_override(failures, minutes):
    host = HostSchedule(Priority.FOCUS, NOW, failures, True)
    decision = schedule_host(host, NOW, POLICY)
    assert decision.due_at == NOW + timedelta(minutes=minutes)
    assert decision.reason == "failure backoff"


def test_background_retry_does_not_exceed_normal_interval():
    policy = SchedulePolicy(infrequent_interval=timedelta(minutes=15))
    host = HostSchedule(Priority.INFREQUENT, NOW, 3)
    assert schedule_host(host, NOW, policy).due_at == NOW + timedelta(minutes=15)


def test_invalid_policy_rejected():
    with pytest.raises(ValueError, match="intervals must be positive"):
        SchedulePolicy(focus_interval=timedelta(0))
    with pytest.raises(ValueError, match="maximum retry interval"):
        SchedulePolicy(retry_max=timedelta(minutes=1))


def test_scan_summary_is_one_line_and_includes_failure_counts():
    summary = ScanSummary(
        finished_at=NOW,
        population="linux",
        collector="host",
        attempted=5,
        succeeded=3,
        failed=1,
        unknown=1,
        elapsed=timedelta(seconds=2),
        next_due=NOW + timedelta(minutes=10),
        details="inspect\n/path/to/log",
    )
    line = format_scan_summary(summary)
    assert "\n" not in line
    assert "linux host partial attempted=5 ok=3 failed=1 unknown=1" in line
    assert "details=inspect /path/to/log" in line
    assert "next=2026-01-01T00:10:00+00:00" in line


def test_partial_and_complete_failure_are_distinct():
    base = {
        "finished_at": NOW,
        "population": "linux",
        "collector": "host",
        "attempted": 280,
        "unknown": 0,
        "elapsed": timedelta(seconds=1),
    }
    assert " host partial " in format_scan_summary(ScanSummary(**base, succeeded=279, failed=1))
    assert " host failed " in format_scan_summary(ScanSummary(**base, succeeded=0, failed=280))


def test_compact_scan_summary_keeps_counts_and_details():
    summary = ScanSummary(
        NOW,
        "linux",
        "host",
        20,
        19,
        1,
        0,
        timedelta(seconds=11),
        next_due=NOW + timedelta(minutes=10),
        details="/path/to/log",
    )
    compact = format_compact_scan_summary(summary)
    assert "linux host partial 19/20 ok 1 fail details 11.0s next 10m" in compact
    assert len(compact) <= 80
    assert "attempted=20" in format_scan_summary(summary)
    assert "/path/to/log" in format_scan_summary(summary)


def test_recent_last_age_is_stable_but_next_keeps_seconds():
    assert _age(NOW - timedelta(seconds=1), NOW) == "<1m"
    assert _age(NOW - timedelta(seconds=59), NOW) == "<1m"
    assert _age(NOW - timedelta(seconds=60), NOW) == "1m"
    assert _age(NOW + timedelta(seconds=20), NOW, future=True) == "20s"


def test_header_shows_running_activity_and_next_due_without_spinning_when_paused():
    rows = [DashboardRow("linux", DashboardCell("ok", next=NOW + timedelta(minutes=3)))]
    paused = watcher_header(
        NOW, rows, paused=True, active=False, target=None, failure=None, frame=0
    )
    assert "|| PAUSED" in paused
    assert (
        watcher_header(NOW, rows, paused=True, active=False, target=None, failure=None, frame=1)
        == paused
    )
    running = watcher_header(
        NOW, rows, paused=False, active=False, target=None, failure=None, frame=1
    )
    assert "RUNNING" in running
    assert "next scan in 3m" in running
    assert "evaluation" not in running
    due = [DashboardRow("linux", DashboardCell("ok", next=NOW))]
    assert "next scan now" in watcher_header(
        NOW, due, paused=False, active=False, target=None, failure=None, frame=0
    )
    scanning = watcher_header(
        NOW, rows, paused=False, active=True, target=("linux", "host"), failure=None, frame=0
    )
    assert "scanning linux host" in scanning
    stopped = watcher_header(
        NOW, rows, paused=False, active=False, target=None, failure="db error", frame=0
    )
    assert "STOPPED" in stopped
    assert "RUNNING" not in stopped


def test_running_header_cycles_through_braille_orbit():
    frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    for index, character in enumerate(frames):
        header = watcher_header(
            NOW, [], paused=False, active=False, target=None, failure=None, frame=index
        )
        assert f"{character} RUNNING" in header
    assert watcher_header(
        NOW, [], paused=False, active=False, target=None, failure=None, frame=10
    ) == (watcher_header(NOW, [], paused=False, active=False, target=None, failure=None, frame=0))


def test_store_survives_restart_and_preserves_override_on_failure(tmp_path):
    path = tmp_path / "schedules.db"
    store = ScheduleStore(path)
    store.record("host", NOW, succeeded=True, override_present=True)
    store.record("host", NOW + timedelta(minutes=3), succeeded=False)
    store.close()
    store = ScheduleStore(path)
    state = store.get("host", Priority.FOCUS)
    assert state.override_present is True
    assert state.consecutive_failures == 1
    assert state.last_attempt == NOW + timedelta(minutes=3)
    store.record("host", NOW + timedelta(minutes=13), succeeded=True, override_present=False)
    state = store.get("host", Priority.FOCUS)
    assert state.override_present is False
    assert state.consecutive_failures == 0
    store.close()


def test_read_only_store_does_not_create_missing_database(tmp_path):
    path = tmp_path / "missing" / "schedule.db"
    store = ScheduleStore(path, read_only=True)
    assert store.get("unknown", Priority.FOCUS).last_attempt is None
    store.close()
    assert not path.parent.exists()


def test_source_schedules_are_independent_of_one_another_and_hosts(tmp_path):
    path = tmp_path / "schedule.db"
    store = ScheduleStore(path)
    store.record("host", NOW, succeeded=False)
    store.record_source("linux", "tc", NOW, succeeded=True)
    store.record_source("all", "github", NOW, succeeded=False)
    store.close()
    store = ScheduleStore(path, read_only=True)
    assert store.get("host", Priority.FOCUS).consecutive_failures == 1
    assert store.get_source("linux", "tc", Priority.FOCUS).consecutive_failures == 0
    assert store.get_source("all", "github", Priority.FOCUS).consecutive_failures == 1
    assert store.get_source("mac", "tc", Priority.INFREQUENT).last_attempt is None
    store.close()


def test_old_source_schedule_can_be_read_and_migrated(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE source_schedule (population TEXT, source TEXT, last_attempt TEXT, "
            "last_success TEXT, failures INTEGER, PRIMARY KEY (population, source))"
        )
        conn.execute(
            "INSERT INTO source_schedule VALUES (?, ?, ?, ?, ?)",
            ("linux", "tc", NOW.isoformat(), None, 1),
        )
    readonly = ScheduleStore(path, read_only=True)
    assert readonly.get_source("linux", "tc", Priority.FOCUS).outcome is None
    assert readonly.get_github_summary() is None
    readonly.close()
    writable = ScheduleStore(path)
    writable.record_source("linux", "tc", NOW, succeeded=False, outcome="partial")
    assert writable.get_source("linux", "tc", Priority.FOCUS).outcome == "partial"
    writable.close()


def test_github_components_persist_and_unknown_attempt_replaces_stale_counts(tmp_path):
    path = tmp_path / "schedule.db"
    store = ScheduleStore(path)
    summary = GithubSummary(4, 5, 335, 2, False)
    store.record_source(
        "all", "github", NOW, succeeded=False, outcome="partial", github_summary=summary
    )
    store.close()
    store = ScheduleStore(path, read_only=True)
    assert store.get_github_summary() == summary
    assert store.get_source("all", "github", Priority.FOCUS).outcome == "partial"
    store.close()
    store = ScheduleStore(path)
    store.record_source(
        "all",
        "github",
        NOW + timedelta(minutes=10),
        succeeded=False,
        github_summary=GithubSummary(),
    )
    assert store.get_github_summary() == GithubSummary()
    store.close()


def test_github_summary_displays_unknown_and_healthy_pool_without_misleading_success():
    from fleetroll.smart_gather_tui import github_dashboard_lines

    unknown = " ".join(github_dashboard_lines(DashboardCell("failed"), 120, NOW))
    assert "refs unknown" in unknown
    assert "override coverage unknown" in unknown
    assert "fetch failed" in unknown
    assert "last attempt unknown" in unknown
    healthy = " ".join(
        github_dashboard_lines(
            DashboardCell("ok", github_summary=GithubSummary(5, 5, 0, 0, True)), 120, NOW
        )
    )
    assert "refs 5/5 fetched" in healthy
    assert "0 overrides unknown" in healthy
    assert "Windows pools" not in healthy


def test_load_inventory_includes_unknown_hosts_and_rejects_cross_platform_duplicates(tmp_path):
    linux = tmp_path / "linux.list"
    mac = tmp_path / "mac.list"
    linux.write_text("# fqdn: example.com\nfirst\nsecond\nfirst\n")
    mac.write_text("mac.example.com\n")
    assert load_inventories({"linux": linux, "mac": mac}) == {
        "linux": ["first.example.com", "second.example.com"],
        "mac": ["mac.example.com"],
    }
    mac.write_text("first.example.com\n")
    with pytest.raises(ValueError, match="listed in both"):
        load_inventories({"linux": linux, "mac": mac})


def test_fixed_status_and_help_surround_scrolling_events():
    lines = screen_lines("watching", ["one", "two", "three", "four"], 4, 80, scroll=1)
    assert lines == ["watching", "two", "three", "q quit  ↑/↓ scroll  End latest"]
    assert screen_lines("watching", ["event"], 1, 80) == ["watching"]
    assert screen_lines("watching", ["event"], 2, 80) == [
        "watching",
        "q quit  ↑/↓ scroll  End latest",
    ]


def test_view_state_scrolls_without_changing_fixed_lines():
    view = ViewState()
    assert view.key(ord("k"), up=1000, down=1001, end=1002, event_count=3)
    assert view.scroll == 1
    assert view.key(1002, up=1000, down=1001, end=1002, event_count=3)
    assert view.scroll == 0
    assert not view.key(ord("q"), up=1000, down=1001, end=1002, event_count=3)


def test_view_scrolling_stops_at_viewport_boundaries():
    view = ViewState(focus="dashboard")
    args = {"up": 1000, "down": 1001, "end": 1002, "event_count": 3, "dashboard_count": 4}
    for key in (1001, ord("j"), ord("]")):
        assert view.key(key, **args, dashboard_visible=4, event_visible=3)
    assert view.dashboard_scroll == 0
    for _ in range(10):
        view.key(1001, **args, dashboard_visible=2, event_visible=2)
    assert view.dashboard_scroll == 2
    view.focus = "events"
    view.key(1000, **args, dashboard_visible=4, event_visible=3)
    assert view.scroll == 0
    for _ in range(10):
        view.key(1000, **args, dashboard_visible=4, event_visible=2)
    assert view.scroll == 1


def test_tab_changes_focused_pane_and_end_follows_events():
    view = ViewState()
    assert view.key(ord("\t"), up=1000, down=1001, end=1002, event_count=5, dashboard_count=4)
    assert view.focus == "dashboard"
    assert view.key(1001, up=1000, down=1001, end=1002, event_count=5, dashboard_count=4)
    assert view.dashboard_scroll == 1
    assert view.scroll == 0
    assert view.key(1002, up=1000, down=1001, end=1002, event_count=5, dashboard_count=4)
    assert view.focus == "events"
    assert view.scroll == 0


def test_scrolled_events_stay_anchored_until_follow_resumes():
    view = ViewState()
    view.sync_events(10, 10)
    view.scroll = 3
    view.sync_events(12, 12)
    assert view.scroll == 5
    assert view.key(1002, up=1000, down=1001, end=1002, event_count=12)
    view.sync_events(13, 13)
    assert view.scroll == 0


def test_bordered_panes_use_remaining_height_for_events_and_logo():
    dashboard = ["POPULATION  HOST", "linux       ok", "mac         ok"]
    events = [f"event {number}" for number in range(30)]
    view = ViewState()
    small, _, _, logo_count = framed_lines("PAUSED", events, 12, 80, view, dashboard, True)
    large, _, _, large_logo_count = framed_lines("PAUSED", events, 24, 80, view, dashboard, True)
    assert len(small) == 12
    assert len(large) == 24
    assert all(len(line) <= 80 for line in large)
    assert "Populations" not in "\n".join(large)
    assert any("Recent events" in line and line.startswith("┌") for line in large)
    assert large[0].startswith(LOGO[0])
    assert large[1].startswith(LOGO[1])
    assert "PAUSED" in large[1]
    assert large[2].startswith("┌────")
    assert large_logo_count == len(LOGO)
    assert logo_count == len(LOGO)
    assert sum("event " in line for line in large) >= sum("event " in line for line in small)


def test_tiny_terminal_uses_unframed_fallback():
    lines, _, _, logo_count = framed_lines("PAUSED", [], 2, 20, ViewState(), [], True)
    assert lines == ["PAUSED", "Space resume  q quit"]
    assert logo_count == 0


def test_recent_events_follow_latest_and_grow_on_large_terminals():
    dashboard = ["POPULATION  HOST", "linux ok"]
    events = [f"event {index:02}" for index in range(30)]
    view = ViewState(scroll=8)
    normal, _, _, _ = framed_lines("RUNNING", events, 24, 80, view, dashboard, False)
    tall, _, _, _ = framed_lines("RUNNING", events, 40, 80, view, dashboard, False)
    assert sum("event " in line for line in normal) == 3
    assert sum("event " in line for line in tall) == 5
    assert any("event 29" in line for line in normal)
    assert not any("event 26" in line for line in normal)
    assert all(line for line in normal[2:-1])
    assert "e events" in normal[-1]


def test_full_event_view_scrolls_and_shows_follow_status(mocker):
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (5, 40)
    events = [f"event {index} long message" for index in range(5)]
    draw_events_screen(screen, events, 1, 6)
    screen.addstr.assert_any_call(0, 0, " EVENTS  |  SCROLLED")
    screen.addstr.assert_any_call(1, 0, "1 long message")
    screen.addstr.assert_any_call(3, 0, "3 long message")
    assert any("Esc/e back" in call.args[2] for call in screen.addstr.call_args_list)


def test_header_keeps_activity_beside_logo_and_falls_back_on_narrow_terminal():
    dashboard = ["POPULATION  HOST", "linux ok"]
    status = "⠋ RUNNING · scanning linux host"
    wide, _, _, logo_count = framed_lines(status, [], 14, 110, ViewState(), dashboard, False)
    assert logo_count == 2
    assert wide[0].startswith(LOGO[0])
    assert wide[1].startswith(LOGO[1])
    assert "⠋ RUNNING" in wide[1]
    assert "scanning linux host" in wide[1]
    assert wide[2].startswith("┌────")
    compact_width = len(LOGO[0]) + 3 + len("⠋ RUNNING") + 1
    compact, _, _, logo_count = framed_lines(
        status, [], 14, compact_width, ViewState(), dashboard, False
    )
    assert logo_count == 2
    assert "⠋ RUNNING" in compact[1]
    assert "scanning linux host" in compact[2]
    narrow, _, _, logo_count = framed_lines(status, [], 14, 40, ViewState(), dashboard, False)
    assert logo_count == 0
    assert "SMART GATHER" in narrow[0]
    assert "RUNNING" in narrow[0]
    assert "scanning linux host" in narrow[1]
    assert narrow[2].startswith("┌────")


def test_logo_status_is_centered_in_a_stable_field():
    one_digit = "⠋ RUNNING · next scan in 9s"
    two_digits = "⠋ RUNNING · next scan in 10s"
    start = max(map(len, LOGO)) + 3
    assert logo_status_column(110, one_digit) > start
    assert logo_status_column(110, one_digit) == logo_status_column(110, two_digits)
    assert logo_status_column(start + len(one_digit), one_digit) == start
    assert logo_status_column(110, "|| PAUSED") == start + (110 - start - len("|| PAUSED")) // 2
    lines, _, _, _ = framed_lines(
        one_digit, [], 14, 110, ViewState(), ["POPULATION", "linux"], False
    )
    assert lines[1].index(one_digit) == logo_status_column(110, one_digit)


def test_schedule_screen_scrolls_rows_and_columns(mocker):
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (4, 16)
    lines = ["first row", "second long row of data", "third row"]
    draw_schedule_screen(screen, lines, vertical=1, horizontal=7)
    screen.addstr.assert_any_call(1, 0, "long row of dat")
    screen.addstr.assert_any_call(2, 0, "ow")


def test_draw_screen_pins_footer_and_clips_to_terminal(mocker):
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (3, 12)
    draw_screen(screen, "watching", ["old", "new"], ViewState())
    assert [call.args for call in screen.addstr.call_args_list] == [
        (0, 0, "watching"),
        (1, 0, "new"),
        (2, 0, "q quit  ↑/↓"),
    ]
    screen.move.assert_called_once_with(0, 11)


def test_dashboard_uses_one_row_per_population_and_optional_last_age():
    rows = [
        DashboardRow(
            "linux",
            DashboardCell(
                "1/2 seen", NOW, NOW + timedelta(minutes=3), observed=1, total=2, failing=1
            ),
            DashboardCell("ok", NOW, NOW + timedelta(minutes=10)),
        )
    ]
    narrow = dashboard_lines(rows, 80, NOW + timedelta(minutes=1))
    wide = dashboard_lines(rows, 120, NOW + timedelta(minutes=1))
    assert len(narrow) == 2
    assert len(wide) == 3
    assert "LAST" not in narrow[0]
    assert "H-FREQ" in narrow[0]
    assert "TC-FREQ" in narrow[0]
    assert "TC-NXT" in narrow[0]
    assert "HOST" in wide[0]
    assert "TASKCLUSTER" in wide[0]
    host_start = wide[1].index("OBSERVED")
    tc_start = wide[1].rindex("OBSERVED")
    assert wide[0][host_start] == "─"
    assert wide[0][tc_start - 1] == " "
    assert wide[0][tc_start] == "─"
    assert wide[0].index("HOST") < tc_start
    assert wide[0].index("TASKCLUSTER") > tc_start
    assert "LAST" in wide[1]
    assert wide[1].startswith("            OBSERVED")
    assert narrow[0].startswith("        OBSERVED")
    assert "linux" in wide[2]
    assert "1/2" in wide[2]
    assert "FAILING" in wide[1]
    assert "ok" in wide[2]


def test_github_has_separate_labeled_line_in_both_dashboard_layouts():
    rows = [
        DashboardRow("linux", DashboardCell("1/2 seen"), DashboardCell("ok")),
        DashboardRow(
            "github",
            DashboardCell(
                "partial",
                NOW,
                NOW + timedelta(minutes=3),
                frequency="10m",
                github_summary=GithubSummary(4, 5, 335, 2, False),
            ),
        ),
    ]
    for width in (80, 110):
        lines = dashboard_lines(rows, width, NOW + timedelta(minutes=1))
        github_index = next(i for i, line in enumerate(lines) if line.startswith("GitHub"))
        assert lines[github_index - 1] == ""
        rendered = " ".join(lines[github_index:])
        assert "refs 4/5 fetched" in rendered
        assert "335 overrides unknown" in rendered
        assert "2 cached overrides missing" in rendered
        assert "Windows pools failed" in rendered
        assert any(line.lstrip().startswith("· normal every 10m") for line in lines[github_index:])
        assert "normal every 10m" in rendered
        assert "last attempt 1m ago" in rendered
        assert "next attempt in 2m" in rendered
        assert sum("linux" in line for line in lines) == 1


def test_events_fill_space_after_dashboard_and_resize():
    dashboard = ["heading", "linux", "mac", "github"]
    events = ["one", "two", "three", "four"]
    tall = screen_lines("PAUSED", events, 9, 80, dashboard=dashboard, paused=True)
    short = screen_lines("PAUSED", events, 7, 80, dashboard=dashboard, paused=True)
    assert tall[1:5] == dashboard
    assert tall[5].startswith("─ EVENTS")
    assert tall[6:-1] == ["three", "four"]
    assert short[5].startswith("─ EVENTS")
    assert "Space resume" in tall[-1]


def test_dashboard_colors_status_cells_without_moving_columns(mocker):
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (6, 81)
    rows = [
        DashboardRow(
            "linux",
            DashboardCell("1/2 seen 1 fail", observed=1, total=2, failing=1),
            DashboardCell("ok"),
        )
    ]
    lines = dashboard_lines(rows, 80, NOW)
    draw_screen(
        screen,
        "RUNNING",
        [],
        ViewState(),
        dashboard=lines,
        paused=False,
        dashboard_rows=rows,
        cell_attrs={"failed": 2, "ok": 4},
    )
    screen.addstr.assert_any_call(2, 18, "1", 2)
    screen.addstr.assert_any_call(2, 40, "ok", 4)


def test_framed_dashboard_colors_follow_pane_offset(mocker):
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (20, 111)
    rows = [
        DashboardRow(
            "linux",
            DashboardCell("1/2 seen 1 fail", severity="partial", observed=1, total=2, failing=1),
            DashboardCell("ok"),
        )
    ]
    lines = dashboard_lines(rows, 106, NOW)
    draw_screen(
        screen,
        "RUNNING",
        [],
        ViewState(),
        dashboard=lines,
        paused=False,
        dashboard_rows=rows,
        cell_attrs={"partial": 3, "ok": 4},
    )
    screen.addstr.assert_any_call(5, 24, "1", 3)
    screen.addstr.assert_any_call(5, 52, "ok", 4)


def test_github_status_color_tracks_its_separate_line_and_scroll(mocker):
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (20, 111)
    rows = [
        DashboardRow("linux", DashboardCell("ok"), DashboardCell("ok")),
        DashboardRow("github", DashboardCell("partial", severity="partial")),
    ]
    draw_screen(
        screen,
        "RUNNING",
        [],
        ViewState(dashboard_scroll=1),
        dashboard=dashboard_lines(rows, 106, NOW),
        dashboard_rows=rows,
        cell_attrs={"partial": 3},
    )
    screen.addstr.assert_any_call(6, 2, "GitHub", 3)


def test_paused_header_highlights_state_without_painting_a_full_bar(mocker):
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (20, 111)
    draw_screen(
        screen,
        "|| PAUSED",
        [],
        ViewState(),
        dashboard=["POPULATION  HOST", "linux ok"],
        paused=True,
        bar_attr=7,
        logo_attr=8,
        status_attr=9,
    )
    screen.addstr.assert_any_call(0, 0, LOGO[0], 8)
    screen.addstr.assert_any_call(1, logo_status_column(110, "|| PAUSED"), "|| PAUSED", 9)
    assert not any(
        call.args[0] == 0 and len(call.args) == 4 and len(call.args[2]) >= 100
        for call in screen.addstr.call_args_list
    )


def test_running_spinner_has_its_own_color_without_a_status_background(mocker):
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (20, 111)
    draw_screen(
        screen,
        "⠋ RUNNING · next scan in 6s",
        [],
        ViewState(),
        dashboard=["POPULATION  HOST", "linux ok"],
        paused=False,
        bar_attr=7,
        status_attr=9,
    )
    screen.addstr.assert_any_call(1, logo_status_column(110, "⠋ RUNNING · next scan in 6s"), "⠋", 9)


@pytest.mark.parametrize(
    ("screen_width", "row", "failing_col", "tc_col", "tc_width"),
    [(61, 2, 16, 33, 7), (81, 2, 18, 40, 9), (111, 3, 22, 50, 9)],
)
def test_dashboard_colors_full_visible_label_without_crossing_columns(
    mocker, screen_width, row, failing_col, tc_col, tc_width
):
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (6, screen_width)
    host_label = "73/280 seen 27 failXXX"
    tc_label = "partial-status-long"
    rows = [
        DashboardRow(
            "linux",
            DashboardCell(host_label, severity="partial", observed=73, total=280, failing=27),
            DashboardCell(tc_label, severity="partial"),
        )
    ]
    lines = dashboard_lines(rows, screen_width - 1, NOW)
    draw_screen(
        screen,
        "RUNNING",
        [],
        ViewState(),
        dashboard=lines,
        paused=False,
        dashboard_rows=rows,
        cell_attrs={"partial": 3},
    )
    screen.addstr.assert_any_call(row, failing_col, "27", 3)
    screen.addstr.assert_any_call(row, tc_col, tc_label[:tc_width], 3)


def test_compact_host_cell_keeps_failure_count():
    cell = DashboardCell("155/175 seen 20 fail")
    assert dashboard_cell_label(cell, 15, host=True) == "155/175 20 fail"


def test_tc_coverage_counts_and_failing_color_are_separate(mocker):
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (20, 111)
    rows = [
        DashboardRow(
            "linux",
            DashboardCell("host", observed=213, total=280, failing=76),
            DashboardCell("partial", severity="partial", observed=201, total=280, failing=79),
        )
    ]
    lines = dashboard_lines(rows, 106, NOW)
    assert "OBSERVED" in lines[1]
    assert "201/280" in lines[2]
    assert "79" in lines[2]
    draw_screen(
        screen,
        "RUNNING",
        [],
        ViewState(),
        dashboard=lines,
        dashboard_rows=rows,
        cell_attrs={"partial": 3},
    )
    screen.addstr.assert_any_call(5, 62, "79", 3)


def test_tc_batch_error_and_legacy_status_remain_visible(mocker):
    host = DashboardCell("host", observed=213, total=280, failing=76)
    for tc in (
        DashboardCell("batch err", severity="failed", observed=201, total=280, failing=79),
        DashboardCell("partial"),
    ):
        lines = dashboard_lines([DashboardRow("linux", host, tc)], 106, NOW)
        assert tc.label in lines[2]
    assert (
        "79"
        in dashboard_lines(
            [
                DashboardRow(
                    "linux", host, DashboardCell("batch err", observed=201, total=280, failing=79)
                )
            ],
            106,
            NOW,
        )[2]
    )
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (20, 111)
    rows = [
        DashboardRow(
            "linux",
            host,
            DashboardCell("batch err", severity="failed", observed=201, total=280, failing=79),
        )
    ]
    draw_screen(
        screen,
        "RUNNING",
        [],
        ViewState(),
        dashboard=dashboard_lines(rows, 106, NOW),
        dashboard_rows=rows,
        cell_attrs={"failed": 2},
    )
    screen.addstr.assert_any_call(5, 52, "batch err", 2)
