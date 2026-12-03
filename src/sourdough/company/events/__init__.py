"""Company OS Event Router package (100% transport-agnostic above Port 5)."""

from sourdough.company.events.router import (
    MAX_LOOP_DEPTH,
    EventRouter,
    RouteStats,
    SourceRateLimit,
    resolve_recipients,
)

__all__ = [
    "MAX_LOOP_DEPTH",
    "EventRouter",
    "RouteStats",
    "SourceRateLimit",
    "resolve_recipients",
]
