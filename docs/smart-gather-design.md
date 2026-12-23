# Smart gather watcher

Tracking: mvp-zpnm. This document describes the smart gather design and its
operational goals.

## Interface and scope

`fr gather smart --focus linux --infrequent mac,windows` runs a foreground
watcher TUI for the selected platform inventories. `--preview` reports resolved
inventory paths, coverage, scheduling decisions and next attempts without
network requests or scheduler mutations. Intervals and platform inventory paths
should be configurable; missing or empty inventories must be reported explicitly.
No generic rules engine or background service is planned for the first version.

Every inventory member, including an unknown host, receives an initial attempt.
Spread background work and bound concurrency to avoid startup bursts. Reload
inventories during operation so added hosts eventually receive an attempt.
Avoid overlapping watcher instances against the same scheduler state.

## Scheduling

Host scheduling starts with the pure policy in `fleetroll/smart_gather.py`:
focused hosts use ten minutes, focused hosts with a known override use three
minutes, and infrequent platforms use one day. Repeated failures back off from
ten minutes to a maximum of one hour, and never beyond the infrequent interval.
Unknown evidence does not imply either an absent override or an offline host.
Preserve the last known override separately from the result of the latest
attempt. Host batches contain at most 20 hosts and use at most 10 SSH workers;
additional jitter is not yet implemented.

Host, Taskcluster and GitHub schedules and failure state must be independent.
Taskcluster continues when host collection fails; a newly discovered host
may lack the identity needed for a useful lookup. When current identity is
unavailable, smart gather may query the last observed full worker identity and
records its original provenance. Such a historical lookup does not prove the
host's current identity or grant operational authority. When a newer current
identity appears after an unresolved or historical lookup, it queues a prompt
Taskcluster recheck. GitHub collection deduplicates
repositories and branches and includes Windows pool data. Both collectors
return structured results so partial failures remain visible and are retried.
Taskcluster successes and failures have independent per-host schedules: a failed
lookup backs off without delaying successful hosts. A collector-wide error with no
reliable per-host results backs off the batch. GitHub watches overrides from the
latest known evidence for inventory hosts, including retained evidence where the
latest collection is uncertain; missing evidence or cached content is unknown.
The standalone GitHub gather continues to scan all cached overrides.

On startup, the watcher checks for hosts whose last scheduler attempt was marked
failed despite a matching successful Taskcluster lookup. It schedules those hosts
for a fresh check without treating the old observation as a new success; unrelated
failures keep their existing backoff. Task-status errors include the task and
underlying exception in the separate diagnostics log.

Persist attempts, successes and failure counts with atomic updates and restart
recovery; calculate next due times from that state. Manual commands run
independently, but their observations do not currently advance the watcher's
schedule. The status line reports unattempted and failing hosts; preview shows
next due times. Interruptions and partial batches leave unattempted hosts due.

## Operator output

In a terminal, the watcher places a two-line logo and live status above bordered
population and recent-event panes, with a fixed key-help line. The recent pane
follows the latest events, showing at least three when space permits and growing
on taller terminals; the population pane fills the remaining height. Press `e`
for the full event history; arrow keys scroll,
End follows the latest events, and `e` or Esc returns to the dashboard. The logo and
frames fall back to a compact display on small terminals.
Without a terminal on either standard input or output, it prints event lines
instead of starting curses.

The interactive watcher starts running. Space pauses or resumes scanning; an
in-flight scan finishes before the pause takes effect. The paused status uses a
distinct color and the event log records pause and resume transitions. While
running, the status animates and shows the current scan or the next due scan;
the idle scheduler waits about a second between checks. The dashboard shows one
row per platform with host and Taskcluster state and next due times, and a
separate shared GitHub status line. Wide terminals group columns under Host and
Taskcluster and show the most recent attempt age; compact layouts use prefixed
column names to distinguish the sources. Host and Taskcluster observed counts
mean at least one successful watcher observation; failing counts reflect the
latest per-host attempts. These counts are separate and may overlap. A
collector-wide Taskcluster failure is shown as a batch error, while older
aggregate-only scheduler state does not invent per-host counts. The GitHub line
reports fetched/requested refs,
unknown host overrides, missing cached overrides, and Windows pool failures;
it also labels the normal interval and last/next attempts. Component results
persist with the scheduler, while older state without them remains unknown until
the next GitHub scan.
The host count represents hosts with at least one successful watcher observation,
with current failures shown separately. Taskcluster status summarizes its
individual host schedules. On short
terminals `[` and `]` scroll the dashboard without moving the fixed bars.

The dashboard's FREQ columns show normal policy: focused host populations are
`mixed` because overrides have a different interval, while other values show the
configured interval. Press `s` for all populations' normal, override and retry
schedules, last/next attempts, source state, and host coverage. Esc returns;
arrow keys scroll rows and columns on smaller terminals. Host NEXT is the
earliest eligible attempt, not a claim that the whole population scans then.
The same applies to Taskcluster NEXT; its LAST is the most recent batch.

The event log has one timestamped summary line per completed scan population
and collection type, in its own bordered pane. Include the platform, collector, attempted and successful
counts, failure or unknown counts, elapsed time, and the next scheduled attempt
where available. A partial or failed scan must be distinguishable from success.
Suppress collectors' per-host and multiline output in this mode; preserve
actionable error details in a separate inspectable record and refer to it from
the summary. Preview may show per-host decisions and reasons. Avoid printing idle
polling messages. Handle terminal resizing and small windows without hiding
failures or corrupting the display.

Mixed successful and unsuccessful results are labeled partial; an entirely
unsuccessful scan is failed. Failed Taskcluster hosts retry with backoff.
Recent LAST ages remain at `<1m` until a minute has elapsed.
The terminal event pane uses compact local-time summaries; `details` points to
`~/.fleetroll/smart-gather-errors.log`. Non-interactive output retains its full
timestamps and field names.
