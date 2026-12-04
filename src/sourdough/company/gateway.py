"""ActionGateway: Pause -> Policy -> Tool-Repeat Guard -> 27 Core & Dynamic Actions."""

from __future__ import annotations

import difflib
import json
import threading
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from sourdough.company.access import PolicyService
from sourdough.company.handlers import ActionSpec
from sourdough.company.pause import OperationalPauseService
from sourdough.foundation.contracts.proxy import (
    ActionCallRequest,
    ActionCallResult,
    ActionDescriptor,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PausedError,
    PolicyDeniedError,
    ThrashingDetectedError,
)
from sourdough.foundation.telemetry import current_trace_id

DEFAULT_REPEAT_THRESHOLD = 3


class DynamicConnectorBridge(Protocol):
    """Optional bridge supplying runtime-discovered connector.list & connector.<name>.* actions."""

    def list_connector_descriptors(self) -> Sequence[ActionDescriptor]: ...

    def resolve_connector_action(
        self, action: str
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


def _extract_agent_id(actor_id: str) -> str | None:
    return actor_id.removeprefix("agent:") if actor_id.startswith("agent:") else None


def _is_board_actor(actor_id: str) -> bool:
    return actor_id == "board" or actor_id.startswith("board:")


def _is_board_read_only_call(request: ActionCallRequest, spec: ActionSpec | None) -> bool:
    """Permit non-mutating Core reads for Board actors during Operational Pause (REQ-UI-01)."""
    if not _is_board_actor(request.actor_id) or spec is None:
        return False
    if not spec.descriptor.mutating:
        return True
    if request.action == "ledger.accounts":
        mode = str(request.args.get("mode") or "list").strip().lower()
        return mode == "list"
    return False


def _extract_connector_name(action: str) -> str | None:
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
        repeat_threshold: int = DEFAULT_REPEAT_THRESHOLD,
    ) -> None:
        self._catalog = dict(catalog)
        self._policies = policies
        self._pause = pause
        self._connectors = connector_bridge
        self._repeat_guard = _ToolRepeatGuard(threshold=repeat_threshold)

    def clear_shift(self, shift_id: str) -> None:
        """Reset intra-shift tool-repeat tracking on shift settlement."""
        self._repeat_guard.clear_shift(shift_id)

    def _all_descriptors(self) -> list[ActionDescriptor]:
        items = [spec.descriptor for spec in self._catalog.values()]
        if self._connectors is not None:
            items.extend(self._connectors.list_connector_descriptors())
        return sorted(items, key=lambda d: d.name)

    def _authorized_names(self, actor_id: str) -> list[str]:
        all_names = [d.name for d in self._all_descriptors()]
        return self._policies.filter_authorized_actions(actor_id, all_names)

    def _fuzzy_unknown_error(self, actor_id: str, action: str) -> NotFoundError:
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

    async def call_action(self, request: ActionCallRequest) -> ActionCallResult:
        """Admission pipeline: Pause -> Lookup -> Policy -> Repeat Guard -> Execute."""
        spec = self._catalog.get(request.action)
        conn_name = _extract_connector_name(request.action)
        paused = self._pause.is_paused(
            agent_id=_extract_agent_id(request.actor_id),
            connector_name=conn_name,
        )
        if paused is not None and not _is_board_read_only_call(request, spec):
            raise PausedError(
                f"Operation halted by Operational Pause ({paused.scope}): {paused.reason}",
                hint="Wait for Board operator to resume operational pause.",
            )

        if spec is not None:
            resource = spec.resource_fn(request) if spec.resource_fn else "*"
            context = spec.context_fn(request) if spec.context_fn else {}
            self._policies.require_allowed(
                actor_id=request.actor_id,
                action=request.action,
                resource=resource,
                context=context,
                shift_id=request.shift_id,
            )
            self._repeat_guard.check_and_record(request.shift_id, request.action, request.args)
            data = await spec.handler(request)
            return ActionCallResult(
                action=request.action,
                data=data,
                trace_id=request.trace_id or current_trace_id(),
            )

        if self._connectors is not None:
            resolved = self._connectors.resolve_connector_action(request.action)
            if resolved is not None:
                _, resource, context = resolved
                self._policies.require_allowed(
                    actor_id=request.actor_id,
                    action=request.action,
                    resource=resource,
                    context=context,
                    shift_id=request.shift_id,
                )
                self._repeat_guard.check_and_record(request.shift_id, request.action, request.args)
                data = await self._connectors.invoke_connector_action(request)
                return ActionCallResult(
                    action=request.action,
                    data=data,
                    trace_id=request.trace_id or current_trace_id(),
                )

        raise self._fuzzy_unknown_error(request.actor_id, request.action)
