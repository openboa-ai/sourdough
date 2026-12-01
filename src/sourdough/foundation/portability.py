"""Read-only Desk portability classification and leak auditing (Tier 0 foundation).

Classifies every file inside an employee's private Desk into one of three portability tiers
for future team/agent export readiness without modifying the filesystem:

- ``PORTABLE``: ``AGENTS.md`` and projected ``skills/<slug>/SKILL.md``
- ``OPT_IN_CURATED``: ``MEMORY.md`` and curated ``memory/{topics,tasks,procedures}/*.md``
- ``NEVER_EXPORT``: daily episodic logs (``memory/YYYY-MM-DD.md``), ``.harness/**``, and any
  unclassified or scratch files (fail-closed default).
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from ..errors import DomainRefused
from .fs_guard import normalize_relpath_parts, read_regular_bytes_nolock
from .scrubbing import scrub_secret_patterns

PortabilityTier = Literal["PORTABLE", "OPT_IN_CURATED", "NEVER_EXPORT"]

_CURATED_BUCKETS = frozenset({"topics", "tasks", "procedures"})
_SKILL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_MD_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\.md$")
_DAILY_LOG_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")

# Host absolute paths that would break portability across machines or disclose local topology.
_HOST_ABS_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s\"'(\[,:=]))"
    r"(?:"
    r"/(?:Users|home|Volumes|private/var|var/folders|tmp|opt/homebrew|root)/[^\s\"')\]}>]+"
    r"|[A-Za-z]:\\[^\s\"')\]}>]+"
    r"|/(?:[^\s\"'/]+/)*(?:desks|\.desk|\.harness)/[^\s\"')\]}>]+"
    r")"
)
_PRIVATE_DESK_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(?:"
    r"memory/\d{4}-\d{2}-\d{2}\.md"
    r"|\.harness/(?:(?:sessions|logs|scratch|versions|runtime)/[A-Za-z0-9][A-Za-z0-9._/-]*|[A-Za-z0-9][A-Za-z0-9._-]*\.json)"
    r")"
)

MAX_AUDIT_FILE_BYTES = 1_048_576


def classify_desk_relpath(relpath: str) -> PortabilityTier:
    """Classify a Desk-relative POSIX path into PORTABLE, OPT_IN_CURATED, or NEVER_EXPORT."""
    norm, parts = normalize_relpath_parts(relpath)
    if norm == "AGENTS.md":
        return "PORTABLE"
    if (
        len(parts) == 3
        and parts[0] == "skills"
        and _SKILL_SLUG_RE.fullmatch(parts[1]) is not None
        and parts[2] == "SKILL.md"
    ):
        return "PORTABLE"
    if norm == "MEMORY.md":
        return "OPT_IN_CURATED"
    if (
        len(parts) == 3
        and parts[0] == "memory"
        and parts[1] in _CURATED_BUCKETS
        and _SAFE_MD_NAME_RE.fullmatch(parts[2]) is not None
    ):
        return "OPT_IN_CURATED"
    if (
        len(parts) == 2
        and parts[0] == "memory"
        and _DAILY_LOG_RE.fullmatch(parts[1]) is not None
    ):
        return "NEVER_EXPORT"
    if parts[0] == ".harness":
        return "NEVER_EXPORT"
    return "NEVER_EXPORT"


def _collect_host_prefixes(
    desk_root: Path,
    store_dir: Path | None,
) -> list[str]:
    prefixes: list[str] = []
    for base in (desk_root, store_dir):
        if base is None:
            continue
        for variant in (str(base.resolve()), str(base.absolute())):
            clean = variant.rstrip("/")
            if clean and clean not in prefixes:
                prefixes.append(clean)
    prefixes.sort(key=len, reverse=True)
    return prefixes


def audit_desk_portability(
    desk_root: Path,
    *,
    store_dir: Path | None = None,
    scrub_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Read-only portability audit over an employee's Desk directory.

    Categorizes every entry into ``PORTABLE``, ``OPT_IN_CURATED``, or ``NEVER_EXPORT`` and
    inspects export-eligible files (``PORTABLE`` and ``OPT_IN_CURATED``) for symlinks/hardlinks,
    host absolute path leaks, private ``.harness``/daily-log references, and unredacted secrets.
    Never creates, modifies, or deletes any file on disk.
    """
    abs_root = desk_root.absolute()
    files: dict[PortabilityTier, list[str]] = {
        "PORTABLE": [],
        "OPT_IN_CURATED": [],
        "NEVER_EXPORT": [],
    }
    findings: list[dict[str, Any]] = []

    if not abs_root.exists():
        return {
            "desk_root": str(abs_root),
            "clean": True,
            "counts": {k: 0 for k in files},
            "files": files,
            "findings": findings,
        }

    root_info = os.lstat(abs_root)
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise DomainRefused(f"Desk root must be a non-symlink directory: {abs_root}")

    host_prefixes = _collect_host_prefixes(abs_root, store_dir)

    for dirpath, dirnames, filenames in os.walk(abs_root, followlinks=False):
        cur_dir = Path(dirpath)
        dirnames.sort()
        filenames.sort()

        # Check symlinked subdirectories without traversing into them.
        kept_dirs: list[str] = []
        for dname in dirnames:
            sub = cur_dir / dname
            rel = sub.relative_to(abs_root).as_posix()
            if sub.is_symlink():
                tier = classify_desk_relpath(rel)
                if tier in ("PORTABLE", "OPT_IN_CURATED") or dname in (
                    "skills",
                    "memory",
                ):
                    findings.append(
                        {
                            "relpath": rel,
                            "tier": tier,
                            "code": "symlink_directory",
                            "detail": "Symlinked directory inside Desk cannot be exported safely",
                        }
                    )
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            fpath = cur_dir / fname
            rel = fpath.relative_to(abs_root).as_posix()
            try:
                tier = classify_desk_relpath(rel)
            except DomainRefused:
                tier = "NEVER_EXPORT"
            files[tier].append(rel)

            if tier == "NEVER_EXPORT":
                continue

            try:
                linfo = os.lstat(fpath)
            except OSError as exc:
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "unreadable_file",
                        "detail": f"Cannot stat file: {type(exc).__name__}",
                    }
                )
                continue

            if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "symlink_or_non_regular",
                        "detail": "Export-eligible Desk entry must be a regular non-symlink file",
                    }
                )
                continue

            if linfo.st_nlink > 1:
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "hardlink_detected",
                        "detail": "Export-eligible Desk file must not be hard-linked",
                    }
                )
                continue

            try:
                raw_bytes, _st = read_regular_bytes_nolock(
                    fpath,
                    label=rel,
                    max_bytes=MAX_AUDIT_FILE_BYTES,
                )
                text = raw_bytes.decode("utf-8")
            except (DomainRefused, UnicodeDecodeError) as exc:
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "unreadable_or_non_utf8",
                        "detail": f"Failed to read UTF-8 text: {type(exc).__name__}",
                    }
                )
                continue

            # 1. Host absolute path / local topology leak check.
            leaked_prefix = any(prefix in text for prefix in host_prefixes)
            if leaked_prefix or _HOST_ABS_PATH_RE.search(text):
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "host_path_leak",
                        "detail": "Contains host-specific absolute filesystem path",
                    }
                )

            # 2. Private daily-log / .harness reference leak check in exportable files.
            if _PRIVATE_DESK_REF_RE.search(text):
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "private_reference_leak",
                        "detail": "References NEVER_EXPORT daily memory log or .harness state",
                    }
                )

            # 3. Secret / credential leak check (never echo the raw secret into findings).
            scrubbed = scrub_secret_patterns(text)
            if scrub_fn is not None:
                scrubbed = scrub_fn(scrubbed)
            if scrubbed != text:
                findings.append(
                    {
                        "relpath": rel,
                        "tier": tier,
                        "code": "secret_leak",
                        "detail": "Contains credential or secret pattern requiring redaction",
                    }
                )

    for bucket in files.values():
        bucket.sort()

    return {
        "desk_root": str(abs_root),
        "clean": len(findings) == 0,
        "counts": {tier: len(paths) for tier, paths in files.items()},
        "files": files,
        "findings": findings,
    }


__all__ = [
    "MAX_AUDIT_FILE_BYTES",
    "PortabilityTier",
    "audit_desk_portability",
    "classify_desk_relpath",
]
