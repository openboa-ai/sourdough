"""Provider adapter registry and deterministic scripted adapter for offline tests."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from ...errors import DomainRefused
from ...foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)
from .codex_cli import CodexCliAdapter
from .gemini_cli import GeminiCliAdapter
from .protocol import AdapterTurnOutput, ProviderAdapter
from .proxy_http import CompanyProxyAdapter

ScriptedHandler = Callable[
    [InboxItem, GatewayClient, DeskHandle, RuntimeBinding, CapabilityCatalog],
    AdapterTurnOutput,
]


class ScriptedAdapter:
    """Deterministic zero-cost adapter for unit and E2E contract tests."""

    adapter_name = "scripted"

    def __init__(self, handler: ScriptedHandler) -> None:
        self._handler = handler

    def run_shift(
        self,
        *,
        item: InboxItem,
        gateway: GatewayClient,
        desk: DeskHandle,
        binding: RuntimeBinding,
        system_prompt: str,
        user_prompt: str,
        capabilities: CapabilityCatalog,
        cancel_event: threading.Event,
        prior_messages: tuple[dict[str, Any], ...] = (),
        stable_prefix: str = "",
        dynamic_suffix: str = "",
        stable_prefix_sha256: str = "",
        resumed_uncompacted_turns: int = 0,
        latest_persisted_seq: int = 0,
    ) -> AdapterTurnOutput:
        _ = (
            system_prompt,
            user_prompt,
            prior_messages,
            stable_prefix,
            dynamic_suffix,
            stable_prefix_sha256,
            resumed_uncompacted_turns,
            latest_persisted_seq,
        )
        if cancel_event.is_set():
            return AdapterTurnOutput(status="interrupted", error_code="paused")
        return self._handler(item, gateway, desk, binding, capabilities)


class AdapterRegistry:
    """Maps RuntimeBinding.adapter names to ProviderAdapter instances."""

    def __init__(self) -> None:
        self._adapters: dict[str, ProviderAdapter] = {}

    def register(self, adapter: ProviderAdapter, *, name: str | None = None) -> None:
        key = (name or adapter.adapter_name).strip().lower()
        if not key:
            raise DomainRefused("Adapter name must be non-empty")
        self._adapters[key] = adapter

    def resolve(self, adapter_name: str) -> ProviderAdapter:
        key = (adapter_name or "").strip().lower()
        adapter = self._adapters.get(key)
        if adapter is None:
            raise DomainRefused(f"Unknown provider adapter: {adapter_name!r}")
        return adapter

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._adapters))


def build_default_adapter_registry(
    *,
    proxy_base_url: str | None = None,
    proxy_auth_token: str | None = None,
    proxy_max_turns: int | None = None,
) -> AdapterRegistry:
    registry = AdapterRegistry()
    proxy_kwargs: dict[str, Any] = {
        "proxy_base_url": proxy_base_url,
        "proxy_auth_token": proxy_auth_token,
    }
    if proxy_max_turns is not None:
        proxy_kwargs["max_turns"] = int(proxy_max_turns)
    proxy = CompanyProxyAdapter(**proxy_kwargs)
    registry.register(proxy, name="company_proxy")
    registry.register(proxy, name="openai_api")
    registry.register(proxy, name="anthropic_api")
    registry.register(proxy, name="gemini_api")
    registry.register(CodexCliAdapter(), name="codex_cli")
    registry.register(
        GeminiCliAdapter(
            proxy_base_url=proxy_base_url,
            proxy_auth_token=proxy_auth_token,
        ),
        name="gemini_cli",
    )
    return registry


__all__ = [
    "AdapterRegistry",
    "ScriptedAdapter",
    "ScriptedHandler",
    "build_default_adapter_registry",
]
