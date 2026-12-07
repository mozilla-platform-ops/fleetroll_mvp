"""FleetRoll set override command implementation."""

from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from ..audit import append_jsonl
from ..constants import BACKUP_TIME_FORMAT, DRY_RUN_PREVIEW_LIMIT
from ..exceptions import CommandFailureError, UserError
from ..ssh import build_ssh_options, parse_backup_path, remote_set_script, run_ssh
from ..utils import (
    default_audit_log_path,
    format_host_preview,
    infer_actor,
    parse_kv_lines,
    sha256_hex,
    utc_now_iso,
)
from ._auto_audit import _maybe_auto_audit
from .override_safety import check_worker_type, enforce_worker_type

if TYPE_CHECKING:
    from ..cli_types import HostSetOverrideArgs


def set_override_for_host(
    host: str,
    *,
    args: HostSetOverrideArgs,
    ssh_opts: list[str],
    remote_cmd: str,
    data: bytes,
    actor: str,
    audit_log: Path,
    content_hash: str,
    backup_suffix: str,
    source: str,
    log_lock: threading.Lock | None = None,
) -> dict[str, Any]:
    """Set override file for a single host and append audit log."""
    rc, out, err = None, "", ""
    try:
        rc, out, err = run_ssh(
            host,
            remote_cmd,
            ssh_options=ssh_opts,
            input_bytes=data,
            timeout_s=args.timeout,
        )
    except Exception as exc:
        if args.percentage_plan is None:
            raise
        err = str(exc)
    info = parse_kv_lines(out)
    status = info.get("SET_STATUS", "verification_unavailable")
    checked_ok = rc == 0 and (
        (status == "written" and info.get("CONTENT_CHANGED") == "1")
        or (status == "already_current" and info.get("CONTENT_CHANGED") == "0")
    )

    result: dict[str, Any] = {
        "ts": utc_now_iso(),
        "actor": actor,
        "action": "host.set_override",
        "host": host,
        "ok": checked_ok if args.percentage_plan is not None else (rc == 0),
        "ssh_rc": rc,
        "stderr": err.strip(),
        "observed": {
            "content_changed": "CONTENT_CHANGED=1" in out,
            "backup_path": parse_backup_path(out),
        },
        "parameters": {
            "source": source,
            "sha256": content_hash,
            "mode": args.mode,
            "owner": args.owner,
            "group": args.group,
            "backup": (not args.no_backup),
            "backup_suffix": backup_suffix,
            "reason": args.reason,
            "allow_worker_type_mismatch": args.allow_worker_type_mismatch,
        },
    }
    if args.percentage_plan is not None:
        plan = args.percentage_plan
        result["status"] = status
        result["parameters"]["percentage_role"] = plan.role
        result["parameters"]["target_percent"] = plan.target_percent
        result["parameters"]["plan_created_at"] = plan.created_at
        result["selection"] = next(h.model_dump() for h in plan.scope if h.host == host)
        result["puppet_convergence"] = "not_checked"
        if not result["ok"]:
            result["error"] = err.strip() or status

    if log_lock:
        with log_lock:
            append_jsonl(audit_log, result)
    else:
        append_jsonl(audit_log, result)
    return result


def format_set_line(result: dict[str, Any]) -> str:
    """Format a single-line status for batch set results."""
    host = result.get("host", "?")
    if result.get("no_change"):
        return f"NO_CHANGE {host} override already current"
    if result.get("ok"):
        return f"OK {host} override set"
    rc = result.get("ssh_rc")
    if rc == 2:
        return f"BLOCKED {host} — override already exists (use --force)"
    error = result.get("error") or result.get("stderr") or "unknown_error"
    rc_str = f" rc={rc}" if rc is not None else ""
    return f"FAIL {host}{rc_str} {error}"


def _build_skip_result(
    host: str,
    *,
    actor: str,
    content_hash: str,
    source: str,
    args: Any,
    backup_suffix: str,
) -> dict[str, Any]:
    """Build a result record for a host where SHA already matches (no change needed)."""
    return {
        "ts": utc_now_iso(),
        "actor": actor,
        "action": "host.set_override",
        "host": host,
        "ok": True,
        "no_change": True,
        "ssh_rc": None,
        "parameters": {
            "source": source,
            "sha256": content_hash,
            "mode": args.mode,
            "owner": args.owner,
            "group": args.group,
            "backup": (not args.no_backup),
            "backup_suffix": backup_suffix,
            "reason": args.reason,
            "allow_worker_type_mismatch": args.allow_worker_type_mismatch,
        },
    }


def _check_override_exists(hosts: list[str]) -> list[str]:
    """Return hosts that already have an override file, per the local DB."""
    from ..db import get_connection, get_db_path, get_latest_host_observations

    db_conn = get_connection(get_db_path())
    latest, _ = get_latest_host_observations(db_conn, hosts)
    db_conn.close()
    return [h for h in hosts if latest.get(h, {}).get("observed", {}).get("override_sha256", "")]


def validate_override_syntax(data: bytes) -> None:
    """Validate override content using bash -n."""
    bash_path = shutil.which("bash") or "/bin/bash"
    if not Path(bash_path).exists():
        raise UserError("bash not found; cannot validate override syntax.")
    with tempfile.NamedTemporaryFile("wb", delete=False) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run(
            [bash_path, "-n", str(tmp_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or "syntax error"
            raise UserError(f"Override syntax validation failed: {detail}")
    finally:
        tmp_path.unlink(missing_ok=True)


def validate_override_semantics(data: bytes) -> None:
    """Validate semantic requirements of override content.

    Checks:
    - PUPPET_REPO: must be a valid URL ending with .git
    - PUPPET_BRANCH: valid Git branch name written as a shell-safe literal
    - PUPPET_MAIL: valid email format
    - WORKER_TYPE_OVERRIDE: if uncommented, alphanumeric with dashes only
    """
    try:
        content_text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise UserError(f"Override validation failed: invalid UTF-8 encoding: {e}") from e

    # Parse bash variable assignments: VAR="value" or VAR='value'
    var_pattern = re.compile(r'^\s*([A-Z_]+)=["\']([^\n"\']*)["\']', re.MULTILINE)
    variables = {}
    for match in var_pattern.finditer(content_text):
        var_name, var_value = match.groups()
        variables[var_name] = var_value

    # Validate PUPPET_REPO
    if "PUPPET_REPO" in variables:
        repo = variables["PUPPET_REPO"]
        if not repo.endswith(".git"):
            raise UserError(
                f"PUPPET_REPO must end with '.git' for proper git cloning. Got: '{repo}'"
            )
        # Basic URL validation
        if not repo.startswith(("http://", "https://", "git@")):
            raise UserError(
                f"PUPPET_REPO must be a valid git URL (http://, https://, or git@). Got: '{repo}'"
            )

    # Validate PUPPET_BRANCH
    for assignment in re.finditer(
        r"^[ \t]*(?:export[ \t]+)?PUPPET_BRANCH=([^\n]*)", content_text, re.MULTILINE
    ):
        literal = re.fullmatch(
            r"""(?P<quote>["']?)(?P<branch>[a-zA-Z0-9/_.-]+)(?P=quote)(?:[ \t]+\#.*)?[ \t]*""",
            assignment[1],
        )
        if literal is None:
            raise UserError(
                "PUPPET_BRANCH contains invalid characters. "
                "Use a literal branch name with letters, digits, periods, dashes, "
                "underscores, and slashes."
            )
        branch = literal["branch"]
        if branch.startswith("-") or branch == "HEAD":
            raise UserError(f"PUPPET_BRANCH is not a valid Git branch name: {branch!r}")
        git_path = shutil.which("git")
        if git_path is None:
            raise UserError("Git not found; cannot validate PUPPET_BRANCH.")
        try:
            result = subprocess.run(
                [git_path, "check-ref-format", f"refs/heads/{branch}"],
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            raise UserError(f"Cannot validate PUPPET_BRANCH with Git: {exc}") from exc
        if result.returncode:
            raise UserError(f"PUPPET_BRANCH is not a valid Git branch name: {branch!r}")

    # Validate PUPPET_MAIL
    if "PUPPET_MAIL" in variables:
        email = variables["PUPPET_MAIL"]
        # Simple email validation
        if not re.match(r"^[^@]+@[^@]+\.[^@]+$", email):
            raise UserError(f"PUPPET_MAIL must be a valid email address. Got: '{email}'")

    # Validate WORKER_TYPE_OVERRIDE (only if uncommented)
    worker_pattern = re.compile(r'^\s*WORKER_TYPE_OVERRIDE=["\']([^\n"\']*)["\']', re.MULTILINE)
    worker_match = worker_pattern.search(content_text)
    if worker_match:
        worker_type = worker_match.group(1)
        # Only alphanumeric and dashes allowed
        if not re.match(r"^[a-zA-Z0-9-]+$", worker_type):
            raise UserError(
                f"WORKER_TYPE_OVERRIDE contains invalid characters. "
                f"Only alphanumeric and dashes allowed. Got: '{worker_type}'"
            )


def cmd_host_set(args: HostSetOverrideArgs) -> None:
    """Set the override file on a host."""
    actor = infer_actor()
    ssh_opts = build_ssh_options(args)
    audit_log = Path(args.audit_log) if args.audit_log else default_audit_log_path()

    # Load contents (--from-file required)
    if not args.from_file:
        raise UserError("Must specify --from-file.")

    p = Path(args.from_file)
    data = p.read_bytes()
    source = f"file:{p}"

    content_hash = sha256_hex(data)

    if args.percentage_plan is not None:
        from .percentage_set import cmd_percentage_set

        if content_hash != args.percentage_plan.checksum:
            raise UserError("Override contents changed after percentage planning")
        if args.validate:
            validate_override_syntax(data)
            validate_override_semantics(data)
        if args.percentage_save_plan is not None:
            from ..percentage_deployment import save_percentage_plan

            save_percentage_plan(args.percentage_plan, path=args.percentage_save_plan)
        cmd_percentage_set(
            args, data=data, source=source, actor=actor, audit_log=audit_log, ssh_opts=ssh_opts
        )
        return

    hosts = args.hosts
    host_file = args.host_file
    is_batch = host_file is not None or len(hosts) > 1
    worker_type_checks = check_worker_type(data, hosts=hosts)
    if worker_type_checks and not args.json:
        if args.allow_worker_type_mismatch:
            print("Worker type compatibility enforcement BYPASSED (--allow-worker-type-mismatch)")
        for check in worker_type_checks:
            status = "OK" if check["compatible"] else "INCOMPATIBLE"
            print(
                f"Worker type {status} {check['host']}: expected={check['expected']} "
                f"requested={check['requested']} role={check['role']} "
                f"observed_at={check['observed_at']}"
                + (f" ({check['reason']})" if check["reason"] else "")
            )

    if not args.confirm:
        if args.json:
            summary = {
                "dry_run": True,
                "worker_type_checks": worker_type_checks,
                "allow_worker_type_mismatch": args.allow_worker_type_mismatch,
                "action": "host.set_override",
                "host_count": len(hosts),
                "host": None if is_batch else hosts[0],
                "host_file": str(host_file) if host_file is not None else None,
                "source": source,
                "sha256": content_hash,
                "mode": args.mode,
                "owner": args.owner,
                "group": args.group,
                "backup": (not args.no_backup),
                "backup_suffix_format": BACKUP_TIME_FORMAT,
                "validate": args.validate,
                "reason": args.reason,
                "audit_log": str(audit_log),
            }
            print(json.dumps(summary, indent=2, sort_keys=True))
        else:
            print(
                click.style(
                    "DRY RUN: --confirm not provided; no changes will be made.", fg="yellow"
                )
            )
            if is_batch:
                if host_file is not None:
                    print(f"{click.style('Hosts file:', fg='cyan')} {host_file}")
                print(f"{click.style('Host count:', fg='cyan')} {len(hosts)}")
                print(f"{click.style('Hosts:', fg='cyan')}")
                for line in format_host_preview(hosts, limit=DRY_RUN_PREVIEW_LIMIT):
                    print(line)
            else:
                print(f"{click.style('Host:', fg='cyan')} {hosts[0]}")
            action_target = f"{len(hosts)} host(s)"
            print(f"{click.style('Action:', fg='cyan')} set override on {action_target}")
            print(f"{click.style('Override source:', fg='cyan')} {source}")
            print(f"{click.style('Override checksum:', fg='cyan')} sha256={content_hash}")
            mode_owner_group = (
                f"{click.style('Mode:', fg='cyan')} {args.mode} "
                f"{click.style('Owner:', fg='cyan')} {args.owner} "
                f"{click.style('Group:', fg='cyan')} {args.group}"
            )
            print(mode_owner_group)
            print(
                f"{click.style('Validation:', fg='cyan')} {'enabled' if args.validate else 'disabled'}"
            )
            print(f"{click.style('Backup:', fg='cyan')} {'yes' if not args.no_backup else 'no'}")
            if args.reason:
                print(f"{click.style('Reason:', fg='cyan')} {args.reason}")
            content_text = data.decode("utf-8", errors="replace")
            print(click.style("--- override contents (begin) ---", fg="magenta"))
            print(content_text, end="" if content_text.endswith("\n") else "\n")
            print(click.style("--- override contents (end) ---", fg="magenta"))
            print(f"{click.style('Audit log:', fg='cyan')} {audit_log}")

        # Validate after showing dry-run output
        if args.validate:
            try:
                validate_override_syntax(data)
                validate_override_semantics(data)
            except UserError as e:
                if not args.json:
                    print()
                    print(click.style("=" * 70, fg="red", bold=True))
                    print(click.style("VALIDATION FAILED", fg="red", bold=True))
                    print(click.style("=" * 70, fg="red", bold=True))
                    print(click.style(f"\n{e}\n", fg="red"))
                    sys.exit(1)
                raise

        enforce_worker_type(worker_type_checks, bypass=args.allow_worker_type_mismatch)

        # Dry-run: warn about hosts that already have an override (when --force not set)
        if not args.force and not args.json:
            try:
                existing = _check_override_exists(hosts)
                if existing:
                    print(
                        click.style(
                            f"\nWARNING: {len(existing)} host(s) already have an override. "
                            "Use --force to overwrite.",
                            fg="yellow",
                        )
                    )
                    for h in existing:
                        print(f"  {h}")
            except Exception:  # noqa: S110
                pass

        # Only show confirmation message if validation passed (or was skipped)
        if not args.json:
            print(click.style("\nRun again with --confirm to apply changes.", fg="yellow"))
        return

    # Validate before actual execution (already validated in dry-run if --validate was set)
    if args.validate:
        validate_override_syntax(data)
        validate_override_semantics(data)

    enforce_worker_type(worker_type_checks, bypass=args.allow_worker_type_mismatch)

    # Client-side pre-flight: block if override exists (unless --force)
    if not args.force:
        try:
            existing = _check_override_exists(hosts)
            if existing:
                host_list = "\n  ".join(existing)
                raise UserError(
                    f"Override already exists on {len(existing)} host(s):\n  {host_list}\n"
                    "Use --force to overwrite, or override unset to remove it first."
                )
        except UserError:
            raise
        except Exception as e:
            click.echo(f"Warning: could not query host state DB for exists check: {e}", err=True)

    backup_suffix = dt.datetime.now(dt.UTC).strftime(BACKUP_TIME_FORMAT)

    remote_cmd = remote_set_script(
        mode=args.mode,
        owner=args.owner,
        group=args.group,
        backup=not args.no_backup,
        backup_suffix=backup_suffix,
        force=args.force,
    )

    if not is_batch:
        host = hosts[0]
        result = set_override_for_host(
            host,
            args=args,
            ssh_opts=ssh_opts,
            remote_cmd=remote_cmd,
            data=data,
            actor=actor,
            audit_log=audit_log,
            content_hash=content_hash,
            backup_suffix=backup_suffix,
            source=source,
        )
        rc = result["ssh_rc"]
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
            if rc != 0:
                raise CommandFailureError
            _maybe_auto_audit([host], args, audit_log)
            return

        if rc == 2:
            print(
                f"[{host}] BLOCKED — override already exists. Use --force to overwrite.",
                file=sys.stderr,
            )
            raise CommandFailureError

        if rc != 0:
            print(
                f"[{host}] set override FAILED (rc={rc}). stderr:\n{result.get('stderr', '')}",
                file=sys.stderr,
            )
            raise CommandFailureError

        print(f"[{host}] override written")
        print(f"sha256={content_hash}")
        backup_path = result.get("observed", {}).get("backup_path", "")
        if backup_path:
            print(f"backup: {backup_path}")
        if args.reason:
            print(f"reason: {args.reason}")
        print(f"Audit log: {audit_log}")
        _maybe_auto_audit([host], args, audit_log)
        return

    results: list[dict[str, Any]] = []

    # Skip hosts that already have the correct override SHA (unless --ignore-state)
    if not args.ignore_state:
        try:
            from ..db import get_connection, get_db_path, get_latest_host_observations

            db_conn = get_connection(get_db_path())
            latest, _ = get_latest_host_observations(db_conn, hosts)
            db_conn.close()
            hosts_to_set = []
            for host in hosts:
                observed = latest.get(host, {}).get("observed", {})
                if observed.get("override_sha256", "") == content_hash:
                    results.append(
                        _build_skip_result(
                            host,
                            actor=actor,
                            content_hash=content_hash,
                            source=source,
                            args=args,
                            backup_suffix=backup_suffix,
                        )
                    )
                else:
                    hosts_to_set.append(host)
            hosts = hosts_to_set
        except Exception as e:
            click.echo(
                f"Warning: could not query host state DB, skipping optimization: {e}", err=True
            )

    log_lock = threading.Lock()
    show_progress = not args.json
    start_time = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        future_to_host = {
            executor.submit(
                set_override_for_host,
                host,
                args=args,
                ssh_opts=ssh_opts,
                remote_cmd=remote_cmd,
                data=data,
                actor=actor,
                audit_log=audit_log,
                content_hash=content_hash,
                backup_suffix=backup_suffix,
                source=source,
                log_lock=log_lock,
            ): host
            for host in hosts
        }
        with (
            click.progressbar(
                length=len(hosts),
                label="Setting overrides",
                show_eta=True,
                show_percent=True,
                file=sys.stderr,
            )
            if show_progress
            else nullcontext()
        ) as bar:
            for future in as_completed(future_to_host):
                host = future_to_host[future]
                try:
                    results.append(future.result())
                except Exception as e:
                    result = {
                        "ts": utc_now_iso(),
                        "actor": actor,
                        "action": "host.set_override",
                        "host": host,
                        "ok": False,
                        "ssh_rc": None,
                        "stderr": "",
                        "error": str(e),
                        "parameters": {
                            "source": source,
                            "sha256": content_hash,
                            "mode": args.mode,
                            "owner": args.owner,
                            "group": args.group,
                            "backup": (not args.no_backup),
                            "backup_suffix": backup_suffix,
                            "reason": args.reason,
                            "allow_worker_type_mismatch": args.allow_worker_type_mismatch,
                        },
                    }
                    with log_lock:
                        append_jsonl(audit_log, result)
                    results.append(result)
                if show_progress:
                    bar.update(1)

    if args.json:
        print(json.dumps(results, indent=2, sort_keys=True))
    else:
        for result in sorted(results, key=lambda r: r["host"]):
            print(format_set_line(result))
        total = len(results)
        failed = sum(1 for r in results if not r.get("ok"))
        no_change = sum(1 for r in results if r.get("no_change"))
        changed = total - failed - no_change
        duration_s = time.monotonic() - start_time
        print(
            f"\nSummary: total={total} changed={changed} "
            f"no_change={no_change} failed={failed} duration={duration_s:.1f}s"
        )
        print(f"Audit log: {audit_log}")

    _maybe_auto_audit([r["host"] for r in results], args, audit_log)

    if any(not r.get("ok") for r in results):
        raise CommandFailureError
