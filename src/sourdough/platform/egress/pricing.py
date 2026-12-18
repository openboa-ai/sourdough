"""Exact integer micro-USD cost calculation powered by offline-bundled `genai-prices`."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Final

import genai_prices

if TYPE_CHECKING:
    from sourdough.domain.types import CostBasis, TokenUsage

_MICROS_PER_USD: Final[Decimal] = Decimal("1000000")
_ONE: Final[Decimal] = Decimal("1")


def calculate_cost_micros(
    *,
    model: str,
    provider: str | None,
    usage: TokenUsage,
    exact_source: bool = True,
) -> tuple[int | None, CostBasis]:
    """Compute exact integer USD micro-units from `genai-prices`, preserving `unpriced_tokens`."""
    try:
        calc = genai_prices.calc_price(
            genai_prices.Usage(
                input_tokens=max(0, usage.input_tokens),
                cache_read_tokens=max(0, usage.cached_input_tokens),
                output_tokens=max(0, usage.output_tokens),
            ),
            model_ref=model,
            provider_id=provider,
        )
    except LookupError, ValueError:
        return None, "unpriced_tokens"
    micros = int((calc.total_price * _MICROS_PER_USD).quantize(_ONE, rounding=ROUND_HALF_UP))
    basis: CostBasis = "exact_proxy" if exact_source else "harness_reported"
    return max(0, micros), basis
