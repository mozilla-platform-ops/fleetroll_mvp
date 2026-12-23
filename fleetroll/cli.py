"""FleetRoll CLI using Click."""

from __future__ import annotations

import logging
import math
import shlex
import sys
from importlib.metadata import version
from pathlib import Path

import click

from .cli_hierarchy import FleetrollGroup, install_hierarchy
from .cli_types import (
    DataFreshnessArgs,
    HostAuditArgs,
    HostDiagnoseArgs,
    HostHoldArgs,
    HostIdleArgs,
    HostMonitorArgs,
    HostRebootIfIdleArgs,
    HostRunPuppetArgs,
    HostSetOverrideArgs,
    HostSetVaultArgs,
    HostUnsetOverrideArgs,
    MaintainArgs,
    OverrideShowArgs,
    TcFetchArgs,
    VaultShowArgs,
    WebArgs,
)
from .commands import (
    cmd_data_freshness,
    cmd_gh_fetch,
    cmd_host_audit,
    cmd_host_diagnose,
    cmd_host_hold,
    cmd_host_idle,
    cmd_host_monitor,
    cmd_host_reboot_if_idle,
    cmd_host_run_puppet,
    cmd_host_set,
    cmd_host_set_vault,
    cmd_host_unset,
    cmd_maintain,
    cmd_note_add,
    cmd_note_clear,
    cmd_override_show,
    cmd_show_notes,
    cmd_tc_fetch,
    cmd_vault_show,
    cmd_web,
)
from .commands.gather_smart import smart_gather
from .constants import MIN_FRESH_PERCENT
from .exceptions import CommandFailureError, FleetRollError, UserError
from .guide import guide
from .host_shorthand import resolve_gather_shorthand
from .selection import prepare_selection
from .ssh import audit_script_body, remote_windows_audit_script, windows_audit_script_body
from .utils import parse_worker_type, resolve_host_args

# Module logger
logger = logging.getLogger("fleetroll")


def setup_logging(debug: bool = False) -> None:
    """Configure logging for the CLI."""
    level = logging.DEBUG if debug else logging.WARNING
    logger.setLevel(level)
    if any(
        isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stderr
        for h in logger.handlers
    ):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logger.addHandler(handler)


# Common options that apply to all commands
def common_options(_func=None, *, timeout_default: int = 10):
    """Decorator to add common options to all commands.

    Can be used as @common_options or @common_options(timeout_default=600).
    """

    def decorator(func):
        func = click.option(
            "--ssh-option",
            multiple=True,
            help="Extra ssh options, e.g. '--ssh-option \"-J bastion\"' (repeatable).",
        )(func)
        func = click.option(
            "--connect-timeout",
            type=int,
            default=10,
            show_default=True,
            help="SSH connect timeout seconds.",
        )(func)
        func = click.option(
            "--timeout",
            type=int,
            default=timeout_default,
            show_default=True,
            help="Overall ssh command timeout seconds.",
        )(func)
        func = click.option(
            "--audit-log",
            type=click.Path(),
            help="Path to local JSONL audit log (default: ~/.fleetroll/audit.jsonl).",
        )(func)
        func = click.option(
            "--json",
            "json_output",
            is_flag=True,
            help="Emit machine-readable JSON to stdout.",
        )(func)
        return func

    if _func is not None:
        return decorator(_func)
    return decorator


@click.group(cls=FleetrollGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(version=version("fleetroll"), prog_name="fleetroll")
@click.option(
    "--debug",
    "-d",
    is_flag=True,
    help="Enable debug logging to stderr.",
)
@click.pass_context
def cli(ctx: click.Context, debug: bool):
    """Fleetroll: inspect fleet health, manage host configuration, and compare rollouts."""
    ctx.ensure_object(dict)
    ctx.obj["debug"] = debug
    setup_logging(debug=debug)


@cli.command("create-override")
@click.argument("source")
@click.option(
    "--output",
    "-o",
    type=click.Path(path_type=Path, dir_okay=False),
    help="Write to this file; never overwrite.",
)
@click.option(
    "--output-dir",
    type=click.Path(path_type=Path, exists=True, file_okay=False),
    default=".",
    show_default=True,
    help="Directory for the generated filename; ignored with --output.",
)
@click.option(
    "--worker-type",
    help="Set WORKER_TYPE_OVERRIDE and append -wt-<worker-type> to the generated filename.",
)
def create_override(
    source: str, *, output: Path | None, output_dir: Path, worker_type: str | None
) -> None:
    """Create an override from a branch, PR number, or PR URL.

    Requires git and network access to verify the branch, plus gh for PR inputs.
    Output defaults to the current directory. Parent directories must exist.
    """
    from .commands.create_override import create_override as generate

    generate(source, output=output, output_dir=output_dir, worker_type=worker_type)


def gather_filter_options(func):
    """Use the same recorded-data selector on all host collection actions."""
    func = click.option(
        "--filter",
        "filter_query",
        default=None,
        help="Monitor query selecting recorded hosts; without HOST_OR_FILE, use local DB hosts.",
    )(func)
    return click.option(
        "--filter-file",
        type=click.Path(exists=True, dir_okay=False),
        default=None,
        help="Load a monitor query from a saved filter YAML file (exclusive with --filter).",
    )(func)


@cli.command("gather-host")
@click.argument("host", metavar="[HOST_OR_FILE...]", nargs=-1)
@gather_filter_options
@common_options
@click.option(
    "--no-content",
    is_flag=True,
    help="Skip downloading override contents. Report presence, metadata, and SHA-256 when available.",
)
@click.option(
    "--workers",
    type=int,
    default=10,
    show_default=True,
    help="Number of parallel workers for batch mode.",
)
@click.option(
    "--batch-timeout",
    type=int,
    default=600,
    show_default=True,
    help="Overall timeout for batch operations in seconds.",
)
@click.option(
    "--verbose",
    is_flag=True,
    help="Show detailed per-host results in batch mode.",
)
@click.option(
    "--quiet",
    "-q",
    is_flag=True,
    help="Single-line output.",
)
def gather_host(
    host: tuple[str, ...],
    ssh_option: tuple[str, ...],
    connect_timeout: int,
    timeout: int,
    audit_log: str | None,
    json_output: bool,
    no_content: bool,
    workers: int,
    batch_timeout: int,
    verbose: bool,
    quiet: bool,
    filter_query: str | None,
    filter_file: str | None,
):
    """Audit one or more hosts (role + override presence + optionally contents).

    HOST_OR_FILE can be one or more hostnames, user@hostname values, or a file
    containing hosts (one per line for batch mode). A host file cannot be mixed
    with bare hostnames. With --filter or --filter-file, omit hosts to select
    from the local database, or supply hosts to restrict the filter's scope.
    """
    if verbose and quiet:
        raise click.UsageError("--verbose and --quiet are mutually exclusive")

    selection = prepare_selection(
        host, expression=filter_query, path=filter_file, json_output=json_output
    )
    if selection is not None:
        if not selection.hosts:
            return
        hosts, host_file = list(selection.hosts), None
    else:
        hosts, host_file = resolve_host_args(host)
    args = HostAuditArgs(
        host=str(host_file) if host_file else hosts[0],
        ssh_option=list(ssh_option) if ssh_option else None,
        connect_timeout=connect_timeout,
        timeout=timeout,
        audit_log=audit_log,
        json=json_output,
        no_content=no_content,
        workers=workers,
        batch_timeout=batch_timeout,
        verbose=verbose,
        quiet=quiet,
        hosts=hosts,
        host_file=host_file,
    )
    cmd_host_audit(args)


@cli.command("host-monitor")
@click.argument("host", metavar="HOST_OR_FILE")
@click.option(
    "--audit-log",
    type=click.Path(),
    help="Path to local JSONL audit log (default: ~/.fleetroll/audit.jsonl).",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    help="Emit machine-readable JSON to stdout.",
)
@click.option(
    "--once",
    is_flag=True,
    help="Print the latest record and exit (no follow).",
)
@click.option(
    "--sort",
    type=click.Choice(["host", "role", "ovr_bch"], case_sensitive=False),
    help="Sort order for display (default: host, or the last TUI sort).",
)
@click.option(
    "--filter",
    "filter_query",
    default=None,
    help='Filter/sort query (e.g. "pp_last>20h sort:tc_act:desc").',
)
@click.option(
    "--filter-file",
    "filter_file",
    type=click.Path(exists=True),
    default=None,
    help="Load filter query from a named filter YAML file (configs/filters/*.yaml).",
)
@click.option(
    "--hostname-only",
    is_flag=True,
    help="Print one FQDN per line (requires --once).",
)
def host_monitor(
    host: str,
    audit_log: str | None,
    json_output: bool,
    once: bool,
    sort: str | None,
    filter_query: str | None,
    filter_file: str | None,
    hostname_only: bool,
):
    """Monitor the latest audit record for a host (follows the audit log)."""
    import yaml

    if filter_query and filter_file:
        raise click.UsageError("--filter and --filter-file are mutually exclusive")
    if filter_file:
        try:
            data = yaml.safe_load(click.open_file(filter_file).read())
        except Exception as exc:
            raise click.UsageError(f"could not load filter file: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("query"), str):
            raise click.UsageError(f"filter file missing 'query' field: {filter_file}")
        filter_query = data["query"].strip()
    if hostname_only and not once:
        raise click.UsageError("--hostname-only requires --once")
    if hostname_only and json_output:
        raise click.UsageError("--hostname-only and --json are mutually exclusive")
    args = HostMonitorArgs(
        host=host,
        audit_log=audit_log,
        json=json_output,
        once=once,
        sort=sort.lower() if sort is not None else None,
        filter=filter_query,
        hostname_only=hostname_only,
    )
    cmd_host_monitor(args)


@cli.command("fleet-status")
@click.argument("hosts_file", required=False, type=click.Path(exists=True, dir_okay=False))
@click.option("--role", help="Puppet role to select.")
@click.option(
    "--worker-type",
    help="Worker type or provisioner/worker-type (default provisioner: releng-hardware).",
)
@click.option("--json", "json_output", is_flag=True, help="Emit machine-readable JSON.")
@click.option("--verbose", "-v", is_flag=True, help="Show host lists in the report.")
def fleet_status(
    hosts_file: str | None,
    role: str | None,
    worker_type: str | None,
    json_output: bool,
    verbose: bool,
):
    """Summarize recorded override status for a role or worker pool."""
    from .commands.fleet_status import run_fleet_status

    if bool(role) == bool(worker_type):
        raise click.UsageError("Specify exactly one of --role or --worker-type")
    if worker_type:
        try:
            worker_type = "/".join(parse_worker_type(worker_type))
        except ValueError as exc:
            raise click.UsageError(f"--worker-type: {exc}") from exc
    run_fleet_status(
        hosts_file=hosts_file,
        role=role,
        worker_type=worker_type,
        json_output=json_output,
        verbose=verbose,
    )


@cli.command(
    "rollout-report",
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    add_help_option=False,
)
@click.pass_context
def rollout_report(ctx: click.Context):
    """Report master and override health within a host population."""
    from .rollout_report import main

    ctx.exit(main(ctx.args, prog=ctx.command_path))


@cli.command("show-override")
@click.argument("sha_prefix")
@click.option(
    "--audit-log",
    type=click.Path(),
    help="Path to local JSONL audit log (default: ~/.fleetroll/audit.jsonl).",
)
def override_show(sha_prefix: str, audit_log: str | None):
    """Show stored override contents by SHA prefix."""
    args = OverrideShowArgs(
        sha_prefix=sha_prefix,
        audit_log=audit_log,
    )
    cmd_override_show(args)


@cli.command("show-vault")
@click.argument("sha_prefix")
@click.option(
    "--audit-log",
    type=click.Path(),
    help="Path to local JSONL audit log (default: ~/.fleetroll/audit.jsonl).",
)
def vault_show(sha_prefix: str, audit_log: str | None):
    """Show stored vault contents by SHA prefix or humanhash."""
    args = VaultShowArgs(
        sha_prefix=sha_prefix,
        audit_log=audit_log,
    )
    cmd_vault_show(args)


@cli.command("debug-host-script")
@click.option(
    "--no-content",
    is_flag=True,
    help="Do not include override contents in the script output.",
)
@click.option(
    "--wrap",
    is_flag=True,
    help="Wrap output as a 'sh -c' command (ssh-ready); for --windows, outputs encoded PowerShell command.",
)
@click.option(
    "--windows",
    is_flag=True,
    help="Show the Windows PowerShell audit script instead of the Unix shell script.",
)
def debug_host_script(
    no_content: bool,
    wrap: bool,
    windows: bool,
):
    """Print the remote host audit script used by gather host."""
    if windows:
        if wrap:
            print(remote_windows_audit_script())
        else:
            print(windows_audit_script_body())
    else:
        body = audit_script_body(include_content=not no_content)
        if wrap:
            print("sh -c " + shlex.quote(body))
        else:
            print(body)


@cli.command("host-set-override")
@click.argument("host", metavar="[HOST_OR_FILE...]", nargs=-1)
@common_options
@click.option("--role", help="Recorded Puppet role population for percentage deployment.")
@click.option(
    "--target-percent",
    type=click.FloatRange(0, 100),
    help="Target total deployed coverage of --role (0-100, rounded up to whole hosts).",
)
@click.option(
    "--save-plan",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Save a percentage preview to a new JSON file without executing it.",
)
@click.option(
    "--from-plan",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Use a saved percentage population; requires the same --from-file contents.",
)
@click.option(
    "--workers",
    type=int,
    default=10,
    show_default=True,
    help="Number of parallel workers for batch mode.",
)
@click.option(
    "-f",
    "--from-file",
    type=click.Path(exists=True),
    help="Read override contents from a local file.",
)
@click.option(
    "--no-validate",
    is_flag=True,
    hidden=True,
    help="Skip local override syntax validation.",
)
@click.option(
    "--mode",
    default="0644",
    show_default=True,
    help="File mode.",
)
@click.option(
    "--owner",
    default="root",
    show_default=True,
    help="File owner user.",
)
@click.option(
    "--group",
    default="auto",
    show_default=True,
    help="File group. 'auto' uses wheel on macOS, root on Linux.",
)
@click.option(
    "--no-backup",
    is_flag=True,
    help="Do not create a backup of existing override file.",
)
@click.option(
    "--reason",
    help="Optional reason string for audit log.",
)
@click.option(
    "--confirm",
    is_flag=True,
    help="Apply the changes. Without this flag, a summary is printed and the command exits.",
)
@click.option(
    "--ignore-state",
    is_flag=True,
    help="Push to all hosts even if state data shows the correct SHA is already present.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Overwrite existing override even if one already exists on the host.",
)
@click.option(
    "--no-audit",
    is_flag=True,
    help="Skip the automatic gather host run after the override is written.",
)
@click.option(
    "--allow-worker-type-mismatch",
    is_flag=True,
    help="Bypass worker type compatibility checks, including unknown host roles.",
)
def host_set_override(  # noqa: PLR0913 - Click options retain the existing deployment interface
    host: tuple[str, ...],
    ssh_option: tuple[str, ...],
    connect_timeout: int,
    timeout: int,
    audit_log: str | None,
    json_output: bool,
    workers: int,
    from_file: str | None,
    no_validate: bool,
    mode: str,
    owner: str,
    group: str,
    no_backup: bool,
    reason: str | None,
    confirm: bool,
    ignore_state: bool,
    force: bool,
    no_audit: bool,
    allow_worker_type_mismatch: bool,
    role: str | None,
    target_percent: float | None,
    save_plan: Path | None,
    from_plan: Path | None,
):
    """Set the override file on one or more hosts (atomic write).

    HOST_OR_FILE can be one or more hostnames, user@hostname values, or a file
    containing hosts (one per line). Contents must be provided via --from-file.
    """
    from pydantic import ValidationError

    from .commands.monitor.query import Query
    from .percentage_deployment import (
        build_percentage_plan,
        load_percentage_plan,
    )
    from .selection import select_hosts
    from .utils import sha256_hex

    plan = None
    if role is not None or target_percent is not None or from_plan or save_plan:
        if force or ignore_state:
            raise click.UsageError(
                "Percentage deployment does not accept --force or --ignore-state"
            )
        if workers < 1:
            raise click.UsageError("--workers must be at least 1")
        if not from_file:
            raise click.UsageError("Percentage deployment requires --from-file")
        if from_plan and (host or role is not None or target_percent is not None or save_plan):
            raise click.UsageError(
                "--from-plan excludes hosts, --role, --target-percent and --save-plan"
            )
        if save_plan and confirm:
            raise click.UsageError("--save-plan previews only; use --from-plan FILE --confirm")
        try:
            checksum = sha256_hex(Path(from_file).read_bytes())
            if from_plan:
                plan = load_percentage_plan(from_plan)
                if plan.checksum != checksum:
                    raise click.UsageError(
                        "Override contents differ from the saved percentage plan"
                    )
            else:
                if role is None or target_percent is None or not math.isfinite(target_percent):
                    raise click.UsageError("Specify both --role and a finite --target-percent")
                plan = build_percentage_plan(
                    select_hosts(host, query=Query()),
                    role=role,
                    percent=target_percent,
                    checksum=checksum,
                )
        except (OSError, ValidationError) as exc:
            raise click.UsageError(f"Cannot prepare percentage deployment: {exc}") from exc
        hosts, host_file = plan.additions, None
    else:
        hosts, host_file = resolve_host_args(host)
    args = HostSetOverrideArgs(
        hosts=hosts,
        host_file=host_file,
        ssh_option=list(ssh_option) if ssh_option else None,
        connect_timeout=connect_timeout,
        timeout=timeout,
        audit_log=audit_log,
        json=json_output,
        workers=workers,
        from_file=from_file,
        validate=(not no_validate),
        mode=mode,
        owner=owner,
        group=group,
        no_backup=no_backup,
        reason=reason,
        confirm=confirm,
        ignore_state=ignore_state,
        force=force,
        no_audit=no_audit,
        allow_worker_type_mismatch=allow_worker_type_mismatch,
        percentage_plan=plan,
        percentage_save_plan=save_plan,
    )
    cmd_host_set(args)


@cli.command("host-set-vault")
@click.argument("host", metavar="HOST_OR_FILE...", nargs=-1, required=True)
@common_options
@click.option(
    "--workers",
    type=int,
    default=10,
    show_default=True,
    help="Number of parallel workers for batch mode.",
)
@click.option(
    "-f",
    "--from-file",
    type=click.Path(exists=True),
    help="Read vault contents from a local file.",
)
@click.option(
    "--no-validate",
    is_flag=True,
    hidden=True,
    help="Skip local YAML syntax validation.",
)
@click.option(
    "--mode",
    default="0640",
    show_default=True,
    help="File mode.",
)
@click.option(
    "--owner",
    default="root",
    show_default=True,
    help="File owner user.",
)
@click.option(
    "--group",
    default="auto",
    show_default=True,
    help="File group. 'auto' uses wheel on macOS, root on Linux.",
)
@click.option(
    "--no-backup",
    is_flag=True,
    help="Do not create a backup of existing vault file.",
)
@click.option(
    "--reason",
    help="Optional reason string for audit log.",
)
@click.option(
    "--confirm",
    is_flag=True,
    help="Apply the changes. Without this flag, a summary is printed and the command exits.",
)
@click.option(
    "--ignore-state",
    is_flag=True,
    help="Push to all hosts even if state data shows the correct SHA is already present.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Overwrite existing vault even if one already exists on the host.",
)
@click.option(
    "--no-audit",
    is_flag=True,
    help="Skip the automatic gather host run after the vault is written.",
)
def host_set_vault(
    host: tuple[str, ...],
    ssh_option: tuple[str, ...],
    connect_timeout: int,
    timeout: int,
    audit_log: str | None,
    json_output: bool,
    workers: int,
    from_file: str | None,
    no_validate: bool,
    mode: str,
    owner: str,
    group: str,
    no_backup: bool,
    reason: str | None,
    confirm: bool,
    ignore_state: bool,
    force: bool,
    no_audit: bool,
):
    """Set the vault.yaml file on one or more hosts (atomic write).

    HOST_OR_FILE can be one or more hostnames, user@hostname values, or a file
    containing hosts (one per line).
    """
    hosts, host_file = resolve_host_args(host)
    args = HostSetVaultArgs(
        hosts=hosts,
        host_file=host_file,
        ssh_option=list(ssh_option) if ssh_option else None,
        connect_timeout=connect_timeout,
        timeout=timeout,
        audit_log=audit_log,
        json=json_output,
        workers=workers,
        from_file=from_file,
        validate=(not no_validate),
        mode=mode,
        owner=owner,
        group=group,
        no_backup=no_backup,
        reason=reason,
        confirm=confirm,
        ignore_state=ignore_state,
        force=force,
        no_audit=no_audit,
    )
    cmd_host_set_vault(args)


@cli.command("host-unset-override")
@click.argument("host", metavar="[HOST_OR_FILE...]", nargs=-1)
@common_options
@gather_filter_options
@click.option(
    "--save-plan",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Save the population preview and exact checksums to a new JSON file (no overwrites).",
)
@click.option(
    "--from-plan",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Use a saved population plan without reselecting; add --confirm to execute.",
)
@click.option(
    "--workers",
    type=int,
    default=10,
    show_default=True,
    help="Number of parallel workers for batch mode.",
)
@click.option(
    "--no-backup",
    is_flag=True,
    help="Do not create a backup before removing.",
)
@click.option(
    "--reason",
    help="Optional reason string for audit log.",
)
@click.option(
    "--confirm",
    is_flag=True,
    help="Apply the changes. Without this flag, a summary is printed and the command exits.",
)
@click.option(
    "--no-audit",
    is_flag=True,
    help="Skip the automatic gather host run after the override is removed.",
)
def host_unset_override(
    host: tuple[str, ...],
    ssh_option: tuple[str, ...],
    connect_timeout: int,
    timeout: int,
    audit_log: str | None,
    json_output: bool,
    workers: int,
    no_backup: bool,
    reason: str | None,
    confirm: bool,
    no_audit: bool,
    filter_query: str | None,
    filter_file: str | None,
    save_plan: Path | None,
    from_plan: Path | None,
):
    """Remove the override file from one or more hosts.

    HOST_OR_FILE can be one or more hostnames, user@hostname values, or a file
    containing hosts (one per line).
    """
    from .override_removal import build_removal_plan, load_removal_plan, save_removal_plan
    from .selection import load_filter, select_hosts

    if from_plan and (host or filter_query is not None or filter_file is not None or save_plan):
        raise click.UsageError("--from-plan cannot be combined with hosts, filters, or --save-plan")
    if save_plan and confirm:
        raise click.UsageError("--save-plan previews only; execute with --from-plan FILE --confirm")
    if workers < 1:
        raise click.UsageError("--workers must be at least 1")
    plan = None
    if from_plan:
        plan = load_removal_plan(from_plan)
    else:
        query = load_filter(expression=filter_query, path=filter_file)
        if query is not None:
            plan = build_removal_plan(select_hosts(host, query=query), query=query)
        elif save_plan:
            raise click.UsageError("--save-plan requires --filter or --filter-file")
    if plan is not None:
        hosts, host_file = [target.host for target in plan.targets], None
        if save_plan:
            save_removal_plan(plan, path=save_plan)
    else:
        hosts, host_file = resolve_host_args(host)
    args = HostUnsetOverrideArgs(
        hosts=hosts,
        host_file=host_file,
        ssh_option=list(ssh_option) if ssh_option else None,
        connect_timeout=connect_timeout,
        timeout=timeout,
        audit_log=audit_log,
        json=json_output,
        workers=workers,
        no_backup=no_backup,
        reason=reason,
        confirm=confirm,
        no_audit=no_audit,
        removal_plan=plan,
    )
    cmd_host_unset(args)


@cli.command("host-run-puppet")
@click.argument("host", metavar="HOST_OR_FILE...", nargs=-1, required=True)
@common_options(timeout_default=600)
@click.option(
    "--only-if-idle",
    is_flag=True,
    help="Run only on Linux hosts whose live worker and Puppet checks show they are idle.",
)
@click.option(
    "--workers",
    type=int,
    default=10,
    show_default=True,
    help="Number of parallel workers for batch mode.",
)
@click.option(
    "--reason",
    help="Optional reason string for audit log.",
)
@click.option(
    "--confirm",
    is_flag=True,
    help="Apply the changes. Without this flag, a summary is printed and the command exits.",
)
@click.option(
    "--no-audit",
    is_flag=True,
    help="Skip the automatic gather host run after puppet completes.",
)
@click.option(
    "--quiet",
    "-q",
    is_flag=True,
    help="Suppress per-host puppet output; show progress bar + summary only. Implied by --json.",
)
def host_run_puppet(
    host: tuple[str, ...],
    ssh_option: tuple[str, ...],
    connect_timeout: int,
    timeout: int,
    audit_log: str | None,
    json_output: bool,
    workers: int,
    reason: str | None,
    confirm: bool,
    no_audit: bool,
    quiet: bool,
    only_if_idle: bool,
):
    """SSH to one or more hosts and run sudo run-puppet.sh, then refresh audit data.

    HOST_OR_FILE can be one or more hostnames, user@hostname values, or a file
    containing hosts (one per line).
    """
    hosts, host_file = resolve_host_args(host)
    args = HostRunPuppetArgs(
        hosts=hosts,
        host_file=host_file,
        ssh_option=list(ssh_option) if ssh_option else None,
        connect_timeout=connect_timeout,
        timeout=timeout,
        audit_log=audit_log,
        json=json_output,
        workers=workers,
        reason=reason,
        confirm=confirm,
        no_audit=no_audit,
        quiet=quiet,
        only_if_idle=only_if_idle,
    )
    cmd_host_run_puppet(args)


@cli.command("host-diagnose")
@click.argument("host", metavar="HOST")
@click.option("--json", "json_output", is_flag=True, help="Emit versioned diagnostic JSON.")
@click.option("--timeout", type=click.IntRange(min=1), default=30, show_default=True)
@click.option("--connect-timeout", type=click.IntRange(min=1), default=10, show_default=True)
@click.option("--ssh-option", multiple=True, help="Extra ssh option (repeatable).")
def host_diagnose(
    host: str,
    json_output: bool,
    timeout: int,
    connect_timeout: int,
    ssh_option: tuple[str, ...],
) -> None:
    """Diagnose one Linux host using live gwhc without changing the host.

    Completed healthy or unhealthy diagnoses exit 0. Failed or unsupported
    checks exit 1. Diagnosis v2 supports gwhc v1 zombie evidence; legacy stays unknown.
    """
    cmd_host_diagnose(
        HostDiagnoseArgs(
            host=host,
            json=json_output,
            timeout=timeout,
            connect_timeout=connect_timeout,
            ssh_option=list(ssh_option) or None,
        )
    )


@cli.command("host-idle")
@click.argument("host", metavar="HOST")
@click.option("--json", "json_output", is_flag=True, help="Emit machine-readable JSON.")
@click.option("--timeout", type=click.IntRange(min=1), default=30, show_default=True)
@click.option("--connect-timeout", type=click.IntRange(min=1), default=10, show_default=True)
@click.option("--ssh-option", multiple=True, help="Extra ssh option (repeatable).")
def host_idle(
    host: str,
    json_output: bool,
    timeout: int,
    connect_timeout: int,
    ssh_option: tuple[str, ...],
) -> None:
    """Check one Linux host's live worker state and Puppet activity.

    A snapshot only: this does not reserve the worker or start Puppet.
    Known idle and working results exit 0; unknown or failed checks exit 1.
    """
    cmd_host_idle(
        HostIdleArgs(
            host=host,
            json=json_output,
            timeout=timeout,
            connect_timeout=connect_timeout,
            ssh_option=list(ssh_option) or None,
        )
    )


@cli.command("host-reboot-if-idle")
@click.argument("host", metavar="HOST")
@common_options(timeout_default=30)
@click.option(
    "--confirm",
    is_flag=True,
    help="Run the live gwhc check and request reboot when it reports IDLE.",
)
def host_reboot_if_idle(
    host: str,
    ssh_option: tuple[str, ...],
    connect_timeout: int,
    timeout: int,
    audit_log: str | None,
    json_output: bool,
    confirm: bool,
) -> None:
    """Request reboot for one Linux host only when live gwhc reports IDLE.

    This best-effort operator command does not quarantine or recheck the worker.
    """
    args = HostRebootIfIdleArgs(
        host=host,
        ssh_option=list(ssh_option) if ssh_option else None,
        connect_timeout=connect_timeout,
        timeout=timeout,
        audit_log=audit_log,
        json=json_output,
        confirm=confirm,
    )
    cmd_host_reboot_if_idle(args)


@cli.command("gather-tc")
@click.argument("host", metavar="[HOST_OR_FILE]", required=False)
@gather_filter_options
@click.option(
    "--verbose",
    "-v",
    count=True,
    help="Show verbose output (use -vv for very verbose, includes raw API responses)",
)
@click.option(
    "--quiet",
    "-q",
    is_flag=True,
    help="Single-line output.",
)
@click.option(
    "--use-historical-identity",
    is_flag=True,
    help="Query the exact retained historical identity; does not authorize recovery.",
)
def gather_tc(
    host: str | None,
    verbose: int,
    quiet: bool,
    use_historical_identity: bool,
    filter_query: str | None,
    filter_file: str | None,
):
    """Fetch TaskCluster worker data for hosts.

    With --filter or --filter-file, omit HOST_OR_FILE to select from recorded
    database hosts, or supply it to restrict the filter's scope.
    """
    if verbose and quiet:
        raise click.UsageError("--verbose and --quiet are mutually exclusive")

    selection = prepare_selection(
        (host,) if host else (), expression=filter_query, path=filter_file
    )
    if selection is not None and not selection.hosts:
        return
    if selection is not None:
        host = selection.hosts[0]
    if host is None:
        raise click.UsageError("Specify HOST_OR_FILE, --filter, or --filter-file")
    args = TcFetchArgs(
        host=host,
        verbose=verbose,
        quiet=quiet,
        use_historical_identity=use_historical_identity,
        hosts=list(selection.hosts) if selection else None,
    )
    cmd_tc_fetch(args)


@cli.command("gather-gh")
@click.option(
    "--override-delay",
    is_flag=True,
    help="Fetch regardless of throttle interval.",
)
@click.option(
    "--quiet",
    "-q",
    is_flag=True,
    help="Single-line output.",
)
def gather_gh(override_delay: bool, quiet: bool):
    """Fetch GitHub branch refs for puppet repos."""
    cmd_gh_fetch(override_delay=override_delay, quiet=quiet)


@cli.command("gather")
@click.argument("host", metavar="[HOST_OR_FILE]", required=False)
@gather_filter_options
@common_options
@click.option(
    "--workers",
    type=int,
    default=10,
    show_default=True,
    help="Number of parallel workers for gather host batch mode.",
)
@click.option(
    "--batch-timeout",
    type=int,
    default=600,
    show_default=True,
    help="Overall timeout for gather host batch operations in seconds.",
)
@click.option(
    "--verbose",
    "-v",
    count=True,
    help="Verbose output (use -vv for very verbose in gather tc).",
)
@click.option(
    "--quiet",
    "-q",
    is_flag=True,
    help="Single-line output for all sub-commands.",
)
@click.option(
    "--skip-host",
    is_flag=True,
    help="Skip gather host (SSH host introspection).",
)
@click.option(
    "--skip-tc",
    is_flag=True,
    help="Skip gather tc (TaskCluster worker data).",
)
@click.option(
    "--skip-gh",
    is_flag=True,
    help="Skip gather gh (GitHub branch refs).",
)
def gather(
    host: str | None,
    ssh_option: tuple[str, ...],
    connect_timeout: int,
    timeout: int,
    audit_log: str | None,
    json_output: bool,
    workers: int,
    batch_timeout: int,
    verbose: int,
    quiet: bool,
    skip_host: bool,
    skip_tc: bool,
    skip_gh: bool,
    filter_query: str | None,
    filter_file: str | None,
):
    """Run gather host, gather tc, and gather gh in sequence.

    HOST_OR_FILE can be a hostname, user@hostname, or a file containing hosts
    (one per line). Passed to gather host and gather tc; gather gh does not
    use it. With --filter or --filter-file, omit HOST_OR_FILE to select from
    recorded database hosts. Selects once for both host and TC collection.
    Empty selections succeed without running any collection steps.

    Use --skip-host / --skip-tc / --skip-gh to omit individual steps.
    """
    if host is not None:
        host = resolve_gather_shorthand(host)
    selection = prepare_selection(
        (host,) if host else (), expression=filter_query, path=filter_file, json_output=json_output
    )
    if selection is not None:
        if not selection.hosts:
            return
        host = selection.hosts[0]
    if host is None:
        raise click.UsageError("Specify HOST_OR_FILE, --filter, or --filter-file")
    if not skip_host:
        host_args = HostAuditArgs(
            host=host,
            ssh_option=list(ssh_option) if ssh_option else None,
            connect_timeout=connect_timeout,
            timeout=timeout,
            audit_log=audit_log,
            json=json_output,
            no_content=False,
            workers=workers,
            batch_timeout=batch_timeout,
            verbose=verbose >= 1,
            quiet=quiet,
            hosts=list(selection.hosts) if selection else None,
        )
        cmd_host_audit(host_args)

    if not skip_tc:
        tc_args = TcFetchArgs(
            host=host,
            verbose=verbose,
            quiet=quiet,
            hosts=list(selection.hosts) if selection else None,
        )
        cmd_tc_fetch(tc_args)

    if not skip_gh:
        cmd_gh_fetch(override_delay=False, quiet=quiet)


@cli.command("maintain")
@click.option(
    "--audit-log",
    type=click.Path(),
    help="Path to FleetRoll directory (default: ~/.fleetroll/).",
)
@click.option(
    "--confirm",
    is_flag=True,
    help="Actually apply changes (without this, shows dry-run).",
)
@click.option(
    "--force",
    is_flag=True,
    help="Rotate logs regardless of size threshold.",
)
def maintain(audit_log: str | None, confirm: bool, force: bool):
    """Maintain FleetRoll data files to prevent unbounded growth.

    Rotates audit log file and compacts SQLite database.
    Archives current logs with timestamp suffix and starts fresh.
    Does NOT backfill - new logs start empty on next write.
    Only rotates files >= 100 MB threshold (unless --force is used).
    """
    args = MaintainArgs(audit_log=audit_log, confirm=confirm, force=force)
    try:
        cmd_maintain(args)
    except (FleetRollError, UserError) as e:
        click.echo(f"ERROR: {e}", err=True)
        sys.exit(1)


@cli.command("data-freshness")
@click.argument("hosts_file", metavar="HOSTS_FILE", required=False)
@click.option(
    "--all",
    "-a",
    "all_hosts",
    is_flag=True,
    help="Check all hosts ever seen in the database (mutually exclusive with HOSTS_FILE).",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    help="Emit machine-readable JSON to stdout.",
)
@click.option(
    "--require-fresh",
    is_flag=True,
    help="Exit 1 when either source does not meet the freshness policy.",
)
@click.option(
    "--stale-threshold",
    type=int,
    default=None,
    help=f"Override stale threshold in seconds (default: {3600}).",
)
@click.option(
    "--min-fresh-pct",
    type=int,
    default=MIN_FRESH_PERCENT,
    show_default=True,
    help="Minimum percentage of hosts that must have fresh data from each source.",
)
def data_freshness(
    hosts_file: str | None,
    all_hosts: bool,
    json_output: bool,
    require_fresh: bool,
    stale_threshold: int | None,
    min_fresh_pct: int,
):
    """Report host and Taskcluster data freshness status.

    Reports host audit and Taskcluster observation freshness independently.
    A successful report exits 0 regardless of freshness; --require-fresh turns
    the combined freshness policy into an assertion suitable for automation.

    Specify either HOSTS_FILE (a list of expected hosts) or --all (every host
    in the database). Exactly one is required.
    """
    if hosts_file and all_hosts:
        raise click.UsageError("HOSTS_FILE and --all are mutually exclusive.")
    if not hosts_file and not all_hosts:
        raise click.UsageError("Specify either HOSTS_FILE or --all.")
    args = DataFreshnessArgs(
        hosts_file=hosts_file,
        all_hosts=all_hosts,
        stale_threshold=stale_threshold,
        min_fresh_pct=min_fresh_pct,
        json=json_output,
        require_fresh=require_fresh,
    )
    cmd_data_freshness(args)


@cli.command("note-add")
@click.argument("hostname")
@click.argument("note_text")
@click.option(
    "--notes-file",
    type=click.Path(),
    help="Path to notes JSONL file (default: data/notes.jsonl).",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    help="Emit machine-readable JSON to stdout.",
)
def note_add(hostname: str, note_text: str, notes_file: str | None, json_output: bool):
    """Add a note for a host."""
    cmd_note_add(hostname, note_text, notes_file=notes_file, json_output=json_output)


@cli.command("note-clear")
@click.argument("hostname")
@click.option(
    "--reason",
    help="Optional reason for clearing notes.",
)
@click.option(
    "--notes-file",
    type=click.Path(),
    help="Path to notes JSONL file (default: data/notes.jsonl).",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    help="Emit machine-readable JSON to stdout.",
)
def note_clear(hostname: str, reason: str | None, notes_file: str | None, json_output: bool):
    """Clear notes for a host (appends a tombstone record)."""
    cmd_note_clear(hostname, reason=reason, notes_file=notes_file, json_output=json_output)


@cli.command("show-notes")
@click.argument("hostname")
@click.option(
    "--limit",
    type=int,
    default=None,
    help="Maximum number of notes to show (most recent).",
)
@click.option(
    "--notes-file",
    type=click.Path(),
    help="Path to notes JSONL file (default: data/notes.jsonl).",
)
@click.option(
    "--json",
    "json_output",
    is_flag=True,
    help="Emit machine-readable JSON to stdout.",
)
@click.option(
    "--include-cleared",
    "-i",
    is_flag=True,
    help="Show all records including clear tombstones.",
)
def show_notes(
    hostname: str,
    limit: int | None,
    notes_file: str | None,
    json_output: bool,
    include_cleared: bool,
):
    """Show notes for a host."""
    cmd_show_notes(
        hostname,
        limit=limit,
        notes_file=notes_file,
        json_output=json_output,
        include_cleared=include_cleared,
    )


@cli.command("web")
@click.option("--host", default="127.0.0.1", show_default=True, help="Bind address.")
@click.option("--port", default=23847, show_default=True, help="TCP port.")
@click.option("--dev", is_flag=True, help="Enable CORS for Vite dev server.")
def web(host: str, port: int, dev: bool) -> None:
    """Start the fleetroll web interface."""
    args = WebArgs(host=host, port=port, dev=dev)
    cmd_web(host=args.host, port=args.port, dev=args.dev)


@click.group("hold")
def host_hold() -> None:
    """Show, set, or clear one Linux host's operator hold."""


def _hold_action(operation: str) -> click.Command:
    """Build hold actions with shared transport options and explicit write confirmation."""

    @click.command(
        name=operation, help=f"{operation.capitalize()} operator hold on one Linux host."
    )
    @click.argument("host", metavar="HOST")
    @common_options(timeout_default=30)
    def command(
        host: str,
        ssh_option: tuple[str, ...],
        connect_timeout: int,
        timeout: int,
        audit_log: str | None,
        json_output: bool,
        confirm: bool = False,
        reason: str | None = None,
    ) -> None:
        cmd_host_hold(
            HostHoldArgs(
                host=host,
                operation=operation,
                ssh_option=list(ssh_option) or None,
                connect_timeout=connect_timeout,
                timeout=timeout,
                audit_log=audit_log,
                json=json_output,
                confirm=confirm,
                reason=reason,
            )
        )

    if operation != "show":
        command = click.option(
            "--confirm", is_flag=True, help="Apply the change; otherwise preview without SSH."
        )(command)
        command = click.option("--reason", help="Optional reason recorded in the audit log.")(
            command
        )
    return command


for _operation in ("show", "set", "clear"):
    host_hold.add_command(_hold_action(_operation))


@click.command(
    "compare-pools",
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    add_help_option=False,
)
@click.pass_context
def rollout_compare(ctx: click.Context):
    """Compare matching workloads between candidate and baseline worker pools."""
    from .rollout_compare import main

    ctx.exit(main(ctx.args, prog=ctx.command_path))


_groups = install_hierarchy(cli)
_groups["gather"].add_command(smart_gather)
cli.add_command(guide)
_groups["host"].add_command(host_hold)
_groups["rollout"].add_command(rollout_compare)
_groups["rollout"].add_command(
    click.Command(
        "compare",
        callback=rollout_compare.callback,
        context_settings=rollout_compare.context_settings,
        add_help_option=False,
        hidden=True,
    )
)


def main():
    """Main entry point for the CLI."""
    try:
        cli()
    except CommandFailureError as e:
        # Command already printed its error message, just exit
        sys.exit(e.rc)
    except UserError as e:
        click.echo(f"ERROR: {e}", err=True)
        sys.exit(e.rc)
    except FleetRollError as e:
        click.echo(f"ERROR: {e}", err=True)
        sys.exit(2)
    except KeyboardInterrupt:
        click.echo("ERROR: Interrupted", err=True)
        sys.exit(130)
