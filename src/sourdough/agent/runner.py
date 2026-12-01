"""Single AgentRunner implementing foundation.contracts.Runner with canonical JSONL sessions.

Zero SQLite access, zero CompanyVault/secrets, zero direct external tool egress.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Mapping
from typing import Any

from ..errors import DomainRefused
from ..foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RunOutcome,
    RuntimeBinding,
)
from ..foundation.logging_utils import get_logger, log_scrubbed
from .adapters.protocol import (
    ShiftRequest,
    compute_stable_prefix_sha256,
    invoke_adapter_shift,
)
from .adapters.registry import AdapterRegistry, build_default_adapter_registry
from .desk import LocalDeskHandle
from .dreamer import DreamRunner
from .sessions import (
    make_memory_reference_message,
    record_session_turn,
    resolve_session_route,
)

_LOGGER = get_logger("agent.runner")


def build_shift_user_prompt(
    item: InboxItem,
    capabilities: CapabilityCatalog,
) -> str:
    """Format a deterministic, concise shift prompt from the InboxItem (including any batched events) and capabilities."""
    authorized_names = [cap.action for cap in capabilities.authorized]
    requestable = list(capabilities.requestable_actions)
    bundled = item.bundled_events
    if len(bundled) > 1:
        lines = [
            f"Inbox Batch: {len(bundled)} queued events claimed in one shift "
            f"(primary `{item.topic}`, priority tier {item.priority_tier})",
            f"- Primary Item ID: `{item.item_id}`",
            f"- Run ID: `{item.run_id}`",
            "",
            "### Bundled Events (handle all relevant items in this single shift)",
        ]
        for idx, ev in enumerate(bundled, start=1):
            ev_payload = json.dumps(
                dict(ev.get("payload") or {}), sort_keys=True, ensure_ascii=False
            )
            lines.append(
                f"{idx}. `{ev.get('topic')}` (priority {ev.get('priority_tier')}, "
                f"item `{ev.get('item_id')}`, event `{ev.get('event_id')}`, "
                f"resource `{ev.get('resource_ref') or 'company'}`, "
                f"correlation `{ev.get('correlation_id')}`) — {ev_payload}"
            )
        lines.extend(
            [
                "",
                "Authorized Gateway Actions: "
                + (", ".join(f"`{name}`" for name in authorized_names) or "(none)"),
            ]
        )
    else:
        payload_json = json.dumps(
            dict(item.payload), sort_keys=True, ensure_ascii=False
        )
        lines = [
            f"Inbox Event: `{item.topic}` (priority tier {item.priority_tier})",
            f"- Item ID: `{item.item_id}`",
            f"- Event ID: `{item.event_id}`",
            f"- Run ID: `{item.run_id}`",
            f"- Resource: `{item.resource_ref or 'company'}`",
            f"- Correlation ID: `{item.correlation_id}`",
            f"- Payload: {payload_json}",
            "",
            "Authorized Gateway Actions: "
            + (", ".join(f"`{name}`" for name in authorized_names) or "(none)"),
        ]
    if requestable:
        lines.append(
            "Requestable Actions (use `approval.create` with `approval_kind='permission'`): "
            + ", ".join(f"`{name}`" for name in requestable)
        )
    lines.extend(
        [
            "",
            "Follow your AGENTS.md and skills/<name>/SKILL.md procedures. "
            "Read current live state before mutating, keep work strictly inside authorized "
            "Gateway actions, and conclude concisely (stay quiet with no message if no update "
            "or escalation is warranted).",
        ]
    )
    return "\n".join(lines)


_compute_stable_prefix_sha256 = compute_stable_prefix_sha256


def _build_dynamic_suffix(
    item: InboxItem,
    capabilities: CapabilityCatalog,
    *,
    thread_key: str,
    route_mode: str,
) -> str:
    parts = [
        f"Active Shift Context: run_id={item.run_id} · thread={thread_key} · session_mode={route_mode}"
    ]
    if capabilities.requestable_actions:
        parts.append(
            "Requestable Actions: " + ", ".join(capabilities.requestable_actions)
        )
    return "\n".join(parts)


class AgentRunner:
    """Shift runner executing one InboxItem against a GatewayClient, DeskHandle, and canonical JSONL session."""

    _MAX_EARLY_INTERRUPTS = 256

    def __init__(
        self,
        *,
        registry: AdapterRegistry | None = None,
    ) -> None:
        self._registry = registry or build_default_adapter_registry()
        self._active_cancels: dict[str, threading.Event] = {}
        self._early_interrupts: dict[str, None] = {}
        self._lock = threading.Lock()

    @property
    def registry(self) -> AdapterRegistry:
        return self._registry

    def request_interrupt(self, run_id: str | None = None) -> int:
        """Signal cooperative interruption for one run_id or all active runs."""
        with self._lock:
            if run_id is not None:
                ev = self._active_cancels.get(run_id)
                if ev is not None:
                    ev.set()
                    return 1
                self._early_interrupts[run_id] = None
                while len(self._early_interrupts) > self._MAX_EARLY_INTERRUPTS:
                    oldest = next(iter(self._early_interrupts))
                    self._early_interrupts.pop(oldest, None)
                return 0
            count = 0
            for ev in self._active_cancels.values():
                ev.set()
                count += 1
            return count

    def run_item(
        self,
        item: InboxItem,
        gateway: GatewayClient,
        desk: DeskHandle,
        binding: RuntimeBinding,
        *,
        preempt_check: Callable[[], bool] | None = None,
    ) -> RunOutcome:
        cancel_event = threading.Event()
        with self._lock:
            self._active_cancels[item.run_id] = cancel_event
            if item.run_id in self._early_interrupts:
                self._early_interrupts.pop(item.run_id, None)
                cancel_event.set()

        try:
            if cancel_event.is_set():
                return RunOutcome(
                    status="interrupted",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                    error_code="paused",
                )
            if item.topic == "system:dream_due":
                return DreamRunner().run_dream_shift(
                    item=item,
                    desk=desk,
                    binding=binding,
                    adapter_registry=self._registry,
                    cancel_event=cancel_event,
                    preempt_check=preempt_check,
                )

            stable_prefix, _raw_prefix_hash = desk.materialize_prefix()
            mem_ctx_fn = getattr(desk, "materialize_memory_context", None)
            memory_context = str(mem_ctx_fn() or "") if callable(mem_ctx_fn) else ""
            capabilities = gateway.list_capabilities()
            stable_prefix_sha256 = _compute_stable_prefix_sha256(
                stable_prefix, capabilities
            )
            user_prompt = build_shift_user_prompt(item, capabilities)

            route = resolve_session_route(
                item,
                capabilities,
                binding,
                stable_prefix_sha256,
                desk.desk_root,
            )
            effective_prior_messages = (
                (make_memory_reference_message(memory_context), *route.prior_messages)
                if memory_context.strip()
                else route.prior_messages
            )
            dynamic_suffix = _build_dynamic_suffix(
                item,
                capabilities,
                thread_key=route.thread_key,
                route_mode=route.mode,
            )

            try:
                adapter = self._registry.resolve(binding.adapter)
            except DomainRefused as exc:
                return RunOutcome(
                    status="fatal_error",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                    error_code=str(exc),
                    stable_prefix_sha256=stable_prefix_sha256,
                )

            turn = invoke_adapter_shift(
                adapter,
                ShiftRequest(
                    item=item,
                    gateway=gateway,
                    desk=desk,
                    binding=binding,
                    system_prompt=stable_prefix,
                    user_prompt=user_prompt,
                    capabilities=capabilities,
                    cancel_event=cancel_event,
                    prior_messages=effective_prior_messages,
                    stable_prefix=stable_prefix,
                    dynamic_suffix=dynamic_suffix,
                    stable_prefix_sha256=stable_prefix_sha256,
                    resumed_uncompacted_turns=route.uncompacted_turns,
                    latest_persisted_seq=route.latest_persisted_seq,
                ),
            )

            if turn.status in ("completed", "waiting"):
                try:
                    record_session_turn(
                        desk_root=desk.desk_root,
                        route=route,
                        item=item,
                        capabilities=capabilities,
                        binding=binding,
                        stable_prefix_sha256=stable_prefix_sha256,
                        user_prompt=user_prompt,
                        final_text=turn.final_text,
                        messages=tuple(getattr(turn, "messages", ()) or ()),
                        compaction_events=tuple(
                            getattr(turn, "compaction_events", ()) or ()
                        ),
                        input_tokens=max(0, int(turn.input_tokens)),
                        cached_input_tokens=max(0, int(turn.cached_input_tokens)),
                        output_tokens=max(0, int(turn.output_tokens)),
                        cost_minor=max(0, int(turn.cost_minor)),
                    )
                except Exception as exc:  # noqa: BLE001
                    log_scrubbed(
                        _LOGGER,
                        logging.WARNING,
                        "session_turn_persist_failed",
                        company_id=item.company_id,
                        agent_id=item.agent_id,
                        run_id=item.run_id,
                        thread_key=route.thread_key,
                        error=str(exc),
                    )

            return RunOutcome(
                status=turn.status,
                input_tokens=max(0, int(turn.input_tokens)),
                cached_input_tokens=max(0, int(turn.cached_input_tokens)),
                output_tokens=max(0, int(turn.output_tokens)),
                cost_minor=max(0, int(turn.cost_minor)),
                currency=turn.currency,
                error_code=turn.error_code,
                final_text=turn.final_text,
                tool_calls_made=max(0, int(turn.tool_calls_made)),
                stable_prefix_sha256=stable_prefix_sha256,
            )
        finally:
            with self._lock:
                self._active_cancels.pop(item.run_id, None)
                self._early_interrupts.pop(item.run_id, None)
            if isinstance(desk, LocalDeskHandle):
                desk.cleanup_scratch()


def runtime_binding_from_mapping(raw: Mapping[str, Any]) -> RuntimeBinding:
    """Validate and deserialize a RuntimeBinding DTO from JSON mapping."""
    provider = str(raw.get("provider") or "").strip()
    model = str(raw.get("model") or "").strip()
    adapter = str(raw.get("adapter") or "").strip()
    profile_id = str(raw.get("profile_id") or "default").strip()
    if not provider or not model or not adapter:
        raise DomainRefused(
            "runtime_binding requires non-empty provider, model, and adapter"
        )
    return RuntimeBinding(
        provider=provider,
        model=model,
        adapter=adapter,
        profile_id=profile_id,
    )


__all__ = ["AgentRunner", "build_shift_user_prompt", "runtime_binding_from_mapping"]
