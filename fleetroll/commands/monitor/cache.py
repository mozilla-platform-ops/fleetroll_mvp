"""SHA info caching for monitor display."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from os.path import commonprefix
from pathlib import Path


def override_configuration_key(content: str) -> str | None:
    """Fingerprint complete literal settings, never executing shell content.

    Ignore comments, assignment order, whitespace and literal quote style.
    Preserve all variables and export flags. Unsupported shell syntax or repeated
    assignments make equivalence unknown, rather than silently dropping content.
    """
    assignment = re.compile(
        r"[ \t]*(?P<export>export[ \t]+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)="
        r"(?:'(?P<single>[^'\n]*)'|\"(?P<double>[^\"\n$`\\]*)\""
        r"|(?P<bare>[^\s'\"$`\\;|&<>()~{}]*))"
        r"(?:[ \t]+#[^\n]*)?[ \t]*"
    )
    settings: dict[str, tuple[str, bool]] = {}
    for line in content.split("\n"):
        if not line.strip(" \t") or line.lstrip(" \t").startswith("#"):
            continue
        match = assignment.fullmatch(line)
        if match is None or match["name"] in settings:
            return None
        value = next(
            match[name] for name in ("single", "double", "bare") if match[name] is not None
        )
        settings[match["name"]] = (value, match["export"] is not None)
    canonical = json.dumps(settings, sort_keys=True, ensure_ascii=True)
    return "settings:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _literal_assignment(content: str, *, name: str) -> str | None:
    """Read a literal shell assignment without evaluating shell expressions."""
    pattern = (
        rf"^[ \t]*(?:export[ \t]+)?{re.escape(name)}="
        r"(?:'([^'\n]*)'|\"([^\"\n$`\\]*)\"|([^\s'\"$`\\;|&<>()]+))"
        r"(?:[ \t]+#[^\n]*)?[ \t]*$"
    )
    match = re.search(pattern, content, re.MULTILINE)
    if match is None:
        return None
    return next(value for value in match.groups() if value is not None) or None


def parse_override_file(path: Path) -> dict[str, str | None] | None:
    """Parse override file to extract user/branch/repo/worker-pool info.

    Args:
        path: Path to override file

    Returns:
        Dict with "user", "repo", "branch", and "worker_type_override" keys,
        or None on error. User and repo will be None if repo is not a GitHub
        URL. worker_type_override will be None if the file has no active
        (uncommented) WORKER_TYPE_OVERRIDE line.
    """
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None

    return parse_override_content(content)


def parse_override_content(content: str) -> dict[str, str | None] | None:
    """Parse already-read bytes so callers can bind intent to a verified hash."""

    # Extract PUPPET_REPO and PUPPET_BRANCH
    repo_url = _literal_assignment(content, name="PUPPET_REPO")
    branch = _literal_assignment(content, name="PUPPET_BRANCH")

    worker_type_override = _literal_assignment(content, name="WORKER_TYPE_OVERRIDE")
    if not branch and not worker_type_override:
        return None

    # Extract username and repo name from GitHub URL if available
    # e.g., https://github.com/rcurranmoz/ronin_puppet.git -> rcurranmoz, ronin_puppet
    user = None
    repo_name = None
    if repo_url:
        user_match = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", repo_url)
        if user_match:
            user = user_match.group(1)
            repo_name = user_match.group(2)

    return {
        "user": user,
        "repo": repo_name,
        "branch": branch,
        "worker_type_override": worker_type_override,
    }


def find_vault_symlink(sha256: str, vault_dir: Path) -> str | None:
    """Find symlink name pointing to the given SHA.

    Args:
        sha256: Full SHA256 hash or first 12 characters
        vault_dir: Directory containing vault files and symlinks

    Returns:
        Symlink name or None if not found
    """
    if not vault_dir.exists():
        return None

    # Use first 12 chars for comparison (matches display format)
    sha_prefix = sha256[:12]

    try:
        for item in vault_dir.iterdir():
            if item.is_symlink():
                try:
                    target = item.readlink()
                    # Target might be relative or just the filename
                    target_name = target.name if hasattr(target, "name") else str(target)
                    if target_name.startswith(sha_prefix):
                        return item.name
                except (OSError, ValueError):
                    continue
    except OSError:
        return None

    return None


def abbreviate_checksum(checksum: str, *, known: Iterable[str]) -> str:
    """Use four characters, eight on collision, then the shortest unique prefix."""
    length = 4
    for other in known:
        if other[:length] != checksum[:length]:
            continue
        if checksum.startswith(other) or other.startswith(checksum):
            continue
        length = max(8, length, len(commonprefix((checksum, other))) + 1)
    return checksum[:length]


class ShaInfoCache:
    """Cache for SHA256 to human-readable info mappings."""

    def __init__(self, overrides_dir: Path, vault_dir: Path) -> None:
        """Initialize cache with directory paths.

        Args:
            overrides_dir: Directory containing override files
            vault_dir: Directory containing vault files and symlinks
        """
        self.overrides_dir = overrides_dir
        self.vault_dir = vault_dir
        self.override_cache: dict[str, dict[str, str | None]] = {}
        self.override_checksums: set[str] = set()
        self.vault_cache: dict[str, str] = {}
        self.vault_checksums: set[str] = set()
        self.git_checksums: set[str] = set()
        self.override_color_keys: dict[str, str] = {}

    def get_override_color_key(self, sha256: str) -> str:
        """Group proven equivalent files; retain checksum identity when unknown.

        Cached override files are immutable and named by full or 12-character
        checksums. Missing files are retried so a later gather can supply them.
        """
        if sha256 in self.override_color_keys:
            return self.override_color_keys[sha256]
        fallback = "checksum:" + sha256
        for name in dict.fromkeys((sha256, sha256[:12])):
            try:
                content = (self.overrides_dir / name).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            key = override_configuration_key(content) or fallback
            self.override_color_keys[sha256] = key
            return key
        return fallback

    def load_all(self) -> None:
        """Pre-populate caches by scanning directories."""
        # Load override files
        if self.overrides_dir.exists():
            try:
                for item in self.overrides_dir.iterdir():
                    if item.is_file():
                        sha = item.name
                        if not item.is_symlink():
                            self.override_checksums.add(sha)
                        info = parse_override_file(item)
                        if info:
                            self.override_cache[sha] = info
            except OSError:
                pass

        # Load vault symlinks
        if self.vault_dir.exists():
            try:
                for item in self.vault_dir.iterdir():
                    if item.is_file() and not item.is_symlink():
                        self.vault_checksums.add(item.name)
                    if item.is_symlink():
                        try:
                            target = item.readlink()
                            target_name = target.name if hasattr(target, "name") else str(target)
                            self.vault_checksums.add(target_name)
                            # Store by full SHA name and 12-char prefix
                            self.vault_cache[target_name] = item.name
                            if len(target_name) >= 12:
                                self.vault_cache[target_name[:12]] = item.name
                        except (OSError, ValueError):
                            continue
            except OSError:
                pass

    def register_override_checksums(self, checksums: Iterable[str]) -> None:
        """Remember observed checksums independently of filtering or cached metadata."""
        self.override_checksums.update(checksum for checksum in checksums if checksum)

    def abbreviate_override(self, checksum: str) -> str:
        """Use at least four characters, extending against the known inventory.

        Stored 12-character filenames and full observed checksums can name the
        same override; prefix aliases do not count as a second identity.
        """
        self.override_checksums.add(checksum)
        return abbreviate_checksum(
            checksum, known=self.override_checksums | self.override_cache.keys()
        )

    def register_vault_checksums(self, checksums: Iterable[str]) -> None:
        """Remember vault identities independently of view filtering."""
        self.vault_checksums.update(checksum for checksum in checksums if checksum)

    def abbreviate_vault(self, checksum: str) -> str:
        """Abbreviate against vault identities independently of override identities."""
        self.vault_checksums.add(checksum)
        return abbreviate_checksum(checksum, known=self.vault_checksums | self.vault_cache.keys())

    def get_override_info(self, sha256: str) -> str:
        """Get human-readable override info for a SHA.

        Args:
            sha256: Full SHA256 hash

        Returns:
            Branch name or "-" if not found
        """
        if not sha256:
            return "-"

        # Check cache with full SHA and 12-char prefix
        sha_prefix = sha256[:12]
        info = self.override_cache.get(sha256) or self.override_cache.get(sha_prefix)

        if not info:
            # Try on-demand lookup
            override_file = self.overrides_dir / sha_prefix
            if override_file.exists():
                info = parse_override_file(override_file)
                if info:
                    self.override_cache[sha_prefix] = info

        return (info.get("branch") if info else None) or "-"

    def abbreviate_worker_type(self, worker_type: str) -> str:
        """Use a unique hyphen-delimited suffix among known override settings."""
        known = {info.get("worker_type_override") for info in self.override_cache.values()}
        parts = worker_type.split("-")
        for count in range(1, len(parts)):
            suffix = "-".join(parts[-count:])
            if all(
                other == worker_type
                or not other
                or (not other.endswith("-" + suffix) and other != suffix)
                for other in known
            ):
                return "…-" + suffix
        return worker_type

    def get_override_details(self, sha256: str) -> dict[str, str | None] | None:
        """Get full override details (user, repo, branch) for a SHA.

        Args:
            sha256: Full SHA256 hash

        Returns:
            Dict with "user", "repo", and "branch" keys, or None if not found
        """
        if not sha256:
            return None

        # Check cache with full SHA and 12-char prefix
        sha_prefix = sha256[:12]
        info = self.override_cache.get(sha256) or self.override_cache.get(sha_prefix)

        if not info:
            # Try on-demand lookup
            for name in dict.fromkeys((sha256, sha_prefix)):
                info = parse_override_file(self.overrides_dir / name)
                if info:
                    self.override_cache[name] = info
                    break

        return info

    def get_vault_info(self, sha256: str) -> str:
        """Get human-readable vault info (symlink name) for a SHA.

        Args:
            sha256: Full SHA256 hash

        Returns:
            Symlink name or "-" if not found
        """
        if not sha256:
            return "-"

        # Check cache with full SHA and 12-char prefix
        sha_prefix = sha256[:12]
        symlink = self.vault_cache.get(sha256) or self.vault_cache.get(sha_prefix)

        if not symlink:
            # Try on-demand lookup
            symlink = find_vault_symlink(sha_prefix, self.vault_dir)
            if symlink:
                self.vault_cache[sha_prefix] = symlink

        return symlink or "-"
