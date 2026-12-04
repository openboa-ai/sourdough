"""6 workflow-consolidated work.* Core actions (list, get, create, update, comment, outcome)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import partial
from typing import Any, Literal

from sourdough.company.collab import (
    AddWorkEntryInput,
    CreateWorkInput,
    FollowUpWorkSpec,
    OutcomeAttribution,
    OutcomeVerdict,
    RecordOutcomeInput,
    UpdateWorkInput,
    WorkBoardService,
    WorkItemDetails,
)
from sourdough.company.handlers.common import (
    ActionSpec,
    optional_int,
    optional_str,
    paginate_items,
    require_str,
    str_tuple,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state_models import (
    WorkEntryKind,
    WorkEntryRecord,
    WorkHealth,
    WorkItemRecord,
    WorkKind,
    WorkOutcomeStatus,
    WorkQueryFilter,
    WorkStatus,
)
from sourdough.foundation.errors import ValidationFailedError

_VALID_STATUSES = frozenset(
    {"triage", "open", "blocked", "in_progress", "needs_input", "in_review", "done", "cancelled"}
)
_VALID_KINDS = frozenset({"initiative", "work"})
_VALID_OUTCOMES = frozenset({"none", "pending", "exceeded", "met", "missed", "mixed"})
_VALID_ENTRY_KINDS = frozenset({"comment", "elicitation", "status_update", "verification"})
_VALID_HEALTH = frozenset({"on_track", "at_risk", "off_track"})
_VALID_VERDICTS = frozenset({"exceeded", "met", "missed", "mixed"})
_VALID_ATTRIBUTIONS = frozenset({"skill", "variance", "process_gap", "external_shock"})


def _parse_status(raw: str | None) -> WorkStatus | None:
    if raw is None:
        return None
    if raw not in _VALID_STATUSES:
        raise ValidationFailedError(f"Invalid work status '{raw}'.")
    return raw  # type: ignore[return-value]


def _parse_kind(raw: str | None) -> WorkKind | None:
    if raw is None:
        return None
    if raw not in _VALID_KINDS:
        raise ValidationFailedError(f"Invalid work kind '{raw}' (expected 'initiative' or 'work').")
    return raw  # type: ignore[return-value]


def _parse_outcome_status(raw: str | None) -> WorkOutcomeStatus | None:
    if raw is None:
        return None
    if raw not in _VALID_OUTCOMES:
        raise ValidationFailedError(f"Invalid outcome_status '{raw}'.")
    return raw  # type: ignore[return-value]


def _serialize_entry(entry: WorkEntryRecord) -> dict[str, Any]:
    return {
        "entry_id": entry.entry_id,
        "work_id": entry.work_id,
        "author_id": entry.author_id,
        "kind": entry.kind,
        "reply_to_entry_id": entry.reply_to_entry_id,
        "body": entry.body,
        "mentions": json.loads(entry.mentions_json or "[]"),
        "links": json.loads(entry.links_json or "[]"),
        "meta": json.loads(entry.meta_json or "{}"),
        "shift_id": entry.shift_id,
        "created_at_ns": entry.created_at_ns,
    }


def _serialize_work(item: WorkItemRecord, *, concise: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "work_id": item.work_id,
        "kind": item.kind,
        "title": item.title,
        "status": item.status,
        "health": item.health,
        "outcome_status": item.outcome_status,
        "priority": item.priority,
        "assignee_id": item.assignee_id,
        "reviewer_id": item.reviewer_id,
        "parent_id": item.parent_id,
        "version": item.version,
        "updated_at_ns": item.updated_at_ns,
    }
    if not concise:
        out["description"] = item.description
        out["created_by"] = item.created_by
        out["links"] = json.loads(item.links_json or "[]")
        out["expected_outcome"] = item.expected_outcome
        out["outcome_summary"] = item.outcome_summary
        out["outcome_review_at_ns"] = item.outcome_review_at_ns
        out["created_at_ns"] = item.created_at_ns
        out["due_at_ns"] = item.due_at_ns
        out["completed_at_ns"] = item.completed_at_ns
    return out


def _serialize_details(det: WorkItemDetails, *, include_entries: bool = True) -> dict[str, Any]:
    data = _serialize_work(det.item, concise=False)
    data["blocked_by"] = list(det.blocked_by)
    data["blocked_by_count"] = len(det.blocked_by)
    data["dependents"] = list(det.dependents)
    data["blocks"] = list(det.dependents)
    data["follows_up"] = list(det.follows_up)
    data["followed_by"] = list(det.followed_by)
    data["relates_to"] = list(det.relates_to)
    data["parent_title"] = det.parent_title
    data["children"] = [
        {
            "work_id": c.work_id,
            "kind": c.kind,
            "title": c.title,
            "status": c.status,
            "assignee_id": c.assignee_id,
            "outcome_status": c.outcome_status,
        }
        for c in det.children
    ]
    data["open_elicitations"] = [_serialize_entry(e) for e in det.open_elicitations]
    if include_entries:
        data["entries"] = [_serialize_entry(e) for e in det.entries]
        st = det.execution_stats
        data["execution_stats"] = {
            "shift_count": st.shift_count,
            "total_input_tokens": st.total_input_tokens,
            "total_cached_tokens": st.total_cached_tokens,
            "total_output_tokens": st.total_output_tokens,
            "total_api_cost_minor": st.total_api_cost_minor,
            "last_shift_id": st.last_shift_id,
            "last_shift_at_ns": st.last_shift_at_ns,
        }
    return data


def _work_resource(req: ActionCallRequest) -> str:
    wid = req.args.get("work_id")
    return f"work:{wid}" if isinstance(wid, str) and wid else "work:*"


def _parse_follow_ups(raw: Any) -> tuple[FollowUpWorkSpec, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValidationFailedError("follow_ups must be a JSON array of work specs.")
    specs: list[FollowUpWorkSpec] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ValidationFailedError(f"follow_ups[{idx}] must be an object.")
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValidationFailedError(f"follow_ups[{idx}].title is required.")
        prio = item.get("priority", 2)
        specs.append(
            FollowUpWorkSpec(
                title=title.strip(),
                description=str(item.get("description") or ""),
                priority=int(prio) if isinstance(prio, int) else 2,
                assignee_id=str(item["assignee_id"]) if item.get("assignee_id") else None,
                reviewer_id=str(item["reviewer_id"]) if item.get("reviewer_id") else None,
                expected_outcome=str(item.get("expected_outcome") or ""),
            )
        )
    return tuple(specs)


def _build_comment_input(req: ActionCallRequest) -> AddWorkEntryInput:
    raw_kind = optional_str(req.args, "kind") or "comment"
    if raw_kind not in _VALID_ENTRY_KINDS:
        raise ValidationFailedError(
            f"Invalid entry kind '{raw_kind}'. "
            "Expected: comment, elicitation, status_update, verification."
        )
    kind: WorkEntryKind = raw_kind  # type: ignore[assignment]
    raw_health = optional_str(req.args, "health")
    if raw_health is not None and raw_health not in _VALID_HEALTH:
        raise ValidationFailedError(f"Invalid health '{raw_health}'.")
    health: WorkHealth | None = raw_health  # type: ignore[assignment]
    raw_aud = optional_str(req.args, "audience")
    if raw_aud is not None and raw_aud not in {"board", "internal"}:
        raise ValidationFailedError("audience must be 'board' or 'internal'.")
    aud: Literal["board", "internal"] | None = raw_aud  # type: ignore[assignment]
    q_schema = req.args.get("question_schema")
    if q_schema is not None and not isinstance(q_schema, Mapping):
        raise ValidationFailedError("question_schema must be an object.")
    verif = req.args.get("verification")
    if verif is not None and not isinstance(verif, Mapping):
        raise ValidationFailedError("verification must be an object.")
    return AddWorkEntryInput(
        work_id=require_str(req.args, "work_id"),
        author_id=req.actor_id,
        body=require_str(req.args, "body"),
        kind=kind,
        reply_to_entry_id=optional_int(req.args, "reply_to_entry_id"),
        target_id=optional_str(req.args, "target_id"),
        await_input=bool(req.args.get("await_input", True)),
        question_schema=q_schema,
        health=health,
        audience=aud,
        verification=verif,
        mentions=str_tuple(req.args, "mentions"),
        links=str_tuple(req.args, "links"),
        idempotency_key=req.idempotency_key or optional_str(req.args, "idempotency_key"),
        shift_id=req.shift_id,
        trigger_loop_depth=req.trigger_loop_depth,
        correlation_id=req.correlation_id,
        causation_id=req.causation_id,
    )


def _build_outcome_input(req: ActionCallRequest) -> RecordOutcomeInput:
    raw_verdict = require_str(req.args, "verdict")
    if raw_verdict not in _VALID_VERDICTS:
        raise ValidationFailedError(f"Invalid outcome verdict '{raw_verdict}'.")
    verdict: OutcomeVerdict = raw_verdict  # type: ignore[assignment]
    raw_attr = optional_str(req.args, "attribution")
    if raw_attr is not None and raw_attr not in _VALID_ATTRIBUTIONS:
        raise ValidationFailedError(f"Invalid attribution '{raw_attr}'.")
    attr: OutcomeAttribution | None = raw_attr  # type: ignore[assignment]
    metrics = req.args.get("metrics")
    if metrics is not None and not isinstance(metrics, Mapping):
        raise ValidationFailedError("metrics must be a JSON object.")
    return RecordOutcomeInput(
        work_id=require_str(req.args, "work_id"),
        actor_id=req.actor_id,
        verdict=verdict,
        summary=require_str(req.args, "summary"),
        details=optional_str(req.args, "details") or "",
        attribution=attr,
        metrics=metrics,
        links=str_tuple(req.args, "links"),
        mentions=str_tuple(req.args, "mentions"),
        follow_ups=_parse_follow_ups(req.args.get("follow_ups")),
        idempotency_key=req.idempotency_key or optional_str(req.args, "idempotency_key"),
        shift_id=req.shift_id,
        trigger_loop_depth=req.trigger_loop_depth,
        correlation_id=req.correlation_id,
        causation_id=req.causation_id,
    )


async def _handle_list(board: WorkBoardService, req: ActionCallRequest) -> Mapping[str, Any]:
    items = board.list_items(
        WorkQueryFilter(
            status=_parse_status(optional_str(req.args, "status")),
            assignee_id=optional_str(req.args, "assignee_id"),
            reviewer_id=optional_str(req.args, "reviewer_id"),
            kind=_parse_kind(optional_str(req.args, "kind")),
            outcome_status=_parse_outcome_status(optional_str(req.args, "outcome_status")),
            parent_id=optional_str(req.args, "parent_id"),
            priority_max=optional_int(req.args, "priority_max"),
            limit=5000,
        )
    )
    page, nxt = paginate_items(
        items, cursor=optional_str(req.args, "cursor"), limit=optional_int(req.args, "limit")
    )
    if bool(req.args.get("concise", True)):
        return {"items": [_serialize_work(w, concise=True) for w in page], "next_cursor": nxt}
    details = board.get_details_batch([w.work_id for w in page])
    return {
        "items": [_serialize_details(d, include_entries=False) for d in details],
        "next_cursor": nxt,
    }


async def _handle_get(board: WorkBoardService, req: ActionCallRequest) -> Mapping[str, Any]:
    det = board.get_details(
        require_str(req.args, "work_id"),
        entries_limit=optional_int(req.args, "entries_limit") or 20,
        after_entry_id=optional_int(req.args, "after_entry_id"),
    )
    return _serialize_details(det, include_entries=True)


async def _handle_create(board: WorkBoardService, req: ActionCallRequest) -> Mapping[str, Any]:
    title = require_str(req.args, "title")
    kind = _parse_kind(optional_str(req.args, "kind")) or "work"
    init_status = _parse_status(optional_str(req.args, "status")) or "open"
    if req.dry_run:
        return {
            "dry_run": True,
            "title": title,
            "kind": kind,
            "status": init_status,
            "blocked_by": list(str_tuple(req.args, "blocked_by")),
        }
    raw_prio = optional_int(req.args, "priority")
    saved, deduped = await board.create_item(
        CreateWorkInput(
            title=title,
            created_by=req.actor_id,
            kind=kind,
            status=init_status,
            description=optional_str(req.args, "description") or "",
            priority=raw_prio if raw_prio is not None else 2,
            assignee_id=optional_str(req.args, "assignee_id"),
            reviewer_id=optional_str(req.args, "reviewer_id"),
            parent_id=optional_str(req.args, "parent_id"),
            expected_outcome=optional_str(req.args, "expected_outcome") or "",
            outcome_review_at_ns=optional_int(req.args, "outcome_review_at_ns"),
            links=str_tuple(req.args, "links"),
            blocked_by=str_tuple(req.args, "blocked_by"),
            follows_up=str_tuple(req.args, "follows_up"),
            relates_to=str_tuple(req.args, "relates_to"),
            idempotency_key=req.idempotency_key or optional_str(req.args, "idempotency_key"),
            due_at_ns=optional_int(req.args, "due_at_ns"),
            trigger_loop_depth=req.trigger_loop_depth,
            correlation_id=req.correlation_id,
            causation_id=req.causation_id,
        )
    )
    out = _serialize_work(saved, concise=False)
    out["deduplicated"] = deduped
    return out


async def _handle_update(board: WorkBoardService, req: ActionCallRequest) -> Mapping[str, Any]:
    wid = require_str(req.args, "work_id")
    exp_ver = optional_int(req.args, "expected_version")
    if exp_ver is None:
        raise ValidationFailedError(
            "work.update requires integer 'expected_version' for CAS safety.",
            hint=f"Call work.get for '{wid}' first to read the current version.",
        )
    status = _parse_status(optional_str(req.args, "status"))
    if req.dry_run:
        return {"dry_run": True, "work_id": wid, "expected_version": exp_ver, "status": status}
    links = str_tuple(req.args, "links") if "links" in req.args else None
    saved, unblocked = await board.update_item(
        UpdateWorkInput(
            work_id=wid,
            expected_version=exp_ver,
            actor_id=req.actor_id,
            claim=bool(req.args.get("claim", False)),
            override_blockers=bool(req.args.get("override_blockers", False)),
            status=status,
            title=optional_str(req.args, "title"),
            description=optional_str(req.args, "description"),
            priority=optional_int(req.args, "priority"),
            assignee_id=optional_str(req.args, "assignee_id"),
            reviewer_id=optional_str(req.args, "reviewer_id"),
            parent_id=optional_str(req.args, "parent_id"),
            expected_outcome=optional_str(req.args, "expected_outcome"),
            outcome_review_at_ns=optional_int(req.args, "outcome_review_at_ns"),
            due_at_ns=optional_int(req.args, "due_at_ns"),
            links=links,
            add_blocked_by=str_tuple(req.args, "add_blocked_by"),
            remove_blocked_by=str_tuple(req.args, "remove_blocked_by"),
            add_follows_up=str_tuple(req.args, "add_follows_up"),
            add_relates_to=str_tuple(req.args, "add_relates_to"),
            review_feedback=optional_str(req.args, "review_feedback"),
            shift_id=req.shift_id,
            trigger_loop_depth=req.trigger_loop_depth,
            correlation_id=req.correlation_id,
            causation_id=req.causation_id,
        )
    )
    out = _serialize_work(saved, concise=False)
    out["unblocked_work_ids"] = list(unblocked)
    return out


async def _handle_comment(board: WorkBoardService, req: ActionCallRequest) -> Mapping[str, Any]:
    inp = _build_comment_input(req)
    if req.dry_run:
        return {
            "dry_run": True,
            "work_id": inp.work_id,
            "kind": inp.kind,
            "body_len": len(inp.body),
        }
    res = await board.add_entry(inp)
    return {
        "entry": _serialize_entry(res.entry),
        "work_status": res.work.status,
        "work_version": res.work.version,
        "deduplicated": res.deduplicated,
        "resolved_elicitation_id": res.resolved_elicitation_id,
        "targeted_agents": list(res.targeted_agents),
    }


async def _handle_record_outcome(
    board: WorkBoardService, req: ActionCallRequest
) -> Mapping[str, Any]:
    inp = _build_outcome_input(req)
    if req.dry_run:
        return {
            "dry_run": True,
            "work_id": inp.work_id,
            "verdict": inp.verdict,
            "follow_up_count": len(inp.follow_ups),
        }
    res = await board.record_outcome(inp)
    return {
        "entry": _serialize_entry(res.entry),
        "work": _serialize_work(res.work, concise=False),
        "deduplicated": res.deduplicated,
        "follow_up_works": [_serialize_work(w, concise=True) for w in res.follow_up_works],
    }


def build_work_actions(board: WorkBoardService) -> list[ActionSpec]:
    """Build the 6 canonical work.* action specs."""
    return [
        ActionSpec(
            descriptor=ActionDescriptor(
                name="work.list",
                namespace="work",
                summary="List initiatives and work items (concise by default, cursor paginated).",
                input_schema={"type": "object"},
            ),
            handler=partial(_handle_list, board),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="work.get",
                namespace="work",
                summary="Get a work item with hierarchy, relations, entries & shift economics.",
                input_schema={"type": "object", "required": ["work_id"]},
            ),
            handler=partial(_handle_get, board),
            resource_fn=_work_resource,
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="work.create",
                namespace="work",
                summary="Create an initiative or work item with relations & expected outcome.",
                input_schema={"type": "object", "required": ["title"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=partial(_handle_create, board),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="work.update",
                namespace="work",
                summary="CAS update work item (claim, status, assignee, relations, feedback).",
                input_schema={"type": "object", "required": ["work_id", "expected_version"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=partial(_handle_update, board),
            resource_fn=_work_resource,
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="work.comment",
                namespace="work",
                summary="Append a typed work entry (comment, elicitation, status, verification).",
                input_schema={"type": "object", "required": ["work_id", "body"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=partial(_handle_comment, board),
            resource_fn=_work_resource,
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="work.record_outcome",
                namespace="work",
                summary="Record post-completion business outcome & spawn follow-up works.",
                input_schema={"type": "object", "required": ["work_id", "verdict", "summary"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=partial(_handle_record_outcome, board),
            resource_fn=_work_resource,
        ),
    ]
