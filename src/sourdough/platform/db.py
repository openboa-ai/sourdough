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
    from collections.abc import Iterator, Sequence

SCHEMA_VERSION: Final[int] = 2
_SCHEMA_PATH: Final[pathlib.Path] = pathlib.Path(__file__).with_name("schema.sql")
_V1_REBUILD_TABLES: Final[tuple[str, ...]] = (
    "workspaces",
    "agents",
    "work",
    "runs",
    "proposals",
    "budget_windows",
)
SqlParam = str | int | float | bytes | None


def _split_sql_statements(sql: str) -> list[str]:
    stmts: list[str] = []
    buf: list[str] = []
    for line in sql.splitlines(keepends=True):
        if not buf and (not line.strip() or line.lstrip().startswith("--")):
            continue
        buf.append(line)
        joined = "".join(buf)
        if sqlite3.complete_statement(joined):
            if joined.strip():
                stmts.append(joined)
            buf.clear()
    if buf and "".join(buf).strip():
        stmts.append("".join(buf))
    return stmts


def _copy_v1_tables_to_v2(conn: sqlite3.Connection, company_dir: pathlib.Path) -> None:
    company_ws_root = str((company_dir / "company").resolve())
    conn.execute(
        """
        INSERT INTO workspaces
          (workspace_id, slug, kind, root_path, default_branch, enabled, created_at, updated_at)
        SELECT
          workspace_id,
          slug,
          CASE WHEN kind = 'attached_git' THEN 'git' ELSE kind END,
          CASE WHEN kind = 'company' AND root_path LIKE '%company.git' THEN ? ELSE root_path END,
          default_branch, enabled, created_at, updated_at
        FROM _v1_workspaces
        """,
        (company_ws_root,),
    )
    conn.execute(
        """
        INSERT INTO agents
          (agent_id, slug, name, mandate, harness, harness_options_json, model,
           allowed_connectors_json, daily_budget_micros, max_concurrent_runs,
           status, created_at, updated_at)
        SELECT
          agent_id, slug, name, mandate, harness, harness_options_json, model,
          allowed_connectors_json, daily_budget_micros, max_concurrent_runs,
          status, created_at, updated_at
        FROM _v1_agents
        """
    )
    v1_work_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(_v1_work)").fetchall()}
    hs_id = "harness_session_id" if "harness_session_id" in v1_work_cols else "NULL"
    hs_har = "harness_session_harness" if "harness_session_harness" in v1_work_cols else "NULL"
    hs_agt = "harness_session_agent_id" if "harness_session_agent_id" in v1_work_cols else "NULL"
    hs_seq = "harness_session_update_seq" if "harness_session_update_seq" in v1_work_cols else "0"
    conn.execute(
        f"""
        INSERT INTO work
          (work_id, parent_work_id, root_work_id, agent_id, trigger_id, workspace_id,
           title, instructions, origin, trust_level, status, partition_key, priority,
           available_at, lease_until, claim_key, depends_on_json, wait_connector_id,
           wait_correlation_key, wait_since_at, updates_json, latest_update_seq,
           failure_retries, max_tree_cost_micros, harness_session_id,
           harness_session_harness, harness_session_agent_id, harness_session_update_seq,
           created_at, updated_at, completed_at)
        SELECT
          work_id, parent_work_id, root_work_id, agent_id, trigger_id, workspace_id,
          title, instructions, origin, trust_level, status, partition_key, priority,
          available_at, lease_until, claim_key, depends_on_json, wait_connector_id,
          wait_correlation_key, wait_since_at, updates_json, latest_update_seq,
          failure_retries, max_tree_cost_micros, {hs_id}, {hs_har}, {hs_agt}, {hs_seq},
          created_at, updated_at, completed_at
        FROM _v1_work
        """
    )
    conn.execute(
        """
        INSERT INTO runs
          (run_id, work_id, agent_id, harness, model, status, sandbox_id, trace_id,
           started_at, finished_at, input_tokens, cached_input_tokens, output_tokens,
           cost_micros, cost_basis, exit_code, log_path, summary)
        SELECT
          run_id, work_id, agent_id, harness, model, status, sandbox_id, trace_id,
          started_at, finished_at, input_tokens, cached_input_tokens, output_tokens,
          cost_micros, cost_basis, exit_code, log_path, summary
        FROM _v1_runs
        """
    )
    conn.execute(
        """
        INSERT INTO proposals
          (proposal_id, work_id, run_id, agent_id, external_action_id, dedup_key,
           stop_kind, action_kind, title, summary, payload_sha256, payload_json,
           status, resolution_note, fulfillment_status, created_at, resolved_at)
        SELECT
          proposal_id, work_id, run_id, agent_id, external_action_id, dedup_key,
          stop_kind, action_kind, title, summary, payload_sha256, payload_json,
          status, resolution_note, fulfillment_status, created_at, resolved_at
        FROM _v1_proposals
        WHERE action_kind IN ('external_action', 'decision')
        """
    )
    conn.execute(
        """
        INSERT INTO budget_windows
          (window_kind, scope_ref, window_key, spent_micros,
           financial_committed_micros, call_count, updated_at)
        SELECT
          window_kind, scope_ref, window_key, spent_micros,
          financial_committed_micros, call_count, updated_at
        FROM _v1_budget_windows
        WHERE window_kind IN (
          'company_daily', 'company_monthly', 'agent_daily', 'connector_window'
        )
        """
    )


def _migrate_v1_to_v2(conn: sqlite3.Connection, company_dir: pathlib.Path, sql: str) -> None:
    stmts = _split_sql_statements(sql)
    table_stmts = [s for s in stmts if s.lstrip().upper().startswith("CREATE TABLE")]
    other_stmts = [s for s in stmts if not s.lstrip().upper().startswith("CREATE TABLE")]
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("PRAGMA legacy_alter_table = ON")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DROP TABLE IF EXISTS changesets")
            conn.execute("DROP TABLE IF EXISTS findings")
            for tbl in _V1_REBUILD_TABLES:
                conn.execute(f"ALTER TABLE {tbl} RENAME TO _v1_{tbl}")
            for stmt in table_stmts:
                conn.execute(stmt)
            _copy_v1_tables_to_v2(conn, company_dir)
            for tbl in reversed(_V1_REBUILD_TABLES):
                conn.execute(f"DROP TABLE _v1_{tbl}")
            for stmt in other_stmts:
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.execute("PRAGMA legacy_alter_table = OFF")
        conn.execute("PRAGMA foreign_keys = ON")
    fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_errors:
        raise InvariantError("migration_fk_violation", f"v1->v2 FK violations: {fk_errors[:5]}")
    (company_dir / "company").mkdir(parents=True, exist_ok=True)


class WriteTransaction:
    """Thin parameterized SQL execution context bound to an active `BEGIN IMMEDIATE` transaction."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Bind to an open SQLite writer connection inside `BEGIN IMMEDIATE`."""
        self._conn = conn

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
        """Acquire exclusive `node.lock`, open WAL connections, and initialize `schema.sql`."""
        self._company_dir = company_dir.resolve()
        self._company_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = self._company_dir / "state.db"
        self._lock_path = self._company_dir / "node.lock"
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
        self._writer = sqlite3.connect(
            str(self._db_path),
            isolation_level=None,
            check_same_thread=False,
        )
        self._writer.row_factory = sqlite3.Row
        _apply_pragmas(self._writer, read_only=False)
        self._init_schema()

        self._reader = sqlite3.connect(
            f"file:{self._db_path}?mode=ro",
            uri=True,
            isolation_level=None,
            check_same_thread=False,
        )
        self._reader.row_factory = sqlite3.Row
        _apply_pragmas(self._reader, read_only=True)
        self._closed = False

    def _init_schema(self) -> None:
        raw_ver = self._writer.execute("PRAGMA user_version").fetchone()
        version = int(raw_ver[0]) if raw_ver is not None else 0
        if version > SCHEMA_VERSION:
            raise InvariantError(
                "schema_version_too_new",
                f"Database user_version={version} is newer than supported {SCHEMA_VERSION}.",
            )
        sql = _SCHEMA_PATH.read_text(encoding="utf-8")
        if version == 1:
            _migrate_v1_to_v2(self._writer, self._company_dir, sql)
        else:
            self._writer.executescript(sql)
            if version == 0:
                self._writer.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        _apply_pragmas(self._writer, read_only=False)

    @property
    def db_path(self) -> pathlib.Path:
        """Return path to `state.db`."""
        return self._db_path

    @property
    def schema_version(self) -> int:
        """Return current SQLite `PRAGMA user_version`."""
        with self._read_lock:
            row = self._reader.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row is not None else 0

    @contextlib.contextmanager
    def write_tx(self) -> Iterator[WriteTransaction]:
        """Serialize a mutating `BEGIN IMMEDIATE` transaction (never hold across external I/O)."""
        if self._closed:
            raise InvariantError("db_closed", "CompanyDatabase is closed.")
        with self._write_lock:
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

    @contextlib.contextmanager
    def read(self) -> Iterator[ReadSnapshot]:
        """Open a concurrent read-only WAL query handle."""
        if self._closed:
            raise InvariantError("db_closed", "CompanyDatabase is closed.")
        with self._read_lock:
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
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(sqlite3.Error):
            self._reader.close()
        with contextlib.suppress(sqlite3.Error):
            self._writer.close()
        with contextlib.suppress(OSError):
            fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            self._lock_fh.close()
