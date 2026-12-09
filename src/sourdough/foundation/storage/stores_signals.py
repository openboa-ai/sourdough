"""Bounded-context SQLAlchemy Core SignalStore (operational_signals table)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Unpack

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping
from sqlalchemy.exc import IntegrityError

from sourdough.foundation.contracts.state import SignalQueryOptions
from sourdough.foundation.contracts.state_models import (
    OperationalSignalRecord,
    SignalCategory,
    SignalSeverity,
    SignalStatus,
)
from sourdough.foundation.errors import NotFoundError, PreconditionFailedError
from sourdough.foundation.storage.dialect import MAX_STORAGE_ROWS
from sourdough.foundation.storage.schema import operational_signals_table


def _row_to_signal(row: RowMapping) -> OperationalSignalRecord:
    return OperationalSignalRecord(
        signal_id=str(row["signal_id"]),
        category=row["category"],
        severity=row["severity"],
        dedupe_key=str(row["dedupe_key"]),
        resource_ref=str(row["resource_ref"] or ""),
        status=row["status"],
        summary=str(row["summary"]),
        details_json=str(row["details_json"] or "{}"),
        detected_at_ns=int(row["detected_at_ns"]),
        updated_at_ns=int(row["updated_at_ns"]),
        acked_by=str(row["acked_by"]) if row["acked_by"] is not None else None,
        resolved_at_ns=int(row["resolved_at_ns"]) if row["resolved_at_ns"] is not None else None,
    )


def _merge_resolution_meta_json(details_json: str, resolved_by: str, note: str = "") -> str:
    clean_actor = resolved_by.strip()
    clean_note = note.strip()
    if not clean_actor and not clean_note:
        return details_json or "{}"
    try:
        parsed = json.loads(details_json or "{}")
    except json.JSONDecodeError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {"raw": parsed}
    if clean_actor:
        parsed["resolved_by"] = clean_actor
    if clean_note:
        parsed["resolution_note"] = clean_note
    return json.dumps(parsed, sort_keys=True, ensure_ascii=False)


class SqlSignalStore:
    """SQLAlchemy 2.0 Core SignalStore enforcing active dedupe upsert, CAS ack, and resolve."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def get(self, signal_id: str) -> OperationalSignalRecord | None:
        t = operational_signals_table
        row = self._conn.execute(sa.select(t).where(t.c.signal_id == signal_id)).mappings().first()
        return _row_to_signal(row) if row is not None else None

    def get_active_by_dedupe_key(self, dedupe_key: str) -> OperationalSignalRecord | None:
        t = operational_signals_table
        row = (
            self._conn.execute(
                sa.select(t).where(t.c.dedupe_key == dedupe_key, t.c.status != "resolved").limit(1)
            )
            .mappings()
            .first()
        )
        return _row_to_signal(row) if row is not None else None

    def _update_existing_active(
        self, existing: OperationalSignalRecord, record: OperationalSignalRecord
    ) -> OperationalSignalRecord | None:
        t = operational_signals_table
        next_resource = record.resource_ref or existing.resource_ref
        res = self._conn.execute(
            sa.update(t)
            .where(t.c.signal_id == existing.signal_id, t.c.status != "resolved")
            .values(
                severity=record.severity,
                resource_ref=next_resource,
                summary=record.summary,
                details_json=record.details_json,
                updated_at_ns=record.updated_at_ns,
            )
        )
        if res.rowcount == 0:
            return None
        return self.get(existing.signal_id)

    def upsert_active(
        self, record: OperationalSignalRecord
    ) -> tuple[OperationalSignalRecord, bool]:
        t = operational_signals_table
        existing = self.get_active_by_dedupe_key(record.dedupe_key)
        if existing is not None:
            updated = self._update_existing_active(existing, record)
            if updated is not None:
                return updated, False
        try:
            with self._conn.begin_nested():
                self._conn.execute(
                    sa.insert(t).values(
                        signal_id=record.signal_id,
                        category=record.category,
                        severity=record.severity,
                        dedupe_key=record.dedupe_key,
                        resource_ref=record.resource_ref,
                        status=record.status,
                        summary=record.summary,
                        details_json=record.details_json,
                        detected_at_ns=record.detected_at_ns,
                        updated_at_ns=record.updated_at_ns,
                        acked_by=record.acked_by,
                        resolved_at_ns=record.resolved_at_ns,
                    )
                )
        except IntegrityError:
            raced = self.get_active_by_dedupe_key(record.dedupe_key)
            if raced is None:
                raise
            updated = self._update_existing_active(raced, record)
            if updated is None:
                raise
            return updated, False
        return record, True

    def list(
        self,
        **opts: Unpack[SignalQueryOptions],
    ) -> Sequence[OperationalSignalRecord]:
        status = opts.get("status")
        category = opts.get("category")
        severity = opts.get("severity")
        resource_ref = opts.get("resource_ref")
        since_ns = opts.get("since_ns")
        limit = opts.get("limit", 100)
        t = operational_signals_table
        stmt = sa.select(t).order_by(t.c.updated_at_ns.desc(), t.c.detected_at_ns.desc())
        if status is not None:
            stmt = stmt.where(t.c.status == status)
        if category is not None:
            stmt = stmt.where(t.c.category == category)
        if severity is not None:
            stmt = stmt.where(t.c.severity == severity)
        if resource_ref is not None:
            stmt = stmt.where(t.c.resource_ref == resource_ref)
        if since_ns is not None:
            stmt = stmt.where(t.c.detected_at_ns >= since_ns)
        stmt = stmt.limit(max(1, min(limit, MAX_STORAGE_ROWS)))
        return [_row_to_signal(r) for r in self._conn.execute(stmt).mappings()]

    def count(
        self,
        *,
        status: SignalStatus | None = None,
        categories: Sequence[SignalCategory] | None = None,
        severity: SignalSeverity | None = None,
    ) -> int:
        t = operational_signals_table
        stmt = sa.select(sa.func.count()).select_from(t)
        if status is not None:
            stmt = stmt.where(t.c.status == status)
        if categories is not None:
            if not categories:
                return 0
            stmt = stmt.where(t.c.category.in_(tuple(categories)))
        if severity is not None:
            stmt = stmt.where(t.c.severity == severity)
        return int(self._conn.execute(stmt).scalar() or 0)

    def latest_resolved_at_ns(self, dedupe_key: str) -> int | None:
        t = operational_signals_table
        stmt = sa.select(sa.func.max(t.c.resolved_at_ns)).where(
            t.c.dedupe_key == dedupe_key, t.c.status == "resolved"
        )
        val = self._conn.execute(stmt).scalar()
        return int(val) if val is not None else None

    def ack(self, signal_id: str, *, acked_by: str, now_ns: int) -> OperationalSignalRecord:
        t = operational_signals_table
        res = self._conn.execute(
            sa.update(t)
            .where(t.c.signal_id == signal_id, t.c.status == "open")
            .values(status="acked", acked_by=acked_by, updated_at_ns=now_ns)
        )
        if res.rowcount == 0:
            existing = self.get(signal_id)
            if existing is None:
                raise NotFoundError(f"Operational signal '{signal_id}' not found.")
            if existing.status == "acked":
                return existing
            raise PreconditionFailedError(
                f"Operational signal '{signal_id}' is already resolved and cannot be acked."
            )
        refreshed = self.get(signal_id)
        if refreshed is None:
            raise NotFoundError(f"Operational signal '{signal_id}' not found.")
        return refreshed

    def resolve(
        self, signal_id: str, *, resolved_by: str, now_ns: int, note: str = ""
    ) -> OperationalSignalRecord:
        t = operational_signals_table
        existing = self.get(signal_id)
        if existing is None:
            raise NotFoundError(f"Operational signal '{signal_id}' not found.")
        if existing.status == "resolved":
            return existing
        next_details = _merge_resolution_meta_json(existing.details_json, resolved_by, note=note)
        self._conn.execute(
            sa.update(t)
            .where(t.c.signal_id == signal_id, t.c.status != "resolved")
            .values(
                status="resolved",
                details_json=next_details,
                resolved_at_ns=now_ns,
                updated_at_ns=now_ns,
            )
        )
        refreshed = self.get(signal_id)
        if refreshed is None:
            raise NotFoundError(f"Operational signal '{signal_id}' not found.")
        return refreshed
