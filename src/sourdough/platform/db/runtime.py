"""Single-writer SQLite 3.45+ WAL database manager, node.lock guard, migrations, and backup."""

from __future__ import annotations

import contextlib
import fcntl
import pathlib
import sqlite3
import threading
import urllib.parse
from collections.abc import Iterator, Mapping, Sequence
from typing import Final

from sourdough.foundation.errors import ConflictError, InvariantViolationError, ValidationError
from sourdough.foundation.types import CoverageResult

SqlParam = str | int | float | bytes | None
SqlRow = Mapping[str, SqlParam]

LATEST_SCHEMA_VERSION: Final[int] = 1
_MIGRATIONS_DIR: Final[pathlib.Path] = pathlib.Path(__file__).resolve().parent / "migrations"


class SqlWriteHandle:
    """Narrow typed handle passed inside `CompanyDatabase.write_tx()`."""

    __slots__ = ("_conn",)

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Bind write handle to the active `BEGIN IMMEDIATE` connection."""
        self._conn = conn

    def execute(
        self,
        sql: str,
        params: Sequence[SqlParam] | Mapping[str, SqlParam] = (),
    ) -> int:
        """Execute a DML statement and return `rowcount`."""
        cur = self._conn.execute(sql, params)
        return cur.rowcount

    def fetchone(
        self,
        sql: str,
        params: Sequence[SqlParam] | Mapping[str, SqlParam] = (),
    ) -> dict[str, SqlParam] | None:
        """Execute a query inside the write transaction and return one row mapping."""
        cur = self._conn.execute(sql, params)
        row = cur.fetchone()
        return _row_to_dict(row) if row is not None else None

    def fetch_bounded(
        self,
        sql: str,
        params: Sequence[SqlParam] | Mapping[str, SqlParam] = (),
        *,
        max_rows: int,
    ) -> CoverageResult[dict[str, SqlParam]]:
        """Execute a bounded query inside the write transaction with honest truncation coverage."""
        if max_rows < 1:
            raise ValidationError("invalid_max_rows", "max_rows must be >= 1.")
        cur = self._conn.execute(sql, params)
        rows = cur.fetchmany(max_rows + 1)
        has_more = len(rows) > max_rows
        items = tuple(_row_to_dict(r) for r in rows[:max_rows])
        return CoverageResult(items=items, has_more=has_more, coverage_complete=not has_more)

    @contextlib.contextmanager
    def read_snapshot(self) -> Iterator[SqlWriteHandle]:
        """Run reads inside the active write transaction snapshot (re-entrant no-op)."""
        yield self


class SqlReadHandle:
    """Read-only handle backed by SQLite `mode=ro` connection."""

    __slots__ = ("_conn",)

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Bind read handle to a `mode=ro` SQLite connection."""
        self._conn = conn

    @contextlib.contextmanager
    def read_snapshot(self) -> Iterator[SqlReadHandle]:
        """Pin all reads inside this block to one consistent SQLite WAL snapshot."""
        already_in_tx: bool = self._conn.in_transaction
        if already_in_tx:
            yield self
            return
        self._conn.execute("BEGIN DEFERRED;")
        try:
            yield self
        finally:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK;")

    def fetchone(
        self,
        sql: str,
        params: Sequence[SqlParam] | Mapping[str, SqlParam] = (),
    ) -> dict[str, SqlParam] | None:
        """Run a read-only query and return one row mapping."""
        cur = self._conn.execute(sql, params)
        row = cur.fetchone()
        return _row_to_dict(row) if row is not None else None

    def fetch_bounded(
        self,
        sql: str,
        params: Sequence[SqlParam] | Mapping[str, SqlParam] = (),
        *,
        max_rows: int,
    ) -> CoverageResult[dict[str, SqlParam]]:
        """Run a bounded read-only query with explicit row cap and honest truncation coverage."""
        if max_rows < 1:
            raise ValidationError("invalid_max_rows", "max_rows must be >= 1.")
        cur = self._conn.execute(sql, params)
        rows = cur.fetchmany(max_rows + 1)
        has_more = len(rows) > max_rows
        items = tuple(_row_to_dict(r) for r in rows[:max_rows])
        return CoverageResult(items=items, has_more=has_more, coverage_complete=not has_more)


def _row_to_dict(row: sqlite3.Row) -> dict[str, SqlParam]:
    out: dict[str, SqlParam] = {}
    columns: list[str] = list(row.keys())
    for key in columns:
        val = row[key]
        if val is None or isinstance(val, (str, int, float, bytes)):
            out[key] = val
        else:
            out[key] = str(val)
    return out


def _apply_mandatory_pragmas(conn: sqlite3.Connection, *, read_only: bool) -> None:
    """Enforce mandatory SQLite safety pragmas (platform/storage.md §2)."""
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    if not read_only:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute("PRAGMA wal_autocheckpoint = 1000;")
        conn.execute("PRAGMA recursive_triggers = ON;")


def _check_integrity(conn: sqlite3.Connection) -> None:
    row = conn.execute("PRAGMA quick_check;").fetchone()
    if row is None or str(row[0]).lower() != "ok":
        raise InvariantViolationError(
            "sqlite_integrity_failed",
            f"SQLite integrity check failed: {row[0] if row else 'no result'}",
            remediation="Restore state.db from a verified snapshot backup.",
        )


def _load_migrations() -> list[tuple[int, str]]:
    migrations: list[tuple[int, str]] = []
    for path in sorted(_MIGRATIONS_DIR.glob("*.sql")):
        prefix = path.stem.split("_", 1)[0]
        version = int(prefix)
        migrations.append((version, path.read_text(encoding="utf-8")))
    return migrations


class CompanyDatabase:
    """Exclusive single-writer SQLite WAL runtime for one mounted Sovereign Company."""

    def __init__(self, company_dir: pathlib.Path, *, auto_migrate: bool = True) -> None:
        """Acquire exclusive `node.lock`, open WAL connection, and apply migrations."""
        self.company_dir = company_dir
        self.company_dir.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.company_dir / "node.lock"
        self.db_path = self.company_dir / "state.db"

        self._lock_fd = self.lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(self._lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._lock_fd.close()
            raise ConflictError(
                "node_lock_held",
                f"Company directory '{company_dir}' is already mounted by another process.",
                remediation="Stop the existing sourdough-server process before mounting this node.",
            ) from exc

        self._write_mutex = threading.RLock()
        self._in_tx_depth = 0
        self._closed = False
        self._writer_open = False

        try:
            self._writer = sqlite3.connect(
                str(self.db_path),
                isolation_level=None,
                check_same_thread=False,
                timeout=5.0,
            )
            self._writer_open = True
            self._writer.row_factory = sqlite3.Row
            _apply_mandatory_pragmas(self._writer, read_only=False)
            if auto_migrate:
                self.migrate()
        except BaseException:
            self.close()
            raise

    @property
    def schema_version(self) -> int:
        """Return current `PRAGMA user_version`."""
        with self._write_mutex:
            row = self._writer.execute("PRAGMA user_version;").fetchone()
            return int(row[0]) if row is not None else 0

    def migrate(self) -> int:
        """Apply additive migrations inside `BEGIN IMMEDIATE` and return active version."""
        with self._write_mutex:
            current = self.schema_version
            for version, sql in _load_migrations():
                if version <= current:
                    continue
                self._writer.execute("BEGIN IMMEDIATE;")
                try:
                    self._execute_script_in_tx(sql)
                    self._writer.execute(f"PRAGMA user_version = {version};")
                    self._writer.execute("COMMIT;")
                except BaseException:
                    if self._writer.in_transaction:
                        self._writer.execute("ROLLBACK;")
                    raise
                current = version
            return current

    def _execute_script_in_tx(self, sql: str) -> None:
        """Execute multi-statement DDL inside an active `BEGIN IMMEDIATE` transaction."""
        statement_buf: list[str] = []
        in_trigger = False
        for raw_line in sql.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("--"):
                continue
            upper = stripped.upper()
            if upper.startswith("CREATE TRIGGER"):
                in_trigger = True
            statement_buf.append(raw_line)
            if in_trigger:
                if upper == "END;":
                    self._writer.execute("\n".join(statement_buf))
                    statement_buf.clear()
                    in_trigger = False
            elif stripped.endswith(";"):
                self._writer.execute("\n".join(statement_buf))
                statement_buf.clear()
        if statement_buf:
            self._writer.execute("\n".join(statement_buf))

    @contextlib.contextmanager
    def write_tx(self) -> Iterator[SqlWriteHandle]:
        """Execute serialized `BEGIN IMMEDIATE` write transaction (re-entrant via SAVEPOINT)."""
        if self._closed:
            raise InvariantViolationError("db_closed", "CompanyDatabase is already closed.")
        with self._write_mutex:
            is_outer = self._in_tx_depth == 0
            savepoint_name = f"sp_{self._in_tx_depth}"
            if is_outer:
                self._writer.execute("BEGIN IMMEDIATE;")
            else:
                self._writer.execute(f"SAVEPOINT {savepoint_name};")
            self._in_tx_depth += 1
            try:
                yield SqlWriteHandle(self._writer)
                if is_outer:
                    self._writer.execute("COMMIT;")
                else:
                    self._writer.execute(f"RELEASE SAVEPOINT {savepoint_name};")
            except BaseException:
                if is_outer:
                    if self._writer.in_transaction:
                        self._writer.execute("ROLLBACK;")
                else:
                    self._writer.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name};")
                    self._writer.execute(f"RELEASE SAVEPOINT {savepoint_name};")
                raise
            finally:
                self._in_tx_depth -= 1

    @contextlib.contextmanager
    def read_conn(self) -> Iterator[SqlReadHandle]:
        """Open a dedicated `mode=ro` connection for non-blocking concurrent reads."""
        if self._closed:
            raise InvariantViolationError("db_closed", "CompanyDatabase is already closed.")
        quoted = urllib.parse.quote(str(self.db_path.resolve()), safe="/")
        conn = sqlite3.connect(
            f"file:{quoted}?mode=ro",
            uri=True,
            isolation_level=None,
            check_same_thread=False,
            timeout=5.0,
        )
        conn.row_factory = sqlite3.Row
        try:
            _apply_mandatory_pragmas(conn, read_only=True)
            yield SqlReadHandle(conn)
        finally:
            conn.close()

    def check_readiness(self) -> tuple[bool, int]:
        """Verify WAL mode, `foreign_keys=ON`, `recursive_triggers=ON`, integrity, and schema."""
        with self._write_mutex:
            _check_integrity(self._writer)
            jm = self._writer.execute("PRAGMA journal_mode;").fetchone()
            fk = self._writer.execute("PRAGMA foreign_keys;").fetchone()
            rt = self._writer.execute("PRAGMA recursive_triggers;").fetchone()
            ver = self.schema_version
            ok = (
                jm is not None
                and str(jm[0]).lower() == "wal"
                and fk is not None
                and int(fk[0]) == 1
                and rt is not None
                and int(rt[0]) == 1
                and ver >= LATEST_SCHEMA_VERSION
            )
            return ok, ver

    def online_backup(self, destination_path: pathlib.Path) -> None:
        """Create a consistent SQLite Online Backup snapshot file (for `export?mode=snapshot`)."""
        with self._write_mutex:
            dest = sqlite3.connect(str(destination_path))
            try:
                self._writer.backup(dest)
            finally:
                dest.close()

    def close(self) -> None:
        """Close writer connection and release exclusive `node.lock` cleanly."""
        if self._closed:
            return
        self._closed = True
        with self._write_mutex:
            if self._writer_open:
                self._writer_open = False
                self._writer.close()
        try:
            fcntl.flock(self._lock_fd.fileno(), fcntl.LOCK_UN)
        finally:
            self._lock_fd.close()

    @staticmethod
    def verify_snapshot_integrity(snapshot_path: pathlib.Path) -> None:
        """Run `PRAGMA integrity_check` read-only on an untrusted imported SQLite snapshot."""
        if not snapshot_path.is_file():
            raise ConflictError(
                "invalid_snapshot_db",
                "Imported state.db snapshot file does not exist.",
                remediation="Re-export the snapshot from a healthy paused source node.",
            )
        quoted = urllib.parse.quote(str(snapshot_path.resolve()), safe="/")
        try:
            conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            raise ConflictError(
                "invalid_snapshot_db",
                "Imported state.db could not be opened as a SQLite database.",
                remediation="Re-export the snapshot from a healthy paused source node.",
            ) from exc
        try:
            row = conn.execute("PRAGMA integrity_check;").fetchone()
            if row is None or str(row[0]).lower() != "ok":
                raise ConflictError(
                    "invalid_snapshot_db",
                    "Imported state.db failed SQLite integrity_check.",
                    remediation="Re-export the snapshot from a healthy paused source node.",
                )
        except sqlite3.Error as exc:
            raise ConflictError(
                "invalid_snapshot_db",
                "Imported state.db failed SQLite integrity_check.",
                remediation="Re-export the snapshot from a healthy paused source node.",
            ) from exc
        finally:
            conn.close()
