"""Pure-stdlib filesystem safety primitives: private dirs, containment, O_NOFOLLOW, and atomic writes.

Tier 0 shared foundation module (stdlib + errors only) reused across Agent, Company,
and External zones to enforce 0o700 directories, 0o600 files, symlink/hardlink refusal,
short-write safe atomic swaps, and store-relative Desk path resolution.
"""

from __future__ import annotations

import os
import stat
import threading
from pathlib import Path

from ..errors import DomainRefused

O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def normalize_relpath_parts(relpath: str) -> tuple[str, list[str]]:
    """Validate and normalize a relative POSIX path with zero traversal or control chars."""
    if not isinstance(relpath, str):
        raise DomainRefused("Relative path must be a string")
    raw = relpath.strip()
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw or "\\" in raw:
        raise DomainRefused(f"Invalid relative path: {relpath!r}")
    if raw.startswith("/") or raw.endswith("/"):
        raise DomainRefused(f"Invalid relative path: {relpath!r}")
    parts = raw.split("/")
    for seg in parts:
        if not seg or seg in (".", ".."):
            raise DomainRefused(
                f"Path traversal or empty segment rejected: {relpath!r}"
            )
    return "/".join(parts), parts


def ensure_private_dir(path: Path, *, root_boundary: Path | None = None) -> Path:
    """Create and verify a non-symlink 0o700 directory (checking intermediate symlinks if bounded)."""
    target = path.absolute()
    if root_boundary is not None:
        base = root_boundary.absolute()
        try:
            rel = target.relative_to(base)
        except ValueError as exc:
            raise DomainRefused(f"Directory {target} escapes boundary {base}") from exc
        cursor = base
        cursor.mkdir(mode=0o700, parents=True, exist_ok=True)
        b_info = os.lstat(cursor)
        if stat.S_ISLNK(b_info.st_mode) or not stat.S_ISDIR(b_info.st_mode):
            raise DomainRefused(
                f"Directory boundary must be a non-symlink directory: {cursor}"
            )
        os.chmod(cursor, 0o700)
        for seg in rel.parts:
            cursor = cursor / seg
            if cursor.is_symlink():
                raise DomainRefused(f"Refused to traverse symlink directory: {cursor}")
            cursor.mkdir(mode=0o700, exist_ok=True)
            info = os.lstat(cursor)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise DomainRefused(f"Path must be a non-symlink directory: {cursor}")
            os.chmod(cursor, 0o700)
        return cursor

    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(target)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise DomainRefused(f"Path must be a non-symlink directory: {target}")
    os.chmod(target, 0o700)
    return target


def resolve_contained_path(root: Path, relpath: str) -> Path:
    """Resolve relpath strictly within root, rejecting symlinks along intermediate components."""
    abs_root = root.absolute()
    if abs_root.exists():
        root_info = os.lstat(abs_root)
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise DomainRefused(f"Root must be a non-symlink directory: {abs_root}")
    norm, parts = normalize_relpath_parts(relpath)
    cursor = abs_root
    for seg in parts[:-1]:
        cursor = cursor / seg
        if cursor.is_symlink():
            raise DomainRefused(f"Refused to traverse symlink component: {norm}")
        if cursor.exists():
            c_info = os.lstat(cursor)
            if not stat.S_ISDIR(c_info.st_mode):
                raise DomainRefused(f"Expected directory component in path: {norm}")
    candidate = cursor / parts[-1]
    if candidate.is_symlink():
        raise DomainRefused(f"Refused to access symlink file: {norm}")
    resolved_root = abs_root.resolve()
    resolved_candidate = candidate.resolve(strict=False)
    try:
        resolved_candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise DomainRefused(f"Path escapes root boundary: {norm}") from exc
    return candidate


def resolve_desk_root(
    store_dir: Path | None,
    desk_path: str | Path,
    *,
    principal_id: str | None = None,
) -> Path:
    """Resolve a persisted principal.desk_path (store-relative or legacy absolute) safely.

    Relative paths such as ``desks/<principal_id>`` are contained strictly under ``store_dir``.
    Legacy absolute paths remain supported for backward compatibility with existing stores.
    """
    raw = str(desk_path or "").strip()
    if not raw:
        if principal_id and store_dir is not None:
            return resolve_contained_path(store_dir.absolute(), f"desks/{principal_id}")
        raise DomainRefused("desk_path must be non-empty")
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate.absolute()
    if store_dir is None:
        raise DomainRefused(
            f"store_dir is required to resolve relative desk_path: {raw!r}"
        )
    return resolve_contained_path(store_dir.absolute(), raw)


def read_regular_bytes_nolock(
    path: Path,
    *,
    label: str,
    max_bytes: int | None = None,
) -> tuple[bytes, os.stat_result]:
    """Read a regular non-symlink, non-hardlinked file via O_NOFOLLOW with optional byte cap."""
    try:
        linfo = os.lstat(path)
    except FileNotFoundError as exc:
        raise DomainRefused(f"File not found: {label}") from exc
    if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
        raise DomainRefused(f"File must be a regular non-symlink file: {label}")
    if linfo.st_nlink > 1:
        raise DomainRefused(f"File cannot be hard-linked: {label}")
    if max_bytes is not None and linfo.st_size > max_bytes:
        raise DomainRefused(f"File exceeds {max_bytes}-byte limit: {label}")
    try:
        fd = os.open(path, os.O_RDONLY | O_NOFOLLOW)
    except FileNotFoundError as exc:
        raise DomainRefused(f"File not found: {label}") from exc
    except OSError as exc:
        raise DomainRefused(f"Refused to open file {label}: {exc}") from exc
    try:
        finfo = os.fstat(fd)
        if not stat.S_ISREG(finfo.st_mode):
            raise DomainRefused(f"File must be a regular file: {label}")
        if finfo.st_nlink > 1:
            raise DomainRefused(f"File cannot be hard-linked: {label}")
        if max_bytes is not None and finfo.st_size > max_bytes:
            raise DomainRefused(f"File exceeds {max_bytes}-byte limit: {label}")
        chunks: list[bytes] = []
        total = 0
        limit = (max_bytes + 1) if max_bytes is not None else None
        while True:
            to_read = 65_536 if limit is None else min(65_536, limit - total)
            if to_read <= 0:
                break
            chunk = os.read(fd, to_read)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise DomainRefused(f"File exceeds {max_bytes}-byte limit: {label}")
        return b"".join(chunks), finfo
    finally:
        os.close(fd)


def atomic_write_bytes_nolock(
    path: Path,
    data: bytes,
    *,
    root_boundary: Path | None = None,
) -> None:
    """Atomically write bytes to a 0o600 regular file with O_NOFOLLOW, short-write loop, and fsync."""
    if root_boundary is not None:
        ensure_private_dir(path.parent, root_boundary=root_boundary)
    else:
        ensure_private_dir(path.parent)
    try:
        existing_info = os.lstat(path)
    except FileNotFoundError:
        existing_info = None
    if existing_info is not None:
        if stat.S_ISLNK(existing_info.st_mode) or not stat.S_ISREG(
            existing_info.st_mode
        ):
            raise DomainRefused(
                f"Refused to overwrite non-regular or symlink path: {path.name}"
            )
        if existing_info.st_nlink > 1:
            raise DomainRefused(f"Refused to overwrite hard-linked file: {path.name}")

    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | O_NOFOLLOW, 0o600)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("Short write to temp file")
            written += n
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    else:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


__all__ = [
    "O_NOFOLLOW",
    "atomic_write_bytes_nolock",
    "ensure_private_dir",
    "normalize_relpath_parts",
    "read_regular_bytes_nolock",
    "resolve_contained_path",
    "resolve_desk_root",
]
