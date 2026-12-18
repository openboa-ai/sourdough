"""Single-writer SQLite 3.45+ WAL database handle (`node.lock` + read-only WAL connection)."""

from __future__ import annotations

import contextlib
import fcntl
import pathlib
import sqlite3
import threading
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ConflictError, InvariantError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

SCHEMA_VERSION: Final[int] = 6
_SCHEMA_PATH: Final[pathlib.Path] = pathlib.Path(__file__).with_name("schema.sql")
SqlParam = str | int | float | bytes | None


class WriteTransaction:
    """Thin parameterized SQL execution context bound to an active `BEGIN IMMEDIATE` transaction."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Bind to an open SQLite writer connection inside `BEGIN IMMEDIATE`."""
        self._conn = conn
        self._after_commit: list[Callable[[], object]] = []

    def after_commit(self, callback: Callable[[], object]) -> None:
        """Schedule a fast in-memory hook to run immediately after `COMMIT` under `_write_lock`."""
        self._after_commit.append(callback)

    def drain_after_commit(self) -> tuple[Callable[[], object], ...]:
        """Return and clear registered post-commit hooks in FIFO order."""
        hooks = tuple(self._after_commit)
        self._after_commit.clear()
        return hooks

    def execute(self, sql: str, params: Sequence[SqlParam] = ()) -> sqlite3.Cursor:
        """Execute one parameterized mutating or query SQL statement."""
        try:
            return self._conn.execute(sql, tuple(params))
        except sqlite3.IntegrityError as exc:
            raise ConflictError("db_integrity_conflict", str(exc)) from exc

    def fetchone(self, sql: str, params: Sequence[SqlParam] = ()) -> sqlite3.Row | None:
        """Fetch one row inside the active write transaction."""
        row = self._conn.execute(sql, tuple(params)).fetchone()
        return row if isinstance(row, sqlite3.Row) else None

    def fetchall(self, sql: str, params: Sequence[SqlParam] = ()) -> list[sqlite3.Row]:
        """Fetch all matching rows inside the active write transaction."""
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [r for r in rows if isinstance(r, sqlite3.Row)]


class ReadSnapshot:
    """Read-only SQLite WAL snapshot handle for concurrent non-blocking queries."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Bind to the read-only WAL SQLite connection."""
        self._conn = conn

    def fetchone(self, sql: str, params: Sequence[SqlParam] = ()) -> sqlite3.Row | None:
        """Fetch one row from the WAL snapshot."""
        row = self._conn.execute(sql, tuple(params)).fetchone()
        return row if isinstance(row, sqlite3.Row) else None

    def fetchall(self, sql: str, params: Sequence[SqlParam] = ()) -> list[sqlite3.Row]:
        """Fetch all matching rows from the WAL snapshot."""
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [r for r in rows if isinstance(r, sqlite3.Row)]


def _apply_pragmas(conn: sqlite3.Connection, *, read_only: bool) -> None:
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA recursive_triggers = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if read_only:
        conn.execute("PRAGMA query_only = ON")
    else:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")


class CompanyDatabase:
    """Exclusive single-node SQLite 3.45+ WAL store (`node.lock` + `state.db`)."""

    def __init__(self, company_dir: pathlib.Path) -> None:
        """Acquire exclusive `node.lock`, verify schema version, and open WAL connections."""
        resolved_dir = company_dir.resolve()
        resolved_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = resolved_dir / "state.db"
        self._lock_path = resolved_dir / "node.lock"
        self._lock_fh = self._lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._lock_fh.close()
            raise ConflictError(
                "node_lock_held",
                f"Another sourdough-server already holds {self._lock_path}.",
            ) from exc

        self._write_lock = threading.RLock()
        self._read_lock = threading.RLock()
        self._closed = False
        self._writer: sqlite3.Connection | None = None
        self._reader: sqlite3.Connection | None = None
        try:
            writer = sqlite3.connect(
                str(self._db_path),
                isolation_level=None,
                check_same_thread=False,
            )
            writer.row_factory = sqlite3.Row
            self._writer = writer
            self._init_schema(writer)

            reader = sqlite3.connect(
                f"file:{self._db_path}?mode=ro",
                uri=True,
                isolation_level=None,
                check_same_thread=False,
            )
            reader.row_factory = sqlite3.Row
            self._reader = reader
            _apply_pragmas(reader, read_only=True)
        except BaseException:
            self.close()
            raise

    def _init_schema(self, writer: sqlite3.Connection) -> None:
        raw_ver = writer.execute("PRAGMA user_version").fetchone()
        version = int(raw_ver[0]) if raw_ver is not None else 0
        if version not in {0, SCHEMA_VERSION}:
            raise InvariantError(
                "schema_version_mismatch",
                f"Database user_version={version} does not match expected {SCHEMA_VERSION}.",
            )
        if version == 0:
            existing_tbl = writer.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone()
            if existing_tbl is not None:
                raise InvariantError(
                    "schema_version_mismatch",
                    "Unversioned non-empty database cannot be opened without a matching schema.",
                )
        _apply_pragmas(writer, read_only=False)
        writer.executescript(_SCHEMA_PATH.read_text(encoding="utf-8"))
        if version == 0:
            writer.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        _apply_pragmas(writer, read_only=False)

    @property
    def db_path(self) -> pathlib.Path:
        """Return path to `state.db`."""
        return self._db_path

    @property
    def schema_version(self) -> int:
        """Return current SQLite `PRAGMA user_version`."""
        with self._read_lock:
            if self._closed or self._reader is None:
                raise InvariantError("db_closed", "CompanyDatabase is closed.")
            row = self._reader.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row is not None else 0

    @contextlib.contextmanager
    def write_tx(self) -> Iterator[WriteTransaction]:
        """Serialize a mutating `BEGIN IMMEDIATE` transaction (never hold across external I/O)."""
        with self._write_lock:
            if self._closed or self._writer is None:
                raise InvariantError("db_closed", "CompanyDatabase is closed.")
            self._writer.execute("BEGIN IMMEDIATE")
            tx = WriteTransaction(self._writer)
            try:
                yield tx
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    self._writer.execute("ROLLBACK")
                raise
            else:
                self._writer.execute("COMMIT")
                for hook in tx.drain_after_commit():
                    hook()

    @contextlib.contextmanager
    def serialized_read(self) -> Iterator[ReadSnapshot]:
        """Read latest committed state strictly serialized with `write_tx()` commits and hooks."""
        with self._write_lock:
            if self._closed or self._writer is None:
                raise InvariantError("db_closed", "CompanyDatabase is closed.")
            if self._writer.in_transaction:
                raise InvariantError(
                    "nested_serialized_read",
                    "serialized_read() cannot be nested inside an active write_tx().",
                )
            yield ReadSnapshot(self._writer)

    @contextlib.contextmanager
    def read(self) -> Iterator[ReadSnapshot]:
        """Open a concurrent read-only WAL query handle."""
        with self._read_lock:
            if self._closed or self._reader is None:
                raise InvariantError("db_closed", "CompanyDatabase is closed.")
            yield ReadSnapshot(self._reader)

    def fetchone(self, sql: str, params: Sequence[SqlParam] = ()) -> sqlite3.Row | None:
        """Convenience single-row WAL read."""
        with self.read() as snap:
            return snap.fetchone(sql, params)

    def fetchall(self, sql: str, params: Sequence[SqlParam] = ()) -> list[sqlite3.Row]:
        """Convenience multi-row WAL read."""
        with self.read() as snap:
            return snap.fetchall(sql, params)

    def close(self) -> None:
        """Close SQLite connections and release exclusive `node.lock`."""
        with self._write_lock, self._read_lock:
            if self._closed:
                return
            self._closed = True
            if self._reader is not None:
                with contextlib.suppress(sqlite3.Error):
                    self._reader.close()
                self._reader = None
            if self._writer is not None:
                with contextlib.suppress(sqlite3.Error):
                    self._writer.close()
                self._writer = None
            with contextlib.suppress(OSError):
                fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                self._lock_fh.close()
