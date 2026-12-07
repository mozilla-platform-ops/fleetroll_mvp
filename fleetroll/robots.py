"""Machine-readable recipes and workflow help for Fleetroll agents."""

import json
import shlex
from importlib.metadata import version
from typing import TypedDict

import click


class Step(TypedDict):
    instruction: str
    argv: list[str]


class Workflow(TypedDict):
    summary: str
    steps: list[Step]
    references: list[str]


_REPOSITORY = "https://github.com/mozilla-platform-ops/fleetroll_mvp/blob/main"
_MONITOR_DOCS = f"{_REPOSITORY}/docs/reference/monitor-json.md"
_HOST_SNAPSHOT = ["fr", "host", "monitor", "{host}", "--once", "--json"]
_WORKFLOWS: dict[str, Workflow] = {
    "inspect-host": {
        "summary": "Inspect a host's recorded state and refresh it when needed.",
        "steps": [
            {
                "instruction": (
                    "Replace {host} with the full hostname. Select that key in the JSON object "
                    "and report the observation timestamp (ts), if present. Check the audit "
                    "status before relying on the recorded fields."
                ),
                "argv": _HOST_SNAPSHOT,
            },
            {
                "instruction": (
                    "Gather from the host when current evidence is needed. This contacts the "
                    "host and records a new audit."
                ),
                "argv": ["fr", "gather", "host", "{host}"],
            },
            {
                "instruction": "After gathering, read the snapshot again and check the new audit.",
                "argv": _HOST_SNAPSHOT,
            },
        ],
        "references": [_MONITOR_DOCS],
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
                "argv": ["fr", "data", "freshness", "{hosts_file}", "--json"],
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
            },
        ],
        "references": [f"{_REPOSITORY}/README.md#data-freshness"],
    },
    "preview-override": {
        "summary": "Preview setting an override on one host and verify it after deployment.",
        "steps": [
            {
                "instruction": (
                    "Replace {host} with the full hostname and {override_file} with the exact "
                    "local file to deploy. Review the dry run's target, SHA-256, and worker type "
                    "compatibility. Applying the override is a separate invocation that "
                    "requires --confirm."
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
                "instruction": "After deployment, gather fresh host evidence.",
                "argv": ["fr", "gather", "host", "{host}"],
            },
            {
                "instruction": (
                    "Check the refreshed audit and match observed.override_sha256 to the preview. "
                    "Report Puppet application separately based on "
                    "configured_worker_type.application_status."
                ),
                "argv": _HOST_SNAPSHOT,
            },
        ],
        "references": [f"{_REPOSITORY}/README.md#override-management", _MONITOR_DOCS],
    },
}


@click.command()
@click.argument("workflow", required=False, type=click.Choice(tuple(_WORKFLOWS)))
@click.option("--json", "json_output", is_flag=True, help="Emit the versioned workflow catalog.")
def robots(workflow: str | None, *, json_output: bool) -> None:
    """Show Fleetroll workflows for agents and automation."""
    if json_output:
        selected = _WORKFLOWS if workflow is None else {workflow: _WORKFLOWS[workflow]}
        catalog = {
            "schema_version": 1,
            "fleetroll_version": version("fleetroll"),
            "workflows": [{"id": name, **recipe} for name, recipe in selected.items()],
        }
        click.echo(json.dumps(catalog, indent=2))
        return

    if workflow is None:
        for name, recipe in _WORKFLOWS.items():
            click.echo(f"{name:<17} {recipe['summary']}")
        click.echo("\nUse 'fr robots WORKFLOW' for steps or 'fr robots --json' for the catalog.")
        return

    recipe = _WORKFLOWS[workflow]
    click.echo(recipe["summary"])
    for number, step in enumerate(recipe["steps"], start=1):
        click.echo(f"\n{number}. {step['instruction']}")
        click.echo(f"   {shlex.join(step['argv'])}")
    click.echo()
    for reference in recipe["references"]:
        click.echo(reference)
