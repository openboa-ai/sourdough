"""Single-writer exclusive OS flock lease pinned to store directory identity."""

from __future__ import annotations

import fcntl
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

from ...errors import LeaseLost

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


def _canonical_store_path(store: Path) -> Path:
    """Normalize store path and resolve parent directory symlinks without following a symlinked store file."""
    normalized = Path(os.path.normpath(str(store.absolute())))
    parent = Path(os.path.realpath(normalized.parent))
    return parent / normalized.name


def store_identity_key(store: Path) -> tuple[int, int]:
    """Return canonical (st_dev, st_ino) for a store file (rejecting symlinks and hardlinks)."""
    resolved = _canonical_store_path(store)
    info = os.lstat(resolved)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise LeaseLost(f"Company store must be a regular non-symlink file: {resolved}")
    if info.st_nlink != 1:
        raise LeaseLost(
            f"Company store cannot be hard-linked (st_nlink={info.st_nlink})"
        )
    return (int(info.st_dev), int(info.st_ino))


def _ensure_private_dir(directory: Path) -> Path:
    resolved = Path(os.path.normpath(str(directory.absolute())))
    resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(resolved)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise LeaseLost(f"Lease directory must be a non-symlink directory: {resolved}")
    os.chmod(resolved, 0o700)
    return Path(os.path.realpath(resolved))


class WriterLease:
    """Exclusive non-blocking flock writer lease protecting one company SQLite store."""

    def __init__(
        self,
        store: Path,
        company_id: str,
        *,
        lease_directory: Path | None = None,
    ) -> None:
        self.store = _canonical_store_path(store)
        self.company_id = company_id
        self._lease_directory = lease_directory
        self._fd: int | None = None
        self._lock_path: Path | None = None
        self._store_key: tuple[int, int] | None = None

    @property
    def store_key(self) -> tuple[int, int]:
        if self._store_key is None:
            self._store_key = store_identity_key(self.store)
        return self._store_key

    def acquire(self) -> WriterLease:
        if self._fd is not None:
            return self
        parent = _ensure_private_dir(self.store.parent)
        if self._lease_directory is not None:
            lock_dir = _ensure_private_dir(self._lease_directory)
            digest = sha256(str(self.store).encode("utf-8")).hexdigest()[:16]
            lock_path = lock_dir / f"{digest}.lock"
        else:
            lock_path = parent / "company.lock"
        flags = os.O_CREAT | os.O_RDWR | _O_NOFOLLOW | _O_CLOEXEC
        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise LeaseLost(
                f"Cannot open company writer lock '{lock_path}': {exc}"
            ) from exc
        try:
            os.set_inheritable(fd, False)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise LeaseLost(f"Invalid company writer lock file '{lock_path}'")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise LeaseLost(
                f"Company writer lock is already held: {lock_path}"
            ) from exc
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        self._lock_path = lock_path
        if self.store.exists():
            self._store_key = store_identity_key(self.store)
        return self

    def verify(self) -> None:
        if self._fd is None or self._lock_path is None:
            raise LeaseLost("WriterLease is not held")
        try:
            fd_stat = os.fstat(self._fd)
            path_stat = os.lstat(self._lock_path)
        except OSError as exc:
            raise LeaseLost(f"WriterLease verification failed: {exc}") from exc
        if (fd_stat.st_dev, fd_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
            raise LeaseLost(
                "WriterLease lock file was replaced underneath active writer"
            )
        if self.store.exists():
            current = store_identity_key(self.store)
            if self._store_key is None:
                self._store_key = current
            elif current != self._store_key:
                raise LeaseLost("Company store inode changed underneath active writer")

    def verify_for(self, store: Path, company_id: str) -> None:
        if _canonical_store_path(store) != self.store or company_id != self.company_id:
            raise LeaseLost("WriterLease does not match target store or company_id")
        self.verify()

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


@contextmanager
def hold_company_writer(
    store: Path,
    company_id: str,
    *,
    lease_directory: Path | None = None,
    expected_store_key: tuple[int, int] | None = None,
) -> Iterator[WriterLease]:
    """Acquire and hold the exclusive WriterLease for a company store."""
    lease = WriterLease(store, company_id, lease_directory=lease_directory).acquire()
    try:
        if expected_store_key is not None and lease.store.exists():
            if lease.store_key != expected_store_key:
                raise LeaseLost(
                    "Company store identity does not match expected store_key"
                )
        yield lease
    finally:
        lease.release()


__all__ = ["WriterLease", "hold_company_writer", "store_identity_key"]
