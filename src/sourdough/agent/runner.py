"""Single stateless AgentRunner implementing foundation.contracts.Runner.

Zero SQLite access, zero CompanyVault/secrets, zero direct external tool egress.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from typing import Any

from ..errors import DomainRefused
from ..foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    RunOutcome,
    RuntimeBinding,
    WakeEnvelope,
)
from .adapters.registry import AdapterRegistry, build_default_adapter_registry
from .desk import LocalDeskHandle


def build_shift_user_prompt(
    envelope: WakeEnvelope,
    capabilities: CapabilityCatalog,
) -> str:
    """Format a deterministic, concise shift prompt from the WakeEnvelope and capabilities."""
    authorized_names = [cap.action for cap in capabilities.authorized]
    requestable = list(capabilities.requestable_actions)
    payload_json = json.dumps(
        dict(envelope.payload), sort_keys=True, ensure_ascii=False
    )
    lines = [
        f"Wake Event: `{envelope.source_kind}` (priority tier {envelope.priority_tier})",
        f"- Envelope ID: `{envelope.envelope_id}`",
        f"- Run ID: `{envelope.run_id}`",
        f"- Resource: `{envelope.resource_ref or 'company'}`",
        f"- Correlation ID: `{envelope.correlation_id}`",
        f"- Payload: {payload_json}",
        "",
        "Authorized Gateway Actions: "
        + (", ".join(f"`{name}`" for name in authorized_names) or "(none)"),
    ]
    if requestable:
        lines.append(
            "Requestable Actions (use `request.create` with `request_kind='permission'`): "
            + ", ".join(f"`{name}`" for name in requestable)
        )
    lines.extend(
        [
            "",
            "Follow your AGENTS.md and skills/<name>/SKILL.md procedures. "
            "Read current live state before mutating, keep work strictly inside authorized "
            "Gateway actions, and conclude concisely.",
        ]
    )
    return "\n".join(lines)


class AgentRunner:
    """Stateless shift runner executing one WakeEnvelope against a GatewayClient and DeskHandle."""

    def __init__(
        self,
        *,
        registry: AdapterRegistry | None = None,
    ) -> None:
        self._registry = registry or build_default_adapter_registry()
        self._active_cancels: dict[str, threading.Event] = {}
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
                return 0
            count = 0
            for ev in self._active_cancels.values():
                ev.set()
                count += 1
            return count

    def run_envelope(
        self,
        envelope: WakeEnvelope,
        gateway: GatewayClient,
        desk: DeskHandle,
        binding: RuntimeBinding,
    ) -> RunOutcome:
        cancel_event = threading.Event()
        with self._lock:
            self._active_cancels[envelope.run_id] = cancel_event

        try:
            system_prompt, _prefix_hash = desk.materialize_prefix()
            capabilities = gateway.list_capabilities()
            user_prompt = build_shift_user_prompt(envelope, capabilities)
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
                )

            turn = adapter.run_shift(
                envelope=envelope,
                gateway=gateway,
                desk=desk,
                binding=binding,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                capabilities=capabilities,
                cancel_event=cancel_event,
            )
            return RunOutcome(
                status=turn.status,
                input_tokens=max(0, int(turn.input_tokens)),
                cached_input_tokens=max(0, int(turn.cached_input_tokens)),
                output_tokens=max(0, int(turn.output_tokens)),
                cost_minor=max(0, int(turn.cost_minor)),
                currency=turn.currency,
                error_code=turn.error_code,
            )
        finally:
            with self._lock:
                self._active_cancels.pop(envelope.run_id, None)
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
