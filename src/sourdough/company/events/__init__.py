"""Company OS Event Router package (100% transport-agnostic above Port 5)."""

from sourdough.company.events.causal import (
    extract_batch_causal_context,
    is_exogenous_actor,
    next_causal_fields,
)
from sourdough.company.events.router import (
    MAX_LOOP_DEPTH,
    EventRouter,
    EventRouterHooks,
    RouteStats,
    SourceRateLimit,
    resolve_recipients,
)

__all__ = [
    "MAX_LOOP_DEPTH",
    "EventRouter",
    "EventRouterHooks",
    "RouteStats",
    "SourceRateLimit",
    "extract_batch_causal_context",
    "is_exogenous_actor",
    "next_causal_fields",
    "resolve_recipients",
]
