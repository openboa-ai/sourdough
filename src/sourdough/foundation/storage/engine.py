"""SqlStateStore and SqlUnitOfWork wiring SQLite WAL / PostgreSQL + Alembic + WriterLease."""

from __future__ import annotations

import pathlib
from types import TracebackType
from typing import Any, Protocol

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.pool import StaticPool

from sourdough.foundation.errors import StorageError
from sourdough.foundation.storage.migrations import upgrade_to_head
from sourdough.foundation.storage.stores_approvals import SqlApprovalStore
from sourdough.foundation.storage.stores_artifacts import SqlArtifactStore
from sourdough.foundation.storage.stores_collab import SqlCollabStore
from sourdough.foundation.storage.stores_connectors import SqlConnectorStore
from sourdough.foundation.storage.stores_ledger import SqlLedgerStore
from sourdough.foundation.storage.stores_org import (
    SqlAgentStore,
    SqlAuditStore,
    SqlBoardStateStore,
    SqlPolicyStore,
)
from sourdough.foundation.storage.stores_scheduler import SqlSchedulerStore
from sourdough.foundation.storage.stores_signals import SqlSignalStore
from sourdough.foundation.storage.writer_lease import WriterLease


class _DbapiCursor(Protocol):
    def execute(self, sql: str) -> object: ...
    def close(self) -> object: ...


class _DbapiConnection(Protocol):
    def cursor(self) -> _DbapiCursor: ...


def _apply_sqlite_pragmas(dbapi_conn: _DbapiConnection, *, read_only: bool) -> None:
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA busy_timeout = 5000")
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA trusted_schema = OFF")
        if read_only:
            cursor.execute("PRAGMA query_only = ON")
        else:
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.execute("PRAGMA synchronous = FULL")
    finally:
        cursor.close()


class SqlUnitOfWork:
    """Explicit write (BEGIN IMMEDIATE) or read-only UnitOfWork composing all 7 Stores."""

    def __init__(self, engine: Engine, *, read_only: bool) -> None:
        self._engine = engine
        self._read_only = read_only
        self._conn: Connection | None = None
        self._tx_active = False
        self._committed = False
        self.agents: SqlAgentStore
        self.policies: SqlPolicyStore
        self.scheduler: SqlSchedulerStore
        self.collab: SqlCollabStore
        self.connectors: SqlConnectorStore
        self.audit: SqlAuditStore
        self.ledger: SqlLedgerStore
        self.board: SqlBoardStateStore
        self.artifacts: SqlArtifactStore
        self.approvals: SqlApprovalStore
        self.signals: SqlSignalStore

    def __enter__(self) -> SqlUnitOfWork:
        try:
            conn = self._engine.connect()
        except SQLAlchemyError as exc:
            raise StorageError(f"Storage connection failed: {exc}") from exc
        try:
            if self._engine.dialect.name == "sqlite":
                conn.exec_driver_sql("BEGIN DEFERRED" if self._read_only else "BEGIN IMMEDIATE")
                self._tx_active = True
            elif self._read_only:
                conn.exec_driver_sql("BEGIN TRANSACTION READ ONLY")
                self._tx_active = True
            else:
                conn.begin()
                self._tx_active = True
        except BaseException:
            conn.close()
            raise
        self._conn = conn
        self._committed = False
        self.agents = SqlAgentStore(conn)
        self.policies = SqlPolicyStore(conn)
        self.scheduler = SqlSchedulerStore(conn)
        self.collab = SqlCollabStore(conn)
        self.connectors = SqlConnectorStore(conn)
        self.audit = SqlAuditStore(conn)
        self.ledger = SqlLedgerStore(conn)
        self.board = SqlBoardStateStore(conn)
        self.artifacts = SqlArtifactStore(conn)
        self.approvals = SqlApprovalStore(conn)
        self.signals = SqlSignalStore(conn)
        return self

    def commit(self) -> None:
        if self._conn is None or self._read_only or not self._tx_active:
            return
        if self._engine.dialect.name == "sqlite":
            self._conn.exec_driver_sql("COMMIT")
        else:
            self._conn.commit()
        self._tx_active = False
        self._committed = True

    def rollback(self) -> None:
        if self._conn is None or not self._tx_active:
            return
        if self._engine.dialect.name == "sqlite":
            self._conn.exec_driver_sql("ROLLBACK")
        else:
            self._conn.rollback()
        self._tx_active = False

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._conn is None:
            return
        try:
            if exc_type is not None or not self._committed:
                self.rollback()
        finally:
            self._conn.close()
            self._conn = None


class SqlStateStore:
    """Port 3 SQLAlchemy 2.0 Core + Alembic StateStore (SQLite WAL default | PostgreSQL)."""

    backend_name = "sqlalchemy"

    def __init__(
        self,
        database_url: str,
        *,
        lock_path: pathlib.Path | None = None,
        run_migrations: bool = True,
    ) -> None:
        self._url = database_url
        self._is_sqlite = database_url.startswith("sqlite:")
        self._is_memory = ":memory:" in database_url
        self._lease: WriterLease | None = None

        if self._is_sqlite and not self._is_memory and lock_path is not None:
            self._lease = WriterLease(lock_path)
            self._lease.acquire()

        self._write_engine = self._build_engine(database_url, read_only=False)
        self._read_engine = self._build_read_engine(database_url)
        if run_migrations:
            with self._write_engine.connect() as conn:
                upgrade_to_head(database_url, connection=conn)
                if conn.in_transaction():
                    conn.commit()

    def _build_engine(self, url: str, *, read_only: bool) -> Engine:
        kwargs: dict[str, Any] = {"future": True}
        if self._is_sqlite:
            kwargs["isolation_level"] = None
            if self._is_memory:
                kwargs["poolclass"] = StaticPool
                kwargs["connect_args"] = {"check_same_thread": False}
        engine = sa.create_engine(url, **kwargs)

        @sa.event.listens_for(engine, "handle_error")
        def _translate_db_error(ctx: sa.ExceptionContext) -> BaseException | None:
            sa_exc = ctx.sqlalchemy_exception
            if isinstance(sa_exc, IntegrityError):
                return None
            return StorageError(f"Storage operation failed: {sa_exc}")

        if self._is_sqlite:

            @sa.event.listens_for(engine, "connect")
            def _on_connect(dbapi_conn: _DbapiConnection, _rec: object) -> None:
                _apply_sqlite_pragmas(dbapi_conn, read_only=read_only)

        return engine

    def _build_read_engine(self, url: str) -> Engine:
        if self._is_sqlite and self._is_memory:
            return self._write_engine
        if self._is_sqlite and url.startswith("sqlite:///"):
            file_path = url.removeprefix("sqlite:///")
            ro_url = f"sqlite:///file:{file_path}?mode=ro&uri=true"
            return self._build_engine(ro_url, read_only=True)
        return self._build_engine(url, read_only=True)

    @classmethod
    def from_data_dir(cls, data_dir: pathlib.Path) -> SqlStateStore:
        """Open a single-writer SQLite StateStore strictly inside SOURDOUGH_DATA_DIR."""
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        db_path = data_dir / "company.sqlite"
        lock_path = data_dir / "run" / "writer.lock"
        return cls(f"sqlite:///{db_path}", lock_path=lock_path)

    def begin_write(self) -> SqlUnitOfWork:
        return SqlUnitOfWork(self._write_engine, read_only=False)

    def begin_read(self) -> SqlUnitOfWork:
        return SqlUnitOfWork(self._read_engine, read_only=True)

    def checkpoint_wal(self) -> tuple[int, int, int] | None:
        """Run non-blocking SQLite `PRAGMA wal_checkpoint(PASSIVE)` to bound WAL size."""
        if not self._is_sqlite or self._is_memory:
            return None
        with self._write_engine.connect() as conn:
            row = conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        if row is None:
            return None
        return (int(row[0]), int(row[1]), int(row[2]))

    def close(self) -> None:
        if self._read_engine is not self._write_engine:
            self._read_engine.dispose()
        self._write_engine.dispose()
        if self._lease is not None:
            self._lease.release()
