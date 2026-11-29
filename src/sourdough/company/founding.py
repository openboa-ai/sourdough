"""Own the company's first persisted transition and its reopen check."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ..desk.paths import ensure_private_desk
from ..work.items import seed_founding_work_item
from ..storage.company_identity import (
    FoundingRefused as FoundingRefused,
    read_company_identity as _identity,
    read_company_version as _company_version,
)
from ..storage.db import (
    RETIRED_SCHEMA_REVISION,
    SCHEMA_VERSION,
    StorageRefused,
    open_writer,
    scoped_reader,
    write_tx,
    write_uow,
)
from ..storage.kernel import append_audit_event
from ..storage.lease import WriterLease
from ..storage.schema import apply_core_v1, has_user_schema_objects


SCHEMA_REVISION = SCHEMA_VERSION
_RETIRED_SCHEMA_REVISION = RETIRED_SCHEMA_REVISION
_MAX_COMPANY_NAME_LEN = 120


def _validate_company_name(value: str, *, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        raise FoundingRefused("Company display name must be a string")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise FoundingRefused("Company display name cannot contain control characters")
    cleaned = value.strip()
    if not allow_empty and not cleaned:
        raise FoundingRefused("Company display name must be nonempty")
    if len(cleaned) > _MAX_COMPANY_NAME_LEN:
        raise FoundingRefused(
            f"Company display name must be at most {_MAX_COMPANY_NAME_LEN} characters"
        )
    return cleaned


@dataclass(frozen=True)
class FoundingTerms:
    setup_identity: str
    charter_revision: str
    founder_scope: str
    execution_profile: str
    company_name: str = ""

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
        _validate_company_name(self.company_name, allow_empty=True)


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
            display_name = _validate_company_name(terms.company_name, allow_empty=True)
            connection.execute(
                """INSERT INTO company (
                       singleton, id, schema_revision, charter_revision, display_name
                   ) VALUES (1, ?, ?, ?, ?)""",
                (
                    receipt.company_id,
                    SCHEMA_REVISION,
                    terms.charter_revision,
                    display_name,
                ),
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
                "INSERT INTO founding_receipt VALUES (?, ?, ?, ?, ?, ?)",
                (
                    terms.setup_identity,
                    receipt.company_id,
                    receipt.founder_id,
                    receipt.grant_id,
                    receipt.due_work_id,
                    display_name,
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
        """SELECT c.charter_revision, g.scope, f.execution_profile, r.company_name,
                  r.company_id, r.founder_id, r.grant_id, r.due_work_id
           FROM founding_receipt r
           JOIN company c ON c.id = r.company_id
           JOIN agent f ON f.id = r.founder_id
           JOIN standing_grant g ON g.id = r.grant_id
           WHERE r.setup_identity = ?""",
        (terms.setup_identity,),
    ).fetchone()
    if row is None or row[:4] != (
        terms.charter_revision,
        terms.founder_scope,
        terms.execution_profile,
        _validate_company_name(terms.company_name, allow_empty=True),
    ):
        raise FoundingRefused("Founding terms conflict with the existing company")
    return FoundingReceipt(*row[4:])


def set_company_display_name(
    writer: WriterLease,
    *,
    company_name: str,
    actor_id: str = "board",
) -> str:
    """Update the human-readable company display name under WriterLease."""
    writer.verify()
    cleaned = _validate_company_name(company_name, allow_empty=False)
    safe_actor = (
        actor_id.strip() if isinstance(actor_id, str) and actor_id.strip() else "board"
    )
    with write_uow(writer) as connection:
        if _identity(connection) != writer.company_id:
            raise FoundingRefused("Company identity mismatch")
        previous = str(
            connection.execute(
                "SELECT display_name FROM company WHERE id = ?",
                (writer.company_id,),
            ).fetchone()[0]
        )
        if previous == cleaned:
            return cleaned
        connection.execute(
            "UPDATE company SET display_name = ? WHERE id = ?",
            (cleaned, writer.company_id),
        )
        append_audit_event(
            connection,
            company_id=writer.company_id,
            domain="org",
            entity_type="company",
            entity_id=writer.company_id,
            event_type="company.renamed",
            actor_id=safe_actor,
            payload={"previous_name": previous, "company_name": cleaned},
        )
        writer.verify()
        return cleaned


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
