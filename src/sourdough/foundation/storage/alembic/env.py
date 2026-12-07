"""Alembic migration environment targeting Core Company OS 20-table metadata."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context

from sourdough.foundation.storage.schema import CORE_METADATA

config = context.config
target_metadata = CORE_METADATA


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def _sqlite_disable_fk(connection: sa.Connection) -> bool:
    if connection.dialect.name != "sqlite":
        return False
    if connection.in_transaction():
        connection.commit()
    row = connection.exec_driver_sql("PRAGMA foreign_keys").fetchone()
    if not (row and row[0]):
        return False
    connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
    return True


def _sqlite_restore_fk(connection: sa.Connection, *, succeeded: bool) -> None:
    if connection.in_transaction():
        if succeeded:
            connection.commit()
        else:
            connection.rollback()
    connection.exec_driver_sql("PRAGMA foreign_keys = ON")


def _run_online_with_connection(connection: sa.Connection) -> None:
    is_sqlite = connection.dialect.name == "sqlite"
    fk_was_on = _sqlite_disable_fk(connection)
    succeeded = False
    try:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
        if is_sqlite:
            if connection.in_transaction():
                connection.commit()
            violations = connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(f"SQLite foreign_key_check failed after migration: {violations}")
        succeeded = True
    finally:
        if fk_was_on:
            _sqlite_restore_fk(connection, succeeded=succeeded)


def run_migrations_online() -> None:
    existing = config.attributes.get("connection")
    if existing is not None:
        _run_online_with_connection(existing)
        return

    url = config.get_main_option("sqlalchemy.url")
    if not url:
        raise RuntimeError("Alembic sqlalchemy.url is required for online migrations.")
    connectable = sa.create_engine(url, poolclass=sa.pool.NullPool)
    try:
        with connectable.connect() as connection:
            _run_online_with_connection(connection)
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
