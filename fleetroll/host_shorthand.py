"""Resolve supported host shorthand against the checked-in inventories."""

from __future__ import annotations

import re
from pathlib import Path

import click

from .utils import is_host_file, parse_host_list


def resolve_gather_shorthand(host: str) -> str:
    """Resolve an ms slot only when it identifies one inventoried host."""
    match = re.fullmatch(r"ms-?([0-9]+)", host, re.IGNORECASE)
    if not match or is_host_file(host):
        return host

    root = Path(__file__).resolve().parents[1] / "configs" / "host-lists"
    hosts = [
        item
        for platform in ("linux", "mac", "windows")
        for item in parse_host_list(root / platform / "all.list")
    ]
    # An exact inventory hostname always wins over shorthand interpretation.
    if any(item.casefold() == host.casefold() for item in hosts):
        return host
    slot = int(match.group(1))
    matches = {}
    for item in hosts:
        short = item.split(".", 1)[0]
        candidate = re.search(r"(?:^|-)ms-?([0-9]+)$", short, re.IGNORECASE)
        if candidate and int(candidate.group(1)) == slot:
            matches.setdefault(item.casefold(), item)
    found = sorted(matches.values(), key=str.casefold)
    if not found:
        raise click.UsageError(f"No inventory host matches {host!r}")
    if len(found) > 1:
        raise click.UsageError(f"Ambiguous host shorthand {host!r}: " + ", ".join(found))
    click.echo(f"Resolved {host} to {found[0]}", err=True)
    return found[0]
