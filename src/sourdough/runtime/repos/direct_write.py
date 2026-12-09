"""Direct Plane 1 bare-repo file writes (CAS), blob SHA lookup & rollback helpers."""

from __future__ import annotations

import os
import pathlib
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass

from sourdough.foundation.contracts.repos import RepoWriteRequest, RepoWriteResult
from sourdough.foundation.errors import (
    NotFoundError,
    ValidationFailedError,
    VersionConflictError,
)

MAX_DIRECT_WRITE_BYTES = 256 * 1024

GitRunner = Callable[..., subprocess.CompletedProcess[bytes]]


@dataclass(frozen=True, slots=True)
class LocalCommitRequest:
    """Author, message, and branch parameters for committing a bare-repo worktree."""

    author_name: str
    author_email: str
    message: str
    allow_empty: bool = False
    branch: str | None = None


@dataclass(frozen=True, slots=True)
class RepoRollbackRequest:
    """Inputs for restoring a scoped repository path prefix to a prior commit."""

    path_prefix: str
    target_sha: str
    actor_name: str
    actor_email: str
    reason: str = ""


@dataclass(frozen=True, slots=True)
class LocalRepoWriteCtx:
    """Internal handle binding LocalGitRepoStore primitives for direct repo mutations."""

    bare_repo_path: pathlib.Path
    repo_write_lock: threading.Lock | threading.RLock
    default_branch: str
    run_git: GitRunner
    commit_and_push: Callable[[pathlib.Path, LocalCommitRequest], str]


def validate_repo_write_path(path: str) -> str:
    """Validate and normalize a relative repo file path fail-closed against traversal or .git."""
    raw = path.strip()
    if not raw or raw.startswith("/") or "\\" in raw or "\x00" in raw:
        raise ValidationFailedError(f"Invalid repository file path '{path}'.")
    if any(ord(ch) < 32 for ch in raw):
        raise ValidationFailedError(f"Repository file path '{path}' contains control characters.")
    parts = [p for p in raw.split("/") if p]
    if not parts or any(p in {".", "..", ".git"} for p in parts):
        raise ValidationFailedError(f"Unsafe repository file path '{path}'.")
    return "/".join(parts)


def get_local_blob_sha(path: str, *, ref: str, run_git: GitRunner) -> str | None:
    """Return Git blob SHA-1 for a file at ref, or None if missing or not a blob."""
    clean = path.strip().lstrip("/")
    if not clean or ".." in clean.split("/") or ".git" in clean.split("/"):
        return None
    res = run_git(["ls-tree", "-z", ref, "--", clean], check=False)
    if res.returncode != 0 or not res.stdout:
        return None
    for entry in res.stdout.decode("utf-8", errors="replace").split("\x00"):
        if not entry:
            continue
        meta, sep, entry_path = entry.partition("\t")
        if not sep or entry_path != clean:
            continue
        parts = meta.split()
        if len(parts) >= 3 and parts[0] in {"100644", "100755"} and parts[1] == "blob":
            return parts[2]
    return None


def _check_expected_blob(clean: str, current_sha: str | None, expected: str | None) -> None:
    if expected is None:
        return
    exp = expected.strip()
    if not exp and current_sha is not None:
        raise VersionConflictError(f"File '{clean}' already exists (blob_sha={current_sha}).")
    if exp and current_sha != exp:
        raise VersionConflictError(
            f"File '{clean}' blob SHA mismatch (expected={exp}, actual={current_sha or 'missing'})."
        )


def _reject_symlink_in_git_tree(clean: str, *, ref: str, run_git: GitRunner) -> None:
    """Reject tracked Git symlink (mode 120000) at target path or any ancestor."""
    parts = clean.split("/")
    prefixes = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    res = run_git(["ls-tree", "-z", ref, "--", *prefixes], check=False)
    if res.returncode != 0 or not res.stdout:
        return
    for entry in res.stdout.decode("utf-8", errors="replace").split("\x00"):
        if not entry:
            continue
        meta, sep, entry_path = entry.partition("\t")
        if sep and meta.startswith("120000 "):
            raise ValidationFailedError(f"Refusing to write through symbolic link '{entry_path}'.")


def _ensure_safe_parent(wt: pathlib.Path, parent_parts: list[str]) -> pathlib.Path:
    cur = wt
    for part in parent_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValidationFailedError(
                f"Refusing to traverse symbolic link '{cur.relative_to(wt)}'."
            )
        if cur.exists():
            if not cur.is_dir():
                raise ValidationFailedError(
                    f"Path component '{cur.relative_to(wt)}' is not a directory."
                )
        else:
            cur.mkdir()
    return cur


def _write_regular_file_no_symlinks(wt: pathlib.Path, clean: str, content: bytes) -> None:
    """Write content into wt/clean rejecting symlink traversal, directory targets, and escapes."""
    root_real = wt.resolve()
    parts = clean.split("/")
    parent = _ensure_safe_parent(wt, parts[:-1])
    dest = parent / parts[-1]
    if dest.is_symlink():
        raise ValidationFailedError(f"Refusing to write through symbolic link '{clean}'.")
    if dest.exists() and dest.is_dir():
        raise ValidationFailedError(f"Path '{clean}' is a directory, not a regular file.")
    if not dest.parent.resolve().is_relative_to(root_real):
        raise ValidationFailedError(f"Resolved path for '{clean}' escapes repository checkout.")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(dest, flags, 0o644)
    except OSError as exc:
        raise ValidationFailedError(f"Refusing unsafe file write for '{clean}': {exc}") from None
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)


def write_local_repo_file(ctx: LocalRepoWriteCtx, spec: RepoWriteRequest) -> RepoWriteResult:
    """Atomically write one file to a local bare repo with optional blob-SHA optimistic CAS."""
    clean = validate_repo_write_path(spec.path)
    if len(spec.content) > MAX_DIRECT_WRITE_BYTES:
        raise ValidationFailedError(
            f"File payload exceeds direct write limit ({MAX_DIRECT_WRITE_BYTES} bytes)."
        )
    target_branch = (spec.branch or ctx.default_branch).strip() or ctx.default_branch
    with ctx.repo_write_lock:
        _reject_symlink_in_git_tree(clean, ref=target_branch, run_git=ctx.run_git)
        current_sha = get_local_blob_sha(clean, ref=target_branch, run_git=ctx.run_git)
        _check_expected_blob(clean, current_sha, spec.expected_blob_sha)
        with tempfile.TemporaryDirectory() as tmp:
            wt = pathlib.Path(tmp) / "write"
            ctx.run_git(
                ["clone", "--branch", target_branch, str(ctx.bare_repo_path), str(wt)],
                cwd=pathlib.Path(tmp),
            )
            _write_regular_file_no_symlinks(wt, clean, spec.content)
            ctx.run_git(["add", "--", clean], cwd=wt)
            status = ctx.run_git(["status", "--porcelain", "--", clean], cwd=wt).stdout.strip()
            if not status:
                head_sha = ctx.run_git(["rev-parse", "HEAD"], cwd=wt).stdout.decode("utf-8").strip()
                blob_sha = get_local_blob_sha(clean, ref=target_branch, run_git=ctx.run_git) or ""
                return RepoWriteResult(clean, target_branch, head_sha, blob_sha, len(spec.content))
            commit_sha = ctx.commit_and_push(
                wt,
                LocalCommitRequest(
                    author_name=spec.author_name,
                    author_email=spec.author_email,
                    message=spec.message.strip() or f"chore(repo): update {clean}",
                    branch=target_branch,
                ),
            )
            new_blob = get_local_blob_sha(clean, ref=target_branch, run_git=ctx.run_git) or ""
            return RepoWriteResult(clean, target_branch, commit_sha, new_blob, len(spec.content))


def rollback_local_repo_path(
    ctx: LocalRepoWriteCtx,
    request: RepoRollbackRequest,
) -> str:
    """Restore a scoped path_prefix from target_sha and commit/push inside repo_write_lock."""
    clean = request.path_prefix.strip("/")
    if not clean:
        raise ValidationFailedError("rollback requires a non-empty path_prefix.")
    with ctx.repo_write_lock, tempfile.TemporaryDirectory() as tmp:
        wt = pathlib.Path(tmp) / "rb"
        ctx.run_git(
            ["clone", "--branch", ctx.default_branch, str(ctx.bare_repo_path), str(wt)],
            cwd=pathlib.Path(tmp),
        )
        if (
            ctx.run_git(["checkout", request.target_sha, "--", clean], cwd=wt, check=False)
        ).returncode != 0:
            raise NotFoundError(
                f"Rollback target '{request.target_sha}' or path '{clean}' not found."
            )
        ctx.run_git(["add", clean], cwd=wt)
        msg = f"revert(repo): rollback {clean} to {request.target_sha[:8]}"
        if request.reason:
            msg = f"{msg} ({request.reason})"
        return ctx.commit_and_push(
            wt,
            LocalCommitRequest(
                author_name=request.actor_name,
                author_email=request.actor_email,
                message=msg,
                allow_empty=True,
            ),
        )


__all__ = [
    "MAX_DIRECT_WRITE_BYTES",
    "LocalCommitRequest",
    "LocalRepoWriteCtx",
    "RepoRollbackRequest",
    "get_local_blob_sha",
    "rollback_local_repo_path",
    "validate_repo_write_path",
    "write_local_repo_file",
]
