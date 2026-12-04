"""3 read-only reconciliation/oversight Core actions: usage.report, outbox.list, audit.list."""

from __future__ import annotations

import functools
from collections.abc import Mapping
from typing import Any

from sourdough.company.handlers.common import ActionSpec, optional_int, optional_str, paginate_items
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import AuditOutcome, OutboxState
from sourdough.foundation.errors import ValidationFailedError


async def _usage_report(req: ActionCallRequest, *, state: StateStore) -> Mapping[str, Any]:
    mode = optional_str(req.args, "mode") or "summary"
    aid = optional_str(req.args, "agent_id")
    with state.begin_read() as ro:
        rows = ro.ledger.list_usage(agent_id=aid, limit=5000)
    if mode == "raw":
        page, nxt = paginate_items(
            rows, cursor=optional_str(req.args, "cursor"), limit=optional_int(req.args, "limit")
        )
        return {
            "records": [
                {
                    "usage_id": r.usage_id,
                    "agent_id": r.agent_id,
                    "shift_id": r.shift_id,
                    "provider": r.provider,
                    "model": r.model,
                    "billing_mode": r.billing_mode,
                    "request_count": r.request_count,
                    "input_tokens": r.input_tokens,
                    "output_tokens": r.output_tokens,
                    "cached_tokens": r.cached_tokens,
                    "peak_context_tokens": r.peak_context_tokens,
                    "reasoning_tokens": r.reasoning_tokens,
                    "cost_minor": r.cost_minor,
                    "recorded_at_ns": r.recorded_at_ns,
                }
                for r in page
            ],
            "next_cursor": nxt,
        }
    total_in = sum(r.input_tokens for r in rows)
    total_cached = sum(r.cached_tokens for r in rows)
    by_agent: dict[str, dict[str, Any]] = {}
    for r in rows:
        bucket = by_agent.setdefault(
            r.agent_id,
            {
                "records": 0,
                "request_count": 0,
                "input_tokens": 0,
                "cached_tokens": 0,
                "peak_context_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "api_cost_minor": 0,
            },
        )
        bucket["records"] += 1
        bucket["request_count"] += r.request_count
        bucket["input_tokens"] += r.input_tokens
        bucket["cached_tokens"] += r.cached_tokens
        bucket["peak_context_tokens"] = max(bucket["peak_context_tokens"], r.peak_context_tokens)
        bucket["output_tokens"] += r.output_tokens
        bucket["reasoning_tokens"] += r.reasoning_tokens
        if r.billing_mode == "api_usage":
            bucket["api_cost_minor"] += r.cost_minor or 0
    for bucket in by_agent.values():
        b_in = int(bucket["input_tokens"])
        bucket["cache_hit_ratio"] = round(int(bucket["cached_tokens"]) / b_in, 4) if b_in else 0.0
    return {
        "mode": "summary",
        "total_records": len(rows),
        "total_request_count": sum(r.request_count for r in rows),
        "total_input_tokens": total_in,
        "total_cached_tokens": total_cached,
        "cache_hit_ratio": round(total_cached / total_in, 4) if total_in else 0.0,
        "max_peak_context_tokens": max((r.peak_context_tokens for r in rows), default=0),
        "total_output_tokens": sum(r.output_tokens for r in rows),
        "total_reasoning_tokens": sum(r.reasoning_tokens for r in rows),
        "total_api_cost_minor": sum(
            r.cost_minor or 0 for r in rows if r.billing_mode == "api_usage"
        ),
        "by_agent": by_agent,
    }


async def _outbox_list(req: ActionCallRequest, *, state: StateStore) -> Mapping[str, Any]:
    raw_state = optional_str(req.args, "state")
    states: tuple[OutboxState, ...] | None = None
    if raw_state is not None:
        if raw_state not in {"pending", "dispatching", "outcome_unknown", "succeeded", "failed"}:
            raise ValidationFailedError(f"Invalid outbox state '{raw_state}'.")
        st_one: OutboxState = raw_state  # type: ignore[assignment]
        states = (st_one,)
    with state.begin_read() as ro:
        rows = ro.connectors.list_outbox(states=states, limit=5000)
    page, nxt = paginate_items(
        rows, cursor=optional_str(req.args, "cursor"), limit=optional_int(req.args, "limit")
    )
    return {
        "outbox": [
            {
                "outbox_id": o.outbox_id,
                "idempotency_key": o.idempotency_key,
                "connector_id": o.connector_id,
                "action_name": o.action_name,
                "actor_id": o.actor_id,
                "state": o.state,
                "external_ref_id": o.external_ref_id,
                "error_code": o.error_code,
            }
            for o in page
        ],
        "next_cursor": nxt,
    }


async def _audit_list(req: ActionCallRequest, *, state: StateStore) -> Mapping[str, Any]:
    raw_out = optional_str(req.args, "outcome")
    if raw_out is not None and raw_out not in {"allowed", "denied", "error"}:
        raise ValidationFailedError(f"Invalid audit outcome '{raw_out}'.")
    out_lit: AuditOutcome | None = raw_out  # type: ignore[assignment]
    with state.begin_read() as ro:
        rows = ro.audit.list_entries(
            actor_id=optional_str(req.args, "actor_id"),
            outcome=out_lit,
            trace_id=optional_str(req.args, "trace_id"),
            limit=5000,
        )
    page, nxt = paginate_items(
        rows, cursor=optional_str(req.args, "cursor"), limit=optional_int(req.args, "limit")
    )
    return {
        "entries": [
            {
                "audit_id": e.audit_id,
                "occurred_at_ns": e.occurred_at_ns,
                "actor_id": e.actor_id,
                "action": e.action,
                "resource": e.resource,
                "outcome": e.outcome,
                "reason_code": e.reason_code,
                "trace_id": e.trace_id,
            }
            for e in page
        ],
        "next_cursor": nxt,
    }


def build_oversight_actions(*, state: StateStore) -> list[ActionSpec]:
    """Build read-only usage.report, outbox.list, and audit.list action specs."""
    return [
        ActionSpec(
            descriptor=ActionDescriptor(
                "usage.report",
                "usage",
                "Read-only AI token & API usage report (summary or raw).",
                {"type": "object", "properties": {"mode": {"type": "string"}}},
            ),
            handler=functools.partial(_usage_report, state=state),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                "outbox.list",
                "outbox",
                "Read-only inspection of connector_outbox receipts & holds.",
                {"type": "object", "properties": {"state": {"type": "string"}}},
            ),
            handler=functools.partial(_outbox_list, state=state),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                "audit.list",
                "audit",
                "Read-only inspection of append-only security audit_log.",
                {"type": "object", "properties": {"actor_id": {"type": "string"}}},
            ),
            handler=functools.partial(_audit_list, state=state),
        ),
    ]
