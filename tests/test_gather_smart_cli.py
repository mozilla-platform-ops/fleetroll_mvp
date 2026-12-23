"""Smart gather CLI preview coverage."""

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner
from fleetroll.cli import cli
from fleetroll.commands.gather_tc import TcFetchResult
from fleetroll.smart_gather import (
    Priority,
    SchedulePolicy,
    ScheduleStore,
    load_inventories,
    schedule_host,
)
from fleetroll.smart_gather_runtime import (
    Watcher,
    capture_collector_output,
    hidden_cursor,
    run_watcher,
    tc_identity_recheck_candidates,
    tc_recovery_candidates,
)


def test_preview_reads_inventory_without_creating_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    hosts = tmp_path / "hosts.list"
    hosts.write_text("host-one.example.com\nhost-two.example.com\n")
    result = CliRunner().invoke(
        cli,
        [
            "gather",
            "smart",
            "--focus",
            "linux",
            "--infrequent",
            "",
            "--inventory",
            f"linux={hosts}",
            "--preview",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "2 hosts; focus" in result.output
    assert "host-one.example.com" in result.output
    assert "reason=never attempted" in result.output
    assert not (tmp_path / ".fleetroll").exists()


def test_default_platform_inventories_have_unambiguous_hosts():
    root = Path(__file__).resolve().parents[1] / "configs" / "host-lists"
    inventories = load_inventories(
        {name: root / name / "all.list" for name in ("linux", "mac", "windows")}
    )
    assert all(inventories.values())


def test_platform_overlap_is_rejected():
    result = CliRunner().invoke(
        cli, ["gather", "smart", "--focus", "linux,mac", "--infrequent", "mac", "--preview"]
    )
    assert result.exit_code != 0
    assert "cannot be both" in result.output


def test_focus_platform_is_excluded_from_default_infrequent(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    linux = tmp_path / "linux"
    mac = tmp_path / "mac"
    linux.write_text("linux.example.com\n")
    mac.write_text("mac.example.com\n")
    result = CliRunner().invoke(
        cli,
        [
            "gather",
            "smart",
            "--focus",
            "linux,mac",
            "--inventory",
            f"linux={linux}",
            "--inventory",
            f"mac={mac}",
            "--preview",
        ],
    )
    assert result.exit_code == 0, result.output


def test_noninteractive_uses_plain_log_mode(tmp_path, mocker):
    hosts = tmp_path / "hosts.list"
    hosts.write_text("host.example.com\n")
    run = mocker.patch("fleetroll.smart_gather_runtime.run_watcher")
    result = CliRunner().invoke(
        cli,
        [
            "gather",
            "smart",
            "--focus",
            "linux",
            "--infrequent",
            "",
            "--inventory",
            f"linux={hosts}",
        ],
    )
    assert result.exit_code == 0, result.output
    assert run.call_args.kwargs["interactive"] is False


def test_host_scan_records_results_and_leaves_missing_hosts_due(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".fleetroll"
    directory.mkdir()
    store = ScheduleStore(directory / "schedule.db")
    watcher = Watcher({"linux": ["a", "b"]}, {"linux"}, SchedulePolicy())
    mocker.patch(
        "fleetroll.smart_gather_runtime.cmd_host_audit_batch",
        return_value={
            "results": [{"host": "a", "ok": True, "observed": {"override_present": True}}]
        },
    )
    watcher.host_scan(store, "linux", ["a", "b"])
    assert store.get("a", Priority.FOCUS).override_present is True
    assert store.get("b", Priority.FOCUS).last_attempt is None
    assert "1/2 ok 1 unknown" in watcher.events[0]
    store.close()


def test_tc_scan_reports_partial_counts_and_schedules_retry(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".fleetroll"
    directory.mkdir()
    store = ScheduleStore(directory / "schedule.db")
    watcher = Watcher({"linux": ["a", "b"]}, {"linux"}, SchedulePolicy())
    mocker.patch(
        "fleetroll.smart_gather_runtime.cmd_tc_fetch",
        return_value=TcFetchResult(2, 1, 1, 0, 0, (), ("a",), ("b",)),
    )
    watcher.source_scan(store, "linux", "tc", ["a", "b"])
    assert "linux tc partial 1/2 ok 1 fail" in watcher.events[0]
    assert store.get_source("linux", "tc", Priority.FOCUS).consecutive_failures == 1
    assert store.get_source("linux", "tc", Priority.FOCUS).outcome == "partial"
    good = store.get_source("a", "tc_host", Priority.FOCUS)
    bad = store.get_source("b", "tc_host", Priority.FOCUS)
    assert good.last_success is not None
    assert bad.consecutive_failures == 1
    assert bad.last_attempt is not None
    for offset in (1, 2, 3):
        store.record_source_results(
            "tc_host", bad.last_attempt + timedelta(minutes=offset), {"b": False}
        )
    after = bad.last_attempt + timedelta(minutes=11)
    states = store.get_sources(["a", "b"], "tc_host", Priority.FOCUS)
    assert schedule_host(states["a"], after, watcher.policy).due_at <= after
    assert schedule_host(states["b"], after, watcher.policy).due_at > after
    assert (
        watcher.next_tc_attempt(store, "linux", ["a", "b"], Priority.FOCUS, after, states) <= after
    )
    assert watcher.due_tc_hosts(store, "linux", ["a", "b"], Priority.FOCUS, after) == ["a"]
    store.close()


def test_tc_missing_outcomes_back_off_batch_and_leave_hosts_due(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".fleetroll"
    directory.mkdir()
    store = ScheduleStore(directory / "schedule.db")
    watcher = Watcher({"linux": ["a", "b"]}, {"linux"}, SchedulePolicy())
    watcher.tc_rechecks = {"a"}
    mocker.patch(
        "fleetroll.smart_gather_runtime.cmd_tc_fetch",
        return_value=TcFetchResult(2, 1, 1, 0, 0, ()),
    )
    watcher.source_scan(store, "linux", "tc", ["a", "b"])
    gate = store.get_source("linux", "tc_batch", Priority.FOCUS)
    assert gate.consecutive_failures == 1
    assert watcher.tc_rechecks == {"a"}
    assert store.get_source("a", "tc_host", Priority.FOCUS).last_attempt is None
    assert watcher.due_tc_hosts(store, "linux", ["a", "b"], Priority.FOCUS, gate.last_attempt) == []
    store.close()


def test_task_error_does_not_back_off_successful_hosts_and_is_recorded(
    tmp_path, monkeypatch, mocker
):
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".fleetroll"
    directory.mkdir()
    store = ScheduleStore(directory / "schedule.db")
    watcher = Watcher({"linux": ["a", "b"]}, {"linux"}, SchedulePolicy())
    mocker.patch(
        "fleetroll.smart_gather_runtime.cmd_tc_fetch",
        return_value=TcFetchResult(
            2,
            1,
            1,
            0,
            1,
            (),
            ("a",),
            ("b",),
            ("Taskcluster task task_missing/0: RuntimeError: task expired",),
        ),
    )
    watcher.source_scan(store, "linux", "tc", ["a", "b"])
    good = store.get_source("a", "tc_host", Priority.FOCUS)
    bad = store.get_source("b", "tc_host", Priority.FOCUS)
    assert good.last_success is not None
    assert good.consecutive_failures == 0
    assert bad.last_success is None
    assert bad.consecutive_failures == 1
    assert "linux tc partial" in watcher.events[0]
    assert (
        "task_missing/0: RuntimeError: task expired"
        in (directory / "smart-gather-errors.log").read_text()
    )
    store.close()


@pytest.mark.parametrize("recheck_succeeds", [True, False])
def test_tc_recovery_rechecks_only_matching_successes_without_inventing_success(
    tmp_path, monkeypatch, mocker, recheck_succeeds
):
    from fleetroll.db import get_connection, init_db, insert_tc_lookup_attempt

    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".fleetroll"
    directory.mkdir()
    db_path = directory / "fleetroll.db"
    init_db(db_path)
    started = datetime.now(UTC).replace(microsecond=0)
    conn = get_connection(db_path)
    for host, status, stamp in (
        ("matching", "success", started),
        ("failed", "identity_unresolved", started),
        ("stale", "success", started - timedelta(minutes=1)),
    ):
        insert_tc_lookup_attempt(
            conn,
            {
                "host": host,
                "ts": stamp.isoformat(),
                "status": status,
                "successful_observation_ts": stamp.isoformat() if status == "success" else None,
            },
        )
    conn.execute(
        "INSERT INTO tc_lookup_attempts (host, ts, data) VALUES (?, ?, ?)",
        ("malformed", started.isoformat(), "null"),
    )
    conn.commit()
    conn.close()
    store = ScheduleStore(directory / "schedule.db")
    hosts = ["matching", "failed", "stale", "malformed"]
    for _ in range(5):
        store.record_source_results(
            "tc_host", started + timedelta(milliseconds=500), dict.fromkeys(hosts, False)
        )
    watcher = Watcher({"linux": hosts}, {"linux"}, SchedulePolicy())
    watcher.tc_rechecks = tc_recovery_candidates(store, db_path, watcher.inventories)
    assert watcher.tc_rechecks == {"matching"}
    assert store.get_source("matching", "tc_host", Priority.FOCUS).last_success is None
    assert watcher.due_tc_hosts(
        store, "linux", hosts, Priority.FOCUS, started + timedelta(minutes=1)
    ) == ["matching"]
    result = (
        TcFetchResult(1, 1, 0, 0, 0, (), ("matching",), ())
        if recheck_succeeds
        else TcFetchResult(1, 0, 1, 0, 0, (), (), ("matching",))
    )
    mocker.patch("fleetroll.smart_gather_runtime.cmd_tc_fetch", return_value=result)
    watcher.source_scan(store, "linux", "tc", ["matching"])
    assert not watcher.tc_rechecks
    state = store.get_source("matching", "tc_host", Priority.FOCUS)
    assert state.consecutive_failures == (0 if recheck_succeeds else 1)
    assert (state.last_success is not None) is recheck_succeeds
    assert state.last_attempt is not None
    assert schedule_host(
        state, state.last_attempt, watcher.policy
    ).due_at == state.last_attempt + timedelta(minutes=10)
    assert store.get_source("failed", "tc_host", Priority.FOCUS).consecutive_failures == 5
    store.close()


def test_current_identity_rechecks_only_newer_unresolved_or_historical_lookups(tmp_path):
    from fleetroll.db import (
        get_connection,
        init_db,
        insert_host_observation,
        insert_tc_lookup_attempt,
    )

    db_path = tmp_path / "fleetroll.db"
    init_db(db_path)
    conn = get_connection(db_path)
    base = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    identity = {
        "provisionerId": "releng-hardware",
        "workerType": "linux",
        "workerGroup": "mdc1",
        "workerId": "worker",
    }
    cases = (
        ("unresolved", "identity_unresolved", "unknown", True, True),
        ("historical", "success", "historical_worker_identity", True, True),
        ("old-host", "identity_unresolved", "unknown", False, True),
        ("pool-error", "pool_query_failed", "host_configuration", True, True),
        ("missing", "identity_unresolved", "unknown", True, False),
    )
    for host, status, source, newer, valid in cases:
        host_time = base + timedelta(minutes=1 if newer else -1)
        insert_host_observation(
            conn,
            {
                "host": host,
                "ts": host_time.isoformat(),
                "ok": True,
                "observed": {
                    "tc_worker_identity_status": "ok" if valid else "missing",
                    "tc_worker_identity": identity if valid else None,
                },
            },
        )
        insert_tc_lookup_attempt(
            conn,
            {"host": host, "ts": base.isoformat(), "status": status, "resolution_source": source},
        )
    insert_host_observation(
        conn,
        {
            "host": "during-scan",
            "ts": (base + timedelta(seconds=30)).isoformat(),
            "ok": True,
            "observed": {"tc_worker_identity_status": "ok", "tc_worker_identity": identity},
        },
    )
    insert_tc_lookup_attempt(
        conn,
        {
            "host": "during-scan",
            "started_ts": base.isoformat(),
            "ts": (base + timedelta(minutes=1)).isoformat(),
            "status": "success",
            "resolution_source": "historical_worker_identity",
        },
    )
    conn.commit()
    conn.close()
    assert tc_identity_recheck_candidates(
        db_path, [*(case[0] for case in cases), "during-scan"]
    ) == {
        "unresolved",
        "historical",
        "during-scan",
    }


def test_host_scan_queues_tc_when_current_identity_recovers(tmp_path, monkeypatch, mocker):
    from fleetroll.db import (
        get_connection,
        init_db,
        insert_host_observation,
        insert_tc_lookup_attempt,
    )

    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".fleetroll"
    directory.mkdir()
    db_path = directory / "fleetroll.db"
    init_db(db_path)
    at = datetime.now(UTC) - timedelta(minutes=1)
    conn = get_connection(db_path)
    insert_tc_lookup_attempt(
        conn, {"host": "a", "ts": at.isoformat(), "status": "identity_unresolved"}
    )
    conn.commit()
    conn.close()
    identity = {
        "provisionerId": "releng-hardware",
        "workerType": "linux",
        "workerGroup": "mdc1",
        "workerId": "a",
    }
    observation = {
        "host": "a",
        "ts": datetime.now(UTC).isoformat(),
        "ok": True,
        "observed": {"tc_worker_identity_status": "ok", "tc_worker_identity": identity},
    }

    def collect(*_args, **_kwargs):
        conn = get_connection(db_path)
        insert_host_observation(conn, observation)
        conn.commit()
        conn.close()
        return {"results": [observation]}

    mocker.patch("fleetroll.smart_gather_runtime.cmd_host_audit_batch", side_effect=collect)
    store = ScheduleStore(directory / "schedule.db")
    store.record_source_results("tc_host", at, {"a": False})
    watcher = Watcher({"linux": ["a"]}, {"linux"}, SchedulePolicy())
    watcher.host_scan(store, "linux", ["a"])
    assert watcher.tc_rechecks == {"a"}
    assert watcher.due_tc_hosts(store, "linux", ["a"], Priority.FOCUS, datetime.now(UTC)) == ["a"]
    store.close()


def test_cursor_visibility_is_restored_and_unsupported_terminals_are_tolerated(mocker):
    import curses

    curs_set = mocker.patch("fleetroll.smart_gather_runtime.curses.curs_set", return_value=2)
    with hidden_cursor():
        curs_set.assert_called_once_with(0)
    assert curs_set.call_args_list == [mocker.call(0), mocker.call(2)]
    curs_set.reset_mock(side_effect=True)
    curs_set.side_effect = curses.error
    with hidden_cursor():
        pass
    curs_set.assert_called_once_with(0)


def test_collector_captures_existing_stderr_logging_handler():
    import io
    import logging
    import sys

    logger = logging.getLogger("fleetroll.github")
    handler = logging.StreamHandler(sys.stderr)
    logger.addHandler(handler)
    output = io.StringIO()
    try:
        with capture_collector_output(output):
            logger.warning("repository unavailable")
        assert "repository unavailable" in output.getvalue()
        assert handler.stream is sys.stderr
    finally:
        logger.removeHandler(handler)


def test_github_warning_is_saved_without_corrupting_screen(tmp_path, monkeypatch, mocker, capsys):
    import logging
    import sys

    from fleetroll.github import GithubFetchResult

    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".fleetroll"
    directory.mkdir()
    store = ScheduleStore(directory / "schedule.db")
    watcher = Watcher({"linux": ["a"]}, {"linux"}, SchedulePolicy())
    logger = logging.getLogger("fleetroll.github")
    handler = logging.StreamHandler(sys.stderr)
    logger.addHandler(handler)

    def fetch(**_kwargs):
        logger.warning("repository unavailable")
        return GithubFetchResult(skipped=False, pools_found=1)

    mocker.patch("fleetroll.smart_gather_runtime.do_github_fetch", side_effect=fetch)
    try:
        watcher.source_scan(store, "all", "github", [])
        assert "repository unavailable" in (directory / "smart-gather-errors.log").read_text()
        assert "details" in watcher.events[0]
        assert "repository unavailable" not in capsys.readouterr().err
    finally:
        logger.removeHandler(handler)
        store.close()


def test_github_unknown_scope_is_partial_without_backing_off_successful_fetch(
    tmp_path, monkeypatch, mocker
):
    from fleetroll.github import GithubFetchResult

    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".fleetroll"
    directory.mkdir()
    store = ScheduleStore(directory / "schedule.db")
    watcher = Watcher({"linux": ["a", "b"]}, {"linux"}, SchedulePolicy())
    fetch = mocker.patch(
        "fleetroll.smart_gather_runtime.do_github_fetch",
        return_value=GithubFetchResult(skipped=False, pools_found=1, unknown_scope=1),
    )
    watcher.source_scan(store, "all", "github", [])
    assert fetch.call_args.kwargs["scope_hosts"] == ["a", "b"]
    state = store.get_source("all", "github", Priority.FOCUS)
    assert state.outcome == "partial"
    assert state.consecutive_failures == 0
    assert "1/2 ok 1 unknown" in watcher.events[0]
    store.close()


def test_github_partial_fetch_is_reported_as_partial(tmp_path, monkeypatch, mocker):
    from fleetroll.github import GithubFetchResult

    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".fleetroll"
    directory.mkdir()
    store = ScheduleStore(directory / "schedule.db")
    watcher = Watcher({"linux": ["a"]}, {"linux"}, SchedulePolicy())
    mocker.patch(
        "fleetroll.smart_gather_runtime.do_github_fetch",
        return_value=GithubFetchResult(
            skipped=False,
            branches_requested=2,
            branches_found=1,
            pools_found=1,
            errors=("missing branch",),
        ),
    )
    watcher.source_scan(store, "all", "github", [])
    assert "github partial 2/3 ok 1 fail" in watcher.events[0]
    watcher.update_dashboard(store, datetime.now(UTC))
    assert watcher.dashboard[-1].host.label == "partial"
    store.close()


def test_github_component_results_survive_restart_and_reach_dashboard(
    tmp_path, monkeypatch, mocker
):
    from fleetroll.github import GithubFetchResult
    from fleetroll.smart_gather import GithubSummary

    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".fleetroll"
    directory.mkdir()
    path = directory / "schedule.db"
    watcher = Watcher({"linux": ["a"]}, {"linux"}, SchedulePolicy())
    mocker.patch(
        "fleetroll.smart_gather_runtime.do_github_fetch",
        return_value=GithubFetchResult(
            skipped=False,
            branches_requested=5,
            branches_found=4,
            pools_found=0,
            errors=("missing branch", "No Windows pool data returned"),
            unknown_scope=3,
            unknown_overrides=2,
            missing_artifacts=1,
        ),
    )
    store = ScheduleStore(path)
    watcher.source_scan(store, "all", "github", [])
    store.close()
    store = ScheduleStore(path)
    watcher.update_dashboard(store, datetime.now(UTC))
    assert watcher.dashboard[-1].host.github_summary == GithubSummary(4, 5, 2, 1, False)
    store.close()


def test_watcher_schedules_all_sources_without_network(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("HOME", str(tmp_path))
    watcher = Watcher({"linux": ["a"], "mac": ["b"]}, {"linux"}, SchedulePolicy())
    calls = []

    def host_scan(_store, platform, hosts):
        calls.append((platform, "host", hosts))

    def source_scan(_store, platform, source, hosts):
        calls.append((platform, source, hosts))
        if source == "github":
            watcher.stop.set()

    mocker.patch.object(watcher, "host_scan", side_effect=host_scan)
    mocker.patch.object(watcher, "source_scan", side_effect=source_scan)
    watcher.run()
    assert calls == [
        ("linux", "host", ["a"]),
        ("linux", "tc", ["a"]),
        ("mac", "host", ["b"]),
        ("mac", "tc", ["b"]),
        ("all", "github", []),
    ]


def test_tui_starts_worker_and_quits_cleanly(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("HOME", str(tmp_path))
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (4, 80)
    screen.getch.return_value = ord("q")
    run = mocker.patch.object(Watcher, "run")
    mocker.patch("fleetroll.smart_gather_runtime.curses.wrapper", side_effect=lambda fn: fn(screen))
    run_watcher({"linux": ["a"]}, {"linux"}, SchedulePolicy())
    run.assert_called_once()
    assert screen.refresh.called


def test_status_bars_use_dark_text_on_light_background(tmp_path, monkeypatch, mocker):
    import curses

    monkeypatch.setenv("HOME", str(tmp_path))
    screen = mocker.Mock()
    screen.getmaxyx.return_value = (4, 80)
    screen.getch.return_value = ord("q")
    mocker.patch.object(Watcher, "run")
    mocker.patch("fleetroll.smart_gather_runtime.curses.wrapper", side_effect=lambda fn: fn(screen))
    mocker.patch("fleetroll.smart_gather_runtime.curses.has_colors", return_value=True)
    mocker.patch("fleetroll.smart_gather_runtime.curses.start_color")
    init_pair = mocker.patch("fleetroll.smart_gather_runtime.curses.init_pair")
    mocker.patch("fleetroll.smart_gather_runtime.curses.color_pair", return_value=0)
    run_watcher({"linux": ["a"]}, {"linux"}, SchedulePolicy())
    init_pair.assert_any_call(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
    init_pair.assert_any_call(5, curses.COLOR_BLACK, curses.COLOR_YELLOW)


def test_headless_watcher_prints_event_lines(tmp_path, monkeypatch, mocker, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    mocker.patch.object(Watcher, "run", lambda watcher: watcher.emit("linux host ok attempted=1"))
    run_watcher({"linux": ["a"]}, {"linux"}, SchedulePolicy(), interactive=False)
    assert capsys.readouterr().out == "linux host ok attempted=1\n"


def test_noninteractive_scan_keeps_full_log_format(tmp_path, monkeypatch, mocker, capsys):
    from fleetroll.github import GithubFetchResult

    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".fleetroll"
    directory.mkdir()
    store = ScheduleStore(directory / "schedule.db")
    watcher = Watcher({"linux": ["a"]}, {"linux"}, SchedulePolicy(), print_events=True)
    mocker.patch(
        "fleetroll.smart_gather_runtime.do_github_fetch",
        return_value=GithubFetchResult(skipped=False, pools_found=1),
    )
    watcher.source_scan(store, "all", "github", [])
    assert "attempted=1 ok=1 failed=0 unknown=0" in capsys.readouterr().out
    assert "github ok 1/1 ok" in watcher.events[0]
    store.close()


def test_paused_watcher_does_not_start_collection_until_resumed(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("HOME", str(tmp_path))
    watcher = Watcher({"linux": ["a"]}, {"linux"}, SchedulePolicy(), start_paused=True)
    started = threading.Event()

    def scan(*_args):
        started.set()
        watcher.stop.set()

    mocker.patch.object(watcher, "host_scan", side_effect=scan)
    mocker.patch.object(watcher, "source_scan", side_effect=scan)
    thread = threading.Thread(target=watcher.run)
    thread.start()
    try:
        assert not started.wait(0.2)
        watcher.toggle_pause()
        assert started.wait(3)
    finally:
        watcher.stop.set()
        thread.join(timeout=3)
    assert not thread.is_alive()


def test_pause_during_scan_blocks_next_scan(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    watcher = Watcher({"linux": ["a"]}, {"linux"}, SchedulePolicy())
    started, finish = threading.Event(), threading.Event()

    def scan():
        started.set()
        finish.wait(3)

    thread = threading.Thread(target=lambda: watcher.run_scan(scan))
    thread.start()
    try:
        assert started.wait(3)
        watcher.toggle_pause()
        assert watcher.active_scan
        assert not watcher.run_scan(lambda: None)
    finally:
        finish.set()
        thread.join(timeout=3)
    assert not watcher.active_scan
    assert not watcher.run_scan(lambda: None)
    assert "pause requested; current scan finishing" in watcher.events[0]
    assert "watcher paused" in watcher.events[1]
    watcher.toggle_pause()
    assert "watcher resumed" in watcher.events[2]


def test_dashboard_uses_persisted_host_and_source_results(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = ScheduleStore(tmp_path / "schedule.db")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store.record("a", now - timedelta(minutes=3), succeeded=True)
    store.record("a", now - timedelta(minutes=1), succeeded=False)
    store.record_source("linux", "tc", now - timedelta(minutes=2), succeeded=False)
    watcher = Watcher({"linux": ["a", "b"]}, {"linux"}, SchedulePolicy(), start_paused=True)
    watcher.update_dashboard(store, now)
    linux, github = watcher.dashboard
    assert linux.host.label == "1/2 seen 1 fail"
    assert linux.host.severity == "partial"
    assert linux.tc is not None
    assert linux.tc.label == "failed"
    assert linux.tc.observed is None
    assert linux.tc.failing is None
    assert github.host.label == "unknown"
    store.close()


def test_dashboard_tc_counts_overlap_and_batch_error_stays_visible(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = ScheduleStore(tmp_path / "schedule.db")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store.record_source_results("tc_host", now - timedelta(minutes=2), {"a": True, "b": True})
    store.record_source_results("tc_host", now - timedelta(minutes=1), {"b": False, "c": False})
    store.record_source(
        "linux", "tc", now - timedelta(minutes=1), succeeded=False, outcome="partial"
    )
    watcher = Watcher({"linux": ["a", "b", "c"]}, {"linux"}, SchedulePolicy())
    watcher.update_dashboard(store, now)
    tc = watcher.dashboard[0].tc
    assert tc is not None
    assert (tc.observed, tc.total, tc.failing) == (2, 3, 2)
    assert tc.label == "partial"
    assert watcher.schedule_details[1].state == "2/3 observed · 2 failing"
    store.record_source("linux", "tc_batch", now, succeeded=False)
    watcher.update_dashboard(store, now)
    tc = watcher.dashboard[0].tc
    assert tc is not None
    assert tc.label == "batch err"
    assert tc.severity == "failed"
    assert (tc.observed, tc.total, tc.failing) == (2, 3, 2)
    assert watcher.schedule_details[1].state == "batch error · 2 failing"
    store.close()


def test_schedule_details_cover_all_populations_and_actual_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = ScheduleStore(tmp_path / "schedule.db")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store.record("a", now - timedelta(minutes=3), succeeded=True, override_present=True)
    store.record("a", now - timedelta(minutes=1), succeeded=False)
    for minute in (3, 2, 1):
        store.record_source(
            "linux", "tc", now - timedelta(minutes=minute), succeeded=False, outcome="partial"
        )
    policy = SchedulePolicy(infrequent_interval=timedelta(days=3))
    watcher = Watcher(
        {"linux": ["a", "b"], "mac": ["c"], "windows": ["d"]}, {"linux"}, policy, start_paused=True
    )
    watcher.update_dashboard(store, now)
    details = {(row.population, row.source): row for row in watcher.schedule_details}
    assert set(details) == {
        ("linux", "host"),
        ("linux", "tc"),
        ("mac", "host"),
        ("mac", "tc"),
        ("windows", "host"),
        ("windows", "tc"),
        ("github", "refs"),
    }
    assert details[("linux", "host")].normal == "10m"
    assert details[("linux", "host")].override == "3m"
    assert details[("linux", "tc")].state == "partial"
    assert details[("linux", "tc")].next == now
    assert details[("mac", "host")].normal == "3d"
    assert watcher.dashboard[0].host.frequency == "mixed"
    assert watcher.dashboard[1].host.frequency == "3d"
    linux = watcher.coverage[0]
    assert (linux.observed, linux.failing, linux.never_observed, linux.due) == (1, 1, 1, 1)
    store.close()
