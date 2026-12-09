"""Stateless :8000 JSON Action routes (/v1/actions, /v1/actions/{action}, /v1/actions/call)."""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionDispatcher,
    DeliveryBudgetEnforcer,
    PauseGuard,
    ShiftPrincipal,
)
from sourdough.foundation.errors import (
    PausedError,
    SourdoughError,
    UnauthorizedError,
    teaching_refusal,
)
from sourdough.foundation.telemetry import current_trace_id
from sourdough.runtime.proxy.body import read_json_object
from sourdough.runtime.proxy.tokens import ShiftTokenRegistry

MAX_ACTION_BODY_BYTES = 1024 * 1024


def extract_bearer_token(request: Request) -> str:
    """Extract raw Bearer token from Authorization header."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise UnauthorizedError("Missing or malformed Bearer Authorization header.")
    return token.strip()


def authenticate_shift(
    request: Request,
    tokens: ShiftTokenRegistry,
    pause_guard: PauseGuard | None,
) -> ShiftPrincipal:
    """Verify ShiftToken and enforce Operational Pause fail-closed."""
    principal = tokens.verify(extract_bearer_token(request))
    if pause_guard is not None:
        paused = pause_guard.is_paused(agent_id=principal.agent_id)
        if paused is not None:
            raise PausedError(
                f"Operational Pause active on scope '{paused.scope}': {paused.reason}",
                hint="Wait for Board to release the Operational Pause.",
            )
    return principal


def error_response(
    exc: SourdoughError,
    *,
    delivery_budget: DeliveryBudgetEnforcer | None = None,
) -> JSONResponse:
    payload = exc.to_action_error_payload(trace_id=current_trace_id())
    if delivery_budget is not None:
        payload = delivery_budget.apply_error(payload)
    return JSONResponse(payload, status_code=exc.status_code)


async def handle_list_actions(
    request: Request,
    *,
    tokens: ShiftTokenRegistry,
    pause_guard: PauseGuard | None,
    dispatcher: ActionDispatcher,
    delivery_budget: DeliveryBudgetEnforcer | None = None,
) -> JSONResponse:
    try:
        principal = authenticate_shift(request, tokens, pause_guard)
        query = request.query_params.get("q")
        namespace = request.query_params.get("namespace")
        items = await dispatcher.list_actions(
            f"agent:{principal.agent_id}", query=query, namespace=namespace
        )
        envelope: dict[str, Any] = {
            "ok": True,
            "data": {
                "actions": [
                    {
                        "name": a.name,
                        "namespace": a.namespace,
                        "summary": a.summary,
                        "mutating": a.mutating,
                        "supports_dry_run": a.supports_dry_run,
                    }
                    for a in items
                ]
            },
            "meta": {"trace_id": current_trace_id()},
        }
        if delivery_budget is not None:
            envelope = delivery_budget.apply_success(
                envelope,
                mutating=False,
                actor_id=f"agent:{principal.agent_id}",
                shift_id=principal.shift_id,
                action="actions.list",
            )
        return JSONResponse(envelope)
    except SourdoughError as exc:
        return error_response(exc, delivery_budget=delivery_budget)


async def handle_describe_action(
    request: Request,
    *,
    tokens: ShiftTokenRegistry,
    pause_guard: PauseGuard | None,
    dispatcher: ActionDispatcher,
    delivery_budget: DeliveryBudgetEnforcer | None = None,
) -> JSONResponse:
    try:
        principal = authenticate_shift(request, tokens, pause_guard)
        action = str(request.path_params["action"])
        desc = await dispatcher.describe_action(f"agent:{principal.agent_id}", action)
        envelope: dict[str, Any] = {
            "ok": True,
            "action": desc.name,
            "data": {
                "name": desc.name,
                "namespace": desc.namespace,
                "summary": desc.summary,
                "input_schema": dict(desc.input_schema),
                "mutating": desc.mutating,
                "supports_dry_run": desc.supports_dry_run,
            },
            "meta": {"trace_id": current_trace_id()},
        }
        if delivery_budget is not None:
            envelope = delivery_budget.apply_success(
                envelope,
                mutating=False,
                actor_id=f"agent:{principal.agent_id}",
                shift_id=principal.shift_id,
                action=f"actions.describe:{desc.name}",
            )
        return JSONResponse(envelope)
    except SourdoughError as exc:
        return error_response(exc, delivery_budget=delivery_budget)


async def handle_call_action(
    request: Request,
    *,
    tokens: ShiftTokenRegistry,
    pause_guard: PauseGuard | None,
    dispatcher: ActionDispatcher,
    delivery_budget: DeliveryBudgetEnforcer | None = None,
) -> JSONResponse:
    try:
        principal = authenticate_shift(request, tokens, pause_guard)
        body = await read_json_object(
            request, max_bytes=MAX_ACTION_BODY_BYTES, label="Action request body"
        )
        raw_action = body.get("action")
        if not isinstance(raw_action, str) or not raw_action.strip():
            raise teaching_refusal("action", "required non-empty string", "an action name string")
        raw_args = body.get("args")
        args: Any = {} if raw_args is None else raw_args
        if not isinstance(args, dict):
            raise teaching_refusal("args", "type constraint", "a JSON object")
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            raise teaching_refusal("dry_run", "type constraint", "a boolean (true or false)")
        raw_approval = body.get("approval_id")
        if raw_approval is not None and not isinstance(raw_approval, str):
            raise teaching_refusal("approval_id", "type constraint", "a string approval ID")
        approval_id = raw_approval.strip() if isinstance(raw_approval, str) else None

        result = await dispatcher.call_action(
            ActionCallRequest(
                actor_id=f"agent:{principal.agent_id}",
                action=raw_action,
                args=args,
                shift_id=principal.shift_id,
                fencing_token=principal.fencing_token,
                idempotency_key=(
                    str(body["idempotency_key"]) if body.get("idempotency_key") else None
                ),
                dry_run=dry_run,
                trace_id=current_trace_id(),
                trigger_loop_depth=principal.trigger_loop_depth,
                correlation_id=principal.correlation_id,
                causation_id=principal.causation_id,
                approval_id=approval_id or None,
            )
        )
        meta: dict[str, Any] = {
            "trace_id": result.trace_id or current_trace_id(),
            "truncated": result.truncated,
        }
        if result.provenance is not None:
            meta["provenance"] = dict(result.provenance)
        for k, v in result.meta.items():
            meta.setdefault(k, v)
        envelope: dict[str, Any] = {
            "ok": True,
            "action": result.action,
            "data": dict(result.data),
            "meta": meta,
        }
        if delivery_budget is not None:
            envelope = delivery_budget.apply_success(
                envelope,
                mutating=result.mutating,
                actor_id=f"agent:{principal.agent_id}",
                shift_id=principal.shift_id,
                action=result.action,
            )
        return JSONResponse(envelope)
    except SourdoughError as exc:
        return error_response(exc, delivery_budget=delivery_budget)
