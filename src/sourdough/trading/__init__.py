"""Trading domain module plugging Trading capabilities into Core Company OS."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .policy import (
    FIRST_DUTY_SCOPE,
    PAPER_EXECUTION,
    POSITION_REVIEW,
    TRADING_WORK_POLICY,
    allow_trading_review_transition,
    has_trading_committed_result,
)

if TYPE_CHECKING:
    from .plugin import (
        DUTY_QUANT_AGENT_SANDBOX,
        DUTY_QUANT_PAPER_DECISION,
        DUTY_QUANT_RECONCILE,
        DUTY_TRADING_DECISION,
        DUTY_TRADING_RECONCILE,
        TradingDomainPlugin,
        create_domain_plugin,
    )

_PLUGIN_EXPORTS = frozenset(
    {
        "DUTY_QUANT_AGENT_SANDBOX",
        "DUTY_QUANT_PAPER_DECISION",
        "DUTY_QUANT_RECONCILE",
        "DUTY_TRADING_DECISION",
        "DUTY_TRADING_RECONCILE",
        "TradingDomainPlugin",
        "create_domain_plugin",
    }
)


def __getattr__(name: str) -> Any:
    if name in _PLUGIN_EXPORTS:
        from . import plugin

        return getattr(plugin, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "DUTY_QUANT_AGENT_SANDBOX",
    "DUTY_QUANT_PAPER_DECISION",
    "DUTY_QUANT_RECONCILE",
    "DUTY_TRADING_DECISION",
    "DUTY_TRADING_RECONCILE",
    "FIRST_DUTY_SCOPE",
    "PAPER_EXECUTION",
    "POSITION_REVIEW",
    "TRADING_WORK_POLICY",
    "TradingDomainPlugin",
    "allow_trading_review_transition",
    "create_domain_plugin",
    "has_trading_committed_result",
]
