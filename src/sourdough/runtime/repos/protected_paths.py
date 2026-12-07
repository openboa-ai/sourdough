"""Board-only protected path merge guard for /repo/.sourdough/protected_paths.json (REQ-CONN-05)."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Sequence
from typing import Any

from sourdough.foundation.errors import PolicyDeniedError, ValidationFailedError

PROTECTED_PATHS_CONFIG_FILE = ".sourdough/protected_paths.json"


def parse_protected_paths_config(raw: bytes | None) -> tuple[str, ...]:
    """Parse .sourdough/protected_paths.json; fail closed on malformed JSON (REQ-CONN-05)."""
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


def _glob_matches_path(path: str, pattern: str) -> bool:
    clean = path.lstrip("/")
    if pattern.endswith("/**"):
        prefix = pattern[:-3].rstrip("/")
        return clean == prefix or clean.startswith(f"{prefix}/")
    return fnmatch.fnmatchcase(clean, pattern)


def matches_protected_paths(
    changed_files: Sequence[str], configured_globs: Sequence[str]
) -> tuple[str, ...]:
    """Return changed files requiring Board-only merge approval (REQ-CONN-05)."""
    patterns = (PROTECTED_PATHS_CONFIG_FILE, *configured_globs)
    matched = [
        p.lstrip("/")
        for p in changed_files
        if any(_glob_matches_path(p, pat) for pat in patterns)
    ]
    return tuple(dict.fromkeys(matched))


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
