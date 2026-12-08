"""Git branch enumeration helper for LocalGitRepoStore (work/*, consolidation, conflict)."""

from __future__ import annotations

import os
import pathlib
import subprocess
from collections.abc import Callable
from typing import Literal

from sourdough.foundation.contracts.repos import RepoBranch
from sourdough.foundation.errors import NotFoundError, PreconditionFailedError


def _branch_kind(name: str) -> Literal["work", "consolidation", "conflict", "other"]:
    if name.startswith("work/"):
        return "work"
    if name.startswith("consolidation-review/"):
        return "consolidation"
    if name.startswith("conflict/"):
        return "conflict"
    return "other"


def list_git_branches(
    bare_repo_path: pathlib.Path,
    *,
    default_branch: str = "main",
    prefix: str = "",
) -> tuple[RepoBranch, ...]:
    """Enumerate non-default branches in bare_repo_path ordered by latest commit timestamp."""
    if not (bare_repo_path / "HEAD").exists():
        return ()
    fmt = "%(refname:short)%1f%(objectname)%1f%(committerdate:unix)%1f%(subject)"
    res = subprocess.run(
        [
            "git",
            f"--git-dir={bare_repo_path}",
            "for-each-ref",
            "--sort=-committerdate",
            f"--format={fmt}",
            "refs/heads",
        ],
        cwd=bare_repo_path,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        capture_output=True,
        check=False,
        timeout=30.0,
    )
    if res.returncode != 0:
        return ()
    merged_res = subprocess.run(
        [
            "git",
            f"--git-dir={bare_repo_path}",
            "for-each-ref",
            f"--merged={default_branch}",
            "--format=%(refname:short)",
            "refs/heads",
        ],
        cwd=bare_repo_path,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        capture_output=True,
        check=False,
        timeout=30.0,
    )
    merged_names = (
        {
            ln.strip()
            for ln in merged_res.stdout.decode("utf-8", errors="replace").splitlines()
            if ln
        }
        if merged_res.returncode == 0
        else set()
    )
    clean_prefix = prefix.strip().lstrip("/")
    branches: list[RepoBranch] = []
    for line in res.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\x1f", 3)
        if len(parts) != 4:
            continue
        name, sha, ts_raw, subject = parts
        if name == default_branch:
            continue
        if clean_prefix and not name.startswith(clean_prefix):
            continue
        ts_ns = int(ts_raw) * 1_000_000_000 if ts_raw.isdigit() else 0
        branches.append(
            RepoBranch(
                name=name,
                sha=sha,
                timestamp_ns=ts_ns,
                subject=subject,
                kind=_branch_kind(name),
                merged=(name in merged_names),
            )
        )
    return tuple(branches)


def branch_changed_files_and_sha(
    branch: str,
    *,
    default_branch: str,
    run_git: Callable[..., subprocess.CompletedProcess[bytes]],
) -> tuple[tuple[str, ...], str]:
    """Resolve branch head SHA and changed files relative to default_branch."""
    rev = run_git(["rev-parse", "--verify", f"refs/heads/{branch}"], check=False)
    if rev.returncode != 0:
        raise NotFoundError(f"Feature branch '{branch}' does not exist.")
    head_sha = rev.stdout.decode("utf-8").strip()
    diff_cmd = ["-c", "core.quotepath=false", "diff", "--no-renames", "--name-only"]
    diff_res = run_git([*diff_cmd, f"{default_branch}...{head_sha}"], check=False)
    if diff_res.returncode != 0:
        raise PreconditionFailedError(
            f"Could not compute diff for branch '{branch}' against '{default_branch}'."
        )
    raw = diff_res.stdout.decode("utf-8")
    changed = tuple(p for p in raw.splitlines() if p)
    if not changed:
        raise PreconditionFailedError(f"Branch '{branch}' has no diff against main.")
    return changed, head_sha
