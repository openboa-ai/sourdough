"""Control Plane startup reconciliation for orphaned pending/outcome_unknown outbox rows."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sourdough.company.audit import AuditService
from sourdough.company.connectors.outbox import OutboxCallTarget, reconcile_outbox_record
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import ConnectorOutboxRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator
from sourdough.foundation.errors import PreconditionFailedError
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.connectors.startup_reconcile")


@dataclass(frozen=True, slots=True)
class StartupOutboxReconcileReport:
    """Summary returned by startup connector_outbox crash recovery."""

    checked: int = 0
    reconciled: int = 0
    transitioned_unknown: int = 0
    errors: int = 0


@dataclass(frozen=True, slots=True)
class StartupReconcileDeps:
    """Bounded dependencies for startup outbox crash recovery."""

    state: StateStore
    transport: EventTransport
    clock: Clock
    ids: IdGenerator
    prepare_outbox_target: Callable[[str], Awaitable[OutboxCallTarget]]
    audit: AuditService | None = None


async def _mark_crashed_pending_unknown(
    deps: StartupReconcileDeps, ob: ConnectorOutboxRecord, connector_name: str
) -> bool:
    now_ns = deps.clock.now_ns()
    with deps.state.begin_write() as uow:
        updated = uow.connectors.update_outbox_state(
            ob.outbox_id,
            state="outcome_unknown",
            updated_at_ns=now_ns,
            error_code="crashed_in_flight",
        )
        uow.commit()
    if not updated:
        return False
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
    except Exception as exc:
        _log.warning(
            "startup_outbox_unknown_publish_failed",
            outbox_id=ob.outbox_id,
            connector=connector_name,
            error=str(exc),
        )
    return True


async def _reconcile_one_row(
    deps: StartupReconcileDeps, ob: ConnectorOutboxRecord, conn_name: str | None
) -> tuple[int, int, int]:
    """Return `(reconciled_delta, transitioned_unknown_delta, error_delta)` for one outbox row."""
    if conn_name is None:
        if ob.state == "pending" and await _mark_crashed_pending_unknown(deps, ob, "unknown"):
            return (0, 1, 0)
        return (0, 0, 0)
    try:
        target = await deps.prepare_outbox_target(conn_name)
        res = await reconcile_outbox_record(
            state=deps.state,
            clock=deps.clock,
            target=target,
            idempotency_key=ob.idempotency_key,
            actor_id="system",
            audit=deps.audit,
        )
        if res.get("state") in {"succeeded", "failed"}:
            return (1, 0, 0)
    except PreconditionFailedError:
        if ob.state == "pending" and await _mark_crashed_pending_unknown(deps, ob, conn_name):
            return (0, 1, 0)
        return (0, 0, 0)
    except Exception as exc:
        _log.warning(
            "startup_outbox_reconcile_failed",
            outbox_id=ob.outbox_id,
            connector=conn_name,
            error=str(exc),
        )
        marked = (
            1
            if ob.state == "pending" and await _mark_crashed_pending_unknown(deps, ob, conn_name)
            else 0
        )
        return (0, marked, 1)
    if ob.state == "pending" and await _mark_crashed_pending_unknown(deps, ob, conn_name):
        return (0, 1, 0)
    return (0, 0, 0)


async def reconcile_pending_outbox_on_startup(
    deps: StartupReconcileDeps, *, limit: int = 200
) -> StartupOutboxReconcileReport:
    """Drain all crashed pending rows in pages, then reconcile outcome_unknown rows (REQ-CW1-05)."""
    batch_limit = max(1, limit)
    checked = 0
    reconciled = 0
    transitioned_unknown = 0
    errors = 0
    seen_pending_ids: set[str] = set()

    with deps.state.begin_read() as ro:
        conn_names = {c.connector_id: c.name for c in ro.connectors.list_connectors()}

    # Drain every crashed `pending` row first so historical `outcome_unknown` rows never starve it.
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

    # Also attempt reconciliation on unresolved `outcome_unknown` rows not just transitioned above.
    with deps.state.begin_read() as ro:
        unknown_rows = [
            row
            for row in ro.connectors.list_outbox(states=("outcome_unknown",), limit=batch_limit)
            if row.outbox_id not in seen_pending_ids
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


__all__ = [
    "StartupOutboxReconcileReport",
    "StartupReconcileDeps",
    "reconcile_pending_outbox_on_startup",
]
