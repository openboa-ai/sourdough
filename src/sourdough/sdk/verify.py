"""Plane 2 stdlib-only `.sourdough/checks.json` manifest runner (`sd verify`, ADR-39)."""

from __future__ import annotations

import fnmatch
import json
import os
import pathlib
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.sdk.client import ActionClientError, SourdoughClient

MAX_CHECK_OUTPUT_BYTES = 16 * 1024
DEFAULT_CHECK_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class CheckSpec:
    """One validated verification check declared in /repo/.sourdough/checks.json."""

    name: str
    argv: tuple[str, ...]
    cwd_rel: str = "."
    timeout_seconds: float = DEFAULT_CHECK_TIMEOUT_SECONDS
    paths_glob: tuple[str, ...] = ()


def _bounded_text(raw: bytes, cap: int = MAX_CHECK_OUTPUT_BYTES) -> str:
    if len(raw) <= cap:
        return raw.decode("utf-8", errors="replace")
    return raw[:cap].decode("utf-8", errors="replace") + "\n...(truncated at 16 KiB)"


def _resolve_repo_root(explicit: str | None) -> pathlib.Path:
    if explicit:
        return pathlib.Path(explicit).resolve()
    env_root = os.environ.get("SOURDOUGH_REPO_ROOT", "").strip()
    if env_root:
        return pathlib.Path(env_root).resolve()
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return pathlib.Path(proc.stdout.strip()).resolve()
    return pathlib.Path.cwd().resolve()


def _git_output(repo_root: pathlib.Path, args: Sequence[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _changed_files(repo_root: pathlib.Path, *, base: str, branch: str | None) -> tuple[str, ...]:
    target = branch or "HEAD"
    raw = _git_output(repo_root, ["diff", "--name-only", f"{base}..{target}"])
    if not raw and branch is None:
        raw = _git_output(repo_root, ["status", "--porcelain"])
        paths = [ln[3:].strip() for ln in raw.splitlines() if len(ln) >= 4]
        return tuple(p for p in paths if p)
    return tuple(ln.strip() for ln in raw.splitlines() if ln.strip())


def _parse_check_item(item: Any, idx: int) -> CheckSpec:
    if not isinstance(item, dict):
        raise ActionClientError("validation_error", f"Check #{idx} must be a JSON object.")
    name = str(item.get("name") or "").strip()
    if not name:
        raise ActionClientError("validation_error", f"Check #{idx} requires non-empty 'name'.")
    raw_argv = item.get("argv")
    if (
        not isinstance(raw_argv, list)
        or not raw_argv
        or not all(isinstance(a, str) and a for a in raw_argv)
    ):
        raise ActionClientError(
            "validation_error",
            f"Check '{name}' requires non-empty string list 'argv' (no shell interpolation).",
        )
    cwd_rel = str(item.get("cwd_rel") or ".").strip() or "."
    timeout_raw = item.get("timeout_seconds", DEFAULT_CHECK_TIMEOUT_SECONDS)
    if not isinstance(timeout_raw, (int, float)) or timeout_raw <= 0:
        raise ActionClientError("validation_error", f"Check '{name}' timeout_seconds must be > 0.")
    raw_globs = item.get("paths_glob") or []
    if not isinstance(raw_globs, list) or not all(isinstance(g, str) for g in raw_globs):
        raise ActionClientError(
            "validation_error", f"Check '{name}' paths_glob must be a string list."
        )
    return CheckSpec(
        name=name,
        argv=tuple(raw_argv),
        cwd_rel=cwd_rel,
        timeout_seconds=float(timeout_raw),
        paths_glob=tuple(raw_globs),
    )


def load_checks_manifest(repo_root: pathlib.Path) -> tuple[CheckSpec, ...]:
    """Load and strictly validate /repo/.sourdough/checks.json (zero shell interpolation)."""
    manifest_path = repo_root / ".sourdough" / "checks.json"
    if not manifest_path.is_file():
        return ()
    try:
        parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ActionClientError(
            "validation_error",
            f"Failed to read '{manifest_path}': {exc}",
            hint="Verify .sourdough/checks.json is valid JSON.",
        ) from None
    if not isinstance(parsed, dict) or parsed.get("schema_version") != 1:
        raise ActionClientError(
            "validation_error",
            "checks.json must be a JSON object with schema_version == 1.",
        )
    raw_checks = parsed.get("checks")
    if not isinstance(raw_checks, list):
        raise ActionClientError("validation_error", "checks.json requires a 'checks' array.")
    return tuple(_parse_check_item(item, i) for i, item in enumerate(raw_checks))


def _matches_paths(globs: Sequence[str], changed: Sequence[str]) -> bool:
    if not globs:
        return True
    if not changed:
        return False
    for path in changed:
        for pat in globs:
            if fnmatch.fnmatch(path, pat):
                return True
            if pat.endswith("/**") and path.startswith(pat[:-3] + "/"):
                return True
    return False


def _run_one_check(repo_root: pathlib.Path, spec: CheckSpec) -> dict[str, Any]:
    work_dir = (repo_root / spec.cwd_rel).resolve()
    try:
        work_dir.relative_to(repo_root)
    except ValueError:
        raise ActionClientError(
            "validation_error",
            f"Check '{spec.name}' cwd_rel '{spec.cwd_rel}' escapes repository root.",
        ) from None
    t0 = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            list(spec.argv),
            cwd=work_dir,
            shell=False,
            capture_output=True,
            timeout=spec.timeout_seconds,
            check=False,
        )
        exit_code = proc.returncode
        stdout = _bounded_text(proc.stdout)
        stderr = _bounded_text(proc.stderr)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        stdout = _bounded_text(exc.stdout if isinstance(exc.stdout, bytes) else b"")
        stderr = _bounded_text(exc.stderr if isinstance(exc.stderr, bytes) else b"")
    except OSError as exc:
        exit_code = 127
        stdout = ""
        stderr = str(exc)
    duration_ms = int((time.monotonic() - t0) * 1000)
    return {
        "name": spec.name,
        "exit_code": exit_code,
        "passed": exit_code == 0 and not timed_out,
        "timed_out": timed_out,
        "duration_ms": duration_ms,
        "stdout": stdout,
        "stderr": stderr,
    }


def _post_receipt_to_thread(
    work_id: str, receipt: dict[str, Any], client: SourdoughClient | None = None
) -> dict[str, Any] | None:
    cli = client or SourdoughClient()
    work_resp = cli.call("work.get", {"work_id": work_id})
    work_data = work_resp.get("data", {})
    thread_root = work_data.get("thread_root_id")
    channels_resp = cli.call("collab.list_channels", {})
    channels = channels_resp.get("data", {}).get("channels", [])
    ch_id = next((c["channel_id"] for c in channels if c.get("name") == "general"), None)
    if ch_id is None and channels:
        ch_id = channels[0]["channel_id"]
    if not ch_id:
        return None
    status_word = "PASSED" if receipt["passed"] else "FAILED"
    lines = [
        f"[Verification Receipt · {status_word}] commit `{str(receipt['commit_sha'])[:12]}`",
    ]
    for chk in receipt["checks"]:
        mark = "PASS" if chk["passed"] else f"FAIL (exit {chk['exit_code']})"
        lines.append(f"- `{chk['name']}`: {mark} ({chk['duration_ms']}ms)")
    args: dict[str, Any] = {
        "channel_id": ch_id,
        "body": "\n".join(lines),
        "links": [f"work:{work_id}"],
    }
    if isinstance(thread_root, int):
        args["thread_root_id"] = thread_root
    return cli.call("collab.post", args)


def run_verify(
    *,
    repo_root: str | None = None,
    branch: str | None = None,
    base: str = "main",
    work_id: str | None = None,
    post_thread: bool = False,
) -> dict[str, Any]:
    """Execute matching `.sourdough/checks.json` checks strictly inside Plane 2."""
    root = _resolve_repo_root(repo_root)
    commit_sha = _git_output(root, ["rev-parse", branch or "HEAD"])
    changed = _changed_files(root, base=base, branch=branch)
    specs = load_checks_manifest(root)
    results: list[dict[str, Any]] = []
    for spec in specs:
        if _matches_paths(spec.paths_glob, changed):
            results.append(_run_one_check(root, spec))
    passed = all(r["passed"] for r in results)
    receipt: dict[str, Any] = {
        "schema_version": 1,
        "repo_root": str(root),
        "branch": branch,
        "commit_sha": commit_sha,
        "work_id": work_id,
        "changed_files": list(changed),
        "checks": results,
        "passed": passed,
    }
    if post_thread and work_id:
        receipt["posted"] = _post_receipt_to_thread(work_id, receipt)
    return receipt
