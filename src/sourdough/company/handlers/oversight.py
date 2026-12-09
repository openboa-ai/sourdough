"""3 read-only reconciliation/oversight Core actions: usage.report, outbox.list, audit.list."""

from __future__ import annotations

import functools
from typing import Literal, TypedDict

from pydantic import StrictInt

from sourdough.company.handlers.common import (
    ActionArgsModel,
    ActionSpec,
    paginate_items,
    typed_action,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import AuditOutcome, OutboxState
from sourdough.foundation.contracts.types import normalize_agent_id
from sourdough.foundation.json_codec import JsonMapping


class _UsageAgentBucket(TypedDict):
    records: int
    request_count: int
    input_tokens: int
    cached_tokens: int
    peak_context_tokens: int
    output_tokens: int
    reasoning_tokens: int
    api_cost_minor: int
    cache_hit_ratio: float


class UsageReportArgs(ActionArgsModel):
    mode: Literal["summary", "raw"] = "summary"
    agent_id: str | None = None
    cursor: str | None = None
    limit: StrictInt | None = None


class OutboxListArgs(ActionArgsModel):
    connector_name: str | None = None
    connector_id: str | None = None
    state: OutboxState | None = None
    cursor: str | None = None
    limit: StrictInt | None = None


class AuditListArgs(ActionArgsModel):
    actor_id: str | None = None
    action: str | None = None
    outcome: AuditOutcome | None = None
    trace_id: str | None = None
    cursor: str | None = None
    limit: StrictInt | None = None


def _resolve_usage_agent_id(actor_id: str, raw_agent: object) -> str | None:
    caller = normalize_agent_id(actor_id) if actor_id.startswith("agent:") else None
    if not isinstance(raw_agent, str) or not raw_agent.strip():
        return None
    stripped = raw_agent.strip()
    if stripped.lower() == "self":
        return caller or None
    return normalize_agent_id(stripped) or stripped


def _usage_report_context(req: ActionCallRequest) -> JsonMapping:
    """Compute {target_agent_id, is_self} for usage.report (omitted agent_id -> org-wide)."""
    caller = normalize_agent_id(req.actor_id) if req.actor_id.startswith("agent:") else None
    target = _resolve_usage_agent_id(req.actor_id, req.args.get("agent_id")) or ""
    return {"target_agent_id": target, "is_self": bool(caller and target and caller == target)}


async def _usage_report(
    req: ActionCallRequest, args: UsageReportArgs, *, state: StateStore
) -> JsonMapping:
    effective_agent_id = _resolve_usage_agent_id(req.actor_id, args.agent_id)
    with state.begin_read() as ro:
        rows = ro.ledger.list_usage(agent_id=effective_agent_id, limit=5000)
    if args.mode == "raw":
        page, nxt = paginate_items(rows, cursor=args.cursor, limit=args.limit)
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
    by_agent: dict[str, _UsageAgentBucket] = {}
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
                "cache_hit_ratio": 0.0,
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
        b_in = bucket["input_tokens"]
        bucket["cache_hit_ratio"] = round(bucket["cached_tokens"] / b_in, 4) if b_in else 0.0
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


async def _outbox_list(
    req: ActionCallRequest, args: OutboxListArgs, *, state: StateStore
) -> JsonMapping:
    del req
    states = (args.state,) if args.state is not None else None
    with state.begin_read() as ro:
        rows = list(ro.connectors.list_outbox(states=states, limit=5000))
        target_conn_id = args.connector_id
        if args.connector_name is not None:
            conn = ro.connectors.get_connector(args.connector_name)
            if conn is None or (target_conn_id is not None and conn.connector_id != target_conn_id):
                rows = []
            else:
                target_conn_id = conn.connector_id
    if target_conn_id is not None:
        rows = [r for r in rows if r.connector_id == target_conn_id]
    page, nxt = paginate_items(rows, cursor=args.cursor, limit=args.limit)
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


async def _audit_list(
    req: ActionCallRequest, args: AuditListArgs, *, state: StateStore
) -> JsonMapping:
    del req
    with state.begin_read() as ro:
        rows = list(
            ro.audit.list_entries(
                actor_id=args.actor_id,
                outcome=args.outcome,
                trace_id=args.trace_id,
                limit=5000,
            )
        )
    if args.action is not None:
        rows = [e for e in rows if e.action == args.action]
    page, nxt = paginate_items(rows, cursor=args.cursor, limit=args.limit)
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
        typed_action(
            UsageReportArgs,
            functools.partial(_usage_report, state=state),
            descriptor=ActionDescriptor(
                "usage.report",
                "usage",
                "Read-only AI token & API usage report (summary or raw; supports agent_id='self').",
                {},
            ),
            context_fn=_usage_report_context,
        ),
        typed_action(
            OutboxListArgs,
            functools.partial(_outbox_list, state=state),
            descriptor=ActionDescriptor(
                "outbox.list",
                "outbox",
                "Read-only inspection of connector_outbox receipts & holds.",
                {},
            ),
        ),
        typed_action(
            AuditListArgs,
            functools.partial(_audit_list, state=state),
            descriptor=ActionDescriptor(
                "audit.list",
                "audit",
                "Read-only inspection of append-only security audit_log.",
                {},
            ),
        ),
    ]
