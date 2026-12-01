"""SQLite STRICT/WAL storage primitives, exclusive writer lease, schema installer, and ownership auditor."""

from __future__ import annotations

from .db import (
    DEFAULT_BUSY_TIMEOUT_MS,
    DEFAULT_JOURNAL_SIZE_LIMIT_BYTES,
    checkpoint_wal,
    configure_reader_connection,
    configure_writer_connection,
    connect_sqlite,
    open_reader,
    open_writer,
    scoped_reader,
    store_dir_from_connection,
    write_tx,
    write_uow,
)
from .lease import WriterLease, hold_company_writer, store_identity_key
from .ownership import CORE_TABLE_OWNERS, audit_table_write_ownership
from .schema import (
    CORE_SQL_PATH,
    CORE_TABLES,
    initialize_core_schema,
    initialize_store,
    install_domain_schema_pack,
    load_core_schema_sql,
    verify_all_tables_strict,
    verify_core_schema,
)

__all__ = [
    "CORE_SQL_PATH",
    "CORE_TABLES",
    "CORE_TABLE_OWNERS",
    "DEFAULT_BUSY_TIMEOUT_MS",
    "DEFAULT_JOURNAL_SIZE_LIMIT_BYTES",
    "WriterLease",
    "audit_table_write_ownership",
    "checkpoint_wal",
    "configure_reader_connection",
    "configure_writer_connection",
    "connect_sqlite",
    "hold_company_writer",
    "initialize_core_schema",
    "initialize_store",
    "install_domain_schema_pack",
    "load_core_schema_sql",
    "open_reader",
    "open_writer",
    "scoped_reader",
    "store_dir_from_connection",
    "store_identity_key",
    "verify_all_tables_strict",
    "verify_core_schema",
    "write_tx",
    "write_uow",
]
