"""Pure `.sourdough/checks.json` parser shared by Plane 1 verification gates (REQ-CW3-02)."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Sequence
from dataclasses import dataclass

from sourdough.foundation.errors import ValidationFailedError

CHECKS_MANIFEST_FILE = ".sourdough/checks.json"
DEFAULT_CHECK_TIMEOUT_SECONDS = 60.0
MAX_CHECK_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True, slots=True)
class RepoCheckSpec:
    """Validated check declaration loaded from default_branch:.sourdough/checks.json."""

    name: str
    argv: tuple[str, ...]
    cwd_rel: str = "."
    timeout_seconds: float = DEFAULT_CHECK_TIMEOUT_SECONDS
    paths_glob: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RepoChecksManifest:
    """Parsed `.sourdough/checks.json` manifest including merge-gate enforcement flag."""

    require_verification_for_merge: bool = False
    checks: tuple[RepoCheckSpec, ...] = ()


def parse_checks_manifest(raw: bytes | None) -> RepoChecksManifest:
    """Parse `.sourdough/checks.json` strictly (fail-closed on malformed JSON or argv)."""
    if raw is None or not raw.strip():
        return RepoChecksManifest()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationFailedError(f"Malformed {CHECKS_MANIFEST_FILE}: {exc}") from None
    if not isinstance(parsed, dict) or parsed.get("schema_version") != 1:
        raise ValidationFailedError(f"{CHECKS_MANIFEST_FILE} requires schema_version == 1.")
    require_merge = parsed.get("require_verification_for_merge", False)
    if not isinstance(require_merge, bool):
        raise ValidationFailedError(
            f"{CHECKS_MANIFEST_FILE} field 'require_verification_for_merge' must be a boolean."
        )
    raw_checks = parsed.get("checks")
    if not isinstance(raw_checks, list):
        raise ValidationFailedError(f"{CHECKS_MANIFEST_FILE} requires a 'checks' array.")
    specs: list[RepoCheckSpec] = []
    for idx, item in enumerate(raw_checks):
        specs.append(_parse_check_spec(item, idx))
    return RepoChecksManifest(
        require_verification_for_merge=require_merge,
        checks=tuple(specs),
    )


def _parse_check_spec(item: object, idx: int) -> RepoCheckSpec:
    if not isinstance(item, dict):
        raise ValidationFailedError(f"Check #{idx} in {CHECKS_MANIFEST_FILE} must be an object.")
    name = str(item.get("name") or "").strip()
    if not name:
        raise ValidationFailedError(f"Check #{idx} in {CHECKS_MANIFEST_FILE} requires 'name'.")
    raw_argv = item.get("argv")
    if (
        not isinstance(raw_argv, list)
        or not raw_argv
        or not all(isinstance(arg, str) and arg for arg in raw_argv)
    ):
        raise ValidationFailedError(f"Check '{name}' requires non-empty string list 'argv'.")
    cwd_rel = str(item.get("cwd_rel") or ".").strip() or "."
    if cwd_rel.startswith("/") or ".." in cwd_rel.split("/"):
        raise ValidationFailedError(f"Check '{name}' cwd_rel '{cwd_rel}' escapes repository root.")
    raw_timeout = item.get("timeout_seconds", DEFAULT_CHECK_TIMEOUT_SECONDS)
    if (
        not isinstance(raw_timeout, (int, float))
        or isinstance(raw_timeout, bool)
        or raw_timeout <= 0
    ):
        raise ValidationFailedError(f"Check '{name}' timeout_seconds must be > 0.")
    raw_globs = item.get("paths_glob") or []
    if not isinstance(raw_globs, list) or not all(isinstance(g, str) for g in raw_globs):
        raise ValidationFailedError(f"Check '{name}' paths_glob must be a string list.")
    return RepoCheckSpec(
        name=name,
        argv=tuple(raw_argv),
        cwd_rel=cwd_rel,
        timeout_seconds=min(float(raw_timeout), MAX_CHECK_TIMEOUT_SECONDS),
        paths_glob=tuple(raw_globs),
    )


def matches_check_paths(globs: Sequence[str], changed_files: Sequence[str]) -> bool:
    """Return True when a check applies to the changed files set."""
    if not globs:
        return True
    if not changed_files:
        return False
    for path in changed_files:
        for pat in globs:
            if fnmatch.fnmatch(path, pat):
                return True
            if pat.endswith("/**") and path.startswith(pat[:-3] + "/"):
                return True
    return False


__all__ = [
    "CHECKS_MANIFEST_FILE",
    "RepoCheckSpec",
    "RepoChecksManifest",
    "matches_check_paths",
    "parse_checks_manifest",
]
