"""Store identity, schema revision, and writability helpers at L1 storage layer.

Decouples ``writer_lease.py`` and low-level storage modules from ``company.py`` while
preserving identical ``FoundingRefused`` error semantics.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from ..errors import FatalSystemError
from .conn import (
    RETIRED_SCHEMA_REVISION,
    SCHEMA_VERSION,
    StorageRefused,
    StoreRetirement,
    read_retirement,
)
from .db import scoped_reader


class FoundingRefused(FatalSystemError):
    """The founding, reopen, or store-identity check could not be admitted."""


def read_retired_store(connection: sqlite3.Connection) -> StoreRetirement | None:
    try:
        return read_retirement(connection)
    except StorageRefused as error:
        raise FoundingRefused(str(error)) from error


def require_writable_company(connection: sqlite3.Connection) -> None:
    """Refuse writes if the company store has been retired."""
    if read_retired_store(connection) is not None:
        raise FoundingRefused("The original company store is retired")


def read_company_version(connection: sqlite3.Connection) -> tuple[str, int]:
    """Return ``(company_id, schema_revision)`` after verifying v1 compatibility."""
    row = connection.execute(
        "SELECT id, schema_revision FROM company WHERE singleton = 1"
    ).fetchone()
    if row is None:
        raise FoundingRefused("Unsupported company store schema")
    company_id = str(row[0])
    schema = int(row[1])
    if schema == RETIRED_SCHEMA_REVISION:
        retirement = read_retired_store(connection)
        if retirement is None:
            raise FoundingRefused("Company store retirement receipt is missing")
        schema = retirement.original_schema
    if schema != SCHEMA_VERSION:
        raise FoundingRefused("Unsupported company store schema")
    return company_id, schema


def read_company_identity(connection: sqlite3.Connection) -> str:
    """Return the singleton company ID for an open store connection."""
    return read_company_version(connection)[0]


def verify_company_store_writable(store: Path, expected_company_id: str) -> str:
    """Verify in one read-only snapshot that the store matches ``expected_company_id`` and is writable."""
    try:
        with scoped_reader(store) as connection:
            company_id = read_company_identity(connection)
            if company_id != expected_company_id:
                raise FoundingRefused("Company identity mismatch")
            require_writable_company(connection)
            return company_id
    except (sqlite3.OperationalError, StorageRefused) as error:
        raise FoundingRefused(str(error)) from error


__all__ = [
    "FoundingRefused",
    "read_company_identity",
    "read_company_version",
    "read_retired_store",
    "require_writable_company",
    "verify_company_store_writable",
]
