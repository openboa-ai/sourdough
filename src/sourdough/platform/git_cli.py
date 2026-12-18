"""Zero-trust host `git` CLI adapter (`shell=False`, explicit timeouts, CAS `update-ref`)."""

from __future__ import annotations

import asyncio
import os
import pathlib
import re
import shutil
import tempfile
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ConflictError, InvariantError, NotFoundError, ValidationError
from sourdough.platform.host_files import (
    delete_relpath_nofollow,
    mirror_untrusted_tree,
    write_relpath_nofollow,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

DEFAULT_GIT_TIMEOUT_SECONDS: Final[float] = 60.0
_GIT_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}\Z")
_GIT_REF_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._/-]{1,200}\Z")
_SAFE_GIT_ENV_KEYS: Final[tuple[str, ...]] = ("PATH", "HOME", "LANG", "LC_ALL")


def _clean_git_env(
    safe_dirs: Sequence[pathlib.Path] = (), *, allow_sha_fetch: bool = False
) -> dict[str, str]:
    env = {k: os.environ[k] for k in _SAFE_GIT_ENV_KEYS if k in os.environ}
    env.setdefault("PATH", "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
    env.update(
        {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    )
    pairs: list[tuple[str, str]] = [("core.hooksPath", "/dev/null")]
    if allow_sha_fetch:
        pairs.append(("uploadpack.allowAnySHA1InWant", "true"))
    seen: set[str] = set()
    for raw_dir in safe_dirs:
        res = raw_dir.resolve()
        for cand in (res, res / ".git") if (res / ".git").is_dir() else (res,):
            if (rendered := str(cand)) not in seen:
                seen.add(rendered)
                pairs.append(("safe.directory", rendered))
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for idx, (k, v) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{idx}"], env[f"GIT_CONFIG_VALUE_{idx}"] = k, v
    return env


def _validate_sha(sha: str) -> str:
    if _GIT_SHA_RE.fullmatch(sha) is None:
        raise ValidationError("invalid_git_sha", f"Invalid Git SHA: {sha!r}")
    return sha


def _validate_ref(ref: str) -> str:
    if _GIT_REF_RE.fullmatch(ref) is None or ".." in ref or ref.startswith(("/", "-")):
        raise ValidationError("invalid_git_ref", f"Invalid Git ref: {ref!r}")
    return ref


async def run_git(
    args: Sequence[str],
    *,
    cwd: pathlib.Path | None = None,
    timeout: float = DEFAULT_GIT_TIMEOUT_SECONDS,
    check: bool = True,
    safe_dirs: Sequence[pathlib.Path] = (),
    allow_sha_fetch: bool = False,
) -> tuple[int, str, str]:
    """Run host `git` with `shell=False`, isolated config, and explicit timeout."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd) if cwd is not None else None,
        env=_clean_git_env(safe_dirs, allow_sha_fetch=allow_sha_fetch),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise InvariantError("git_timeout", f"git {' '.join(args[:2])} timed out.") from exc
    code = proc.returncode if proc.returncode is not None else -1
    out = out_b.decode("utf-8", errors="replace")
    err = err_b.decode("utf-8", errors="replace")
    if check and code != 0:
        sub = next((a for a in args if not a.startswith("-") and "/" not in a), "cmd")
        raise InvariantError(
            "git_command_failed",
            f"git {sub} failed (rc={code}): {err.strip() or out.strip()}",
        )
    return code, out, err


async def init_bare_company_repo(
    bare_dir: pathlib.Path,
    *,
    initial_files: Mapping[str, str],
    default_branch: str = "main",
) -> str:
    """Create a bare Git repo seeded with `initial_files` on `default_branch` and return HEAD."""
    branch = _validate_ref(default_branch)
    bare_dir.parent.mkdir(parents=True, exist_ok=True)
    if bare_dir.exists():
        raise ConflictError("repo_exists", f"Repository already exists: {bare_dir}")
    await run_git(("init", "--bare", f"--initial-branch={branch}", str(bare_dir)))
    with tempfile.TemporaryDirectory(prefix="sd-git-seed-") as tmp:
        seed_dir = pathlib.Path(tmp) / "seed"
        await run_git(("clone", str(bare_dir), str(seed_dir)))
        await run_git(("checkout", "-B", branch), cwd=seed_dir)
        for rel_path, content in sorted(initial_files.items()):
            target = seed_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        await run_git(("add", "-A"), cwd=seed_dir)
        await run_git(
            (
                "-c",
                "user.name=Sourdough OS",
                "-c",
                "user.email=sourdough@local",
                "commit",
                "-m",
                "Initialize company workspace",
            ),
            cwd=seed_dir,
        )
        await run_git(("push", "origin", f"HEAD:refs/heads/{branch}"), cwd=seed_dir)
    return await resolve_ref_sha(bare_dir, f"refs/heads/{branch}")


async def resolve_ref_sha(repo_path: pathlib.Path, ref: str = "HEAD") -> str:
    """Resolve `ref` inside `repo_path` to its 40-hex commit SHA."""
    safe_ref = _validate_ref(ref)
    code, out, _ = await run_git(
        (
            *_repo_flag(repo_path),
            "rev-parse",
            "--verify",
            f"{safe_ref}^{{commit}}",
        ),
        check=False,
        safe_dirs=(repo_path,),
    )
    if code != 0:
        raise NotFoundError("git_ref_not_found", f"Git ref {ref!r} not found.")
    return _validate_sha(out.strip())


def _repo_flag(repo_path: pathlib.Path) -> tuple[str, str]:
    if (repo_path / "HEAD").is_file() and not (repo_path / ".git").exists():
        return ("--git-dir", str(repo_path))
    return ("-C", str(repo_path))


async def resolve_git_dir(repo_path: pathlib.Path) -> pathlib.Path:
    """Resolve the absolute `.git` (or bare) directory for `repo_path`."""
    if (repo_path / "HEAD").is_file() and not (repo_path / ".git").exists():
        return repo_path.resolve()
    _, out, _ = await run_git(
        ("-C", str(repo_path), "rev-parse", "--absolute-git-dir"), safe_dirs=(repo_path,)
    )
    return pathlib.Path(out.strip()).resolve()


async def read_file_bytes_at_ref(
    repo_path: pathlib.Path, rel_path: str, *, ref: str = "refs/heads/main"
) -> bytes | None:
    """Read raw file bytes at `ref:rel_path`, returning `None` if absent."""
    safe_ref = _validate_ref(ref)
    return await _run_git_stdout_bytes(
        (*_repo_flag(repo_path), "show", f"{safe_ref}:{rel_path}"),
        safe_dirs=(repo_path,),
    )


async def read_file_at_ref(
    repo_path: pathlib.Path, rel_path: str, *, ref: str = "refs/heads/main"
) -> str:
    """Read UTF-8 file text at `ref:rel_path` without checking out a working tree."""
    safe_ref = _validate_ref(ref)
    code, out, _ = await run_git(
        (*_repo_flag(repo_path), "show", f"{safe_ref}:{rel_path}"),
        check=False,
        safe_dirs=(repo_path,),
    )
    if code != 0:
        raise NotFoundError("workspace_file_not_found", f"File {rel_path!r} not found at {ref!r}.")
    return out


async def list_files_at_ref(
    repo_path: pathlib.Path, *, ref: str = "refs/heads/main", prefix: str = ""
) -> tuple[str, ...]:
    """List tracked file paths under `prefix` at `ref` without Git C-quoting or stripping."""
    safe_ref = _validate_ref(ref)
    args = [*_repo_flag(repo_path), "ls-tree", "-r", "-z", "--name-only", safe_ref]
    if prefix:
        args.extend(["--", prefix])
    raw = await _run_git_stdout_bytes(args, safe_dirs=(repo_path,))
    if raw is None:
        return ()
    return tuple(
        sorted(
            part.decode("utf-8", errors="surrogateescape") for part in raw.split(b"\x00") if part
        )
    )


async def _ensure_commit_present(
    dest_dir: pathlib.Path, *, repo_path: pathlib.Path, ref_or_sha: str, required: bool
) -> None:
    safe_target = _validate_ref(ref_or_sha)
    code, _, _ = await run_git(
        ("cat-file", "-e", f"{safe_target}^{{commit}}"), cwd=dest_dir, check=False
    )
    if code == 0:
        return
    is_raw_sha = _GIT_SHA_RE.fullmatch(safe_target) is not None
    await run_git(
        ("fetch", "--no-tags", "--no-write-fetch-head", "origin", safe_target),
        cwd=dest_dir,
        check=required,
        safe_dirs=(repo_path,),
        allow_sha_fetch=is_raw_sha,
    )
    if required:
        await run_git(("cat-file", "-e", f"{safe_target}^{{commit}}"), cwd=dest_dir, check=True)


async def clone_standalone(
    repo_path: pathlib.Path,
    dest_dir: pathlib.Path,
    *,
    commit_sha: str,
    remote_url: str | None = None,
    default_branch: str | None = None,
    checkout_branch: bool = True,
    author_name: str = "Sourdough Agent",
    author_email: str = "agent@sourdough.local",
    wip_ref: str | None = None,
    extra_fetch_refs: Sequence[str] = (),
) -> bool:
    """Create worker clone at `commit_sha`, pointing `origin` to `remote_url` (zero host paths)."""
    sha = _validate_sha(commit_sha)
    branch = _validate_ref(default_branch) if default_branch is not None else None
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    clone_args: list[str] = ["clone", "--no-local", "--no-tags", "--single-branch"]
    if branch is not None:
        clone_args.extend(["--branch", branch])
    clone_args.extend([str(repo_path), str(dest_dir)])
    await run_git(clone_args, safe_dirs=(repo_path,))
    for extra_ref in extra_fetch_refs:
        await _ensure_commit_present(
            dest_dir, repo_path=repo_path, ref_or_sha=extra_ref, required=False
        )
    await _ensure_commit_present(dest_dir, repo_path=repo_path, ref_or_sha=sha, required=True)
    if checkout_branch and branch is not None:
        await run_git(("checkout", "-B", branch, sha), cwd=dest_dir)
    else:
        await run_git(("checkout", "--detach", sha), cwd=dest_dir)
    wip_conflicted = False
    if wip_ref is not None:
        safe_wip = _validate_ref(wip_ref)
        code, _, _ = await run_git(
            ("fetch", "origin", safe_wip), cwd=dest_dir, check=False, safe_dirs=(repo_path,)
        )
        if code == 0:
            cp_code, _, _ = await run_git(
                (
                    "-c",
                    "user.name=Sourdough OS",
                    "-c",
                    "user.email=sourdough@local",
                    "cherry-pick",
                    "--no-commit",
                    "FETCH_HEAD",
                ),
                cwd=dest_dir,
                check=False,
            )
            if cp_code == 0:
                await run_git(("reset",), cwd=dest_dir, check=False)
            else:
                await run_git(("cherry-pick", "--abort"), cwd=dest_dir, check=False)
                await run_git(("reset", "--hard", sha), cwd=dest_dir)
                await run_git(("clean", "-fd"), cwd=dest_dir)
                wip_conflicted = True
    await run_git(("config", "user.name", author_name), cwd=dest_dir)
    await run_git(("config", "user.email", author_email), cwd=dest_dir)
    if remote_url:
        await run_git(("remote", "set-url", "origin", remote_url), cwd=dest_dir)
        if checkout_branch and branch is not None:
            await run_git(("update-ref", f"refs/remotes/origin/{branch}", sha), cwd=dest_dir)
            await run_git(("config", f"branch.{branch}.remote", "origin"), cwd=dest_dir)
            await run_git(
                ("config", f"branch.{branch}.merge", f"refs/heads/{branch}"), cwd=dest_dir
            )
    else:
        await run_git(("remote", "remove", "origin"), cwd=dest_dir)
    shutil.rmtree(dest_dir / ".git" / "logs", ignore_errors=True)
    (dest_dir / ".git" / "FETCH_HEAD").unlink(missing_ok=True)
    return wip_conflicted


async def prepare_merged_check_tree(
    repo_path: pathlib.Path,
    dest_dir: pathlib.Path,
    *,
    branch_head_sha: str,
    checked_sha: str,
    default_branch: str | None = None,
    candidate_repo_path: pathlib.Path | None = None,
    post_merge_validator: Callable[[pathlib.Path, str], Awaitable[None]] | None = None,
) -> None:
    """Materialize the exact merged tree of `checked_sha` onto `branch_head_sha` for checks."""
    head = _validate_sha(branch_head_sha)
    cand = _validate_sha(checked_sha)
    branch = _validate_ref(default_branch) if default_branch is not None else None
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    clone_args: list[str] = ["clone", "--no-local", "--no-tags", "--single-branch"]
    if branch is not None:
        clone_args.extend(["--branch", branch])
    clone_args.extend([str(repo_path), str(dest_dir)])
    await run_git(clone_args, safe_dirs=(repo_path,))
    await _ensure_commit_present(dest_dir, repo_path=repo_path, ref_or_sha=head, required=True)
    await run_git(("checkout", "--detach", head), cwd=dest_dir)
    if cand != head:
        if candidate_repo_path is not None:
            await run_git(
                ("fetch", "--no-tags", "--no-write-fetch-head", str(candidate_repo_path), cand),
                cwd=dest_dir,
                safe_dirs=(repo_path, candidate_repo_path),
                allow_sha_fetch=True,
            )
        else:
            await _ensure_commit_present(
                dest_dir, repo_path=repo_path, ref_or_sha=cand, required=True
            )
        code, out, err = await run_git(
            (
                "-c",
                "user.name=Sourdough OS",
                "-c",
                "user.email=sourdough@local",
                "merge",
                "--no-ff",
                "-m",
                "Standing check merge",
                cand,
            ),
            cwd=dest_dir,
            check=False,
        )
        if code != 0:
            raise ConflictError(
                "merge_conflict",
                f"Changeset {cand[:8]} conflicted against {head[:8]}: {(err or out).strip()[:200]}",
            )
    if post_merge_validator is not None:
        _, merged_out, _ = await run_git(("rev-parse", "HEAD"), cwd=dest_dir)
        await post_merge_validator(dest_dir, _validate_sha(merged_out.strip()))
    await run_git(("remote", "remove", "origin"), cwd=dest_dir)


async def fetch_verified_commit(
    repo_path: pathlib.Path,
    source_repo: pathlib.Path,
    *,
    commit_sha: str,
    target_ref: str,
) -> None:
    """Fetch a verified commit from isolated staging `source_repo` into `repo_path:target_ref`."""
    sha = _validate_sha(commit_sha)
    ref = _validate_ref(target_ref)
    await run_git(
        (
            *_repo_flag(repo_path),
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--force",
            str(source_repo),
            f"{sha}:{ref}",
        ),
        safe_dirs=(repo_path, source_repo),
        allow_sha_fetch=True,
    )


async def _run_git_stdout_bytes(
    args: Sequence[str], *, safe_dirs: Sequence[pathlib.Path] = ()
) -> bytes | None:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        env=_clean_git_env(safe_dirs),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=DEFAULT_GIT_TIMEOUT_SECONDS)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    return out_b if proc.returncode == 0 else None


def _parse_raw_z_diff(raw: bytes) -> tuple[list[str], list[tuple[str, str]]]:
    """Parse `git diff -z --raw --no-renames` into `(deletes, [(rel_path, new_mode), ...])`."""
    tokens = raw.split(b"\x00")
    deletes: list[str] = []
    writes: list[tuple[str, str]] = []
    idx = 0
    while idx + 1 < len(tokens):
        header_b = tokens[idx]
        path_b = tokens[idx + 1]
        idx += 2
        if not header_b or not path_b:
            continue
        header = header_b.decode("utf-8", errors="replace").lstrip(":")
        parts = header.split()
        if len(parts) < 5:
            continue
        new_mode, status = parts[1], parts[4]
        rel_path = path_b.decode("utf-8", errors="strict")
        if status == "D":
            deletes.append(rel_path)
        else:
            writes.append((rel_path, new_mode))
    return deletes, writes


def _is_git_metadata_path(rel_path: str) -> bool:
    return any(p.lower() in {".git", ".gitmodules"} for p in pathlib.PurePosixPath(rel_path).parts)


async def sync_clone_non_overlapping_files(
    repo_path: pathlib.Path,
    clone_dir: pathlib.Path,
    *,
    old_base_sha: str,
    new_base_sha: str,
    skip_paths: frozenset[str] = frozenset(),
) -> None:
    """Sync intervening file changes from `new_base_sha` via `dir_fd` + `O_NOFOLLOW`."""
    old_sha = _validate_sha(old_base_sha)
    new_sha = _validate_sha(new_base_sha)
    if old_sha == new_sha:
        return
    raw_diff = await _run_git_stdout_bytes(
        [*_repo_flag(repo_path), "diff", "-z", "--raw", "--no-renames", old_sha, new_sha],
        safe_dirs=(repo_path,),
    )
    if raw_diff is None:
        raise InvariantError(
            "git_sync_diff_failed",
            f"Failed to compute git diff {old_sha[:8]}..{new_sha[:8]} during clone sync.",
        )
    if not raw_diff:
        return
    deletes, writes = _parse_raw_z_diff(raw_diff)
    for rel_path in deletes:
        if rel_path in skip_paths or _is_git_metadata_path(rel_path):
            continue
        delete_relpath_nofollow(clone_dir, rel_path)
    for rel_path, new_mode in writes:
        if (
            rel_path in skip_paths
            or _is_git_metadata_path(rel_path)
            or new_mode not in {"100644", "100755"}
        ):
            continue
        blob = await _run_git_stdout_bytes(
            [*_repo_flag(repo_path), "show", f"{new_sha}:{rel_path}"],
            safe_dirs=(repo_path,),
        )
        if blob is None:
            raise InvariantError(
                "git_sync_blob_failed",
                f"Failed to read git blob {new_sha[:8]}:{rel_path} during clone sync.",
            )
        file_mode = 0o755 if new_mode == "100755" else 0o644
        write_relpath_nofollow(clone_dir, rel_path, blob, mode=file_mode)


async def _list_untrusted_dirty_paths(
    repo_path: pathlib.Path,
    untrusted_clone: pathlib.Path,
    staging_root: pathlib.Path,
    *,
    base_sha: str,
) -> frozenset[str]:
    staging_root.mkdir(parents=True, exist_ok=True)
    stage_dir = pathlib.Path(tempfile.mkdtemp(prefix="sd-sync-", dir=str(staging_root)))
    try:
        await run_git(("clone", str(repo_path), str(stage_dir)), safe_dirs=(repo_path,))
        await _ensure_commit_present(
            stage_dir, repo_path=repo_path, ref_or_sha=base_sha, required=True
        )
        await run_git(("checkout", "--detach", base_sha), cwd=stage_dir)
        mirror_untrusted_tree(untrusted_clone, stage_dir)
        await run_git(("add", "-A"), cwd=stage_dir)
        raw_names = await _run_git_stdout_bytes(
            ("-C", str(stage_dir), "diff", "--cached", "--name-only", "--no-renames", "-z")
        )
        if raw_names is None:
            raise InvariantError("git_sync_dirty_failed", "Failed to compute dirty clone paths.")
        return frozenset(p.decode("utf-8", errors="strict") for p in raw_names.split(b"\x00") if p)
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


async def sync_or_detect_overlap(
    repo_path: pathlib.Path,
    clone_dir: pathlib.Path,
    staging_root: pathlib.Path,
    *,
    old_base_sha: str,
    new_base_sha: str,
) -> tuple[bool, tuple[str, ...]]:
    """Sync `old_base_sha..new_base_sha` into `clone_dir` if disjoint from local edits."""
    old_sha, new_sha = _validate_sha(old_base_sha), _validate_sha(new_base_sha)
    if old_sha == new_sha:
        return True, ()
    raw_diff = await _run_git_stdout_bytes(
        [*_repo_flag(repo_path), "diff", "-z", "--raw", "--no-renames", old_sha, new_sha],
        safe_dirs=(repo_path,),
    )
    if raw_diff is None:
        raise InvariantError(
            "git_sync_diff_failed", f"Failed git diff {old_sha[:8]}..{new_sha[:8]} during sync."
        )
    if not raw_diff:
        return True, ()
    deletes, writes = _parse_raw_z_diff(raw_diff)
    upstream_paths = frozenset(
        p for p in (*deletes, *(rel for rel, _ in writes)) if not _is_git_metadata_path(p)
    )
    if not upstream_paths:
        return True, ()
    local_dirty = await _list_untrusted_dirty_paths(
        repo_path, clone_dir, staging_root, base_sha=old_sha
    )
    if overlap := (local_dirty & upstream_paths):
        return False, tuple(sorted(overlap))
    await sync_clone_non_overlapping_files(
        repo_path, clone_dir, old_base_sha=old_sha, new_base_sha=new_sha, skip_paths=local_dirty
    )
    return True, tuple(sorted(upstream_paths))


async def stage_mirror_commit(
    repo_path: pathlib.Path,
    untrusted_clone: pathlib.Path,
    staging_root: pathlib.Path,
    *,
    base_sha: str,
    target_ref: str,
    commit_message: str,
    author_name: str = "Sourdough Agent",
    author_email: str = "agent@sourdough.local",
    validate_staged: Callable[[pathlib.Path, tuple[str, ...]], None] | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Mirror `untrusted_clone` via `O_NOFOLLOW` into a host clone, validate, commit, and push."""
    base = _validate_sha(base_sha)
    ref = _validate_ref(target_ref)
    staging_root.mkdir(parents=True, exist_ok=True)
    stage_dir = pathlib.Path(tempfile.mkdtemp(prefix="sd-stage-", dir=str(staging_root)))
    try:
        await run_git(("clone", str(repo_path), str(stage_dir)), safe_dirs=(repo_path,))
        await _ensure_commit_present(stage_dir, repo_path=repo_path, ref_or_sha=base, required=True)
        await run_git(("checkout", "--detach", base), cwd=stage_dir)
        mirror_untrusted_tree(untrusted_clone, stage_dir)
        await run_git(("add", "-A"), cwd=stage_dir)
        raw_names = await _run_git_stdout_bytes(
            ("-C", str(stage_dir), "diff", "--cached", "--name-only", "--no-renames", "-z")
        )
        if raw_names is None:
            raise InvariantError(
                "git_stage_diff_failed", "Failed to enumerate staged submission paths."
            )
        changed = tuple(
            sorted(p.decode("utf-8", errors="strict") for p in raw_names.split(b"\x00") if p)
        )
        if not changed:
            return base, ()
        if validate_staged is not None:
            validate_staged(stage_dir, changed)
        await run_git(
            (
                "-c",
                f"user.name={author_name}",
                "-c",
                f"user.email={author_email}",
                "commit",
                "-m",
                commit_message,
            ),
            cwd=stage_dir,
        )
        _, head_out, _ = await run_git(("rev-parse", "HEAD"), cwd=stage_dir)
        new_sha = _validate_sha(head_out.strip())
        await _fetch_local(repo_path, stage_dir, f"HEAD:{ref}", force=True)
        return new_sha, changed
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


async def _fetch_local(
    repo_path: pathlib.Path, source_dir: pathlib.Path, refspec: str, *, force: bool = False
) -> None:
    flags = (
        ("--no-tags", "--no-write-fetch-head", "--force")
        if force
        else ("--no-tags", "--no-write-fetch-head")
    )
    await run_git(
        (*_repo_flag(repo_path), "fetch", *flags, str(source_dir), refspec),
        safe_dirs=(repo_path, source_dir),
    )


async def update_ref_cas(
    repo_path: pathlib.Path,
    *,
    ref: str,
    new_sha: str,
    expected_old_sha: str,
) -> None:
    """Atomically advance `ref` from `expected_old_sha` to `new_sha` via Git CAS."""
    safe_ref = _validate_ref(ref)
    n_sha = _validate_sha(new_sha)
    o_sha = _validate_sha(expected_old_sha)
    code, _, err = await run_git(
        (*_repo_flag(repo_path), "update-ref", safe_ref, n_sha, o_sha),
        check=False,
        safe_dirs=(repo_path,),
    )
    if code != 0:
        raise ConflictError("git_cas_conflict", f"CAS update-ref failed for {safe_ref}: {err}")


async def _publish_branch_cas(
    repo_path: pathlib.Path,
    source_dir: pathlib.Path,
    *,
    branch: str,
    new_sha: str,
    expected_old_sha: str,
) -> None:
    """Publish `new_sha` from `source_dir` onto `repo_path`'s `branch` with atomic CAS."""
    _, bare_out, _ = await run_git(
        (*_repo_flag(repo_path), "rev-parse", "--is-bare-repository"), safe_dirs=(repo_path,)
    )
    checked_out_target = False
    if bare_out.strip() != "true":
        head_code, head_out, _ = await run_git(
            ("-C", str(repo_path), "symbolic-ref", "-q", "HEAD"),
            check=False,
            safe_dirs=(repo_path,),
        )
        checked_out_target = head_code == 0 and head_out.strip() == f"refs/heads/{branch}"
        if checked_out_target:
            _, status_out, _ = await run_git(
                ("-C", str(repo_path), "status", "--porcelain"), safe_dirs=(repo_path,)
            )
            if status_out.strip():
                raise ConflictError(
                    "workspace_worktree_dirty",
                    f"Attached Git workspace {repo_path.name!r} has uncommitted changes "
                    f"on {branch!r}.",
                )
    await _fetch_local(repo_path, source_dir, "HEAD")
    await update_ref_cas(
        repo_path, ref=f"refs/heads/{branch}", new_sha=new_sha, expected_old_sha=expected_old_sha
    )
    if checked_out_target:
        await run_git(
            ("-C", str(repo_path), "read-tree", "-u", "--reset", "HEAD"), safe_dirs=(repo_path,)
        )


async def merge_changeset_cas(
    repo_path: pathlib.Path,
    staging_root: pathlib.Path,
    *,
    branch: str,
    checked_sha: str,
    expected_branch_sha: str,
    commit_subject: str,
    trailers: Mapping[str, str],
    post_merge_validator: Callable[[pathlib.Path, str], Awaitable[None]] | None = None,
) -> str:
    """Merge `checked_sha` onto `branch` with `--no-ff` + trailers and CAS `update-ref`."""
    safe_branch = _validate_ref(branch)
    c_sha = _validate_sha(checked_sha)
    old_sha = _validate_sha(expected_branch_sha)
    staging_root.mkdir(parents=True, exist_ok=True)
    merge_dir = pathlib.Path(tempfile.mkdtemp(prefix="sd-merge-", dir=str(staging_root)))
    try:
        await run_git(("clone", str(repo_path), str(merge_dir)), safe_dirs=(repo_path,))
        await _ensure_commit_present(
            merge_dir, repo_path=repo_path, ref_or_sha=old_sha, required=True
        )
        await run_git(("checkout", "--detach", old_sha), cwd=merge_dir)
        await _ensure_commit_present(
            merge_dir, repo_path=repo_path, ref_or_sha=c_sha, required=True
        )
        trailer_lines = "\n".join(f"{k}: {v}" for k, v in sorted(trailers.items()))
        full_msg = f"{commit_subject}\n\n{trailer_lines}\n"
        code, _, err = await run_git(
            (
                "-c",
                "user.name=Sourdough OS",
                "-c",
                "user.email=sourdough@local",
                "merge",
                "--no-ff",
                "-m",
                full_msg,
                c_sha,
            ),
            cwd=merge_dir,
            check=False,
        )
        if code != 0:
            raise ConflictError("merge_conflict", f"Merge conflict on {safe_branch}: {err.strip()}")
        _, out, _ = await run_git(("rev-parse", "HEAD"), cwd=merge_dir)
        merge_sha = _validate_sha(out.strip())
        if post_merge_validator is not None:
            await post_merge_validator(merge_dir, merge_sha)
        await _publish_branch_cas(
            repo_path,
            merge_dir,
            branch=safe_branch,
            new_sha=merge_sha,
            expected_old_sha=old_sha,
        )
        return merge_sha
    finally:
        shutil.rmtree(merge_dir, ignore_errors=True)


async def revert_changeset_cas(
    repo_path: pathlib.Path,
    staging_root: pathlib.Path,
    *,
    branch: str,
    merge_sha: str,
    expected_branch_sha: str,
    reason: str,
) -> str:
    """Revert `merge_sha` (`-m 1`) onto `branch` via CAS `force-with-lease` (`409` on conflict)."""
    safe_branch = _validate_ref(branch)
    m_sha = _validate_sha(merge_sha)
    old_sha = _validate_sha(expected_branch_sha)
    staging_root.mkdir(parents=True, exist_ok=True)
    rev_dir = pathlib.Path(tempfile.mkdtemp(prefix="sd-revert-", dir=str(staging_root)))
    try:
        await run_git(("clone", str(repo_path), str(rev_dir)), safe_dirs=(repo_path,))
        await run_git(("checkout", "--detach", old_sha), cwd=rev_dir)
        code, _, err = await run_git(
            (
                "-c",
                "user.name=Sourdough OS",
                "-c",
                "user.email=sourdough@local",
                "revert",
                "-m",
                "1",
                "--no-edit",
                m_sha,
            ),
            cwd=rev_dir,
            check=False,
        )
        if code != 0:
            raise ConflictError("revert_conflict", f"Revert conflict for {m_sha}: {err.strip()}")
        await run_git(
            (
                "-c",
                "user.name=Sourdough OS",
                "-c",
                "user.email=sourdough@local",
                "commit",
                "--amend",
                "-m",
                f"Revert changeset {m_sha[:12]}\n\nReason: {reason}\n",
            ),
            cwd=rev_dir,
        )
        _, out, _ = await run_git(("rev-parse", "HEAD"), cwd=rev_dir)
        reverted_sha = _validate_sha(out.strip())
        await _publish_branch_cas(
            repo_path,
            rev_dir,
            branch=safe_branch,
            new_sha=reverted_sha,
            expected_old_sha=old_sha,
        )
        return reverted_sha
    finally:
        shutil.rmtree(rev_dir, ignore_errors=True)


async def find_commit_by_trailer(
    repo_path: pathlib.Path,
    *,
    branch: str,
    trailer_key: str,
    trailer_value: str,
) -> str | None:
    """Locate a commit on `branch` containing `trailer_key: trailer_value` for crash convergence."""
    safe_branch = _validate_ref(branch)
    needle = f"{trailer_key}: {trailer_value}"
    code, out, _ = await run_git(
        (
            *_repo_flag(repo_path),
            "log",
            f"refs/heads/{safe_branch}",
            "--fixed-strings",
            f"--grep={needle}",
            "--format=%H",
            "-n",
            "1",
        ),
        check=False,
        safe_dirs=(repo_path,),
    )
    if code != 0 or not out.strip():
        return None
    return _validate_sha(out.strip())


async def commit_direct_files_cas(
    repo_path: pathlib.Path,
    staging_root: pathlib.Path,
    *,
    branch: str,
    expected_branch_sha: str,
    files: Mapping[str, str],
    commit_message: str,
) -> str:
    """Commit founder/system files directly onto `branch` using CAS `force-with-lease`."""
    safe_branch = _validate_ref(branch)
    old_sha = _validate_sha(expected_branch_sha)
    staging_root.mkdir(parents=True, exist_ok=True)
    work_dir = pathlib.Path(tempfile.mkdtemp(prefix="sd-direct-", dir=str(staging_root)))
    try:
        await run_git(("clone", str(repo_path), str(work_dir)), safe_dirs=(repo_path,))
        await run_git(("checkout", "--detach", old_sha), cwd=work_dir)
        for rel, content in sorted(files.items()):
            write_relpath_nofollow(work_dir, rel, content.encode("utf-8"))
        await run_git(("add", "-A"), cwd=work_dir)
        _, diff_out, _ = await run_git(("diff", "--cached", "--name-only"), cwd=work_dir)
        if not diff_out.strip():
            return old_sha
        await run_git(
            (
                "-c",
                "user.name=Sourdough OS",
                "-c",
                "user.email=sourdough@local",
                "commit",
                "-m",
                commit_message,
            ),
            cwd=work_dir,
        )
        _, out, _ = await run_git(("rev-parse", "HEAD"), cwd=work_dir)
        new_sha = _validate_sha(out.strip())
        await _publish_branch_cas(
            repo_path,
            work_dir,
            branch=safe_branch,
            new_sha=new_sha,
            expected_old_sha=old_sha,
        )
        return new_sha
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
