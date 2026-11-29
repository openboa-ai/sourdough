"""Deterministic integer LLM compute cost calculation and General Ledger settlement."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
import threading

from ..finance.ledger import JournalEntry, JournalLine, post_journal
from ..storage.lease import WriterLease
from .protocol import (
    PROVIDER_ANTHROPIC,
    PROVIDER_CODE_PLANE,
    PROVIDER_CODEX_CLI,
    PROVIDER_DECISION_MODEL,
    PROVIDER_GEMINI,
    PROVIDER_GEMINI_CLI,
    PROVIDER_OPENAI,
    AgentBudgetExceeded,
    AgentProfileBinding,
    AgentRuntimeRefused,
    TokenUsage,
)

# Costs expressed in micro-units per 1,000 tokens (1 minor unit = 10,000 micro-units when USD cents).
# Example: $2.50 / 1M input tokens = 0.25 cents / 1K tokens = 2,500 micro-cents / 1K tokens.
_MICRO_SCALE = 10_000


@dataclass(frozen=True)
class ModelPricing:
    """Exact integer pricing per 1,000 tokens in micro-minor-units."""

    input_micro_per_1k: int
    output_micro_per_1k: int
    currency: str = "USD"
    minimum_charge_minor: int = 1
    cached_input_micro_per_1k: int | None = None

    @property
    def effective_cached_input_micro_per_1k(self) -> int:
        if self.cached_input_micro_per_1k is not None:
            return self.cached_input_micro_per_1k
        return self.input_micro_per_1k


ZERO_COST_PRICING = ModelPricing(
    input_micro_per_1k=0,
    output_micro_per_1k=0,
    minimum_charge_minor=0,
    cached_input_micro_per_1k=0,
)

# Model-tier pricing prefixes (longest prefix wins) so lightweight tiers and cached
# prompt hits settle accurately into General Ledger compute expense.
_LUNA_TIER_PRICING = ModelPricing(
    input_micro_per_1k=100,
    cached_input_micro_per_1k=10,
    output_micro_per_1k=500,
)
_FLAGSHIP_SOL_TERRA_PRICING = ModelPricing(
    input_micro_per_1k=2_000,
    cached_input_micro_per_1k=200,
    output_micro_per_1k=10_000,
)
_OPENAI_MINI_PRICING = ModelPricing(
    input_micro_per_1k=150,
    cached_input_micro_per_1k=15,
    output_micro_per_1k=600,
)
_GEMINI_FLASH_PRICING = ModelPricing(
    input_micro_per_1k=150,
    cached_input_micro_per_1k=38,
    output_micro_per_1k=600,
)
_GEMINI_PRO_PRICING = ModelPricing(
    input_micro_per_1k=1_250,
    cached_input_micro_per_1k=313,
    output_micro_per_1k=10_000,
)
_CLAUDE_HAIKU_PRICING = ModelPricing(
    input_micro_per_1k=800,
    cached_input_micro_per_1k=80,
    output_micro_per_1k=4_000,
)
_CLAUDE_SONNET_PRICING = ModelPricing(
    input_micro_per_1k=3_000,
    cached_input_micro_per_1k=300,
    output_micro_per_1k=15_000,
)
_CLAUDE_OPUS_PRICING = ModelPricing(
    input_micro_per_1k=15_000,
    cached_input_micro_per_1k=1_500,
    output_micro_per_1k=75_000,
)

DEFAULT_MODEL_TIER_PRICING: tuple[tuple[str, ModelPricing], ...] = (
    ("gpt-6-luna", _LUNA_TIER_PRICING),
    ("gpt-5.6-luna", _LUNA_TIER_PRICING),
    ("gpt-6.2-sol", _FLAGSHIP_SOL_TERRA_PRICING),
    ("gpt-6.2-astra", _FLAGSHIP_SOL_TERRA_PRICING),
    ("gpt-6.1-terra", _FLAGSHIP_SOL_TERRA_PRICING),
    ("gpt-6.1-sol", _FLAGSHIP_SOL_TERRA_PRICING),
    ("gpt-6-sol", _FLAGSHIP_SOL_TERRA_PRICING),
    ("gpt-6-astra", _FLAGSHIP_SOL_TERRA_PRICING),
    ("gpt-5.6-sol", _FLAGSHIP_SOL_TERRA_PRICING),
    ("gpt-5.6-terra", _FLAGSHIP_SOL_TERRA_PRICING),
    ("gpt-5-mini", _OPENAI_MINI_PRICING),
    ("gpt-4o-mini", _OPENAI_MINI_PRICING),
    ("gemini-3-flash", _GEMINI_FLASH_PRICING),
    ("gemini-2.5-flash", _GEMINI_FLASH_PRICING),
    ("gemini-2.0-flash", _GEMINI_FLASH_PRICING),
    ("gemini-3-pro", _GEMINI_PRO_PRICING),
    ("gemini-2.5-pro", _GEMINI_PRO_PRICING),
    ("claude-haiku", _CLAUDE_HAIKU_PRICING),
    ("claude-4-5-haiku", _CLAUDE_HAIKU_PRICING),
    ("claude-3-5-haiku", _CLAUDE_HAIKU_PRICING),
    ("claude-sonnet", _CLAUDE_SONNET_PRICING),
    ("claude-4-5-sonnet", _CLAUDE_SONNET_PRICING),
    ("claude-4-sonnet", _CLAUDE_SONNET_PRICING),
    ("claude-3-7-sonnet", _CLAUDE_SONNET_PRICING),
    ("claude-opus", _CLAUDE_OPUS_PRICING),
    ("claude-4-5-opus", _CLAUDE_OPUS_PRICING),
    ("claude-4-opus", _CLAUDE_OPUS_PRICING),
)

DEFAULT_MODEL_PRICING: dict[str, ModelPricing] = {
    PROVIDER_CODEX_CLI: ModelPricing(
        input_micro_per_1k=2_500,
        cached_input_micro_per_1k=250,
        output_micro_per_1k=10_000,
    ),
    PROVIDER_GEMINI_CLI: _GEMINI_FLASH_PRICING,
    PROVIDER_OPENAI: ModelPricing(
        input_micro_per_1k=2_500,
        cached_input_micro_per_1k=250,
        output_micro_per_1k=10_000,
    ),
    PROVIDER_ANTHROPIC: _CLAUDE_SONNET_PRICING,
    PROVIDER_GEMINI: ModelPricing(
        input_micro_per_1k=1_250,
        cached_input_micro_per_1k=313,
        output_micro_per_1k=5_000,
    ),
    PROVIDER_CODE_PLANE: ZERO_COST_PRICING,
    PROVIDER_DECISION_MODEL: ZERO_COST_PRICING,
}


def resolve_model_pricing(
    provider: str,
    *,
    model: str | None = None,
    usage: TokenUsage | None = None,
    explicit: ModelPricing | None = None,
) -> ModelPricing:
    """Resolve model-tier pricing first, then provider pricing, allowing zero-token providers at $0 cost."""
    if explicit is not None:
        return explicit
    if isinstance(model, str) and model.strip():
        normalized = model.strip().lower()
        best_match: tuple[int, ModelPricing] | None = None
        for prefix, pricing in DEFAULT_MODEL_TIER_PRICING:
            if normalized == prefix or normalized.startswith(f"{prefix}-"):
                if best_match is None or len(prefix) > best_match[0]:
                    best_match = (len(prefix), pricing)
        if best_match is not None:
            return best_match[1]
    known = DEFAULT_MODEL_PRICING.get(provider)
    if known is not None:
        return known
    if usage is not None and usage.input_tokens == 0 and usage.output_tokens == 0:
        return ZERO_COST_PRICING
    raise AgentRuntimeRefused(
        f"No pricing configured for provider '{provider}' with nonzero token usage"
    )


@dataclass(frozen=True)
class TurnCostSettlement:
    run_id: str
    turn_id: str
    provider: str
    model: str
    usage: TokenUsage
    cost_minor_units: int
    released_unused_minor_units: int
    journal_entry_id: str | None


def compute_usage_cost_minor_units(usage: TokenUsage, pricing: ModelPricing) -> int:
    """Compute rounded-up integer minor-unit cost from exact uncached, cached, and output token counts."""
    if usage.input_tokens == 0 and usage.output_tokens == 0:
        return 0
    cached_tokens = min(usage.cached_input_tokens, usage.input_tokens)
    uncached_input_tokens = max(0, usage.input_tokens - cached_tokens)
    total_micro = (
        uncached_input_tokens * pricing.input_micro_per_1k
        + cached_tokens * pricing.effective_cached_input_micro_per_1k
        + usage.output_tokens * pricing.output_micro_per_1k
    )
    # Divide by (1000 * _MICRO_SCALE) with ceiling rounding.
    denom = 1_000 * _MICRO_SCALE
    minor = (total_micro + denom - 1) // denom
    return max(pricing.minimum_charge_minor, minor)


def settle_shift_cost_to_ledger(
    writer: WriterLease,
    *,
    profile: AgentProfileBinding,
    run_id: str,
    turn_id: str,
    usage: TokenUsage,
    budget_ceiling_minor_units: int,
    pricing: ModelPricing | None = None,
    effective_date: date | None = None,
    tx_lock: threading.RLock | None = None,
) -> TurnCostSettlement:
    """Settle shift token usage into General Ledger idempotently before enforcing budget ceiling."""
    resolved_pricing = resolve_model_pricing(
        profile.provider, model=profile.model, usage=usage, explicit=pricing
    )
    cost_minor = compute_usage_cost_minor_units(usage, resolved_pricing)
    released = max(0, budget_ceiling_minor_units - cost_minor)
    if cost_minor == 0:
        return TurnCostSettlement(
            run_id=run_id,
            turn_id=turn_id,
            provider=profile.provider,
            model=profile.model,
            usage=usage,
            cost_minor_units=0,
            released_unused_minor_units=released,
            journal_entry_id=None,
        )

    evidence_rev = sha256(
        f"{profile.profile_id()}:{run_id}:{turn_id}:{usage.input_tokens}:{usage.output_tokens}:{cost_minor}".encode(
            "utf-8"
        )
    ).hexdigest()
    entry_date = datetime.now(UTC).date() if effective_date is None else effective_date
    entry = JournalEntry(
        company_id=writer.company_id,
        source=f"agent_llm:{profile.provider}",
        source_event=f"llm-turn:{run_id}:{turn_id}",
        evidence_revision=evidence_rev,
        effective_date=entry_date,
        currency=resolved_pricing.currency,
        mapping_revision="agent-llm-cost-v1",
        lines=(
            JournalLine("expense:agent_llm_compute", cost_minor),
            JournalLine("liability:accounts_payable", -cost_minor),
        ),
    )
    lock_ctx = tx_lock if tx_lock is not None else nullcontext()
    with lock_ctx:
        journal_id = post_journal(writer, entry)
    if budget_ceiling_minor_units > 0 and cost_minor > budget_ceiling_minor_units:
        raise AgentBudgetExceeded(
            f"Shift compute cost ({cost_minor}) exceeded authorized ceiling ({budget_ceiling_minor_units})"
        )
    return TurnCostSettlement(
        run_id=run_id,
        turn_id=turn_id,
        provider=profile.provider,
        model=profile.model,
        usage=usage,
        cost_minor_units=cost_minor,
        released_unused_minor_units=released,
        journal_entry_id=journal_id,
    )
