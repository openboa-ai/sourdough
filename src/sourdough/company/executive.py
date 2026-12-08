"""Single-source configurable executive agent resolution (REQ-CW2-04)."""

from __future__ import annotations

from collections.abc import Callable

from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.state import StateStore, UnitOfWork

DEFAULT_EXECUTIVE_AGENT_ID = "ceo"


def resolve_executive_id(config: RuntimeConfig | None = None) -> str:
    """Return configured company.executive_agent_id, falling back to 'ceo'."""
    if config is None:
        return DEFAULT_EXECUTIVE_AGENT_ID
    raw = config.company.executive_agent_id.strip()
    return raw or DEFAULT_EXECUTIVE_AGENT_ID


def resolve_executive_from_provider(
    config_provider: Callable[[], RuntimeConfig] | None = None,
) -> str:
    """Resolve executive_agent_id from an optional live config_provider callback."""
    return resolve_executive_id(config_provider() if config_provider is not None else None)


def resolve_active_executive(
    uow: UnitOfWork,
    config: RuntimeConfig | None = None,
) -> str | None:
    """Return configured executive_agent_id iff that agent currently exists and is active."""
    exec_id = resolve_executive_id(config)
    agent = uow.agents.get(exec_id)
    if agent is not None and agent.status == "active":
        return exec_id
    return None


def resolve_active_executive_targets(
    state: StateStore,
    config: RuntimeConfig | None = None,
) -> tuple[str, ...]:
    """Return (executive_agent_id,) when the configured executive is active, else ()."""
    with state.begin_read() as ro:
        exec_id = resolve_active_executive(ro, config)
    return (exec_id,) if exec_id is not None else ()


__all__ = [
    "DEFAULT_EXECUTIVE_AGENT_ID",
    "resolve_active_executive",
    "resolve_active_executive_targets",
    "resolve_executive_from_provider",
    "resolve_executive_id",
]
