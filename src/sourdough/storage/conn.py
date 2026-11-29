"""Low-level SQLite connection lifecycle, constants, and read transactions.

Isolated from ``storage/schema.py`` and ``storage/kernel.py`` so storage primitives form
a strict acyclic dependency chain: ``conn -> kernel -> schema -> db``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Literal

from ..errors import FatalSystemError

SCHEMA_VERSION = 1
RETIRED_SCHEMA_REVISION = -1
BUSY_TIMEOUT_MS = 5000
JOURNAL_SIZE_LIMIT_BYTES = 67_108_864
_SQLITE_LIFECYCLE_LOCK = RLock()


class StorageRefused(FatalSystemError):
    """The company store could not be opened or safely mutated."""


@dataclass(frozen=True)
class StoreRetirement:
    request_revision: str
    original_schema: int
    replacement_sha256: str = ""


class ManagedConnection(sqlite3.Connection):
    """Autocommit connection that closes open explicit transactions on context exit."""

    _allow_retired: bool = False
    _allow_initialize: bool = False
    _lifecycle_lock: RLock = _SQLITE_LIFECYCLE_LOCK

    def __exit__(self, exc_type, exc_val, exc_tb) -> Literal[False]:
        if self.in_transaction:
            if exc_type is None:
                self.execute("COMMIT")
            else:
                self.execute("ROLLBACK")
        return False

    def close(self) -> None:
        lock = getattr(self, "_lifecycle_lock", None)
        if lock is not None:
            with lock:
                super().close()
        else:
            super().close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def connect_sqlite(
    database: str | Path,
    *,
    uri: bool = False,
    timeout: float = BUSY_TIMEOUT_MS / 1000.0,
    autocommit: bool = True,
    factory: type[sqlite3.Connection] = ManagedConnection,
) -> sqlite3.Connection:
    """Open a SQLite connection while serializing open/close against libsqlite3 mutex races."""
    with _SQLITE_LIFECYCLE_LOCK:
        return sqlite3.connect(
            database,
            uri=uri,
            timeout=timeout,
            autocommit=autocommit,
            factory=factory,
        )


def has_table(connection: sqlite3.Connection, table: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def read_retirement(connection: sqlite3.Connection) -> StoreRetirement | None:
    if not has_table(connection, "company_store_retired"):
        return None
    row = connection.execute(
        """SELECT request_revision, original_schema, replacement_sha256
           FROM company_store_retired WHERE singleton = 1"""
    ).fetchone()
    if row is None:
        return None
    return StoreRetirement(str(row[0]), int(row[1]), str(row[2]))


@contextmanager
def read_tx(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a bounded read-only snapshot transaction and promptly release its WAL lock."""
    connection.execute("BEGIN DEFERRED")
    try:
        yield connection
    finally:
        if connection.in_transaction:
            connection.execute("ROLLBACK")


__all__ = [
    "BUSY_TIMEOUT_MS",
    "JOURNAL_SIZE_LIMIT_BYTES",
    "ManagedConnection",
    "RETIRED_SCHEMA_REVISION",
    "SCHEMA_VERSION",
    "StorageRefused",
    "StoreRetirement",
    "_SQLITE_LIFECYCLE_LOCK",
    "connect_sqlite",
    "has_table",
    "read_retirement",
    "read_tx",
]
