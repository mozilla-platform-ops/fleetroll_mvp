"""Scheduling decisions for the smart gather watcher.

The policy is independent of collection and persistence so it can be evaluated
for a preview without contacting hosts or changing scheduler state.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path

from .utils import parse_host_list


class Priority(Enum):
    FOCUS = "focus"
    INFREQUENT = "infrequent"


@dataclass(frozen=True)
class HostSchedule:
    """The evidence needed to decide when one host should be checked again."""

    priority: Priority
    last_attempt: datetime | None = None
    consecutive_failures: int = 0
    override_present: bool | None = None
    last_success: datetime | None = None
    outcome: str | None = None


@dataclass(frozen=True)
class GithubSummary:
    """Components of the latest GitHub attempt; None means not known."""

    refs_found: int | None = None
    refs_requested: int | None = None
    unknown_overrides: int | None = None
    missing_artifacts: int | None = None
    pools_ok: bool | None = None


@dataclass(frozen=True)
class SchedulePolicy:
    focus_interval: timedelta = timedelta(minutes=10)
    override_interval: timedelta = timedelta(minutes=3)
    infrequent_interval: timedelta = timedelta(days=1)
    retry_initial: timedelta = timedelta(minutes=10)
    retry_max: timedelta = timedelta(hours=1)

    def __post_init__(self) -> None:
        intervals = (
            self.focus_interval,
            self.override_interval,
            self.infrequent_interval,
            self.retry_initial,
            self.retry_max,
        )
        if any(interval <= timedelta(0) for interval in intervals):
            raise ValueError("schedule intervals must be positive")
        if self.retry_max < self.retry_initial:
            raise ValueError("maximum retry interval must be at least the initial interval")


@dataclass(frozen=True)
class Decision:
    due_at: datetime
    reason: str


@dataclass(frozen=True)
class ScanSummary:
    """One completed population/collector scan for operator-facing logs."""

    finished_at: datetime
    population: str
    collector: str
    attempted: int
    succeeded: int
    failed: int
    unknown: int
    elapsed: timedelta
    next_due: datetime | None = None
    details: str | None = None
    problem: bool = False


def scan_summary_status(summary: ScanSummary) -> str:
    """Classify the outcome without hiding partial success."""
    return (
        "partial"
        if summary.succeeded and (summary.failed or summary.unknown or summary.problem)
        else "failed"
        if summary.failed or summary.problem
        else "unknown"
        if summary.unknown
        else "ok"
    )


def format_scan_summary(summary: ScanSummary) -> str:
    """Render a single tail-friendly line without embedding multiline errors."""
    status = scan_summary_status(summary)
    line = (
        f"{summary.finished_at.isoformat()} {summary.population} {summary.collector} "
        f"{status} attempted={summary.attempted} ok={summary.succeeded} "
        f"failed={summary.failed} unknown={summary.unknown} "
        f"elapsed={summary.elapsed.total_seconds():.1f}s"
    )
    if summary.next_due is not None:
        line += f" next={summary.next_due.isoformat()}"
    if summary.details:
        line += f" details={' '.join(summary.details.split())}"
    return line


def format_compact_scan_summary(summary: ScanSummary) -> str:
    """Render a concise local-time event for the terminal dashboard."""
    parts = [
        summary.finished_at.astimezone().strftime("%H:%M:%S"),
        summary.population,
        summary.collector,
        scan_summary_status(summary),
        f"{summary.succeeded}/{summary.attempted} ok",
    ]
    if summary.failed:
        parts.append(f"{summary.failed} fail")
    if summary.unknown:
        parts.append(f"{summary.unknown} unknown")
    if summary.details:
        parts.append("details")
    parts.append(f"{summary.elapsed.total_seconds():.1f}s")
    if summary.next_due is not None:
        seconds = max(0, int((summary.next_due - summary.finished_at).total_seconds()))
        when = (
            "now"
            if seconds == 0
            else f"{seconds}s"
            if seconds < 60
            else f"{seconds // 60}m"
            if seconds < 3600
            else f"{seconds // 3600}h"
            if seconds < 86400
            else f"{seconds // 86400}d"
        )
        parts.append(f"next {when}")
    return " ".join(parts)


def schedule_host(host: HostSchedule, now: datetime, policy: SchedulePolicy) -> Decision:
    """Compute the next attempt; an unseen host is immediately due.

    Failure backoff takes precedence over override priority. The infrequent
    interval also caps retries, so a failed background scan is never postponed
    beyond its regular cadence.
    """
    if host.consecutive_failures < 0:
        raise ValueError("consecutive failures cannot be negative")
    if host.last_attempt is None:
        return Decision(now, "never attempted")
    if host.consecutive_failures:
        exponent = min(host.consecutive_failures - 1, 30)
        interval = min(policy.retry_initial * (2**exponent), policy.retry_max)
        if host.priority is Priority.INFREQUENT:
            interval = min(interval, policy.infrequent_interval)
        return Decision(host.last_attempt + interval, "failure backoff")
    if host.priority is Priority.INFREQUENT:
        return Decision(host.last_attempt + policy.infrequent_interval, "infrequent platform")
    if host.override_present is True:
        return Decision(host.last_attempt + policy.override_interval, "override present")
    return Decision(host.last_attempt + policy.focus_interval, "focused platform")


def load_inventories(paths: dict[str, Path]) -> dict[str, list[str]]:
    """Load the complete platform inventories, rejecting ambiguous ownership."""
    inventories: dict[str, list[str]] = {}
    owners: dict[str, str] = {}
    for platform, path in paths.items():
        hosts = list(dict.fromkeys(parse_host_list(path)))
        for host in hosts:
            key = host.casefold()
            if key in owners and owners[key] != platform:
                raise ValueError(f"host {host} is listed in both {owners[key]} and {platform}")
            owners[key] = platform
        inventories[platform] = hosts
    return inventories


class ScheduleStore:
    """Persist scheduler state separately from collected evidence.

    Opening a store creates its parent and schema. Preview callers should open
    an existing database read-only, or treat a missing database as empty.
    """

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        if read_only:
            # A missing scheduler database is equivalent to an empty one and
            # must not cause a preview to create a directory or database.
            if not path.exists():
                self.conn = None
                return
            self.conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
            self.source_has_outcome = "outcome" in {
                row[1] for row in self.conn.execute("PRAGMA table_info(source_schedule)")
            }
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS host_schedule (
            host TEXT PRIMARY KEY,
            last_attempt TEXT,
            last_success TEXT,
            failures INTEGER NOT NULL DEFAULT 0,
            override_present INTEGER
        )""")
        self.conn.execute("""CREATE TABLE IF NOT EXISTS source_schedule (
            population TEXT NOT NULL,
            source TEXT NOT NULL,
            last_attempt TEXT NOT NULL,
            last_success TEXT,
            failures INTEGER NOT NULL DEFAULT 0,
            outcome TEXT,
            PRIMARY KEY (population, source)
        )""")
        self.conn.execute("""CREATE TABLE IF NOT EXISTS github_summary (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            refs_found INTEGER, refs_requested INTEGER, unknown_overrides INTEGER,
            missing_artifacts INTEGER, pools_ok INTEGER
        )""")
        if "outcome" not in {
            row[1] for row in self.conn.execute("PRAGMA table_info(source_schedule)")
        }:
            self.conn.execute("ALTER TABLE source_schedule ADD COLUMN outcome TEXT")
        self.source_has_outcome = True
        self.conn.commit()

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()

    def get(self, host: str, priority: Priority) -> HostSchedule:
        if self.conn is None:
            return HostSchedule(priority)
        row = self.conn.execute(
            "SELECT last_attempt, failures, override_present, last_success FROM host_schedule WHERE host = ?",
            (host,),
        ).fetchone()
        if row is None:
            return HostSchedule(priority)
        return HostSchedule(
            priority,
            datetime.fromisoformat(row[0]) if row[0] else None,
            row[1],
            None if row[2] is None else bool(row[2]),
            datetime.fromisoformat(row[3]) if row[3] else None,
        )

    def record(
        self, host: str, at: datetime, *, succeeded: bool, override_present: bool | None = None
    ) -> None:
        """Record one completed attempt; failed attempts retain prior evidence."""
        if self.conn is None:
            raise RuntimeError("cannot record in an empty read-only schedule store")
        timestamp = at.isoformat()
        with self.conn:
            self.conn.execute(
                """INSERT INTO host_schedule
                   (host, last_attempt, last_success, failures, override_present)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(host) DO UPDATE SET
                     last_attempt = excluded.last_attempt,
                     last_success = CASE WHEN ? THEN excluded.last_success
                                         ELSE host_schedule.last_success END,
                     failures = CASE WHEN ? THEN 0 ELSE host_schedule.failures + 1 END,
                     override_present = CASE WHEN ? AND excluded.override_present IS NOT NULL
                                             THEN excluded.override_present
                                             ELSE host_schedule.override_present END""",
                (
                    host,
                    timestamp,
                    timestamp if succeeded else None,
                    0 if succeeded else 1,
                    int(override_present) if succeeded and override_present is not None else None,
                    succeeded,
                    succeeded,
                    succeeded,
                ),
            )

    def get_source(self, population: str, source: str, priority: Priority) -> HostSchedule:
        """Read a population/source schedule without coupling it to host retries."""
        if self.conn is None:
            return HostSchedule(priority)
        query = (
            "SELECT last_attempt, failures, last_success, outcome FROM source_schedule "
            "WHERE population = ? AND source = ?"
            if self.source_has_outcome
            else "SELECT last_attempt, failures, last_success, NULL FROM source_schedule "
            "WHERE population = ? AND source = ?"
        )
        row = self.conn.execute(
            query,
            (population, source),
        ).fetchone()
        if row is None:
            return HostSchedule(priority)
        return HostSchedule(
            priority,
            datetime.fromisoformat(row[0]),
            row[1],
            last_success=datetime.fromisoformat(row[2]) if row[2] else None,
            outcome=row[3],
        )

    def get_github_summary(self) -> GithubSummary | None:
        """Read the last component results, including from pre-migration databases."""
        if (
            self.conn is None
            or not self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'github_summary'"
            ).fetchone()
        ):
            return None
        row = self.conn.execute(
            "SELECT refs_found, refs_requested, unknown_overrides, missing_artifacts, pools_ok "
            "FROM github_summary WHERE id = 1"
        ).fetchone()
        if row is None:
            return None
        return GithubSummary(
            row[0], row[1], row[2], row[3], None if row[4] is None else bool(row[4])
        )

    def get_sources(
        self, populations: list[str], source: str, priority: Priority
    ) -> dict[str, HostSchedule]:
        """Read independent source schedules in bounded batches."""
        result = {population: HostSchedule(priority) for population in populations}
        if self.conn is None:
            return result
        for start in range(0, len(populations), 400):
            batch = populations[start : start + 400]
            placeholders = ",".join("?" for _ in batch)
            outcome = "outcome" if self.source_has_outcome else "NULL"
            query = (
                "SELECT population, last_attempt, failures, last_success, "  # noqa: S608 - fixed identifiers and placeholders only
                f"{outcome} FROM source_schedule WHERE source = ? AND population IN ({placeholders})"
            )
            for population, attempted, failures, success, status in self.conn.execute(
                query, (source, *batch)
            ):
                result[population] = HostSchedule(
                    priority,
                    datetime.fromisoformat(attempted),
                    failures,
                    last_success=datetime.fromisoformat(success) if success else None,
                    outcome=status,
                )
        return result

    def record_source(
        self,
        population: str,
        source: str,
        at: datetime,
        *,
        succeeded: bool,
        outcome: str | None = None,
        github_summary: GithubSummary | None = None,
    ) -> None:
        """Record an independently completed population/source attempt."""
        if self.conn is None:
            raise RuntimeError("cannot record in an empty read-only schedule store")
        timestamp = at.isoformat()
        with self.conn:
            self.conn.execute(
                """INSERT INTO source_schedule
                   (population, source, last_attempt, last_success, failures, outcome)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(population, source) DO UPDATE SET
                     last_attempt = excluded.last_attempt,
                     last_success = CASE WHEN ? THEN excluded.last_success
                                         ELSE source_schedule.last_success END,
                     failures = CASE WHEN ? THEN 0 ELSE source_schedule.failures + 1 END,
                     outcome = excluded.outcome""",
                (
                    population,
                    source,
                    timestamp,
                    timestamp if succeeded else None,
                    0 if succeeded else 1,
                    outcome or ("ok" if succeeded else "failed"),
                    succeeded,
                    succeeded,
                ),
            )
            if github_summary is not None:
                self.conn.execute(
                    """INSERT INTO github_summary
                       (id, refs_found, refs_requested, unknown_overrides, missing_artifacts, pools_ok)
                       VALUES (1, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                         refs_found = excluded.refs_found, refs_requested = excluded.refs_requested,
                         unknown_overrides = excluded.unknown_overrides,
                         missing_artifacts = excluded.missing_artifacts, pools_ok = excluded.pools_ok""",
                    (
                        github_summary.refs_found,
                        github_summary.refs_requested,
                        github_summary.unknown_overrides,
                        github_summary.missing_artifacts,
                        github_summary.pools_ok,
                    ),
                )

    def record_source_results(
        self,
        source: str,
        at: datetime,
        outcomes: dict[str, bool],
        *,
        reset_failures: set[str] | None = None,
    ) -> None:
        """Atomically record completed per-host source attempts."""
        if self.conn is None:
            raise RuntimeError("cannot record in an empty read-only schedule store")
        timestamp = at.isoformat()
        reset = reset_failures or set()
        with self.conn:
            self.conn.executemany(
                """INSERT INTO source_schedule
                   (population, source, last_attempt, last_success, failures, outcome)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(population, source) DO UPDATE SET
                     last_attempt = excluded.last_attempt,
                     last_success = COALESCE(excluded.last_success, source_schedule.last_success),
                     failures = CASE WHEN excluded.failures = 0 THEN 0
                                     WHEN ? THEN 1
                                     ELSE source_schedule.failures + 1 END,
                     outcome = excluded.outcome""",
                [
                    (
                        host,
                        source,
                        timestamp,
                        timestamp if ok else None,
                        0 if ok else 1,
                        "ok" if ok else "failed",
                        host in reset,
                    )
                    for host, ok in outcomes.items()
                ],
            )
