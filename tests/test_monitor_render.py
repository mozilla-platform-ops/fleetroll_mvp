from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fleetroll.commands.monitor import (
    age_seconds,
    build_row_values,
    clip_cell,
    compute_columns_and_widths,
    compute_visible_columns,
    detect_common_fqdn_suffix,
    format_ts_with_age,
    humanize_age,
    humanize_duration,
    render_monitor_lines,
    render_row_cells,
)
from fleetroll.commands.monitor.header_renderer import (
    HeaderInfo,
    HeaderRenderer,
    _split_stale_suffix,
)
from fleetroll.commands.monitor.row_renderer import RowRenderer
from fleetroll.humanhash import humanize


def test_render_row_cells_alignment() -> None:
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "os_type": "Linux",
            "override_present": True,
            "override_sha256": "0328af8c9d6f",
            "vault_sha256": "abcdef1234567890",
            "override_meta": {"mtime_epoch": "1768983854"},
            "uptime_s": 3600,
        },
    }
    hosts = ["t-linux64-ms-001.test.releng.mdc1.mozilla.com"]
    latest = {hosts[0]: record}
    latest_ok = {hosts[0]: record}
    columns, widths = compute_columns_and_widths(
        hosts=hosts,
        latest=latest,
        latest_ok=latest_ok,
        max_width=200,
        cap_widths=False,
        sep_len=3,
    )
    for col in ("role", "sha", "vlt_sha"):
        if col in widths:
            widths[col] += 2
    labels = {
        "host": "HOST",
        "uptime": "UPTIME",
        "role": "ROLE",
        "os": "OS",
        "sha": "OVR_BCH",
        "vlt_sha": "VLT_SHA",
        "tc_quar": "TC_QUAR",
        "tc_act": "TC_ACT",
        "tc_j_sf": "TC_J_SF",
        "pp_last": "PP_LAST",
        "pp_exp": "PP_EXP",
        "pp_sha": "PP_SHA",
        "pp_match": "PP_MATCH",
        "healthy": "HEALTHY",
        "data": "DATA",
    }
    header_cells = render_row_cells(labels, columns=columns, widths=widths, include_marker=False)
    values = build_row_values(hosts[0], record, last_ok=record)
    row_cells = render_row_cells(values, columns=columns, widths=widths)

    assert [len(cell) for cell in header_cells] == [len(cell) for cell in row_cells]

    header_line = " | ".join(header_cells)
    row_line = " | ".join(row_cells)
    assert _sep_positions(header_line) == _sep_positions(row_line)


def test_clip_cell_truncation() -> None:
    assert clip_cell("abcdef", 2) == "ab"
    assert clip_cell("abcdef", 3) == "abc"
    assert clip_cell("abcdef", 4) == "a..."
    assert clip_cell("abcdef", 6) == "abcdef"


def test_build_row_values_sha_format() -> None:
    sha = "a" * 64
    vlt = "b" * 64
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": True,
            "override_sha256": sha,
            "vault_sha256": vlt,
            "override_meta": {"mtime_epoch": "1768983854"},
            "uptime_s": 3600,
        },
    }
    values = build_row_values("host1", record, last_ok=record)
    # OVR_BCH should not contain humanhash
    assert values["sha"] == sha[:8]
    # VLT_SHA should still contain humanhash
    assert values["vlt_sha"].startswith(vlt[:8])
    assert humanize(vlt, words=2) in values["vlt_sha"]


def _worker_type_override_record() -> dict:
    return {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_2404_talos",
            "override_present": True,
            "override_sha256": "abc123",
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": "1768983854"},
            "uptime_s": 3600,
        },
    }


def test_build_row_values_worker_type_override_marker_and_fields() -> None:
    """An override setting WORKER_TYPE_OVERRIDE marks OVR_BCH and sets wt_ovr/pool."""
    from fleetroll.commands.monitor.cache import ShaInfoCache

    sha_cache = ShaInfoCache(overrides_dir="/nonexistent", vault_dir="/nonexistent")
    sha_cache.override_cache["abc123"] = {
        "user": "aerickson",
        "repo": "ronin_puppet",
        "branch": "san-juan",
        "worker_type_override": "gecko-t-linux-talos-2404-bug2031822",
    }
    tc_data = {
        "ts": "2026-01-21T21:52:57+00:00",
        "worker_type": "gecko-t-linux-talos-2404-bug2031822",
    }

    values = build_row_values(
        "host1", _worker_type_override_record(), tc_data=tc_data, sha_cache=sha_cache
    )
    assert values["wt_ovr"] == "Y"
    assert values["sha"].endswith("*wt")
    assert "san-juan" in values["sha"]
    assert values["pool"] == "gecko-t-linux-talos-2404-bug2031822"


def test_build_row_values_override_without_worker_type() -> None:
    """An override that does not set a worker pool gets wt_ovr=N and no marker."""
    from fleetroll.commands.monitor.cache import ShaInfoCache

    sha_cache = ShaInfoCache(overrides_dir="/nonexistent", vault_dir="/nonexistent")
    sha_cache.override_cache["abc123"] = {
        "user": "aerickson",
        "repo": "ronin_puppet",
        "branch": "san-juan",
        "worker_type_override": None,
    }

    values = build_row_values("host1", _worker_type_override_record(), sha_cache=sha_cache)
    assert values["wt_ovr"] == "N"
    assert "*wt" not in values["sha"]


def test_build_row_values_no_override_wt_ovr_dash() -> None:
    """No override -> wt_ovr is '-' and pool reflects TC worker_type when present."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_2404_talos",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "uptime_s": 3600,
        },
    }
    tc_data = {"ts": "2026-01-21T21:52:57+00:00", "worker_type": "gecko-t-linux-talos-2404"}
    values = build_row_values("host1", record, tc_data=tc_data)
    assert values["wt_ovr"] == "-"
    assert values["pool"] == "gecko-t-linux-talos-2404"


def test_compute_columns_drops_sha_columns_when_narrow() -> None:
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "role1",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": "1768983854"},
            "uptime_s": 3600,
        },
    }
    hosts = ["host1", "host2"]
    latest = {hosts[0]: record, hosts[1]: record}
    columns, _ = compute_columns_and_widths(
        hosts=hosts,
        latest=latest,
        latest_ok={hosts[0]: record, hosts[1]: record},
        max_width=20,
        cap_widths=True,
        sep_len=1,
    )
    assert "vlt_sha" not in columns
    assert "sha" not in columns


def test_render_monitor_lines_sorted_and_sliced() -> None:
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "role1",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": "1768983854"},
            "uptime_s": 3600,
        },
    }
    hosts = sorted(["host-b", "host-a", "host-c"])  # Sort before passing to render
    latest = dict.fromkeys(hosts, record)
    latest_ok = dict.fromkeys(hosts, record)
    header, lines = render_monitor_lines(
        hosts=hosts,
        latest=latest,
        latest_ok=latest_ok,
        max_width=0,
        cap_widths=False,
        col_sep="  ",
        start=1,
        limit=1,
    )
    assert "HOST" in header
    assert len(lines) == 1
    assert "host-b" in lines[0]


# test_record_matches_vault_path removed - path filtering no longer exists
# Records no longer contain path fields after CLI path arguments were removed


def test_quarantine_status_checks_future():
    """TC_QUAR should only show YES if quarantine time is in the future."""
    from datetime import datetime, timedelta

    now = datetime.now(UTC)
    past_time = (now - timedelta(hours=1)).isoformat()
    future_time = (now + timedelta(hours=1)).isoformat()

    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {},
            "uptime_s": 3600,
        },
    }

    # Past quarantine - should show "-"
    tc_data_past = {"quarantine_until": past_time}
    values = build_row_values("host1", record, tc_data=tc_data_past)
    assert values["tc_quar"] == "-"

    # Future quarantine - should show "YES"
    tc_data_future = {"quarantine_until": future_time}
    values = build_row_values("host1", record, tc_data=tc_data_future)
    assert values["tc_quar"] == "YES"

    # No quarantine - should show "-"
    tc_data_none = {"quarantine_until": None}
    values = build_row_values("host1", record, tc_data=tc_data_none)
    assert values["tc_quar"] == "-"


def test_puppet_columns_pp_match_healthy(tmp_path):
    """Test PP_LAST, PP_MATCH, HEALTHY columns with SHA-based logic."""
    from datetime import datetime

    from fleetroll.commands.monitor.cache import ShaInfoCache
    from fleetroll.constants import DEFAULT_GITHUB_REPO

    now = datetime.now(UTC)
    now_epoch = int(now.timestamp())

    # TC data with fresh last_date_active
    tc_data_fresh = {
        "ts": now.isoformat(),
        "last_date_active": now.isoformat(),
    }

    # Test 1: SHA-based comparison - puppet SHA matches GitHub branch SHA -> PP_MATCH=Y
    github_refs = {
        "testuser/ronin_puppet:test-branch": {
            "sha": "test_git_sha_1234",  # pragma: allowlist secret
            "url": "https://api.github.com/repos/testuser/ronin_puppet/git/refs/heads/test-branch",
        }
    }
    sha_cache = ShaInfoCache(overrides_dir=tmp_path / "overrides", vault_dir=tmp_path / "vaults")
    sha_cache.override_cache["abc123"] = {
        "user": "testuser",
        "repo": "ronin_puppet",
        "branch": "test-branch",
    }

    record_sha_match = {
        "ok": True,
        "ts": now.isoformat(),
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": True,
            "override_sha256": "abc123",
            "vault_sha256": "a" * 64,
            "puppet_vault_sha_applied": "a" * 64,
            "override_meta": {"mtime_epoch": str(now_epoch - 3600)},
            "uptime_s": 3600,
            "puppet_git_sha": "test_git_sha_1234",
            "puppet_success": True,
        },
    }
    values = build_row_values(
        "host1",
        record_sha_match,
        tc_data=tc_data_fresh,
        sha_cache=sha_cache,
        github_refs=github_refs,
    )
    assert values["pp_match"] == "Y"
    assert values["healthy"] == "Y"

    # Test 2: SHA-based comparison - puppet SHA mismatch -> PP_MATCH=N
    record_sha_mismatch = {
        "ok": True,
        "ts": now.isoformat(),
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": True,
            "override_sha256": "abc123",
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": str(now_epoch - 3600)},
            "uptime_s": 3600,
            "puppet_git_sha": "different_sha",
            "puppet_success": True,
        },
    }
    values = build_row_values(
        "host1",
        record_sha_mismatch,
        tc_data=tc_data_fresh,
        sha_cache=sha_cache,
        github_refs=github_refs,
    )
    assert values["pp_match"] == "N"
    assert values["healthy"] == "N"

    # Test 3: No override - check against master branch
    github_refs_master = {
        f"{DEFAULT_GITHUB_REPO}:master": {
            "sha": "master_sha_123",
            "url": f"https://api.github.com/repos/{DEFAULT_GITHUB_REPO}/git/refs/heads/master",
        }
    }
    record_no_override_match = {
        "ok": True,
        "ts": now.isoformat(),
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": "a" * 64,
            "puppet_vault_sha_applied": "a" * 64,
            "override_meta": {},
            "uptime_s": 3600,
            "puppet_git_sha": "master_sha_123",
            "puppet_success": True,
        },
    }
    values = build_row_values(
        "host1", record_no_override_match, tc_data=tc_data_fresh, github_refs=github_refs_master
    )
    assert values["pp_match"] == "Y"
    assert values["healthy"] == "Y"

    # Test 4: No SHA data (no github_refs) → pp_match=dash, healthy=dash
    record_no_sha = {
        "ok": True,
        "ts": now.isoformat(),
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": True,
            "override_sha256": "abc123",
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": str(now_epoch - 3600)},  # 1 hour ago
            "uptime_s": 3600,
            "puppet_last_run_epoch": now_epoch - 1800,  # 30 min ago
            "puppet_success": True,
        },
    }
    values = build_row_values("host1", record_no_sha, tc_data=tc_data_fresh, github_refs=None)
    assert values["pp_match"] == "-"
    assert values["healthy"] == "-"

    # Test 5: Puppet failed with SHA data -> PP_MATCH=N
    record_puppet_failed = {
        "ok": True,
        "ts": now.isoformat(),
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": True,
            "override_sha256": "abc123",
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": str(now_epoch - 3600)},
            "uptime_s": 3600,
            "puppet_git_sha": "test_git_sha_1234",
            "puppet_success": False,
        },
    }
    values = build_row_values(
        "host1",
        record_puppet_failed,
        tc_data=tc_data_fresh,
        sha_cache=sha_cache,
        github_refs=github_refs,
    )
    assert values["pp_match"] == "N"
    assert values["healthy"] == "N"

    # Test 6: No puppet_git_sha (e.g., Mac host) -> PP_MATCH=-
    record_no_puppet_sha = {
        "ok": True,
        "ts": now.isoformat(),
        "observed": {
            "role_present": True,
            "role": "gecko_t_osx_1015",
            "override_present": True,
            "override_sha256": "abc123",
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": str(now_epoch - 3600)},
            "uptime_s": 3600,
            "puppet_git_sha": None,
            "puppet_success": None,
        },
    }
    values = build_row_values(
        "host1",
        record_no_puppet_sha,
        tc_data=tc_data_fresh,
        sha_cache=sha_cache,
        github_refs=github_refs,
    )
    assert values["pp_match"] == "-"  # Unknown
    assert values["healthy"] == "-"  # Unknown


def test_pp_exp_column():
    """Test PP_EXP column shows expected puppet SHA."""
    from datetime import datetime

    from fleetroll.commands.monitor.cache import ShaInfoCache
    from fleetroll.constants import DEFAULT_GITHUB_REPO

    now = datetime.now(UTC)
    now_epoch = int(now.timestamp())

    # Test 1: Override present - PP_EXP shows branch HEAD SHA
    github_refs = {
        "testuser/ronin_puppet:test-branch": {
            "sha": "test_branch_sha_1234",
        }
    }
    sha_cache = ShaInfoCache(overrides_dir="/nonexistent", vault_dir="/nonexistent")
    sha_cache.override_cache["abc123"] = {
        "user": "testuser",
        "repo": "ronin_puppet",
        "branch": "test-branch",
    }

    record = {
        "ok": True,
        "ts": now.isoformat(),
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": True,
            "override_sha256": "abc123",
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": str(now_epoch)},
            "uptime_s": 3600,
            "puppet_git_sha": "test_branch_sha_1234",
            "puppet_success": True,
        },
    }
    values = build_row_values("host1", record, sha_cache=sha_cache, github_refs=github_refs)
    assert values["pp_exp"] == "test_br"

    # Test 2: No override - PP_EXP shows master HEAD SHA
    github_refs_master = {
        f"{DEFAULT_GITHUB_REPO}:master": {
            "sha": "test_master_sha_5678",
        }
    }
    record_no_ovr = {
        "ok": True,
        "ts": now.isoformat(),
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {},
            "uptime_s": 3600,
            "puppet_git_sha": "test_master_sha_5678",
            "puppet_success": True,
        },
    }
    values = build_row_values("host1", record_no_ovr, github_refs=github_refs_master)
    assert values["pp_exp"] == "test_ma"

    # Test 3: No github_refs - PP_EXP shows dash
    values = build_row_values("host1", record_no_ovr, github_refs=None)
    assert values["pp_exp"] == "-"

    # Test 4: No record (unknown host) - PP_EXP shows "?"
    values = build_row_values("host1", None)
    assert values["pp_exp"] == "?"

    # Test 5: Failed audit with no last_ok - PP_EXP shows "-"
    failed_record = {
        "ok": False,
        "ts": now.isoformat(),
        "error": "ssh timeout",
    }
    values = build_row_values("host1", failed_record)
    assert values["pp_exp"] == "-"
    assert values["data"] == "-/-"


def _sep_positions(line: str) -> list[int]:
    positions = []
    idx = 0
    while True:
        idx = line.find(" | ", idx)
        if idx == -1:
            return positions
        positions.append(idx)
        idx += 3


def test_detect_common_fqdn_suffix_all_same():
    """All hosts share the same FQDN suffix."""
    hosts = [
        "host1.example.com",
        "host2.example.com",
        "host3.example.com",
    ]
    assert detect_common_fqdn_suffix(hosts) == ".example.com"


def test_detect_common_fqdn_suffix_different():
    """Hosts have different FQDN suffixes."""
    hosts = [
        "host1.example.com",
        "host2.different.org",
    ]
    assert detect_common_fqdn_suffix(hosts) is None


def test_detect_common_fqdn_suffix_no_fqdn():
    """Hosts without FQDN (no dots)."""
    hosts = ["host1", "host2", "host3"]
    assert detect_common_fqdn_suffix(hosts) is None


def test_detect_common_fqdn_suffix_mixed():
    """Mix of FQDN and non-FQDN hosts."""
    hosts = ["host1.example.com", "host2"]
    assert detect_common_fqdn_suffix(hosts) is None


def test_detect_common_fqdn_suffix_empty():
    """Empty host list."""
    assert detect_common_fqdn_suffix([]) is None


def test_detect_common_fqdn_suffix_single():
    """Single host with FQDN."""
    assert detect_common_fqdn_suffix(["host.example.com"]) == ".example.com"


def test_detect_common_fqdn_suffix_long():
    """Long FQDN suffix."""
    hosts = [
        "host1.test.releng.mdc1.mozilla.com",
        "host2.test.releng.mdc1.mozilla.com",
    ]
    assert detect_common_fqdn_suffix(hosts) == ".test.releng.mdc1.mozilla.com"


def test_detect_common_fqdn_suffix_partial():
    """Hosts share a common base but differ in one subdomain level."""
    hosts = [
        "host1.test.releng.mdc1.mozilla.com",
        "host2.wintest2.releng.mdc1.mozilla.com",
    ]
    assert detect_common_fqdn_suffix(hosts) == ".releng.mdc1.mozilla.com"


def test_humanize_age_recent():
    """Recent timestamps (less than 1 minute)."""
    now = datetime.now(UTC)
    recent = (now - timedelta(seconds=30)).isoformat()
    assert humanize_age(recent) == "<1m ago"


def test_humanize_age_minutes():
    """Timestamps in minutes range."""
    now = datetime.now(UTC)
    two_min = (now - timedelta(minutes=2)).isoformat()
    four_min = (now - timedelta(minutes=4)).isoformat()
    ten_min = (now - timedelta(minutes=10)).isoformat()

    assert humanize_age(two_min) == "<3m ago"
    assert humanize_age(four_min) == "<5m ago"
    assert humanize_age(ten_min) == "<15m ago"


def test_humanize_age_hours():
    """Timestamps in hours range."""
    now = datetime.now(UTC)
    one_hour = (now - timedelta(hours=1)).isoformat()
    three_hours = (now - timedelta(hours=3)).isoformat()
    six_hours = (now - timedelta(hours=6)).isoformat()

    assert humanize_age(one_hour) == "<2h ago"
    assert humanize_age(three_hours) == "<4h ago"
    assert humanize_age(six_hours) == "<8h ago"


def test_humanize_age_days():
    """Timestamps in days range."""
    now = datetime.now(UTC)
    one_day = (now - timedelta(days=1)).isoformat()
    two_days = (now - timedelta(days=2)).isoformat()
    five_days = (now - timedelta(days=5)).isoformat()

    assert humanize_age(one_day) == "<2d ago"
    assert humanize_age(two_days) == "<3d ago"
    assert humanize_age(five_days) == "<1w ago"


def test_humanize_age_weeks():
    """Timestamps in weeks range."""
    now = datetime.now(UTC)
    ten_days = (now - timedelta(days=10)).isoformat()
    twenty_days = (now - timedelta(days=20)).isoformat()

    assert humanize_age(ten_days) == "<2w ago"
    assert humanize_age(twenty_days) == "<1mo ago"


def test_humanize_age_months():
    """Timestamps in months range."""
    now = datetime.now(UTC)
    two_months = (now - timedelta(days=60)).isoformat()
    four_months = (now - timedelta(days=120)).isoformat()
    seven_months = (now - timedelta(days=210)).isoformat()

    assert humanize_age(two_months) == "<3mo ago"
    assert humanize_age(four_months) == "<6mo ago"
    assert humanize_age(seven_months) == "<1y ago"


def test_humanize_age_year():
    """Timestamps over a year old."""
    now = datetime.now(UTC)
    two_years = (now - timedelta(days=730)).isoformat()
    assert humanize_age(two_years) == ">=1y ago"


def test_humanize_age_empty():
    """Empty or missing timestamp."""
    assert humanize_age("") == "?"
    assert humanize_age("?") == "?"


def test_humanize_age_invalid():
    """Invalid timestamp format."""
    assert humanize_age("invalid-timestamp") == "invalid-timestamp"
    assert humanize_age("2024-13-45") == "2024-13-45"


def test_age_seconds_valid():
    """Calculate age in seconds for valid timestamp."""
    now = datetime.now(UTC)
    past = (now - timedelta(seconds=120)).isoformat()
    age = age_seconds(past)
    assert age is not None
    assert 118 <= age <= 122  # Allow small timing variance


def test_age_seconds_recent():
    """Age should never be negative (clamped to 0)."""
    # Future timestamp should return 0
    now = datetime.now(UTC)
    # The function clamps to 0, but for past times it should be positive
    past = (now - timedelta(seconds=5)).isoformat()
    age = age_seconds(past)
    assert age is not None
    assert age >= 0


def test_age_seconds_empty():
    """Empty or missing timestamp."""
    assert age_seconds("") is None
    assert age_seconds("?") is None


def test_age_seconds_invalid():
    """Invalid timestamp format."""
    assert age_seconds("invalid") is None


def test_format_ts_with_age():
    """Format timestamp with age."""
    now = datetime.now(UTC)
    recent = (now - timedelta(minutes=2)).isoformat()
    result = format_ts_with_age(recent)
    assert recent in result
    assert "<3m ago" in result
    assert "(" in result
    assert ")" in result


def test_format_ts_with_age_empty():
    """Empty timestamp."""
    assert format_ts_with_age("") == "?"
    assert format_ts_with_age("?") == "?"


def test_humanize_duration_seconds():
    """Durations in seconds."""
    assert humanize_duration(0) == "0s"
    assert humanize_duration(30) == "30s"
    assert humanize_duration(59) == "59s"


def test_humanize_duration_minutes():
    """Durations in minutes."""
    assert humanize_duration(60) == "1m"
    assert humanize_duration(120) == "2m"
    assert humanize_duration(3599) == "59m"


def test_humanize_duration_hours():
    """Durations in hours."""
    assert humanize_duration(3600) == "1h 00m"
    assert humanize_duration(7325) == "2h 02m"
    assert humanize_duration(86399) == "23h 59m"


def test_humanize_duration_days():
    """Durations in days."""
    assert humanize_duration(86400) == "1d 00h"
    assert humanize_duration(172800) == "2d 00h"
    assert humanize_duration(90061) == "1d 01h"


def test_humanize_duration_none():
    """None duration."""
    assert humanize_duration(None) == "-"


def test_humanize_duration_min_unit_minutes():
    """Duration with min_unit='m' shows '<1m' for values under 60s."""
    assert humanize_duration(30, min_unit="m") == "<1m"
    assert humanize_duration(59, min_unit="m") == "<1m"
    assert humanize_duration(60, min_unit="m") == "1m"
    assert humanize_duration(120, min_unit="m") == "2m"


def test_humanize_duration_negative_clamped():
    """Negative durations are clamped to 0."""
    assert humanize_duration(-10) == "0s"


def test_pp_last_from_puppet_state_ts():
    """PP_LAST calculated from puppet_state_ts with fixed audit time."""
    now = datetime.now(UTC)
    audit_time = now
    puppet_time = now - timedelta(minutes=30)

    record = {
        "ok": True,
        "ts": audit_time.isoformat(),
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {},
            "uptime_s": 3600,
            "puppet_state_ts": puppet_time.isoformat(),
            "puppet_success": True,
        },
    }

    values = build_row_values("host1", record, last_ok=record)
    assert values["pp_last"] == "30m"


def test_pp_last_fail_suffix_with_state_ts():
    """PP_LAST with FAIL suffix when puppet_success is False."""
    now = datetime.now(UTC)
    audit_time = now
    puppet_time = now - timedelta(minutes=15)

    record = {
        "ok": True,
        "ts": audit_time.isoformat(),
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {},
            "uptime_s": 3600,
            "puppet_state_ts": puppet_time.isoformat(),
            "puppet_success": False,
        },
    }

    values = build_row_values("host1", record, last_ok=record)
    assert "FAIL" in values["pp_last"]
    assert values["pp_last"].startswith("15m")


def test_pp_last_no_puppet_data():
    """PP_LAST shows '--' when no puppet data available."""
    now = datetime.now(UTC)

    record = {
        "ok": True,
        "ts": now.isoformat(),
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {},
            "uptime_s": 3600,
            # No puppet_state_ts, no puppet_last_run_epoch
        },
    }

    values = build_row_values("host1", record, last_ok=record)
    assert values["pp_last"] == "--"


def test_header_layout_fits_one_line():
    """Left + right fit on one line."""
    from fleetroll.commands.monitor.types import compute_header_layout

    left = "fleetroll 1.0.0"
    right = "hosts=5"
    usable_width = 50
    result = compute_header_layout(left, right, usable_width)
    assert result == 1


def test_header_layout_requires_two_lines():
    """Left + right overlap requires two lines."""
    from fleetroll.commands.monitor.types import compute_header_layout

    left = "fleetroll 1.0.0: very long status line with lots of information"
    right = "fqdn=example.com, hosts=100, updated=5m ago"
    usable_width = 50
    result = compute_header_layout(left, right, usable_width)
    assert result == 2


def test_header_layout_exactly_fits():
    """Exactly fits (left + 1 + right == usable_width) uses one line."""
    from fleetroll.commands.monitor.types import compute_header_layout

    left = "a" * 20
    right = "b" * 29
    usable_width = 50  # 20 + 1 + 29 = 50
    result = compute_header_layout(left, right, usable_width)
    assert result == 1


def test_header_layout_narrow_terminal():
    """Extremely narrow terminal uses two lines."""
    from fleetroll.commands.monitor.types import compute_header_layout

    left = "fleetroll 1.0.0"
    right = "hosts=5"
    usable_width = 20  # Too narrow for both
    result = compute_header_layout(left, right, usable_width)
    assert result == 2


def test_os_column_ok_record():
    """Test OS column shows abbreviated os_type for OK records."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "os_type": "Linux",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": "1768983854"},
            "uptime_s": 3600,
        },
    }
    values = build_row_values("host1", record, last_ok=record)
    assert values["os"] == "L"


def test_os_column_darwin():
    """Test OS column shows M for macOS/Darwin hosts."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_osx_1400_r8",
            "os_type": "Darwin",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": "1768983854"},
            "uptime_s": 3600,
        },
    }
    values = build_row_values("host1", record, last_ok=record)
    assert values["os"] == "M"


def test_os_column_unknown_host():
    """Test OS column shows ? for unknown hosts."""
    values = build_row_values("host1", None)
    assert values["os"] == "?"


def test_os_column_failed_host():
    """Test OS column shows - for failed hosts."""
    failed_record = {
        "ok": False,
        "ts": "2026-01-21T21:52:57+00:00",
        "error": "SSH connection failed",
    }
    values = build_row_values("host1", failed_record)
    assert values["os"] == "-"


def test_os_column_missing_in_observed():
    """Test OS column shows - when os_type is missing from observed."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": "1768983854"},
            "uptime_s": 3600,
        },
    }
    values = build_row_values("host1", record, last_ok=record)
    assert values["os"] == "-"


def test_os_column_windows():
    """Test OS column shows W for Windows hosts."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "test_role",
            "os_type": "Windows",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": "1768983854"},
            "uptime_s": 3600,
        },
    }
    values = build_row_values("host1", record, last_ok=record)
    assert values["os"] == "W"


def test_os_column_unknown_os_type():
    """Test OS column shows first letter for unknown OS types."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "test_role",
            "os_type": "FreeBSD",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": "1768983854"},
            "uptime_s": 3600,
        },
    }
    values = build_row_values("host1", record, last_ok=record)
    assert values["os"] == "F"


def test_os_column_in_columns_list():
    """Test that os column appears in compute_columns_and_widths output."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "os_type": "Linux",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {"mtime_epoch": "1768983854"},
            "uptime_s": 3600,
        },
    }
    hosts = ["host1"]
    latest = {hosts[0]: record}
    latest_ok = {hosts[0]: record}
    columns, widths = compute_columns_and_widths(
        hosts=hosts,
        latest=latest,
        latest_ok=latest_ok,
        max_width=0,
        cap_widths=False,
        sep_len=3,
    )
    assert "os" in columns
    assert "os" in widths
    assert widths["os"] >= len("OS")  # At least header width
    assert widths["os"] >= len("L")  # At least data width (single char)


def test_cycle_os_filter():
    """Test OS filter cycling: None -> L -> M -> W -> None."""
    from fleetroll.commands.monitor.types import cycle_os_filter

    assert cycle_os_filter(None) == "L"
    assert cycle_os_filter("L") == "M"
    assert cycle_os_filter("M") == "W"
    assert cycle_os_filter("W") is None


def test_os_filter_label():
    """Test OS filter label conversion."""
    from fleetroll.commands.monitor.types import os_filter_label

    assert os_filter_label("L") == "Linux"
    assert os_filter_label("M") == "macOS"
    assert os_filter_label("W") == "Windows"
    assert os_filter_label(None) is None


def test_color_mapping_stable_across_subsets():
    """Color for a value should not change when other values are removed."""
    from fleetroll.commands.monitor.colors import build_color_mapping

    full = {"alpha-bravo", "charlie-delta", "echo-foxtrot"}
    subset = {"alpha-bravo", "echo-foxtrot"}  # charlie-delta filtered out
    full_map = build_color_mapping(full, total_capacity=34, seed=0)
    subset_map = build_color_mapping(subset, total_capacity=34, seed=0)

    # This test documents that build_color_mapping is position-dependent.
    # When charlie-delta is removed, echo-foxtrot shifts from position 2 to 1,
    # changing its color index. This is expected behavior for the algorithm.
    # The fix is at the call site: draw_screen() must pass the full host list
    # to _prepare_categorical_colors() to keep colors stable during filtering.
    assert full_map["echo-foxtrot"] != subset_map["echo-foxtrot"]


# ---------------------------------------------------------------------------
# compute_visible_columns
# ---------------------------------------------------------------------------


def _simple_widths(cols: list[str], width: int = 5) -> dict[str, int]:
    """Build a widths dict where every column has the same fixed width."""
    return dict.fromkeys(cols, width)


def test_compute_visible_columns_all_fit() -> None:
    """All columns visible when terminal is wide enough."""
    all_cols = ["host", "a", "b", "c"]
    widths = _simple_widths(all_cols, width=5)
    # host(5) + " | "(3) + a(5) + " | "(3) + b(5) + " | "(3) + c(5) = 29, usable=60
    columns, indicator, col_offset, max_col_offset = compute_visible_columns(
        all_cols, widths=widths, usable_width=60, col_offset=0
    )
    assert columns == ["host", "a", "b", "c"]
    assert indicator == ""
    assert max_col_offset == 0
    assert col_offset == 0


def test_compute_visible_columns_some_hidden() -> None:
    """Only a subset of scrollable columns visible on narrow terminal."""
    all_cols = ["host", "a", "b", "c"]
    # host=10, each scrollable=5
    widths = {"host": 10, "a": 5, "b": 5, "c": 5}
    # available = usable(30) - host(10) - 3 = 17
    # a(5) + b(3+5=8) = 13 ≤ 17 ✓; c(3+5=8): 13+8=21 > 17 ✗
    columns, indicator, col_offset, max_col_offset = compute_visible_columns(
        all_cols, widths=widths, usable_width=30, col_offset=0
    )
    assert columns == ["host", "a", "b"]
    assert max_col_offset == 1
    assert col_offset == 0
    assert "▶" in indicator
    assert "◀" not in indicator
    assert "1-2/3" in indicator


def test_compute_visible_columns_scrolled_right() -> None:
    """Scrolled to the last position shows only left arrow."""
    all_cols = ["host", "a", "b", "c"]
    widths = {"host": 10, "a": 5, "b": 5, "c": 5}
    columns, indicator, col_offset, max_col_offset = compute_visible_columns(
        all_cols, widths=widths, usable_width=30, col_offset=1
    )
    assert "host" in columns
    assert "a" not in columns
    assert "◀" in indicator
    assert "▶" not in indicator
    assert "2-3/3" in indicator


def test_compute_visible_columns_scrolled_middle() -> None:
    """Scrolled to a middle position shows both arrows."""
    all_cols = ["host", "a", "b", "c", "d"]
    widths = {"host": 10, "a": 5, "b": 5, "c": 5, "d": 5}
    # available = usable(23) - host(10) - 3 = 10
    # a(5) + b(3+5=8): 5+8=13>10, so only a fits at offset=0 → max_col_offset = 3
    # at offset=1: b(5), c(3+5=8): 5+8=13>10, so only b fits → still max_col_offset=3
    # Let's use wider terminal: available = 13: a(5)+b(8)=13≤13 → visible=2, max=4-2=2
    columns, indicator, col_offset, max_col_offset = compute_visible_columns(
        all_cols, widths=widths, usable_width=26, col_offset=1
    )
    assert "host" in columns
    assert max_col_offset > 0
    assert "◀" in indicator
    assert "▶" in indicator


def test_compute_visible_columns_col_offset_clamped() -> None:
    """col_offset beyond max is clamped to max_col_offset."""
    all_cols = ["host", "a", "b", "c"]
    widths = {"host": 10, "a": 5, "b": 5, "c": 5}
    columns, indicator, col_offset, max_col_offset = compute_visible_columns(
        all_cols, widths=widths, usable_width=30, col_offset=99
    )
    assert col_offset == max_col_offset


def test_compute_visible_columns_single_scrollable() -> None:
    """Single scrollable column — no scrolling ever needed."""
    all_cols = ["host", "a"]
    widths = {"host": 5, "a": 5}
    columns, indicator, col_offset, max_col_offset = compute_visible_columns(
        all_cols, widths=widths, usable_width=20, col_offset=0
    )
    assert columns == ["host", "a"]
    assert max_col_offset == 0
    assert indicator == ""


def test_compute_visible_columns_zero_usable_width() -> None:
    """Zero usable width yields only the frozen host column."""
    all_cols = ["host", "a", "b"]
    widths = {"host": 5, "a": 5, "b": 5}
    columns, indicator, col_offset, max_col_offset = compute_visible_columns(
        all_cols, widths=widths, usable_width=0, col_offset=0
    )
    assert columns == ["host"]


# ---------------------------------------------------------------------------
# RowRenderer.compute_row_render_data
# ---------------------------------------------------------------------------


def _make_renderer() -> RowRenderer:
    return RowRenderer(safe_addstr=lambda *a: None, colors=MagicMock())


def test_compute_row_render_data_tc_act_s() -> None:
    """TC_ACT age in seconds is computed from now - last_date_active."""
    import datetime as dt

    renderer = _make_renderer()
    last_active = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)
    result = renderer.compute_row_render_data(
        "host1.example.com",
        latest={},
        latest_ok={},
        tc_data={
            "host1": {
                "ts": last_active.isoformat(),
                "last_date_active": last_active.isoformat(),
            }
        },
        fqdn_suffix=None,
        sha_cache=None,
        github_refs={},
    )
    assert result["tc_act_s"] is not None
    assert abs(result["tc_act_s"] - 7200) < 5  # ~2 hours, allow 5s clock skew


def test_compute_row_render_data_tc_act_s_naive_timestamps() -> None:
    """Naive (no-tz) timestamps are treated as UTC."""
    import datetime as dt

    renderer = _make_renderer()
    last_active = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=30)
    last_active_naive = last_active.replace(tzinfo=None).isoformat()
    result = renderer.compute_row_render_data(
        "host1",
        latest={},
        latest_ok={},
        tc_data={
            "host1": {
                "ts": last_active_naive,
                "last_date_active": last_active_naive,
            }
        },
        fqdn_suffix=None,
        sha_cache=None,
        github_refs={},
    )
    assert result["tc_act_s"] is not None
    assert abs(result["tc_act_s"] - 1800) < 5  # ~30 minutes, allow 5s clock skew


def test_compute_row_render_data_no_tc_data() -> None:
    """Missing TC data yields None for TC fields."""
    renderer = _make_renderer()
    result = renderer.compute_row_render_data(
        "host1",
        latest={},
        latest_ok={},
        tc_data={},
        fqdn_suffix=None,
        sha_cache=None,
        github_refs={},
    )
    assert result["tc_act_s"] is None
    assert result["tc_worker_data"] is None
    assert result["tc_ts_value"] is None
    assert result["tc_task_state"] is None


def test_compute_row_render_data_pp_age_s() -> None:
    """Puppet age is computed as audit_epoch - puppet_last_run_epoch."""
    renderer = _make_renderer()
    # 2024-01-15T12:00:00+00:00 = epoch 1705320000
    host_record = {
        "ts": "2024-01-15T12:00:00+00:00",
        "ok": True,
        "observed": {
            "puppet_last_run_epoch": 1705316400,  # 1h before audit
            "puppet_success": True,
        },
    }
    result = renderer.compute_row_render_data(
        "host1",
        latest={"host1": host_record},
        latest_ok={"host1": host_record},
        tc_data={},
        fqdn_suffix=None,
        sha_cache=None,
        github_refs={},
    )
    assert result["pp_age_s"] == 3600  # 1 hour
    assert result["pp_failed"] is False


def test_compute_row_render_data_pp_failed() -> None:
    """pp_failed is True when puppet_success is False."""
    renderer = _make_renderer()
    host_record = {
        "ts": "2024-01-15T12:00:00+00:00",
        "ok": True,
        "observed": {
            "puppet_last_run_epoch": 1705316400,
            "puppet_success": False,
        },
    }
    result = renderer.compute_row_render_data(
        "host1",
        latest={"host1": host_record},
        latest_ok={"host1": host_record},
        tc_data={},
        fqdn_suffix=None,
        sha_cache=None,
        github_refs={},
    )
    assert result["pp_failed"] is True


def test_compute_row_render_data_no_puppet_epoch() -> None:
    """Missing puppet_last_run_epoch yields pp_age_s=None."""
    renderer = _make_renderer()
    host_record = {
        "ts": "2024-01-15T12:00:00+00:00",
        "ok": True,
        "observed": {},
    }
    result = renderer.compute_row_render_data(
        "host1",
        latest={"host1": host_record},
        latest_ok={},
        tc_data={},
        fqdn_suffix=None,
        sha_cache=None,
        github_refs={},
    )
    assert result["pp_age_s"] is None


def test_compute_row_render_data_returns_host() -> None:
    """Result always includes the host key."""
    renderer = _make_renderer()
    result = renderer.compute_row_render_data(
        "host1.example.com",
        latest={},
        latest_ok={},
        tc_data={},
        fqdn_suffix=None,
        sha_cache=None,
        github_refs={},
    )
    assert result["host"] == "host1.example.com"


# ---------------------------------------------------------------------------
# Note column in build_row_values
# ---------------------------------------------------------------------------


def test_build_row_values_note_column_present() -> None:
    """note key is present in build_row_values result."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "os_type": "Linux",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {},
            "uptime_s": 3600,
        },
    }
    values = build_row_values("host1.example.com", record, last_ok=record)
    assert "note" in values
    assert values["note"] == "-"


def test_build_row_values_note_from_notes_data() -> None:
    """note column shows value from notes_data when present."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "os_type": "Linux",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {},
            "uptime_s": 3600,
        },
    }
    notes_data = {"host1.example.com": "investigating power issue"}
    values = build_row_values("host1.example.com", record, last_ok=record, notes_data=notes_data)
    assert values["note"] == "investigating power issue"


def test_build_row_values_note_column_in_unknown_row() -> None:
    """note column is present in UNK rows (record=None)."""
    values = build_row_values("host1.example.com", None)
    assert "note" in values
    assert values["note"] == "-"


def test_build_row_values_note_in_columns_list() -> None:
    """note column appears in compute_columns_and_widths output."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "gecko_t_linux_talos",
            "os_type": "Linux",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {},
            "uptime_s": 3600,
        },
    }
    hosts = ["host1.example.com"]
    latest = {hosts[0]: record}
    latest_ok = {hosts[0]: record}
    notes_data = {"host1.example.com": "test note for width calculation"}
    columns, widths = compute_columns_and_widths(
        hosts=hosts,
        latest=latest,
        latest_ok=latest_ok,
        max_width=0,
        cap_widths=False,
        sep_len=2,
        notes_data=notes_data,
    )
    assert "note" in columns
    assert "note" in widths
    assert widths["note"] >= len("test note for width calculation")


def test_windows_pp_match_with_pool_data():
    """Windows PP_MATCH uses SHA comparison; puppet_success=None counts as Y."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": True,
            "role": "win116424h2hwref",
            "os_type": "Windows",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {},
            "puppet_success": None,  # Windows never reports this
            "puppet_git_sha": "test_win_pool_sha_match_value_abcxyz",
            "uptime_s": 3600,
        },
    }
    windows_pools = {
        "win11-64-24h2-hw-ref": {"hash": "test_win", "pool_name": "win11-64-24h2-hw-ref"},
    }

    # SHA matches, puppet_success=None -> PP_MATCH=Y
    values = build_row_values("t-nuc12-014", record, last_ok=record, windows_pools=windows_pools)
    assert values["pp_exp"] == "test_wi"
    assert values["pp_match"] == "Y"

    # SHA mismatch -> PP_MATCH=N
    mismatch = dict(record["observed"], puppet_git_sha="other_fake_sha_no_match_value_xyz")
    record2 = dict(record, observed=mismatch)
    values2 = build_row_values("t-nuc12-014", record2, last_ok=record2, windows_pools=windows_pools)
    assert values2["pp_match"] == "N"

    # puppet_success=False with matching SHA -> PP_MATCH=N
    failed = dict(record["observed"], puppet_success=False)
    record3 = dict(record, observed=failed)
    values3 = build_row_values("t-nuc12-014", record3, last_ok=record3, windows_pools=windows_pools)
    assert values3["pp_match"] == "N"


def test_windows_host_puppet_fields_suppressed():
    """Windows hosts show '-' for PP_LAST, PP_EXP, and HEALTHY."""
    record = {
        "ok": True,
        "ts": "2026-01-21T21:52:57+00:00",
        "observed": {
            "role_present": False,
            "os_type": "Windows",
            "override_present": False,
            "override_sha256": None,
            "vault_sha256": None,
            "override_meta": {},
            "puppet_last_run_epoch": 1737496800,
            "puppet_success": True,
            "puppet_git_sha": "test_git_sha_win1",
            "uptime_s": 3600,
        },
    }
    values = build_row_values("win-host1", record, last_ok=record)
    assert values["pp_last"] == "-"
    assert values["pp_exp"] == "-"
    assert values["pp_match"] == "-"
    assert values["healthy"] == "-"


def test_split_stale_suffix_with_suffix() -> None:
    main, stale = _split_stale_suffix("source=file, hosts=5, updated=2m ago [stale]")
    assert main == "source=file, hosts=5, updated=2m ago"
    assert stale == " [stale]"


def test_split_stale_suffix_without_suffix() -> None:
    main, stale = _split_stale_suffix("source=file, hosts=5, updated=2m ago")
    assert main == "source=file, hosts=5, updated=2m ago"
    assert stale == ""


def test_split_stale_suffix_empty_string() -> None:
    main, stale = _split_stale_suffix("")
    assert main == ""
    assert stale == ""


def _make_header_renderer() -> tuple[HeaderRenderer, list[tuple]]:
    """Build a HeaderRenderer with a recording safe_addstr."""
    calls: list[tuple] = []

    def safe_addstr(row: int, col: int, text: str, attr: int) -> None:
        calls.append((row, col, text, attr))

    colors = MagicMock()
    colors.color_enabled = False
    colors.curses_mod = MagicMock()
    colors.attrs.fleetroll_attr = 0
    colors.attrs.header_data_attr = 11
    colors.attrs.column_attr = 0
    colors.attrs.warning_attr = 55
    colors.attrs.stale_attr = 99
    colors.attrs.overrides_badge_attr = 77
    colors.attrs.overrides_hosts_attr = 88
    renderer = HeaderRenderer(safe_addstr=safe_addstr, colors=colors)
    return renderer, calls


def _make_header_info(**kwargs) -> HeaderInfo:
    defaults: dict = {
        "sort_field": "host",
        "show_only_overrides": False,
        "os_filter": None,
        "fqdn_suffix": None,
        "host_source": "hosts.txt",
        "total_hosts": 10,
        "log_size_warnings": [],
        "query_text": "",
    }
    defaults.update(kwargs)
    return HeaderInfo(**defaults)


def test_draw_top_header_stale_indicator_in_output() -> None:
    renderer, calls = _make_header_renderer()
    info = _make_header_info()
    renderer.draw_top_header(
        header_info=info,
        total_pages=1,
        current_page=1,
        scroll_indicator="",
        updated="2m ago",
        usable_width=160,
        data_is_stale=True,
    )
    texts = [text for _, _, text, _ in calls]
    assert any("[stale]" in t for t in texts), f"[stale] not found in: {texts}"


def test_draw_top_header_no_stale_indicator_when_fresh() -> None:
    renderer, calls = _make_header_renderer()
    info = _make_header_info()
    renderer.draw_top_header(
        header_info=info,
        total_pages=1,
        current_page=1,
        scroll_indicator="",
        updated="2m ago",
        usable_width=160,
        data_is_stale=False,
    )
    texts = [text for _, _, text, _ in calls]
    assert not any("[stale]" in t for t in texts), f"Unexpected [stale] in: {texts}"


def test_draw_top_header_stale_uses_stale_attr() -> None:
    renderer, calls = _make_header_renderer()
    info = _make_header_info()
    renderer.draw_top_header(
        header_info=info,
        total_pages=1,
        current_page=1,
        scroll_indicator="",
        updated="2m ago",
        usable_width=160,
        data_is_stale=True,
    )
    stale_calls = [(row, col, text, attr) for row, col, text, attr in calls if "[stale]" in text]
    assert stale_calls, "No call containing [stale] found"
    assert stale_calls[0][3] == 99, f"Expected stale_attr=99, got {stale_calls[0][3]}"


def test_header_shows_source_coverage_and_preserves_warning_when_narrow() -> None:
    renderer, calls = _make_header_renderer()
    renderer.draw_top_header(
        header_info=_make_header_info(host_source="a-very-long-host-list-name.txt"),
        total_pages=1,
        current_page=1,
        scroll_indicator="",
        updated="1m",
        usable_width=65,
        filtered_host_count=2,
        freshness={
            "host": {"status": "stale", "fresh_pct": 70.0},
            "tc": {"status": "no_data", "hosts_fresh": 0},
        },
    )
    assert any(
        text == " [freshness: host 70% tc no data]" and attr == 99 for _, _, text, attr in calls
    )


@pytest.mark.parametrize("width", [80, 200])
@pytest.mark.parametrize(
    ("host_status", "host_pct", "expected_attr"),
    [("fresh", 80.0, 11), ("stale", 79.9, 55), ("no_data", 0.0, 99)],
)
def test_header_freshness_color_matches_source_status(width, host_status, host_pct, expected_attr):
    renderer, calls = _make_header_renderer()
    renderer.draw_top_header(
        header_info=_make_header_info(),
        total_pages=1,
        current_page=1,
        scroll_indicator="",
        updated="1m",
        usable_width=width,
        freshness={
            "host": {"status": host_status, "fresh_pct": host_pct},
            "tc": {"status": "fresh", "fresh_pct": 92.0},
        },
    )
    host = "no data" if host_status == "no_data" else f"{host_pct:g}%"
    assert any(
        text == f" [freshness: host {host} tc 92%]" and attr == expected_attr
        for _, _, text, attr in calls
    )


def test_draw_top_header_overrides_badge_replaces_inline_filter_label() -> None:
    renderer, calls = _make_header_renderer()
    info = _make_header_info(show_only_overrides=True)
    renderer.draw_top_header(
        header_info=info,
        total_pages=1,
        current_page=1,
        scroll_indicator="",
        updated="2m ago",
        usable_width=160,
        filtered_host_count=2,
    )
    texts = [text for _, _, text, _ in calls]
    joined = " ".join(texts)
    assert "filter=overrides" not in joined, f"Old inline label still rendered: {joined}"
    badge_calls = [c for c in calls if c[2] == "[OVERRIDES]" and c[3] == 77]
    assert badge_calls, f"Expected [OVERRIDES] overlay with badge attr 77, got: {calls}"


def test_draw_top_header_overrides_tints_hosts_count() -> None:
    renderer, calls = _make_header_renderer()
    info = _make_header_info(show_only_overrides=True, total_hosts=280)
    renderer.draw_top_header(
        header_info=info,
        total_pages=1,
        current_page=1,
        scroll_indicator="",
        updated="1m",
        usable_width=160,
        filtered_host_count=2,
    )
    hosts_calls = [c for c in calls if c[2] == "hosts=2/280" and c[3] == 88]
    assert hosts_calls, f"Expected hosts=2/280 overlay with attr 88, got: {calls}"


def test_draw_top_header_no_badge_when_overrides_off() -> None:
    renderer, calls = _make_header_renderer()
    info = _make_header_info(show_only_overrides=False)
    renderer.draw_top_header(
        header_info=info,
        total_pages=1,
        current_page=1,
        scroll_indicator="",
        updated="1m",
        usable_width=160,
    )
    texts = [text for _, _, text, _ in calls]
    assert not any("[OVERRIDES]" in t for t in texts), f"Unexpected badge in: {texts}"
    assert not any(attr == 77 for _, _, _, attr in calls)
    assert not any(attr == 88 for _, _, _, attr in calls)
