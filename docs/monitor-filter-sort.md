# Filter and sort hosts

Use the same query language in the monitor's `/` bar, CLI `--filter`, named
filters, gather selectors, and the [web host grid](web-interface.md).

```bash
uv run fleetroll host monitor hosts.list --once \
  --filter "pp_last>20h sort:tc_act:desc,host"
uv run fleetroll host monitor hosts.list --once --hostname-only \
  --filter-file configs/filters/moonshots-hung.yaml
```

## Query syntax

Conditions have the form `column<operator>value`, with no internal spaces.
Separate conditions with spaces; all must match. Names and string comparisons
are case-insensitive. Values cannot contain whitespace.

| Operator | Meaning |
| --- | --- |
| `=`, `!=` | Equal / not equal |
| `~` | Contains |
| `>`, `<`, `>=`, `<=` | Ordered comparison |

Duration columns (`pp_last`, `tc_act`, `uptime`, `tc_t_dur`) accept values such as
`20h`, `5m`, `1d`, and `1h30m`. Other values compare as strings. `os=L|M` matches
either OS; `os!=L|M` excludes both. Pipe alternatives apply only to `=` and `!=`.

Use `col=` for missing data and `col!=` for present data. Display sentinels `-`
and `--` count as empty; `?` remains a literal unknown value (`pp_sha=?`).
An empty pipe alternative also matches missing data: `role=|?|missing` includes
empty roles, unknown roles, and the literal `missing` used when no role file exists.
`role!=|?|missing` excludes all three states.
For `data`, presence means at least one parseable host or TC age; `?/-` and `-/-`
are empty. Duration comparisons use the larger available age, so `data>30m`
means at least one observed age exceeds 30 minutes. Separate `data.a`/`data.t`
queries are not supported.

Sort with `sort:column[:asc|desc][,column...]` anywhere in the query. Ascending
is the default; columns take priority left to right. Duration sorting uses
seconds, string sorting ignores case, and missing/unknown values sort last in
both directions.

```text
healthy=n sort:tc_act:desc
os=L pp_last>20h sort:pp_last:desc,host
ovr_bch~resolverd wt_ovr=y
note= sort:host
override=present
```

Supported fields: `host`, `os`, `role`, `override`, `vlt_sha`, `ovr_bch`, `uptime`, `pp_last`,
`pp_sha`, `pp_exp`, `pp_match`, `tc_act`, `tc_t_dur`, `tc_quar`, `data`, `healthy`,
`pool`, `wt_ovr`, `ovr_checksum`, and `note`. Aliases are `ovr_branch` for
`ovr_bch`, `ovr_sha_full` for `ovr_checksum`, `tc_j_sf` for `tc_t_dur`, and
`health` for `healthy`.

Configuration verification v1 adds `config`, `verify_why`, `verify_age`
(duration), `activity`, `activity_reasons`, `puppet_result`, `revision_match`,
`override_match`, `vault_match`, `tc_lookup`, `workload`, `host_fresh`,
`reference_fresh`, and `tc_fresh`. For example:

```text
config=not_verified|unknown sort:host
config=verified activity=not_recent
verify_why~v1_null_is_ambiguous
reference_fresh=stale sort:verify_age:desc,host
```

`config=not_verified` excludes unknown; configuration and activity are independent.
Use the new `configuration-review.yaml`/`configuration-verified.yaml` saved filters
to opt in. Existing `healthy`/`pp_match` queries keep their compatibility semantics.
See [verification v1](reference/configuration-verification.md) for source bounds,
v1 applied-null limitations, and the exact JSON contract.

Recorded Linux diagnostics also support `gwhc_worker`, `gwhc_disk`,
`gwhc_disk_alert`, `gwhc_age` (duration), `gwhc_ts`, and `gwhc_source`.
For example, `gwhc_worker=stopped gwhc_age<15m` selects recent stopped-process
observations; `gwhc_disk_alert=alert` selects recent low-space evidence.
Statuses `unknown` and `stale` are explicit, matchable values. See
[recorded gwhc evidence](reference/recorded-gwhc.md) for scope and freshness.

`ovr_bch` now compares only the raw branch from structured cached override
details. For example, `ovr_bch=release` matches `release` with any checksum or
worker-pool setting, but excludes `release-next`. `ovr_bch~release` matches both.
No display label, checksum or `*wt` annotation participates. An unavailable
branch is empty: `ovr_bch=` includes absent overrides, present overrides whose
branch cannot be resolved, and unknown presence. Combine with `override=absent`,
`override=present`, or `override=?` to distinguish those states.
`ovr_bch!=release` also includes unavailable branches; add `ovr_bch!=` to
restrict it to known branches. Missing local contents can leave a present
override unresolved until collection supplies the file.

`sort:ovr_bch` and the keyboard's branch sort use that same raw value, ignoring
case. A leading eight-digit date followed by `-` or `_` is ignored for grouping,
so `20261104-linux_upgrade_v115` and `20261105-linux_upgrade_v115` stay together.
Within each name group, full branch names sort by date (oldest first ascending,
newest first descending). Filters still match the full branch, including its date.
Known branches come first in both directions; all unavailable branches
share a final bucket, retaining their distinct `override` states. Explicit
secondary sort keys take precedence over the full override checksum and natural
hostname tie-breakers. Both tie-breakers are ascending in either branch direction.
Failed audits use the same last-success fallback for display, filtering and sorting.

Migration: `ovr_bch` formerly compared formatted branch/checksum/worker-type text.
Use `ovr_bch=release` for exact branch selection, and change annotation queries
such as `ovr_bch~*wt` to `wt_ovr=y`. Use `override=present` instead of the old
`ovr_bch!=` when you mean all recorded overrides, including unresolved branches;
the bundled `linux-overrides` saved filter has been updated accordingly.
The repository's branch-list script uses `ovr_bch~...` and now searches only branches.
`sha` and its legacy alias `ovr_sha` deliberately retain formatted-text behavior
for saved queries; they are no longer aliases for `ovr_bch`.

Use `ovr_checksum=FULL_CHECKSUM` for exact full-file identity. Equality never
expands a prefix. `ovr_checksum~PREFIX` matches that prefix as a substring of the
full checksum; it can also match an interior substring and does not guarantee
uniqueness. Review matches before exporting a host selection. Legacy
`sha~PREFIX`/`ovr_sha~PREFIX` only search displayed text (normally an eight-character
checksum), so migrate checksum selection to `ovr_checksum`. Neither display
abbreviations nor human-readable labels establish full checksum equality.

Use `override=present` or `override=absent` to test recorded file presence
independently of its checksum, branch, or worker-pool setting. Unknown or missing
evidence matches neither. A failed audit can retain the last successful state;
these filters do not impose a freshness requirement.
The `os` field identifies OS family (`L` Linux, `M` macOS, `W` Windows), not
Ubuntu release. Fleetroll does not currently collect an OS-version field.
The saved `linux-1804` and `linux-2404` filters infer assignment from the last
observed role, which can be retained after a failed gather. They do not verify
the installed Ubuntu version or evidence freshness. Run these views against
`configs/host-lists/linux/all.list` and inspect evidence age; the
`linux-unobserved` view includes hosts with no recorded role, but does not include
hosts that retain a historical role. Future baseline coverage reporting will
account separately for stale evidence and roles outside the saved views.

`healthy` is the recorded revision/vault/activity signal, not a comprehensive
freshness or recovery gate. Stale or failed TC collection makes activity unknown.
On Linux/macOS, an otherwise positive result needs matching full
deployed/applied vault checksums; missing applied evidence is unknown. `pp_match`
continues to compare revisions. `healthy=n` excludes unknown rows; `healthy!=y`
includes negative and unknown, while `healthy=` selects unknown only. Windows
keeps its pool-hash/activity behavior. See [rollout verification](rollout-health-verification.md)
for the exact compatibility behavior and evidence limits.

## Gather matching hosts

`gather all`, `gather host`, and `gather tc` accept `--filter QUERY` or
`--filter-file FILE.yaml` (mutually exclusive). The file contains a `query` string,
as in the saved-filter example below. Without a positional host/file, candidates
are the union of hosts in local host observations, TC observations, and retained
worker identity history. A positional file/host restricts the candidate scope.

```bash
uv run fleetroll gather all --filter 'override=present' --quiet
uv run fleetroll gather host configs/host-lists/linux/all.list \
  --filter 'override=present'
uv run fleetroll gather tc --filter-file configs/filters/linux-2404.yaml
```

Filters run against recorded monitor rows before collection, using the same
last-success fallback, override cache, notes, and TC evidence. The selected set
is frozen for combined host and TC collection; it is reevaluated on the next
invocation. Counts and selection scope go to stderr, leaving collection stdout
unchanged. Invalid/empty queries and conflicting filter flags exit 2. Zero matches
exit 0 without host, TC, or GitHub collection; with `--json`, stdout contains
`{"status": "no_matches", "results": []}`. Without `--json`, only the selection
diagnostic is printed to stderr.

Database selection is not complete inventory discovery. Continue periodic
collection of the entire baseline to observe newly enrolled hosts, override
changes, and migrations. The tmux launcher runs override-selected Linux
collection every three minutes and the whole Linux baseline every ten minutes.

## Interactive monitor

The same selectors also support [population override removal](override-removal.md),
including optional saved plans and live full-checksum verification before removal.

| Key | Action |
| --- | --- |
| `/` | Edit the current query |
| `Enter`, `Esc` | Apply / cancel an edit |
| `Ctrl-U` | Clear the input line |
| `↑`, `↓` while editing | Browse query history |
| `\` | Clear the active query |
| `f` | Open the filter picker |

The header shows the active query. Quick filters remain independent: `o` toggles
overrides only, and `O` cycles OS selection; both combine with the query using
AND. `s` cycles host → role → branch unless the query supplies `sort:`; the CLI
also accepts `--sort ovr_bch`. Clearing the
query leaves quick filters intact. Recent queries persist in
`~/.fleetroll/filter_history`.

The interactive monitor remembers the applied query, overrides-only toggle,
OS filter, and keyboard sort separately for each hostname or host-list path.
Explicit `--filter`, `--filter-file`, and `--sort` options take precedence for
their settings when the TUI opens. Use `--filter ''` to open with the query
cleared. `--once`, JSON, and other non-interactive output use only the command
line options.

## Saved filters and picker

For Moonshots, use `configs/host-lists/linux/all.list`. The former OS,
half, canary, and batch lists have been removed. Use saved filters or explicit
host arguments for subsets. To reuse a selection with a command accepting a host
list, export `host monitor --once --hostname-only` output to a temporary file and
review its contents first. Selection uses recorded evidence; check timestamps
and refresh the baseline after migrations so stale assignments remain visible.

Store one filter per `configs/filters/*.yaml` file, relative to the working
directory. Its filename stem is its display name; entries sort alphabetically.

```yaml
query: os=L role~talos
description: Linux Talos hosts
```

`query` is required and nonempty; `description` is optional (not displayed by the
TUI picker). The loader creates a missing directory and skips malformed files
with warnings. The picker reloads saved filters each time it opens.

The picker opens on **Recent**, with the active query selected if present and
the newest query selected otherwise. With empty history it opens on **Saved**,
which lists presets alphabetically. A dot marks the active query.

**Recent** and **Most Used** emphasize saved filter names and indent unnamed
queries. **Most Used** ranks queries by how many times you applied them with
Enter in the picker or `/` bar, with ties broken by most recent use. Counts
persist in `~/.fleetroll/filter_usage.sqlite3` and start accumulating with your
next apply. Existing history is still available in Recent.

| Picker key | Action |
| --- | --- |
| `←`, `→` | Switch between Recent, Saved, and Most Used |
| `↑`, `↓` | Move within the active tab |
| `PgUp`, `PgDn` | Move ten rows |
| `Home`, `End` | First / last row |
| Printable characters, Backspace, Ctrl-U | Edit the substring search across names and queries |
| `Enter` | Apply selection, promote it in history, and close; empty matches flash a message |
| `Esc` | Close |

Search resets each tab's cursor; tab switches preserve them while open. Search and
cursor positions are not saved across opens. The footer counts matching/total
rows. Small terminals show a resize prompt. Edit YAML files directly to create,
rename, or remove saved filters; the picker is read-only.

Parsing/sorting live in `fleetroll/commands/monitor/query.py`; named filters and
the picker live alongside it in `named_filters.py` and `filters_popup.py`.
