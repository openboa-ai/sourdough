"""ActionGateway: Fence -> Pause -> Policy -> Repeat Guard -> Traces -> Core & Dynamic Actions."""

from __future__ import annotations

import difflib
import threading
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, TypedDict, Unpack

import structlog

from sourdough.company.governance import (
    ActionCandidate,
    ApprovalRequestInput,
    ApprovalService,
    AuditEventInput,
    AuditService,
    OperationalPauseService,
    PolicyService,
    compute_args_hash,
    serialize_approval_record,
)
from sourdough.company.handlers import ActionSpec
from sourdough.foundation.contracts.execution import ShiftActionSummary, ShiftActionTrace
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
from sourdough.foundation.json_codec import JsonMapping, JsonObject, dump_json, json_dict
from sourdough.foundation.telemetry import current_trace_id

DEFAULT_REPEAT_THRESHOLD = 3
MAX_TRACED_ACTIONS_PER_SHIFT = 128
_HOOK_BOUNDARY_ERRORS = (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError, TypeError)


class DynamicConnectorBridge(Protocol):
    """Optional bridge supplying runtime-discovered connector.list & connector.<name>.* actions."""

    def list_connector_descriptors(self) -> Sequence[ActionDescriptor]: ...

    def list_connector_candidates(
        self,
    ) -> Sequence[tuple[ActionDescriptor, str | None, JsonMapping]]: ...

    def resolve_connector_action(
        self, action: str, *, args: JsonMapping | None = None
    ) -> tuple[ActionDescriptor, str, JsonMapping] | None: ...

    async def invoke_connector_action(self, request: ActionCallRequest) -> JsonMapping: ...


class _ToolRepeatGuard:
    """Per-shift consecutive identical (action, canonical_args) loop detector."""

    def __init__(self, threshold: int = DEFAULT_REPEAT_THRESHOLD) -> None:
        self._threshold = threshold
        self._lock = threading.Lock()
        self._state: dict[str, tuple[str, int]] = {}

    def check_and_record(self, shift_id: str | None, action: str, args: JsonMapping) -> None:
        if not shift_id:
            return
        fingerprint = f"{action}:{dump_json(dict(args), sort_keys=True, ensure_ascii=False)}"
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


@dataclass(slots=True)
class _ShiftActionBucket:
    traces: deque[ShiftActionTrace] = field(
        default_factory=lambda: deque(maxlen=MAX_TRACED_ACTIONS_PER_SHIFT)
    )
    total_actions: int = 0
    mutating_actions: int = 0
    denied_actions: int = 0
    omitted_actions: int = 0


class _ShiftActionRecorder:
    """Thread-safe per-shift ActionGateway recorder with permanent monotonic counters."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, _ShiftActionBucket] = {}

    def record(self, shift_id: str | None, trace: ShiftActionTrace) -> None:
        if not shift_id:
            return
        with self._lock:
            bucket = self._buckets.setdefault(shift_id, _ShiftActionBucket())
            if len(bucket.traces) >= MAX_TRACED_ACTIONS_PER_SHIFT:
                bucket.omitted_actions += 1
            bucket.traces.append(trace)
            bucket.total_actions += 1
            if trace.mutating and trace.outcome == "allowed":
                bucket.mutating_actions += 1
            if trace.outcome == "denied":
                bucket.denied_actions += 1

    def get_shift_actions(self, shift_id: str) -> tuple[ShiftActionTrace, ...]:
        with self._lock:
            bucket = self._buckets.get(shift_id)
            return tuple(bucket.traces) if bucket is not None else ()

    def get_shift_summary(self, shift_id: str) -> ShiftActionSummary:
        with self._lock:
            bucket = self._buckets.get(shift_id)
            if bucket is None:
                return ShiftActionSummary()
            return ShiftActionSummary(
                traces=tuple(bucket.traces),
                total_actions=bucket.total_actions,
                mutating_actions=bucket.mutating_actions,
                denied_actions=bucket.denied_actions,
                omitted_actions=bucket.omitted_actions,
            )

    def clear_shift(self, shift_id: str) -> None:
        with self._lock:
            self._buckets.pop(shift_id, None)


def _extract_agent_id(actor_id: str) -> str | None:
    return actor_id.removeprefix("agent:") if actor_id.startswith("agent:") else None


def _is_board_read_only_call(
    request: ActionCallRequest, spec: ActionSpec | None, *, is_board: bool
) -> bool:
    """Permit non-mutating Core reads for Board actors during Operational Pause."""
    if not is_board or spec is None:
        return False
    if not spec.descriptor.mutating:
        return True
    if spec.is_read_only_fn is not None:
        return bool(spec.is_read_only_fn(request.args))
    return False


def _extract_connector_name(action: str, args: JsonMapping | None = None) -> str | None:
    if action == "connector.view":
        raw = args.get("connector_name") if isinstance(args, Mapping) else None
        return raw.strip() if isinstance(raw, str) and raw.strip() else None
    if action.startswith("connector.") and action != "connector.list":
        parts = action.split(".")
        return parts[1] if len(parts) >= 3 else None
    return None


def _resolve_result_provenance(request: ActionCallRequest, data: JsonMapping) -> JsonObject | None:
    """Resolve top-level meta.provenance for connector actions, connector views & artifact reads."""
    conn_name = _extract_connector_name(request.action, request.args)
    if conn_name is not None:
        return {"trust": "untrusted_external", "source": f"connector:{conn_name}"}
    raw_prov = data.get("provenance")
    if isinstance(raw_prov, Mapping):
        return json_dict(raw_prov)
    if data.get("trust") == "untrusted_external" and isinstance(data.get("source"), str):
        prov: JsonObject = {"trust": "untrusted_external", "source": data["source"]}
        raw_sources = data.get("sources")
        if isinstance(raw_sources, list):
            prov["sources"] = list(raw_sources)
        return prov
    return None


@dataclass(frozen=True, slots=True)
class ActionGatewayHooks:
    """Optional audit, approval, budget-notice & live action observer hooks."""

    audit: AuditService | None = None
    on_shift_action: Callable[[str, str, ShiftActionTrace], object] | None = None
    approvals: ApprovalService | None = None
    budget_notice_provider: Callable[[str, str | None], JsonMapping | None] | None = None


class ActionGatewayOptions(TypedDict, total=False):
    """Optional bridge, fencing, repeat-guard, and hook configuration for ActionGateway."""

    connector_bridge: DynamicConnectorBridge | None
    fencing_validator: Callable[[str, int], None] | None
    repeat_threshold: int
    hooks: ActionGatewayHooks | None


@dataclass(frozen=True, slots=True)
class _AuthorizedDispatchSpec:
    descriptor: ActionDescriptor
    resource: str
    context: JsonMapping
    handler: Callable[[ActionCallRequest], Awaitable[JsonMapping]]
    mutating: bool | None = None


class ActionGateway:
    """Unified ActionDispatcher serving :8000 sandbox_proxy and :8080 admin_ingress."""

    def __init__(
        self,
        *,
        catalog: Mapping[str, ActionSpec],
        policies: PolicyService,
        pause: OperationalPauseService,
        **opts: Unpack[ActionGatewayOptions],
    ) -> None:
        h = opts.get("hooks") or ActionGatewayHooks()
        self._catalog = dict(catalog)
        self._policies = policies
        self._pause = pause
        self._connectors = opts.get("connector_bridge")
        self._fencing_validator = opts.get("fencing_validator")
        self._repeat_guard = _ToolRepeatGuard(
            threshold=opts.get("repeat_threshold", DEFAULT_REPEAT_THRESHOLD)
        )
        self._action_recorder = _ShiftActionRecorder()
        self._on_shift_action: Callable[[str, str, ShiftActionTrace], object] | None = (
            h.on_shift_action
        )
        self._audit: AuditService | None = h.audit
        self._approvals: ApprovalService | None = h.approvals
        self._budget_notice_provider = h.budget_notice_provider

    def _record_shift_action(self, request: ActionCallRequest, trace: ShiftActionTrace) -> None:
        self._action_recorder.record(request.shift_id, trace)
        if request.shift_id and self._on_shift_action is not None:
            agent_id = _extract_agent_id(request.actor_id) or request.actor_id
            try:
                self._on_shift_action(agent_id, request.shift_id, trace)
            except _HOOK_BOUNDARY_ERRORS as exc:
                structlog.get_logger().warning(
                    "shift_action_observer_failed",
                    shift_id=request.shift_id,
                    action=trace.action,
                    error=str(exc),
                )

    def get_shift_actions(self, shift_id: str) -> tuple[ShiftActionTrace, ...]:
        """Return bounded action traces observed during shift_id."""
        return self._action_recorder.get_shift_actions(shift_id)

    def get_shift_action_summary(self, shift_id: str) -> ShiftActionSummary:
        """Return permanent shift-wide action counters plus bounded action trace window."""
        return self._action_recorder.get_shift_summary(shift_id)

    def clear_shift(self, shift_id: str) -> None:
        """Reset intra-shift tool-repeat and action-trace tracking on shift settlement."""
        self._repeat_guard.clear_shift(shift_id)
        self._action_recorder.clear_shift(shift_id)

    def _all_candidates(self) -> tuple[list[ActionDescriptor], list[ActionCandidate]]:
        by_name: dict[str, ActionDescriptor] = {
            spec.descriptor.name: spec.descriptor for spec in self._catalog.values()
        }
        candidates: list[ActionCandidate] = [
            ActionCandidate(action=spec.descriptor.name) for spec in self._catalog.values()
        ]
        if self._connectors is not None:
            for desc, resource, ctx in self._connectors.list_connector_candidates():
                by_name.setdefault(desc.name, desc)
                candidates.append(ActionCandidate(action=desc.name, resource=resource, context=ctx))
        descs = sorted(by_name.values(), key=lambda d: d.name)
        return descs, candidates

    def _authorized_names(self, actor_id: str) -> list[str]:
        _, candidates = self._all_candidates()
        allowed = self._policies.filter_authorized_candidates(actor_id, candidates)
        return sorted({c.action for c in allowed})

    def _fuzzy_unknown_error(self, actor_id: str, action: str) -> NotFoundError:
        if action.startswith("collab."):
            return NotFoundError(
                f"Unknown action '{action}'.",
                hint=(
                    f"Action '{action}' was removed in the Work-Centric OS; "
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
        descs, candidates = self._all_candidates()
        allowed = {
            c.action for c in self._policies.filter_authorized_candidates(actor_id, candidates)
        }
        q = query.strip().lower() if query else None
        out: list[ActionDescriptor] = []
        for desc in descs:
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

    def _resolve_budget_meta(self, request: ActionCallRequest) -> JsonObject:
        if self._budget_notice_provider is None:
            return {}
        try:
            notice = self._budget_notice_provider(request.actor_id, request.shift_id)
        except _HOOK_BOUNDARY_ERRORS as exc:
            structlog.get_logger().warning("budget_notice_provider_failed", error=str(exc))
            return {}
        return {"budget_notice": dict(notice)} if notice else {}

    async def _authorize_or_request_approval(
        self,
        request: ActionCallRequest,
        *,
        resource: str,
        context: JsonMapping,
    ) -> tuple[ActionCallResult | None, str | None]:
        decision = self._policies.authorize(
            actor_id=request.actor_id,
            action=request.action,
            resource=resource,
            context=context,
            shift_id=request.shift_id,
            record_audit=True,
        )
        if decision.allowed:
            return None, None
        if not decision.requires_approval:
            raise PolicyDeniedError(
                f"Actor '{request.actor_id}' denied '{request.action}' on '{resource}' "
                f"({decision.reason_code}).",
                hint="Inspect active policy bindings or request scoped delegation from Board.",
            )
        if request.action == "config.stage_patch":
            # config.stage_patch itself validates patches and creates a Board-required approval.
            return None, None
        if self._approvals is None:
            raise PolicyDeniedError(
                f"Action '{request.action}' on '{resource}' requires approval "
                "(approval service not configured).",
                hint="Configure ApprovalService or request an unconditional allow grant.",
            )
        args_hash = compute_args_hash(request.action, resource, request.args)
        if request.dry_run:
            return (
                ActionCallResult(
                    action=request.action,
                    data={
                        "status": "approval_required",
                        "dry_run": True,
                        "action": request.action,
                        "resource": resource,
                        "args_hash": args_hash,
                    },
                    trace_id=request.trace_id or current_trace_id(),
                    mutating=False,
                    meta=self._resolve_budget_meta(request),
                ),
                None,
            )
        consumed = self._approvals.consume_approved(
            approval_id=request.approval_id,
            requester_id=request.actor_id,
            action=request.action,
            resource=resource,
            args_hash=args_hash,
        )
        if consumed is not None:
            return None, consumed.approval_id
        if request.approval_id:
            if self._audit is not None:
                self._audit.record(
                    AuditEventInput(
                        actor_id=request.actor_id,
                        action=request.action,
                        resource=resource,
                        outcome="denied",
                        reason_code="approval_invalid_or_consumed",
                        shift_id=request.shift_id,
                        metadata={"approval_id": request.approval_id},
                    )
                )
            raise PolicyDeniedError(
                f"Approval '{request.approval_id}' is missing, expired, mismatched, "
                "or already consumed.",
                hint="Request a fresh approval matching the exact action, resource, and args.",
            )
        rec, deduped = await self._approvals.request_approval(
            ApprovalRequestInput(
                requester_id=request.actor_id,
                action=request.action,
                resource=resource,
                args=request.args,
            )
        )
        return (
            ActionCallResult(
                action=request.action,
                data={
                    "status": "pending_approval",
                    "approval_id": rec.approval_id,
                    "deduplicated": deduped,
                    "action": rec.action,
                    "resource": rec.resource,
                    "args_hash": rec.args_hash,
                    "expires_at_ns": rec.expires_at_ns,
                    "approval": serialize_approval_record(rec),
                },
                trace_id=request.trace_id or current_trace_id(),
                mutating=False,
                meta=self._resolve_budget_meta(request),
            ),
            None,
        )

    def _mark_consumed_failed(self, approval_id: str | None, error: str) -> None:
        if approval_id is not None and self._approvals is not None:
            self._approvals.record_consumed_outcome(approval_id, succeeded=False, error=error)

    async def _run_authorized(
        self,
        request: ActionCallRequest,
        spec: _AuthorizedDispatchSpec,
    ) -> ActionCallResult:
        eff_mutating = (
            spec.descriptor.mutating if spec.mutating is None else spec.mutating
        ) and not request.dry_run
        consumed_approval_id: str | None = None
        try:
            pending_result, consumed_approval_id = await self._authorize_or_request_approval(
                request, resource=spec.resource, context=spec.context
            )
            if pending_result is not None:
                self._record_shift_action(
                    request,
                    ShiftActionTrace(
                        action=request.action,
                        mutating=False,
                        outcome="allowed",
                        resource=spec.resource,
                    ),
                )
                return pending_result
            self._repeat_guard.check_and_record(request.shift_id, request.action, request.args)
            data = await spec.handler(request)
        except (PolicyDeniedError, ThrashingDetectedError) as exc:
            self._mark_consumed_failed(consumed_approval_id, exc.message)
            if isinstance(exc, ThrashingDetectedError) and self._audit is not None:
                self._audit.record(
                    AuditEventInput(
                        actor_id=request.actor_id,
                        action=request.action,
                        resource=spec.resource,
                        outcome="denied",
                        reason_code="thrashing_detected",
                        shift_id=request.shift_id,
                    )
                )
            self._record_shift_action(
                request,
                ShiftActionTrace(
                    action=request.action,
                    mutating=eff_mutating,
                    outcome="denied",
                    error_code=exc.code.value,
                    resource=spec.resource,
                ),
            )
            raise
        except SourdoughError as exc:
            self._mark_consumed_failed(consumed_approval_id, exc.message)
            conn_name = _extract_connector_name(request.action, request.args)
            if conn_name is not None:
                exc.with_provenance(
                    {"trust": "untrusted_external", "source": f"connector:{conn_name}"}
                )
            self._record_shift_action(
                request,
                ShiftActionTrace(
                    action=request.action,
                    mutating=eff_mutating,
                    outcome="error",
                    error_code=exc.code.value,
                    resource=spec.resource,
                ),
            )
            raise
        except Exception as exc:
            self._mark_consumed_failed(consumed_approval_id, type(exc).__name__)
            raise
        if consumed_approval_id is not None and self._approvals is not None:
            self._approvals.record_consumed_outcome(consumed_approval_id, succeeded=True)
        self._record_shift_action(
            request,
            ShiftActionTrace(
                action=request.action,
                mutating=eff_mutating,
                outcome="allowed",
                resource=spec.resource,
            ),
        )
        return ActionCallResult(
            action=request.action,
            data=data,
            trace_id=request.trace_id or current_trace_id(),
            mutating=eff_mutating,
            provenance=_resolve_result_provenance(request, data),
            meta=self._resolve_budget_meta(request),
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
            is_ro = spec.is_read_only_fn is not None and bool(spec.is_read_only_fn(request.args))
            return await self._run_authorized(
                request,
                _AuthorizedDispatchSpec(
                    descriptor=spec.descriptor,
                    resource=resource,
                    context=context,
                    handler=spec.handler,
                    mutating=spec.descriptor.mutating and not is_ro,
                ),
            )

        if self._connectors is not None:
            resolved = self._connectors.resolve_connector_action(request.action, args=request.args)
            if resolved is not None:
                desc, resource, context = resolved
                return await self._run_authorized(
                    request,
                    _AuthorizedDispatchSpec(
                        descriptor=desc,
                        resource=resource,
                        context=context,
                        handler=self._connectors.invoke_connector_action,
                    ),
                )

        raise self._fuzzy_unknown_error(request.actor_id, request.action)
