"""Push-time Git tree, commit-graph, symlink-chain, and blob secret boundary validation."""

from __future__ import annotations

import asyncio
import contextlib
import pathlib
import re
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ForbiddenError, InvariantError, ValidationError
from sourdough.domain.policy import normalize_repo_path
from sourdough.platform.git_cli import (
    DEFAULT_GIT_TIMEOUT_SECONDS,
    _clean_git_env,
    _run_git_stdout_bytes,
    run_git,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.platform.secrets import SecretScrubber

MAX_GIT_HTTP_BODY_BYTES: Final[int] = 64 * 1024 * 1024
MAX_PUSH_CHANGED_FILES: Final[int] = 2_000
MAX_PUSH_BLOB_BYTES: Final[int] = 16 * 1024 * 1024
MAX_PUSH_TREE_BYTES: Final[int] = 16 * 1024 * 1024
MAX_PUSH_COMMIT_BYTES: Final[int] = 1 * 1024 * 1024
MAX_PUSH_COMMITS: Final[int] = 256
MAX_PUSH_OBJECTS: Final[int] = 5_000
_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}\Z")
GitDiffEntry = tuple[str, str, str, str]  # (rel_path, new_mode, new_blob_sha, status)


MAX_GIT_STDERR_BYTES: Final[int] = 1 * 1024 * 1024


async def _read_stream_bounded(
    stream: asyncio.StreamReader | None, *, limit: int, err_code: str
) -> bytes:
    if stream is None:
        return b""
    chunks: list[bytes] = []
    total = 0
    while chunk := await stream.read(65_536):
        total += len(chunk)
        if total > limit:
            raise ValidationError(err_code, f"Git subprocess output exceeded {limit} bytes.")
        chunks.append(chunk)
    return b"".join(chunks)


async def _write_stdin_closed(stdin: asyncio.StreamWriter | None, stdin_bytes: bytes) -> None:
    if stdin is None:
        return
    try:
        if stdin_bytes:
            stdin.write(stdin_bytes)
            await stdin.drain()
    except BrokenPipeError, ConnectionResetError:
        pass
    finally:
        stdin.close()


async def _cleanup_git_rpc_proc(
    proc: asyncio.subprocess.Process, tasks: Sequence[asyncio.Task[object]]
) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    if proc.stdin is not None:
        with contextlib.suppress(OSError):
            proc.stdin.close()
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            with contextlib.suppress(OSError, TimeoutError):
                async with asyncio.timeout(2.0):
                    while await stream.read(65_536):
                        pass
    if proc.returncode is None:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(2.0):
                await proc.wait()


async def run_git_rpc(
    args: Sequence[str],
    *,
    stdin_bytes: bytes = b"",
    safe_dirs: Sequence[pathlib.Path] = (),
    max_stdout_bytes: int = MAX_GIT_HTTP_BODY_BYTES,
) -> tuple[int, bytes, str]:
    """Execute one bounded Git subprocess with capped stdout/stderr and timeout."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        env=_clean_git_env(safe_dirs),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    t_in: asyncio.Task[None] = asyncio.create_task(_write_stdin_closed(proc.stdin, stdin_bytes))
    t_out: asyncio.Task[bytes] = asyncio.create_task(
        _read_stream_bounded(proc.stdout, limit=max_stdout_bytes, err_code="git_response_too_large")
    )
    t_err: asyncio.Task[bytes] = asyncio.create_task(
        _read_stream_bounded(
            proc.stderr, limit=MAX_GIT_STDERR_BYTES, err_code="git_stderr_too_large"
        )
    )
    tasks: tuple[asyncio.Task[object], ...] = (t_in, t_out, t_err)
    try:
        async with asyncio.timeout(DEFAULT_GIT_TIMEOUT_SECONDS):
            _, out_b, err_b = await asyncio.gather(t_in, t_out, t_err)
            rc = await proc.wait()
    except TimeoutError as exc:
        await _cleanup_git_rpc_proc(proc, tasks)
        raise InvariantError("git_rpc_timeout", "Git Smart-HTTP subprocess timed out.") from exc
    except BaseException:
        await _cleanup_git_rpc_proc(proc, tasks)
        raise
    return rc, out_b, err_b.decode("utf-8", errors="replace")


def _decode_rel_symlink_target(rel_path: str, raw: bytes | str) -> str:
    if isinstance(raw, bytes):
        try:
            target = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ForbiddenError("symlink_rejected", f"Non-UTF8 symlink: {rel_path}") from exc
    else:
        target = raw
    if not target or "\x00" in target or "\\" in target or target.startswith("/"):
        raise ForbiddenError("symlink_rejected", f"Escaping symlink rejected: {rel_path}")
    return target


def _build_lower_symlink_map(symlink_map: Mapping[str, str] | None) -> dict[str, str]:
    lower_map: dict[str, str] = {}
    if not symlink_map:
        return lower_map
    for k, v in symlink_map.items():
        kl = k.lower()
        if kl in lower_map:
            raise ForbiddenError("symlink_rejected", f"Case-colliding symlink path: {k}")
        lower_map[kl] = v
    return lower_map


def assert_safe_intra_repo_symlink(
    rel_path: str, target_bytes: bytes, *, symlink_map: Mapping[str, str] | None = None
) -> None:
    """Allow safe relative intra-repo symlinks while blocking escapes, chains, loops, and `.git`."""
    target = _decode_rel_symlink_target(rel_path, target_bytes)
    lower_map = _build_lower_symlink_map(symlink_map)
    cur = [p for p in pathlib.PurePosixPath(rel_path).parent.parts if p != "."]
    queue = target.split("/")
    hops = 0
    while queue:
        seg = queue.pop(0)
        if seg in {"", "."}:
            continue
        if seg == "..":
            if not cur:
                raise ForbiddenError("symlink_rejected", f"Escaping symlink: {rel_path}")
            cur.pop()
            continue
        if seg.lower() == ".git":
            raise ForbiddenError("symlink_rejected", f"Symlink into .git rejected: {rel_path}")
        cur.append(seg)
        joined_low = "/".join(cur).lower()
        if lower_map and joined_low in lower_map:
            hops += 1
            if hops > 16:
                raise ForbiddenError("symlink_rejected", f"Symlink chain/loop: {rel_path}")
            next_t = _decode_rel_symlink_target(rel_path, lower_map[joined_low])
            cur.pop()
            queue = next_t.split("/") + queue


async def _batch_read_blobs(stage_bare: pathlib.Path, shas: Sequence[str]) -> dict[str, bytes]:
    if not shas:
        return {}
    rc, raw_out, _ = await run_git_rpc(
        ("--git-dir", str(stage_bare), "cat-file", "--batch"),
        stdin_bytes=("\n".join(shas) + "\n").encode("ascii"),
    )
    if rc != 0:
        raise InvariantError("git_blob_read_failed", "Failed to batch-read pushed Git blobs.")
    blobs, pos = {}, 0
    for expected_sha in shas:
        nl = raw_out.find(b"\n", pos)
        if nl < 0:
            raise InvariantError("git_blob_read_failed", "Truncated git cat-file --batch stream.")
        hdr = raw_out[pos:nl].decode("utf-8", errors="replace").split(" ")
        pos = nl + 1
        if len(hdr) != 3 or hdr[0] != expected_sha or hdr[1] != "blob":
            raise InvariantError("git_blob_read_failed", f"Missing blob {expected_sha[:12]}.")
        size = int(hdr[2])
        if pos + size > len(raw_out):
            raise InvariantError("git_blob_read_failed", "Truncated blob payload in batch stream.")
        blobs[expected_sha] = raw_out[pos : pos + size]
        pos += size + 1
    return blobs


def _parse_ls_tree_entry(
    item: bytes,
    forbid_symlink_prefixes: tuple[str, ...],
    *,
    scrubber: SecretScrubber | None = None,
) -> tuple[str, str] | None:
    meta_b, sep, path_b = item.partition(b"\t")
    if not sep:
        return None
    try:
        rel = path_b.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValidationError("invalid_git_path", "Non-UTF8 filename in commit tree.") from exc
    if scrubber is not None and scrubber.contains_secret(rel):
        raise ForbiddenError("secret_leak_detected", "Active secret detected in pushed filename.")
    norm = normalize_repo_path(rel)
    if rel != norm:
        raise ValidationError("non_canonical_git_path", f"Non-canonical Git path rejected: {rel!r}")
    parts_low = tuple(p.lower() for p in pathlib.PurePosixPath(norm).parts)
    if ".git" in parts_low or ".gitmodules" in parts_low:
        raise ForbiddenError("git_metadata_rejected", f"Protected Git metadata path: {norm}")
    mode, _, obj_sha = meta_b.decode("ascii", errors="replace").split(" ", 2)
    if mode == "160000":
        raise ForbiddenError("submodule_rejected", f"Git submodule/gitlink rejected: {norm}")
    if mode == "120000":
        norm_low = norm.lower()
        if any(
            norm_low == pfx.rstrip("/") or norm_low.startswith(pfx)
            for pfx in forbid_symlink_prefixes
        ):
            raise ForbiddenError("symlink_rejected", f"Symlink forbidden under {norm}")
        return norm, obj_sha
    if mode not in {"100644", "100755"}:
        raise ForbiddenError("unsafe_git_mode", f"Unsupported Git mode {mode} on {norm}.")
    return None


async def validate_commit_tree_symlinks(
    git_dir: pathlib.Path,
    commit_sha: str,
    *,
    forbid_symlink_prefixes: tuple[str, ...] = (),
) -> None:
    """Validate one full commit tree for symlinks, chains, submodules, and protected metadata."""
    await _validate_commit_trees(
        git_dir, (commit_sha,), forbid_symlink_prefixes=forbid_symlink_prefixes
    )


async def _validate_commit_trees(
    stage_bare: pathlib.Path,
    commit_shas: Sequence[str],
    *,
    forbid_symlink_prefixes: tuple[str, ...],
    scrubber: SecretScrubber | None = None,
) -> None:
    gd = ("--git-dir", str(stage_bare))
    for c_sha in commit_shas:
        raw_tree = await _run_git_stdout_bytes((*gd, "ls-tree", "-r", "-z", c_sha))
        if raw_tree is None:
            raise InvariantError("git_tree_inspect_failed", f"Failed to inspect tree {c_sha[:12]}.")
        sym_shas: dict[str, str] = {}
        seen_low: set[str] = set()
        for item in raw_tree.split(b"\x00"):
            if (
                item
                and (sym := _parse_ls_tree_entry(item, forbid_symlink_prefixes, scrubber=scrubber))
                is not None
            ):
                pl = sym[0].lower()
                if pl in seen_low:
                    raise ForbiddenError("symlink_rejected", f"Case-colliding symlink: {sym[0]}")
                seen_low.add(pl)
                sym_shas[sym[0]] = sym[1]
        if sym_shas:
            blobs = await _batch_read_blobs(stage_bare, list(dict.fromkeys(sym_shas.values())))
            sym_map = {p: _decode_rel_symlink_target(p, blobs[sha]) for p, sha in sym_shas.items()}
            for p, sha in sym_shas.items():
                assert_safe_intra_repo_symlink(p, blobs[sha], symlink_map=sym_map)


async def _collect_and_verify_commits(
    stage_bare: pathlib.Path, *, excluded_base_sha: str, new_sha: str
) -> list[str]:
    gd, rev_range = ("--git-dir", str(stage_bare)), f"{excluded_base_sha}..{new_sha}"
    _, par_out, _ = await run_git((*gd, "rev-list", "--parents", rev_range))
    commit_lines = [ln.split(" ") for ln in par_out.splitlines() if ln.strip()]
    if len(commit_lines) > MAX_PUSH_COMMITS:
        raise ValidationError("too_many_commits", f"Push exceeds {MAX_PUSH_COMMITS} commits.")
    commit_shas = [parts[0] for parts in commit_lines]
    commit_set = frozenset(commit_shas)
    for parts in commit_lines:
        if len(parts) < 2:
            raise ForbiddenError("untrusted_merge_parent", "Orphan/root commit in pushed history.")
        for parent in parts[1:]:
            if parent in commit_set:
                continue
            a_rc, _, _ = await run_git(
                (*gd, "merge-base", "--is-ancestor", parent, excluded_base_sha), check=False
            )
            if a_rc != 0:
                raise ForbiddenError("untrusted_merge_parent", "Untrusted merge parent ancestry.")
    return commit_shas


def _extract_bounded_blob_shas(meta_b: bytes, label_by_sha: Mapping[str, str]) -> list[str]:
    rows = meta_b.decode("utf-8", errors="replace").splitlines()
    if len(rows) != len(label_by_sha):
        raise InvariantError("git_blob_check_failed", "Truncated git cat-file --batch-check.")
    blob_shas: list[str] = []
    total_bytes = 0
    for row in rows:
        parts = row.split(" ")
        if len(parts) != 3 or parts[0] not in {"blob", "tree", "commit"}:
            raise ForbiddenError("unsafe_git_object", "Missing or unsupported Git object in push.")
        obj_type, obj_size, obj_sha = parts[0], int(parts[1]), parts[2]
        if obj_type == "commit" and obj_size > MAX_PUSH_COMMIT_BYTES:
            raise ValidationError("commit_too_large", "Pushed commit object exceeds 1 MiB.")
        if obj_type == "tree" and obj_size > MAX_PUSH_TREE_BYTES:
            raise ValidationError("tree_too_large", "Pushed tree object exceeds 16 MiB.")
        if obj_type == "blob" and obj_size > MAX_PUSH_BLOB_BYTES:
            raise ValidationError("file_too_large", f"Blob {label_by_sha[obj_sha]!r} > 16 MiB.")
        total_bytes += obj_size
        if total_bytes > MAX_GIT_HTTP_BODY_BYTES:
            raise ValidationError("git_payload_too_large", "Cumulative pushed objects > 64 MiB.")
        if obj_type == "blob":
            blob_shas.append(obj_sha)
    return blob_shas


async def _scan_new_blobs(
    stage_bare: pathlib.Path, *, excluded_base_sha: str, new_sha: str, scrubber: SecretScrubber
) -> None:
    gd = ("--git-dir", str(stage_bare))
    _, rev_out, _ = await run_git((*gd, "rev-list", "--objects", f"{excluded_base_sha}..{new_sha}"))
    if scrubber.contains_secret(rev_out):
        raise ForbiddenError("secret_leak_detected", "Active secret detected in pushed filename.")
    label_by_sha = {
        sha: (label or sha[:12])
        for line in rev_out.splitlines()
        for sha, _, label in (line.partition(" "),)
        if _SHA_RE.fullmatch(sha)
    }
    if len(label_by_sha) > MAX_PUSH_OBJECTS:
        raise ValidationError("too_many_objects", f"Push exceeds {MAX_PUSH_OBJECTS} objects.")
    if not label_by_sha:
        return
    rc, meta_b, _ = await run_git_rpc(
        (*gd, "cat-file", "--batch-check=%(objecttype) %(objectsize) %(objectname)"),
        stdin_bytes=("\n".join(label_by_sha) + "\n").encode("ascii"),
    )
    if rc != 0:
        raise InvariantError("git_blob_check_failed", "Failed to inspect pushed Git objects.")
    blob_shas = _extract_bounded_blob_shas(meta_b, label_by_sha)
    for blob_sha, blob_b in (await _batch_read_blobs(stage_bare, blob_shas)).items():
        if scrubber.contains_secret(blob_b.decode("utf-8", errors="ignore")):
            raise ForbiddenError(
                "secret_leak_detected", f"Active secret in {label_by_sha[blob_sha]!r}."
            )


async def validate_pushed_tree_boundaries(
    stage_bare: pathlib.Path,
    *,
    excluded_base_sha: str,
    new_sha: str,
    entries: Sequence[GitDiffEntry],
    scrubber: SecretScrubber,
    forbid_symlink_prefixes: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Validate pushed Git diff entries, bounded object inflation, commit trees, and secrets."""
    if len(entries) > MAX_PUSH_CHANGED_FILES:
        raise ValidationError(
            "too_many_changed_files",
            f"Push modifies {len(entries)} files (limit {MAX_PUSH_CHANGED_FILES}).",
        )
    changed_paths: list[str] = []
    for rel_path, new_mode, _, status in entries:
        norm = normalize_repo_path(rel_path)
        if rel_path != norm:
            raise ValidationError(
                "non_canonical_git_path", f"Non-canonical Git path rejected: {rel_path!r}"
            )
        parts_low = tuple(p.lower() for p in pathlib.PurePosixPath(norm).parts)
        if ".git" in parts_low or ".gitmodules" in parts_low:
            raise ForbiddenError("git_metadata_rejected", f"Protected Git metadata path: {norm}")
        changed_paths.append(norm)
        if status != "D":
            if new_mode == "160000":
                raise ForbiddenError(
                    "submodule_rejected", f"Git submodule/gitlink rejected: {norm}"
                )
            if new_mode not in {"100644", "100755", "120000"}:
                raise ForbiddenError(
                    "unsafe_git_mode", f"Unsupported Git mode {new_mode} on {norm}."
                )
    commit_shas = await _collect_and_verify_commits(
        stage_bare, excluded_base_sha=excluded_base_sha, new_sha=new_sha
    )
    await _scan_new_blobs(
        stage_bare, excluded_base_sha=excluded_base_sha, new_sha=new_sha, scrubber=scrubber
    )
    gd, rev_range = ("--git-dir", str(stage_bare)), f"{excluded_base_sha}..{new_sha}"
    _, raw_log, _ = await run_git((*gd, "log", "--format=raw", rev_range))
    if scrubber.contains_secret(raw_log):
        raise ForbiddenError("secret_leak_detected", "Active secret in commit metadata/message.")
    await _validate_commit_trees(
        stage_bare, commit_shas, forbid_symlink_prefixes=forbid_symlink_prefixes, scrubber=scrubber
    )
    return tuple(sorted(changed_paths))
