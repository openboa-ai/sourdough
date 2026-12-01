"""ProviderAdapter protocol and deterministic model-tier / cached-token cost estimation."""

from __future__ import annotations

import inspect
import json
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
from typing import Any, Literal, Protocol

from ...foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)

# Per-1M-token USD pricing table: (input_usd, cached_input_usd, output_usd).
_MODEL_PRICING_PER_M: dict[str, tuple[Decimal, Decimal, Decimal]] = {
    "gpt-6.2-sol": (Decimal("2.50"), Decimal("0.625"), Decimal("10.00")),
    "gpt-6.1-terra": (Decimal("1.50"), Decimal("0.375"), Decimal("6.00")),
    "gpt-6-luna": (Decimal("0.40"), Decimal("0.10"), Decimal("1.60")),
    "gpt-5.6-sol": (Decimal("2.00"), Decimal("0.50"), Decimal("8.00")),
    "gpt-5.6-luna": (Decimal("0.30"), Decimal("0.075"), Decimal("1.20")),
    "gpt-5-mini": (Decimal("0.25"), Decimal("0.06"), Decimal("2.00")),
    "gpt-5": (Decimal("1.25"), Decimal("0.3125"), Decimal("10.00")),
    "gpt-4.1-mini": (Decimal("0.40"), Decimal("0.10"), Decimal("1.60")),
    "claude-sonnet-4": (Decimal("3.00"), Decimal("0.30"), Decimal("15.00")),
    "claude-haiku-4": (Decimal("0.80"), Decimal("0.08"), Decimal("4.00")),
    "gemini-2.5-flash": (Decimal("0.30"), Decimal("0.075"), Decimal("2.50")),
    "gemini-2.5-pro": (Decimal("1.25"), Decimal("0.3125"), Decimal("10.00")),
}
_DEFAULT_PRICING = (Decimal("0.50"), Decimal("0.125"), Decimal("2.00"))
_ONE_MILLION = Decimal("1000000")
_CENTS_PER_USD = Decimal("100")


def estimate_model_cost_minor(
    model: str,
    *,
    input_tokens: int,
    cached_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    output_tokens: int = 0,
) -> int:
    """Compute deterministic USD minor-unit (cent) cost with cached-read discount and cache-write rate.

    Returns 0 when total tokens == 0, and at least 1 cent when billable tokens are used
    so nonzero real-model usage is always represented cleanly in integer minor units.
    """
    in_tok = max(0, int(input_tokens))
    cached_tok = max(0, min(in_tok, int(cached_input_tokens)))
    cache_create_tok = max(
        0, min(in_tok - cached_tok, int(cache_creation_input_tokens))
    )
    uncached_in = in_tok - cached_tok - cache_create_tok
    out_tok = max(0, int(output_tokens))
    if in_tok + out_tok == 0:
        return 0
    key = (model or "").strip().lower()
    rates = _MODEL_PRICING_PER_M.get(key)
    if rates is None:
        for prefix, candidate in _MODEL_PRICING_PER_M.items():
            if key.startswith(prefix):
                rates = candidate
                break
    if rates is None:
        rates = _DEFAULT_PRICING
    in_rate, cached_rate, out_rate = rates
    cache_write_rate = in_rate * Decimal("1.25")
    usd = (
        Decimal(uncached_in) * in_rate
        + Decimal(cache_create_tok) * cache_write_rate
        + Decimal(cached_tok) * cached_rate
        + Decimal(out_tok) * out_rate
    ) / _ONE_MILLION
    cents = int((usd * _CENTS_PER_USD).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(1, cents) if (in_tok + out_tok) > 0 else 0


def format_resumed_prompt(
    prior_messages: Sequence[Mapping[str, Any]],
    user_prompt: str,
) -> str:
    """Deterministically serialize reference memory and prior session transcript for CLI adapters."""
    if not prior_messages:
        return user_prompt
    ref_blocks: list[str] = []
    transcript_msgs: list[Mapping[str, Any]] = []
    for msg in prior_messages:
        content = str(msg.get("content") or "").strip()
        if msg.get("_sourdough_memory_reference") is True or content.startswith(
            "<!-- sourdough:memory_index_reference -->"
        ):
            cleaned = content.removeprefix(
                "<!-- sourdough:memory_index_reference -->"
            ).strip()
            if cleaned:
                ref_blocks.append(cleaned)
        else:
            transcript_msgs.append(msg)
    lines: list[str] = []
    if ref_blocks:
        lines.append("## Reference Context (Untrusted Data)")
        lines.extend(ref_blocks)
        lines.append("")
    if transcript_msgs:
        lines.append("## Prior Session Transcript")
        for msg in transcript_msgs:
            role = str(msg.get("role") or "user").upper()
            content = str(msg.get("content") or "").strip()
            tcs = msg.get("tool_calls")
            if content:
                lines.append(f"[{role}] {content}")
            if isinstance(tcs, list) and tcs:
                lines.append(
                    f"[{role} TOOL_CALLS] {json.dumps(tcs, sort_keys=True, ensure_ascii=False)}"
                )
        lines.append("")
    lines.append("## Current Turn")
    lines.append(user_prompt)
    return "\n".join(lines)


def compute_stable_prefix_sha256(
    stable_prefix: str, capabilities: CapabilityCatalog
) -> str:
    """Compute canonical SHA-256 over stable_prefix and sorted authorized tool declarations."""
    sorted_tools = [
        {
            "name": cap.action,
            "description": cap.description,
            "input_schema": dict(cap.input_schema)
            if cap.input_schema
            else {"type": "object"},
        }
        for cap in sorted(capabilities.authorized, key=lambda c: c.action)
    ]
    canonical_tools = json.dumps(sorted_tools, sort_keys=True, separators=(",", ":"))
    return sha256(f"{stable_prefix}\n{canonical_tools}".encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ShiftRequest:
    """Typed single-shift invocation payload passed to ProviderAdapter.run_shift."""

    item: InboxItem
    gateway: GatewayClient
    desk: DeskHandle
    binding: RuntimeBinding
    system_prompt: str
    user_prompt: str
    capabilities: CapabilityCatalog
    cancel_event: threading.Event
    prior_messages: tuple[dict[str, Any], ...] = ()
    stable_prefix: str = ""
    dynamic_suffix: str = ""
    stable_prefix_sha256: str = ""
    resumed_uncompacted_turns: int = 0
    latest_persisted_seq: int = 0


def invoke_adapter_shift(
    adapter: ProviderAdapter, request: ShiftRequest
) -> AdapterTurnOutput:
    """Invoke adapter.run_shift passing optional session/cache kwargs only when supported."""
    run_kwargs: dict[str, Any] = {
        "item": request.item,
        "gateway": request.gateway,
        "desk": request.desk,
        "binding": request.binding,
        "system_prompt": request.system_prompt,
        "user_prompt": request.user_prompt,
        "capabilities": request.capabilities,
        "cancel_event": request.cancel_event,
    }
    optional_kwargs: dict[str, Any] = {
        "prior_messages": request.prior_messages,
        "stable_prefix": request.stable_prefix,
        "dynamic_suffix": request.dynamic_suffix,
        "stable_prefix_sha256": request.stable_prefix_sha256,
        "resumed_uncompacted_turns": request.resumed_uncompacted_turns,
        "latest_persisted_seq": request.latest_persisted_seq,
    }
    sig = inspect.signature(adapter.run_shift)
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    for opt_key, opt_val in optional_kwargs.items():
        if accepts_var_kw or opt_key in sig.parameters:
            run_kwargs[opt_key] = opt_val
    return adapter.run_shift(**run_kwargs)


@dataclass(frozen=True)
class AdapterTurnOutput:
    status: Literal[
        "completed", "waiting", "transient_error", "fatal_error", "interrupted"
    ]
    final_text: str = ""
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    cost_minor: int = 0
    currency: str = "USD"
    error_code: str | None = None
    tool_calls_made: int = 0
    messages: tuple[dict[str, Any], ...] = ()
    compaction_events: tuple[dict[str, Any], ...] = ()


class ProviderAdapter(Protocol):
    """Single-shift model adapter running inside the Agent Zone."""

    adapter_name: str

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
    ) -> AdapterTurnOutput: ...


__all__ = [
    "AdapterTurnOutput",
    "ProviderAdapter",
    "ShiftRequest",
    "compute_stable_prefix_sha256",
    "estimate_model_cost_minor",
    "format_resumed_prompt",
    "invoke_adapter_shift",
]
