"""ActionGateway: Fence -> Pause -> Policy -> Repeat Guard -> Traces -> Core & Dynamic Actions."""

from __future__ import annotations

import difflib
import json
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol

import structlog

from sourdough.company.access import PolicyService
from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.handlers import ActionSpec
from sourdough.company.pause import OperationalPauseService
from sourdough.foundation.contracts.execution import ShiftActionTrace
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionCallResult,
    ActionDescriptor,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PausedError,
    PolicyDeniedError,
    ShiftFencedError,
    SourdoughError,
    ThrashingDetectedError,
)
from sourdough.foundation.telemetry import current_trace_id

DEFAULT_REPEAT_THRESHOLD = 3
MAX_TRACED_ACTIONS_PER_SHIFT = 128


class DynamicConnectorBridge(Protocol):
    """Optional bridge supplying runtime-discovered connector.list & connector.<name>.* actions."""

    def list_connector_descriptors(self) -> Sequence[ActionDescriptor]: ...

    def resolve_connector_action(
        self, action: str, *, args: Mapping[str, Any] | None = None
    ) -> tuple[ActionDescriptor, str, Mapping[str, Any]] | None: ...

    async def invoke_connector_action(self, request: ActionCallRequest) -> Mapping[str, Any]: ...


class _ToolRepeatGuard:
    """Per-shift consecutive identical (action, canonical_args) loop detector (ADR-20)."""

    def __init__(self, threshold: int = DEFAULT_REPEAT_THRESHOLD) -> None:
        self._threshold = threshold
        self._lock = threading.Lock()
        self._state: dict[str, tuple[str, int]] = {}

    def check_and_record(self, shift_id: str | None, action: str, args: Mapping[str, Any]) -> None:
        if not shift_id:
            return
        fingerprint = f"{action}:{json.dumps(dict(args), sort_keys=True, ensure_ascii=False)}"
        with self._lock:
            prev_fp, count = self._state.get(shift_id, ("", 0))
            next_count = count + 1 if prev_fp == fingerprint else 1
            self._state[shift_id] = (fingerprint, next_count)
        if next_count >= self._threshold:
            raise ThrashingDetectedError(
                f"Repeated identical call '{action}' {next_count} consecutive times in shift "
                f"'{shift_id}' (thrashing_detected).",
                hint="Inspect the previous response, vary parameters, or exit cleanly.",
            )

    def clear_shift(self, shift_id: str) -> None:
        with self._lock:
            self._state.pop(shift_id, None)


class _ShiftActionRecorder:
    """Thread-safe per-shift ActionGateway invocation recorder for ShiftReceipt (ADR-36)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, list[ShiftActionTrace]] = {}

    def record(self, shift_id: str | None, trace: ShiftActionTrace) -> None:
        if not shift_id:
            return
        with self._lock:
            items = self._records.setdefault(shift_id, [])
            if len(items) < MAX_TRACED_ACTIONS_PER_SHIFT:
                items.append(trace)

    def get_shift_actions(self, shift_id: str) -> tuple[ShiftActionTrace, ...]:
        with self._lock:
            return tuple(self._records.get(shift_id, ()))

    def clear_shift(self, shift_id: str) -> None:
        with self._lock:
            self._records.pop(shift_id, None)


def _extract_agent_id(actor_id: str) -> str | None:
    return actor_id.removeprefix("agent:") if actor_id.startswith("agent:") else None


def _is_board_read_only_call(
    request: ActionCallRequest, spec: ActionSpec | None, *, is_board: bool
) -> bool:
    """Permit non-mutating Core reads for Board actors during Operational Pause (REQ-UI-01)."""
    if not is_board or spec is None:
        return False
    if not spec.descriptor.mutating:
        return True
    if spec.is_read_only_fn is not None:
        return bool(spec.is_read_only_fn(request.args))
    return False


def _extract_connector_name(action: str, args: Mapping[str, Any] | None = None) -> str | None:
    if action == "connector.view":
        raw = args.get("connector_name") if isinstance(args, Mapping) else None
        return raw.strip() if isinstance(raw, str) and raw.strip() else None
    if action.startswith("connector.") and action != "connector.list":
        parts = action.split(".")
        return parts[1] if len(parts) >= 3 else None
    return None


class ActionGateway:
    """Unified ActionDispatcher serving :8000 sandbox_proxy and :8080 admin_ingress."""

    def __init__(
        self,
        *,
        catalog: Mapping[str, ActionSpec],
        policies: PolicyService,
        pause: OperationalPauseService,
        connector_bridge: DynamicConnectorBridge | None = None,
        fencing_validator: Callable[[str, int], None] | None = None,
        repeat_threshold: int = DEFAULT_REPEAT_THRESHOLD,
    ) -> None:
        self._catalog = dict(catalog)
        self._policies = policies
        self._pause = pause
        self._connectors = connector_bridge
        self._fencing_validator = fencing_validator
        self._repeat_guard = _ToolRepeatGuard(threshold=repeat_threshold)
        self._action_recorder = _ShiftActionRecorder()
        self._on_shift_action: Callable[[str, str, ShiftActionTrace], object] | None = None
        self._audit: AuditService | None = None

    def set_audit_service(self, audit: AuditService | None) -> None:
        """Attach optional AuditService for recording ThrashingDetectedError denials."""
        self._audit = audit

    def set_on_shift_action(
        self, callback: Callable[[str, str, ShiftActionTrace], object] | None
    ) -> None:
        """Attach an optional live progress observer for recorded shift actions."""
        self._on_shift_action = callback

    def _record_shift_action(self, request: ActionCallRequest, trace: ShiftActionTrace) -> None:
        self._action_recorder.record(request.shift_id, trace)
        if request.shift_id and self._on_shift_action is not None:
            agent_id = _extract_agent_id(request.actor_id) or request.actor_id
            try:
                self._on_shift_action(agent_id, request.shift_id, trace)
            except Exception as exc:
                structlog.get_logger().warning(
                    "shift_action_observer_failed",
                    shift_id=request.shift_id,
                    action=trace.action,
                    error=str(exc),
                )

    def get_shift_actions(self, shift_id: str) -> tuple[ShiftActionTrace, ...]:
        """Return ordered action traces observed during shift_id for ShiftReceipt (ADR-36)."""
        return self._action_recorder.get_shift_actions(shift_id)

    def clear_shift(self, shift_id: str) -> None:
        """Reset intra-shift tool-repeat and action-trace tracking on shift settlement."""
        self._repeat_guard.clear_shift(shift_id)
        self._action_recorder.clear_shift(shift_id)

    def _all_descriptors(self) -> list[ActionDescriptor]:
        items = [spec.descriptor for spec in self._catalog.values()]
        if self._connectors is not None:
            items.extend(self._connectors.list_connector_descriptors())
        return sorted(items, key=lambda d: d.name)

    def _authorized_names(self, actor_id: str) -> list[str]:
        all_names = [d.name for d in self._all_descriptors()]
        return self._policies.filter_authorized_actions(actor_id, all_names)

    def _fuzzy_unknown_error(self, actor_id: str, action: str) -> NotFoundError:
        if action.startswith("collab."):
            return NotFoundError(
                f"Unknown action '{action}'.",
                hint=(
                    f"Action '{action}' was removed in the Work-Centric OS (ADR-41); "
                    "use 'work.comment' on a work_id (run 'sd describe work.comment')."
                ),
            )
        authorized = self._authorized_names(actor_id)
        matches = difflib.get_close_matches(action, authorized, n=3, cutoff=0.5)
        if matches:
            hint = (
                f"Did you mean '{matches[0]}'? "
                f"Suggestions: {', '.join(matches)}. Run 'sd describe {matches[0]}'."
            )
        else:
            hint = "Run 'sd actions' to list your authorized actions."
        return NotFoundError(f"Unknown action '{action}'.", hint=hint)

    async def list_actions(
        self,
        actor_id: str,
        *,
        query: str | None = None,
        namespace: str | None = None,
    ) -> Sequence[ActionDescriptor]:
        allowed = set(self._authorized_names(actor_id))
        q = query.strip().lower() if query else None
        out: list[ActionDescriptor] = []
        for desc in self._all_descriptors():
            if desc.name not in allowed:
                continue
            if namespace and desc.namespace != namespace:
                continue
            if q and q not in desc.name.lower() and q not in desc.summary.lower():
                continue
            out.append(desc)
        return out

    async def describe_action(self, actor_id: str, action: str) -> ActionDescriptor:
        spec = self._catalog.get(action)
        desc: ActionDescriptor | None = spec.descriptor if spec is not None else None
        if desc is None and self._connectors is not None:
            resolved = self._connectors.resolve_connector_action(action)
            if resolved is not None:
                desc = resolved[0]
        if desc is None:
            raise self._fuzzy_unknown_error(actor_id, action)
        if action not in set(self._authorized_names(actor_id)):
            raise PolicyDeniedError(
                f"Actor '{actor_id}' is not authorized to inspect '{action}'.",
                hint="Run 'sd actions' to list authorized actions.",
            )
        return desc

    async def _run_authorized(
        self,
        request: ActionCallRequest,
        *,
        descriptor: ActionDescriptor,
        resource: str,
        context: Mapping[str, Any],
        handler: Callable[[ActionCallRequest], Awaitable[Mapping[str, Any]]],
    ) -> ActionCallResult:
        try:
            self._policies.require_allowed(
                actor_id=request.actor_id,
                action=request.action,
                resource=resource,
                context=context,
                shift_id=request.shift_id,
            )
            self._repeat_guard.check_and_record(request.shift_id, request.action, request.args)
            data = await handler(request)
        except (PolicyDeniedError, ThrashingDetectedError) as exc:
            if isinstance(exc, ThrashingDetectedError) and self._audit is not None:
                self._audit.record(
                    AuditEventInput(
                        actor_id=request.actor_id,
                        action=request.action,
                        resource=resource,
                        outcome="denied",
                        reason_code="thrashing_detected",
                        shift_id=request.shift_id,
                    )
                )
            self._record_shift_action(
                request,
                ShiftActionTrace(
                    action=request.action,
                    mutating=descriptor.mutating,
                    outcome="denied",
                    error_code=exc.code.value,
                    resource=resource,
                ),
            )
            raise
        except SourdoughError as exc:
            self._record_shift_action(
                request,
                ShiftActionTrace(
                    action=request.action,
                    mutating=descriptor.mutating,
                    outcome="error",
                    error_code=exc.code.value,
                    resource=resource,
                ),
            )
            raise
        self._record_shift_action(
            request,
            ShiftActionTrace(
                action=request.action,
                mutating=descriptor.mutating,
                outcome="allowed",
                resource=resource,
            ),
        )
        return ActionCallResult(
            action=request.action,
            data=data,
            trace_id=request.trace_id or current_trace_id(),
        )

    def _check_shift_fencing(self, request: ActionCallRequest, spec: ActionSpec | None) -> None:
        if self._fencing_validator is None or request.fencing_token is None:
            return
        agent_id = _extract_agent_id(request.actor_id)
        if not agent_id:
            return
        try:
            self._fencing_validator(agent_id, request.fencing_token)
        except ShiftFencedError as exc:
            self._action_recorder.record(
                request.shift_id,
                ShiftActionTrace(
                    action=request.action,
                    mutating=spec.descriptor.mutating if spec else True,
                    outcome="denied",
                    error_code=exc.code.value,
                ),
            )
            raise

    async def call_action(self, request: ActionCallRequest) -> ActionCallResult:
        """Admission pipeline: Fence -> Pause -> Lookup -> Policy -> Repeat -> Trace -> Execute."""
        spec = self._catalog.get(request.action)
        self._check_shift_fencing(request, spec)
        conn_name = _extract_connector_name(request.action, request.args)
        paused = self._pause.is_paused(
            agent_id=_extract_agent_id(request.actor_id),
            connector_name=conn_name,
        )
        if paused is not None and not _is_board_read_only_call(
            request, spec, is_board=self._policies.is_board_actor(request.actor_id)
        ):
            self._action_recorder.record(
                request.shift_id,
                ShiftActionTrace(
                    action=request.action,
                    mutating=spec.descriptor.mutating if spec else True,
                    outcome="denied",
                    error_code="paused",
                ),
            )
            raise PausedError(
                f"Operation halted by Operational Pause ({paused.scope}): {paused.reason}",
                hint="Wait for Board operator to resume operational pause.",
            )

        if spec is not None:
            resource = spec.resource_fn(request) if spec.resource_fn else "*"
            context = spec.context_fn(request) if spec.context_fn else {}
            return await self._run_authorized(
                request,
                descriptor=spec.descriptor,
                resource=resource,
                context=context,
                handler=spec.handler,
            )

        if self._connectors is not None:
            resolved = self._connectors.resolve_connector_action(request.action, args=request.args)
            if resolved is not None:
                desc, resource, context = resolved
                return await self._run_authorized(
                    request,
                    descriptor=desc,
                    resource=resource,
                    context=context,
                    handler=self._connectors.invoke_connector_action,
                )

        raise self._fuzzy_unknown_error(request.actor_id, request.action)
