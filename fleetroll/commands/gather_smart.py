"""Inventory and preview interface for smart gather."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import click

from ..smart_gather import Priority, SchedulePolicy, ScheduleStore, load_inventories, schedule_host

PLATFORMS = frozenset({"linux", "mac", "windows"})


def parse_platforms(value: str) -> set[str]:
    platforms = {part.strip().lower() for part in value.split(",") if part.strip()}
    if platforms - PLATFORMS:
        raise click.BadParameter("platforms must be linux, mac, or windows")
    return platforms


@click.command("smart")
@click.option("--focus", default="linux", show_default=True, help="Frequently checked platforms.")
@click.option(
    "--infrequent",
    default=None,
    help="Infrequently checked platforms (default: mac,windows, excluding focused platforms).",
)
@click.option(
    "--inventory", multiple=True, metavar="PLATFORM=FILE", help="Override a platform inventory."
)
@click.option(
    "--infrequent-every",
    default="1d",
    show_default=True,
    help="Days between successful infrequent scans.",
)
@click.option("--preview", is_flag=True, help="Show host scheduling decisions without collecting.")
def smart_gather(
    focus: str,
    infrequent: str | None,
    inventory: tuple[str, ...],
    infrequent_every: str,
    preview: bool,
) -> None:
    """Watch platform inventories using adaptive collection schedules."""
    focused = parse_platforms(focus)
    background = (
        parse_platforms(infrequent) if infrequent is not None else {"mac", "windows"} - focused
    )
    if focused & background:
        raise click.UsageError("A platform cannot be both focused and infrequent")
    selected = focused | background
    if not selected:
        raise click.UsageError("Select at least one platform")
    root = Path(__file__).resolve().parents[2] / "configs" / "host-lists"
    paths = {platform: root / platform / "all.list" for platform in sorted(selected)}
    for item in inventory:
        platform, separator, filename = item.partition("=")
        if not separator or platform not in selected or not filename:
            raise click.UsageError("--inventory must be SELECTED_PLATFORM=FILE")
        paths[platform] = Path(filename).expanduser()
    inventories = load_inventories(paths)
    days = infrequent_every.removesuffix("d")
    if not days.isdecimal() or int(days) < 1:
        raise click.BadParameter(
            "use a positive number of days, such as 3d", param_hint="--infrequent-every"
        )
    policy = SchedulePolicy(infrequent_interval=timedelta(days=int(days)))
    if not preview:
        from ..smart_gather_runtime import run_watcher

        try:
            run_watcher(
                inventories,
                focused,
                policy,
                paths,
                interactive=sys.stdin.isatty() and sys.stdout.isatty(),
            )
        except RuntimeError as exc:
            raise click.ClickException(str(exc)) from exc
        return
    store = ScheduleStore(Path.home() / ".fleetroll" / "smart-gather.db", read_only=True)
    now = datetime.now(UTC)
    try:
        for platform, hosts in inventories.items():
            priority = Priority.FOCUS if platform in focused else Priority.INFREQUENT
            click.echo(f"{platform}: {paths[platform]} ({len(hosts)} hosts; {priority.value})")
            source = schedule_host(store.get_source(platform, "tc", priority), now, policy)
            click.echo(f"  tc next={source.due_at.isoformat()} reason={source.reason}")
            for host in hosts:
                decision = schedule_host(store.get(host, priority), now, policy)
                click.echo(f"  {host} next={decision.due_at.isoformat()} reason={decision.reason}")
        source = schedule_host(store.get_source("all", "github", Priority.FOCUS), now, policy)
        click.echo(f"github: next={source.due_at.isoformat()} reason={source.reason}")
    finally:
        store.close()
