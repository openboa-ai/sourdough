"""First-class work_entries, hierarchy validation & elicitation lifecycle."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal, TypedDict

from sourdough.company.events.causal import next_causal_fields
from sourdough.company.governance.agents import DEFAULT_EXECUTIVE_AGENT_ID
from sourdough.company.work.events import (
    clean_agent_id,
    normalize_feedback_hash,
    resolve_active_agent_target,
)
from sourdough.company.work.models import CreateWorkInput, UpdateWorkInput
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.state import UnitOfWork
from sourdough.foundation.contracts.state_models import (
    WorkEntryKind,
    WorkEntryRecord,
    WorkHealth,
    WorkItemRecord,
    WorkKind,
    WorkRelationRecord,
)
from sourdough.foundation.contracts.types import (
    AGENT_ID_PATTERN,
    IdGenerator,
    is_board_principal,
    normalize_agent_id,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    dump_json,
    parse_json_object,
)
from sourdough.foundation.scrubbing import scrub_text

MAX_WORK_DEPTH = 3
_MENTION_RE = re.compile(rf"@({AGENT_ID_PATTERN})")
_VALID_HEALTH = frozenset({"on_track", "at_risk", "off_track"})
_VALID_AUDIENCE = frozenset({"board", "internal"})
_COMMENT_KINDS = frozenset({"comment", "elicitation", "status_update", "verification"})


@dataclass(frozen=True, slots=True)
class AddWorkEntryInput:
    """Parameters for appending a typed entry onto a WorkItem thread."""

    work_id: str
    author_id: str
    body: str
    kind: WorkEntryKind = "comment"
    reply_to_entry_id: int | None = None
    target_id: str | None = None
    await_input: bool = True
    question_schema: JsonMapping | None = None
    health: WorkHealth | None = None
    audience: Literal["board", "internal"] | None = None
    verification: JsonMapping | None = None
    mentions: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    idempotency_key: str | None = None
    shift_id: str | None = None
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None


@dataclass(frozen=True, slots=True)
class WorkEntryResult:
    """Result of appending a work entry plus any derived state transition and events."""

    entry: WorkEntryRecord
    deduplicated: bool
    work: WorkItemRecord
    resolved_elicitation_id: int | None
    targeted_agents: tuple[str, ...]
    events: tuple[EventEnvelope, ...]


@dataclass(frozen=True, slots=True)
class _EntryEventCtx:
    req: AddWorkEntryInput
    entry: WorkEntryRecord
    work: WorkItemRecord
    meta: JsonMapping
    resolved_el_id: int | None
    resumed: bool
    now_ns: int
    ids: IdGenerator
    executive_agent_id: str = DEFAULT_EXECUTIVE_AGENT_ID


class _EnvelopeBaseKwargs(TypedDict):
    """Shared causal and provenance kwargs unpacked into EventEnvelope."""

    event_id: str
    source: str
    actor_id: str
    resource_ref: str
    correlation_id: str
    causation_id: str | None
    loop_depth: int
    occurred_at_ns: int


def extract_entry_mentions(body: str, explicit: Sequence[str] = ()) -> tuple[str, ...]:
    seen: list[str] = []
    for raw in (*explicit, *_MENTION_RE.findall(body)):
        clean = normalize_agent_id(raw)
        if clean and clean not in seen:
            seen.append(clean)
    return tuple(seen)


def _is_board_actor(actor_id: str) -> bool:
    return is_board_principal(actor_id)


def resolve_active_agents(
    uow: UnitOfWork, candidates: Sequence[str], *, exclude_actor: str
) -> tuple[str, ...]:
    actor_clean = clean_agent_id(exclude_actor)
    targets: list[str] = []
    for raw in candidates:
        cid = resolve_active_agent_target(uow, raw)
        if cid is None or cid == actor_clean or cid in targets:
            continue
        targets.append(cid)
    return tuple(targets)


def validate_parent_hierarchy(
    uow: UnitOfWork,
    *,
    child_kind: WorkKind,
    parent_id: str | None,
    work_id: str | None = None,
) -> None:
    """Enforce bounded hierarchy (depth <= 3, acyclic, initiative only under initiative)."""
    if parent_id is None:
        return
    if work_id is not None and parent_id == work_id:
        raise ValidationFailedError("A work item cannot be its own parent.")
    parent = uow.collab.get_work_item(parent_id)
    if parent is None:
        raise NotFoundError(f"Parent work item '{parent_id}' not found.")
    if child_kind == "initiative" and parent.kind != "initiative":
        raise ValidationFailedError(
            "An 'initiative' can only sit at root or beneath another 'initiative'.",
            hint="Use kind='work' for tasks under an existing work item.",
        )
    depth = 1
    cursor: WorkItemRecord | None = parent
    visited: set[str] = {work_id} if work_id else set()
    while cursor is not None:
        if cursor.work_id in visited:
            raise ValidationFailedError(f"Parent hierarchy cycle detected at '{cursor.work_id}'.")
        visited.add(cursor.work_id)
        if depth >= MAX_WORK_DEPTH:
            raise ValidationFailedError(
                f"Work hierarchy depth cannot exceed {MAX_WORK_DEPTH} levels "
                "(initiative -> work -> sub-work).",
                hint="Attach work directly under the parent Initiative or link via relations.",
            )
        cursor = uow.collab.get_work_item(cursor.parent_id) if cursor.parent_id else None
        depth += 1


def _parse_entry_meta(meta_json: str) -> JsonObject:
    return parse_json_object(meta_json)


def has_open_blocking_elicitations(uow: UnitOfWork, work_id: str) -> bool:
    for entry in uow.collab.list_open_elicitations(work_id=work_id):
        if bool(_parse_entry_meta(entry.meta_json).get("await_input", True)):
            return True
    return False


def _build_waiting_graph(uow: UnitOfWork) -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    for w in uow.collab.list_work_items(status="needs_input", limit=500):
        owner = clean_agent_id(w.assignee_id)
        if not owner:
            continue
        for el in uow.collab.list_open_elicitations(work_id=w.work_id):
            meta = _parse_entry_meta(el.meta_json)
            if not meta.get("await_input", True):
                continue
            raw_t = str(meta.get("target_id") or "")
            if raw_t and not _is_board_actor(raw_t):
                t_clean = clean_agent_id(raw_t)
                if t_clean:
                    graph.setdefault(owner, set()).add(t_clean)
    return graph


def check_elicitation_mutual_wait(uow: UnitOfWork, *, requester_id: str, target_id: str) -> None:
    """Fail closed (409) when target_id transitively awaits input from requester_id."""
    req_clean = clean_agent_id(requester_id)
    tgt_clean = clean_agent_id(target_id)
    if not req_clean or not tgt_clean or _is_board_actor(target_id):
        return
    if req_clean == tgt_clean:
        raise ValidationFailedError("An employee cannot elicit input from themselves.")
    waiting_graph = _build_waiting_graph(uow)
    frontier = [tgt_clean]
    visited: set[str] = set()
    while frontier:
        node = frontier.pop()
        if node == req_clean:
            raise PreconditionFailedError(
                f"Mutual-wait deadlock detected between '{req_clean}' and '{tgt_clean}'.",
                hint="Answer the pending elicitation from that colleague first or escalate to ceo.",
            )
        if node not in visited:
            visited.add(node)
            frontier.extend(waiting_graph.get(node, ()))


def _build_elicitation_meta(req: AddWorkEntryInput, uow: UnitOfWork) -> JsonObject:
    if not req.target_id or not req.target_id.strip():
        raise ValidationFailedError("kind='elicitation' requires 'target_id'.")
    raw_target = req.target_id.strip()
    if _is_board_actor(raw_target):
        norm_target = raw_target
    else:
        resolved = resolve_active_agent_target(uow, raw_target)
        if resolved is None:
            raise NotFoundError(f"Active elicitation target '{raw_target}' not found.")
        if req.await_input:
            check_elicitation_mutual_wait(uow, requester_id=req.author_id, target_id=resolved)
        norm_target = resolved
    return {
        "target_id": norm_target,
        "await_input": bool(req.await_input),
        "question_schema": dict(req.question_schema) if req.question_schema else None,
        "resolved": False,
        "resolved_by_entry_id": None,
    }


def _build_entry_meta(req: AddWorkEntryInput, work: WorkItemRecord, uow: UnitOfWork) -> JsonObject:
    if req.kind == "elicitation":
        return _build_elicitation_meta(req, uow)
    if req.kind == "status_update":
        if req.health not in _VALID_HEALTH:
            raise ValidationFailedError(
                "kind='status_update' requires health in ('on_track', 'at_risk', 'off_track')."
            )
        aud = req.audience or ("board" if work.kind == "initiative" else "internal")
        if aud not in _VALID_AUDIENCE:
            raise ValidationFailedError("audience must be 'board' or 'internal'.")
        return {"health": req.health, "audience": aud}
    if req.kind == "verification":
        if not isinstance(req.verification, Mapping):
            raise ValidationFailedError(
                "kind='verification' requires a 'verification' receipt dict."
            )
        raw_checks = req.verification.get("checks")
        return {
            "commit_sha": str(req.verification.get("commit_sha") or ""),
            "passed": bool(req.verification.get("passed", False)),
            "checks": list(raw_checks) if isinstance(raw_checks, (list, tuple)) else [],
        }
    return {}


def _maybe_resolve_elicitation(
    uow: UnitOfWork,
    *,
    work: WorkItemRecord,
    saved_entry: WorkEntryRecord,
    now_ns: int,
) -> tuple[WorkItemRecord, int | None, bool]:
    if saved_entry.reply_to_entry_id is None:
        return work, None, False
    parent = uow.collab.get_work_entry(saved_entry.reply_to_entry_id)
    if parent is None or parent.kind != "elicitation":
        return work, None, False
    meta = _parse_entry_meta(parent.meta_json)
    if meta.get("resolved") is True:
        return work, None, False
    meta["resolved"] = True
    meta["resolved_by_entry_id"] = saved_entry.entry_id
    uow.collab.update_work_entry_meta(parent.entry_id, meta_json=dump_json(meta, sort_keys=True))
    resumed = False
    if work.status == "needs_input" and not has_open_blocking_elicitations(uow, work.work_id):
        work = uow.collab.update_work_item_cas(
            replace(work, status="in_progress", updated_at_ns=now_ns),
            expected_version=work.version,
        )
        resumed = True
    return work, parent.entry_id, resumed


def _build_entry_events(
    uow: UnitOfWork, ctx: _EntryEventCtx
) -> tuple[tuple[str, ...], list[EventEnvelope]]:
    ev_id = ctx.ids.new_id("ev")
    depth, corr, caus = next_causal_fields(
        actor_id=ctx.req.author_id,
        trigger_loop_depth=ctx.req.trigger_loop_depth,
        correlation_id=ctx.req.correlation_id,
        causation_id=ctx.req.causation_id,
        fallback_correlation_id=ev_id,
    )
    mentions = extract_entry_mentions(ctx.entry.body, ctx.req.mentions)
    base_kw: _EnvelopeBaseKwargs = {
        "event_id": ev_id,
        "source": "core.collab",
        "actor_id": ctx.req.author_id,
        "resource_ref": f"work:{ctx.work.work_id}",
        "correlation_id": corr,
        "causation_id": caus,
        "loop_depth": depth,
        "occurred_at_ns": ctx.now_ns,
    }
    if ctx.entry.kind == "elicitation":
        raw_t = str(ctx.meta.get("target_id") or "")
        targets = resolve_active_agents(uow, [raw_t], exclude_actor=ctx.req.author_id)
        return targets, [
            EventEnvelope(
                topic="work.input_requested",
                target_ids=targets,
                dedupe_key=f"work-elicit:{ctx.work.work_id}:{ctx.entry.entry_id}",
                payload={
                    "work_id": ctx.work.work_id,
                    "entry_id": ctx.entry.entry_id,
                    "target_id": raw_t,
                    "await_input": bool(ctx.meta.get("await_input", True)),
                },
                **base_kw,
            )
        ]
    if ctx.resolved_el_id is not None:
        targets = resolve_active_agents(
            uow,
            [ctx.work.assignee_id or ctx.executive_agent_id, *mentions],
            exclude_actor=ctx.req.author_id,
        )
        return targets, [
            EventEnvelope(
                topic="work.input_provided",
                target_ids=targets,
                dedupe_key=f"work-elicit-ans:{ctx.work.work_id}:{ctx.entry.entry_id}",
                payload={
                    "work_id": ctx.work.work_id,
                    "entry_id": ctx.entry.entry_id,
                    "resolved_elicitation_id": ctx.resolved_el_id,
                    "resumed_to_in_progress": ctx.resumed,
                },
                **base_kw,
            )
        ]
    if ctx.entry.kind == "status_update":
        targets = resolve_active_agents(uow, mentions, exclude_actor=ctx.req.author_id)
        return targets, [
            EventEnvelope(
                topic="work.status_updated",
                target_ids=targets,
                dedupe_key=f"work-status:{ctx.work.work_id}:{ctx.entry.entry_id}",
                payload={
                    "work_id": ctx.work.work_id,
                    "entry_id": ctx.entry.entry_id,
                    "health": ctx.meta.get("health"),
                    "audience": ctx.meta.get("audience"),
                },
                **base_kw,
            )
        ]
    wake_list = list(mentions)
    if _is_board_actor(ctx.req.author_id):
        if ctx.work.assignee_id:
            wake_list.append(ctx.work.assignee_id)
        elif not wake_list:
            wake_list.append(ctx.executive_agent_id)
    targets = resolve_active_agents(uow, wake_list, exclude_actor=ctx.req.author_id)
    return targets, [
        EventEnvelope(
            topic="work.commented",
            target_ids=targets,
            dedupe_key=f"work-comment:{ctx.work.work_id}:{ctx.entry.entry_id}",
            payload={
                "work_id": ctx.work.work_id,
                "entry_id": ctx.entry.entry_id,
                "kind": ctx.entry.kind,
                "reply_to_entry_id": ctx.entry.reply_to_entry_id,
            },
            **base_kw,
        )
    ]


def execute_add_entry(
    uow: UnitOfWork,
    req: AddWorkEntryInput,
    *,
    now_ns: int,
    ids: IdGenerator,
    executive_agent_id: str = DEFAULT_EXECUTIVE_AGENT_ID,
) -> WorkEntryResult:
    """Persist one typed work_entry, apply elicitation/health side-effects & build events."""
    if req.kind not in _COMMENT_KINDS:
        raise ValidationFailedError(
            f"work.comment does not accept kind='{req.kind}'. "
            "Allowed: comment, elicitation, status_update, verification."
        )
    clean_body = scrub_text(req.body.strip())
    if not clean_body:
        raise ValidationFailedError("Entry body cannot be empty.")
    work = uow.collab.get_work_item(req.work_id)
    if work is None:
        raise NotFoundError(f"Work item '{req.work_id}' not found.")

    meta = _build_entry_meta(req, work, uow)
    mentions = extract_entry_mentions(clean_body, req.mentions)
    saved, deduped = uow.collab.add_work_entry(
        WorkEntryRecord(
            entry_id=0,
            work_id=work.work_id,
            author_id=req.author_id,
            kind=req.kind,
            reply_to_entry_id=req.reply_to_entry_id,
            idempotency_key=req.idempotency_key,
            body=clean_body,
            body_hash=normalize_feedback_hash(clean_body),
            mentions_json=dump_json(list(mentions), sort_keys=False),
            links_json=dump_json(list(req.links), sort_keys=False),
            meta_json=dump_json(meta, sort_keys=True),
            shift_id=req.shift_id,
            created_at_ns=now_ns,
        )
    )
    if deduped:
        return WorkEntryResult(
            entry=saved,
            deduplicated=True,
            work=work,
            resolved_elicitation_id=None,
            targeted_agents=(),
            events=(),
        )

    actor_clean = clean_agent_id(req.author_id)
    if (
        req.kind == "elicitation"
        and bool(meta.get("await_input", True))
        and work.status in ("open", "in_progress")
        and actor_clean is not None
        and actor_clean == work.assignee_id
    ):
        work = uow.collab.update_work_item_cas(
            replace(work, status="needs_input", updated_at_ns=now_ns),
            expected_version=work.version,
        )
    elif req.kind == "status_update" and req.health is not None:
        work = uow.collab.update_work_item_cas(
            replace(work, health=req.health, updated_at_ns=now_ns),
            expected_version=work.version,
        )

    work, resolved_el_id, resumed = _maybe_resolve_elicitation(
        uow, work=work, saved_entry=saved, now_ns=now_ns
    )
    targets, events = _build_entry_events(
        uow,
        _EntryEventCtx(
            req, saved, work, meta, resolved_el_id, resumed, now_ns, ids, executive_agent_id
        ),
    )
    return WorkEntryResult(
        entry=saved,
        deduplicated=False,
        work=work,
        resolved_elicitation_id=resolved_el_id,
        targeted_agents=targets,
        events=tuple(events),
    )


def validate_create_input(req: CreateWorkInput) -> None:
    if not req.title.strip():
        raise ValidationFailedError("Work item title cannot be empty.")
    if not (0 <= req.priority <= 4):
        raise ValidationFailedError("Work item priority must be between 0 and 4.")
    if req.kind not in {"initiative", "work"}:
        raise ValidationFailedError("Work item kind must be 'initiative' or 'work'.")
    if req.status not in {"open", "triage"}:
        raise ValidationFailedError("Initial work status must be 'open' or 'triage'.")


def check_create_targets(uow: UnitOfWork, req: CreateWorkInput) -> bool:
    has_open_blocker = False
    for bid in req.blocked_by:
        blocker = uow.collab.get_work_item(bid)
        if blocker is None:
            raise NotFoundError(f"Blocker work item '{bid}' not found.")
        if blocker.status != "done":
            has_open_blocker = True
    for target_id in (*req.follows_up, *req.relates_to):
        if uow.collab.get_work_item(target_id) is None:
            raise NotFoundError(f"Related work item '{target_id}' not found.")
    return has_open_blocker


def attach_create_relations(
    uow: UnitOfWork, saved: WorkItemRecord, req: CreateWorkInput, *, now_ns: int
) -> None:
    for bid in req.blocked_by:
        uow.collab.add_relation(
            WorkRelationRecord(bid, saved.work_id, "blocks", req.created_by, now_ns)
        )
    for fid in req.follows_up:
        uow.collab.add_relation(
            WorkRelationRecord(saved.work_id, fid, "follows_up", req.created_by, now_ns)
        )
    for rid in req.relates_to:
        uow.collab.add_relation(
            WorkRelationRecord(saved.work_id, rid, "relates_to", req.created_by, now_ns)
        )


def apply_relation_edits(
    uow: UnitOfWork, cur: WorkItemRecord, req: UpdateWorkInput, *, now_ns: int
) -> None:
    for bid in req.add_blocked_by:
        if uow.collab.get_work_item(bid) is None:
            raise NotFoundError(f"Blocker work item '{bid}' not found.")
        uow.collab.add_relation(
            WorkRelationRecord(bid, cur.work_id, "blocks", req.actor_id, now_ns)
        )
    for bid in req.remove_blocked_by:
        uow.collab.remove_relation(bid, cur.work_id, "blocks")
    for fid in req.add_follows_up:
        if uow.collab.get_work_item(fid) is None:
            raise NotFoundError(f"Follow-up target work item '{fid}' not found.")
        uow.collab.add_relation(
            WorkRelationRecord(cur.work_id, fid, "follows_up", req.actor_id, now_ns)
        )
    for rid in req.add_relates_to:
        if uow.collab.get_work_item(rid) is None:
            raise NotFoundError(f"Related work item '{rid}' not found.")
        uow.collab.add_relation(
            WorkRelationRecord(cur.work_id, rid, "relates_to", req.actor_id, now_ns)
        )
