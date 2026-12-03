"""Tier 1B agent layer: Layer 1 staging, JSONL sessions, Consolidation, AcpAdapter, ShiftRunner."""

from sourdough.agent.adapters.acp import AcpAdapter
from sourdough.agent.consolidation import ConsolidationPlanner
from sourdough.agent.runner import AgentShiftRunner, GitPushResult
from sourdough.agent.sessions import JsonlSessionStore
from sourdough.agent.state_dir import (
    MAX_SHIFT_PROMPT_BYTES,
    AgentStateDir,
    build_layer1_playbooks,
    render_layer1_system_md,
    render_shift_prompt,
)

__all__ = [
    "MAX_SHIFT_PROMPT_BYTES",
    "AcpAdapter",
    "AgentShiftRunner",
    "AgentStateDir",
    "ConsolidationPlanner",
    "GitPushResult",
    "JsonlSessionStore",
    "build_layer1_playbooks",
    "render_layer1_system_md",
    "render_shift_prompt",
]
