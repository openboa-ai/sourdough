"""Single-writer SQLite 3.45+ WAL database handle (`node.lock` + read-only WAL connection)."""

from __future__ import annotations

import contextlib
import fcntl
import pathlib
import sqlite3
import subprocess
import threading
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ConflictError, InvariantError
from sourdough.platform.host_files import write_relpath_nofollow

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

SCHEMA_VERSION: Final[int] = 4
_SCHEMA_PATH: Final[pathlib.Path] = pathlib.Path(__file__).with_name("schema.sql")
SqlParam = str | int | float | bytes | None


def _split_sql_statements(sql: str) -> list[str]:
    stmts: list[str] = []
    buf: list[str] = []
    for line in sql.splitlines(keepends=True):
        if not buf and (not line.strip() or line.lstrip().startswith("--")):
            continue
        buf.append(line)
        if sqlite3.complete_statement(joined := "".join(buf)):
            if joined.strip():
                stmts.append(joined)
            buf.clear()
    return [*stmts, "".join(buf)] if buf and "".join(buf).strip() else stmts


def _extract_legacy_company_git(company_dir: pathlib.Path) -> None:
    charter_dir, ws_dir = company_dir / "charter", company_dir / "company"
    charter_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    ws_dir.mkdir(parents=True, exist_ok=True)
    if not (legacy_git := company_dir / "company.git").is_dir() or legacy_git.is_symlink():
        return
    git_cmd = ["git", "--git-dir", str(legacy_git)]
    listed = subprocess.run(
        [*git_cmd, "ls-tree", "-r", "-z", "HEAD"], capture_output=True, check=False, timeout=15
    )
    if listed.returncode != 0:
        return
    charter_map = {
        "company.md": "COMPANY.md",
        "memory/company/founder-decisions.md": "founder-decisions.md",
        "memory/founder-decisions.md": "founder-decisions.md",
    }
    for entry in listed.stdout.split(b"\x00"):
        if b"\t" not in entry:
            continue
        meta, raw_rel = entry.split(b"\t", 1)
        if (git_mode := meta.split(b" ", 1)[0]) not in {b"100644", b"100755"}:
            continue
        rel = raw_rel.decode("utf-8")
        dst_root, dst_rel = (
            (charter_dir, m) if (m := charter_map.get(rel.lower())) is not None else (ws_dir, rel)
        )
        if (dst_root / dst_rel).exists():
            continue
        blob = subprocess.run(
            [*git_cmd, "cat-file", "blob", f"HEAD:{rel}"],
            capture_output=True,
            check=True,
            timeout=15,
        )
        fm = 0o600 if dst_root == charter_dir else (0o755 if git_mode == b"100755" else 0o644)
        write_relpath_nofollow(dst_root, dst_rel, blob.stdout, mode=fm)


def _copy_shared_cols(conn: sqlite3.Connection, tbl: str, src_prefix: str, where: str = "") -> None:
    new_cols = [str(r[1]) for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
    old_cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({src_prefix}{tbl})").fetchall()}
    cols = ", ".join(c for c in new_cols if c in old_cols)
    conn.execute(f"INSERT INTO {tbl} ({cols}) SELECT {cols} FROM {src_prefix}{tbl} {where}")


def _copy_work_to_current(conn: sqlite3.Connection) -> None:
    new_cols = [str(r[1]) for r in conn.execute("PRAGMA table_info(work)").fetchall()]
    old_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(_old_work)").fetchall()}
    shared = [c for c in new_cols if c in old_cols]
    cols_sql = ", ".join(shared)
    select_exprs = [
        "CASE status WHEN 'open' THEN 'queued' WHEN 'no_op' THEN 'done' ELSE status END"
        if c == "status"
        else (
            "CASE WHEN status = 'no_op' AND completed_at IS NULL "
            "THEN updated_at ELSE completed_at END"
            if c == "completed_at"
            else c
        )
        for c in shared
    ]
    conn.execute(f"INSERT INTO work ({cols_sql}) SELECT {', '.join(select_exprs)} FROM _old_work")


def _copy_v1_tables_to_current(conn: sqlite3.Connection, company_dir: pathlib.Path) -> None:
    conn.execute(
        "INSERT INTO workspaces (workspace_id, slug, kind, root_path, default_branch, enabled, "
        "created_at, updated_at) SELECT workspace_id, slug, "
        "CASE WHEN kind = 'attached_git' THEN 'git' ELSE kind END, "
        "CASE WHEN kind = 'company' AND root_path LIKE '%company.git' THEN ? ELSE root_path END, "
        "default_branch, enabled, created_at, updated_at FROM _old_workspaces",
        (str((company_dir / "company").resolve()),),
    )
    where_map = {
        "proposals": "WHERE action_kind IN ('external_action', 'decision')",
        "budget_windows": "WHERE window_kind IN ('company_daily','company_monthly','agent_daily')",
    }
    _copy_shared_cols(conn, "agents", "_old_")
    _copy_work_to_current(conn)
    for tbl in ("runs", "proposals", "connectors", "budget_windows"):
        _copy_shared_cols(conn, tbl, "_old_", where_map.get(tbl, ""))
    conn.execute(
        "UPDATE work SET status = 'cancelled', lease_until = NULL, completed_at = updated_at "
        "WHERE work_id IN (SELECT work_id FROM _old_work WHERE mode = 'audit') "
        "AND status IN ('queued', 'running', 'waiting', 'blocked')"
    )
    conn.execute(
        "UPDATE work SET status = 'queued', lease_until = NULL WHERE status = 'blocked' "
        "AND (work_id IN (SELECT work_id FROM _old_proposals WHERE action_kind = 'gated_changeset' "
        "AND status = 'pending' AND work_id IS NOT NULL) OR work_id IN (SELECT parent_work_id "
        "FROM _old_work WHERE mode = 'audit' AND status IN ('open','queued','running','waiting',"
        "'blocked') AND parent_work_id IS NOT NULL)) AND work_id NOT IN "
        "(SELECT work_id FROM proposals WHERE status = 'pending' AND work_id IS NOT NULL)"
    )


def _assert_migration_fks_ok(conn: sqlite3.Connection, from_version: int) -> None:
    if fk_errors := conn.execute("PRAGMA foreign_key_check").fetchall():
        raise InvariantError(
            "migration_fk_violation",
            f"v{from_version}->v{SCHEMA_VERSION} FK: {fk_errors[:5]}",
        )


def _migrate_to_current(
    conn: sqlite3.Connection, company_dir: pathlib.Path, sql: str, *, from_version: int
) -> None:
    stmts = _split_sql_statements(sql)
    table_stmts = [s for s in stmts if s.lstrip().upper().startswith("CREATE TABLE")]
    other_stmts = [s for s in stmts if not s.lstrip().upper().startswith("CREATE TABLE")]
    if from_version == 1:
        rebuild: tuple[str, ...] = (
            "workspaces",
            "agents",
            "work",
            "runs",
            "proposals",
            "connectors",
            "budget_windows",
        )
        _extract_legacy_company_git(company_dir)
    elif from_version == 2:
        rebuild = ("connectors", "budget_windows", "work")
    else:
        rebuild = ("work",)
    for pragma in ("foreign_keys = OFF", "legacy_alter_table = ON"):
        conn.execute(f"PRAGMA {pragma}")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            pre_ops = (
                ("DROP TABLE IF EXISTS changesets", "DROP TABLE IF EXISTS findings")
                if from_version == 1
                else ()
            )
            for q in (
                *pre_ops,
                *(f"ALTER TABLE {t} RENAME TO _old_{t}" for t in rebuild),
                *table_stmts,
            ):
                conn.execute(q)
            if from_version == 1:
                _copy_v1_tables_to_current(conn, company_dir)
            elif from_version == 2:
                _copy_shared_cols(conn, "connectors", "_old_")
                _copy_shared_cols(
                    conn,
                    "budget_windows",
                    "_old_",
                    "WHERE window_kind IN ('company_daily','company_monthly','agent_daily')",
                )
                _copy_work_to_current(conn)
            else:
                _copy_work_to_current(conn)
            for q in (
                *(f"DROP TABLE _old_{t}" for t in reversed(rebuild)),
                *other_stmts,
            ):
                conn.execute(q)
            _assert_migration_fks_ok(conn, from_version)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        for pragma in ("legacy_alter_table = OFF", "foreign_keys = ON"):
            conn.execute(f"PRAGMA {pragma}")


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
        if version in {1, 2, 3}:
            _migrate_to_current(self._writer, self._company_dir, sql, from_version=version)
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
