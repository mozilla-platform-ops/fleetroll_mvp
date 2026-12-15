"""Machine-readable recipes and workflow help for Fleetroll agents."""

import json
import shlex
from importlib.metadata import version
from typing import NotRequired, TypedDict

import click


class Step(TypedDict):
    instruction: str
    argv: NotRequired[list[str]]
    requires: NotRequired[list[str]]
    pipe_argv: NotRequired[list[str]]


class Workflow(TypedDict):
    summary: str
    steps: list[Step]
    references: list[str]


class Overview(TypedDict):
    launch: str
    summary: str
    operating_flow: list[str]
    quickstart_workflow: str
    command_map: dict[str, dict[str, str]]
    automation: str


_REPOSITORY = "https://github.com/mozilla-platform-ops/fleetroll_mvp/blob/main"
_MONITOR_DOCS = f"{_REPOSITORY}/docs/reference/monitor-json.md"
_VERIFICATION_DOCS = f"{_REPOSITORY}/docs/reference/configuration-verification.md"
_HOST_SNAPSHOT = ["fr", "host", "monitor", "{host}", "--once", "--json"]
_FRESHNESS_REPORT = ["fr", "data", "freshness", "{hosts_file}", "--json"]
_CONDITIONS = {
    "current_evidence_needed": "Current host evidence is needed.",
    "host_refreshed": "The host refresh has completed.",
    "strict_freshness_required": "Every expected host must have fresh data from both sources.",
    "override_approved": "Approval covers the exact file checksum and target hosts in the preview.",
    "override_deployed": "The approved override has been deployed to the reviewed hosts.",
    "fresh_host_audit": "A successful post-deployment host audit is available.",
    "rollout_refresh_needed": "The rollout needs fresher host, Taskcluster, or GitHub evidence.",
    "rollout_refreshed": "Rollout evidence was refreshed.",
    "freshness_reviewed": "Freshness and coverage have been reviewed for this host list.",
}
_LAUNCH = (
    "From the Fleetroll checkout, run `uv run fr guide`. Prefix the examples with `uv run` "
    "unless the virtual environment is active."
)
_OVERVIEW: Overview = {
    "launch": _LAUNCH,
    "summary": (
        "Fleetroll records host audits, Taskcluster observations, and GitHub refs. Use that "
        "evidence to investigate workers, compare rollouts, and verify changes."
    ),
    "operating_flow": [
        "Inspect recorded state first. Start with a full hostname or an explicit host list. "
        "Check source timestamps, failed collections, and missing evidence.",
        "Refresh the sources you need. Gather host state for Puppet or override questions, "
        "Taskcluster state for worker activity, and GitHub refs for branch comparisons.",
        "Report what the evidence supports. For rollouts, use fleet status for coverage and "
        "rollout report for task outcomes. For a requested change, preview the exact targets "
        "and verify the result with fresh evidence. Check Puppet application separately "
        "from the file write.",
    ],
    "quickstart_workflow": "inspect-host",
    "command_map": {
        "Read local records": {
            "host monitor": "Inspect host configuration, Puppet, and worker evidence.",
            "data freshness": "Check host and Taskcluster observation coverage and age.",
            "override show": "Inspect a stored Puppet override by checksum or name.",
            "vault show": "Inspect a stored vault file by checksum or name.",
            "note show": "Read operator notes about a host.",
        },
        "Report with Taskcluster queries": {
            "fleet status": "Read local override coverage and query Taskcluster pool queue counts.",
            "rollout report": "Compare Taskcluster outcomes for master and applied overrides.",
            "rollout compare-pools": "Compare like-for-like workloads across two pools.",
        },
        "Collect and record evidence": {
            "gather host": "Contact hosts over SSH and record their state.",
            "gather tc": "Query Taskcluster and record worker observations.",
            "gather gh": "Refresh recorded GitHub branch refs.",
            "gather all": "Run all three collectors for a scoped host population.",
        },
        "Read live host state over SSH": {
            "host diagnose": "Collect live Linux worker checks.",
            "host idle": "Check live Linux worker activity.",
            "host hold show": "Check whether a Linux worker has an operator hold.",
        },
        "Change managed hosts with --confirm": {
            "override set": "Deploy a Puppet override. Preview the exact file and targets first.",
            "override unset": "Remove an override. Use a saved plan for a reviewed population.",
            "vault set": "Deploy a vault file.",
            "host hold set": "Place a Linux worker on operator hold.",
            "host hold clear": "Clear an operator hold.",
            "host run-puppet": "Run Puppet. Use --only-if-idle to run only on idle Linux hosts.",
            "host reboot-if-idle": "Request a reboot after a live idle check.",
        },
        "Local tools and records": {
            "override create": "Check a branch or PR and generate a local override file.",
            "note add": "Record an operator note locally.",
            "note clear": "Clear a host's local notes.",
            "data maintain": "Maintain local Fleetroll data files.",
            "debug host-script": "Print the audit script used by gather host.",
            "web": "Open an interactive view of recorded evidence.",
        },
    },
    "automation": (
        "For scripts, prefer --json where supported and use --once for a finite monitor "
        "snapshot. Check the exit status and read the command's output contract. "
        "For fleet hosts, including test workers and rollout canaries, leave --audit-log "
        "unset unless the operator requests a custom path. "
        "The default keeps write records in the standard audit log and downloaded overrides "
        "in the monitor's cache. Capture command output separately for a per-run artifact."
    ),
}
_WORKFLOWS: dict[str, Workflow] = {
    "inspect-host": {
        "summary": "Inspect a host's recorded state and refresh it when needed.",
        "steps": [
            {
                "instruction": (
                    "Replace {host} with the full hostname. The optional jq projection selects "
                    "its record and shows audit success and time, configuration verification "
                    "and source freshness, and Taskcluster lookup and activity. Check the "
                    "lookup status and read activity alongside its observation timestamp."
                ),
                "argv": _HOST_SNAPSHOT,
                "pipe_argv": [
                    "jq",
                    "--arg",
                    "host",
                    "{host}",
                    ".[$host] | {host, ok, ts, configuration: .verification.configuration,\n"
                    "  freshness: .verification.freshness,\n"
                    "  taskcluster: (.taskcluster | {observation_ts, latest_lookup_status, last_date_active})}",
                ],
            },
            {
                "instruction": (
                    "Gather from the host when current evidence is needed. This contacts the "
                    "host and records a new audit."
                ),
                "argv": ["fr", "gather", "host", "{host}"],
                "requires": ["current_evidence_needed"],
            },
            {
                "instruction": "After gathering, read the snapshot again and check the new audit.",
                "argv": _HOST_SNAPSHOT,
                "requires": ["host_refreshed"],
            },
        ],
        "references": [_MONITOR_DOCS, _VERIFICATION_DOCS],
    },
    "check-freshness": {
        "summary": "Check the age and coverage of recorded host and Taskcluster data.",
        "steps": [
            {
                "instruction": (
                    "Replace {hosts_file} with a file of expected hosts. Check host and "
                    "Taskcluster freshness separately. Exit 0 means the report was produced, "
                    "and stale or missing data can still appear in it."
                ),
                "argv": _FRESHNESS_REPORT,
            },
            {
                "instruction": (
                    "Use this form when every expected host needs fresh data from both sources. "
                    "With --require-fresh, an unmet freshness policy produces exit 1."
                ),
                "argv": [
                    "fr",
                    "data",
                    "freshness",
                    "{hosts_file}",
                    "--json",
                    "--min-fresh-pct",
                    "100",
                    "--require-fresh",
                ],
                "requires": ["strict_freshness_required"],
            },
        ],
        "references": [f"{_REPOSITORY}/README.md#data-freshness"],
    },
    "preview-override": {
        "summary": "Preview setting an override on one host and verify it after deployment.",
        "steps": [
            {
                "instruction": (
                    "Preview the exact file and target. Replace {host} with the full hostname "
                    "and {override_file} with the local file. Review the target, SHA-256, "
                    "and worker type compatibility in the dry run. Leave --audit-log unset "
                    "unless the operator requests a custom path."
                ),
                "argv": [
                    "fr",
                    "override",
                    "set",
                    "{host}",
                    "--from-file",
                    "{override_file}",
                    "--json",
                ],
            },
            {
                "instruction": (
                    "Stop for approval of the exact file checksum and target hosts. Resume "
                    "verification only after the approved deployment has happened separately."
                ),
                "requires": ["override_approved"],
            },
            {
                "instruction": "Verify after deployment. Gather fresh host evidence.",
                "argv": ["fr", "gather", "host", "{host}"],
                "requires": ["override_approved", "override_deployed"],
            },
            {
                "instruction": (
                    "Check the refreshed audit and match observed.override_sha256 to the preview. "
                    "Use configured_worker_type.application_status for override convergence. "
                    "To verify that a particular Puppet commit landed, inspect "
                    "verification.components.revision. Check its state and provenance, and "
                    "compare values.applied_sha to the intended full commit SHA."
                ),
                "argv": _HOST_SNAPSHOT,
                "requires": ["override_approved", "override_deployed", "fresh_host_audit"],
            },
        ],
        "references": [
            f"{_REPOSITORY}/README.md#override-management",
            _MONITOR_DOCS,
            _VERIFICATION_DOCS,
        ],
    },
    "assess-rollout": {
        "summary": "Assess override coverage and Taskcluster outcomes for an explicit host list.",
        "steps": [
            {
                "instruction": (
                    "Use a file of full hostnames from one Puppet role. Read host and Taskcluster "
                    "freshness separately. This report reads local records."
                ),
                "argv": _FRESHNESS_REPORT,
            },
            {
                "instruction": (
                    "Refresh the scoped rollout evidence when needed. This contacts hosts over "
                    "SSH, queries Taskcluster for worker observations, and fetches GitHub refs."
                ),
                "argv": ["fr", "gather", "all", "{hosts_file}"],
                "requires": ["rollout_refresh_needed"],
            },
            {
                "instruction": "After collection, recheck freshness and review gaps before reporting.",
                "argv": _FRESHNESS_REPORT,
                "requires": ["rollout_refreshed"],
            },
            {
                "instruction": (
                    "Replace {role} with the Puppet role shared by the host list. Measure "
                    "override coverage from local records. The live Taskcluster queue counts "
                    "cover whole pools, including workers outside this host list."
                ),
                "argv": ["fr", "fleet", "status", "{hosts_file}", "--role", "{role}", "--json"],
                "requires": ["freshness_reviewed"],
            },
            {
                "instruction": (
                    "Assess task outcomes with the same list. This queries Taskcluster live for "
                    "worker runs, task metadata, and queue counts, using recorded configuration "
                    "for attribution. Report exclusions, sample size, and attribution coverage. "
                    "Read valid JSON even when the report exits 1 with failures or unknowns."
                ),
                "argv": ["fr", "rollout", "report", "{hosts_file}", "--json"],
                "requires": ["freshness_reviewed"],
            },
        ],
        "references": [
            f"{_REPOSITORY}/README.md#data-freshness",
            f"{_REPOSITORY}/README.md#override-management",
            f"{_REPOSITORY}/docs/rollout-report.md",
        ],
    },
}


def _show_overview() -> None:
    click.echo("Working with Fleetroll\n")
    click.echo(click.wrap_text(_OVERVIEW["launch"], width=88))
    click.echo()
    click.echo(click.wrap_text(_OVERVIEW["summary"], width=88))
    click.echo("\nHow to investigate a fleet")
    for number, instruction in enumerate(_OVERVIEW["operating_flow"], start=1):
        click.echo(
            click.wrap_text(
                instruction, width=88, initial_indent=f"{number}. ", subsequent_indent="   "
            )
        )

    quickstart = _WORKFLOWS[_OVERVIEW["quickstart_workflow"]]["steps"]
    click.echo("\nStart with one host (replace {host} with its full hostname)")
    click.echo(f"  {shlex.join(quickstart[0]['argv'])}")
    click.echo(f"  {shlex.join(quickstart[1]['argv'])}  # when current evidence is needed")
    click.echo("  After gathering, repeat the snapshot and check its timestamp and status.")

    click.echo("\nChoose a command")
    for heading, commands in _OVERVIEW["command_map"].items():
        click.echo(f"  {heading}")
        for command, purpose in commands.items():
            click.echo(f"    {command:<22} {purpose}")

    click.echo("\nWorkflows")
    for name, recipe in _WORKFLOWS.items():
        click.echo(f"  fr guide {name:<17} {recipe['summary']}")
    click.echo()
    click.echo(click.wrap_text(_OVERVIEW["automation"], width=88))
    click.echo("Use 'fr guide --json' for this guide and the full recipes.")


@click.command(hidden=True)
@click.argument("workflow", required=False, type=click.Choice(tuple(_WORKFLOWS)))
@click.option("--json", "json_output", is_flag=True, help="Emit the versioned guide and workflows.")
def guide(workflow: str | None, *, json_output: bool) -> None:
    """Find recipes for host checks, overrides, and rollouts."""
    if json_output:
        selected = _WORKFLOWS if workflow is None else {workflow: _WORKFLOWS[workflow]}
        catalog = {
            "schema_version": 2,
            "fleetroll_version": version("fleetroll"),
            "conditions": _CONDITIONS,
            "workflows": [{"id": name, **recipe} for name, recipe in selected.items()],
        }
        if workflow is None:
            catalog["overview"] = _OVERVIEW
        click.echo(json.dumps(catalog, indent=2))
        return

    if workflow is None:
        _show_overview()
        return

    recipe = _WORKFLOWS[workflow]
    click.echo(click.wrap_text(_LAUNCH, width=88))
    click.echo(f"\n{recipe['summary']}")
    for number, step in enumerate(recipe["steps"], start=1):
        click.echo(f"\n{number}. {step['instruction']}")
        for condition in step.get("requires", []):
            click.echo(f"   [Required] {_CONDITIONS[condition]}")
        if "argv" in step:
            click.echo(f"   {shlex.join(step['argv'])}")
        if "pipe_argv" in step:
            click.echo("   For a compact view with jq:")
            click.echo(f"   {shlex.join(step['argv'])} |")
            click.echo(f"   {shlex.join(step['pipe_argv'])}")
    click.echo()
    for reference in recipe["references"]:
        click.echo(reference)
