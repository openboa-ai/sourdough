"""Append-only security & governance AuditService (audit_log + W3C trace_id correlation)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import AuditLogRecord, AuditOutcome
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.json_codec import JsonMapping, dump_json
from sourdough.foundation.scrubbing import scrub_value
from sourdough.foundation.telemetry import current_trace_id


@dataclass(frozen=True, slots=True)
class AuditEventInput:
    """Structured audit entry recorded atomically into append-only audit_log."""

    actor_id: str
    action: str
    resource: str
    outcome: AuditOutcome
    reason_code: str = "ok"
    shift_id: str | None = None
    trace_id: str | None = None
    metadata: JsonMapping | None = None


class AuditService:
    """Strict append-only AuditService scrubbing metadata and attaching W3C trace_id."""

    def __init__(
        self,
        state: StateStore,
        *,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
    ) -> None:
        self._state = state
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = ids or UuidIdGenerator()

    def build_record(self, entry: AuditEventInput, *, now_ns: int | None = None) -> AuditLogRecord:
        safe_meta = scrub_value(dict(entry.metadata)) if entry.metadata else {}
        return AuditLogRecord(
            audit_id=self._ids.new_id("aud"),
            occurred_at_ns=now_ns if now_ns is not None else self._clock.now_ns(),
            actor_id=entry.actor_id,
            action=entry.action,
            resource=entry.resource,
            outcome=entry.outcome,
            reason_code=entry.reason_code,
            trace_id=entry.trace_id or current_trace_id() or "0" * 32,
            metadata_redacted_json=dump_json(safe_meta, sort_keys=True, ensure_ascii=False),
            shift_id=entry.shift_id,
        )

    def record_in_uow(
        self,
        uow: UnitOfWork,
        entry: AuditEventInput,
        *,
        now_ns: int | None = None,
    ) -> AuditLogRecord:
        """Append an audit entry inside a caller-managed write UnitOfWork."""
        rec = self.build_record(entry, now_ns=now_ns)
        uow.audit.append(rec)
        return rec

    def record(self, entry: AuditEventInput) -> AuditLogRecord:
        """Append an audit entry in its own atomic write transaction."""
        with self._state.begin_write() as uow:
            rec = self.record_in_uow(uow, entry)
            uow.commit()
            return rec

    def list_entries(
        self,
        *,
        actor_id: str | None = None,
        outcome: AuditOutcome | None = None,
        trace_id: str | None = None,
        limit: int = 50,
    ) -> Sequence[AuditLogRecord]:
        with self._state.begin_read() as ro:
            return ro.audit.list_entries(
                actor_id=actor_id, outcome=outcome, trace_id=trace_id, limit=limit
            )
