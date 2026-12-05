"""Dialect-safe SQLAlchemy Core helpers and shared storage row caps."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

MAX_STORAGE_ROWS = 5000


def insert_or_ignore(
    conn: Connection,
    table: sa.Table,
    values: Mapping[str, Any],
) -> bool:
    """Execute dialect-safe INSERT ... ON CONFLICT DO NOTHING; return True if inserted."""
    dialect = conn.dialect.name
    stmt: sa.Executable
    if dialect == "sqlite":
        stmt = sqlite_insert(table).values(**values).on_conflict_do_nothing()
    elif dialect == "postgresql":
        stmt = pg_insert(table).values(**values).on_conflict_do_nothing()
    else:
        stmt = sa.insert(table).values(**values)
    res = conn.execute(stmt)
    return bool(res.rowcount)
