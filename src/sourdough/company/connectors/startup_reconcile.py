"""Startup crash recovery and periodic exponential-backoff outbox reconciliation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from sourdough.company.connectors.outbox import (
    INITIAL_OUTBOX_RECONCILE_DELAY_NS,
    MAX_OUTBOX_RECONCILE_ATTEMPTS,
    OutboxCallTarget,
    OutboxReconcileDeps,
    next_outbox_reconcile_delay_ns,
    reconcile_outbox_record,
)
from sourdough.company.governance import AuditService
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import PauseGuard
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import ConnectorOutboxRecord, ConnectorRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator
from sourdough.foundation.errors import PreconditionFailedError, SourdoughError
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.connectors.startup_reconcile")
_PUBLISH_ERRORS = (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError, TypeError)
_RECONCILE_ERRORS = (
    SourdoughError,
    httpx.HTTPError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
)


@dataclass(frozen=True, slots=True)
class StartupOutboxReconcileReport:
    """Summary returned by startup connector_outbox crash recovery."""

    checked: int = 0
    reconciled: int = 0
    transitioned_unknown: int = 0
    errors: int = 0


@dataclass(frozen=True, slots=True)
class StartupReconcileDeps:
    """Bounded dependencies for startup and periodic outbox reconciliation."""

    state: StateStore
    transport: EventTransport
    clock: Clock
    ids: IdGenerator
    prepare_outbox_target: Callable[[str], Awaitable[OutboxCallTarget]]
    audit: AuditService | None = None
    pause_guard: PauseGuard | None = None


async def _emit_outbox_health_alert(
    deps: StartupReconcileDeps,
    ob: ConnectorOutboxRecord,
    *,
    connector_name: str,
    kind: str,
    summary: str,
) -> None:
    now_ns = deps.clock.now_ns()
    ev_id = deps.ids.new_id("ev")
    try:
        await deps.transport.publish(
            EventEnvelope(
                event_id=ev_id,
                topic="company.health_alert",
                source="core.connectors.outbox",
                actor_id="system",
                resource_ref=f"outbox:{ob.outbox_id}",
                dedupe_key=f"outbox-alert:{ob.outbox_id}:{kind}",
                correlation_id=ev_id,
                occurred_at_ns=now_ns,
                payload={
                    "kind": kind,
                    "outbox_id": ob.outbox_id,
                    "connector": connector_name,
                    "action": ob.action_name,
                    "idempotency_key": ob.idempotency_key,
                    "summary": summary,
                },
            )
        )
    except _PUBLISH_ERRORS as exc:
        _log.warning(
            "outbox_health_alert_publish_failed",
            outbox_id=ob.outbox_id,
            kind=kind,
            error=str(exc),
        )


async def _publish_crashed_unknown_event(
    deps: StartupReconcileDeps, ob: ConnectorOutboxRecord, connector_name: str, *, now_ns: int
) -> None:
    try:
        await deps.transport.publish(
            EventEnvelope(
                event_id=deps.ids.new_id("ev"),
                topic=f"connector.{connector_name}.outcome_unknown",
                source=f"connector.{connector_name}",
                actor_id="system",
                resource_ref=f"outbox:{ob.outbox_id}",
                dedupe_key=f"outcome-unknown:{ob.outbox_id}",
                occurred_at_ns=now_ns,
                payload={
                    "outbox_id": ob.outbox_id,
                    "action": ob.action_name,
                    "detail": (
                        "Orphaned pending outbox row transitioned to outcome_unknown on startup."
                    ),
                },
            )
        )
    except _PUBLISH_ERRORS as exc:
        _log.warning(
            "startup_outbox_unknown_publish_failed",
            outbox_id=ob.outbox_id,
            connector=connector_name,
            error=str(exc),
        )


async def _mark_crashed_pending_unknown(
    deps: StartupReconcileDeps,
    ob: ConnectorOutboxRecord,
    connector_name: str,
    *,
    schedule_reconcile: bool = True,
) -> bool:
    now_ns = deps.clock.now_ns()
    next_ns = now_ns + INITIAL_OUTBOX_RECONCILE_DELAY_NS if schedule_reconcile else None
    with deps.state.begin_write() as uow:
        updated = uow.connectors.update_outbox_state(
            ob.outbox_id,
            state="outcome_unknown",
            updated_at_ns=now_ns,
            error_code="crashed_in_flight",
            next_reconcile_at_ns=next_ns,
        )
        uow.commit()
    if not updated:
        return False
    await _publish_crashed_unknown_event(deps, ob, connector_name, now_ns=now_ns)
    return True


async def _reconcile_one_row(
    deps: StartupReconcileDeps, ob: ConnectorOutboxRecord, conn_name: str | None
) -> tuple[int, int, int]:
    """Return `(reconciled_delta, transitioned_unknown_delta, error_delta)` for one outbox row."""
    if conn_name is None:
        if ob.state == "pending" and await _mark_crashed_pending_unknown(
            deps, ob, "unknown", schedule_reconcile=False
        ):
            return (0, 1, 0)
        return (0, 0, 0)
    try:
        target = await deps.prepare_outbox_target(conn_name)
        res = await reconcile_outbox_record(
            OutboxReconcileDeps(deps.state, deps.clock, deps.audit),
            target=target,
            idempotency_key=ob.idempotency_key,
            actor_id="system",
        )
    except PreconditionFailedError as exc:
        marked = (
            1
            if ob.state == "pending"
            and await _mark_crashed_pending_unknown(deps, ob, conn_name, schedule_reconcile=False)
            else 0
        )
        await _emit_outbox_health_alert(
            deps,
            ob,
            connector_name=conn_name,
            kind="outbox_reconcile_unsupported",
            summary=str(exc),
        )
        return (0, marked, 0)
    except _RECONCILE_ERRORS as exc:
        if ob.state == "pending":
            _log.warning(
                "startup_outbox_reconcile_failed",
                outbox_id=ob.outbox_id,
                connector=conn_name,
                error=str(exc),
            )
            marked = 1 if await _mark_crashed_pending_unknown(deps, ob, conn_name) else 0
            return (0, marked, 1)
        await _handle_due_row_error(deps, ob, conn_name, exc)
        return (0, 0, 1)
    if res.get("state") in {"succeeded", "failed"}:
        return (1, 0, 0)
    if res.get("exhausted"):
        await _emit_outbox_health_alert(
            deps,
            ob,
            connector_name=conn_name,
            kind="outbox_reconcile_exhausted",
            summary=(
                f"Outbox '{ob.outbox_id}' on connector '{conn_name}' remained pending after "
                f"{MAX_OUTBOX_RECONCILE_ATTEMPTS} reconciliation attempts."
            ),
        )
    if ob.state == "pending":
        await _publish_crashed_unknown_event(deps, ob, conn_name, now_ns=deps.clock.now_ns())
        return (0, 1, 0)
    return (0, 0, 0)


async def reconcile_pending_outbox_on_startup(
    deps: StartupReconcileDeps, *, limit: int = 200
) -> StartupOutboxReconcileReport:
    """Drain all crashed pending rows in pages, then reconcile due outcome_unknown rows."""
    batch_limit = max(1, limit)
    checked = 0
    reconciled = 0
    transitioned_unknown = 0
    errors = 0
    seen_pending_ids: set[str] = set()

    with deps.state.begin_read() as ro:
        conn_names = {c.connector_id: c.name for c in ro.connectors.list_connectors()}

    while True:
        with deps.state.begin_read() as ro:
            pending_batch = [
                row
                for row in ro.connectors.list_outbox(states=("pending",), limit=batch_limit)
                if row.outbox_id not in seen_pending_ids
            ]
        if not pending_batch:
            break
        for ob in pending_batch:
            seen_pending_ids.add(ob.outbox_id)
            checked += 1
            rec_d, unk_d, err_d = await _reconcile_one_row(
                deps, ob, conn_names.get(ob.connector_id)
            )
            reconciled += rec_d
            transitioned_unknown += unk_d
            errors += err_d

    now_ns = deps.clock.now_ns()
    with deps.state.begin_read() as ro:
        unknown_rows = [
            row
            for row in ro.connectors.list_outbox(states=("outcome_unknown",), limit=batch_limit)
            if row.outbox_id not in seen_pending_ids
            and (row.next_reconcile_at_ns is None or row.next_reconcile_at_ns <= now_ns)
            and row.error_code != "reconcile_unsupported"
            and row.attempt_count < MAX_OUTBOX_RECONCILE_ATTEMPTS
        ]
    for ob in unknown_rows:
        checked += 1
        rec_d, unk_d, err_d = await _reconcile_one_row(deps, ob, conn_names.get(ob.connector_id))
        reconciled += rec_d
        transitioned_unknown += unk_d
        errors += err_d

    return StartupOutboxReconcileReport(
        checked=checked,
        reconciled=reconciled,
        transitioned_unknown=transitioned_unknown,
        errors=errors,
    )


async def _handle_due_row_error(
    deps: StartupReconcileDeps, ob: ConnectorOutboxRecord, connector_name: str, exc: Exception
) -> None:
    now_ns = deps.clock.now_ns()
    next_attempts = ob.attempt_count + 1
    exhausted = next_attempts >= MAX_OUTBOX_RECONCILE_ATTEMPTS
    next_ns = None if exhausted else now_ns + next_outbox_reconcile_delay_ns(next_attempts)
    with deps.state.begin_write() as uow:
        uow.connectors.update_outbox_state(
            ob.outbox_id,
            state="outcome_unknown",
            updated_at_ns=now_ns,
            external_ref_id=ob.external_ref_id,
            receipt_redacted_json=ob.receipt_redacted_json,
            error_code="reconcile_error",
            next_reconcile_at_ns=next_ns,
            increment_attempt=True,
        )
        uow.commit()
    _log.warning(
        "periodic_outbox_reconcile_failed",
        outbox_id=ob.outbox_id,
        connector=connector_name,
        attempts=next_attempts,
        error=str(exc),
    )
    if exhausted:
        await _emit_outbox_health_alert(
            deps,
            ob,
            connector_name=connector_name,
            kind="outbox_reconcile_exhausted",
            summary=(
                f"Outbox '{ob.outbox_id}' on connector '{connector_name}' exhausted "
                f"{MAX_OUTBOX_RECONCILE_ATTEMPTS} reconciliation attempts: {exc}"
            ),
        )


async def _reconcile_one_due(
    deps: StartupReconcileDeps, ob: ConnectorOutboxRecord, conn: ConnectorRecord | None
) -> int:
    if conn is None:
        with deps.state.begin_write() as uow:
            uow.connectors.update_outbox_state(
                ob.outbox_id,
                state="outcome_unknown",
                updated_at_ns=deps.clock.now_ns(),
                error_code="connector_missing",
                next_reconcile_at_ns=None,
            )
            uow.commit()
        await _emit_outbox_health_alert(
            deps,
            ob,
            connector_name="unknown",
            kind="outbox_reconcile_connector_missing",
            summary=f"Outbox '{ob.outbox_id}' references deleted connector '{ob.connector_id}'.",
        )
        return 1
    if conn.status != "active":
        return 0
    if deps.pause_guard is not None and deps.pause_guard.is_paused(connector_name=conn.name):
        return 0
    try:
        target = await deps.prepare_outbox_target(conn.name)
    except _RECONCILE_ERRORS as exc:
        await _handle_due_row_error(deps, ob, conn.name, exc)
        return 1
    if target.in_flight_ids is not None and ob.outbox_id in target.in_flight_ids:
        return 0
    try:
        res = await reconcile_outbox_record(
            OutboxReconcileDeps(deps.state, deps.clock, deps.audit),
            target=target,
            idempotency_key=ob.idempotency_key,
            actor_id="system",
        )
    except PreconditionFailedError as exc:
        await _emit_outbox_health_alert(
            deps,
            ob,
            connector_name=conn.name,
            kind="outbox_reconcile_unsupported",
            summary=str(exc),
        )
        return 1
    except _RECONCILE_ERRORS as exc:
        await _handle_due_row_error(deps, ob, conn.name, exc)
        return 1
    if res.get("exhausted"):
        await _emit_outbox_health_alert(
            deps,
            ob,
            connector_name=conn.name,
            kind="outbox_reconcile_exhausted",
            summary=(
                f"Outbox '{ob.outbox_id}' on connector '{conn.name}' remained pending after "
                f"{MAX_OUTBOX_RECONCILE_ATTEMPTS} reconciliation attempts."
            ),
        )
    return 1


async def reconcile_due_outbox_batch(deps: StartupReconcileDeps, *, limit: int = 20) -> int:
    """Reconcile due outcome_unknown outbox rows scheduled via next_reconcile_at_ns."""
    now_ns = deps.clock.now_ns()
    with deps.state.begin_read() as ro:
        connectors = list(ro.connectors.list_connectors())
        by_id = {c.connector_id: c for c in connectors}
        ineligible_ids = [
            c.connector_id
            for c in connectors
            if c.status != "active"
            or (deps.pause_guard is not None and deps.pause_guard.is_paused(connector_name=c.name))
        ]
        due = list(
            ro.connectors.list_due_outbox_reconciles(
                now_ns,
                limit=limit,
                exclude_connector_ids=ineligible_ids or None,
            )
        )
    if not due:
        return 0
    processed = 0
    for ob in due:
        processed += await _reconcile_one_due(deps, ob, by_id.get(ob.connector_id))
    return processed


__all__ = [
    "StartupOutboxReconcileReport",
    "StartupReconcileDeps",
    "reconcile_due_outbox_batch",
    "reconcile_pending_outbox_on_startup",
]
