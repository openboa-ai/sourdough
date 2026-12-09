"""Pure `.sourdough/checks.json` parser shared by Plane 1 verification gates."""

from __future__ import annotations

import fnmatch
import json
import pathlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.protected_paths import ORACLE_PATH_PREFIX, is_oracle_path

CHECKS_MANIFEST_FILE = ".sourdough/checks.json"
DEFAULT_CHECK_TIMEOUT_SECONDS = 60.0
MAX_CHECK_TIMEOUT_SECONDS = 300.0
_MAX_ORACLE_CLUSTERS = 10
_SAFE_PY_BOOL_FLAGS = frozenset("BEIOPSbdqsuv")
_ORACLE_PREFIXES = (".sourdough/oracles/", "/repo/.sourdough/oracles/")


@dataclass(frozen=True, slots=True)
class IsolatedPythonOracleCmd:
    """Validated Python oracle command eligible for unlink-before-exec source isolation."""

    interpreter: str
    py_flags: tuple[str, ...]
    script_rel: str
    script_args: tuple[str, ...]
    cwd_in_oracles: bool


def _strip_dot_slash(raw: str) -> str:
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def _oracle_cwd_rel(cwd_rel: str) -> str | None:
    clean = _strip_dot_slash(cwd_rel.strip()).strip("/")
    if clean == ".sourdough/oracles":
        return ""
    if clean.startswith(".sourdough/oracles/"):
        return clean[len(".sourdough/oracles/") :].strip("/")
    return None


def _resolve_oracle_rel(arg: str, cwd_ora_rel: str | None) -> str | None:
    clean = _strip_dot_slash(arg)
    for pref in _ORACLE_PREFIXES:
        if clean.startswith(pref):
            rel = clean[len(pref) :].lstrip("/")
            return rel if rel and ".." not in pathlib.PurePosixPath(rel).parts else None
    if cwd_ora_rel is None or not arg or arg.startswith(("/", "-")):
        return None
    joined = (
        pathlib.PurePosixPath(cwd_ora_rel, clean) if cwd_ora_rel else pathlib.PurePosixPath(clean)
    )
    if ".." in joined.parts:
        return None
    return joined.as_posix().lstrip("/") or None


def _parse_leading_py_flags(argv: Sequence[str]) -> tuple[tuple[str, ...], int] | None:
    flags: list[str] = []
    idx = 1
    while idx < len(argv):
        tok = argv[idx]
        if tok in {"-W", "-X"}:
            if idx + 1 >= len(argv):
                return None
            flags.extend((tok, argv[idx + 1]))
            idx += 2
        elif tok.startswith(("-W", "-X")) and len(tok) > 2:
            flags.append(tok)
            idx += 1
        elif tok.startswith("-"):
            if len(tok) < 2 or not all(ch in _SAFE_PY_BOOL_FLAGS for ch in tok[1:]):
                return None
            flags.append(tok)
            idx += 1
        else:
            return tuple(flags), idx
    return None


def parse_isolated_python_oracle_argv(
    argv: Sequence[str], cwd_rel: str = "."
) -> IsolatedPythonOracleCmd | None:
    """Parse an oracle argv strictly as `python[3] [safe_flags...] <oracle_script> [args...]`."""
    if len(argv) < 2:
        return None
    exe_name = pathlib.PurePosixPath(argv[0].replace("\\", "/")).name.lower()
    if exe_name != "python" and not exe_name.startswith("python3"):
        return None
    parsed = _parse_leading_py_flags(argv)
    if parsed is None:
        return None
    py_flags, script_idx = parsed
    cwd_ora = _oracle_cwd_rel(cwd_rel)
    rel = _resolve_oracle_rel(argv[script_idx], cwd_ora)
    if not rel:
        return None
    return IsolatedPythonOracleCmd(
        interpreter=argv[0],
        py_flags=py_flags,
        script_rel=rel,
        script_args=tuple(argv[script_idx + 1 :]),
        cwd_in_oracles=cwd_ora is not None,
    )


@dataclass(frozen=True, slots=True)
class RepoCheckSpec:
    """Validated check declaration loaded from default_branch:.sourdough/checks.json."""

    name: str
    argv: tuple[str, ...]
    cwd_rel: str = "."
    timeout_seconds: float = DEFAULT_CHECK_TIMEOUT_SECONDS
    paths_glob: tuple[str, ...] = ()
    oracle: bool = False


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
    raw_oracle = item.get("oracle", False)
    if not isinstance(raw_oracle, bool):
        raise ValidationFailedError(f"Check '{name}' field 'oracle' must be a boolean.")
    touches_oracle = (
        raw_oracle
        or is_oracle_path(cwd_rel)
        or any(
            ORACLE_PATH_PREFIX in tok or ".sourdough/oracles" in tok or is_oracle_path(tok)
            for tok in raw_argv
        )
    )
    if touches_oracle and parse_isolated_python_oracle_argv(raw_argv, cwd_rel) is None:
        raise ValidationFailedError(
            f"Oracle check '{name}' must invoke a Python script under '{ORACLE_PATH_PREFIX}' "
            "(e.g. ['python3', '-u', '.sourdough/oracles/check.py']) so Plane 1 can enforce "
            "source isolation before execution."
        )
    return RepoCheckSpec(
        name=name,
        argv=tuple(raw_argv),
        cwd_rel=cwd_rel,
        timeout_seconds=min(float(raw_timeout), MAX_CHECK_TIMEOUT_SECONDS),
        paths_glob=tuple(raw_globs),
        oracle=touches_oracle,
    )


_ORACLE_ERROR_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("assertionerror", "assertion_failure"),
    ("assert ", "assertion_failure"),
    ("typeerror", "type_error"),
    ("valueerror", "value_error"),
    ("keyerror", "key_error"),
    ("indexerror", "index_error"),
    ("attributeerror", "attribute_error"),
    ("importerror", "import_error"),
    ("modulenotfounderror", "import_error"),
    ("syntaxerror", "syntax_error"),
    ("permissionerror", "permission_error"),
    ("filenotfounderror", "file_not_found"),
    ("timeout", "timeout"),
    ("failed", "check_failed"),
    ("error", "runtime_error"),
)


def cluster_oracle_diagnostics(
    raw_output: str,
    *,
    passed: bool,
    exit_code: int,
    timed_out: bool = False,
) -> dict[str, Any]:
    """Summarize held-out oracle output into bounded presence-only categories (zero raw leaks)."""
    del exit_code
    if passed:
        return {
            "oracle": True,
            "passed": True,
            "exit_code": 0,
            "timed_out": False,
            "clusters": [],
        }
    categories: set[str] = set()
    if timed_out:
        categories.add("timeout")
    for line in raw_output.splitlines()[:2000]:
        low = line.lower()
        for token, category in _ORACLE_ERROR_CATEGORIES:
            if token in low:
                categories.add(category)
                break
    if not categories:
        categories.add("nonzero_exit")
    clusters = [{"category": cat} for cat in sorted(categories)[:_MAX_ORACLE_CLUSTERS]]
    return {
        "oracle": True,
        "passed": False,
        "exit_code": 1,
        "timed_out": timed_out,
        "clusters": clusters,
    }


def parse_or_cluster_oracle(
    output_tail: str, *, passed: bool, exit_code: int, timed_out: bool
) -> dict[str, Any]:
    """Parse pre-clustered Plane 1 oracle JSON or fall back to presence-only clustering."""
    try:
        parsed = json.loads(output_tail) if output_tail else None
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, Mapping) and parsed.get("oracle") is True and "clusters" in parsed:
        return dict(parsed)
    return cluster_oracle_diagnostics(
        output_tail, passed=passed, exit_code=exit_code, timed_out=timed_out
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


def filter_checks_manifest(
    raw_checks: bytes, check_names: Sequence[str]
) -> tuple[bytes, list[str]]:
    """Filter `.sourdough/checks.json` bytes down to requested check_names."""
    if not check_names:
        return raw_checks, []
    parsed = json.loads(raw_checks.decode("utf-8"))
    by_name = {
        str(c.get("name")): c
        for c in (parsed.get("checks") or [])
        if isinstance(c, Mapping) and c.get("name")
    }
    missing = [name for name in check_names if name not in by_name]
    filtered = {**parsed, "checks": [by_name[n] for n in check_names if n in by_name]}
    return json.dumps(filtered, sort_keys=True).encode("utf-8"), missing


__all__ = [
    "CHECKS_MANIFEST_FILE",
    "IsolatedPythonOracleCmd",
    "RepoCheckSpec",
    "RepoChecksManifest",
    "cluster_oracle_diagnostics",
    "filter_checks_manifest",
    "matches_check_paths",
    "parse_checks_manifest",
    "parse_isolated_python_oracle_argv",
    "parse_or_cluster_oracle",
]
