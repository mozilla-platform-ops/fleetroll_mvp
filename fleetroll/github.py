"""GitHub API integration for fetching branch refs."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import requests
import yaml

from .commands.monitor.cache import parse_override_file
from .config import load_config
from .constants import (
    AUDIT_DIR_NAME,
    DEFAULT_GITHUB_REPO,
    OVERRIDES_DIR_NAME,
)
from .utils import utc_now_iso

logger = logging.getLogger(__name__)

GITHUB_FETCH_INTERVAL_S = 3600  # 1 hour


@dataclass(frozen=True)
class GithubFetchResult:
    """Outcome of a GitHub refresh, including partial failures."""

    skipped: bool
    branches_requested: int = 0
    branches_found: int = 0
    pools_found: int = 0
    errors: tuple[str, ...] = ()
    unknown_scope: int = 0
    unknown_overrides: int | None = None
    missing_artifacts: int | None = None


def _github_headers(token: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "fleetroll",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def parse_github_repo_url(url: str) -> tuple[str, str] | None:
    """Parse GitHub URL to extract owner and repo name.

    Args:
        url: GitHub URL (e.g., 'https://github.com/aerickson/ronin_puppet.git')

    Returns:
        Tuple of (owner, repo) or None if URL is not a GitHub URL
    """
    # Match both https and git@github.com URLs
    # Examples:
    # - https://github.com/aerickson/ronin_puppet.git
    # - git@github.com:aerickson/ronin_puppet.git
    # - https://github.com/aerickson/ronin_puppet
    match = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", url)
    if not match:
        return None

    owner = match.group(1)
    repo = match.group(2)
    return (owner, repo)


def collect_repo_branches(
    overrides_dir: Path, *, override_shas: set[str] | None = None
) -> dict[tuple[str, str], set[str]]:
    """Scan override files to discover unique (owner, repo) -> branches mapping.

    Args:
        overrides_dir: Path to overrides directory

    Returns:
        Dictionary mapping (owner, repo) to set of branch names.
        Always includes ('mozilla-platform-ops', 'ronin_puppet') -> {'master'}.
    """
    repo_branches: dict[tuple[str, str], set[str]] = {}

    # Always include default repo/branch
    default_owner, default_repo = DEFAULT_GITHUB_REPO.split("/")
    repo_branches[(default_owner, default_repo)] = {"master"}

    if not overrides_dir.exists():
        logger.debug("Overrides directory does not exist: %s", overrides_dir)
        return repo_branches

    try:
        for item in overrides_dir.iterdir():
            if not item.is_file():
                continue

            if override_shas is not None:
                candidates = [sha for sha in override_shas if sha.startswith(item.name)]
                if not candidates:
                    continue
                try:
                    if hashlib.sha256(item.read_bytes()).hexdigest() not in candidates:
                        continue
                except OSError:
                    continue

            override_info = parse_override_file(item)
            if not override_info:
                continue

            owner = override_info.get("user")
            repo = override_info.get("repo")
            branch = override_info.get("branch")
            if not owner or not repo or not branch:
                continue

            repo_key = (owner, repo)
            if repo_key not in repo_branches:
                repo_branches[repo_key] = set()
            repo_branches[repo_key].add(branch)

    except OSError:
        logger.exception("Error scanning overrides directory")

    return repo_branches


def observed_override_shas(conn: sqlite3.Connection, hosts: list[str]) -> tuple[set[str], int]:
    """Return known override hashes and count hosts with uncertain current evidence."""
    from .configuration_evidence import usable_component
    from .db import get_latest_host_observations

    hashes: set[str] = set()
    unknown = 0
    for start in range(0, len(hosts), 400):
        latest, latest_ok = get_latest_host_observations(conn, hosts[start : start + 400])
        for host in hosts[start : start + 400]:
            record = latest.get(host) or latest_ok.get(host) or {}
            observed = record.get("observed") or {}
            evidence = observed.get("configuration_evidence") or {}
            component = (evidence.get("components") or {}).get("override") or {}
            current = record.get("ok") is True and usable_component(component)
            if not current:
                unknown += 1
                component = (evidence.get("retained_components") or {}).get("override") or {}
                if not usable_component(component):
                    previous = (latest_ok.get(host) or {}).get("observed") or {}
                    previous_evidence = previous.get("configuration_evidence") or {}
                    component = (previous_evidence.get("components") or {}).get("override") or {}
                    if not usable_component(component):
                        component = (previous_evidence.get("retained_components") or {}).get(
                            "override"
                        ) or {}
            if usable_component(component) and component.get("status") == "present":
                sha = component.get("sha256")
                if isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{64}", sha):
                    hashes.add(sha)
                elif current:
                    unknown += 1
    return hashes, unknown


def missing_override_artifacts(overrides_dir: Path, hashes: set[str]) -> int:
    """Count known hashes whose cached content cannot be verified."""
    found: set[str] = set()
    with contextlib.suppress(OSError):
        for item in overrides_dir.iterdir():
            if item.is_file() and any(sha.startswith(item.name) for sha in hashes):
                with contextlib.suppress(OSError):
                    found.add(hashlib.sha256(item.read_bytes()).hexdigest())
    return len(hashes - found)


def fetch_branch_shas(
    owner: str, repo: str, *, github_token: str | None = None
) -> list[dict[str, str]]:
    """Fetch branch refs from GitHub API.

    Args:
        owner: GitHub repository owner
        repo: GitHub repository name
        github_token: Optional GitHub API token for authenticated requests

    Returns:
        List of dicts with 'ref' and 'sha' keys, or [] on error
    """
    url = f"https://api.github.com/repos/{owner}/{repo}/git/refs/heads"
    headers = _github_headers(github_token)

    try:
        response = requests.get(url, headers=headers, timeout=10)
        response.raise_for_status()

        refs = response.json()
        results = []

        for ref_data in refs:
            ref_full = ref_data.get("ref", "")
            sha = ref_data.get("object", {}).get("sha")

            # Extract branch name from refs/heads/branch-name
            if ref_full.startswith("refs/heads/") and sha:
                branch = ref_full[len("refs/heads/") :]
                results.append({"ref": branch, "sha": sha})

        return results

    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status == 404:
            logger.warning("Repo not found: %s/%s (skipping)", owner, repo)
        elif status == 403:
            logger.warning("Access denied to %s/%s (403) — private repo or rate limit", owner, repo)
        else:
            logger.exception("Failed to fetch branches for %s/%s", owner, repo)
        return []
    except requests.RequestException:
        logger.exception("Failed to fetch branches for %s/%s", owner, repo)
        return []


WINDOWS_POOLS_YML_PATH = "provisioners/windows/MDC1Windows/pools.yml"
WINDOWS_POOLS_REPO_OWNER = "mozilla-platform-ops"
WINDOWS_POOLS_REPO = "worker-images"


def fetch_windows_pool_hashes(*, github_token: str | None = None) -> dict[str, str]:
    """Fetch Windows pool hash mappings from pools.yml in worker-images repo.

    Args:
        github_token: Optional GitHub API token for authenticated requests

    Returns:
        Dict mapping pool_name -> hash string, or {} on error
    """
    url = (
        f"https://api.github.com/repos/{WINDOWS_POOLS_REPO_OWNER}"
        f"/{WINDOWS_POOLS_REPO}/contents/{WINDOWS_POOLS_YML_PATH}"
    )
    headers = _github_headers(github_token)

    try:
        response = requests.get(url, headers=headers, timeout=10)
        response.raise_for_status()

        data = response.json()
        content_b64 = data.get("content", "")
        raw = base64.b64decode(content_b64).decode("utf-8")
        pools_data = yaml.safe_load(raw)

        if isinstance(pools_data, dict):
            pools_list = pools_data.get("pools", [])
        elif isinstance(pools_data, list):
            pools_list = pools_data
        else:
            pools_list = []

        result: dict[str, str] = {}
        for pool in pools_list:
            name = pool.get("name")
            hash_val = pool.get("hash")
            if name and hash_val:
                result[name] = hash_val
        return result

    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status == 403:
            logger.warning("Access denied to Windows pools.yml (403) — private repo or rate limit")
        else:
            logger.exception("Failed to fetch Windows pools.yml")
        return {}
    except requests.RequestException:
        logger.exception("Failed to fetch Windows pools.yml")
        return {}
    except Exception:
        logger.exception("Failed to parse Windows pools.yml")
        return {}


def should_fetch(db_conn: sqlite3.Connection) -> bool:
    """Check if we should fetch GitHub refs based on throttle interval.

    Args:
        db_conn: Database connection

    Returns:
        True if no data exists or was last fetched > GITHUB_FETCH_INTERVAL_S ago
    """

    try:
        result = db_conn.execute("SELECT MAX(ts) as max_ts FROM github_refs").fetchone()
        max_ts = result["max_ts"] if result else None

        if not max_ts:
            return True

        # Parse ISO timestamp and compute age
        import datetime as dt

        parsed = dt.datetime.fromisoformat(max_ts)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        now = dt.datetime.now(dt.UTC)
        age_seconds = (now - parsed).total_seconds()

        return age_seconds >= GITHUB_FETCH_INTERVAL_S
    except Exception:
        return True


def do_github_fetch(
    *, override_delay: bool = False, quiet: bool = False, scope_hosts: list[str] | None = None
) -> GithubFetchResult:
    """Fetch GitHub branch refs and write to SQLite database.

    Args:
        override_delay: If True, skip throttle check and fetch immediately
        quiet: If True, minimal output (single line)
    """
    import click

    from .db import get_connection, get_db_path, init_db, insert_github_ref, insert_windows_pool

    config = load_config()
    github_token: str | None = config.get("github", {}).get("api_token")

    # Determine paths
    home = Path.home()
    fleetroll_dir = home / AUDIT_DIR_NAME
    overrides_dir = fleetroll_dir / OVERRIDES_DIR_NAME

    # Initialize SQLite database
    db_path = get_db_path()
    init_db(db_path)
    db_conn = get_connection(db_path)

    try:
        # Check throttle
        if not override_delay and not should_fetch(db_conn):
            if not quiet:
                import datetime as dt

                result = db_conn.execute("SELECT MAX(ts) as max_ts FROM github_refs").fetchone()
                max_ts = result["max_ts"] if result else None
                if max_ts:
                    parsed = dt.datetime.fromisoformat(max_ts)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=dt.UTC)
                    now = dt.datetime.now(dt.UTC)
                    age_seconds = (now - parsed).total_seconds()
                    remaining_seconds = GITHUB_FETCH_INTERVAL_S - age_seconds
                    remaining_mins = int(remaining_seconds / 60)
                    click.echo(
                        f"GitHub refs recently fetched ({remaining_mins}m ago), "
                        f"skipping (use --override-delay to force)"
                    )
            return GithubFetchResult(skipped=True)

        # Collect repos and branches from overrides
        if not quiet:
            click.echo("Scanning overrides for GitHub repos/branches...")
        override_shas, unknown_overrides = (
            observed_override_shas(db_conn, scope_hosts) if scope_hosts is not None else (None, 0)
        )
        repo_branches = collect_repo_branches(overrides_dir, override_shas=override_shas)
        missing_artifacts = missing_override_artifacts(overrides_dir, override_shas or set())
        unknown_scope = unknown_overrides + missing_artifacts

        if not quiet:
            click.echo(f"Found {len(repo_branches)} unique repo(s)")

        # Fetch data from GitHub
        ts = utc_now_iso()
        total_branches_requested = sum(len(branches) for branches in repo_branches.values())
        branches_found = 0
        errors: list[str] = []

        for (owner, repo), branches in repo_branches.items():
            if not quiet:
                click.echo(f"Fetching {owner}/{repo}...", nl=False)

            refs = fetch_branch_shas(owner, repo, github_token=github_token)

            if not refs:
                error_msg = f"No refs returned for {owner}/{repo}"
                errors.append(error_msg)
                if not quiet:
                    click.echo(f" FAILED: {error_msg}")
                    if not github_token:
                        click.echo(
                            "tip: set [github] api_token in ~/.fleetroll/config.toml"
                            " for higher rate limits"
                        )
                continue

            # Write branch_ref records for branches we care about
            refs_map = {ref["ref"]: ref["sha"] for ref in refs}
            matched = 0

            for branch in branches:
                if branch in refs_map:
                    record = {
                        "type": "branch_ref",
                        "ts": ts,
                        "owner": owner,
                        "repo": repo,
                        "branch": branch,
                        "sha": refs_map[branch],
                    }
                    insert_github_ref(db_conn, record)
                    branches_found += 1
                    matched += 1
                else:
                    error_msg = f"Branch {branch} not found in {owner}/{repo}"
                    errors.append(error_msg)

            if not quiet:
                click.echo(f" {matched}/{len(branches)} branch(es) found")

        # Fetch and store Windows pool hashes
        if not quiet:
            click.echo("Fetching Windows pool hashes from pools.yml...", nl=False)
        pool_hashes = fetch_windows_pool_hashes(github_token=github_token)
        pools_written = 0
        if pool_hashes:
            for pool_name, hash_val in pool_hashes.items():
                record = {
                    "type": "windows_pool",
                    "ts": ts,
                    "pool_name": pool_name,
                    "hash": hash_val,
                }
                insert_windows_pool(db_conn, record)
                pools_written += 1
        else:
            errors.append("No Windows pool data returned")
        if not quiet:
            if pool_hashes:
                click.echo(f" {pools_written} pool(s) found")
            else:
                click.echo(" FAILED (no data)")

        # Commit all inserts
        db_conn.commit()

        # Output summary
        if quiet:
            if errors:
                status = click.style("⚠ WARNING", fg="yellow")
                msg = (
                    f"{status} Wrote {branches_found}/{total_branches_requested} branch refs,"
                    f" {pools_written} pool hashes ({len(errors)} errors)"
                )
            else:
                status = click.style("✓ SUCCESS", fg="green")
                msg = f"{status} Wrote {branches_found} branch refs, {pools_written} pool hashes"
            click.echo(msg)
        else:
            click.echo(
                f"Wrote {branches_found} branch ref(s) and {pools_written} pool hash(es) to database"
            )
            if errors:
                click.echo(f"Encountered {len(errors)} error(s):")
                for error in errors[:5]:  # Show first 5 errors
                    click.echo(f"  - {error}")
                if len(errors) > 5:
                    click.echo(f"  ... and {len(errors) - 5} more")
        return GithubFetchResult(
            skipped=False,
            branches_requested=total_branches_requested,
            branches_found=branches_found,
            pools_found=pools_written,
            errors=tuple(errors),
            unknown_scope=unknown_scope,
            unknown_overrides=unknown_overrides if scope_hosts is not None else None,
            missing_artifacts=missing_artifacts if scope_hosts is not None else None,
        )
    finally:
        db_conn.close()
