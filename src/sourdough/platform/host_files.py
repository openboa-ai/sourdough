"""Zero-trust `O_NOFOLLOW` host filesystem mirroring and atomic file primitives."""

from __future__ import annotations

import contextlib
import errno
import os
import pathlib
import shutil
import stat
import tempfile
import uuid
from typing import Final

from sourdough.domain.errors import ForbiddenError, ValidationError
from sourdough.domain.policy import normalize_repo_path

MAX_MIRROR_FILES: Final[int] = 10_000
MAX_MIRROR_TOTAL_BYTES: Final[int] = 64 * 1024 * 1024
MAX_SINGLE_FILE_BYTES: Final[int] = 16 * 1024 * 1024

_DIR_FLAGS: Final[int] = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_FLAGS: Final[int] = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def atomic_write_bytes(path: pathlib.Path, data: bytes, *, mode: int = 0o644) -> None:
    """Atomically write `data` to `path` via temp file + fsync + `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".sd-tmp-", dir=str(path.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        tmp_path.replace(path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text(path: pathlib.Path, content: str, *, mode: int = 0o644) -> None:
    """Atomically write UTF-8 `content` to `path`."""
    atomic_write_bytes(path, content.encode("utf-8"), mode=mode)


def _read_regular_file_nofollow(dir_fd: int, name: str, rel_path: str) -> tuple[bytes, int]:
    fd = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
    try:
        st_res = os.fstat(fd)
        if not stat.S_ISREG(st_res.st_mode):
            raise ForbiddenError("unsafe_file_type", f"Non-regular file rejected: {rel_path}")
        if st_res.st_size > MAX_SINGLE_FILE_BYTES:
            raise ValidationError(
                "file_too_large",
                f"File {rel_path} exceeds {MAX_SINGLE_FILE_BYTES} bytes.",
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_SINGLE_FILE_BYTES:
                raise ValidationError("file_too_large", f"File {rel_path} grew beyond limit.")
            chunks.append(chunk)
        return b"".join(chunks), stat.S_IMODE(st_res.st_mode)
    finally:
        os.close(fd)


def _process_dir_entry(
    cur_fd: int,
    name: str,
    rel_prefix: str,
    *,
    stack: list[tuple[int, str]],
    collected: dict[str, tuple[bytes, int]],
    max_files: int,
) -> int:
    if not rel_prefix and name == ".git":
        return 0
    rel = f"{rel_prefix}/{name}" if rel_prefix else name
    norm_rel = normalize_repo_path(rel)
    st_res = os.lstat(name, dir_fd=cur_fd)
    if stat.S_ISLNK(st_res.st_mode):
        raise ForbiddenError("symlink_rejected", f"Symlink rejected: {norm_rel}")
    if stat.S_ISDIR(st_res.st_mode):
        child_fd = os.open(name, _DIR_FLAGS, dir_fd=cur_fd)
        stack.append((child_fd, norm_rel))
        return 0
    if not stat.S_ISREG(st_res.st_mode):
        raise ForbiddenError("special_file_rejected", f"Special file rejected: {norm_rel}")
    if len(collected) >= max_files:
        raise ValidationError("too_many_files", f"Workspace exceeds {max_files} files.")
    data, mode = _read_regular_file_nofollow(cur_fd, name, norm_rel)
    collected[norm_rel] = (data, mode)
    return len(data)


def _collect_nofollow_entries(
    src_root: pathlib.Path,
    *,
    max_files: int,
    max_total_bytes: int,
) -> dict[str, tuple[bytes, int]]:
    collected: dict[str, tuple[bytes, int]] = {}
    total_bytes = 0
    root_fd = os.open(str(src_root), _DIR_FLAGS)
    stack: list[tuple[int, str]] = [(root_fd, "")]
    try:
        while stack:
            cur_fd, rel_prefix = stack.pop()
            try:
                with os.scandir(cur_fd) as it:
                    names = sorted(entry.name for entry in it)
                for name in names:
                    total_bytes += _process_dir_entry(
                        cur_fd,
                        name,
                        rel_prefix,
                        stack=stack,
                        collected=collected,
                        max_files=max_files,
                    )
                    if total_bytes > max_total_bytes:
                        raise ValidationError(
                            "workspace_too_large",
                            f"Workspace exceeds {max_total_bytes} total bytes.",
                        )
            finally:
                os.close(cur_fd)
    except BaseException:
        for fd_rem, _ in stack:
            os.close(fd_rem)
        raise
    return collected


def mirror_untrusted_tree(
    src_clone: pathlib.Path,
    dst_staging: pathlib.Path,
    *,
    max_files: int = MAX_MIRROR_FILES,
    max_total_bytes: int = MAX_MIRROR_TOTAL_BYTES,
) -> tuple[str, ...]:
    """Mirror regular files from untrusted `src_clone` into host `dst_staging` using `O_NOFOLLOW`.

    Never trusts or touches `.git/` in `src_clone`; preserves `dst_staging/.git/`.
    Returns sorted relative paths present in the mirrored tree.
    """
    entries = _collect_nofollow_entries(
        src_clone.resolve(), max_files=max_files, max_total_bytes=max_total_bytes
    )
    dst_resolved = dst_staging.resolve()
    for child in list(dst_resolved.iterdir()):
        if child.name == ".git":
            continue
        if child.is_symlink() or child.is_file():
            child.unlink()
        else:
            shutil.rmtree(child)
    for rel_path, (data, mode) in entries.items():
        target = dst_resolved / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        exec_bit = 0o755 if (mode & 0o111) else 0o644
        target.chmod(exec_bit)
    return tuple(sorted(entries))


_WRITE_NOFOLLOW_FLAGS: Final[int] = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def _open_dir_writable_nofollow(parent_fd: int, name: str) -> int:
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except PermissionError:
        st_res = os.lstat(name, dir_fd=parent_fd)
        if not stat.S_ISDIR(st_res.st_mode):
            raise
        try:
            os.chmod(name, 0o700, dir_fd=parent_fd, follow_symlinks=False)
        except NotImplementedError:
            os.chmod(name, 0o700, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno not in {errno.EOPNOTSUPP, errno.ENOTSUP}:
                raise
            os.chmod(name, 0o700, dir_fd=parent_fd)
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    with contextlib.suppress(OSError):
        os.fchmod(fd, 0o700)
    return fd


def _rmtree_dir_fd_nofollow(parent_fd: int, name: str) -> None:
    """Iteratively remove directory `name` under `parent_fd` without following symlinks."""
    sub_fd = _open_dir_writable_nofollow(parent_fd, name)
    try:
        with os.scandir(sub_fd) as it:
            sub_names = [e.name for e in it]
    except BaseException:
        os.close(sub_fd)
        raise
    stack: list[tuple[int, int, str, list[str], int]] = [(sub_fd, parent_fd, name, sub_names, 0)]
    try:
        while stack:
            cur_fd, par_fd, cur_name, names, idx = stack[-1]
            if idx >= len(names):
                stack.pop()
                os.close(cur_fd)
                os.rmdir(cur_name, dir_fd=par_fd)
                continue
            stack[-1] = (cur_fd, par_fd, cur_name, names, idx + 1)
            child = names[idx]
            st_res = os.lstat(child, dir_fd=cur_fd)
            if stat.S_ISDIR(st_res.st_mode):
                child_fd = _open_dir_writable_nofollow(cur_fd, child)
                try:
                    with os.scandir(child_fd) as cit:
                        child_names = [e.name for e in cit]
                except BaseException:
                    os.close(child_fd)
                    raise
                stack.append((child_fd, cur_fd, child, child_names, 0))
            else:
                os.unlink(child, dir_fd=cur_fd)
    finally:
        for leftover_fd, _, _, _, _ in stack:
            os.close(leftover_fd)


def rmtree_nofollow_force(path: pathlib.Path) -> None:
    """Remove file, symlink, or directory tree via `dir_fd` + `O_NOFOLLOW`, fixing `0000`/`0500`."""
    if not path.name or path.name in {".", ".."}:
        return
    try:
        parent_fd = os.open(str(path.parent.resolve()), _DIR_FLAGS)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            st_res = os.lstat(path.name, dir_fd=parent_fd)
            if stat.S_ISDIR(st_res.st_mode):
                _rmtree_dir_fd_nofollow(parent_fd, path.name)
            else:
                os.unlink(path.name, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


def _open_or_create_subdir_nofollow(
    cur_fd: int, part: str, *, norm_path: str, uid: int, gid: int
) -> int:
    try:
        return os.open(part, _DIR_FLAGS, dir_fd=cur_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ForbiddenError(
                "symlink_rejected", f"Symlink component rejected during sync: {norm_path}"
            ) from exc
        if exc.errno == errno.ENOTDIR:
            st_res = os.lstat(part, dir_fd=cur_fd)
            if stat.S_ISLNK(st_res.st_mode):
                raise ForbiddenError(
                    "symlink_rejected", f"Symlink component rejected during sync: {norm_path}"
                ) from exc
            os.unlink(part, dir_fd=cur_fd)
        elif exc.errno != errno.ENOENT:
            raise
    os.mkdir(part, 0o755, dir_fd=cur_fd)
    child_fd = os.open(part, _DIR_FLAGS, dir_fd=cur_fd)
    if os.geteuid() == 0:
        with contextlib.suppress(OSError):
            os.fchown(child_fd, uid, gid)
    return child_fd


def _open_existing_subdir_nofollow(cur_fd: int, part: str, *, norm_path: str) -> int | None:
    try:
        return os.open(part, _DIR_FLAGS, dir_fd=cur_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ForbiddenError(
                "symlink_rejected", f"Symlink component rejected during sync: {norm_path}"
            ) from exc
        if exc.errno == errno.ENOTDIR:
            if stat.S_ISLNK(os.lstat(part, dir_fd=cur_fd).st_mode):
                raise ForbiddenError(
                    "symlink_rejected", f"Symlink component rejected during sync: {norm_path}"
                ) from exc
            return None
        if exc.errno == errno.ENOENT:
            return None
        raise


def delete_relpath_nofollow(root: pathlib.Path, rel_path: str) -> None:
    """Delete `rel_path` under `root` strictly via `dir_fd` + `O_NOFOLLOW`."""
    norm = normalize_repo_path(rel_path)
    parts = pathlib.PurePosixPath(norm).parts
    if not parts or ".git" in parts:
        return
    cur_fd = os.open(str(root.resolve()), _DIR_FLAGS)
    try:
        for part in parts[:-1]:
            next_fd = _open_existing_subdir_nofollow(cur_fd, part, norm_path=norm)
            if next_fd is None:
                return
            os.close(cur_fd)
            cur_fd = next_fd
        leaf = parts[-1]
        try:
            st_res = os.lstat(leaf, dir_fd=cur_fd)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st_res.st_mode):
            raise ForbiddenError("symlink_rejected", f"Symlink rejected during sync: {norm}")
        if stat.S_ISDIR(st_res.st_mode):
            _rmtree_dir_fd_nofollow(cur_fd, leaf)
        else:
            os.unlink(leaf, dir_fd=cur_fd)
    finally:
        os.close(cur_fd)


def write_relpath_nofollow(
    root: pathlib.Path, rel_path: str, data: bytes, *, mode: int = 0o644
) -> None:
    """Atomically write `rel_path` under `root` strictly via `dir_fd` + `O_NOFOLLOW`."""
    norm = normalize_repo_path(rel_path)
    parts = pathlib.PurePosixPath(norm).parts
    if not parts or ".git" in parts:
        return
    cur_fd = os.open(str(root.resolve()), _DIR_FLAGS)
    try:
        root_st = os.fstat(cur_fd)
        uid, gid = root_st.st_uid, root_st.st_gid
        for part in parts[:-1]:
            next_fd = _open_or_create_subdir_nofollow(
                cur_fd, part, norm_path=norm, uid=uid, gid=gid
            )
            os.close(cur_fd)
            cur_fd = next_fd
        leaf = parts[-1]
        try:
            leaf_st = os.lstat(leaf, dir_fd=cur_fd)
        except FileNotFoundError:
            leaf_st = None
        if leaf_st is not None:
            if stat.S_ISLNK(leaf_st.st_mode):
                raise ForbiddenError("symlink_rejected", f"Symlink rejected during sync: {norm}")
            if stat.S_ISDIR(leaf_st.st_mode):
                _rmtree_dir_fd_nofollow(cur_fd, leaf)
        tmp_name = f".sd-sync-{uuid.uuid4().hex[:12]}"
        w_fd = os.open(tmp_name, _WRITE_NOFOLLOW_FLAGS, mode, dir_fd=cur_fd)
        try:
            os.fchmod(w_fd, mode)
            if os.geteuid() == 0:
                with contextlib.suppress(OSError):
                    os.fchown(w_fd, uid, gid)
            with os.fdopen(w_fd, "wb") as fh:
                w_fd = -1
                fh.write(data)
                fh.flush()
            os.replace(tmp_name, leaf, src_dir_fd=cur_fd, dst_dir_fd=cur_fd)
        except BaseException:
            if w_fd >= 0:
                os.close(w_fd)
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=cur_fd)
            raise
    finally:
        os.close(cur_fd)
