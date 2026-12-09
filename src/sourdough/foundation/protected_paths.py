"""Shared Tier-0 Board-only protected path matcher for /repo/.sourdough/protected_paths.json."""

from __future__ import annotations

import fnmatch
import json
import posixpath
from collections.abc import Sequence
from typing import Any

from sourdough.foundation.errors import PolicyDeniedError, ValidationFailedError

PROTECTED_PATHS_CONFIG_FILE = ".sourdough/protected_paths.json"
ORACLE_PATH_GLOB = ".sourdough/oracles/**"
ORACLE_PATH_PREFIX = ".sourdough/oracles/"
DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    "CHARTER.md",
    ".sourdough/checks.json",
    PROTECTED_PATHS_CONFIG_FILE,
    ORACLE_PATH_GLOB,
)


def parse_protected_paths_config(raw: bytes | None) -> tuple[str, ...]:
    """Parse .sourdough/protected_paths.json; fail closed on malformed JSON."""
    if raw is None:
        return ()
    try:
        parsed: Any = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationFailedError(
            f"Malformed {PROTECTED_PATHS_CONFIG_FILE}: {exc}",
            hint="Fix JSON syntax in .sourdough/protected_paths.json via Board commit.",
        ) from exc
    if not isinstance(parsed, dict):
        raise ValidationFailedError(f"{PROTECTED_PATHS_CONFIG_FILE} must be a JSON object.")
    globs = parsed.get("board_only_merge", [])
    if not isinstance(globs, list) or not all(isinstance(g, str) and g.strip() for g in globs):
        raise ValidationFailedError(
            f"{PROTECTED_PATHS_CONFIG_FILE} 'board_only_merge' must be a list of path globs."
        )
    return tuple(g.strip().lstrip("/") for g in globs)


def _normalize_rel_path(path: str) -> str:
    stripped = path.strip().lstrip("/")
    if not stripped:
        return ""
    norm = posixpath.normpath(stripped)
    return "" if norm == "." else norm


def glob_matches_path(path: str, pattern: str) -> bool:
    """Segment-aware POSIX glob matcher supporting '**' across 0+ directory segments."""
    clean_path = _normalize_rel_path(path)
    clean_pat = pattern.strip().lstrip("/")
    if not clean_path or not clean_pat:
        return False
    path_parts = [p for p in clean_path.split("/") if p]
    pat_parts = [p for p in clean_pat.split("/") if p]
    n_pat = len(pat_parts)
    n_path = len(path_parts)
    dp = [[False] * (n_path + 1) for _ in range(n_pat + 1)]
    dp[0][0] = True
    for i in range(1, n_pat + 1):
        if pat_parts[i - 1] == "**":
            dp[i][0] = dp[i - 1][0]
    for i in range(1, n_pat + 1):
        seg = pat_parts[i - 1]
        for j in range(1, n_path + 1):
            if seg == "**":
                dp[i][j] = dp[i - 1][j] or dp[i][j - 1]
            elif fnmatch.fnmatchcase(path_parts[j - 1], seg):
                dp[i][j] = dp[i - 1][j - 1]
    return dp[n_pat][n_path]


def matches_protected_paths(
    changed_files: Sequence[str], configured_globs: Sequence[str]
) -> tuple[str, ...]:
    """Return changed files requiring Board-only merge approval."""
    patterns = (*DEFAULT_PROTECTED_PATHS, *configured_globs)
    matched = [
        _normalize_rel_path(p)
        for p in changed_files
        if any(glob_matches_path(p, pat) for pat in patterns)
    ]
    return tuple(dict.fromkeys(m for m in matched if m))


def enforce_protected_paths_on_merge(
    changed_files: Sequence[str], raw_config: bytes | None, *, is_board: bool
) -> None:
    """Deny non-Board merges touching protected paths (peer-collusion defense)."""
    if is_board:
        return
    globs = parse_protected_paths_config(raw_config)
    blocked = matches_protected_paths(changed_files, globs)
    if blocked:
        raise PolicyDeniedError(
            f"Board-only protected paths cannot be merged by agents: {', '.join(blocked)}.",
            hint="Propose this branch and request Board approval to merge.",
        )


def is_oracle_path(path: str) -> bool:
    """Return True iff path points inside Board-only held-out verification oracles."""
    clean = _normalize_rel_path(path)
    if not clean:
        return False
    return (
        clean == ".sourdough/oracles"
        or clean.startswith(ORACLE_PATH_PREFIX)
        or glob_matches_path(clean, ORACLE_PATH_GLOB)
    )


def enforce_oracle_read_wall(path: str, *, is_board: bool) -> None:
    """Enforce Two-Way Information Wall: non-Board actors cannot read .sourdough/oracles/**."""
    if not is_board and is_oracle_path(path):
        rel = _normalize_rel_path(path)
        raise PolicyDeniedError(
            f"Held-out oracle path '{rel}' is unreadable by non-Board actors.",
            hint="Oracles under '.sourdough/oracles/**' execute only inside Plane 1 verification.",
        )


def enforce_oracle_write_wall(paths: Sequence[str], *, is_board: bool) -> None:
    """Enforce Two-Way Information Wall: non-Board actors cannot mutate .sourdough/oracles/**."""
    if is_board:
        return
    blocked = [m for p in paths if is_oracle_path(p) and (m := _normalize_rel_path(p))]
    if blocked:
        raise PolicyDeniedError(
            f"Held-out oracle path(s) cannot be modified by non-Board actors: "
            f"{', '.join(dict.fromkeys(blocked))}.",
            hint="Only Board operators may author or update '.sourdough/oracles/**'.",
        )


__all__ = [
    "DEFAULT_PROTECTED_PATHS",
    "ORACLE_PATH_GLOB",
    "ORACLE_PATH_PREFIX",
    "PROTECTED_PATHS_CONFIG_FILE",
    "enforce_oracle_read_wall",
    "enforce_oracle_write_wall",
    "enforce_protected_paths_on_merge",
    "glob_matches_path",
    "is_oracle_path",
    "matches_protected_paths",
    "parse_protected_paths_config",
]
