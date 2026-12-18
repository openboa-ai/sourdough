"""Lossless raw token accumulator and OpenTelemetry GenAI (`gen_ai.*`) span attributes."""

from __future__ import annotations

from dataclasses import dataclass

from sourdough.domain.types import TokenUsage


@dataclass(slots=True)
class UsageAccumulator:
    """Mutable per-run collector accumulating raw tokens and summary from driver events."""

    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    last_summary: str | None = None
    session_id: str | None = None
    saw_usage_event: bool = False
    usage_priceable: bool = True

    def add(
        self, *, input_tokens: int = 0, cached_input_tokens: int = 0, output_tokens: int = 0
    ) -> None:
        """Accumulate non-negative raw token counts."""
        self.input_tokens += max(0, input_tokens)
        self.cached_input_tokens += max(0, cached_input_tokens)
        self.output_tokens += max(0, output_tokens)
        self.saw_usage_event = True

    def set_totals(
        self,
        *,
        input_tokens: int = 0,
        cached_input_tokens: int = 0,
        output_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> None:
        """Record cumulative total token counts reported by a harness."""
        in_val = max(0, input_tokens)
        cached_val = max(0, cached_input_tokens)
        cw_val = max(0, cache_write_tokens)
        if in_val > self.input_tokens or (
            in_val == self.input_tokens
            and (cached_val + cw_val) > (self.cached_input_tokens + self.cache_write_tokens)
        ):
            self.input_tokens = in_val
            self.cached_input_tokens = cached_val
            self.cache_write_tokens = cw_val
        self.output_tokens = max(self.output_tokens, 0, output_tokens)
        self.saw_usage_event = True

    def to_usage(self) -> TokenUsage:
        """Snapshot immutable `TokenUsage`."""
        return TokenUsage(
            input_tokens=self.input_tokens,
            cached_input_tokens=self.cached_input_tokens,
            output_tokens=self.output_tokens,
        )


def build_genai_span_attributes(
    *,
    trace_id: str,
    run_id: str,
    work_id: str,
    agent_slug: str,
    harness: str,
    model: str,
    provider: str | None,
    usage: TokenUsage,
) -> dict[str, str | int]:
    """Emit payload-redacted OpenTelemetry GenAI semantic attributes (`gen_ai.*`)."""
    attrs: dict[str, str | int] = {
        "trace_id": trace_id,
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.system": provider or harness,
        "gen_ai.request.model": model,
        "gen_ai.agent.name": agent_slug,
        "gen_ai.usage.input_tokens": usage.input_tokens,
        "gen_ai.usage.output_tokens": usage.output_tokens,
        "sourdough.run_id": run_id,
        "sourdough.work_id": work_id,
        "sourdough.harness": harness,
    }
    if usage.cached_input_tokens > 0:
        attrs["gen_ai.usage.cache_read.input_tokens"] = usage.cached_input_tokens
    return attrs
