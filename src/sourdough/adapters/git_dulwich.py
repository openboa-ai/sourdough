"""Local bare-Git implementation of `GitProvider` backed by pure-Python Dulwich."""

from __future__ import annotations

import bz2
import fcntl
import gzip
import io
import lzma
import os
import pathlib
import posixpath
import shutil
import stat
import tarfile
import tempfile
import threading
import time
import zlib
from typing import TYPE_CHECKING

from dulwich.diff_tree import tree_changes
from dulwich.errors import FileFormatException, NotGitRepository, ObjectFormatException
from dulwich.graph import find_merge_base
from dulwich.objects import Blob, Commit, ObjectID, ShaFile, Tag, Tree
from dulwich.refs import Ref, check_ref_format
from dulwich.repo import Repo

from sourdough.adapters.git_dulwich_ops import (
    _HEX40_RE,
    _NORMAL_FILE_MODE,
    _STARTER_FILES,
    _apply_changes_to_files,
    _build_diff_entries,
    _cas_update_ref,
    _collect_prefix_files_bounded,
    _collect_tree_files,
    _diff_digest,
    _extract_authoritative_merge_id,
    _is_ancestor,
    _lookup_tree_entry,
    _make_commit,
    _merge_file_trees,
    _oid,
    _ref_bytes,
    _resolve_commit_base,
    _resolve_last_commit_times,
    _resolve_revert_parent,
    _run_three_way,
    _safe_company_segment,
    _scan_search_candidates,
    _stamp_expired_bytes,
    _store_nested_tree,
    _unified_diff_for_entry,
    normalize_workspace_path,
)
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ValidationError,
)
from sourdough.foundation.ports import (
    FileChange,
    GitDiffResult,
    GitPrefixReadResult,
    GitSearchResult,
    GitTreeFileSummary,
    MergeCommitScan,
    MergeIntoBranchResult,
    TreeEntry,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.foundation.types import SearchMode


class _BoundedDiskWriter:
    """Thin file-object wrapper enforcing a hard byte ceiling while streaming tar.gz to disk."""

    def __init__(self, inner: io.BufferedWriter, *, max_bytes: int) -> None:
        self._inner = inner
        self._max_bytes = max_bytes
        self.written = 0

    def read(self, size: int = -1, /) -> bytes:
        _ = size
        return b""

    def write(self, data: bytes, /) -> int:
        if self.written + len(data) > self._max_bytes:
            raise PayloadTooLargeError(
                "export_bundle_too_large",
                f"Exported workspace archive exceeded maximum {self._max_bytes} bytes.",
            )
        n = self._inner.write(data)
        self.written += n
        return n

    def tell(self) -> int:
        return self.written

    def seek(self, offset: int, whence: int = 0, /) -> int:
        return self._inner.seek(offset, whence)

    def flush(self) -> None:
        self._inner.flush()

    def close(self) -> None:
        self._inner.flush()


class _CrossProcessRepoLock:
    """Re-entrant in-process + exclusive `fcntl.flock` cross-process repository lock."""

    def __init__(self, lock_file: pathlib.Path) -> None:
        self._lock_file = lock_file
        self._rlock = threading.RLock()
        self._depth = 0
        self._fd: int | None = None

    def __enter__(self) -> _CrossProcessRepoLock:
        self._rlock.acquire()
        if self._depth == 0:
            try:
                self._lock_file.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(self._lock_file), os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(fd)
                    raise
                self._fd = fd
            except BaseException:
                self._rlock.release()
                raise
        self._depth += 1
        return self

    def __exit__(self, *_exc: object) -> None:
        self._depth -= 1
        try:
            if self._depth == 0 and self._fd is not None:
                fd = self._fd
                self._fd = None
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        finally:
            self._rlock.release()


_GLOBAL_REPO_LOCKS_GUARD = threading.Lock()
_GLOBAL_REPO_LOCKS: dict[pathlib.Path, _CrossProcessRepoLock] = {}


def _add_portable_entry(
    tar: tarfile.TarFile,
    path: pathlib.Path,
    *,
    rel: str,
) -> None:
    """Recursively add portable bare-Git files/dirs, excluding symlinks and forbidden metadata."""
    if path.is_symlink():
        return
    is_dir = path.is_dir()
    if rel.lower() == "hooks" or _is_forbidden_bare_archive_rel(rel, is_dir=is_dir):
        return
    if not (is_dir or path.is_file()):
        return
    tar.add(path, arcname=f"workspace.git/{rel}", recursive=False)
    if is_dir:
        for sub in sorted(path.iterdir(), key=lambda p: p.name):
            _add_portable_entry(tar, sub, rel=f"{rel}/{sub.name}")


def _add_bare_repo_consistent_snapshot(tar: tarfile.TarFile, repo_path: pathlib.Path) -> None:
    """Archive `HEAD`/`refs`/`packed-refs` BEFORE `objects/` while filtering nonportable paths."""
    tar.add(repo_path, arcname="workspace.git", recursive=False)
    entries = {child.name: child for child in sorted(repo_path.iterdir(), key=lambda p: p.name)}
    # Git writes objects before updating refs; archiving refs first prevents dangling exports.
    priority_order = ("HEAD", "config", "refs", "packed-refs", "description", "info")
    emitted: set[str] = set()
    for name in priority_order:
        if name in entries:
            _add_portable_entry(tar, entries[name], rel=name)
            emitted.add(name)
    for name, child in entries.items():
        if name not in emitted:
            _add_portable_entry(tar, child, rel=name)


class DulwichGitProvider:
    """Standard bare-Git repository provider implementing `GitProvider`."""

    def __init__(
        self,
        data_dir: pathlib.Path,
        *,
        max_import_bytes: int = 256 * 1024 * 1024,
        max_import_git_objects: int = 100_000,
    ) -> None:
        """Initialize provider anchored under `<data_dir>/companies/<company_id>/workspace.git`."""
        self._data_dir = data_dir
        self._max_import_bytes = max(1024, max_import_bytes)
        self._max_import_git_objects = max(100, max_import_git_objects)

    def _lock_for(self, company_id: str) -> _CrossProcessRepoLock:
        repo_dir = self._repo_dir(company_id)
        key = repo_dir.resolve()
        with _GLOBAL_REPO_LOCKS_GUARD:
            lock = _GLOBAL_REPO_LOCKS.get(key)
            if lock is None:
                lock = _CrossProcessRepoLock(repo_dir.parent / ".workspace.git.lock")
                _GLOBAL_REPO_LOCKS[key] = lock
            return lock

    def _repo_dir(self, company_id: str) -> pathlib.Path:
        safe_cid = _safe_company_segment(company_id)
        return self._data_dir / "companies" / safe_cid / "workspace.git"

    def _open_repo(self, company_id: str) -> Repo:
        repo_path = self._repo_dir(company_id)
        if not repo_path.exists():
            raise NotFoundError(
                "workspace_not_found",
                f"Company workspace repository not found: {company_id}",
                details={"company_id": company_id},
            )
        return Repo(str(repo_path), bare=True)

    def _resolve_commit_oid(self, repo: Repo, ref: str) -> ObjectID | None:
        if ref.endswith("^1"):
            parent_oid = self._resolve_commit_oid(repo, ref[:-2])
            if parent_oid is None:
                return None
            obj = repo.object_store[parent_oid]
            if isinstance(obj, Commit) and obj.parents:
                return obj.parents[0]
            return None
        if _HEX40_RE.match(ref):
            oid = ObjectID(ref.encode("ascii"))
            if oid in repo.object_store and isinstance(repo.object_store[oid], Commit):
                return oid
            return None
        ref_key = _validated_branch_ref(ref)
        try:
            return repo.refs[ref_key]
        except KeyError:
            return None

    def _require_commit(self, repo: Repo, ref: str) -> Commit:
        oid = self._resolve_commit_oid(repo, ref)
        if oid is None:
            raise NotFoundError(
                "git_ref_not_found",
                f"Git ref not found: {ref}",
                details={"ref": ref},
            )
        obj = repo.object_store[oid]
        if not isinstance(obj, Commit):
            raise ValidationError(
                "git_ref_not_commit",
                f"Git ref is not a commit: {ref}",
                details={"ref": ref},
            )
        return obj

    def init_company_repo(self, company_id: str, *, empty: bool = False) -> str | None:
        """Idempotently initialize bare repo with starter files or empty for import."""
        with self._lock_for(company_id):
            repo_path = self._repo_dir(company_id)
            if not repo_path.exists():
                repo_path.mkdir(parents=True, exist_ok=True)
                repo = Repo.init_bare(str(repo_path))
                repo.refs.set_symbolic_ref(Ref(b"HEAD"), Ref(b"refs/heads/main"))
            else:
                repo = Repo(str(repo_path), bare=True)
            try:
                existing = self._resolve_commit_oid(repo, "main")
                if existing is not None:
                    return existing.decode("ascii")
                if empty:
                    return None
                files: dict[str, tuple[int, ObjectID]] = {}
                for path, content in _STARTER_FILES:
                    blob = Blob.from_string(content)
                    repo.object_store.add_object(blob)
                    files[path] = (_NORMAL_FILE_MODE, blob.id)
                tree_id = _store_nested_tree(repo, files)
                commit = _make_commit(
                    repo,
                    tree_id,
                    [],
                    author_name="Sourdough System",
                    author_email="system@sourdough.local",
                    message="Initialize Sourdough company workspace\n",
                )
                added = repo.refs.add_if_new(Ref(b"refs/heads/main"), commit.id)
                if not added:
                    existing_oid = self._resolve_commit_oid(repo, "main")
                    if existing_oid is not None:
                        return existing_oid.decode("ascii")
                return commit.id.decode("ascii")
            finally:
                repo.close()

    def head_sha(self, company_id: str, ref: str = "main") -> str | None:
        """Resolve authoritative commit SHA for `ref` (`None` if absent)."""
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                oid = self._resolve_commit_oid(repo, ref)
                return oid.decode("ascii") if oid is not None else None
            finally:
                repo.close()

    def tree_manifest(self, company_id: str, ref: str = "main") -> tuple[TreeEntry, ...]:
        """Return sorted file manifest directly from Git `ref`."""
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                commit = self._require_commit(repo, ref)
                files = _collect_tree_files(repo, commit.tree)
                entries: list[TreeEntry] = []
                for path in sorted(files):
                    mode, blob_oid = files[path]
                    blob_obj = repo.object_store[blob_oid]
                    size = len(blob_obj.as_raw_string())
                    entries.append(
                        TreeEntry(
                            path=path,
                            mode=mode,
                            blob_sha=blob_oid.decode("ascii"),
                            size_bytes=size,
                        ),
                    )
                return tuple(entries)
            finally:
                repo.close()

    def read_file(
        self,
        company_id: str,
        ref: str,
        path: str,
        *,
        now_utc_iso: str | None = None,
    ) -> bytes:
        """Read normalized file bytes from `ref`, stamping `[EXPIRED]` on stale memory."""
        normalized = normalize_workspace_path(path)
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                commit = self._require_commit(repo, ref)
                pair = _lookup_tree_entry(repo, commit.tree, normalized)
                if pair is None or stat.S_ISDIR(pair[0]):
                    raise NotFoundError(
                        "workspace_file_not_found",
                        f"Workspace file not found: {normalized}",
                        details={"path": normalized, "ref": ref},
                    )
                if not stat.S_ISREG(pair[0]):
                    raise ValidationError(
                        "git_unsupported_tree_entry",
                        f"Unsupported Git tree entry mode {oct(pair[0])} at '{normalized}'.",
                    )
                blob = repo.object_store[pair[1]]
                return _stamp_expired_bytes(normalized, blob.as_raw_string(), now_utc_iso)
            finally:
                repo.close()

    def list_tree(self, company_id: str, ref: str, path: str = "") -> tuple[TreeEntry, ...]:
        """List tree entries under normalized `path` prefix at `ref`."""
        prefix = normalize_workspace_path(path, allow_empty=True)
        manifest = self.tree_manifest(company_id, ref)
        if not prefix:
            return manifest
        prefix_slash = f"{prefix}/"
        return tuple(e for e in manifest if e.path == prefix or e.path.startswith(prefix_slash))

    def read_prefix_summaries(
        self,
        company_id: str,
        ref: str,
        path_prefix: str,
        *,
        suffix: str = ".md",
        max_files: int = 200,
        max_bytes_per_file: int = 4096,
        include_last_commit_at: bool = False,
        max_commit_scan: int = 200,
    ) -> GitPrefixReadResult:
        """Read bounded file excerpts (and optional last-commit timestamps) in one repo lock."""
        prefix = normalize_workspace_path(path_prefix, allow_empty=True)
        capped_files = max(1, max_files)
        capped_bytes = max(1, max_bytes_per_file)
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                commit = self._require_commit(repo, ref)
                commit_sha = commit.id.decode("ascii")
                sub_tree_id: ObjectID = commit.tree
                if prefix:
                    entry = _lookup_tree_entry(repo, commit.tree, prefix)
                    if entry is None or not stat.S_ISDIR(entry[0]):
                        return GitPrefixReadResult(
                            commit_sha=commit_sha,
                            items=(),
                            coverage_complete=True,
                        )
                    sub_tree_id = entry[1]
                selected_entries, coverage_complete = _collect_prefix_files_bounded(
                    repo,
                    sub_tree_id,
                    prefix=prefix,
                    suffix=suffix,
                    max_files=capped_files,
                )
                selected_paths = [p for p, _ in selected_entries]
                commit_times = (
                    _resolve_last_commit_times(
                        repo,
                        commit,
                        selected_paths,
                        max_commit_scan=max_commit_scan,
                    )
                    if include_last_commit_at
                    else {}
                )
                items: list[GitTreeFileSummary] = []
                for path, blob_oid in selected_entries:
                    raw = repo.object_store[blob_oid].as_raw_string()
                    items.append(
                        GitTreeFileSummary(
                            path=path,
                            content_excerpt=raw[:capped_bytes],
                            last_commit_at=commit_times.get(path),
                            truncated=len(raw) > capped_bytes,
                        )
                    )
                return GitPrefixReadResult(
                    commit_sha=commit_sha,
                    items=tuple(items),
                    coverage_complete=coverage_complete,
                )
            finally:
                repo.close()

    def search(
        self,
        company_id: str,
        ref: str,
        query: str,
        *,
        path_prefix: str = "",
        mode: SearchMode = "ranked",
        limit: int = 20,
        max_files: int = 1000,
        max_bytes: int = 16 * 1024 * 1024,
        timeout_ms: int = 5000,
        now_utc_iso: str | None = None,
    ) -> GitSearchResult:
        """Execute bounded live ranked or exact search directly over Git ODB."""
        prefix = normalize_workspace_path(path_prefix, allow_empty=True)
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                commit = self._require_commit(repo, ref)
                head_sha = commit.id.decode("ascii")
                deadline = time.monotonic() + (max(1, timeout_ms) / 1000.0)
                files, candidates, traversal_complete = _collect_search_candidates_bounded(
                    repo,
                    commit.tree,
                    prefix=prefix,
                    max_files=max(1, max_files),
                    deadline=deadline,
                )
                remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
                if time.monotonic() > deadline:
                    return GitSearchResult(
                        results=(),
                        ref=ref,
                        head_commit_sha=head_sha,
                        has_more=False,
                        coverage_complete=False,
                    )
                hits, scan_complete = _scan_search_candidates(
                    repo,
                    files,
                    candidates,
                    query=query,
                    mode=mode,
                    max_files=max(1, max_files),
                    max_bytes=max_bytes,
                    timeout_ms=remaining_ms,
                    now_utc_iso=now_utc_iso,
                )
                coverage_complete = traversal_complete and scan_complete
                hits.sort(key=lambda h: (-h.score, h.path, h.line_number))
                bounded_limit = max(1, limit)
                has_more = len(hits) > bounded_limit
                return GitSearchResult(
                    results=tuple(hits[:bounded_limit]),
                    ref=ref,
                    head_commit_sha=head_sha,
                    has_more=has_more,
                    coverage_complete=coverage_complete,
                )
            finally:
                repo.close()

    def create_branch(self, company_id: str, branch: str, base_ref: str = "main") -> str:
        """Create branch at `base_ref` and return its commit SHA."""
        branch_ref = _validated_branch_ref(branch)
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                base_commit = self._require_commit(repo, base_ref)
                if not repo.refs.add_if_new(branch_ref, base_commit.id):
                    raise ConflictError(
                        "branch_exists",
                        f"Branch already exists: {branch}",
                        details={"branch": branch},
                    )
                return base_commit.id.decode("ascii")
            finally:
                repo.close()

    def delete_branch(self, company_id: str, branch: str) -> bool:
        """Delete an ephemeral task branch idempotently."""
        branch_ref = _validated_branch_ref(branch)
        if branch_ref == Ref(b"refs/heads/main"):
            raise AuthorizationError("cannot_delete_main", "Cannot delete main branch")
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                if branch_ref not in repo.refs:
                    return False
                del repo.refs[branch_ref]
                return True
            finally:
                repo.close()

    def changed_paths(
        self, company_id: str, before: str, after: str, *, limit: int
    ) -> tuple[str, ...]:
        """List up to limit paths changed between snapshots, without rendering file bodies."""
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                base = self._require_commit(repo, before)
                head = self._require_commit(repo, after)
                paths: list[str] = []
                for change in tree_changes(repo.object_store, base.tree, head.tree):
                    raw_path = (
                        change.new.path
                        if change.new is not None and change.new.path is not None
                        else (change.old.path if change.old is not None else None)
                    )
                    if raw_path:
                        paths.append(raw_path.decode("utf-8", errors="replace"))
                    if len(paths) >= limit:
                        break
                return tuple(paths)
            finally:
                repo.close()

    def diff(self, company_id: str, base_ref: str, head_ref: str) -> GitDiffResult:
        """Compute canonical three-dot merge-base diff and `diff_digest_sha256`."""
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                base_commit = self._require_commit(repo, base_ref)
                head_commit = self._require_commit(repo, head_ref)
                bases = find_merge_base(repo, [base_commit.id, head_commit.id])
                if not bases:
                    raise ConflictError(
                        "git_unrelated_histories",
                        f"No common ancestor between '{base_ref}' and '{head_ref}'; "
                        "refusing invalid three-dot diff.",
                    )
                if len(bases) > 1:
                    raise ConflictError(
                        "criss_cross_merge_ambiguous",
                        "Multiple merge bases detected; refusing ambiguous three-dot diff.",
                    )
                merge_base_oid = bases[0]
                base_files: dict[str, tuple[int, ObjectID]] = {}
                mb_obj = repo.object_store[merge_base_oid]
                if isinstance(mb_obj, Commit):
                    base_files = _collect_tree_files(repo, mb_obj.tree)
                head_files = _collect_tree_files(repo, head_commit.tree)
                entries = _build_diff_entries(base_files, head_files)
                unified = "".join(_unified_diff_for_entry(repo, e) for e in entries)
                return GitDiffResult(
                    base_ref=base_ref,
                    head_ref=head_ref,
                    merge_base_sha=merge_base_oid.decode("ascii") if merge_base_oid else None,
                    entries=entries,
                    diff_digest_sha256=_diff_digest(entries),
                    unified_diff=unified,
                )
            finally:
                repo.close()

    def commit_tree(
        self,
        company_id: str,
        branch: str,
        expected_head_sha: str | None,
        changes: Sequence[FileChange],
        *,
        author_name: str,
        author_email: str,
        message: str,
        max_file_bytes: int = 16 * 1024 * 1024,
        max_commit_diff_bytes: int = 32 * 1024 * 1024,
    ) -> str:
        """Atomically commit surgical/upsert/delete changes with CAS on `expected_head_sha`."""
        if not changes:
            raise ValidationError("empty_commit", "commit_tree requires at least one file change")
        branch_ref = _validated_branch_ref(branch)
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                try:
                    current_oid: ObjectID | None = repo.refs[branch_ref]
                except KeyError:
                    current_oid = None
                parent_oid, files, is_lazy_new = _resolve_commit_base(
                    repo,
                    branch=branch,
                    current_oid=current_oid,
                    expected_head_sha=expected_head_sha,
                )
                _apply_changes_to_files(
                    repo,
                    files,
                    changes,
                    max_file_bytes=max_file_bytes,
                    max_commit_diff_bytes=max_commit_diff_bytes,
                )
                new_tree_id = _store_nested_tree(repo, files)
                parents = [parent_oid] if parent_oid is not None else []
                commit = _make_commit(
                    repo,
                    new_tree_id,
                    parents,
                    author_name=author_name,
                    author_email=author_email,
                    message=message,
                )
                _cas_update_ref(
                    repo,
                    branch_ref,
                    new_oid=commit.id,
                    expected_oid=current_oid,
                    is_lazy_new=is_lazy_new,
                )
                return commit.id.decode("ascii")
            finally:
                repo.close()

    def merge_into_branch(
        self,
        company_id: str,
        source_branch: str,
        target_branch: str,
        expected_target_sha: str,
        *,
        author_name: str,
        author_email: str,
    ) -> MergeIntoBranchResult:
        """Run non-force 3-way merge of `source_branch` into `target_branch`."""
        target_ref = _validated_branch_ref(target_branch)
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                expected_oid = _oid(expected_target_sha)
                if target_ref not in repo.refs or repo.refs[target_ref] != expected_oid:
                    raise ConflictError(
                        "git_cas_conflict",
                        f"Target branch {target_branch} moved concurrently",
                    )
                source_commit = self._require_commit(repo, source_branch)
                target_commit = self._require_commit(repo, expected_target_sha)
                if _is_ancestor(repo, source_commit.id, target_commit.id):
                    return MergeIntoBranchResult(merged_commit_sha=expected_target_sha)
                merged_tree_id, conflicts = _run_three_way(repo, target_commit, source_commit)
                if conflicts:
                    return MergeIntoBranchResult(
                        merged_commit_sha=None,
                        conflicting_paths=conflicts,
                    )
                merge_commit = _make_commit(
                    repo,
                    merged_tree_id,
                    [target_commit.id, source_commit.id],
                    author_name=author_name,
                    author_email=author_email,
                    message=f"Merge {source_branch} into {target_branch}\n",
                )
                if not repo.refs.set_if_equals(target_ref, expected_oid, merge_commit.id):
                    raise ConflictError(
                        "git_cas_conflict",
                        f"CAS conflict updating {target_branch}",
                    )
                return MergeIntoBranchResult(merged_commit_sha=merge_commit.id.decode("ascii"))
            finally:
                repo.close()

    def merge_branch(
        self,
        company_id: str,
        branch: str,
        expected_main_sha: str,
        merge_id: str,
        *,
        author_name: str,
        author_email: str,
        message: str,
    ) -> str:
        """Atomically squash-merge `branch` onto `main` with `Sourdough-Merge-Id` trailer."""
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                main_ref = Ref(b"refs/heads/main")
                expected_oid = _oid(expected_main_sha)
                if main_ref not in repo.refs or repo.refs[main_ref] != expected_oid:
                    raise ConflictError("git_cas_conflict", "main branch advanced concurrently")
                main_commit = self._require_commit(repo, expected_main_sha)
                branch_commit = self._require_commit(repo, branch)
                if _is_ancestor(repo, main_commit.id, branch_commit.id):
                    tree_id = branch_commit.tree
                else:
                    tree_id, conflicts = _run_three_way(repo, main_commit, branch_commit)
                    if conflicts:
                        raise ConflictError(
                            "merge_conflict",
                            "Merge conflict against main",
                            details={"conflicting_paths": list(conflicts)},
                        )
                commit = _make_commit(
                    repo,
                    tree_id,
                    [expected_oid],
                    author_name=author_name,
                    author_email=author_email,
                    message=message,
                    authoritative_merge_id=merge_id,
                )
                if not repo.refs.set_if_equals(main_ref, expected_oid, commit.id):
                    raise ConflictError("git_cas_conflict", "CAS conflict updating main")
                return commit.id.decode("ascii")
            finally:
                repo.close()

    def find_merge_commit(
        self,
        company_id: str,
        merge_id: str,
        since_commit_sha: str | None,
        *,
        page_limit: int = 200,
        cursor: str | None = None,
    ) -> MergeCommitScan:
        """Paginate `main` first-parent history locating authoritative `Sourdough-Merge-Id`."""
        stop_oid = _oid(since_commit_sha) if since_commit_sha is not None else None
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                current_oid = (
                    _oid(cursor) if cursor is not None else self._resolve_commit_oid(repo, "main")
                )
                scanned = 0
                bounded = max(1, page_limit)
                while current_oid is not None and scanned < bounded:
                    if stop_oid is not None and current_oid == stop_oid:
                        return MergeCommitScan(
                            commit_sha=None, scan_complete=True, next_cursor=None
                        )
                    if current_oid not in repo.object_store:
                        raise NotFoundError(
                            "git_object_not_found",
                            f"Git object not found: {current_oid.decode('ascii')}",
                        )
                    obj = repo.object_store[current_oid]
                    if not isinstance(obj, Commit):
                        raise ValidationError(
                            "git_object_not_commit",
                            f"Git cursor is not a commit: {current_oid.decode('ascii')}",
                        )
                    msg_text = obj.message.decode("utf-8", errors="replace")
                    if _extract_authoritative_merge_id(msg_text) == merge_id:
                        return MergeCommitScan(
                            commit_sha=current_oid.decode("ascii"),
                            scan_complete=True,
                            next_cursor=None,
                        )
                    scanned += 1
                    current_oid = obj.parents[0] if obj.parents else None
                if current_oid is None or (stop_oid is not None and current_oid == stop_oid):
                    return MergeCommitScan(commit_sha=None, scan_complete=True, next_cursor=None)
                return MergeCommitScan(
                    commit_sha=None,
                    scan_complete=False,
                    next_cursor=current_oid.decode("ascii"),
                )
            finally:
                repo.close()

    def revert_commit(
        self,
        company_id: str,
        commit_sha: str,
        expected_main_sha: str,
        *,
        author_name: str,
        author_email: str,
        message: str,
        parent_number: int = 1,
        merge_id: str | None = None,
    ) -> str:
        """Non-destructively CAS-revert `commit_sha` on `main`, raising 409 on conflict."""
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                main_ref = Ref(b"refs/heads/main")
                expected_oid = _oid(expected_main_sha)
                if main_ref not in repo.refs or repo.refs[main_ref] != expected_oid:
                    raise ConflictError("git_cas_conflict", "main branch advanced concurrently")
                main_commit = self._require_commit(repo, expected_main_sha)
                target_commit = self._require_commit(repo, commit_sha)
                parent_commit = _resolve_revert_parent(repo, target_commit, parent_number)
                tree_id, conflicts = _merge_file_trees(
                    repo,
                    base_commit=target_commit,
                    ours_commit=main_commit,
                    theirs_commit=parent_commit,
                )
                if conflicts:
                    raise ConflictError(
                        "undo_merge_conflict",
                        f"Cannot cleanly revert {commit_sha}; later commits modified same files",
                        details={"conflicting_paths": list(conflicts)},
                    )
                revert_commit = _make_commit(
                    repo,
                    tree_id,
                    [expected_oid],
                    author_name=author_name,
                    author_email=author_email,
                    message=message,
                    authoritative_merge_id=merge_id,
                )
                if not repo.refs.set_if_equals(main_ref, expected_oid, revert_commit.id):
                    raise ConflictError(
                        "git_cas_conflict",
                        "CAS conflict updating main during revert",
                    )
                return revert_commit.id.decode("ascii")
            finally:
                repo.close()

    def restore_tree(
        self,
        company_id: str,
        target_commit_sha: str,
        expected_main_sha: str,
        *,
        author_name: str,
        author_email: str,
        message: str,
        merge_id: str | None = None,
    ) -> str:
        """Create non-force atomic CAS commit on `main` restoring `target_commit_sha`'s tree."""
        with self._lock_for(company_id):
            repo = self._open_repo(company_id)
            try:
                main_ref = Ref(b"refs/heads/main")
                expected_oid = _oid(expected_main_sha)
                if main_ref not in repo.refs or repo.refs[main_ref] != expected_oid:
                    raise ConflictError("git_cas_conflict", "main branch advanced concurrently")
                target_commit = self._require_commit(repo, target_commit_sha)
                commit = _make_commit(
                    repo,
                    target_commit.tree,
                    [expected_oid],
                    author_name=author_name,
                    author_email=author_email,
                    message=message,
                    authoritative_merge_id=merge_id,
                )
                if not repo.refs.set_if_equals(main_ref, expected_oid, commit.id):
                    raise ConflictError(
                        "git_cas_conflict",
                        "CAS conflict updating main during restore",
                    )
                return commit.id.decode("ascii")
            finally:
                repo.close()

    def export_archive_to_path(
        self,
        company_id: str,
        dest_path: pathlib.Path,
        *,
        ref: str = "main",
        max_bytes: int | None = None,
    ) -> int:
        """Stream bare Git repository `.tar.gz` directly to `dest_path` under bounded RAM."""
        with self._lock_for(company_id):
            repo_path = self._repo_dir(company_id)
            if not repo_path.exists():
                raise NotFoundError(
                    "workspace_not_found",
                    f"Company workspace repository not found: {company_id}",
                )
            _ = self.head_sha(company_id, ref)
            cap = max_bytes if max_bytes is not None else self._max_import_bytes
            with dest_path.open("wb") as raw_fh:
                writer = _BoundedDiskWriter(raw_fh, max_bytes=cap)
                with tarfile.open(fileobj=writer, mode="w:gz") as tar:
                    _add_bare_repo_consistent_snapshot(tar, repo_path)
                return writer.written

    def export_archive(self, company_id: str, *, ref: str = "main") -> bytes:
        """Export portable tar.gz archive of the standard bare Git repository."""
        with self._lock_for(company_id):
            repo_path = self._repo_dir(company_id)
            if not repo_path.exists():
                raise NotFoundError(
                    "workspace_not_found",
                    f"Company workspace repository not found: {company_id}",
                )
            _ = self.head_sha(company_id, ref)
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                _add_bare_repo_consistent_snapshot(tar, repo_path)
            return buf.getvalue()

    def import_archive(self, company_id: str, archive_bytes: bytes) -> str | None:
        """Import portable Git archive into an empty company repository under strict bounds."""
        with self._lock_for(company_id):
            repo_path = self._repo_dir(company_id)
            if repo_path.exists() and _is_populated_company_repo(repo_path):
                raise ConflictError(
                    "workspace_already_populated",
                    f"Cannot import archive into populated company repository: {company_id}",
                )
            repo_path.parent.mkdir(parents=True, exist_ok=True)
            staging = pathlib.Path(
                tempfile.mkdtemp(prefix=".workspace_import_", dir=str(repo_path.parent))
            )
            try:
                _extract_bare_repo_archive(
                    archive_bytes,
                    staging,
                    max_total_bytes=self._max_import_bytes,
                    max_git_objects=self._max_import_git_objects,
                )
                staged_repo = staging / "workspace.git"
                if not staged_repo.is_dir():
                    raise ValidationError(
                        "invalid_workspace_archive",
                        "Workspace archive missing 'workspace.git' root directory.",
                    )
                (staged_repo / "config").write_bytes(_SAFE_BARE_GIT_CONFIG)
                _verify_git_object_count_bounded(
                    staged_repo, max_git_objects=self._max_import_git_objects
                )
                if repo_path.exists() and _is_populated_company_repo(repo_path):
                    raise ConflictError(
                        "workspace_already_populated",
                        f"Cannot import archive into populated company repository: {company_id}",
                    )
                replaced_empty = staging / ".replaced_empty"
                if repo_path.exists():
                    repo_path.rename(replaced_empty)
                try:
                    staged_repo.rename(repo_path)
                except BaseException:
                    if replaced_empty.exists() and not repo_path.exists():
                        replaced_empty.rename(repo_path)
                    raise
            finally:
                shutil.rmtree(staging, ignore_errors=True)
            return self.head_sha(company_id, "main")

    def delete_company_repo(self, company_id: str) -> None:
        """Irreversibly delete the company's Git repository."""
        with self._lock_for(company_id):
            repo_path = self._repo_dir(company_id)
            if repo_path.exists():
                shutil.rmtree(repo_path)


_GIT_ARCHIVE_CHUNK_BYTES = 64 * 1024
_GIT_ARCHIVE_METADATA_ENTRY_OVERHEAD = 2048
_SAFE_BARE_GIT_CONFIG = b"[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = true\n"
_FORBIDDEN_BARE_GIT_PATHS: frozenset[str] = frozenset(
    {
        ".git",
        "commondir",
        "objects/info/alternates",
        "objects/info/http-alternates",
        "info/grafts",
        "shallow",
    }
)


def _validated_branch_ref(branch: str) -> Ref:
    if (
        not branch
        or branch.startswith("/")
        or branch.endswith("/")
        or "//" in branch
        or "\x00" in branch
        or "\\" in branch
        or (len(branch) == 40 and all(ch in "0123456789abcdefABCDEF" for ch in branch))
    ):
        raise ValidationError("invalid_git_ref", f"Invalid Git ref name: {branch!r}")
    ref_bytes = _ref_bytes(branch)
    if not check_ref_format(ref_bytes):
        raise ValidationError("invalid_git_ref", f"Invalid Git ref name: {branch!r}")
    return ref_bytes


def _is_forbidden_bare_archive_rel(rel: str, *, is_dir: bool) -> bool:
    low = rel.lower()
    if low in _FORBIDDEN_BARE_GIT_PATHS or low.startswith(".git/"):
        return True
    return low.startswith("hooks/") or (low == "hooks" and not is_dir)


def _validate_archive_member_path(
    name: str, dest_parent: pathlib.Path, *, is_dir: bool
) -> tuple[pathlib.Path, str]:
    if (
        not name
        or "\x00" in name
        or "\\" in name
        or name.startswith("/")
        or any(0xD800 <= ord(ch) <= 0xDFFF for ch in name)
        or ".." in name.split("/")
    ):
        raise ValidationError("unsafe_archive_path", f"Unsafe archive path: {name!r}")
    norm = posixpath.normpath(name)
    if norm != "workspace.git" and not norm.startswith("workspace.git/"):
        raise ValidationError("unsafe_archive_path", f"Unsafe archive path: {name!r}")
    rel = norm[len("workspace.git/") :] if norm.startswith("workspace.git/") else ""
    if rel and _is_forbidden_bare_archive_rel(rel, is_dir=is_dir):
        raise ValidationError("unsafe_archive_path", f"Forbidden Git control path: {name!r}")
    dest_root = dest_parent.resolve()
    target = dest_root.joinpath(*norm.split("/"))
    if not target.is_relative_to(dest_root):
        raise ValidationError("unsafe_archive_path", f"Archive path escapes root: {name!r}")
    return target, rel


def _drain_archive_member_bounded(
    src_fh: io.BufferedReader | object,
    *,
    remaining_bytes: int,
) -> int:
    read_fn = getattr(src_fh, "read", None)
    if not callable(read_fn):
        raise ValidationError("unsafe_archive_entry", "Archive member stream is not readable.")
    drained = 0
    while True:
        chunk = read_fn(_GIT_ARCHIVE_CHUNK_BYTES)
        if not isinstance(chunk, bytes) or not chunk:
            break
        drained += len(chunk)
        if drained > remaining_bytes:
            raise PayloadTooLargeError(
                "workspace_archive_too_large",
                "Decompressed workspace Git archive exceeds maximum allowed size.",
            )
    return drained


def _is_populated_company_repo(repo_path: pathlib.Path) -> bool:
    """Return True if `repo_path` already contains commits, refs, objects, or stray files."""
    if not repo_path.is_dir():
        return True
    try:
        repo = Repo(str(repo_path), bare=True)
    except (
        OSError,
        NotGitRepository,
        FileFormatException,
        ObjectFormatException,
        ValueError,
    ):
        return any(repo_path.iterdir())
    try:
        if bool(repo.refs.as_dict()):
            return True
        return next(iter(repo.object_store), None) is not None
    finally:
        repo.close()


def _write_archive_member_bounded(
    src_fh: io.BufferedReader | object,
    target: pathlib.Path,
    *,
    remaining_bytes: int,
) -> int:
    read_fn = getattr(src_fh, "read", None)
    if not callable(read_fn):
        raise ValidationError("unsafe_archive_entry", "Archive member stream is not readable.")
    written = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as out_fh:
        while True:
            chunk = read_fn(_GIT_ARCHIVE_CHUNK_BYTES)
            if not isinstance(chunk, bytes) or not chunk:
                break
            written += len(chunk)
            if written > remaining_bytes:
                raise PayloadTooLargeError(
                    "workspace_archive_too_large",
                    "Decompressed workspace Git archive exceeds maximum allowed size.",
                )
            out_fh.write(chunk)
    return written


class _BoundedReadStream(io.BufferedIOBase):
    """Decompressed byte-budget stream wrapper enforced underneath `tarfile` metadata parsing."""

    def __init__(
        self,
        stream: io.BufferedIOBase | io.RawIOBase | io.BytesIO,
        *,
        max_bytes: int,
    ) -> None:
        self._stream = stream
        self._remaining = max_bytes

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1) -> bytes:
        if size == 0:
            return b""
        if size is None or size < 0:
            chunks: list[bytes] = []
            while True:
                to_read = min(_GIT_ARCHIVE_CHUNK_BYTES, self._remaining + 1)
                piece = self._stream.read(to_read)
                if not piece:
                    break
                if len(piece) > self._remaining:
                    raise PayloadTooLargeError(
                        "workspace_archive_too_large",
                        "Decompressed workspace Git archive exceeds maximum allowed size.",
                    )
                self._remaining -= len(piece)
                chunks.append(piece)
            return b"".join(chunks)
        to_read = min(size, self._remaining + 1)
        data = self._stream.read(to_read)
        if not data:
            return b""
        if len(data) > self._remaining:
            raise PayloadTooLargeError(
                "workspace_archive_too_large",
                "Decompressed workspace Git archive exceeds maximum allowed size.",
            )
        self._remaining -= len(data)
        return data

    def close(self) -> None:
        self._stream.close()
        super().close()


def _open_decompressed_archive_stream(
    archive_bytes: bytes,
) -> io.BufferedIOBase | io.RawIOBase | io.BytesIO:
    """Wrap compressed archive bytes in an incremental decompressor matching its magic header."""
    raw = io.BytesIO(archive_bytes)
    if archive_bytes.startswith(b"\x1f\x8b"):
        return gzip.GzipFile(fileobj=raw, mode="rb")
    if archive_bytes.startswith(b"BZh"):
        return bz2.BZ2File(raw, mode="rb")
    if archive_bytes.startswith(b"\xfd7zXZ\x00"):
        return lzma.LZMAFile(raw, mode="rb")
    return raw


def _extract_bare_repo_archive(
    archive_bytes: bytes,
    dest_parent: pathlib.Path,
    *,
    max_total_bytes: int,
    max_git_objects: int,
) -> None:
    """Stream-extract bare Git archive enforcing decompressed-stream, member, and path caps."""
    max_members = max_git_objects + _GIT_ARCHIVE_METADATA_ENTRY_OVERHEAD
    member_count = 0
    total_bytes = 0
    try:
        raw_stream = _open_decompressed_archive_stream(archive_bytes)
        bounded_stream = _BoundedReadStream(raw_stream, max_bytes=max_total_bytes)
        try:
            with tarfile.open(fileobj=bounded_stream, mode="r|") as tar:
                while (member := tar.next()) is not None:
                    member_count += 1
                    if member_count > max_members:
                        raise PayloadTooLargeError(
                            "workspace_archive_too_many_members",
                            f"Workspace Git archive exceeds {max_members} entries.",
                        )
                    if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                        raise ValidationError(
                            "unsafe_archive_entry", f"Unsafe archive entry: {member.name!r}"
                        )
                    target, rel = _validate_archive_member_path(
                        member.name, dest_parent, is_dir=member.isdir()
                    )
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    if not member.isreg():
                        raise ValidationError(
                            "unsafe_archive_entry",
                            f"Unsupported archive entry type: {member.name!r}",
                        )
                    remaining = max_total_bytes - total_bytes
                    if member.size < 0 or member.size > remaining:
                        raise PayloadTooLargeError(
                            "workspace_archive_too_large",
                            "Decompressed workspace Git archive exceeds maximum allowed size.",
                        )
                    fh = tar.extractfile(member)
                    if fh is None:
                        raise ValidationError(
                            "unsafe_archive_entry", f"Unreadable archive member: {member.name!r}"
                        )
                    with fh:
                        if rel.lower() == "config":
                            # Drain untrusted config under byte cap; safe bare config replaces it.
                            total_bytes += _drain_archive_member_bounded(
                                fh, remaining_bytes=remaining
                            )
                        else:
                            total_bytes += _write_archive_member_bounded(
                                fh, target, remaining_bytes=remaining
                            )
        finally:
            bounded_stream.close()
    except (tarfile.TarError, EOFError, OSError, zlib.error, lzma.LZMAError, ValueError) as exc:
        raise ValidationError(
            "invalid_workspace_archive", f"Malformed workspace Git archive: {exc}"
        ) from exc


def _resolve_search_subtree(
    repo: Repo,
    root_tree_oid: ObjectID,
    *,
    prefix: str,
    deadline: float,
) -> tuple[str, ObjectID | None, tuple[int, ObjectID] | None, bool]:
    """Descend directly to the tree or single file matching `prefix` within `deadline`."""
    if not prefix:
        return "", root_tree_oid, None, True
    cur_oid = root_tree_oid
    parts = prefix.split("/")
    for idx, seg in enumerate(parts):
        if time.monotonic() > deadline:
            return "", None, None, False
        tree_obj = repo.object_store[cur_oid]
        if not isinstance(tree_obj, Tree):
            return "", None, None, True
        seg_bytes = seg.encode("utf-8", errors="surrogateescape")
        try:
            mode, entry_oid = tree_obj[seg_bytes]
        except KeyError:
            return "", None, None, True
        if idx == len(parts) - 1:
            if stat.S_ISDIR(mode):
                return prefix, entry_oid, None, True
            if stat.S_ISREG(mode):
                return prefix, None, (mode, entry_oid), True
            return "", None, None, True
        if not stat.S_ISDIR(mode):
            return "", None, None, True
        cur_oid = entry_oid
    return "", None, None, True


def _walk_search_tree_bounded(
    repo: Repo,
    start_prefix: str,
    start_oid: ObjectID,
    *,
    max_files: int,
    deadline: float,
) -> tuple[dict[str, tuple[int, ObjectID]], list[str], bool]:
    files: dict[str, tuple[int, ObjectID]] = {}
    candidates: list[str] = []
    stack: list[tuple[str, int, ObjectID]] = [(start_prefix, stat.S_IFDIR, start_oid)]
    while stack:
        if time.monotonic() > deadline:
            return files, candidates, False
        cur_path, cur_mode, cur_oid = stack.pop()
        if stat.S_ISDIR(cur_mode):
            tree_obj = repo.object_store[cur_oid]
            if not isinstance(tree_obj, Tree):
                continue
            entries = sorted(
                tree_obj.items(),
                key=lambda item: item.path.decode("utf-8", errors="surrogateescape"),
            )
            for item in reversed(entries):
                name = item.path.decode("utf-8", errors="surrogateescape")
                full_path = f"{cur_path}/{name}" if cur_path else name
                stack.append((full_path, item.mode, item.sha))
        elif stat.S_ISREG(cur_mode):
            if len(candidates) >= max_files:
                return files, candidates, False
            files[cur_path] = (cur_mode, cur_oid)
            candidates.append(cur_path)
    return files, candidates, True


def _collect_search_candidates_bounded(
    repo: Repo,
    root_tree_oid: ObjectID,
    *,
    prefix: str,
    max_files: int,
    deadline: float,
) -> tuple[dict[str, tuple[int, ObjectID]], list[str], bool]:
    """Traverse only the `prefix`-relevant Git subtree under shared file cap and wall deadline."""
    start_prefix, start_oid, single_file, resolved_ok = _resolve_search_subtree(
        repo,
        root_tree_oid,
        prefix=prefix,
        deadline=deadline,
    )
    if not resolved_ok:
        return {}, [], False
    if single_file is not None:
        return {start_prefix: single_file}, [start_prefix], True
    if start_oid is None:
        return {}, [], True
    return _walk_search_tree_bounded(
        repo,
        start_prefix,
        start_oid,
        max_files=max_files,
        deadline=deadline,
    )


def _expected_ref_object_types(ref_name: bytes) -> tuple[type[ShaFile], ...]:
    if ref_name == b"HEAD" or ref_name.startswith(b"refs/heads/"):
        return (Commit,)
    return (Commit, Tag)


def _assert_expected_git_type(
    oid: ObjectID,
    actual_type: type[ShaFile],
    expected_types: tuple[type[ShaFile], ...],
) -> None:
    if not issubclass(actual_type, expected_types):
        expected_names = "/".join(t.__name__ for t in expected_types)
        raise ValidationError(
            "invalid_workspace_archive",
            f"Git object {oid.decode('ascii', errors='replace')} has type "
            f"{actual_type.__name__}, expected {expected_names}.",
        )


def _enqueue_tree_edges(
    tree_obj: Tree,
    pending: list[tuple[ObjectID, tuple[type[ShaFile], ...]]],
) -> None:
    for entry in tree_obj.items():
        if (
            not entry.path
            or entry.path in {b".", b".."}
            or b"/" in entry.path
            or b"\x00" in entry.path
        ):
            raise ValidationError(
                "invalid_workspace_archive",
                f"Unsafe Git tree entry name in imported archive: {entry.path!r}",
            )
        if stat.S_ISDIR(entry.mode):
            pending.append((entry.sha, (Tree,)))
        elif stat.S_ISREG(entry.mode):
            pending.append((entry.sha, (Blob,)))
        else:
            raise ValidationError(
                "git_unsupported_tree_entry",
                f"Unsupported Git tree entry mode {oct(entry.mode)} in imported archive.",
            )


def _enqueue_git_object_edges(
    obj: ShaFile,
    pending: list[tuple[ObjectID, tuple[type[ShaFile], ...]]],
) -> None:
    if isinstance(obj, Commit):
        pending.append((obj.tree, (Tree,)))
        pending.extend((parent_oid, (Commit,)) for parent_oid in obj.parents)
    elif isinstance(obj, Tree):
        _enqueue_tree_edges(obj, pending)
    elif isinstance(obj, Tag):
        target_cls, target_oid = obj.object
        if target_cls not in {Commit, Tag, Tree, Blob}:
            raise ValidationError(
                "invalid_workspace_archive",
                f"Unsupported Git tag target type: {target_cls!r}",
            )
        pending.append((target_oid, (target_cls,)))
    elif not isinstance(obj, Blob):
        raise ValidationError(
            "invalid_workspace_archive",
            f"Unsupported Git object type in imported archive: {type(obj).__name__}",
        )


def _verify_reachable_git_objects(repo: Repo, *, max_git_objects: int) -> None:
    """Walk all refs in `repo` and validate every reachable edge's expected Git object type."""
    verified_types: dict[ObjectID, type[ShaFile]] = {}
    pending: list[tuple[ObjectID, tuple[type[ShaFile], ...]]] = [
        (oid, _expected_ref_object_types(bytes(ref_name)))
        for ref_name, oid in repo.refs.as_dict().items()
    ]
    while pending:
        oid, expected_types = pending.pop()
        existing_type = verified_types.get(oid)
        if existing_type is not None:
            _assert_expected_git_type(oid, existing_type, expected_types)
            continue
        obj = repo.object_store[oid]
        _assert_expected_git_type(oid, type(obj), expected_types)
        verified_types[oid] = type(obj)
        if len(verified_types) > max_git_objects:
            raise PayloadTooLargeError(
                "import_git_objects_exceeded",
                f"Imported Git repository exceeds {max_git_objects} Git objects.",
            )
        _enqueue_git_object_edges(obj, pending)


def _verify_git_object_count_bounded(repo_path: pathlib.Path, *, max_git_objects: int) -> None:
    """Validate imported bare repo object count AND reachability of all referenced Git objects."""
    try:
        repo = Repo(str(repo_path), bare=True)
    except (
        OSError,
        NotGitRepository,
        FileFormatException,
        ObjectFormatException,
        ValueError,
    ) as exc:
        raise ValidationError(
            "invalid_workspace_archive", f"Imported workspace is not a valid Git repository: {exc}"
        ) from exc
    try:
        for count, _oid_item in enumerate(repo.object_store, start=1):
            if count > max_git_objects:
                raise PayloadTooLargeError(
                    "import_git_objects_exceeded",
                    f"Imported Git repository exceeds {max_git_objects} Git objects.",
                )
        _verify_reachable_git_objects(repo, max_git_objects=max_git_objects)
    except (
        KeyError,
        OSError,
        NotGitRepository,
        FileFormatException,
        ObjectFormatException,
        ValueError,
    ) as exc:
        raise ValidationError(
            "invalid_workspace_archive", f"Corrupt Git object store in imported archive: {exc}"
        ) from exc
    finally:
        repo.close()
