"""Transactional Outbox (Prepare -> Dispatch -> Finalize) & untrusted_external framing."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

import httpx
from pydantic import BaseModel

from sourdough.company.connectors.http_client import OutboxPaceCapConfig, parse_call_policy
from sourdough.company.governance import AuditEventInput, AuditService
from sourdough.foundation.contracts.connector import (
    ActionInvokeRequest,
    AuthContext,
    ConnectorAdapter,
    HttpClient,
    InvokeFailed,
    InvokeOutcome,
    InvokeSucceeded,
    InvokeUnknown,
    OutboundSessionContext,
    ReconcileConfirmedFailed,
    ReconcileConfirmedSucceeded,
    ReconcileNotFound,
    ReconcileStillPending,
    ReconcileUnsupported,
    SessionAwareConnectorAdapter,
)
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import ConnectorOutboxRecord, ConnectorRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator
from sourdough.foundation.errors import (
    CircuitBreakerOpenError,
    NotFoundError,
    OutcomeUnknownError,
    PreconditionFailedError,
    RateLimitedError,
    SchemaDriftError,
    SourdoughError,
    UnauthorizedError,
    ValidationFailedError,
)
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    dump_json,
    dump_json_compact,
    parse_json_object,
)
from sourdough.foundation.scrubbing import scrub_value

OUTBOX_RECONCILE_BACKOFF_SECONDS: tuple[int, ...] = (15, 30, 60, 120, 300, 600)
INITIAL_OUTBOX_RECONCILE_DELAY_NS = OUTBOX_RECONCILE_BACKOFF_SECONDS[0] * 1_000_000_000
MAX_OUTBOX_RECONCILE_ATTEMPTS = 12
_OUTBOX_AMBIGUOUS_ERRORS = (
    SourdoughError,
    httpx.HTTPError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    LookupError,
    AttributeError,
)


class OutboxReconcileResult(TypedDict):
    """Typed outcome returned by outbox reconciliation operations."""

    outbox_id: str
    connector: str
    idempotency_key: str
    outcome: str
    state: str
    external_ref_id: str | None
    detail: NotRequired[str]
    exhausted: NotRequired[bool]


@dataclass(frozen=True, slots=True)
class OutboxReconcileDeps:
    """Runtime state, clock, and optional audit collaborators for outbox reconciliation."""

    state: StateStore
    clock: Clock
    audit: AuditService | None = None


def connector_provenance(connector_name: str) -> dict[str, str]:
    """Canonical top-level untrusted_external provenance stamp for connector responses."""
    return {"trust": "untrusted_external", "source": f"connector:{connector_name}"}


def next_outbox_reconcile_delay_ns(attempt_count: int) -> int:
    """Return exponential backoff delay in ns for the given 1-based reconcile attempt count."""
    idx = max(0, min(attempt_count - 1, len(OUTBOX_RECONCILE_BACKOFF_SECONDS) - 1))
    return OUTBOX_RECONCILE_BACKOFF_SECONDS[idx] * 1_000_000_000


def compute_request_hash(connector_id: str, action_name: str, args: JsonMapping) -> str:
    """Canonical SHA-256 fingerprint for connector_outbox.request_hash."""
    canonical = dump_json_compact(
        {"connector_id": connector_id, "action_name": action_name, "args": dict(args)},
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def frame_untrusted_result(
    connector_name: str,
    payload: JsonMapping,
) -> JsonObject:
    """Wrap external connector result with untrusted_external framing (spilled at :8000)."""
    safe = scrub_value(dict(payload))
    return {
        "trust": "untrusted_external",
        "source": f"connector:{connector_name}",
        "truncated": False,
        "result": safe,
    }


@dataclass(frozen=True, slots=True)
class OutboxDispatchDeps:
    state: StateStore
    transport: EventTransport
    clock: Clock
    ids: IdGenerator
    on_schema_drift: Callable[[ConnectorRecord, str, str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class OutboxCallTarget:
    """Bundled adapter, config, SSRF HttpClient, AuthContext & action name."""

    rec: ConnectorRecord
    adapter: ConnectorAdapter
    cfg: BaseModel
    http: HttpClient
    auth: AuthContext | None
    act_name: str
    in_flight_ids: set[str] | None = None
    session_ctx: OutboundSessionContext | None = None
    on_session_update: Callable[[str | None], None] | None = None
    pace_caps: OutboxPaceCapConfig | None = None


def _resolve_pace_caps(target: OutboxCallTarget) -> OutboxPaceCapConfig | None:
    if target.pace_caps is not None:
        return target.pace_caps
    if not target.rec.call_policy_json:
        return None
    return parse_call_policy(parse_json_object(target.rec.call_policy_json)).pace_caps


def _enforce_outbox_pace_caps(
    uow: UnitOfWork,
    rec: ConnectorRecord,
    pace_caps: OutboxPaceCapConfig | None,
    *,
    now_ns: int,
) -> None:
    if pace_caps is None:
        return
    if pace_caps.max_open_pending is not None:
        open_count = uow.connectors.count_outbox_for_connector(
            rec.connector_id, states=("pending", "dispatching", "outcome_unknown")
        )
        if open_count >= pace_caps.max_open_pending:
            raise RateLimitedError(
                f"Connector '{rec.name}' reached pace cap max_open_pending "
                f"({open_count}/{pace_caps.max_open_pending}).",
                provenance=connector_provenance(rec.name),
            )
    if pace_caps.max_per_window is not None:
        since_ns = now_ns - (pace_caps.window_seconds * 1_000_000_000)
        recent = uow.connectors.count_outbox_for_connector(rec.connector_id, since_ns=since_ns)
        if recent >= pace_caps.max_per_window:
            raise RateLimitedError(
                f"Connector '{rec.name}' reached pace cap max_per_window "
                f"({recent}/{pace_caps.max_per_window} per {pace_caps.window_seconds}s).",
                provenance=connector_provenance(rec.name),
            )


async def _dispatch_adapter_invoke(
    target: OutboxCallTarget, req: ActionInvokeRequest
) -> InvokeOutcome:
    if isinstance(target.adapter, SessionAwareConnectorAdapter):
        outcome, next_sid = await target.adapter.invoke_with_session(
            target.cfg, req, http=target.http, auth=target.auth, session_ctx=target.session_ctx
        )
        if target.on_session_update is not None:
            target.on_session_update(next_sid)
        return outcome
    return await target.adapter.invoke(target.cfg, req, http=target.http, auth=target.auth)


async def invoke_via_outbox(
    *,
    deps: OutboxDispatchDeps,
    target: OutboxCallTarget,
    request: ActionCallRequest,
) -> JsonMapping:
    """Transactional Outbox: Pace Caps -> Prepare (request_hash) -> Dispatch -> Finalize."""
    rec = target.rec
    act_name = target.act_name
    idem = request.idempotency_key or deps.ids.new_id("idem")
    req_hash = compute_request_hash(rec.connector_id, act_name, request.args)
    now_ns = deps.clock.now_ns()
    new_ob_id = deps.ids.new_id("obx")
    pace_caps = _resolve_pace_caps(target)

    with deps.state.begin_write() as uow:
        if uow.connectors.get_outbox_by_key(idem) is None:
            _enforce_outbox_pace_caps(uow, rec, pace_caps, now_ns=now_ns)
        ob = uow.connectors.prepare_outbox(
            ConnectorOutboxRecord(
                outbox_id=new_ob_id,
                idempotency_key=idem,
                request_hash=req_hash,
                connector_id=rec.connector_id,
                action_name=act_name,
                actor_id=request.actor_id,
                state="pending",
                attempt_count=1,
                request_redacted_json=dump_json(scrub_value(dict(request.args))),
                created_at_ns=now_ns,
                updated_at_ns=now_ns,
                shift_id=request.shift_id,
            )
        )
        uow.commit()

    if ob.outbox_id != new_ob_id:
        return _replay_existing_outbox(rec.name, ob)

    if target.in_flight_ids is not None:
        target.in_flight_ids.add(ob.outbox_id)
    try:
        try:
            outcome = await _dispatch_adapter_invoke(
                target,
                ActionInvokeRequest(action_name=act_name, args=request.args, idempotency_key=idem),
            )
        except SchemaDriftError as exc:
            with deps.state.begin_write() as uow:
                uow.connectors.update_outbox_state(
                    ob.outbox_id,
                    state="failed",
                    updated_at_ns=deps.clock.now_ns(),
                    error_code="schema_drift",
                )
                uow.commit()
            await deps.on_schema_drift(rec, request.actor_id, exc.message)
            exc.with_provenance(connector_provenance(rec.name))
            raise
        except (
            PreconditionFailedError,
            ValidationFailedError,
            UnauthorizedError,
            RateLimitedError,
            CircuitBreakerOpenError,
        ) as exc:
            with deps.state.begin_write() as uow:
                uow.connectors.update_outbox_state(
                    ob.outbox_id,
                    state="failed",
                    updated_at_ns=deps.clock.now_ns(),
                    error_code=exc.code.value,
                )
                uow.commit()
            exc.with_provenance(connector_provenance(rec.name))
            raise
        except _OUTBOX_AMBIGUOUS_ERRORS as exc:
            return await _finalize_outbox(
                deps=deps,
                rec=rec,
                ob=ob,
                act_name=act_name,
                outcome=InvokeUnknown(message=str(exc)),
            )

        return await _finalize_outbox(deps=deps, rec=rec, ob=ob, act_name=act_name, outcome=outcome)
    finally:
        if target.in_flight_ids is not None:
            target.in_flight_ids.discard(ob.outbox_id)


def _replay_existing_outbox(connector_name: str, ob: ConnectorOutboxRecord) -> JsonMapping:
    if ob.state == "succeeded":
        cached = parse_json_object(ob.receipt_redacted_json)
        out = frame_untrusted_result(connector_name, cached)
        out["idempotent_replay"] = True
        out["outbox_id"] = ob.outbox_id
        return out
    if ob.state == "outcome_unknown":
        raise OutcomeUnknownError(
            f"Outbox '{ob.outbox_id}' is outcome_unknown; reconcile before retrying.",
            provenance=connector_provenance(connector_name),
        )
    raise PreconditionFailedError(
        f"Outbox '{ob.outbox_id}' is in state '{ob.state}'.",
        provenance=connector_provenance(connector_name),
    )


async def _finalize_outbox(
    *,
    deps: OutboxDispatchDeps,
    rec: ConnectorRecord,
    ob: ConnectorOutboxRecord,
    act_name: str,
    outcome: InvokeSucceeded | InvokeFailed | InvokeUnknown,
) -> JsonMapping:
    fin_ns = deps.clock.now_ns()
    if isinstance(outcome, InvokeSucceeded):
        safe_receipt = scrub_value(dict(outcome.data))
        with deps.state.begin_write() as uow:
            updated = uow.connectors.update_outbox_state(
                ob.outbox_id,
                state="succeeded",
                updated_at_ns=fin_ns,
                external_ref_id=outcome.external_ref_id,
                receipt_redacted_json=dump_json(safe_receipt),
            )
            current = None if updated else uow.connectors.get_outbox(ob.outbox_id)
            uow.commit()
        if not updated:
            if current is not None and current.state == "succeeded":
                return _replay_existing_outbox(rec.name, current)
            raise OutcomeUnknownError(
                f"Outbox '{ob.outbox_id}' was already finalized as "
                f"'{current.state if current is not None else 'missing'}' "
                f"before dispatch receipt could be recorded "
                f"(external_ref={outcome.external_ref_id}).",
                hint=(
                    "Inspect external state and resolve manually; "
                    "external effect may have occurred."
                ),
                provenance=connector_provenance(rec.name),
            )
        framed = frame_untrusted_result(rec.name, outcome.data)
        framed["outbox_id"] = ob.outbox_id
        framed["external_ref_id"] = outcome.external_ref_id
        return framed

    if isinstance(outcome, InvokeUnknown):
        with deps.state.begin_write() as uow:
            uow.connectors.update_outbox_state(
                ob.outbox_id,
                state="outcome_unknown",
                updated_at_ns=fin_ns,
                error_code="outcome_unknown",
                next_reconcile_at_ns=fin_ns + INITIAL_OUTBOX_RECONCILE_DELAY_NS,
            )
            uow.commit()
        await deps.transport.publish(
            EventEnvelope(
                event_id=deps.ids.new_id("ev"),
                topic=f"connector.{rec.name}.outcome_unknown",
                source=f"connector.{rec.name}",
                actor_id="system",
                resource_ref=f"outbox:{ob.outbox_id}",
                dedupe_key=f"outcome-unknown:{ob.outbox_id}",
                occurred_at_ns=fin_ns,
                payload={"outbox_id": ob.outbox_id, "action": act_name, "detail": outcome.message},
            )
        )
        raise OutcomeUnknownError(
            f"External call 'connector.{rec.name}.{act_name}' outcome unknown "
            f"(outbox={ob.outbox_id}).",
            hint="Inspect outbox.list and reconcile externally; NEVER blind-retry.",
            provenance=connector_provenance(rec.name),
        )

    with deps.state.begin_write() as uow:
        uow.connectors.update_outbox_state(
            ob.outbox_id, state="failed", updated_at_ns=fin_ns, error_code=outcome.error_code
        )
        uow.commit()
    prov = connector_provenance(rec.name)
    if outcome.error_code in {"rate_limited", "http_429"}:
        raise RateLimitedError(
            outcome.message or f"{outcome.error_code}: rate limited",
            provenance=prov,
        )
    raise PreconditionFailedError(
        f"{outcome.error_code}: {outcome.message}",
        provenance=prov,
    )


@dataclass(frozen=True, slots=True)
class _ReconcileDisposition:
    new_state: Literal["succeeded", "failed", "outcome_unknown"]
    external_ref_id: str | None
    error_code: str | None
    receipt_json: str | None
    detail: str


@dataclass(frozen=True, slots=True)
class _ReconcileContext:
    ob: ConnectorOutboxRecord
    connector_name: str
    idempotency_key: str
    actor_id: str
    now_ns: int


def _compute_reconcile_disposition(
    ob: ConnectorOutboxRecord,
    outcome: (
        ReconcileConfirmedSucceeded
        | ReconcileConfirmedFailed
        | ReconcileNotFound
        | ReconcileStillPending
    ),
) -> _ReconcileDisposition:
    """Pure mapping from adapter ReconcileOutcome to durable outbox update parameters."""
    if isinstance(outcome, ReconcileConfirmedSucceeded):
        ext_ref = outcome.external_ref_id or ob.external_ref_id
        receipt_json = dump_json(scrub_value(dict(outcome.data)))
        return _ReconcileDisposition("succeeded", ext_ref, None, receipt_json, "")
    if isinstance(outcome, ReconcileConfirmedFailed):
        return _ReconcileDisposition(
            "failed", ob.external_ref_id, outcome.error_code, None, outcome.message
        )
    if isinstance(outcome, ReconcileNotFound):
        return _ReconcileDisposition("failed", ob.external_ref_id, "not_found_external", None, "")
    return _ReconcileDisposition("outcome_unknown", ob.external_ref_id, "still_pending", None, "")


def _apply_reconcile_outcome(
    *,
    state: StateStore,
    ctx: _ReconcileContext,
    outcome: (
        ReconcileConfirmedSucceeded
        | ReconcileConfirmedFailed
        | ReconcileNotFound
        | ReconcileStillPending
    ),
    audit: AuditService | None,
) -> tuple[str, str | None, str, bool]:
    disp = _compute_reconcile_disposition(ctx.ob, outcome)
    next_attempts = ctx.ob.attempt_count + 1
    exhausted = False
    next_reconcile_ns: int | None = None
    if disp.new_state == "outcome_unknown":
        if next_attempts >= MAX_OUTBOX_RECONCILE_ATTEMPTS:
            exhausted = True
            next_reconcile_ns = None
        else:
            next_reconcile_ns = ctx.now_ns + next_outbox_reconcile_delay_ns(next_attempts)
    with state.begin_write() as uow:
        updated = uow.connectors.update_outbox_state(
            ctx.ob.outbox_id,
            state=disp.new_state,
            updated_at_ns=ctx.now_ns,
            external_ref_id=disp.external_ref_id,
            error_code=disp.error_code,
            receipt_redacted_json=disp.receipt_json,
            next_reconcile_at_ns=next_reconcile_ns,
            increment_attempt=True,
        )
        current = None if updated else uow.connectors.get_outbox(ctx.ob.outbox_id)
        final_state = current.state if current is not None else disp.new_state
        final_ext_ref = current.external_ref_id if current is not None else disp.external_ref_id
        if audit is not None:
            audit.record_in_uow(
                uow,
                AuditEventInput(
                    actor_id=ctx.actor_id,
                    action=f"connector.{ctx.connector_name}.reconcile",
                    resource=f"outbox:{ctx.ob.outbox_id}",
                    outcome="allowed",
                    reason_code=outcome.kind,
                    metadata={
                        "idempotency_key": ctx.idempotency_key,
                        "new_state": final_state,
                        "external_ref_id": final_ext_ref,
                    },
                ),
                now_ns=ctx.now_ns,
            )
        uow.commit()
    if current is not None:
        return current.state, current.external_ref_id, "already_terminal", False
    return disp.new_state, disp.external_ref_id, disp.detail, exhausted


async def reconcile_outbox_record(
    deps: OutboxReconcileDeps,
    *,
    target: OutboxCallTarget,
    idempotency_key: str,
    actor_id: str,
) -> OutboxReconcileResult:
    """Query-first reconcile() transitioning an outcome_unknown outbox row."""
    rec = target.rec
    with deps.state.begin_read() as ro:
        ob = ro.connectors.get_outbox_by_key(idempotency_key)
    if ob is None or ob.connector_id != rec.connector_id:
        raise NotFoundError(
            f"Outbox record for idempotency_key '{idempotency_key}' "
            f"not found on connector '{rec.name}'."
        )
    if ob.state in {"succeeded", "failed"}:
        return {
            "outbox_id": ob.outbox_id,
            "connector": rec.name,
            "idempotency_key": idempotency_key,
            "outcome": "already_terminal",
            "state": ob.state,
            "external_ref_id": ob.external_ref_id,
        }
    if target.in_flight_ids is not None and ob.outbox_id in target.in_flight_ids:
        raise PreconditionFailedError(
            f"Outbox '{ob.outbox_id}' is currently in flight; wait for dispatch to settle "
            "before reconciling.",
            hint="Retry reconciliation only after the in-flight call times out or terminates.",
        )

    outcome = await target.adapter.reconcile(
        target.cfg, idempotency_key, http=target.http, auth=target.auth
    )
    if isinstance(outcome, ReconcileUnsupported):
        now_ns = deps.clock.now_ns()
        with deps.state.begin_write() as uow:
            if ob.state == "outcome_unknown":
                uow.connectors.update_outbox_state(
                    ob.outbox_id,
                    state="outcome_unknown",
                    updated_at_ns=now_ns,
                    external_ref_id=ob.external_ref_id,
                    receipt_redacted_json=ob.receipt_redacted_json,
                    error_code="reconcile_unsupported",
                    next_reconcile_at_ns=None,
                    increment_attempt=True,
                )
            if deps.audit is not None:
                deps.audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action=f"connector.{rec.name}.reconcile",
                        resource=f"outbox:{ob.outbox_id}",
                        outcome="denied",
                        reason_code="reconcile_unsupported",
                        metadata={"idempotency_key": idempotency_key, "reason": outcome.reason},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        raise PreconditionFailedError(
            outcome.reason or f"Connector '{rec.name}' does not support reconcile().",
            hint="Verify external state manually and resolve via Board governance.",
        )

    new_state, ext_ref, detail, exhausted = _apply_reconcile_outcome(
        state=deps.state,
        ctx=_ReconcileContext(
            ob=ob,
            connector_name=rec.name,
            idempotency_key=idempotency_key,
            actor_id=actor_id,
            now_ns=deps.clock.now_ns(),
        ),
        outcome=outcome,
        audit=deps.audit,
    )
    return {
        "outbox_id": ob.outbox_id,
        "connector": rec.name,
        "idempotency_key": idempotency_key,
        "outcome": outcome.kind,
        "state": new_state,
        "external_ref_id": ext_ref,
        "detail": detail,
        "exhausted": exhausted,
    }
