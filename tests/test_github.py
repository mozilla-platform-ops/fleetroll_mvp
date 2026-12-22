"""Tests for fleetroll/github.py - GitHub API integration."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from unittest.mock import Mock, patch

from fleetroll.github import (
    _github_headers,
    collect_repo_branches,
    do_github_fetch,
    fetch_branch_shas,
    missing_override_artifacts,
    observed_override_shas,
    parse_github_repo_url,
    should_fetch,
)


def test_scoped_overrides_ignore_historical_files_and_verify_content(tmp_path):
    active = "PUPPET_REPO=https://github.com/active/repo\nPUPPET_BRANCH=main\n"
    old = "PUPPET_REPO=https://github.com/old/repo\nPUPPET_BRANCH=old\n"
    active_sha = hashlib.sha256(active.encode()).hexdigest()
    old_sha = hashlib.sha256(old.encode()).hexdigest()
    (tmp_path / active_sha[:12]).write_text(active)
    (tmp_path / old_sha[:12]).write_text(old)
    result = collect_repo_branches(tmp_path, override_shas={active_sha})
    assert result[("active", "repo")] == {"main"}
    assert ("old", "repo") not in result
    assert ("old", "repo") in collect_repo_branches(tmp_path)
    assert missing_override_artifacts(tmp_path, {active_sha, "a" * 64}) == 1
    (tmp_path / active_sha[:12]).write_text(old)
    assert ("active", "repo") not in collect_repo_branches(tmp_path, override_shas={active_sha})
    assert missing_override_artifacts(tmp_path, {active_sha}) == 1


def test_observed_override_scope_keeps_retained_evidence_and_counts_unknown():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE host_observations (host TEXT, ts TEXT, ok INTEGER, data TEXT)")
    component = {
        "status": "present",
        "consistency": "stable",
        "observed_at": "2026-01-01T00:00:00+00:00",
        "sha256": "a" * 64,
    }
    for host, ok, evidence in (
        ("known", True, {"components": {"override": component}}),
        ("failed", False, {"retained_components": {"override": component}}),
        ("absent", True, {"components": {"override": {**component, "status": "absent"}}}),
    ):
        record = {"ok": ok, "observed": {"configuration_evidence": evidence}}
        conn.execute(
            "INSERT INTO host_observations VALUES (?, ?, ?, ?)",
            (host, "2026-01-01", ok, json.dumps(record)),
        )
    hashes, unknown = observed_override_shas(conn, ["known", "failed", "absent", "missing"])
    assert hashes == {"a" * 64}
    assert unknown == 2
    conn.close()


class TestGithubHeaders:
    """Tests for _github_headers helper."""

    def test_without_token_returns_two_headers(self):
        """No token yields Accept and User-Agent only."""
        headers = _github_headers()
        assert set(headers.keys()) == {"Accept", "User-Agent"}

    def test_with_token_returns_three_headers(self):
        """Token adds Authorization header."""
        headers = _github_headers("ghp_test_token")
        assert set(headers.keys()) == {"Accept", "User-Agent", "Authorization"}
        assert headers["Authorization"] == "Bearer ghp_test_token"

    def test_none_token_omits_authorization(self):
        """Explicit None token does not add Authorization."""
        headers = _github_headers(None)
        assert "Authorization" not in headers


class TestParseGithubRepoUrl:
    """Tests for parse_github_repo_url function."""

    def test_https_url_with_git_extension(self):
        """Parse HTTPS URL with .git extension."""
        result = parse_github_repo_url("https://github.com/aerickson/ronin_puppet.git")
        assert result == ("aerickson", "ronin_puppet")

    def test_https_url_without_git_extension(self):
        """Parse HTTPS URL without .git extension."""
        result = parse_github_repo_url("https://github.com/mozilla/gecko-dev")
        assert result == ("mozilla", "gecko-dev")

    def test_git_ssh_url(self):
        """Parse git@github.com SSH URL."""
        result = parse_github_repo_url("git@github.com:rcurranmoz/ronin_puppet.git")
        assert result == ("rcurranmoz", "ronin_puppet")

    def test_non_github_url(self):
        """Non-GitHub URL should return None."""
        result = parse_github_repo_url("https://gitlab.com/someuser/somerepo.git")
        assert result is None

    def test_invalid_url(self):
        """Invalid URL should return None."""
        result = parse_github_repo_url("not-a-url")
        assert result is None

    def test_empty_string(self):
        """Empty string should return None."""
        result = parse_github_repo_url("")
        assert result is None

    def test_repo_with_hyphen(self):
        """Parse repo name with hyphens."""
        result = parse_github_repo_url("https://github.com/mozilla-platform-ops/ronin_puppet.git")
        assert result == ("mozilla-platform-ops", "ronin_puppet")


class TestShouldFetch:
    """Tests for should_fetch function."""

    def test_no_data_exists(self, temp_db):
        """Should return True if no data exists."""
        from fleetroll.db import get_connection

        db_conn = get_connection(temp_db)
        try:
            assert should_fetch(db_conn) is True
        finally:
            db_conn.close()

    def test_data_is_old(self, temp_db):
        """Should return True if data is older than interval."""
        import datetime as dt

        from fleetroll.db import get_connection, insert_github_ref

        db_conn = get_connection(temp_db)
        try:
            # Insert record with timestamp 2 hours ago
            old_ts = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)
            record = {
                "owner": "test",
                "repo": "test",
                "branch": "main",
                "ts": old_ts.isoformat(),
                "sha": "abc123",
            }
            insert_github_ref(db_conn, record)
            db_conn.commit()

            assert should_fetch(db_conn) is True
        finally:
            db_conn.close()

    def test_data_is_recent(self, temp_db):
        """Should return False if data is newer than interval."""
        import datetime as dt

        from fleetroll.db import get_connection, insert_github_ref

        db_conn = get_connection(temp_db)
        try:
            # Insert record with timestamp 30 minutes ago (1800 seconds < 3600)
            recent_ts = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=30)
            record = {
                "owner": "test",
                "repo": "test",
                "branch": "main",
                "ts": recent_ts.isoformat(),
                "sha": "abc123",
            }
            insert_github_ref(db_conn, record)
            db_conn.commit()

            assert should_fetch(db_conn) is False
        finally:
            db_conn.close()

    def test_data_exactly_at_interval(self, temp_db):
        """Should return True if data is exactly at the interval threshold."""
        import datetime as dt

        from fleetroll.db import get_connection, insert_github_ref

        db_conn = get_connection(temp_db)
        try:
            # Insert record with timestamp exactly 3600 seconds ago
            exact_ts = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=3600)
            record = {
                "owner": "test",
                "repo": "test",
                "branch": "main",
                "ts": exact_ts.isoformat(),
                "sha": "abc123",
            }
            insert_github_ref(db_conn, record)
            db_conn.commit()

            assert should_fetch(db_conn) is True
        finally:
            db_conn.close()


class TestCollectRepoBranches:
    """Tests for collect_repo_branches function."""

    def test_unquoted_override(self, tmp_path):
        """Discover the same private repo and branch as the monitor parser."""
        (tmp_path / "override").write_text(
            "PUPPET_REPO=https://github.com/test-user/private-repo.git\n"
            "PUPPET_BRANCH=test-branch\n"
            "PUPPET_MAIL='test@example.com'\n"
        )

        assert collect_repo_branches(tmp_path) == {
            ("mozilla-platform-ops", "ronin_puppet"): {"master"},
            ("test-user", "private-repo"): {"test-branch"},
        }

    def test_empty_directory(self, tmp_path):
        """Should return only default repo when directory is empty."""
        overrides_dir = tmp_path / "overrides"
        overrides_dir.mkdir()

        result = collect_repo_branches(overrides_dir)

        assert result == {("mozilla-platform-ops", "ronin_puppet"): {"master"}}

    def test_directory_does_not_exist(self, tmp_path):
        """Should return only default repo when directory doesn't exist."""
        overrides_dir = tmp_path / "nonexistent"

        result = collect_repo_branches(overrides_dir)

        assert result == {("mozilla-platform-ops", "ronin_puppet"): {"master"}}

    def test_parse_override_with_github_url(self, tmp_path):
        """Should extract repo and branch from override file."""
        overrides_dir = tmp_path / "overrides"
        overrides_dir.mkdir()

        override_content = """
PUPPET_REPO="https://github.com/aerickson/ronin_puppet.git"
PUPPET_BRANCH="my-feature-branch"
"""
        override_file = overrides_dir / "abc123"
        override_file.write_text(override_content)

        result = collect_repo_branches(overrides_dir)

        assert ("aerickson", "ronin_puppet") in result
        assert "my-feature-branch" in result[("aerickson", "ronin_puppet")]
        # Default repo should still be present
        assert ("mozilla-platform-ops", "ronin_puppet") in result

    def test_multiple_branches_same_repo(self, tmp_path):
        """Should collect multiple branches for the same repo."""
        overrides_dir = tmp_path / "overrides"
        overrides_dir.mkdir()

        # First override file
        override1 = overrides_dir / "abc123"
        override1.write_text(
            'PUPPET_REPO="https://github.com/user/repo.git"\nPUPPET_BRANCH="branch1"'
        )

        # Second override file with same repo, different branch
        override2 = overrides_dir / "def456"
        override2.write_text(
            'PUPPET_REPO="https://github.com/user/repo.git"\nPUPPET_BRANCH="branch2"'
        )

        result = collect_repo_branches(overrides_dir)

        assert ("user", "repo") in result
        assert result[("user", "repo")] == {"branch1", "branch2"}

    def test_ignore_non_github_repos(self, tmp_path):
        """Should ignore non-GitHub repos."""
        overrides_dir = tmp_path / "overrides"
        overrides_dir.mkdir()

        override_content = """
PUPPET_REPO="https://gitlab.com/user/repo.git"
PUPPET_BRANCH="main"
"""
        override_file = overrides_dir / "abc123"
        override_file.write_text(override_content)

        result = collect_repo_branches(overrides_dir)

        # Should only have default repo
        assert result == {("mozilla-platform-ops", "ronin_puppet"): {"master"}}

    def test_ignore_files_without_branch(self, tmp_path):
        """Should ignore files without PUPPET_BRANCH."""
        overrides_dir = tmp_path / "overrides"
        overrides_dir.mkdir()

        override_content = 'PUPPET_REPO="https://github.com/user/repo.git"\n'
        override_file = overrides_dir / "abc123"
        override_file.write_text(override_content)

        result = collect_repo_branches(overrides_dir)

        # Should only have default repo
        assert result == {("mozilla-platform-ops", "ronin_puppet"): {"master"}}

    def test_commented_out_puppet_repo_not_matched(self, tmp_path):
        """Should use active PUPPET_REPO, not commented-out one."""
        overrides_dir = tmp_path / "overrides"
        overrides_dir.mkdir()

        # Matches real override files where the default repo is commented out
        # and the active line points to a fork
        override_content = (
            '# PUPPET_REPO="https://github.com/mozilla-platform-ops/ronin_puppet.git"\n'
            'PUPPET_REPO="https://github.com/aerickson/ronin_puppet.git"\n'
            'PUPPET_BRANCH="my-fork-branch"\n'
        )
        override_file = overrides_dir / "abc123"
        override_file.write_text(override_content)

        result = collect_repo_branches(overrides_dir)

        assert ("aerickson", "ronin_puppet") in result
        assert "my-fork-branch" in result[("aerickson", "ronin_puppet")]
        # Branch should NOT be attributed to the commented-out repo
        assert "my-fork-branch" not in result.get(("mozilla-platform-ops", "ronin_puppet"), set())


class TestFetchBranchShas:
    """Tests for fetch_branch_shas function."""

    @patch("fleetroll.github.requests.get")
    def test_successful_fetch(self, mock_get):
        """Should return list of branch refs on success."""
        mock_response = Mock()
        mock_response.json.return_value = [
            {"ref": "refs/heads/master", "object": {"sha": "abc123"}},
            {"ref": "refs/heads/develop", "object": {"sha": "def456"}},
        ]
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        result = fetch_branch_shas("owner", "repo")

        assert len(result) == 2
        assert {"ref": "master", "sha": "abc123"} in result
        assert {"ref": "develop", "sha": "def456"} in result

    @patch("fleetroll.github.requests.get")
    def test_api_error(self, mock_get):
        """Should return empty list on API error."""
        import requests

        mock_get.side_effect = requests.RequestException("Network error")

        result = fetch_branch_shas("owner", "repo")

        assert result == []

    @patch("fleetroll.github.requests.get")
    def test_http_error(self, mock_get):
        """Should return empty list on HTTP error."""
        import requests

        mock_response = Mock()
        mock_response.raise_for_status.side_effect = requests.HTTPError("404 Not Found")
        mock_get.return_value = mock_response

        result = fetch_branch_shas("owner", "repo")

        assert result == []

    @patch("fleetroll.github.requests.get")
    def test_filters_non_branch_refs(self, mock_get):
        """Should filter out non-branch refs (tags, etc)."""
        mock_response = Mock()
        mock_response.json.return_value = [
            {"ref": "refs/heads/master", "object": {"sha": "abc123"}},
            {"ref": "refs/tags/v1.0", "object": {"sha": "tag123"}},
            {"ref": "refs/pull/123", "object": {"sha": "pr123"}},
        ]
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        result = fetch_branch_shas("owner", "repo")

        assert len(result) == 1
        assert result[0] == {"ref": "master", "sha": "abc123"}

    @patch("fleetroll.github.requests.get")
    def test_skip_refs_without_sha(self, mock_get):
        """Should skip refs without SHA."""
        mock_response = Mock()
        mock_response.json.return_value = [
            {"ref": "refs/heads/master", "object": {"sha": "abc123"}},
            {"ref": "refs/heads/broken", "object": {}},
        ]
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        result = fetch_branch_shas("owner", "repo")

        assert len(result) == 1
        assert result[0] == {"ref": "master", "sha": "abc123"}


class TestFetchWindowsPoolHashes:
    """Tests for fetch_windows_pool_hashes function."""

    @patch("fleetroll.github.requests.get")
    def test_dict_with_pools_key(self, mock_get):
        """Real pools.yml format: dict with 'pools' list."""
        import base64

        import yaml
        from fleetroll.github import fetch_windows_pool_hashes

        pools_yaml = yaml.dump(
            {
                "pools": [
                    {"name": "win11-64-24h2-hw", "hash": "9effb8f"},
                    {"name": "win11-64-24h2-hw-ref", "hash": "9af2bb8"},
                ],
                "defaults": {},
            }
        )
        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_response.json.return_value = {
            "content": base64.b64encode(pools_yaml.encode()).decode()
        }
        mock_get.return_value = mock_response

        result = fetch_windows_pool_hashes()

        assert result == {
            "win11-64-24h2-hw": "9effb8f",
            "win11-64-24h2-hw-ref": "9af2bb8",
        }

    @patch("fleetroll.github.requests.get")
    def test_bare_list_fallback(self, mock_get):
        """Bare list format is also accepted."""
        import base64

        import yaml
        from fleetroll.github import fetch_windows_pool_hashes

        pools_yaml = yaml.dump(
            [
                {"name": "win11-64-24h2-hw", "hash": "9effb8f"},
            ]
        )
        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_response.json.return_value = {
            "content": base64.b64encode(pools_yaml.encode()).decode()
        }
        mock_get.return_value = mock_response

        result = fetch_windows_pool_hashes()

        assert result == {"win11-64-24h2-hw": "9effb8f"}

    @patch("fleetroll.github.requests.get")
    def test_skips_entries_without_hash(self, mock_get):
        """Pools missing 'hash' field are skipped."""
        import base64

        import yaml
        from fleetroll.github import fetch_windows_pool_hashes

        pools_yaml = yaml.dump(
            {
                "pools": [
                    {"name": "win11-64-24h2-hw", "hash": "9effb8f"},
                    {"name": "win11-no-hash"},
                ],
            }
        )
        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_response.json.return_value = {
            "content": base64.b64encode(pools_yaml.encode()).decode()
        }
        mock_get.return_value = mock_response

        result = fetch_windows_pool_hashes()

        assert result == {"win11-64-24h2-hw": "9effb8f"}


class TestDoGithubFetch:
    """Tests for do_github_fetch orchestration function."""

    def _make_db(self, tmp_path):
        from fleetroll.db import init_db

        db_path = tmp_path / "test.db"
        init_db(db_path)
        return db_path

    def test_scoped_result_keeps_host_unknowns_separate_from_missing_artifacts(self, tmp_path):
        db_path = self._make_db(tmp_path)
        with (
            patch("fleetroll.db.get_db_path", return_value=db_path),
            patch("fleetroll.github.observed_override_shas", return_value=({"a" * 64}, 3)),
            patch("fleetroll.github.missing_override_artifacts", return_value=2),
            patch("fleetroll.github.collect_repo_branches", return_value={}),
            patch("fleetroll.github.fetch_windows_pool_hashes", return_value={"pool": "hash"}),
        ):
            result = do_github_fetch(override_delay=True, quiet=True, scope_hosts=["a"])
        assert result.unknown_scope == 5
        assert result.unknown_overrides == 3
        assert result.missing_artifacts == 2

    @patch("fleetroll.github.fetch_windows_pool_hashes", return_value={})
    @patch("fleetroll.github.fetch_branch_shas", return_value=[])
    @patch("fleetroll.github.collect_repo_branches", return_value={("owner", "repo"): {"main"}})
    def test_result_reports_partial_failures(
        self, mock_collect, mock_branches, mock_pools, tmp_path
    ):
        db_path = self._make_db(tmp_path)
        with patch("fleetroll.db.get_db_path", return_value=db_path):
            result = do_github_fetch(quiet=True)
        assert result.skipped is False
        assert result.branches_requested == 1
        assert result.branches_found == 0
        assert result.pools_found == 0
        assert len(result.errors) == 2
        mock_collect.assert_called_once()
        mock_branches.assert_called_once()
        mock_pools.assert_called_once()

    def _insert_recent_ref(self, db_path):
        """Insert a ref with the current timestamp to trigger throttle."""
        from fleetroll.db import get_connection, insert_github_ref
        from fleetroll.utils import utc_now_iso

        conn = get_connection(db_path)
        insert_github_ref(
            conn,
            {
                "type": "branch_ref",
                "ts": utc_now_iso(),
                "owner": "o",
                "repo": "r",
                "branch": "main",
                "sha": "test_git_sha_1234",
            },
        )
        conn.commit()
        conn.close()

    @patch("fleetroll.github.collect_repo_branches")
    @patch("fleetroll.github.fetch_branch_shas")
    def test_successful_fetch_quiet(self, mock_fetch, mock_collect, tmp_path, capsys):
        """Successful fetch in quiet mode emits SUCCESS line."""
        db_path = self._make_db(tmp_path)
        mock_collect.return_value = {("owner", "repo"): {"main"}}
        mock_fetch.return_value = [{"ref": "main", "sha": "test_git_sha_abcd"}]

        with patch("fleetroll.db.get_db_path", return_value=db_path):
            do_github_fetch(quiet=True)

        out = capsys.readouterr().out
        assert "SUCCESS" in out
        assert "1 branch refs" in out

    @patch("fleetroll.github.collect_repo_branches")
    @patch("fleetroll.github.fetch_branch_shas")
    def test_successful_fetch_verbose(self, mock_fetch, mock_collect, tmp_path, capsys):
        """Successful fetch in verbose mode prints per-repo progress."""
        db_path = self._make_db(tmp_path)
        mock_collect.return_value = {("owner", "repo"): {"main"}}
        mock_fetch.return_value = [{"ref": "main", "sha": "test_git_sha_abcd"}]

        with patch("fleetroll.db.get_db_path", return_value=db_path):
            do_github_fetch(quiet=False)

        out = capsys.readouterr().out
        assert "owner/repo" in out
        assert "1/1" in out

    @patch("fleetroll.github.collect_repo_branches")
    @patch("fleetroll.github.fetch_branch_shas")
    def test_throttle_skips_recent_fetch(self, mock_fetch, mock_collect, tmp_path, capsys):
        """Should skip and print throttle message when data is recent."""
        db_path = self._make_db(tmp_path)
        self._insert_recent_ref(db_path)

        with patch("fleetroll.db.get_db_path", return_value=db_path):
            do_github_fetch(quiet=False)

        out = capsys.readouterr().out
        assert "recently fetched" in out
        mock_fetch.assert_not_called()

    @patch("fleetroll.github.collect_repo_branches")
    @patch("fleetroll.github.fetch_branch_shas")
    def test_throttle_silent_in_quiet_mode(self, mock_fetch, mock_collect, tmp_path, capsys):
        """Throttle skip produces no output in quiet mode."""
        db_path = self._make_db(tmp_path)
        self._insert_recent_ref(db_path)

        with patch("fleetroll.db.get_db_path", return_value=db_path):
            do_github_fetch(quiet=True)

        out = capsys.readouterr().out
        assert out == ""
        mock_fetch.assert_not_called()

    @patch("fleetroll.github.collect_repo_branches")
    @patch("fleetroll.github.fetch_branch_shas")
    def test_override_delay_bypasses_throttle(self, mock_fetch, mock_collect, tmp_path):
        """override_delay=True fetches even when data is recent."""
        db_path = self._make_db(tmp_path)
        self._insert_recent_ref(db_path)
        mock_collect.return_value = {("o", "r"): {"main"}}
        mock_fetch.return_value = [{"ref": "main", "sha": "test_git_sha_efgh"}]

        with patch("fleetroll.db.get_db_path", return_value=db_path):
            do_github_fetch(override_delay=True, quiet=True)

        mock_fetch.assert_called_once()

    @patch("fleetroll.github.collect_repo_branches")
    @patch("fleetroll.github.fetch_branch_shas")
    def test_branch_not_found_warns(self, mock_fetch, mock_collect, tmp_path, capsys):
        """Branch absent in API response is reported as WARNING in quiet mode."""
        db_path = self._make_db(tmp_path)
        mock_collect.return_value = {("owner", "repo"): {"missing-branch"}}
        mock_fetch.return_value = [{"ref": "main", "sha": "test_git_sha_abcd"}]

        with patch("fleetroll.db.get_db_path", return_value=db_path):
            do_github_fetch(quiet=True)

        out = capsys.readouterr().out
        assert "WARNING" in out

    @patch("fleetroll.github.collect_repo_branches")
    @patch("fleetroll.github.fetch_branch_shas")
    def test_no_refs_returned_warns(self, mock_fetch, mock_collect, tmp_path, capsys):
        """Empty API response results in WARNING in quiet mode."""
        db_path = self._make_db(tmp_path)
        mock_collect.return_value = {("owner", "repo"): {"main"}}
        mock_fetch.return_value = []

        with patch("fleetroll.db.get_db_path", return_value=db_path):
            do_github_fetch(quiet=True)

        out = capsys.readouterr().out
        assert "WARNING" in out

    @patch("fleetroll.github.collect_repo_branches")
    @patch("fleetroll.github.fetch_branch_shas")
    def test_writes_ref_to_db(self, mock_fetch, mock_collect, tmp_path):
        """Successfully fetched branch refs are persisted to the database."""
        from fleetroll.db import get_connection

        db_path = self._make_db(tmp_path)
        mock_collect.return_value = {("owner", "repo"): {"main"}}
        mock_fetch.return_value = [{"ref": "main", "sha": "test_git_sha_abcd"}]

        with patch("fleetroll.db.get_db_path", return_value=db_path):
            do_github_fetch(quiet=True)

        conn = get_connection(db_path)
        rows = conn.execute("SELECT * FROM github_refs").fetchall()
        conn.close()
        assert len(rows) == 1
        assert rows[0]["branch"] == "main"
        assert rows[0]["sha"] == "test_git_sha_abcd"

    @patch("fleetroll.github.collect_repo_branches")
    @patch("fleetroll.github.fetch_branch_shas")
    def test_no_repos_found(self, mock_fetch, mock_collect, tmp_path, capsys):
        """Empty overrides dir yields zero repos and no API calls."""
        db_path = self._make_db(tmp_path)
        mock_collect.return_value = {}

        with patch("fleetroll.db.get_db_path", return_value=db_path):
            do_github_fetch(quiet=False)

        out = capsys.readouterr().out
        assert "0 unique repo" in out
        mock_fetch.assert_not_called()
