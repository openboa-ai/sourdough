"""Host atomic file writes and hostile-sandbox-safe `O_NOFOLLOW` cleanup primitives."""

from __future__ import annotations

import contextlib
import errno
import os
import pathlib
import stat
import tempfile
import uuid
from typing import Final

from sourdough.domain.errors import ForbiddenError, NotFoundError, ValidationError
from sourdough.domain.policy import normalize_repo_path

_DIR_FLAGS: Final[int] = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_READ_NOFOLLOW_FLAGS: Final[int] = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_WRITE_NOFOLLOW_FLAGS: Final[int] = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_APPEND_NOFOLLOW_FLAGS: Final[int] = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_APPEND
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_MAX_READ_BYTES: Final[int] = 4 * 1024 * 1024
_MAX_COPY_TREE_BYTES: Final[int] = 32 * 1024 * 1024
_COPY_CHUNK_BYTES: Final[int] = 65_536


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
                "symlink_rejected", f"Symlink component rejected during write: {norm_path}"
            ) from exc
        if exc.errno == errno.ENOTDIR:
            st_res = os.lstat(part, dir_fd=cur_fd)
            if stat.S_ISLNK(st_res.st_mode):
                raise ForbiddenError(
                    "symlink_rejected", f"Symlink component rejected during write: {norm_path}"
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
                raise ForbiddenError("symlink_rejected", f"Symlink rejected during write: {norm}")
            if stat.S_ISDIR(leaf_st.st_mode):
                _rmtree_dir_fd_nofollow(cur_fd, leaf)
        tmp_name = f".sd-stage-{uuid.uuid4().hex[:12]}"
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


def append_relpath_nofollow(
    root: pathlib.Path,
    rel_path: str,
    data: bytes,
    *,
    mode: int = 0o600,
    init_header: bytes = b"",
) -> None:
    """Append `data` to regular file `rel_path` under `root` via `dir_fd` + `O_NOFOLLOW`."""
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
            a_fd = os.open(leaf, _APPEND_NOFOLLOW_FLAGS, mode, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ForbiddenError(
                    "symlink_rejected", f"Symlink rejected during append: {norm}"
                ) from exc
            raise
        try:
            a_st = os.fstat(a_fd)
            if not stat.S_ISREG(a_st.st_mode):
                raise ForbiddenError(
                    "non_regular_file_rejected", f"Non-regular file rejected during append: {norm}"
                )
            os.fchmod(a_fd, mode)
            if os.geteuid() == 0:
                with contextlib.suppress(OSError):
                    os.fchown(a_fd, uid, gid)
            payload = (init_header + data) if (a_st.st_size == 0 and init_header) else data
            with os.fdopen(a_fd, "wb") as fh:
                a_fd = -1
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            if a_fd >= 0:
                os.close(a_fd)
    finally:
        os.close(cur_fd)


def assert_safe_external_workspace_root(
    company_dir: pathlib.Path, candidate: pathlib.Path
) -> pathlib.Path:
    """Reject external workspace paths overlapping `<company_dir>`, its ancestors, or subdirs."""
    res = candidate.resolve()
    c_res = company_dir.resolve()
    if res == c_res or c_res.is_relative_to(res) or res.is_relative_to(c_res):
        raise ForbiddenError(
            "workspace_overlaps_company_dir",
            f"External workspace path cannot overlap company_dir: {res}",
        )
    return res


def assert_safe_sandbox_path(company_dir: pathlib.Path, path: pathlib.Path) -> pathlib.Path:
    """Permit external paths outside `company_dir` or strictly worker-safe subtrees inside it."""
    res = path.resolve()
    c_res = company_dir.resolve()
    if res == c_res or c_res.is_relative_to(res):
        raise ForbiddenError("unsafe_sandbox_path", f"Path overlaps company_dir root: {res}")
    if not res.is_relative_to(c_res):
        return res
    rel = res.relative_to(c_res).parts
    if rel == ("company",):
        return res
    if len(rel) >= 2 and rel[0] in {"clones", "checks"}:
        return res
    if len(rel) == 3 and rel[0] == "sandboxes" and rel[2] in {"repo", "harness-home"}:
        return res
    raise ForbiddenError(
        "unsafe_sandbox_path",
        f"Path inside company_dir is forbidden for worker sandboxes: {res}",
    )


def _open_existing_subdir_nofollow(cur_fd: int, part: str, *, norm_path: str) -> int:
    try:
        return os.open(part, _DIR_FLAGS, dir_fd=cur_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ForbiddenError(
                "symlink_rejected", f"Symlink component rejected during read: {norm_path}"
            ) from exc
        if exc.errno == errno.ENOTDIR:
            with contextlib.suppress(OSError):
                if stat.S_ISLNK(os.lstat(part, dir_fd=cur_fd).st_mode):
                    raise ForbiddenError(
                        "symlink_rejected",
                        f"Symlink component rejected during read: {norm_path}",
                    ) from exc
            raise NotFoundError(
                "workspace_file_not_found", f"File {norm_path!r} not found."
            ) from exc
        if exc.errno == errno.ENOENT:
            raise NotFoundError(
                "workspace_file_not_found", f"File {norm_path!r} not found."
            ) from exc
        raise


def _open_leaf_reg_nofollow(cur_fd: int, leaf: str, *, norm: str, rel_path: str) -> int:
    try:
        f_fd = os.open(leaf, _READ_NOFOLLOW_FLAGS, dir_fd=cur_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ForbiddenError(
                "symlink_rejected", f"Symlink rejected during read: {norm}"
            ) from exc
        if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.EISDIR}:
            raise NotFoundError(
                "workspace_file_not_found", f"File {rel_path!r} not found."
            ) from exc
        raise
    f_st = os.fstat(f_fd)
    if not stat.S_ISREG(f_st.st_mode):
        os.close(f_fd)
        raise ForbiddenError(
            "non_regular_file_rejected", f"Non-regular file rejected during read: {norm}"
        )
    return f_fd


def read_relpath_nofollow(
    root: pathlib.Path,
    rel_path: str,
    *,
    max_bytes: int = _MAX_READ_BYTES,
    truncate: bool = False,
    from_tail: bool = False,
) -> bytes:
    """Read regular file `rel_path` under `root` strictly via `dir_fd` + `O_NOFOLLOW`."""
    norm = normalize_repo_path(rel_path)
    parts = pathlib.PurePosixPath(norm).parts
    if not parts:
        raise NotFoundError("workspace_file_not_found", f"File {rel_path!r} not found.")
    try:
        cur_fd = os.open(str(root.resolve()), _DIR_FLAGS)
    except OSError as exc:
        raise NotFoundError("workspace_file_not_found", f"File {rel_path!r} not found.") from exc
    try:
        for part in parts[:-1]:
            next_fd = _open_existing_subdir_nofollow(cur_fd, part, norm_path=norm)
            os.close(cur_fd)
            cur_fd = next_fd
        f_fd = _open_leaf_reg_nofollow(cur_fd, parts[-1], norm=norm, rel_path=rel_path)
        try:
            f_st = os.fstat(f_fd)
            if truncate and from_tail and f_st.st_size > max_bytes:
                os.lseek(f_fd, f_st.st_size - max_bytes, os.SEEK_SET)
            with os.fdopen(f_fd, "rb") as fh:
                f_fd = -1
                data = fh.read(max_bytes + 1)
        finally:
            if f_fd >= 0:
                os.close(f_fd)
        if len(data) > max_bytes:
            if truncate:
                return data[-max_bytes:] if from_tail else data[:max_bytes]
            raise ValidationError("file_too_large", f"File {norm!r} exceeds maximum readable size.")
        return data
    finally:
        os.close(cur_fd)


def _copy_reg_file_nofollow(
    src_dir_fd: int,
    dst_dir_fd: int,
    name: str,
    *,
    remaining_bytes: int,
) -> int:
    try:
        r_fd = os.open(name, _READ_NOFOLLOW_FLAGS, dir_fd=src_dir_fd)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES}:
            return 0
        raise
    try:
        f_st = os.fstat(r_fd)
        if not stat.S_ISREG(f_st.st_mode):
            return 0
        dst_mode = 0o700 if (f_st.st_mode & stat.S_IXUSR) else 0o600
        w_fd = os.open(name, _WRITE_NOFOLLOW_FLAGS, dst_mode, dir_fd=dst_dir_fd)
        copied = 0
        try:
            os.fchmod(w_fd, dst_mode)
            while True:
                chunk = os.read(r_fd, _COPY_CHUNK_BYTES)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > remaining_bytes:
                    raise ValidationError(
                        "precheck_copy_too_large",
                        "Company workspace copy for precheck exceeded size limit.",
                    )
                os.write(w_fd, chunk)
            return copied
        finally:
            os.close(w_fd)
    finally:
        os.close(r_fd)


def _open_copy_subdir_nofollow(
    s_fd: int, d_fd: int, name: str
) -> tuple[int, int, list[str]] | None:
    try:
        child_s_fd = os.open(name, _DIR_FLAGS, dir_fd=s_fd)
    except OSError:
        return None
    try:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=d_fd)
        child_d_fd = os.open(name, _DIR_FLAGS, dir_fd=d_fd)
        try:
            with os.scandir(child_s_fd) as cit:
                child_names = [e.name for e in cit]
        except BaseException:
            os.close(child_d_fd)
            raise
    except BaseException:
        os.close(child_s_fd)
        raise
    return child_s_fd, child_d_fd, child_names


def _open_copy_roots_nofollow(
    src_dir: pathlib.Path, dst_dir: pathlib.Path
) -> tuple[int, int, list[str]] | None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    try:
        src_root_fd = os.open(str(src_dir.resolve()), _DIR_FLAGS)
    except OSError:
        return None
    try:
        dst_root_fd = os.open(str(dst_dir.resolve()), _DIR_FLAGS)
    except BaseException:
        os.close(src_root_fd)
        raise
    try:
        with os.scandir(src_root_fd) as it:
            return src_root_fd, dst_root_fd, [entry.name for entry in it]
    except BaseException:
        os.close(src_root_fd)
        os.close(dst_root_fd)
        raise


def copy_tree_nofollow(
    src_dir: pathlib.Path,
    dst_dir: pathlib.Path,
    *,
    max_total_bytes: int = _MAX_COPY_TREE_BYTES,
) -> None:
    """Copy regular files from `src_dir` to `dst_dir` via `O_NOFOLLOW`, skipping symlinks/FIFOs."""
    roots = _open_copy_roots_nofollow(src_dir, dst_dir)
    if roots is None:
        return
    stack: list[tuple[int, int, list[str], int]] = [(roots[0], roots[1], roots[2], 0)]
    copied_total = 0
    try:
        while stack:
            s_fd, d_fd, names, idx = stack[-1]
            if idx >= len(names):
                stack.pop()
                os.close(s_fd)
                os.close(d_fd)
                continue
            stack[-1] = (s_fd, d_fd, names, idx + 1)
            name = names[idx]
            try:
                st_res = os.lstat(name, dir_fd=s_fd)
            except OSError:
                continue
            if stat.S_ISDIR(st_res.st_mode):
                opened = _open_copy_subdir_nofollow(s_fd, d_fd, name)
                if opened is not None:
                    stack.append((opened[0], opened[1], opened[2], 0))
            elif stat.S_ISREG(st_res.st_mode):
                copied_total += _copy_reg_file_nofollow(
                    s_fd, d_fd, name, remaining_bytes=max_total_bytes - copied_total
                )
    finally:
        for rem_s, rem_d, _, _ in stack:
            os.close(rem_s)
            os.close(rem_d)
