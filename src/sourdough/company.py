"""Own the company's first persisted transition and its reopen check."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .desk_layout import ensure_private_desk
from .runtime.kernel.items import seed_founding_work_item
from .storage.company_identity import (
    FoundingRefused as FoundingRefused,
    read_company_identity as _identity,
    read_company_version as _company_version,
    read_retired_store as _retired_store,  # noqa: F401
    require_writable_company as _require_writable_store,  # noqa: F401
)
from .storage.db import (
    RETIRED_SCHEMA_REVISION,
    SCHEMA_VERSION,
    StorageRefused,
    open_writer,
    scoped_reader,
    write_tx,
)
from .storage.kernel import append_audit_event
from .storage.schema import apply_core_v1, has_user_schema_objects


SCHEMA_REVISION = SCHEMA_VERSION
_RETIRED_SCHEMA_REVISION = RETIRED_SCHEMA_REVISION


@dataclass(frozen=True)
class FoundingTerms:
    setup_identity: str
    charter_revision: str
    founder_scope: str
    execution_profile: str

    def __post_init__(self) -> None:
        if any(
            not isinstance(value, str) or not value.strip()
            for value in (
                self.setup_identity,
                self.charter_revision,
                self.founder_scope,
                self.execution_profile,
            )
        ):
            raise FoundingRefused("Founding terms must be nonempty strings")


@dataclass(frozen=True)
class FoundingReceipt:
    company_id: str
    founder_id: str
    grant_id: str
    due_work_id: str


@dataclass(frozen=True)
class OpenCompany:
    company_id: str
    due_work_ids: tuple[str, ...]


def found(store: Path, terms: FoundingTerms) -> FoundingReceipt:
    """Explicit setup may initialize a store. SQLite serializes setup and replay."""
    try:
        connection = open_writer(store, create=True, initialize=True)
    except StorageRefused as error:
        if "retired" in str(error).lower():
            raise FoundingRefused("The original company store is retired") from error
        raise FoundingRefused(str(error)) from error
    try:
        with closing(connection), write_tx(connection):
            if has_user_schema_objects(connection):
                _identity(connection)
                return _replay(connection, terms)

            apply_core_v1(connection)
            receipt = FoundingReceipt(*(uuid4().hex for _ in range(4)))
            connection.execute(
                "INSERT INTO company VALUES (1, ?, ?, ?)",
                (receipt.company_id, SCHEMA_REVISION, terms.charter_revision),
            )
            connection.execute(
                "INSERT INTO agent VALUES (?, ?, ?)",
                (receipt.founder_id, receipt.company_id, terms.execution_profile),
            )
            ensure_private_desk(
                connection,
                receipt.company_id,
                receipt.founder_id,
                terms.execution_profile,
            )
            connection.execute(
                "INSERT INTO standing_grant VALUES (?, ?, ?)",
                (receipt.grant_id, receipt.founder_id, terms.founder_scope),
            )
            seed_founding_work_item(
                connection,
                company_id=receipt.company_id,
                owner_agent_id=receipt.founder_id,
                work_item_id=receipt.due_work_id,
            )
            connection.execute(
                "INSERT INTO founding_receipt VALUES (?, ?, ?, ?, ?)",
                (
                    terms.setup_identity,
                    receipt.company_id,
                    receipt.founder_id,
                    receipt.grant_id,
                    receipt.due_work_id,
                ),
            )
            append_audit_event(
                connection,
                company_id=receipt.company_id,
                domain="org",
                entity_type="company",
                entity_id=receipt.company_id,
                event_type="company.founded",
                actor_id=terms.setup_identity,
                payload={
                    "charter_revision": terms.charter_revision,
                    "founder_id": receipt.founder_id,
                    "grant_id": receipt.grant_id,
                    "due_work_id": receipt.due_work_id,
                },
            )
    except StorageRefused as error:
        raise FoundingRefused(str(error)) from error
    return receipt


def _replay(connection: sqlite3.Connection, terms: FoundingTerms) -> FoundingReceipt:
    _company_version(connection)
    row = connection.execute(
        """SELECT c.charter_revision, g.scope, f.execution_profile,
                  r.company_id, r.founder_id, r.grant_id, r.due_work_id
           FROM founding_receipt r
           JOIN company c ON c.id = r.company_id
           JOIN agent f ON f.id = r.founder_id
           JOIN standing_grant g ON g.id = r.grant_id
           WHERE r.setup_identity = ?""",
        (terms.setup_identity,),
    ).fetchone()
    if row is None or row[:3] != (
        terms.charter_revision,
        terms.founder_scope,
        terms.execution_profile,
    ):
        raise FoundingRefused("Founding terms conflict with the existing company")
    return FoundingReceipt(*row[3:])


def founding_execution_profile(
    connection: sqlite3.Connection, company_id: str
) -> str | None:
    _company_version(connection)
    row = connection.execute(
        """SELECT a.execution_profile FROM founding_receipt r
           JOIN agent a ON a.id = r.founder_id AND a.company_id = r.company_id
           WHERE r.company_id = ?""",
        (company_id,),
    ).fetchone()
    return row[0] if row is not None else None


def reopen(store: Path, expected_company_id: str) -> OpenCompany:
    """Check compatibility and inventory due work in one read-only snapshot."""
    try:
        with scoped_reader(store) as connection:
            if _identity(connection) != expected_company_id:
                raise FoundingRefused("Company identity mismatch")
            rows = connection.execute(
                """SELECT work_item_id FROM work_items
                   WHERE company_id = ? AND state = 'due'
                   ORDER BY work_item_id""",
                (expected_company_id,),
            ).fetchall()
            return OpenCompany(expected_company_id, tuple(row[0] for row in rows))
    except (sqlite3.OperationalError, StorageRefused) as error:
        raise FoundingRefused(str(error)) from error
