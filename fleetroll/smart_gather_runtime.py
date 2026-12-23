"""Foreground smart gather runtime."""

from __future__ import annotations

import contextlib
import curses
import fcntl
import io
import logging
import sqlite3
import sys
import threading
import time
from collections import deque
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .cli_types import HostAuditArgs, TcFetchArgs
from .commands.gather_host import cmd_host_audit_batch
from .commands.gather_tc import cmd_tc_fetch
from .db import get_db_path, get_latest_host_observations, get_latest_tc_lookup_attempts
from .github import do_github_fetch
from .smart_gather import (
    GithubSummary,
    Priority,
    ScanSummary,
    SchedulePolicy,
    ScheduleStore,
    format_compact_scan_summary,
    format_scan_summary,
    load_inventories,
    schedule_host,
)
from .smart_gather_tui import (
    DashboardCell,
    DashboardRow,
    HostCoverage,
    ScheduleDetail,
    ViewState,
    dashboard_lines,
    draw_events_screen,
    draw_schedule_screen,
    draw_screen,
    framed_lines,
    schedule_detail_lines,
    watcher_header,
)


def interval_label(interval: timedelta) -> str:
    """Render an interval without rounding away configured precision."""
    seconds = int(interval.total_seconds())
    for unit, divisor in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= divisor and seconds % divisor == 0:
            return f"{seconds // divisor}{unit}"
    return f"{seconds}s"


@contextlib.contextmanager
def capture_collector_output(output: io.StringIO, log_output: io.StringIO | None = None):
    """Capture collector output and existing console handlers during a scan."""
    handlers = []
    for logger in (
        logging.getLogger(),
        logging.getLogger("fleetroll"),
        logging.getLogger("fleetroll.github"),
    ):
        for handler in logger.handlers:
            if (
                isinstance(handler, logging.StreamHandler)
                and not isinstance(handler, logging.FileHandler)
                and handler not in handlers
                and handler.stream in (sys.stdout, sys.stderr)
            ):
                handlers.append(handler)
    streams = [(handler, handler.stream) for handler in handlers]
    try:
        for handler, _ in streams:
            handler.setStream(log_output if log_output is not None else output)
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            yield
    finally:
        for handler, stream in streams:
            handler.setStream(stream)


def tc_recovery_candidates(
    store: ScheduleStore, db_path: Path, inventories: dict[str, list[str]]
) -> set[str]:
    """Find backed-off hosts whose matching last TC attempt actually succeeded.

    This only schedules a new check; it does not turn historical evidence into
    a new success. A close timestamp match avoids disturbing unrelated retries.
    """
    if not db_path.exists():
        return set()
    hosts = sorted({host for group in inventories.values() for host in group})
    result: set[str] = set()
    with contextlib.closing(
        sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    ) as conn:
        conn.row_factory = sqlite3.Row
        for start in range(0, len(hosts), 400):
            batch = hosts[start : start + 400]
            states = store.get_sources(batch, "tc_host", Priority.FOCUS)
            attempts = get_latest_tc_lookup_attempts(conn, batch)
            for host, attempt in attempts.items():
                if not isinstance(attempt, dict):
                    continue
                state = states[host]
                if (
                    not state.consecutive_failures
                    or state.last_attempt is None
                    or attempt.get("status") != "success"
                    or not attempt.get("successful_observation_ts")
                ):
                    continue
                try:
                    completed = datetime.fromisoformat(attempt["ts"])
                    delta = (state.last_attempt - completed).total_seconds()
                except (KeyError, TypeError, ValueError):
                    continue
                if 0 <= delta < 2:
                    result.add(host)
    return result


def tc_identity_recheck_candidates(db_path: Path, hosts: list[str]) -> set[str]:
    """Find newer current identities after unresolved or historical TC lookups."""
    from .worker_history import collected_identity

    if not db_path.exists():
        return set()
    result: set[str] = set()
    with contextlib.closing(
        sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    ) as conn:
        conn.row_factory = sqlite3.Row
        for start in range(0, len(hosts), 400):
            batch = hosts[start : start + 400]
            latest, _ = get_latest_host_observations(conn, batch)
            attempts = get_latest_tc_lookup_attempts(conn, batch)
            for host, attempt in attempts.items():
                if not isinstance(attempt, dict):
                    continue
                record = latest.get(host) or {}
                if not collected_identity(record) or not (
                    attempt.get("status") == "identity_unresolved"
                    or attempt.get("resolution_source") == "historical_worker_identity"
                ):
                    continue
                try:
                    host_time = datetime.fromisoformat(record["ts"])
                    attempt_time = datetime.fromisoformat(
                        attempt.get("started_ts") or attempt["ts"]
                    )
                    if host_time > attempt_time:
                        result.add(host)
                except (KeyError, TypeError, ValueError):
                    continue
    return result


class Watcher:
    """Run bounded collection batches in a worker, with UI updates via a lock."""

    def __init__(
        self,
        inventories: dict[str, list[str]],
        focused: set[str],
        policy: SchedulePolicy,
        inventory_paths: dict[str, Path] | None = None,
        *,
        print_events: bool = False,
        start_paused: bool = False,
    ):
        self.inventories = inventories
        self.focused = focused
        self.policy = policy
        self.inventory_paths = inventory_paths
        self.print_events = print_events
        self.failure: str | None = None
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.events: deque[str] = deque(maxlen=1000)
        self.event_sequence = 0
        self.status = "Starting smart gather"
        self.paused = start_paused
        self.active_scan = False
        self.active_target: tuple[str, str] | None = None
        self.dashboard: list[DashboardRow] = []
        self.schedule_details: list[ScheduleDetail] = []
        self.coverage: list[HostCoverage] = []
        self.tc_rechecks: set[str] = set()
        self.refresh_pending: dict[str, list[str]] = {}
        self.refresh_total = 0
        self.refresh_done = 0
        self.directory = Path.home() / ".fleetroll"

    def request_focus_refresh(self) -> None:
        """Queue one host attempt per focused inventory entry for this session."""
        with self.lock:
            if self.refresh_pending:
                message = "focus refresh already queued or running"
            else:
                self.refresh_pending = {
                    platform: list(dict.fromkeys(hosts))
                    for platform, hosts in self.inventories.items()
                    if platform in self.focused and hosts
                }
                self.refresh_total = sum(map(len, self.refresh_pending.values()))
                self.refresh_done = 0
                if self.refresh_pending:
                    names = ", ".join(self.refresh_pending)
                    message = f"focus refresh queued: {names} · {self.refresh_total} hosts"
                    if self.paused:
                        message += " · starts on resume"
                else:
                    message = "focus refresh: no focused hosts"
        self.emit(f"{datetime.now(UTC).isoformat()} {message}")

    def run_focus_batch(self, store: ScheduleStore, platform: str) -> bool:
        """Attempt one queued batch, bypassing its normal due time and retry gate."""
        with self.lock:
            batch = self.refresh_pending.get(platform, [])[:20]
        if not batch or not self.run_scan(self.host_scan, store, platform, batch):
            return False
        with self.lock:
            pending = self.refresh_pending[platform]
            del pending[: len(batch)]
            if not pending:
                del self.refresh_pending[platform]
            self.refresh_done += len(batch)
            done, total = self.refresh_done, self.refresh_total
            complete = not self.refresh_pending
        self.emit(
            f"{datetime.now(UTC).isoformat()} focus refresh "
            f"{'complete' if complete else 'progress'}: {done}/{total} hosts attempted"
        )
        return True

    def toggle_pause(self) -> None:
        with self.lock:
            self.paused = not self.paused
            paused, active = self.paused, self.active_scan
        message = (
            "pause requested; current scan finishing"
            if paused and active
            else ("paused" if paused else "resumed")
        )
        self.emit(f"{datetime.now(UTC).isoformat()} watcher {message}")

    def run_scan(self, callback, *args) -> bool:
        """Start a scan atomically with respect to the operator's pause key."""
        with self.lock:
            if self.paused or self.stop.is_set():
                return False
            self.active_scan = True
            if len(args) >= 3:
                source = "host" if callback == self.host_scan else args[2]
                self.active_target = ("github" if source == "github" else args[1], source)
        try:
            callback(*args)
        finally:
            with self.lock:
                self.active_scan = False
                self.active_target = None
                paused = self.paused
            if paused:
                self.emit(f"{datetime.now(UTC).isoformat()} watcher paused")
        return True

    def update_dashboard(self, store: ScheduleStore, now: datetime) -> None:
        rows = []
        details = []
        coverage = []
        for platform, hosts in self.inventories.items():
            priority = Priority.FOCUS if platform in self.focused else Priority.INFREQUENT
            states = [store.get(host, priority) for host in hosts]
            successes = sum(state.last_success is not None for state in states)
            failures = sum(state.consecutive_failures > 0 for state in states)
            attempts = [state.last_attempt for state in states if state.last_attempt is not None]
            next_host = min(schedule_host(state, now, self.policy).due_at for state in states)
            gate = schedule_host(
                store.get_source(platform, "host_batch", priority), now, self.policy
            )
            if gate.reason == "failure backoff":
                next_host = max(next_host, gate.due_at)
            normal = (
                self.policy.focus_interval
                if priority is Priority.FOCUS
                else self.policy.infrequent_interval
            )
            retry_cap = (
                min(self.policy.retry_max, self.policy.infrequent_interval)
                if priority is Priority.INFREQUENT
                else self.policy.retry_max
            )
            retry = f"{interval_label(min(self.policy.retry_initial, retry_cap))}-{interval_label(retry_cap)}"
            override = (
                interval_label(self.policy.override_interval) if priority is Priority.FOCUS else "-"
            )
            host_frequency = "mixed" if priority is Priority.FOCUS else interval_label(normal)
            due_count = (
                sum(schedule_host(state, now, self.policy).due_at <= now for state in states)
                if gate.reason != "failure backoff" or gate.due_at <= now
                else 0
            )
            coverage.append(
                HostCoverage(
                    platform, successes, len(hosts), failures, len(hosts) - successes, due_count
                )
            )
            host_state = (
                "unknown"
                if not attempts
                else "mixed"
                if failures and failures < len(hosts)
                else "failed"
                if failures
                else "incomplete"
                if successes < len(hosts)
                else "ok"
            )
            details.append(
                ScheduleDetail(
                    platform,
                    "host",
                    interval_label(normal),
                    override,
                    retry,
                    max(attempts) if attempts else None,
                    next_host,
                    host_state,
                )
            )
            label = f"{successes}/{len(hosts)} seen"
            if failures:
                label += f" {failures} fail"
            tc = store.get_source(platform, "tc", priority)
            tc_states = store.get_sources(hosts, "tc_host", priority)
            tc_attempted = sum(state.last_attempt is not None for state in tc_states.values())
            tc_failures = sum(state.consecutive_failures > 0 for state in tc_states.values())
            tc_successes = sum(state.last_success is not None for state in tc_states.values())
            tc_batch = store.get_source(platform, "tc_batch", priority)
            tc_label = (
                (tc.outcome or ("failed" if tc.consecutive_failures else "ok"))
                if not tc_attempted and tc.last_attempt is not None
                else "unknown"
                if not tc_attempted
                else "failed"
                if tc_failures == len(hosts)
                else "partial"
                if tc_failures or tc_successes < len(hosts)
                else "ok"
            )
            tc_next = self.next_tc_attempt(store, platform, hosts, priority, now, tc_states)
            tc_state = (
                "batch error"
                if tc_batch.consecutive_failures
                else f"{tc_successes}/{len(hosts)} observed"
                if tc_attempted
                else tc_label
            )
            if tc_attempted and tc_failures:
                tc_state += f" · {tc_failures} failing"
            details.append(
                ScheduleDetail(
                    platform,
                    "tc",
                    interval_label(normal),
                    "-",
                    retry,
                    tc.last_attempt,
                    tc_next,
                    tc_state,
                )
            )
            rows.append(
                DashboardRow(
                    platform,
                    DashboardCell(
                        label,
                        max(attempts) if attempts else None,
                        next_host,
                        severity=("partial" if failures < len(hosts) else "failed")
                        if failures
                        else None,
                        frequency=host_frequency,
                        observed=successes,
                        total=len(hosts),
                        failing=failures,
                    ),
                    DashboardCell(
                        "batch err" if tc_batch.consecutive_failures else tc_label,
                        tc.last_attempt,
                        tc_next,
                        severity="failed" if tc_batch.consecutive_failures else tc_label,
                        frequency=interval_label(normal),
                        observed=tc_successes if tc_attempted or tc.last_attempt is None else None,
                        total=len(hosts) if tc_attempted or tc.last_attempt is None else None,
                        failing=tc_failures if tc_attempted or tc.last_attempt is None else None,
                    ),
                )
            )
        gh = store.get_source("all", "github", Priority.FOCUS)
        gh_label = (
            "unknown"
            if gh.last_attempt is None
            else gh.outcome or ("failed" if gh.consecutive_failures else "ok")
        )
        gh_decision = schedule_host(gh, now, self.policy)
        gh_state = gh_label
        if gh.consecutive_failures and gh.last_attempt:
            gh_state += f" (retry {interval_label(gh_decision.due_at - gh.last_attempt)})"
        details.append(
            ScheduleDetail(
                "github",
                "refs",
                interval_label(self.policy.focus_interval),
                "-",
                f"{interval_label(self.policy.retry_initial)}-{interval_label(self.policy.retry_max)}",
                gh.last_attempt,
                gh_decision.due_at,
                gh_state,
            )
        )
        rows.append(
            DashboardRow(
                "github",
                DashboardCell(
                    gh_label,
                    gh.last_attempt,
                    gh_decision.due_at,
                    frequency=interval_label(self.policy.focus_interval),
                    github_summary=store.get_github_summary(),
                ),
            )
        )
        with self.lock:
            self.dashboard = rows
            self.schedule_details = details
            self.coverage = coverage

    def next_tc_attempt(
        self,
        store: ScheduleStore,
        platform: str,
        hosts: list[str],
        priority: Priority,
        now: datetime,
        states=None,
    ) -> datetime:
        """Find the earliest eligible TC host, respecting only collector-wide failures."""
        states = states if states is not None else store.get_sources(hosts, "tc_host", priority)
        due = min(
            (schedule_host(state, now, self.policy).due_at for state in states.values()),
            default=datetime.max.replace(tzinfo=UTC),
        )
        if any(host in self.tc_rechecks for host in hosts):
            due = min(due, now)
        gate = schedule_host(store.get_source(platform, "tc_batch", priority), now, self.policy)
        return max(due, gate.due_at) if gate.reason == "failure backoff" else due

    def due_tc_hosts(
        self,
        store: ScheduleStore,
        platform: str,
        hosts: list[str],
        priority: Priority,
        now: datetime,
    ) -> list[str]:
        """Choose only TC hosts due now, unless a collector-wide retry gate applies."""
        states = store.get_sources(hosts, "tc_host", priority)
        if self.next_tc_attempt(store, platform, hosts, priority, now, states) > now:
            return []
        return [
            host
            for host in hosts
            if host in self.tc_rechecks
            or schedule_host(states[host], now, self.policy).due_at <= now
        ]

    def emit(self, line: str, *, display: str | None = None) -> None:
        if display is None:
            timestamp, separator, message = line.partition(" ")
            try:
                if separator:
                    display = f"{datetime.fromisoformat(timestamp).astimezone():%H:%M:%S} {message}"
            except ValueError:
                pass
        with self.lock:
            self.events.append(display if display is not None else line)
            self.event_sequence += 1
        if self.print_events:
            print(line, flush=True)

    def emit_scan(self, summary: ScanSummary) -> None:
        self.emit(format_scan_summary(summary), display=format_compact_scan_summary(summary))

    def details(self, message: str) -> str | None:
        if not message.strip():
            return None
        path = self.directory / "smart-gather-errors.log"
        with path.open("a", encoding="utf-8") as out:
            out.write(f"{datetime.now(UTC).isoformat()} {message.strip()}\n")
        return str(path)

    def host_scan(self, store: ScheduleStore, platform: str, hosts: list[str]) -> None:
        with self.lock:
            self.status = f"Scanning {platform} host ({len(hosts)} hosts)"
        start = datetime.now(UTC)
        args = HostAuditArgs(
            host=hosts[0],
            ssh_option=None,
            connect_timeout=10,
            timeout=60,
            audit_log=None,
            json=False,
            no_content=False,
            workers=10,
            batch_timeout=600,
            verbose=False,
            quiet=True,
            hosts=hosts,
        )
        captured = io.StringIO()
        results = {}
        error = ""
        try:
            with capture_collector_output(captured):
                summary = cmd_host_audit_batch(hosts, args)
            results = {result["host"]: result for result in summary["results"]}
        except Exception as exc:
            error = str(exc)
        end = datetime.now(UTC)
        succeeded = failed = unknown = 0
        for host in hosts:
            result = results.get(host)
            if result is None:
                unknown += 1
                continue
            ok = bool(result and result.get("ok"))
            observed = result.get("observed", {}) if result else {}
            store.record(host, end, succeeded=ok, override_present=observed.get("override_present"))
            succeeded += int(ok)
            failed += int(not ok)
        try:
            self.tc_rechecks.update(tc_identity_recheck_candidates(get_db_path(), list(results)))
        except (sqlite3.Error, OSError, ValueError) as exc:
            self.emit(f"{datetime.now(UTC).isoformat()} TC identity recheck unavailable: {exc}")
        # A collector failure before producing results should not turn into a
        # tight retry loop. This gate does not claim unattempted hosts were tried.
        store.record_source(platform, "host_batch", end, succeeded=not error and not unknown)
        failure_details = [
            f"{host}: {result.get('error') or result.get('stderr') or 'collection failed'}"
            for host, result in results.items()
            if not result.get("ok")
        ]
        detail = (
            self.details("\n".join([error, captured.getvalue(), *failure_details]))
            if failed or unknown
            else None
        )
        priority = Priority.FOCUS if platform in self.focused else Priority.INFREQUENT
        next_due = min(
            schedule_host(store.get(host, priority), end, self.policy).due_at for host in hosts
        )
        if unknown:
            next_due = max(
                next_due,
                schedule_host(
                    store.get_source(platform, "host_batch", priority), end, self.policy
                ).due_at,
            )
        self.emit_scan(
            ScanSummary(
                end,
                platform,
                "host",
                len(hosts),
                succeeded,
                failed,
                unknown,
                end - start,
                next_due=next_due,
                details=detail,
                problem=bool(error),
            )
        )

    def source_scan(
        self, store: ScheduleStore, population: str, source: str, hosts: list[str]
    ) -> None:
        with self.lock:
            self.status = f"Scanning {population} {source}"
        start = datetime.now(UTC)
        output = io.StringIO()
        diagnostics = io.StringIO()
        error = ""
        unknown = 0
        attempted = 1
        succeeded = 0
        failed = 0
        warnings: tuple[str, ...] = ()
        tc_result = None
        github_summary = GithubSummary() if source == "github" else None
        try:
            with capture_collector_output(output, diagnostics):
                if source == "tc":
                    tc = cmd_tc_fetch(
                        TcFetchArgs(host=hosts[0], hosts=hosts, quiet=True, verbose=0),
                        fetch_github=False,
                        raise_on_failure=False,
                        use_retained_identity=True,
                    )
                    attempted, succeeded, failed = tc.attempted, tc.collected, tc.failed
                    tc_result = tc
                    warnings = (*tc.warnings, *tc.task_status_details)
                    if tc.api_errors or tc.task_status_errors:
                        error = (
                            f"{tc.api_errors} pool API errors; "
                            f"{tc.task_status_errors} task status errors"
                        )
                else:
                    result = do_github_fetch(
                        override_delay=True,
                        quiet=True,
                        scope_hosts=sorted(
                            {host for group in self.inventories.values() for host in group}
                        ),
                    )
                    error = "; ".join(result.errors)
                    if not result.skipped:
                        github_summary = GithubSummary(
                            result.branches_found,
                            result.branches_requested,
                            result.unknown_overrides,
                            result.missing_artifacts,
                            result.pools_found > 0,
                        )
                    unknown = result.unknown_scope
                    attempted = result.branches_requested + 1  # Windows pool data is one source.
                    succeeded = result.branches_found + int(result.pools_found > 0)
                    failed = max(0, attempted - succeeded)
                    attempted += unknown
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            attempted = len(hosts) if source == "tc" else 1
            unknown = attempted
        end = datetime.now(UTC)
        if source == "tc":
            good = set(tc_result.successful_hosts) if tc_result else set()
            bad = set(tc_result.failed_hosts) if tc_result else set()
            complete = (
                tc_result is not None
                and not (good & bad)
                and good | bad == set(hosts)
                and len(good) == tc_result.collected
                and len(bad) == tc_result.failed
                and tc_result.attempted == len(hosts)
            )
            if complete and tc_result is not None:
                outcomes = {host: host in good for host in hosts}
                rechecks = self.tc_rechecks.intersection(hosts)
                store.record_source_results("tc_host", end, outcomes, reset_failures=rechecks)
                self.tc_rechecks.difference_update(hosts)
            else:
                error = error or "Taskcluster collector did not return per-host outcomes"
            store.record_source(population, "tc_batch", end, succeeded=bool(complete))
        store.record_source(
            population,
            source,
            end,
            succeeded=not error and not failed and (source == "github" or not unknown),
            github_summary=github_summary,
            outcome=(
                "partial"
                if succeeded and (error or failed or unknown)
                else "failed"
                if error or failed
                else "unknown"
                if unknown
                else "ok"
            ),
        )
        detail = None
        if error or failed or unknown or warnings or diagnostics.getvalue().strip():
            detail = self.details(
                error
                + "\n"
                + (f"{unknown} unknown scope or collection results\n" if unknown else "")
                + "; ".join(warnings)
                + "\n"
                + diagnostics.getvalue()
                + output.getvalue()
            )
        priority = (
            Priority.FOCUS
            if population == "all" or population in self.focused
            else Priority.INFREQUENT
        )
        next_due = (
            self.next_tc_attempt(store, population, self.inventories[population], priority, end)
            if source == "tc"
            else schedule_host(
                store.get_source(population, source, priority), end, self.policy
            ).due_at
        )
        self.emit_scan(
            ScanSummary(
                end,
                population,
                source,
                attempted,
                succeeded,
                failed,
                unknown,
                end - start,
                next_due=next_due,
                details=detail,
                problem=bool(error),
            )
        )

    def run(self) -> None:
        store = None
        try:
            store = ScheduleStore(self.directory / "smart-gather.db")
            try:
                self.tc_rechecks = tc_recovery_candidates(store, get_db_path(), self.inventories)
                self.tc_rechecks.update(
                    tc_identity_recheck_candidates(
                        get_db_path(),
                        [host for group in self.inventories.values() for host in group],
                    )
                )
            except (sqlite3.Error, OSError, ValueError) as exc:
                self.emit(f"{datetime.now(UTC).isoformat()} TC recovery unavailable: {exc}")
            if self.tc_rechecks:
                self.emit(
                    f"{datetime.now(UTC).isoformat()} TC recovery: "
                    f"rechecking {len(self.tc_rechecks)} hosts with recovered TC evidence"
                )
            refresh_at = time.monotonic() + 300
            while not self.stop.is_set():
                if self.inventory_paths and time.monotonic() >= refresh_at:
                    try:
                        self.inventories = load_inventories(self.inventory_paths)
                    except Exception as exc:
                        self.emit(
                            f"{datetime.now(UTC).isoformat()} inventory refresh failed: {exc}"
                        )
                    refresh_at = time.monotonic() + 300
                now = datetime.now(UTC)
                self.update_dashboard(store, now)
                with self.lock:
                    platforms = list(dict.fromkeys([*self.inventories, *self.refresh_pending]))
                for platform in platforms:
                    hosts = self.inventories.get(platform, [])
                    with self.lock:
                        refreshing = platform in self.refresh_pending
                    if refreshing:
                        self.run_focus_batch(store, platform)
                    if not hosts:
                        continue
                    priority = Priority.FOCUS if platform in self.focused else Priority.INFREQUENT
                    due = [
                        host
                        for host in hosts
                        if schedule_host(store.get(host, priority), now, self.policy).due_at <= now
                    ]
                    gate = schedule_host(
                        store.get_source(platform, "host_batch", priority), now, self.policy
                    )
                    batch_ready = gate.reason != "failure backoff" or gate.due_at <= now
                    if due and batch_ready and not refreshing and not self.stop.is_set():
                        self.run_scan(self.host_scan, store, platform, due[:20])
                    tc_due = self.due_tc_hosts(store, platform, hosts, priority, now)
                    if tc_due and not self.stop.is_set():
                        self.run_scan(self.source_scan, store, platform, "tc", tc_due)
                if (
                    not self.stop.is_set()
                    and schedule_host(
                        store.get_source("all", "github", Priority.FOCUS), now, self.policy
                    ).due_at
                    <= now
                ):
                    self.run_scan(self.source_scan, store, "all", "github", [])
                pieces = []
                for platform, hosts in self.inventories.items():
                    priority = Priority.FOCUS if platform in self.focused else Priority.INFREQUENT
                    states = [store.get(host, priority) for host in hosts]
                    unseen = sum(state.last_attempt is None for state in states)
                    failures = sum(state.consecutive_failures > 0 for state in states)
                    pieces.append(f"{platform} {len(hosts)} unattempted={unseen} failed={failures}")
                with self.lock:
                    self.status = " | ".join(pieces)
                self.stop.wait(1)
        except Exception as exc:
            self.failure = str(exc) or type(exc).__name__
            with self.lock:
                self.status = f"Watcher stopped: {self.failure}"
            self.emit(f"{datetime.now(UTC).isoformat()} watcher failed: {self.failure}")
        finally:
            if store is not None:
                store.close()


def schedule_view_key(key: int, vertical: int, horizontal: int) -> tuple[bool, int, int, bool]:
    """Handle navigation in the schedule view; return open, offsets and quit."""
    if key == 27:
        return False, vertical, horizontal, False
    if key in (ord("q"), ord("Q")):
        return True, vertical, horizontal, True
    if key in (curses.KEY_UP, ord("k")):
        vertical = max(0, vertical - 1)
    elif key in (curses.KEY_DOWN, ord("j")):
        vertical += 1
    elif key == curses.KEY_LEFT:
        horizontal = max(0, horizontal - 4)
    elif key == curses.KEY_RIGHT:
        horizontal += 4
    return True, vertical, horizontal, False


def events_view_key(
    key: int, view: ViewState, opened: bool, horizontal: int
) -> tuple[bool, bool, int]:
    """Handle event-view navigation, preserving normal quit and scroll keys."""
    if key in (ord("e"), ord("E")) or (opened and key == 27):
        opened = not opened
        view.focus = "events" if opened else "dashboard"
        view.scroll = 0
        return True, opened, 0
    if opened and key in (curses.KEY_LEFT, curses.KEY_RIGHT):
        return True, opened, max(0, horizontal + (-4 if key == curses.KEY_LEFT else 4))
    return (
        (True, opened, horizontal) if opened and key == ord("\t") else (False, opened, horizontal)
    )


def dashboard_visible_rows(
    header: str, height: int, width: int, lines: list[str], paused: bool
) -> int:
    """Use the same layout calculation as rendering to bound scrolling."""
    if height < 9 or width - 1 < 36:
        return max(0, height - 2)
    _, _, visible, _ = framed_lines(header, (), height, width - 1, ViewState(), lines, paused)
    return visible


@contextlib.contextmanager
def hidden_cursor():
    """Hide the cursor while curses is active and restore its previous state."""
    previous = None
    with contextlib.suppress(curses.error):
        previous = curses.curs_set(0)
    try:
        yield
    finally:
        if previous is not None:
            with contextlib.suppress(curses.error):
                curses.curs_set(previous)


def initialize_colors() -> tuple[int, int, int, int, dict[str, int]]:
    """Initialize the TUI palette, retaining readable monochrome fallbacks."""
    bar_attr = curses.A_REVERSE
    paused_attr = curses.A_REVERSE | curses.A_BOLD
    logo_attr = accent_attr = curses.A_BOLD
    cell_attrs: dict[str, int] = {}
    with contextlib.suppress(curses.error):
        if curses.has_colors():
            curses.start_color()
            background = curses.COLOR_BLACK
            with contextlib.suppress(curses.error):
                curses.use_default_colors()
                background = -1
            curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
            curses.init_pair(2, curses.COLOR_RED, background)
            curses.init_pair(3, curses.COLOR_YELLOW, background)
            curses.init_pair(4, curses.COLOR_GREEN, background)
            curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_YELLOW)
            curses.init_pair(6, curses.COLOR_MAGENTA, background)
            curses.init_pair(7, curses.COLOR_CYAN, background)
            bar_attr = curses.color_pair(1) | curses.A_BOLD
            paused_attr = curses.color_pair(5) | curses.A_BOLD
            logo_attr = curses.color_pair(6) | curses.A_BOLD
            accent_attr = curses.color_pair(7) | curses.A_BOLD
            cell_attrs = {
                "failed": curses.color_pair(2) | curses.A_BOLD,
                "active": curses.color_pair(3) | curses.A_BOLD,
                "partial": curses.color_pair(3) | curses.A_BOLD,
                "ok": curses.color_pair(4),
            }
    return bar_attr, paused_attr, logo_attr, accent_attr, cell_attrs


def run_watcher(  # noqa: C901, PLR0915
    inventories: dict[str, list[str]],
    focused: set[str],
    policy: SchedulePolicy,
    inventory_paths: dict[str, Path] | None = None,
    *,
    interactive: bool = True,
) -> None:
    """Run the watcher and its curses interface until the operator quits."""
    watcher = Watcher(
        inventories,
        focused,
        policy,
        inventory_paths,
        print_events=not interactive,
        start_paused=False,
    )
    watcher.directory.mkdir(parents=True, exist_ok=True)
    lock_path = watcher.directory / "smart-gather.lock"
    with lock_path.open("a") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another smart gather watcher is already running") from exc

        def screen_loop(screen) -> None:
            screen.timeout(200)
            bar_attr, paused_attr, logo_attr, accent_attr, cell_attrs = initialize_colors()
            worker = threading.Thread(target=watcher.run, daemon=True)
            watcher.emit(f"{datetime.now(UTC).isoformat()} watcher started · Space to pause")
            worker.start()
            view = ViewState(focus="dashboard")
            schedule_open = False
            events_open = False
            vertical = horizontal = 0
            try:
                while True:
                    with watcher.lock:
                        events = list(watcher.events)
                        event_sequence = watcher.event_sequence
                        paused, active, rows = (
                            watcher.paused,
                            watcher.active_scan,
                            list(watcher.dashboard),
                        )
                        target = watcher.active_target
                        failure = watcher.failure
                        details = list(watcher.schedule_details)
                        coverage = list(watcher.coverage)
                        refresh_progress = (
                            f"focus refresh {watcher.refresh_done}/{watcher.refresh_total}"
                            if watcher.refresh_pending
                            else None
                        )
                    view.sync_events(event_sequence, len(events))
                    if target:
                        updated = []
                        for row in rows:
                            if row.population == target[0]:
                                if target[1] in ("host", "github"):
                                    row = replace(row, host=replace(row.host, label="scanning"))
                                elif row.tc is not None:
                                    row = replace(row, tc=replace(row.tc, label="scanning"))
                            updated.append(row)
                        rows = updated
                    now = datetime.now(UTC)
                    height, width = screen.getmaxyx()
                    content_width = width - 5 if height >= 9 and width - 1 >= 36 else width - 1
                    lines = dashboard_lines(rows, max(0, content_width), now) if rows else []
                    header = watcher_header(
                        now,
                        rows,
                        paused=paused,
                        active=active,
                        target=target,
                        failure=failure,
                        frame=int(time.monotonic() * 4),
                    )
                    if refresh_progress:
                        header += f" · {refresh_progress}"
                    dashboard_visible = dashboard_visible_rows(header, height, width, lines, paused)
                    event_visible = max(0, height - 2)
                    view.dashboard_scroll = min(
                        view.dashboard_scroll, max(0, len(lines) - max(1, dashboard_visible))
                    )
                    view.scroll = min(view.scroll, max(0, len(events) - max(1, event_visible)))
                    if target:
                        target_source = "refs" if target == ("github", "github") else target[1]
                        details = [
                            replace(row, state="scanning")
                            if (row.population, row.source) == (target[0], target_source)
                            else row
                            for row in details
                        ]
                    schedule_lines = schedule_detail_lines(details, coverage, now)
                    if schedule_open:
                        vertical = min(vertical, max(0, len(schedule_lines) - max(0, height - 2)))
                        horizontal = min(
                            horizontal,
                            max(0, max(map(len, schedule_lines), default=0) - max(1, width - 1)),
                        )
                        draw_schedule_screen(
                            screen,
                            schedule_lines,
                            vertical,
                            horizontal,
                            bar_attr=paused_attr if paused and not failure else bar_attr,
                            state=(
                                "STOPPED"
                                if failure
                                else "PAUSING"
                                if paused and active
                                else "PAUSED"
                                if paused
                                else "RUNNING"
                            ),
                        )
                    elif events_open:
                        horizontal = min(
                            horizontal,
                            max(0, max(map(len, events), default=0) - max(1, width - 1)),
                        )
                        draw_events_screen(
                            screen,
                            events,
                            view.scroll,
                            horizontal,
                            bar_attr=paused_attr if paused and not failure else bar_attr,
                        )
                    else:
                        draw_screen(
                            screen,
                            header,
                            events,
                            view,
                            dashboard=lines,
                            paused=paused,
                            bar_attr=paused_attr if paused and not failure else bar_attr,
                            dashboard_rows=rows,
                            cell_attrs=cell_attrs,
                            logo_attr=logo_attr,
                            accent_attr=accent_attr,
                            status_attr=cell_attrs.get(
                                "failed" if failure else "active" if paused else "ok", curses.A_BOLD
                            )
                            | curses.A_BOLD,
                        )
                    key = screen.getch()
                    if key == ord(" "):
                        watcher.toggle_pause()
                        continue
                    if key in (ord("r"), ord("R")):
                        watcher.request_focus_refresh()
                        continue
                    if not schedule_open:
                        handled, events_open, horizontal = events_view_key(
                            key, view, events_open, horizontal
                        )
                        if handled:
                            continue
                    if key in (ord("s"), ord("S")) and not events_open:
                        schedule_open = not schedule_open
                        vertical = horizontal = 0
                        continue
                    if schedule_open:
                        schedule_open, vertical, horizontal, quit_requested = schedule_view_key(
                            key, vertical, horizontal
                        )
                        if quit_requested:
                            break
                        continue
                    if not events_open:
                        view.focus = "dashboard"
                        if key == ord("\t"):
                            continue
                    if not view.key(
                        key,
                        up=curses.KEY_UP,
                        down=curses.KEY_DOWN,
                        end=curses.KEY_END,
                        event_count=len(events),
                        dashboard_count=len(lines),
                        event_visible=event_visible,
                        dashboard_visible=dashboard_visible,
                    ):
                        break
            finally:
                watcher.stop.set()
                while worker.is_alive():
                    draw_screen(
                        screen,
                        "Stopping after current scan...",
                        list(watcher.events),
                        view,
                        bar_attr=bar_attr,
                    )
                    worker.join(timeout=0.2)

        def screen_with_hidden_cursor(screen) -> None:
            with hidden_cursor():
                screen_loop(screen)

        if interactive:
            curses.wrapper(screen_with_hidden_cursor)
        else:
            watcher.run()
        if watcher.failure:
            raise RuntimeError(watcher.failure)
