"""L1 POSIX `dir_fd`/`O_NOFOLLOW` host file operations for `host.token` and session logs."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import re
import secrets
import stat
from typing import TYPE_CHECKING, Final, Protocol

from sourdough.domain.errors import ForbiddenError, NotFoundError, ValidationError
from sourdough.domain.types import SessionLogChunk

if TYPE_CHECKING:
    import pathlib


class _LogScrubber(Protocol):
    """Minimal byte-scrubbing contract needed by bounded session log reads."""

    def max_variant_bytes(self) -> int: ...

    def scrub_bytes(self, data: bytes) -> bytes: ...


MAX_LOG_READ_BYTES: Final[int] = 256 * 1024
MAX_LOG_OFFSET: Final[int] = 64 * 1024 * 1024
_LOG_SCRUB_MARGIN: Final[int] = 16_384
_MAX_LOG_SCRUB_MARGIN: Final[int] = 1_048_576
SESSION_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,80}\Z")


def fsync_dir(directory: pathlib.Path) -> None:
    """Best-effort durability barrier syncing a directory entry table."""
    fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        with contextlib.suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


def write_exclusive_file(
    path: pathlib.Path,
    data: bytes,
    *,
    mode: int = 0o600,
    sync: bool = False,
) -> None:
    """Create `path` exclusively (`O_NOFOLLOW`, initial `0600`), write `data`, and apply `mode`."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    owned_fd: int | None = fd
    try:
        os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "wb")
        owned_fd = None
        with handle:
            handle.write(data)
            handle.flush()
            if mode != 0o600:
                os.fchmod(handle.fileno(), mode)
            if sync:
                os.fsync(handle.fileno())
    except BaseException:
        if owned_fd is not None:
            with contextlib.suppress(OSError):
                os.close(owned_fd)
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        raise


def write_temp_file_0600(
    directory: pathlib.Path,
    prefix: str,
    data: bytes,
    *,
    sync: bool = True,
) -> pathlib.Path:
    """Write `data` to a fresh `0600` temp file under `directory` and return its path."""
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory / f".{prefix}.{secrets.token_hex(8)}.tmp"
    write_exclusive_file(tmp, data, mode=0o600, sync=sync)
    return tmp


def write_atomic_file_0600(path: pathlib.Path, data: bytes) -> None:
    """Atomically replace `path` with a durable `0600` file and fsync its parent directory."""
    tmp = write_temp_file_0600(path.parent, path.name, data, sync=True)
    try:
        tmp.replace(path)
        fsync_dir(path.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _read_existing_host_token(dir_fd: int) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open("host.token", flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR, errno.EISDIR}:
            raise ForbiddenError(
                "invalid_host_token", "host.token must be a regular file."
            ) from exc
        raise
    owned_fd: int | None = fd
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ForbiddenError(
                "invalid_host_token", "host.token must be an unlinked regular file."
            )
        if (st.st_mode & 0o077) != 0:
            raise ForbiddenError("invalid_host_token", "host.token permissions must be 0600.")
        fh = os.fdopen(fd, "rb")
        owned_fd = None
        with fh:
            raw = fh.read(4096)
    finally:
        if owned_fd is not None:
            with contextlib.suppress(OSError):
                os.close(owned_fd)
    try:
        existing = raw.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise ForbiddenError("invalid_host_token", "host.token is corrupt.") from exc
    if len(existing) < 32 or any(c.isspace() for c in existing):
        raise ForbiddenError("invalid_host_token", "host.token is malformed.")
    return existing


def _mint_host_token_atomic(dir_fd: int) -> str:
    fcntl.flock(dir_fd, fcntl.LOCK_EX)
    try:
        existing = _read_existing_host_token(dir_fd)
        if existing is not None:
            return existing
        token = secrets.token_hex(32)
        tmp_name = f".host.token.{secrets.token_hex(8)}.tmp"
        wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_name, wflags, 0o600, dir_fd=dir_fd)
        owned_fd: int | None = fd
        replaced = False
        try:
            os.fchmod(fd, 0o600)
            fh = os.fdopen(fd, "w", encoding="ascii")
            owned_fd = None
            with fh:
                fh.write(token + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, "host.token", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            with contextlib.suppress(OSError):
                os.fsync(dir_fd)
            replaced = True
            return token
        finally:
            if owned_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(owned_fd)
            if not replaced:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name, dir_fd=dir_fd)
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(dir_fd, fcntl.LOCK_UN)


def read_host_token(company_dir: pathlib.Path) -> str:
    """Strictly read existing `0600` `<company_dir>/host.token` without mutating disk."""
    dflags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(str(company_dir), dflags)
    except FileNotFoundError as exc:
        raise NotFoundError(
            "missing_company_dir", f"Company directory not found: {company_dir}"
        ) from exc
    except OSError as exc:
        raise ForbiddenError("invalid_company_dir", "Invalid company directory.") from exc
    try:
        existing = _read_existing_host_token(dir_fd)
        if existing is None:
            raise NotFoundError(
                "missing_host_token",
                f"host.token not found in {company_dir}; start sourdough-server first.",
            )
        return existing
    finally:
        with contextlib.suppress(OSError):
            os.close(dir_fd)


def ensure_host_token(company_dir: pathlib.Path) -> str:
    """Atomically read or mint `0600` `<company_dir>/host.token` refusing symlinks/leaks."""
    company_dir.mkdir(parents=True, exist_ok=True)
    dflags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(str(company_dir), dflags)
    except OSError as exc:
        raise ForbiddenError("invalid_company_dir", "Invalid company directory.") from exc
    try:
        existing = _read_existing_host_token(dir_fd)
        if existing is not None:
            return existing
        return _mint_host_token_atomic(dir_fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(dir_fd)


def _scrub_windowed_bytes(scrubber: _LogScrubber, pre_b: bytes, core_b: bytes, suf_b: bytes) -> str:
    if not core_b:
        return ""
    scrub_core = scrubber.scrub_bytes(core_b)
    if scrubber.scrub_bytes(pre_b + core_b + suf_b) == (
        scrubber.scrub_bytes(pre_b) + scrub_core + scrubber.scrub_bytes(suf_b)
    ):
        return scrub_core.decode("utf-8", errors="replace")
    # Secret crosses a byte or UTF-8 boundary: fail closed on the entire affected chunk.
    return "[REDACTED]"


def _open_logs_dir_fd(company_dir: pathlib.Path) -> int | None:
    dflags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        root_fd = os.open(str(company_dir), dflags)
    except OSError as exc:
        raise ForbiddenError("invalid_log_path", "Company directory inaccessible.") from exc
    try:
        try:
            return os.open("logs", dflags, dir_fd=root_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ForbiddenError(
                    "invalid_log_path", "Logs directory cannot be symlink."
                ) from exc
            raise
    finally:
        with contextlib.suppress(OSError):
            os.close(root_fd)


def _open_session_log_fd(company_dir: pathlib.Path, session_id: str) -> int | None:
    logs_fd = _open_logs_dir_fd(company_dir)
    if logs_fd is None:
        return None
    fflags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        try:
            return os.open(f"{session_id}.jsonl", fflags, dir_fd=logs_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR, errno.EISDIR}:
                raise ForbiddenError(
                    "invalid_log_path", "Session log must be regular file."
                ) from exc
            raise
    finally:
        with contextlib.suppress(OSError):
            os.close(logs_fd)


def read_session_log_file(
    company_dir: pathlib.Path,
    scrubber: _LogScrubber,
    *,
    session_id: str,
    offset: int,
    limit: int,
) -> SessionLogChunk:
    """Read a bounded, symlink/FIFO-safe, boundary-scrubbed chunk of one session log file."""
    if not SESSION_ID_RE.fullmatch(session_id):
        raise ValidationError("invalid_session_id", f"Invalid session_id: {session_id!r}")
    if (
        isinstance(offset, bool)
        or isinstance(limit, bool)
        or offset < 0
        or offset > MAX_LOG_OFFSET
        or limit < 1
        or limit > MAX_LOG_READ_BYTES
    ):
        raise ValidationError(
            "invalid_log_range",
            f"offset in 0..{MAX_LOG_OFFSET} and limit in 1..{MAX_LOG_READ_BYTES} required.",
        )
    fd = _open_session_log_fd(company_dir, session_id)
    if fd is None:
        return SessionLogChunk(
            session_id=session_id,
            offset=offset,
            next_offset=offset,
            truncated=False,
            content="",
        )
    owned_fd: int | None = fd
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ForbiddenError("invalid_log_path", "Session log must be a regular file.")
        size = st.st_size
        max_var = scrubber.max_variant_bytes()
        if max_var > _MAX_LOG_SCRUB_MARGIN:
            next_off = min(size, offset + limit)
            return SessionLogChunk(
                session_id=session_id,
                offset=offset,
                next_offset=next_off,
                truncated=next_off < size,
                content="[REDACTED]" if offset < size else "",
            )
        margin = max(_LOG_SCRUB_MARGIN, max_var + 4)
        win_start = max(0, offset - margin)
        fh = os.fdopen(fd, "rb")
        owned_fd = None
        with fh:
            fh.seek(win_start)
            raw_win = fh.read((offset - win_start) + limit + margin)
    finally:
        if owned_fd is not None:
            with contextlib.suppress(OSError):
                os.close(owned_fd)
    pre_len = max(0, offset - win_start)
    pre_b = raw_win[:pre_len]
    core_b = raw_win[pre_len : pre_len + limit]
    suf_b = raw_win[pre_len + limit :]
    next_off = offset + len(core_b)
    text = _scrub_windowed_bytes(scrubber, pre_b, core_b, suf_b)
    return SessionLogChunk(
        session_id=session_id,
        offset=offset,
        next_offset=next_off,
        truncated=next_off < size,
        content=text,
    )


__all__ = (
    "MAX_LOG_OFFSET",
    "MAX_LOG_READ_BYTES",
    "SESSION_ID_RE",
    "ensure_host_token",
    "fsync_dir",
    "read_host_token",
    "read_session_log_file",
    "write_atomic_file_0600",
    "write_exclusive_file",
    "write_temp_file_0600",
)
