"""Tests for fleetroll/commands/set.py - set override command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fleetroll.cli_types import HostSetOverrideArgs
from fleetroll.commands.set import cmd_host_set
from fleetroll.exceptions import CommandFailureError, UserError


class TestCmdHostSet:
    """Tests for cmd_host_set function."""

    @pytest.fixture(autouse=True)
    def _disable_validation(self, mocker, request):
        if request.node.get_closest_marker("allow_validation"):
            return
        mocker.patch("fleetroll.commands.set.validate_override_syntax")

    def test_dry_run_without_confirm(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Prints summary and exits when --confirm not provided."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("dry run content")
        mock_args_set.from_file = str(content_file)
        mock_args_set.confirm = False
        mock_args_set.json = False
        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        captured = []
        mocker.patch("builtins.print", side_effect=lambda *a, **kw: captured.append(a[0]))

        cmd_host_set(mock_args_set)

        mock_run_ssh.assert_not_called()
        assert any("DRY RUN" in line for line in captured)

    def test_requires_content_source(self, mock_args_set: HostSetOverrideArgs, tmp_dir: Path):
        """Raises UserError when --from-file missing."""
        mock_args_set.from_file = None
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        with pytest.raises(UserError, match="--from-file"):
            cmd_host_set(mock_args_set)

    def test_successful_set_with_from_file(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Successfully sets override with --from-file."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("file content here")

        mock_args_set.from_file = str(content_file)
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.json = True

        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        mock_run_ssh.return_value = (0, "", "")

        captured = []
        mocker.patch("builtins.print", side_effect=lambda *a, **kw: captured.append(a[0]))

        cmd_host_set(mock_args_set)

        # Verify content was read from file and passed to SSH
        call_kwargs = mock_run_ssh.call_args[1]
        assert call_kwargs["input_bytes"] == b"file content here"

    def test_includes_sha256_in_result(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Result includes SHA256 of content."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("test content")
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.json = True
        mock_args_set.from_file = str(content_file)

        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        mock_run_ssh.return_value = (0, "", "")

        captured = []
        mocker.patch("builtins.print", side_effect=lambda *a, **kw: captured.append(a[0]))

        cmd_host_set(mock_args_set)

        output = json.loads(captured[0])
        assert "sha256" in output["parameters"]
        assert len(output["parameters"]["sha256"]) == 64

    def test_includes_backup_suffix(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Result includes backup suffix timestamp."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("backup content")
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.json = True
        mock_args_set.from_file = str(content_file)
        mock_args_set.no_backup = False

        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        mock_run_ssh.return_value = (0, "", "")

        captured = []
        mocker.patch("builtins.print", side_effect=lambda *a, **kw: captured.append(a[0]))

        cmd_host_set(mock_args_set)

        output = json.loads(captured[0])
        assert output["parameters"]["backup"] is True
        assert "backup_suffix" in output["parameters"]

    def test_records_reason(self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path):
        """Result includes reason when provided."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("reason content")
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.json = True
        mock_args_set.from_file = str(content_file)
        mock_args_set.reason = "testing the set command"

        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        mock_run_ssh.return_value = (0, "", "")

        captured = []
        mocker.patch("builtins.print", side_effect=lambda *a, **kw: captured.append(a[0]))

        cmd_host_set(mock_args_set)

        output = json.loads(captured[0])
        assert output["parameters"]["reason"] == "testing the set command"

    def test_failed_ssh_command(self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path):
        """Handles SSH command failure."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("failed content")
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.json = True
        mock_args_set.from_file = str(content_file)

        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        mock_run_ssh.return_value = (1, "", "Permission denied")

        captured = []
        mocker.patch("builtins.print", side_effect=lambda *a, **kw: captured.append(a[0]))

        with pytest.raises(CommandFailureError) as excinfo:
            cmd_host_set(mock_args_set)
        assert excinfo.value.rc == 1

        output = json.loads(captured[0])
        assert output["ok"] is False
        assert output["ssh_rc"] == 1

    def test_writes_to_audit_log(self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path):
        """Writes result to audit log file."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("audit content")
        audit_log = tmp_dir / "audit.jsonl"
        mock_args_set.audit_log = str(audit_log)
        mock_args_set.json = True
        mock_args_set.from_file = str(content_file)

        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        mock_run_ssh.return_value = (0, "", "")

        mocker.patch("builtins.print")

        cmd_host_set(mock_args_set)

        assert audit_log.exists()
        record = json.loads(audit_log.read_text().strip())
        assert record["action"] == "host.set_override"

    @pytest.mark.allow_validation
    def test_validation_failure(self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path):
        """Validation errors raise UserError."""
        import shutil

        if not shutil.which("bash"):
            pytest.skip("bash not available for syntax validation test")

        bad_file = tmp_dir / "bad_override.sh"
        bad_file.write_text("PUPPET_REPO='https://example.com\n")

        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.from_file = str(bad_file)
        mock_args_set.validate = True

        mocker.patch("fleetroll.commands.set.run_ssh", side_effect=AssertionError())

        with pytest.raises(UserError, match="validation failed"):
            cmd_host_set(mock_args_set)

    def test_dry_run_batch_shows_host_preview_small_list(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Dry-run batch mode shows all hosts when count <= 5."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("test content")
        mock_args_set.from_file = str(content_file)
        mock_args_set.confirm = False
        mock_args_set.json = False

        hosts_file = tmp_dir / "hosts.txt"
        hosts_file.write_text("host1.example.com\nhost2.example.com\nhost3.example.com\n")
        mock_args_set.hosts = ["host1.example.com", "host2.example.com", "host3.example.com"]
        mock_args_set.host_file = hosts_file

        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        captured = []
        mocker.patch("builtins.print", side_effect=lambda *a, **kw: captured.append(str(a[0])))

        cmd_host_set(mock_args_set)

        mock_run_ssh.assert_not_called()
        output = "\n".join(captured)
        assert "Hosts file:" in output
        assert " 3" in output
        assert "  - host1.example.com" in output
        assert "  - host2.example.com" in output
        assert "  - host3.example.com" in output
        assert "more host" not in output

    def test_dry_run_batch_shows_host_preview_large_list(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Dry-run batch mode shows first 5 hosts + overflow message when count > 5."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("test content")
        mock_args_set.from_file = str(content_file)
        mock_args_set.confirm = False
        mock_args_set.json = False

        hosts_file = tmp_dir / "hosts.txt"
        hosts = [f"host{i}.example.com" for i in range(1, 11)]
        hosts_file.write_text("\n".join(hosts) + "\n")
        mock_args_set.hosts = hosts
        mock_args_set.host_file = hosts_file

        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        captured = []
        mocker.patch("builtins.print", side_effect=lambda *a, **kw: captured.append(str(a[0])))

        cmd_host_set(mock_args_set)

        mock_run_ssh.assert_not_called()
        output = "\n".join(captured)
        assert "Hosts file:" in output
        assert " 10" in output
        assert "  - host1.example.com" in output
        assert "  - host2.example.com" in output
        assert "  - host3.example.com" in output
        assert "  - host4.example.com" in output
        assert "  - host5.example.com" in output
        assert "  - host6.example.com" not in output
        assert "... and 5 more hosts" in output

    @pytest.mark.allow_validation
    def test_validation_during_dry_run(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Validation runs during dry-run mode when --validate is set."""
        import shutil

        if not shutil.which("bash"):
            pytest.skip("bash not available for syntax validation test")

        content_file = tmp_dir / "override.sh"
        content_file.write_text("#!/bin/bash\necho 'valid script'\n")
        mock_args_set.from_file = str(content_file)
        mock_args_set.confirm = False
        mock_args_set.validate = True

        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        captured = []
        mocker.patch("builtins.print", side_effect=lambda *a, **kw: captured.append(a[0]))

        cmd_host_set(mock_args_set)

        # Validation should have been called during dry-run
        mock_run_ssh.assert_not_called()
        # Should complete without error (valid bash)
        assert any("DRY RUN" in str(line) for line in captured)

    @pytest.mark.allow_validation
    def test_validation_failure_during_dry_run(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Invalid syntax exits during dry-run mode (non-JSON)."""
        import shutil

        if not shutil.which("bash"):
            pytest.skip("bash not available for syntax validation test")

        bad_file = tmp_dir / "bad_override.sh"
        bad_file.write_text("PUPPET_REPO='https://example.com\n")

        mock_args_set.from_file = str(bad_file)
        mock_args_set.confirm = False
        mock_args_set.validate = True
        mock_args_set.json = False

        mocker.patch("fleetroll.commands.set.run_ssh", side_effect=AssertionError())

        with pytest.raises(SystemExit) as exc_info:
            cmd_host_set(mock_args_set)
        assert exc_info.value.code == 1

    @pytest.mark.allow_validation
    def test_validation_skipped_when_disabled(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Validation is skipped when --no-validate is set."""
        bad_file = tmp_dir / "bad_override.sh"
        # Invalid bash but validation is disabled
        bad_file.write_text("PUPPET_REPO='https://example.com\n")

        mock_args_set.from_file = str(bad_file)
        mock_args_set.confirm = False
        mock_args_set.validate = False

        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        captured = []
        mocker.patch("builtins.print", side_effect=lambda *a, **kw: captured.append(a[0]))

        # Should not raise error even with invalid bash when validation is disabled
        cmd_host_set(mock_args_set)

        mock_run_ssh.assert_not_called()
        assert any("DRY RUN" in str(line) for line in captured)


class TestOverrideExistsCheck:
    """Tests for the override-already-exists guard."""

    @pytest.fixture(autouse=True)
    def _disable_validation(self, mocker):
        mocker.patch("fleetroll.commands.set.validate_override_syntax")

    def test_fails_when_override_exists_single_host(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Raises UserError when single host already has override in DB."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("test content")
        mock_args_set.from_file = str(content_file)
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.force = False

        mocker.patch(
            "fleetroll.commands.set._check_override_exists",
            return_value=["test.example.com"],
        )
        mocker.patch("fleetroll.commands.set.run_ssh", side_effect=AssertionError("should not SSH"))

        with pytest.raises(UserError, match="Override already exists"):
            cmd_host_set(mock_args_set)

    def test_fails_when_override_exists_batch(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Raises UserError when batch hosts already have override in DB."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("test content")
        hosts_file = tmp_dir / "hosts.txt"
        hosts_file.write_text("host1.example.com\nhost2.example.com\n")
        mock_args_set.hosts = ["host1.example.com", "host2.example.com"]
        mock_args_set.host_file = hosts_file
        mock_args_set.from_file = str(content_file)
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.force = False

        mocker.patch(
            "fleetroll.commands.set._check_override_exists",
            return_value=["host1.example.com"],
        )
        mocker.patch("fleetroll.commands.set.run_ssh", side_effect=AssertionError("should not SSH"))

        with pytest.raises(UserError, match="Override already exists"):
            cmd_host_set(mock_args_set)

    def test_force_bypasses_exists_check(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """--force allows overwriting an existing override."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("test content")
        mock_args_set.from_file = str(content_file)
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.json = True
        mock_args_set.force = True

        mock_check = mocker.patch("fleetroll.commands.set._check_override_exists")
        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        mock_run_ssh.return_value = (0, "", "")
        mocker.patch("builtins.print")

        cmd_host_set(mock_args_set)

        mock_check.assert_not_called()
        mock_run_ssh.assert_called_once()

    def test_no_db_data_allows_set(self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path):
        """No DB data (empty override_sha256) allows set to proceed."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("test content")
        mock_args_set.from_file = str(content_file)
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.json = True
        mock_args_set.force = False

        mocker.patch(
            "fleetroll.commands.set._check_override_exists",
            return_value=[],
        )
        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        mock_run_ssh.return_value = (0, "", "")
        mocker.patch("builtins.print")

        cmd_host_set(mock_args_set)

        mock_run_ssh.assert_called_once()

    def test_db_failure_warns_and_continues(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """DB exception during exists check warns and continues (permissive)."""
        content_file = tmp_dir / "content.txt"
        content_file.write_text("test content")
        mock_args_set.from_file = str(content_file)
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.json = True
        mock_args_set.force = False

        mocker.patch(
            "fleetroll.commands.set._check_override_exists",
            side_effect=Exception("DB unavailable"),
        )
        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")
        mock_run_ssh.return_value = (0, "", "")
        mocker.patch("builtins.print")

        cmd_host_set(mock_args_set)

        mock_run_ssh.assert_called_once()


class TestValidateOverrideSemantics:
    """Tests for semantic validation of override content."""

    @pytest.mark.allow_validation
    def test_valid_override_all_fields(self, tmp_dir: Path):
        """Valid override with all fields passes semantic validation."""
        from fleetroll.commands.set import validate_override_semantics

        valid_override = tmp_dir / "valid.override"
        valid_override.write_text(
            """# puppet overrides
PUPPET_REPO="https://github.com/mozilla-platform-ops/ronin_puppet.git"
PUPPET_BRANCH="main"
PUPPET_MAIL="test@mozilla.com"

# taskcluster overrides
WORKER_TYPE_OVERRIDE='gecko-t-linux-talos-1804-staging'
"""
        )

        # Should not raise
        validate_override_semantics(valid_override.read_bytes())

    @pytest.mark.allow_validation
    def test_puppet_repo_missing_git_extension(self, tmp_dir: Path):
        """PUPPET_REPO without .git extension fails validation."""
        from fleetroll.commands.set import validate_override_semantics

        bad_override = tmp_dir / "bad.override"
        bad_override.write_text(
            """PUPPET_REPO="https://github.com/mozilla-platform-ops/ronin_puppet"
PUPPET_BRANCH="main"
PUPPET_MAIL="test@mozilla.com"
"""
        )

        with pytest.raises(UserError, match=r"PUPPET_REPO must end with '.git'"):
            validate_override_semantics(bad_override.read_bytes())

    @pytest.mark.allow_validation
    def test_puppet_repo_invalid_url_scheme(self, tmp_dir: Path):
        """PUPPET_REPO with invalid URL scheme fails validation."""
        from fleetroll.commands.set import validate_override_semantics

        bad_override = tmp_dir / "bad.override"
        bad_override.write_text(
            """PUPPET_REPO="ftp://github.com/mozilla-platform-ops/ronin_puppet.git"
PUPPET_BRANCH="main"
PUPPET_MAIL="test@mozilla.com"
"""
        )

        with pytest.raises(UserError, match=r"PUPPET_REPO must be a valid git URL"):
            validate_override_semantics(bad_override.read_bytes())

    @pytest.mark.allow_validation
    def test_puppet_branch_invalid_characters(self, tmp_dir: Path):
        """PUPPET_BRANCH with spaces fails validation."""
        from fleetroll.commands.set import validate_override_semantics

        bad_override = tmp_dir / "bad.override"
        bad_override.write_text(
            """PUPPET_REPO="https://github.com/mozilla-platform-ops/ronin_puppet.git"
PUPPET_BRANCH="feature branch with spaces"
PUPPET_MAIL="test@mozilla.com"
"""
        )

        with pytest.raises(UserError, match=r"PUPPET_BRANCH contains invalid characters"):
            validate_override_semantics(bad_override.read_bytes())

    @pytest.mark.allow_validation
    @pytest.mark.parametrize(
        "assignment",
        [
            "topic..next",
            "'feature/.hidden'",
            '"feature/topic.lock"',
            "feature//topic",
            "feature/topic.",
            "-topic",
            "HEAD",
            '"$(echo topic)"',
            '"topic"; echo unsafe',
            'topic"$SUFFIX"',
        ],
    )
    def test_puppet_branch_rejects_invalid_refs_and_shell_expressions(self, assignment):
        from fleetroll.commands.set import validate_override_semantics

        with pytest.raises(UserError, match="PUPPET_BRANCH"):
            validate_override_semantics(f"PUPPET_BRANCH={assignment}\n".encode())

    @pytest.mark.allow_validation
    def test_puppet_branch_valid_with_slashes_dashes(self, tmp_dir: Path):
        """PUPPET_BRANCH with slashes and dashes is valid."""
        from fleetroll.commands.set import validate_override_semantics

        valid_override = tmp_dir / "valid.override"
        valid_override.write_text(
            """PUPPET_REPO="https://github.com/mozilla-platform-ops/ronin_puppet.git"
PUPPET_BRANCH="feature/RELOPS-123_test-branch"
PUPPET_MAIL="test@mozilla.com"
"""
        )

        # Should not raise
        validate_override_semantics(valid_override.read_bytes())

    @pytest.mark.allow_validation
    def test_puppet_mail_invalid_format(self, tmp_dir: Path):
        """PUPPET_MAIL with invalid email format fails validation."""
        from fleetroll.commands.set import validate_override_semantics

        bad_override = tmp_dir / "bad.override"
        bad_override.write_text(
            """PUPPET_REPO="https://github.com/mozilla-platform-ops/ronin_puppet.git"
PUPPET_BRANCH="main"
PUPPET_MAIL="not-an-email"
"""
        )

        with pytest.raises(UserError, match=r"PUPPET_MAIL must be a valid email"):
            validate_override_semantics(bad_override.read_bytes())

    @pytest.mark.allow_validation
    def test_worker_type_override_commented_ignored(self, tmp_dir: Path):
        """Commented WORKER_TYPE_OVERRIDE is not validated."""
        from fleetroll.commands.set import validate_override_semantics

        valid_override = tmp_dir / "valid.override"
        valid_override.write_text(
            """PUPPET_REPO="https://github.com/mozilla-platform-ops/ronin_puppet.git"
PUPPET_BRANCH="main"
PUPPET_MAIL="test@mozilla.com"

# WORKER_TYPE_OVERRIDE='invalid value with spaces!'
"""
        )

        # Should not raise even though commented value has invalid characters
        validate_override_semantics(valid_override.read_bytes())

    @pytest.mark.allow_validation
    def test_worker_type_override_invalid_characters(self, tmp_dir: Path):
        """Uncommented WORKER_TYPE_OVERRIDE with invalid chars fails validation."""
        from fleetroll.commands.set import validate_override_semantics

        bad_override = tmp_dir / "bad.override"
        bad_override.write_text(
            """PUPPET_REPO="https://github.com/mozilla-platform-ops/ronin_puppet.git"
PUPPET_BRANCH="main"
PUPPET_MAIL="test@mozilla.com"

WORKER_TYPE_OVERRIDE='invalid value with spaces!'
"""
        )

        with pytest.raises(UserError, match=r"WORKER_TYPE_OVERRIDE contains invalid characters"):
            validate_override_semantics(bad_override.read_bytes())

    @pytest.mark.allow_validation
    def test_worker_type_override_valid_format(self, tmp_dir: Path):
        """Uncommented WORKER_TYPE_OVERRIDE with valid format passes."""
        from fleetroll.commands.set import validate_override_semantics

        valid_override = tmp_dir / "valid.override"
        valid_override.write_text(
            """PUPPET_REPO="https://github.com/mozilla-platform-ops/ronin_puppet.git"
PUPPET_BRANCH="main"
PUPPET_MAIL="test@mozilla.com"

WORKER_TYPE_OVERRIDE='gecko-t-linux-talos-1804-staging'
"""
        )

        # Should not raise
        validate_override_semantics(valid_override.read_bytes())

    @pytest.mark.allow_validation
    def test_git_ssh_url_format_valid(self, tmp_dir: Path):
        """git@ SSH URL format is valid for PUPPET_REPO."""
        from fleetroll.commands.set import validate_override_semantics

        valid_override = tmp_dir / "valid.override"
        valid_override.write_text(
            """PUPPET_REPO="git@github.com:mozilla-platform-ops/ronin_puppet.git"
PUPPET_BRANCH="main"
PUPPET_MAIL="test@mozilla.com"
"""
        )

        # Should not raise
        validate_override_semantics(valid_override.read_bytes())

    @pytest.mark.allow_validation
    def test_optional_fields_not_required(self, tmp_dir: Path):
        """Override with only some fields is valid."""
        from fleetroll.commands.set import validate_override_semantics

        minimal_override = tmp_dir / "minimal.override"
        minimal_override.write_text(
            """# Just PUPPET_REPO
PUPPET_REPO="https://github.com/aerickson/ronin_puppet.git"
"""
        )

        # Should not raise - other fields are optional
        validate_override_semantics(minimal_override.read_bytes())

    @pytest.mark.allow_validation
    def test_integration_with_cmd_host_set_dry_run(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Semantic validation runs during dry-run and catches errors."""
        bad_override = tmp_dir / "bad.override"
        bad_override.write_text(
            """PUPPET_REPO="https://github.com/mozilla-platform-ops/ronin_puppet"
PUPPET_BRANCH="main"
PUPPET_MAIL="test@mozilla.com"
"""
        )

        mock_args_set.from_file = str(bad_override)
        mock_args_set.confirm = False
        mock_args_set.validate = True
        mock_args_set.json = False

        mock_run_ssh = mocker.patch("fleetroll.commands.set.run_ssh")

        with pytest.raises(SystemExit) as exc_info:
            cmd_host_set(mock_args_set)

        assert exc_info.value.code == 1
        mock_run_ssh.assert_not_called()


class TestCmdHostSetAutoAudit:
    """Tests for auto-audit behaviour after host-set-override."""

    @pytest.fixture(autouse=True)
    def _disable_validation(self, mocker):
        mocker.patch("fleetroll.commands.set.validate_override_syntax")

    def _make_content_file(self, tmp_dir: Path) -> Path:
        p = tmp_dir / "override.cfg"
        p.write_text("worker_type = test-worker\n")
        return p

    def test_no_audit_flag_skips_audit(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Does not call _run_auto_audit when --no-audit is set."""
        mock_args_set.from_file = str(self._make_content_file(tmp_dir))
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.no_audit = True
        mock_args_set.json = True

        mocker.patch("fleetroll.commands.set.run_ssh").return_value = (0, "", "")
        mock_audit = mocker.patch("fleetroll.commands._auto_audit._run_auto_audit")
        mocker.patch("builtins.print")

        cmd_host_set(mock_args_set)

        mock_audit.assert_not_called()

    def test_audit_called_by_default(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Calls _run_auto_audit when --no-audit is not set."""
        mock_args_set.from_file = str(self._make_content_file(tmp_dir))
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.no_audit = False
        mock_args_set.json = True

        mocker.patch("fleetroll.commands.set.run_ssh").return_value = (0, "", "")
        mock_audit = mocker.patch("fleetroll.commands._auto_audit._run_auto_audit")
        mocker.patch("builtins.print")

        cmd_host_set(mock_args_set)

        mock_audit.assert_called_once()

    def test_audit_failure_does_not_raise(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Auto-audit failures are swallowed and do not propagate."""
        mock_args_set.from_file = str(self._make_content_file(tmp_dir))
        mock_args_set.audit_log = str(tmp_dir / "audit.jsonl")
        mock_args_set.no_audit = False
        mock_args_set.json = True

        mocker.patch("fleetroll.commands.set.run_ssh").return_value = (0, "", "")
        mocker.patch(
            "fleetroll.commands._auto_audit._run_auto_audit",
            side_effect=RuntimeError("db unreachable"),
        )
        mocker.patch("builtins.print")

        # Must not raise
        cmd_host_set(mock_args_set)

    def test_dry_run_does_not_call_audit(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Dry-run (no --confirm) never triggers audit."""
        mock_args_set.from_file = str(self._make_content_file(tmp_dir))
        mock_args_set.confirm = False
        mock_args_set.no_audit = False
        mock_args_set.json = False

        mock_audit = mocker.patch("fleetroll.commands._auto_audit._run_auto_audit")
        mocker.patch("builtins.print")

        cmd_host_set(mock_args_set)

        mock_audit.assert_not_called()


class TestCmdHostSetExpandHostname:
    """Tests for short-hostname expansion in host-set-override."""

    @pytest.fixture(autouse=True)
    def _disable_validation(self, mocker):
        mocker.patch("fleetroll.commands.set.validate_override_syntax")

    def test_expanded_hostname_used_in_dry_run(
        self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path
    ):
        """Pre-expanded FQDN is shown in dry-run summary (expansion done by CLI layer)."""
        content_file = tmp_dir / "override.cfg"
        content_file.write_text("worker_type = test-worker\n")
        mock_args_set.hosts = ["macmini-r8-42.test.releng.mdc1.mozilla.com"]
        mock_args_set.host_file = None
        mock_args_set.from_file = str(content_file)
        mock_args_set.confirm = False
        mock_args_set.json = False

        mocker.patch("fleetroll.commands.set.run_ssh")
        captured = []
        mocker.patch(
            "builtins.print", side_effect=lambda *a, **kw: captured.append(a[0] if a else "")
        )

        cmd_host_set(mock_args_set)

        output = "\n".join(str(line) for line in captured)
        assert "macmini-r8-42.test.releng.mdc1.mozilla.com" in output

    def test_fqdn_shown_in_dry_run(self, mocker, mock_args_set: HostSetOverrideArgs, tmp_dir: Path):
        """FQDN hostname is shown in dry-run summary."""
        content_file = tmp_dir / "override.cfg"
        content_file.write_text("worker_type = test-worker\n")
        mock_args_set.hosts = ["test.example.com"]
        mock_args_set.host_file = None
        mock_args_set.from_file = str(content_file)
        mock_args_set.confirm = False
        mock_args_set.json = False

        mocker.patch("fleetroll.commands.set.run_ssh")
        captured = []
        mocker.patch(
            "builtins.print", side_effect=lambda *a, **kw: captured.append(a[0] if a else "")
        )

        cmd_host_set(mock_args_set)

        output = "\n".join(str(line) for line in captured)
        assert "test.example.com" in output
