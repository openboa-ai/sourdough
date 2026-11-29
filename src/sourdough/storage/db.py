"""Single-node SQLite connection factory, transaction guards, and WAL controls."""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from time import monotonic, sleep
from typing import Any, Literal

from ..contracts import WriterLeaseProtocol
from .conn import (
    BUSY_TIMEOUT_MS as BUSY_TIMEOUT_MS,
    JOURNAL_SIZE_LIMIT_BYTES as JOURNAL_SIZE_LIMIT_BYTES,
    RETIRED_SCHEMA_REVISION as RETIRED_SCHEMA_REVISION,
    SCHEMA_VERSION as SCHEMA_VERSION,
    ManagedConnection as ManagedConnection,
    StorageRefused as StorageRefused,
    StoreRetirement as StoreRetirement,
    _SQLITE_LIFECYCLE_LOCK as _SQLITE_LIFECYCLE_LOCK,
    connect_sqlite as connect_sqlite,
    has_table as _has_table,
    read_retirement as read_retirement,
    read_tx as read_tx,
)
from .schema import has_user_schema_objects, verify_v1_schema


def _verify_store_schema(connection: sqlite3.Connection, *, allow_empty: bool) -> None:
    if allow_empty and not has_user_schema_objects(connection):
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version != 0:
            raise StorageRefused(
                f"Empty company store has unexpected schema version: {version}"
            )
        return
    verify_v1_schema(connection)


def _check_writable_state(
    connection: sqlite3.Connection, *, allow_retired: bool
) -> None:
    if not allow_retired and read_retirement(connection) is not None:
        raise StorageRefused("Company store is retired and cannot accept writes")
    if _has_table(connection, "company"):
        row = connection.execute(
            "SELECT schema_revision FROM company WHERE singleton = 1"
        ).fetchone()
        if row is not None:
            revision = int(row[0])
            if not allow_retired and revision == RETIRED_SCHEMA_REVISION:
                raise StorageRefused(
                    "Company store is retired and cannot accept writes"
                )
            if revision != SCHEMA_VERSION and not (
                allow_retired and revision == RETIRED_SCHEMA_REVISION
            ):
                raise StorageRefused(
                    f"Unsupported company store schema revision: {revision}"
                )


def _set_journal_mode_with_retry(connection: sqlite3.Connection, mode: str) -> None:
    """Retry journal_mode transition across concurrent cold-start initialization."""
    deadline = monotonic() + (BUSY_TIMEOUT_MS / 1000.0)
    delay = 0.01
    target = mode.upper()
    while True:
        try:
            current = str(
                connection.execute("PRAGMA journal_mode").fetchone()[0]
            ).upper()
            if current != target:
                connection.execute(f"PRAGMA journal_mode = {target}")
            return
        except sqlite3.OperationalError as error:
            message = str(error).lower()
            if (
                "locked" not in message and "busy" not in message
            ) or monotonic() >= deadline:
                raise
            sleep(min(delay, max(0.0, deadline - monotonic())))
            delay = min(delay * 1.5, 0.1)


def open_writer(
    store: Path,
    *,
    create: bool = False,
    initialize: bool = False,
    lease: WriterLeaseProtocol | None = None,
    journal_mode: Literal["WAL", "DELETE", "PRESERVE"] = "WAL",
    allow_retired: bool = False,
    foreign_keys: bool = True,
    verify_on_open: bool = True,
) -> ManagedConnection:
    """Open the company SQLite store for serialized writing."""
    if lease is not None:
        lease.verify()
    mode = "rwc" if create else "rw"
    try:
        connection = connect_sqlite(
            f"{store.absolute().as_uri()}?mode={mode}",
            uri=True,
            timeout=BUSY_TIMEOUT_MS / 1000.0,
            autocommit=True,
            factory=ManagedConnection,
        )
    except sqlite3.OperationalError as error:
        raise StorageRefused("Company store could not be opened for writing") from error
    try:
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA trusted_schema = OFF")
        if verify_on_open:
            with read_tx(connection):
                _verify_store_schema(connection, allow_empty=initialize)
                _check_writable_state(connection, allow_retired=allow_retired)
        if journal_mode == "WAL":
            _set_journal_mode_with_retry(connection, "WAL")
            connection.execute(
                f"PRAGMA journal_size_limit = {JOURNAL_SIZE_LIMIT_BYTES}"
            )
        elif journal_mode == "DELETE":
            _set_journal_mode_with_retry(connection, "DELETE")
        elif journal_mode != "PRESERVE":
            raise StorageRefused(f"Unsupported journal mode: {journal_mode}")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute(f"PRAGMA foreign_keys = {'ON' if foreign_keys else 'OFF'}")
        connection.execute("PRAGMA recursive_triggers = ON")
        connection.execute("PRAGMA temp_store = MEMORY")
        connection._allow_retired = allow_retired
        connection._allow_initialize = initialize
    except BaseException:
        connection.close()
        raise
    return connection


def open_reader(store: Path) -> ManagedConnection:
    """Open the company SQLite store strictly read-only with query_only enforced."""
    if not store.exists():
        raise StorageRefused("Expected company store could not be opened")
    deadline = monotonic() + (BUSY_TIMEOUT_MS / 1000.0)
    delay = 0.01
    uri = f"{store.absolute().as_uri()}?mode=ro"
    while True:
        try:
            connection = connect_sqlite(
                uri,
                uri=True,
                timeout=BUSY_TIMEOUT_MS / 1000.0,
                autocommit=True,
                factory=ManagedConnection,
            )
        except sqlite3.OperationalError as error:
            message = str(error).lower()
            if (
                "locked" not in message
                and "busy" not in message
                and "unable to open" not in message
            ) or monotonic() >= deadline:
                raise StorageRefused(
                    "Expected company store could not be opened"
                ) from error
            sleep(min(delay, max(0.0, deadline - monotonic())))
            delay = min(delay * 1.5, 0.1)
            continue
        try:
            connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA trusted_schema = OFF")
            connection.execute("PRAGMA foreign_keys = ON")
            with read_tx(connection):
                _verify_store_schema(connection, allow_empty=False)
            return connection
        except sqlite3.OperationalError as error:
            connection.close()
            message = str(error).lower()
            if (
                "locked" not in message and "busy" not in message
            ) or monotonic() >= deadline:
                raise
            sleep(min(delay, max(0.0, deadline - monotonic())))
            delay = min(delay * 1.5, 0.1)
        except BaseException:
            connection.close()
            raise


@contextmanager
def write_tx(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run an atomic BEGIN IMMEDIATE write transaction."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        _verify_store_schema(
            connection,
            allow_empty=bool(getattr(connection, "_allow_initialize", False)),
        )
        _check_writable_state(
            connection,
            allow_retired=bool(getattr(connection, "_allow_retired", False)),
        )
        yield connection
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    else:
        if connection.in_transaction:
            connection.execute("COMMIT")


@contextmanager
def scoped_reader(
    store: Path, *, transactional: bool = True
) -> Iterator[ManagedConnection]:
    """Open a single short-lived read-only connection (and optional snapshot) for a local read phase.

    Callers must never hold a scoped_reader open across LLM, network, or subprocess I/O.
    """
    with closing(open_reader(store)) as db:
        if transactional:
            with read_tx(db):
                yield db
        else:
            yield db


@contextmanager
def write_uow(
    writer: WriterLeaseProtocol,
    *,
    tx_lock: Any = None,
    journal_mode: Literal["WAL", "DELETE", "PRESERVE"] = "WAL",
    allow_retired: bool = False,
    foreign_keys: bool = True,
) -> Iterator[ManagedConnection]:
    """Run an atomic serialized write unit-of-work bound to WriterLease without duplicate schema checks."""
    lock_cm = tx_lock if tx_lock is not None else nullcontext()
    with lock_cm:
        writer.verify()
        with (
            closing(
                open_writer(
                    writer.store,
                    lease=writer,
                    journal_mode=journal_mode,
                    allow_retired=allow_retired,
                    foreign_keys=foreign_keys,
                    verify_on_open=False,
                )
            ) as db,
            write_tx(db),
        ):
            yield db
            writer.verify()


def wal_checkpoint(
    connection: sqlite3.Connection,
    mode: Literal["PASSIVE", "TRUNCATE"] = "PASSIVE",
) -> tuple[int, int, int]:
    """Run an explicit WAL checkpoint and return (busy, log_frames, checkpointed)."""
    if mode not in ("PASSIVE", "TRUNCATE"):
        raise StorageRefused(f"Unsupported WAL checkpoint mode: {mode}")
    row = connection.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
    if row is None or len(row) != 3:
        raise StorageRefused("Unexpected WAL checkpoint response")
    return int(row[0]), int(row[1]), int(row[2])


def checkpoint_wal(
    writer: WriterLeaseProtocol,
    mode: Literal["PASSIVE", "TRUNCATE"] = "PASSIVE",
    *,
    tx_lock: Any = None,
) -> tuple[int, int, int]:
    """Run an explicit WAL checkpoint against a leased company store outside a write transaction."""
    lock_cm = tx_lock if tx_lock is not None else nullcontext()
    with lock_cm:
        writer.verify()
        with closing(
            open_writer(writer.store, lease=writer, verify_on_open=False)
        ) as db:
            return wal_checkpoint(db, mode)


def verify_no_wal_sidecars(store: Path) -> None:
    """Ensure neither -wal nor -shm sidecar files exist alongside a staged store."""
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{store}{suffix}")
        if os.path.lexists(sidecar):
            raise StorageRefused(f"Unexpected SQLite sidecar present: {sidecar.name}")
