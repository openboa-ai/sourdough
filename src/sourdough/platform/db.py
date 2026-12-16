"""Embedded SQLite 3.45+ WAL database runtime with exclusive `node.lock` and `BEGIN IMMEDIATE`."""

from __future__ import annotations

import contextlib
import fcntl
import os
import pathlib
import sqlite3
import threading
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ConflictError, InvariantError, ValidationError

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

SCHEMA_PATH: Final[pathlib.Path] = pathlib.Path(__file__).with_name("schema.sql")
SCHEMA_VERSION: Final[int] = 4
DEFAULT_MAX_ROWS: Final[int] = 500
MAX_QUERY_ROWS: Final[int] = 5_000
_BUSY_TIMEOUT_MS: Final[int] = 5000
DatabaseError = sqlite3.Error


class ReadSqlTx:
    """Bounded read-only SQL handle scoped to a consistent snapshot."""

    __slots__ = ("_conn",)

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Bind read-only wrapper to an open SQLite connection."""
        self._conn = conn

    def fetchone(self, sql: str, params: Sequence[object] = ()) -> dict[str, object] | None:
        """Execute a query and return the first row as a plain dict, or None."""
        with contextlib.closing(self._conn.execute(sql, params)) as cursor:
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    def fetch_int(self, sql: str, params: Sequence[object] = (), *, default: int = 0) -> int:
        """Execute a scalar query and return column 0 as an int (or `default` if None/no row)."""
        with contextlib.closing(self._conn.execute(sql, params)) as cursor:
            row = cursor.fetchone()
            if row is None or row[0] is None:
                return default
            val = row[0]
            if isinstance(val, bool) or not isinstance(val, int):
                raise InvariantError("non_int_scalar", f"Expected integer SQL scalar, got {val!r}.")
            return val

    def fetch_bounded(
        self,
        sql: str,
        params: Sequence[object] = (),
        *,
        limit: int = DEFAULT_MAX_ROWS,
    ) -> tuple[list[dict[str, object]], bool]:
        """Execute a query returning at most `limit` rows plus a `truncated` indicator."""
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not (1 <= limit <= MAX_QUERY_ROWS)
        ):
            raise ValidationError(
                "invalid_limit", f"Query limit must be int in 1..{MAX_QUERY_ROWS}."
            )
        with contextlib.closing(self._conn.execute(sql, params)) as cursor:
            raw_rows = cursor.fetchmany(limit + 1)
            return [dict(r) for r in raw_rows[:limit]], len(raw_rows) > limit


class SqlTx(ReadSqlTx):
    """Read-write SQL handle scoped to a serialized `BEGIN IMMEDIATE` transaction."""

    __slots__ = ()

    def execute(self, sql: str, params: Sequence[object] = ()) -> sqlite3.Cursor:
        """Execute one parameterized SQL statement."""
        return self._conn.execute(sql, params)

    def returning_one(self, sql: str, params: Sequence[object] = ()) -> dict[str, object] | None:
        """Execute one write statement with `RETURNING *` and return the row as a dict."""
        return self.fetchone(sql, params)


class CompanyDatabase:
    """Single-company SQLite 3.45+ WAL store with concurrent reader and `node.lock`."""

    def __init__(self, company_dir: pathlib.Path) -> None:
        """Open `<company_dir>/state.db`, acquire `node.lock`, and ensure schema readiness."""
        self._company_dir = company_dir.resolve()
        self._company_dir.mkdir(parents=True, exist_ok=True)
        self._lock_path = self._company_dir / "node.lock"
        self._db_path = self._company_dir / "state.db"
        self._write_lock = threading.RLock()
        self._read_lock = threading.RLock()
        self._local = threading.local()
        self._lock_fd: int | None = None
        self._conn: sqlite3.Connection | None = None
        self._read_conn: sqlite3.Connection | None = None
        self._tx_depth = 0
        self._read_depth = 0
        self._acquire_node_lock()
        try:
            self._conn = self._open_connection()
            self._apply_schema()
            self._read_conn = self._open_read_connection()
        except BaseException:
            self.close()
            raise

    @property
    def company_dir(self) -> pathlib.Path:
        """Return resolved root directory of the bound Sovereign Company."""
        return self._company_dir

    def _acquire_node_lock(self) -> None:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(self._lock_path), flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise ConflictError("node_locked", f"{self._company_dir} is already locked.") from exc
        self._lock_fd = fd

    def _configure_pragmas(self, conn: sqlite3.Connection) -> None:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS};")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA recursive_triggers = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = FULL;")
        mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
        if mode_row is None or str(mode_row[0]).lower() != "wal":
            raise InvariantError("sqlite_wal_required", "Failed to enable SQLite WAL mode.")

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), isolation_level=None, check_same_thread=False)
        try:
            self._configure_pragmas(conn)
        except BaseException:
            conn.close()
            raise
        return conn

    def _open_read_connection(self) -> sqlite3.Connection:
        uri = f"{self._db_path.as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS};")
            conn.execute("PRAGMA query_only = ON;")
        except BaseException:
            conn.close()
            raise
        return conn

    def _migrate_v1_to_v2(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(connectors);").fetchall()
            }
            if "rate_limit_policy_json" not in cols:
                conn.execute(
                    "ALTER TABLE connectors ADD COLUMN rate_limit_policy_json TEXT NOT NULL "
                    "DEFAULT '{}' CHECK (json_valid(rate_limit_policy_json));"
                )
            agent_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(agents);").fetchall()
            }
            if "allowed_connectors_json" not in agent_cols:
                conn.execute(
                    "ALTER TABLE agents ADD COLUMN allowed_connectors_json TEXT DEFAULT NULL "
                    "CHECK (allowed_connectors_json IS NULL OR "
                    "(json_valid(allowed_connectors_json) AND "
                    "json_type(allowed_connectors_json) = 'array'));"
                )
            conn.execute(
                "CREATE TABLE budget_windows_v2 ("
                "window_kind TEXT NOT NULL CHECK (window_kind IN ("
                "'company_daily', 'company_monthly', 'agent_daily', "
                "'connector_window', 'connector_agent_window')), "
                "scope_ref TEXT NOT NULL CHECK (length(trim(scope_ref)) > 0), "
                "window_key TEXT NOT NULL CHECK ("
                "(window_kind = 'company_monthly' "
                "AND window_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]') "
                "OR (window_kind IN ('company_daily', 'agent_daily') "
                "AND window_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]') "
                "OR (window_kind IN ('connector_window', 'connector_agent_window') "
                "AND window_key GLOB 'b[0-9]*' AND length(window_key) >= 2 "
                "AND substr(window_key, 2) NOT GLOB '*[^0-9]*')"
                "), "
                "spent_micros INTEGER NOT NULL DEFAULT 0 CHECK (spent_micros >= 0), "
                "financial_committed_micros INTEGER NOT NULL DEFAULT 0 "
                "CHECK (financial_committed_micros >= 0), "
                "call_count INTEGER NOT NULL DEFAULT 0 CHECK (call_count >= 0), "
                "updated_at TEXT NOT NULL CHECK (updated_at GLOB "
                "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T"
                "[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'), "
                "PRIMARY KEY (window_kind, scope_ref, window_key)"
                ") STRICT;"
            )
            conn.execute(
                "INSERT INTO budget_windows_v2 (window_kind, scope_ref, window_key, spent_micros, "
                "financial_committed_micros, call_count, updated_at) "
                "SELECT window_kind, scope_ref, window_key, spent_micros, "
                "financial_committed_micros, 0, updated_at FROM budget_windows;"
            )
            conn.execute("DROP TABLE budget_windows;")
            conn.execute("ALTER TABLE budget_windows_v2 RENAME TO budget_windows;")
            conn.execute("PRAGMA user_version = 2;")
            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    def _migrate_v2_to_v3(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            has_tasks = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks';"
                ).fetchone()
                is not None
            )
            if has_tasks:
                cols = {
                    str(r["name"]) for r in conn.execute("PRAGMA table_info(tasks);").fetchall()
                }
                if "claim_key" not in cols:
                    conn.execute(
                        "ALTER TABLE tasks ADD COLUMN claim_key TEXT DEFAULT NULL "
                        "CHECK (claim_key IS NULL OR "
                        "(length(trim(claim_key)) > 0 AND length(claim_key) <= 128));"
                    )
                if "owned_paths_json" not in cols:
                    conn.execute(
                        "ALTER TABLE tasks ADD COLUMN owned_paths_json TEXT NOT NULL DEFAULT '[]' "
                        "CHECK (json_valid(owned_paths_json) "
                        "AND json_type(owned_paths_json) = 'array');"
                    )
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_active_claim_key "
                    "ON tasks(claim_key) WHERE claim_key IS NOT NULL "
                    "AND status IN ('queued', 'running', 'waiting_children', 'blocked_proposal');"
                )
            conn.execute("PRAGMA user_version = 3;")
            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    @staticmethod
    def _backfill_legacy_review_verdicts(conn: sqlite3.Connection) -> None:
        conn.execute(
            "UPDATE findings "
            "SET evidence_json = json_set("
            "  findings.evidence_json, "
            "  '$.verdict_recorded_at', legacy.eff_ts, "
            "  '$.verdict_seq', legacy.seq"
            ") "
            "FROM ("
            "  SELECT f.finding_id, "
            "    CASE "
            "      WHEN json_extract(f.evidence_json, '$.outcome') = 'approved' "
            "        AND f.status != 'open' THEN f.created_at "
            "      ELSE f.updated_at "
            "    END AS eff_ts, "
            "    ROW_NUMBER() OVER ("
            "      PARTITION BY COALESCE(rt.parent_task_id, f.task_id, ''), "
            "        COALESCE(f.agent_id, '') "
            "      ORDER BY "
            "        CASE "
            "          WHEN json_extract(f.evidence_json, '$.outcome') = 'approved' "
            "            AND f.status != 'open' THEN f.created_at "
            "          ELSE f.updated_at "
            "        END ASC, "
            "        f.finding_id ASC"
            "    ) AS seq "
            "  FROM findings f "
            "  LEFT JOIN tasks rt ON rt.task_id = f.task_id "
            "  WHERE json_type(f.evidence_json) = 'object' "
            "    AND json_extract(f.evidence_json, '$.outcome') "
            "      IN ('approved', 'changes_requested') "
            "    AND json_extract(f.evidence_json, '$.verdict_seq') IS NULL"
            ") AS legacy "
            "WHERE findings.finding_id = legacy.finding_id;"
        )

    def _migrate_v3_to_v4(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            tables = {
                str(r["name"])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table';"
                ).fetchall()
            }
            if "findings" in tables:
                f_cols = {
                    str(r["name"]) for r in conn.execute("PRAGMA table_info(findings);").fetchall()
                }
                if "supersedes_finding_id" not in f_cols:
                    conn.execute(
                        "ALTER TABLE findings ADD COLUMN supersedes_finding_id TEXT "
                        "DEFAULT NULL REFERENCES findings(finding_id) "
                        "CHECK (supersedes_finding_id IS NULL OR "
                        "supersedes_finding_id != finding_id);"
                    )
                if "tasks" in tables:
                    self._backfill_legacy_review_verdicts(conn)
            if "proposals" in tables:
                p_cols = {
                    str(r["name"]) for r in conn.execute("PRAGMA table_info(proposals);").fetchall()
                }
                if "dedup_key" not in p_cols:
                    conn.execute(
                        "ALTER TABLE proposals ADD COLUMN dedup_key TEXT DEFAULT NULL "
                        "CHECK (dedup_key IS NULL OR (action_kind = 'decision' AND "
                        "length(trim(dedup_key)) > 0 AND length(dedup_key) <= 128));"
                    )
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_proposals_open_dedup "
                    "ON proposals(dedup_key) WHERE status = 'pending' AND dedup_key IS NOT NULL;"
                )
            if "budget_windows" in tables:
                conn.execute(
                    "CREATE TABLE budget_windows_v4 ("
                    "window_kind TEXT NOT NULL CHECK (window_kind IN ("
                    "'company_daily', 'company_monthly', 'agent_daily', 'review_daily', "
                    "'connector_window', 'connector_agent_window')), "
                    "scope_ref TEXT NOT NULL CHECK (length(trim(scope_ref)) > 0), "
                    "window_key TEXT NOT NULL CHECK ("
                    "(window_kind = 'company_monthly' "
                    "AND window_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]') "
                    "OR (window_kind IN ('company_daily', 'agent_daily', 'review_daily') "
                    "AND window_key GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]') "
                    "OR (window_kind IN ('connector_window', 'connector_agent_window') "
                    "AND window_key GLOB 'b[0-9]*' AND length(window_key) >= 2 "
                    "AND substr(window_key, 2) NOT GLOB '*[^0-9]*')"
                    "), "
                    "spent_micros INTEGER NOT NULL DEFAULT 0 CHECK (spent_micros >= 0), "
                    "financial_committed_micros INTEGER NOT NULL DEFAULT 0 "
                    "CHECK (financial_committed_micros >= 0), "
                    "call_count INTEGER NOT NULL DEFAULT 0 CHECK (call_count >= 0), "
                    "updated_at TEXT NOT NULL CHECK (updated_at GLOB "
                    "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T"
                    "[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'), "
                    "PRIMARY KEY (window_kind, scope_ref, window_key)"
                    ") STRICT;"
                )
                conn.execute(
                    "INSERT INTO budget_windows_v4 (window_kind, scope_ref, window_key, "
                    "spent_micros, financial_committed_micros, call_count, updated_at) "
                    "SELECT window_kind, scope_ref, window_key, spent_micros, "
                    "financial_committed_micros, call_count, updated_at FROM budget_windows;"
                )
                conn.execute("DROP TABLE budget_windows;")
                conn.execute("ALTER TABLE budget_windows_v4 RENAME TO budget_windows;")
            conn.execute("PRAGMA user_version = 4;")
            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    def _apply_schema(self) -> None:
        conn = self._require_conn()
        ddl = SCHEMA_PATH.read_text(encoding="utf-8")
        with self._write_lock:
            cur_version = ReadSqlTx(conn).fetch_int("PRAGMA user_version;")
            if cur_version < 0 or cur_version > SCHEMA_VERSION:
                raise InvariantError(
                    "schema_version_unsupported",
                    f"Database user_version={cur_version} outside 0..{SCHEMA_VERSION}.",
                )
            if cur_version == 1:
                self._migrate_v1_to_v2(conn)
                cur_version = 2
            if cur_version == 2:
                self._migrate_v2_to_v3(conn)
                cur_version = 3
            if cur_version == 3:
                self._migrate_v3_to_v4(conn)
                cur_version = 4
            conn.executescript(ddl)
            if cur_version < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA recursive_triggers = ON;")

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise InvariantError("db_closed", "CompanyDatabase has been closed.")
        return self._conn

    def _require_read_conn(self) -> sqlite3.Connection:
        if self._read_conn is None:
            raise InvariantError("db_closed", "CompanyDatabase has been closed.")
        return self._read_conn

    def _local_depth(self, attr: str) -> int:
        val = getattr(self._local, attr, 0)
        return val if isinstance(val, int) else 0

    @contextlib.contextmanager
    def write_tx(self) -> Iterator[SqlTx]:
        """Execute a serialized `BEGIN IMMEDIATE` transaction (supports nested savepoints)."""
        if self._local_depth("read_depth") > 0:
            raise InvariantError("write_in_read_tx", "Cannot open write_tx inside read_tx.")
        with self._write_lock:
            conn = self._require_conn()
            if self._tx_depth > 0:
                sp = f"sp_{self._tx_depth}"
                conn.execute(f"SAVEPOINT {sp};")
                self._tx_depth += 1
                self._local.write_depth = self._local_depth("write_depth") + 1
                try:
                    yield SqlTx(conn)
                    conn.execute(f"RELEASE SAVEPOINT {sp};")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute(f"ROLLBACK TO SAVEPOINT {sp};")
                        conn.execute(f"RELEASE SAVEPOINT {sp};")
                    raise
                finally:
                    self._tx_depth -= 1
                    self._local.write_depth = self._local_depth("write_depth") - 1
                return
            conn.execute("BEGIN IMMEDIATE;")
            self._tx_depth = 1
            self._local.write_depth = 1
            try:
                yield SqlTx(conn)
                conn.execute("COMMIT;")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._tx_depth = 0
                self._local.write_depth = 0

    @contextlib.contextmanager
    def _nested_read_in_write(self) -> Iterator[ReadSqlTx]:
        with self._write_lock:
            conn = self._require_conn()
            prev_depth = self._local_depth("read_depth")
            if prev_depth == 0:
                conn.execute("PRAGMA query_only = ON;")
            self._local.read_depth = prev_depth + 1
            try:
                yield ReadSqlTx(conn)
            finally:
                self._local.read_depth = prev_depth
                if prev_depth == 0:
                    conn.execute("PRAGMA query_only = OFF;")

    @contextlib.contextmanager
    def read_tx(self) -> Iterator[ReadSqlTx]:
        """Execute a consistent read-only WAL snapshot (concurrent with active writers)."""
        if self._local_depth("write_depth") > 0:
            with self._nested_read_in_write() as tx:
                yield tx
            return
        with self._read_lock:
            conn = self._require_read_conn()
            if self._read_depth > 0:
                self._read_depth += 1
                self._local.read_depth = self._local_depth("read_depth") + 1
                try:
                    yield ReadSqlTx(conn)
                finally:
                    self._read_depth -= 1
                    self._local.read_depth = self._local_depth("read_depth") - 1
                return
            conn.execute("BEGIN DEFERRED;")
            self._read_depth = 1
            self._local.read_depth = 1
            try:
                yield ReadSqlTx(conn)
            finally:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                finally:
                    self._read_depth = 0
                    self._local.read_depth = 0

    def close(self) -> None:
        """Close SQLite connections and release `node.lock` idempotently."""
        with self._write_lock, self._read_lock:
            rconn, self._read_conn = self._read_conn, None
            conn, self._conn = self._conn, None
            fd, self._lock_fd = self._lock_fd, None
            try:
                if rconn is not None:
                    rconn.close()
            finally:
                try:
                    if conn is not None:
                        conn.close()
                finally:
                    if fd is not None:
                        with contextlib.suppress(OSError):
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        with contextlib.suppress(OSError):
                            os.close(fd)
