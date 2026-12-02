"""Canonical clean-sheet v1 SQLite schema installer, verifier, and domain pack loader."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path

from ...errors import DomainRefused, FatalSystemError
from .db import open_writer, write_tx

CORE_SQL_PATH = Path(__file__).resolve().parent / "core.sql"
MEMORY_FTS_SQL_PATH = Path(__file__).resolve().parent / "memory_fts.sql"

CORE_TABLES: frozenset[str] = frozenset(
    {
        "principal",
        "role",
        "grant",
        "pause",
        "gateway_call",
        "inbox",
        "event",
        "timer",
        "subscription",
        "channel",
        "message",
        "approval",
        "artifact",
        "journal",
        "connector",
        "domain_plugin",
    }
)


@lru_cache(maxsize=1)
def load_core_schema_sql() -> str:
    return CORE_SQL_PATH.read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def load_memory_fts_schema_sql() -> str:
    return MEMORY_FTS_SQL_PATH.read_text(encoding="utf-8")


def initialize_core_schema(conn: sqlite3.Connection) -> None:
    """Install all 16 canonical STRICT Core OS tables into a fresh SQLite database."""
    existing = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    if existing:
        if not CORE_TABLES <= existing:
            missing = sorted(CORE_TABLES - existing)
            raise FatalSystemError(
                f"Existing store is missing required Core tables: {', '.join(missing)}"
            )
        verify_core_schema(conn)
        return
    conn.executescript(load_core_schema_sql())
    verify_core_schema(conn)


def install_domain_schema_pack(
    conn: sqlite3.Connection,
    *,
    domain_name: str,
    statements: Sequence[str],
) -> tuple[str, ...]:
    """Install domain-prefixed STRICT tables declared by a Domain.schema_pack()."""
    prefix = f"{domain_name.strip().lower()}_"
    if not prefix or prefix == "_":
        raise DomainRefused("Invalid domain_name for schema pack installation")
    before = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    for stmt in statements:
        if not isinstance(stmt, str) or not stmt.strip():
            continue
        conn.executescript(stmt)
    after = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    created = sorted(after - before)
    for table in created:
        if not table.startswith(prefix):
            raise FatalSystemError(
                f"Domain '{domain_name}' created non-prefixed table '{table}'"
            )
    verify_all_tables_strict(conn)
    return tuple(created)


def verify_all_tables_strict(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        """SELECT name, strict
           FROM pragma_table_list
           WHERE schema = 'main' AND type = 'table' AND name NOT LIKE 'sqlite_%'"""
    ).fetchall()
    non_strict = [str(r[0]) for r in rows if int(r[1]) != 1]
    if non_strict:
        raise FatalSystemError(
            f"Non-STRICT SQLite tables detected: {', '.join(sorted(non_strict))}"
        )


@lru_cache(maxsize=1)
def _expected_core_table_columns() -> dict[str, tuple[str, ...]]:
    ref = sqlite3.connect(":memory:")
    try:
        ref.executescript(load_core_schema_sql())
        return {
            table: tuple(
                str(r[1])
                for r in ref.execute(f'PRAGMA table_info("{table}")').fetchall()
            )
            for table in sorted(CORE_TABLES)
        }
    finally:
        ref.close()


def verify_core_schema(conn: sqlite3.Connection) -> None:
    """Verify all 16 Core tables exist, are STRICT, match canonical columns, and pass FK checks."""
    rows = conn.execute(
        """SELECT name, strict
           FROM pragma_table_list
           WHERE schema = 'main' AND type = 'table' AND name NOT LIKE 'sqlite_%'"""
    ).fetchall()
    present = {str(r[0]): int(r[1]) for r in rows}
    missing = sorted(CORE_TABLES - set(present))
    if missing:
        raise FatalSystemError(f"Missing canonical Core tables: {', '.join(missing)}")
    verify_all_tables_strict(conn)
    for table, expected in _expected_core_table_columns().items():
        actual = tuple(
            str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        )
        if actual != expected:
            raise FatalSystemError(
                f"Incompatible Core schema for table '{table}': "
                f"expected columns {list(expected)}, found {list(actual)}"
            )
    fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_violations:
        raise FatalSystemError(f"SQLite foreign_key_check failed: {fk_violations[:3]}")


def initialize_store(store: Path) -> None:
    """Create parent directory and initialize a fresh canonical v1 company.sqlite store."""
    store.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = open_writer(store)
    try:
        with write_tx(conn):
            pass
        initialize_core_schema(conn)
    finally:
        conn.close()


__all__ = [
    "CORE_SQL_PATH",
    "CORE_TABLES",
    "MEMORY_FTS_SQL_PATH",
    "initialize_core_schema",
    "initialize_store",
    "install_domain_schema_pack",
    "load_core_schema_sql",
    "load_memory_fts_schema_sql",
    "verify_all_tables_strict",
    "verify_core_schema",
]
