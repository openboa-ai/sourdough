"""Exclusive single-writer POSIX flock lease at <SOURDOUGH_DATA_DIR>/run/writer.lock."""

from __future__ import annotations

import fcntl
import os
import pathlib

from sourdough.foundation.errors import DomainRefused


class WriterLease:
    """Acquires a non-blocking exclusive flock ensuring single-writer SQLite safety."""

    def __init__(self, lock_path: pathlib.Path) -> None:
        self._path = lock_path
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise DomainRefused(
                f"WriterLease already held by another Control Plane process at '{self._path}'.",
                hint="Stop the active instance or use a disjoint SOURDOUGH_DATA_DIR.",
            ) from None
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.fsync(fd)
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None

    @property
    def held(self) -> bool:
        return self._fd is not None
