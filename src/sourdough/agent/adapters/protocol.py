"""ProviderAdapter protocol and deterministic model-tier / cached-token cost estimation."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal, Protocol

from ...foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    RuntimeBinding,
    WakeEnvelope,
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
    output_tokens: int = 0,
) -> int:
    """Compute deterministic USD minor-unit (cent) cost with cached-token discount.

    Returns 0 when total tokens == 0, and at least 1 cent when billable tokens are used
    so nonzero real-model usage is always represented cleanly in integer minor units.
    """
    in_tok = max(0, int(input_tokens))
    cached_tok = max(0, min(in_tok, int(cached_input_tokens)))
    uncached_in = in_tok - cached_tok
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
    usd = (
        Decimal(uncached_in) * in_rate
        + Decimal(cached_tok) * cached_rate
        + Decimal(out_tok) * out_rate
    ) / _ONE_MILLION
    cents = int((usd * _CENTS_PER_USD).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(1, cents) if (in_tok + out_tok) > 0 else 0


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


class ProviderAdapter(Protocol):
    """Single-shift model adapter running inside the Agent Zone."""

    adapter_name: str

    def run_shift(
        self,
        *,
        envelope: WakeEnvelope,
        gateway: GatewayClient,
        desk: DeskHandle,
        binding: RuntimeBinding,
        system_prompt: str,
        user_prompt: str,
        capabilities: CapabilityCatalog,
        cancel_event: threading.Event,
    ) -> AdapterTurnOutput: ...


__all__ = ["AdapterTurnOutput", "ProviderAdapter", "estimate_model_cost_minor"]
