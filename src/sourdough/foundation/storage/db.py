"""SQLite STRICT/WAL connection hygiene, short read snapshots, and BEGIN IMMEDIATE UoW."""

from __future__ import annotations

import sqlite3
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...errors import FatalSystemError

if TYPE_CHECKING:
    from .lease import WriterLease

DEFAULT_BUSY_TIMEOUT_MS = 5000
DEFAULT_JOURNAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024


def connect_sqlite(
    target: Path | str,
    *,
    uri: bool = False,
    timeout: float = 5.0,
) -> sqlite3.Connection:
    """Open a SQLite connection in explicit transaction mode (autocommit=True)."""
    conn = sqlite3.connect(
        str(target),
        uri=uri,
        timeout=timeout,
        autocommit=True,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    return conn


def _verify_pragma(conn: sqlite3.Connection, sql: str, expected: Any) -> None:
    row = conn.execute(sql).fetchone()
    if row is None or row[0] != expected:
        actual = None if row is None else row[0]
        raise FatalSystemError(
            f"SQLite PRAGMA verification failed for {sql!r}: expected {expected!r}, got {actual!r}"
        )


def configure_writer_connection(
    conn: sqlite3.Connection,
    *,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> None:
    """Apply mandatory single-writer durability PRAGMAs (busy_timeout before WAL)."""
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA foreign_keys = ON")
    _verify_pragma(conn, "PRAGMA foreign_keys", 1)
    conn.execute("PRAGMA trusted_schema = OFF")
    _verify_pragma(conn, "PRAGMA trusted_schema", 0)
    mode_row = conn.execute("PRAGMA journal_mode = WAL").fetchone()
    if mode_row is None or str(mode_row[0]).lower() != "wal":
        raise FatalSystemError(f"Failed to enable WAL journal_mode: {mode_row!r}")
    conn.execute("PRAGMA synchronous = FULL")
    _verify_pragma(conn, "PRAGMA synchronous", 2)
    conn.execute(f"PRAGMA journal_size_limit = {DEFAULT_JOURNAL_SIZE_LIMIT_BYTES}")
    if sys.platform == "darwin":
        conn.execute("PRAGMA fullfsync = ON")
        conn.execute("PRAGMA checkpoint_fullfsync = ON")


def configure_reader_connection(
    conn: sqlite3.Connection,
    *,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> None:
    """Apply strict read-only PRAGMAs for short non-blocking WAL readers."""
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA query_only = ON")
    _verify_pragma(conn, "PRAGMA query_only", 1)
    conn.execute("PRAGMA trusted_schema = OFF")
    _verify_pragma(conn, "PRAGMA trusted_schema", 0)
    conn.execute("PRAGMA foreign_keys = ON")


def open_writer(store: Path) -> sqlite3.Connection:
    conn = connect_sqlite(store.resolve(strict=False))
    try:
        configure_writer_connection(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def open_reader(store: Path) -> sqlite3.Connection:
    resolved = store.resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    conn = connect_sqlite(uri, uri=True)
    try:
        configure_reader_connection(conn)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def scoped_reader(store: Path) -> Iterator[sqlite3.Connection]:
    """Open a short read-only WAL snapshot and guarantee rollback/close on exit."""
    conn = open_reader(store)
    try:
        conn.execute("BEGIN DEFERRED")
        yield conn
    finally:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        finally:
            conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run one explicit BEGIN IMMEDIATE transaction on a writer connection."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT")


@contextmanager
def write_uow(
    writer: WriterLease,
    *,
    tx_lock: threading.RLock | None = None,
) -> Iterator[sqlite3.Connection]:
    """Verify the exclusive WriterLease and execute one serialized BEGIN IMMEDIATE UoW."""
    lock = tx_lock if tx_lock is not None else nullcontext()
    with lock:
        writer.verify()
        conn = open_writer(writer.store)
        try:
            with write_tx(conn):
                yield conn
        finally:
            conn.close()


def store_dir_from_connection(conn: sqlite3.Connection) -> Path | None:
    """Return the parent directory of the main SQLite database file, or None for in-memory DBs."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        name = str(row["name"] if isinstance(row, sqlite3.Row) else row[1])
        db_file = str(row["file"] if isinstance(row, sqlite3.Row) else row[2]).strip()
        if name == "main" and db_file and db_file != ":memory:":
            return Path(db_file).absolute().parent
    return None


def checkpoint_wal(store: Path, *, mode: str = "PASSIVE") -> tuple[int, int, int]:
    """Run a bounded WAL checkpoint (PASSIVE or TRUNCATE)."""
    if mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
        raise ValueError(f"Unsupported WAL checkpoint mode: {mode!r}")
    conn = open_writer(store)
    try:
        row = conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
        if row is None:
            return (0, 0, 0)
        return (int(row[0]), int(row[1]), int(row[2]))
    finally:
        conn.close()


__all__ = [
    "DEFAULT_BUSY_TIMEOUT_MS",
    "DEFAULT_JOURNAL_SIZE_LIMIT_BYTES",
    "checkpoint_wal",
    "configure_reader_connection",
    "configure_writer_connection",
    "connect_sqlite",
    "open_reader",
    "open_writer",
    "scoped_reader",
    "store_dir_from_connection",
    "write_tx",
    "write_uow",
]
