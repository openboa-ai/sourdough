"""Plane 2 standard git CLI sync & Shift-end safety net via SandboxRuntime.start_exec()."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict, Unpack

from sourdough.foundation.contracts.sandbox import (
    RepoMountSpec,
    SandboxHandle,
    SandboxRuntime,
)
from sourdough.foundation.deadline import Deadline
from sourdough.foundation.errors import PreconditionFailedError
from sourdough.runtime.repos.git_reconcile import (
    GitSyncContext,
    clear_stale_index_lock,
    exec_git,
    parse_porcelain_paths,
    reconcile_clone_to_origin,
)


@dataclass(frozen=True, slots=True)
class SyncResult:
    """Outcome of Shift-start pull or Shift-end personal-directory safety net."""

    status: Literal[
        "clean", "synced", "conflict", "skipped_feature_branch", "consolidation_diverted"
    ]
    commit_sha: str = ""
    branch: str = "main"
    conflict_branch: str | None = None
    detail: str = ""
    changed_files: tuple[str, ...] = ()


def build_git_auth_env(proxy_url: str, shift_token: str) -> dict[str, str]:
    """Build ephemeral per-invocation Git Smart HTTP auth env (zero token in .git/config/argv)."""
    return {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"http.{proxy_url}.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: Bearer {shift_token}",
    }


def _apply_oracle_sparse_exclusion(
    runtime: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    *,
    env: dict[str, str],
) -> None:
    """Exclude Board-only held-out oracles from non-Board implementer checkouts."""
    exec_git(
        runtime,
        handle,
        argv=(
            "git",
            "sparse-checkout",
            "set",
            "--no-cone",
            "/*",
            "!.sourdough/oracles",
            "!.sourdough/oracles/**",
        ),
        cwd=mount.mount_path,
        env=env,
    )


def _clone_repo_in_sandbox(
    runtime: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    *,
    env: dict[str, str],
    exclude_oracles: bool,
) -> None:
    if not exclude_oracles:
        rc, _, err = exec_git(
            runtime,
            handle,
            argv=("git", "clone", "--branch", mount.branch, mount.proxy_url, mount.mount_path),
            cwd="/tmp",
            env=env,
        )
        if rc != 0:
            raise PreconditionFailedError(f"Sandbox git clone failed: {err}")
        return

    rc, _, err = exec_git(
        runtime,
        handle,
        argv=(
            "git",
            "clone",
            "--filter=blob:none",
            "--no-checkout",
            "--branch",
            mount.branch,
            mount.proxy_url,
            mount.mount_path,
        ),
        cwd="/tmp",
        env=env,
    )
    if rc != 0:
        rc, _, err = exec_git(
            runtime,
            handle,
            argv=(
                "git",
                "clone",
                "--no-checkout",
                "--branch",
                mount.branch,
                mount.proxy_url,
                mount.mount_path,
            ),
            cwd="/tmp",
            env=env,
        )
        if rc != 0:
            raise PreconditionFailedError(f"Sandbox git clone failed: {err}")
    _apply_oracle_sparse_exclusion(runtime, handle, mount, env=env)
    co_rc, _, co_err = exec_git(
        runtime,
        handle,
        argv=("git", "checkout", mount.branch),
        cwd=mount.mount_path,
        env=env,
    )
    if co_rc != 0:
        raise PreconditionFailedError(f"Sandbox git checkout failed: {co_err}")


def _ensure_partial_clone_filter(
    runtime: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    *,
    env: dict[str, str],
) -> None:
    """Migrate pre-upgrade full clones to promisor blobless fetches before hitting oracle wall."""
    for key, val in (
        ("extensions.partialClone", "origin"),
        ("remote.origin.promisor", "true"),
        ("remote.origin.partialclonefilter", "blob:none"),
    ):
        exec_git(
            runtime,
            handle,
            argv=("git", "config", key, val),
            cwd=mount.mount_path,
            env=env,
        )


class SyncRepoOptions(TypedDict, total=False):
    """Optional sync context and oracle-exclusion overrides for sync_repo_in_sandbox."""

    ctx: GitSyncContext | None
    exclude_oracles: bool | None


class SafetyNetOptions(TypedDict):
    """Required shift attribution and optional finalize deadline for shift-end git sync."""

    shift_token: str
    agent_id: str
    shift_id: str
    deadline: NotRequired[Deadline | None]


def sync_repo_in_sandbox(
    runtime: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    *,
    shift_token: str,
    **options: Unpack[SyncRepoOptions],
) -> str:
    """Clone or fast-forward pull /repo inside Plane 2 via Plane 1 Git Proxy."""
    ctx, exclude_oracles = options.get("ctx"), options.get("exclude_oracles")
    should_exclude = bool(mount.agent_dir.strip()) if exclude_oracles is None else exclude_oracles
    env = build_git_auth_env(mount.proxy_url, shift_token)
    check_rc, _, _ = exec_git(
        runtime,
        handle,
        argv=("git", "rev-parse", "--is-inside-work-tree"),
        cwd=mount.mount_path,
        env=env,
    )
    if check_rc != 0:
        _clone_repo_in_sandbox(runtime, handle, mount, env=env, exclude_oracles=should_exclude)
    else:
        clear_stale_index_lock(runtime, handle, mount, env=env)
        if should_exclude:
            _apply_oracle_sparse_exclusion(runtime, handle, mount, env=env)
            _ensure_partial_clone_filter(runtime, handle, mount, env=env)
            rc, _, err = exec_git(
                runtime,
                handle,
                argv=("git", "fetch", "--filter=blob:none", "origin", mount.branch),
                cwd=mount.mount_path,
                env=env,
            )
            if rc != 0:
                rc, _, err = exec_git(
                    runtime,
                    handle,
                    argv=("git", "fetch", "origin", mount.branch),
                    cwd=mount.mount_path,
                    env=env,
                )
        else:
            rc, _, err = exec_git(
                runtime,
                handle,
                argv=("git", "fetch", "origin", mount.branch),
                cwd=mount.mount_path,
                env=env,
            )
        if rc != 0:
            raise PreconditionFailedError(f"Sandbox git fetch failed: {err}")
        co_rc, _, _ = exec_git(
            runtime, handle, argv=("git", "checkout", mount.branch), cwd=mount.mount_path, env=env
        )
        pull_rc = 1
        if co_rc == 0:
            pull_rc, _, _ = exec_git(
                runtime,
                handle,
                argv=("git", "pull", "--ff-only", "origin", mount.branch),
                cwd=mount.mount_path,
                env=env,
            )
        if co_rc != 0 or pull_rc != 0:
            reconcile_clone_to_origin(runtime, handle, mount, env=env, ctx=ctx)
        if should_exclude:
            _apply_oracle_sparse_exclusion(runtime, handle, mount, env=env)

    _, sha, _ = exec_git(
        runtime, handle, argv=("git", "rev-parse", "HEAD"), cwd=mount.mount_path, env=env
    )
    return sha


@dataclass(frozen=True, slots=True)
class _GitExecCtx:
    runtime: SandboxRuntime
    handle: SandboxHandle
    mount: RepoMountSpec
    env: dict[str, str]
    deadline: Deadline | None = None


def _head_sha(ctx: _GitExecCtx) -> str:
    _, sha, _ = exec_git(
        ctx.runtime,
        ctx.handle,
        argv=("git", "rev-parse", "HEAD"),
        cwd=ctx.mount.mount_path,
        env=ctx.env,
        deadline=ctx.deadline,
    )
    return sha


def _unpushed_ahead_count(ctx: _GitExecCtx) -> int:
    rc, out, _ = exec_git(
        ctx.runtime,
        ctx.handle,
        argv=("git", "rev-list", "--count", f"origin/{ctx.mount.branch}..HEAD"),
        cwd=ctx.mount.mount_path,
        env=ctx.env,
        deadline=ctx.deadline,
    )
    return int(out.strip()) if rc == 0 and out.strip().isdigit() else 0


def _divert_branch(
    ctx: _GitExecCtx,
    *,
    divert_ref: str,
    status: Literal["conflict", "consolidation_diverted"],
    detail: str,
    changed: tuple[str, ...],
) -> SyncResult:
    rc, _, err = exec_git(
        ctx.runtime,
        ctx.handle,
        argv=("git", "push", "origin", f"HEAD:refs/heads/{divert_ref}"),
        cwd=ctx.mount.mount_path,
        env=ctx.env,
        deadline=ctx.deadline,
    )
    if rc != 0:
        raise PreconditionFailedError(f"Failed to push diversion branch '{divert_ref}': {err}")
    return SyncResult(
        status=status,
        commit_sha=_head_sha(ctx),
        branch=ctx.mount.branch,
        conflict_branch=divert_ref,
        detail=detail,
        changed_files=changed,
    )


def commit_and_push_safety_net(
    runtime: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    **options: Unpack[SafetyNetOptions],
) -> SyncResult:
    """Shift-end safety net: push uncommitted/unpushed agents/<id>/ edits on main; never force."""
    shift_token, agent_id, shift_id, deadline = (
        options["shift_token"],
        options["agent_id"],
        options["shift_id"],
        options.get("deadline"),
    )
    env = build_git_auth_env(mount.proxy_url, shift_token)
    ctx = _GitExecCtx(runtime=runtime, handle=handle, mount=mount, env=env, deadline=deadline)
    _, branch, _ = exec_git(
        runtime,
        handle,
        argv=("git", "rev-parse", "--abbrev-ref", "HEAD"),
        cwd=mount.mount_path,
        env=env,
        deadline=deadline,
    )
    if branch != mount.branch:
        return SyncResult(status="skipped_feature_branch", commit_sha=_head_sha(ctx), branch=branch)

    agent_dir = mount.agent_dir.strip("/")
    _, porcelain, _ = exec_git(
        runtime,
        handle,
        argv=("git", "status", "--porcelain", "--", agent_dir),
        cwd=mount.mount_path,
        env=env,
        deadline=deadline,
    )
    changed = parse_porcelain_paths(porcelain) if porcelain else ()
    if porcelain:
        exec_git(
            runtime,
            handle,
            argv=("git", "add", "--", agent_dir),
            cwd=mount.mount_path,
            env=env,
            deadline=deadline,
        )
        author_name = mount.git_author_name or agent_id
        author_email = mount.git_author_email or f"{agent_id}@sourdough.local"
        rc, _, err = exec_git(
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
                f"chore({agent_id}): save shift {shift_id} workspace updates",
                "--",
                agent_dir,
            ),
            cwd=mount.mount_path,
            env=env,
            deadline=deadline,
        )
        if rc != 0:
            raise PreconditionFailedError(f"Shift-end git commit failed: {err}")
    elif _unpushed_ahead_count(ctx) == 0:
        return SyncResult(status="clean", commit_sha=_head_sha(ctx), branch=branch)

    push_rc, _, push_err = exec_git(
        runtime,
        handle,
        argv=("git", "push", "origin", mount.branch),
        cwd=mount.mount_path,
        env=env,
        deadline=deadline,
    )
    if push_rc == 0:
        return SyncResult(
            status="synced",
            commit_sha=_head_sha(ctx),
            branch=mount.branch,
            changed_files=changed,
        )
    if "consolidation-review/" in push_err:
        return _divert_branch(
            ctx,
            divert_ref=f"consolidation-review/{agent_id}/{shift_id}",
            status="consolidation_diverted",
            detail=push_err,
            changed=changed,
        )

    rebase_rc, _, rebase_err = exec_git(
        runtime,
        handle,
        argv=("git", "pull", "--rebase", "origin", mount.branch),
        cwd=mount.mount_path,
        env=env,
        deadline=deadline,
    )
    if rebase_rc == 0:
        retry_rc, _, retry_err = exec_git(
            runtime,
            handle,
            argv=("git", "push", "origin", mount.branch),
            cwd=mount.mount_path,
            env=env,
            deadline=deadline,
        )
        if retry_rc == 0:
            return SyncResult(
                status="synced",
                commit_sha=_head_sha(ctx),
                branch=mount.branch,
                changed_files=changed,
            )
        if "consolidation-review/" in retry_err:
            return _divert_branch(
                ctx,
                divert_ref=f"consolidation-review/{agent_id}/{shift_id}",
                status="consolidation_diverted",
                detail=retry_err,
                changed=changed,
            )
        rebase_err = retry_err
    else:
        exec_git(
            runtime,
            handle,
            argv=("git", "rebase", "--abort"),
            cwd=mount.mount_path,
            env=env,
            deadline=deadline,
        )

    return _divert_branch(
        ctx,
        divert_ref=f"conflict/{agent_id}/{shift_id}",
        status="conflict",
        detail=rebase_err,
        changed=changed,
    )
