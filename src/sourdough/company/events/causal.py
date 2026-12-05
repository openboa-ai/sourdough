"""Pure causal event propagation helpers (correlation_id, causation_id, loop_depth, ADR-38)."""

from __future__ import annotations

import json
from collections.abc import Sequence

from sourdough.foundation.contracts.state_models import InboxItemRecord
from sourdough.foundation.contracts.types import is_board_principal

_EXOGENOUS_TOPICS = frozenset({"board.steer", "timer.due", "memory.consolidation_due"})
_EXOGENOUS_SOURCES = frozenset({"board", "admin", "core.scheduler"})


def is_exogenous_actor(actor_id: str | None, *, admin_ids: Sequence[str] | None = None) -> bool:
    """Return True for Board or system actors that reset causal loop_depth to 0."""
    if not actor_id or actor_id == "system":
        return True
    return is_board_principal(actor_id, admin_ids)


def next_causal_fields(
    *,
    actor_id: str,
    trigger_loop_depth: int = 0,
    correlation_id: str = "",
    causation_id: str | None = None,
    fallback_correlation_id: str = "",
    admin_ids: Sequence[str] | None = None,
) -> tuple[int, str, str | None]:
    """Compute (loop_depth, correlation_id, causation_id) for an emitted child EventEnvelope."""
    corr = correlation_id.strip() or fallback_correlation_id
    if is_exogenous_actor(actor_id, admin_ids=admin_ids):
        return 0, corr, causation_id
    return max(0, trigger_loop_depth) + 1, corr, causation_id


def extract_batch_causal_context(
    batch: Sequence[InboxItemRecord],
) -> tuple[int, str, str | None]:
    """Extract (trigger_loop_depth, correlation_id, causation_id) from a claimed Inbox batch."""
    if not batch:
        return 0, "", None
    max_depth = 0
    corr_id = ""
    causation_id: str | None = batch[-1].event_id
    for item in batch:
        try:
            raw = json.loads(item.event_payload_json)
        except json.JSONDecodeError:
            raw = {}
        data = raw if isinstance(raw, dict) else {}
        source = str(data.get("source") or "")
        actor = str(data.get("actor_id") or "")
        is_exogenous = (
            item.topic in _EXOGENOUS_TOPICS
            or item.topic.startswith("connector.")
            or source in _EXOGENOUS_SOURCES
            or source.startswith("connector.")
            or is_exogenous_actor(actor)
        )
        depth = 0 if is_exogenous else int(data.get("loop_depth") or 0)
        max_depth = max(max_depth, max(0, depth))
        if not corr_id:
            cand = data.get("correlation_id")
            if isinstance(cand, str) and cand.strip():
                corr_id = cand.strip()
    if not corr_id:
        corr_id = batch[0].event_id
    return max_depth, corr_id, causation_id
