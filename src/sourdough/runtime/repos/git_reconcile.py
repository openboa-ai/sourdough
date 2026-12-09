"""Plane 3-authoritative non-destructive sandbox git reconciliation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import NotRequired, TypedDict, Unpack

from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    RepoMountSpec,
    SandboxHandle,
    SandboxRuntime,
)
from sourdough.foundation.deadline import Deadline
from sourdough.foundation.errors import PreconditionFailedError


@dataclass(frozen=True, slots=True)
class GitSyncContext:
    """Optional shift attribution & conflict callback for sandbox git reconciliation."""

    agent_id: str = ""
    shift_id: str = ""
    on_conflict: Callable[[str], None] | None = None


class GitExecOptions(TypedDict):
    """Command arguments, environment, and optional timeout bounds for sandbox git exec."""

    argv: tuple[str, ...]
    cwd: str
    env: dict[str, str]
    timeout_seconds: NotRequired[float | None]
    deadline: NotRequired[Deadline | None]


def exec_git(
    runtime: SandboxRuntime,
    handle: SandboxHandle,
    **options: Unpack[GitExecOptions],
) -> tuple[int, str, str]:
    """Run one git CLI command inside Plane 2 sandbox and return (exit_code, stdout, stderr)."""
    argv = options["argv"]
    cwd = options["cwd"]
    env = options["env"]
    timeout_seconds = options.get("timeout_seconds")
    deadline = options.get("deadline")
    if deadline is not None:
        if deadline.expired():
            raise TimeoutError("Git operation aborted: shift finalize deadline expired.")
        req_timeout = deadline.clamp_timeout(
            timeout_seconds if timeout_seconds is not None else 30.0
        )
        res = runtime.start_exec(
            handle, ExecRequest(argv=argv, cwd=cwd, env=env, timeout_seconds=req_timeout)
        ).wait(timeout_seconds=req_timeout)
        if res.timed_out:
            subcmd = " ".join(argv[:2])
            raise TimeoutError(f"Git command '{subcmd}' timed out within finalize budget.")
    elif timeout_seconds is not None:
        res = runtime.start_exec(
            handle, ExecRequest(argv=argv, cwd=cwd, env=env, timeout_seconds=timeout_seconds)
        ).wait(timeout_seconds=timeout_seconds)
    else:
        res = runtime.start_exec(handle, ExecRequest(argv=argv, cwd=cwd, env=env)).wait()
    return (
        res.exit_code,
        res.stdout.decode("utf-8", errors="replace").strip(),
        res.stderr.decode("utf-8", errors="replace").strip(),
    )


def parse_porcelain_paths(porcelain: str) -> tuple[str, ...]:
    """Extract repo-relative paths from `git status --porcelain` lines."""
    paths: list[str] = []
    for line in porcelain.splitlines():
        if len(line) < 4:
            continue
        raw = line[3:].strip()
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1].strip()
        if raw:
            paths.append(raw.strip('"'))
    return tuple(dict.fromkeys(paths))


def clear_stale_index_lock(
    runtime: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    *,
    env: dict[str, str],
) -> None:
    """Best-effort removal of stale .git/index.lock left behind by a killed shift process."""
    runtime.start_exec(
        handle,
        ExecRequest(
            argv=(
                "python3",
                "-c",
                "import pathlib; pathlib.Path('.git/index.lock').unlink(missing_ok=True)",
            ),
            cwd=mount.mount_path,
            env=env,
            timeout_seconds=10.0,
        ),
    ).wait()


def preserve_own_edits_if_dirty(
    runtime: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    *,
    env: dict[str, str],
    ctx: GitSyncContext,
) -> str | None:
    """Back up unsaved agents/<id>/ edits or unpushed commits to conflict/* before realignment."""
    agent_dir = mount.agent_dir.strip("/")
    if not agent_dir:
        return None
    _, porcelain, _ = exec_git(
        runtime,
        handle,
        argv=("git", "status", "--porcelain", "--", agent_dir),
        cwd=mount.mount_path,
        env=env,
    )
    ahead_rc, ahead_raw, _ = exec_git(
        runtime,
        handle,
        argv=("git", "rev-list", "--count", f"origin/{mount.branch}..HEAD", "--", agent_dir),
        cwd=mount.mount_path,
        env=env,
    )
    has_unpushed = ahead_rc == 0 and ahead_raw.isdigit() and int(ahead_raw) > 0
    if not porcelain and not has_unpushed:
        return None
    aid = ctx.agent_id or agent_dir.split("/")[-1]
    sid = ctx.shift_id or "reconcile"
    if porcelain:
        exec_git(
            runtime, handle, argv=("git", "add", "--", agent_dir), cwd=mount.mount_path, env=env
        )
        author_name = mount.git_author_name or aid
        author_email = mount.git_author_email or f"{aid}@sourdough.local"
        c_rc, _, c_err = exec_git(
            runtime,
            handle,
            argv=(
                "git",
                "-c",
                f"user.name={author_name}",
                "-c",
                f"user.email={author_email}",
                "commit",
                "-m",
                f"chore({aid}): preserve dirty workspace before shift {sid} sync",
                "--",
                agent_dir,
            ),
            cwd=mount.mount_path,
            env=env,
        )
        if c_rc != 0:
            raise PreconditionFailedError(
                f"Failed to preserve dirty workspace before sync: {c_err}"
            )
    conflict_branch = f"conflict/{aid}/{sid}"
    p_rc, _, p_err = exec_git(
        runtime,
        handle,
        argv=("git", "push", "origin", f"HEAD:refs/heads/{conflict_branch}"),
        cwd=mount.mount_path,
        env=env,
    )
    if p_rc != 0:
        raise PreconditionFailedError(f"Failed to push conflict preservation branch: {p_err}")
    return conflict_branch


def reconcile_clone_to_origin(
    runtime: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    *,
    env: dict[str, str],
    ctx: GitSyncContext | None = None,
) -> None:
    """Non-destructively preserve unsaved own edits, then realign disposable clone to origin."""
    clear_stale_index_lock(runtime, handle, mount, env=env)
    sync_ctx = ctx or GitSyncContext()
    conflict_branch = preserve_own_edits_if_dirty(
        runtime,
        handle,
        mount,
        env=env,
        ctx=sync_ctx,
    )
    if conflict_branch and sync_ctx.on_conflict is not None:
        sync_ctx.on_conflict(conflict_branch)
    # Local disposable clone reset ONLY after preserving own agents/<id>/ edits to Plane 3.
    # Upstream history is never mutated (git push --force remains strictly prohibited).
    rc, _, err = exec_git(
        runtime,
        handle,
        argv=("git", "checkout", "-f", "-B", mount.branch, f"origin/{mount.branch}"),
        cwd=mount.mount_path,
        env=env,
    )
    if rc != 0:
        raise PreconditionFailedError(f"Sandbox git reconcile checkout failed: {err}")
    exec_git(runtime, handle, argv=("git", "clean", "-fd"), cwd=mount.mount_path, env=env)
