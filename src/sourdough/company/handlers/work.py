"""7 workflow-consolidated work.* Core actions."""

from __future__ import annotations

from functools import partial

from sourdough.company.handlers.common import ActionSpec, paginate_items, typed_action
from sourdough.company.handlers.work_models import (
    WorkCommentArgs,
    WorkCreateArgs,
    WorkGetArgs,
    WorkListArgs,
    WorkRecordOutcomeArgs,
    WorkUpdateArgs,
    WorkValidateArgs,
)
from sourdough.company.work import (
    AddWorkEntryInput,
    CreateWorkInput,
    FollowUpWorkSpec,
    RecordOutcomeInput,
    UpdateWorkInput,
    WorkBoardService,
    WorkItemDetails,
    WorkValidationService,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state_models import (
    WorkEntryRecord,
    WorkItemRecord,
    WorkQueryFilter,
)
from sourdough.foundation.errors import PreconditionFailedError
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    dump_json,
    parse_json_list,
    parse_json_object,
)


def _serialize_entry(entry: WorkEntryRecord) -> JsonObject:
    return {
        "entry_id": entry.entry_id,
        "work_id": entry.work_id,
        "author_id": entry.author_id,
        "kind": entry.kind,
        "reply_to_entry_id": entry.reply_to_entry_id,
        "body": entry.body,
        "mentions": parse_json_list(entry.mentions_json),
        "links": parse_json_list(entry.links_json),
        "meta": parse_json_object(entry.meta_json),
        "shift_id": entry.shift_id,
        "created_at_ns": entry.created_at_ns,
    }


def _serialize_work(item: WorkItemRecord, *, concise: bool = True) -> JsonObject:
    out: JsonObject = {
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
        "validation_status": item.validation_status,
        "version": item.version,
        "updated_at_ns": item.updated_at_ns,
    }
    if not concise:
        out["description"] = item.description
        out["created_by"] = item.created_by
        out["links"] = parse_json_list(item.links_json)
        out["expected_outcome"] = item.expected_outcome
        out["outcome_summary"] = item.outcome_summary
        out["outcome_review_at_ns"] = item.outcome_review_at_ns
        out["validation_spec"] = (
            parse_json_object(item.validation_spec_json) if item.validation_spec_json else None
        )
        out["budget_usd_minor"] = item.budget_usd_minor
        out["budget_tokens"] = item.budget_tokens
        out["budget_max_shifts"] = item.budget_max_shifts
        out["created_at_ns"] = item.created_at_ns
        out["due_at_ns"] = item.due_at_ns
        out["completed_at_ns"] = item.completed_at_ns
    return out


def _serialize_details(det: WorkItemDetails, *, include_entries: bool = True) -> JsonObject:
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


async def _handle_list(
    board: WorkBoardService, req: ActionCallRequest, args: WorkListArgs
) -> JsonMapping:
    del req
    items = board.list_items(
        WorkQueryFilter(
            status=args.status,
            assignee_id=args.assignee_id,
            reviewer_id=args.reviewer_id,
            kind=args.kind,
            outcome_status=args.outcome_status,
            parent_id=args.parent_id,
            priority_max=args.priority_max,
            limit=5000,
        )
    )
    page, nxt = paginate_items(items, cursor=args.cursor, limit=args.limit)
    if args.concise:
        return {"items": [_serialize_work(w, concise=True) for w in page], "next_cursor": nxt}
    details = board.get_details_batch([w.work_id for w in page])
    return {
        "items": [_serialize_details(d, include_entries=False) for d in details],
        "next_cursor": nxt,
    }


async def _handle_get(
    board: WorkBoardService, req: ActionCallRequest, args: WorkGetArgs
) -> JsonMapping:
    del req
    det = board.get_details(
        args.work_id, entries_limit=args.entries_limit, after_entry_id=args.after_entry_id
    )
    return _serialize_details(det, include_entries=True)


async def _handle_create(
    board: WorkBoardService, req: ActionCallRequest, args: WorkCreateArgs
) -> JsonMapping:
    if req.dry_run:
        return {
            "dry_run": True,
            "title": args.title,
            "kind": args.kind,
            "status": args.status,
            "blocked_by": list(args.blocked_by),
        }
    saved, deduped = await board.create_item(
        CreateWorkInput(
            title=args.title,
            created_by=req.actor_id,
            kind=args.kind,
            status=args.status,
            description=args.description,
            priority=args.priority,
            assignee_id=args.assignee_id,
            reviewer_id=args.reviewer_id,
            parent_id=args.parent_id,
            expected_outcome=args.expected_outcome,
            outcome_review_at_ns=args.outcome_review_at_ns,
            outcome_review_after_seconds=args.outcome_review_after_seconds,
            links=args.links,
            blocked_by=args.blocked_by,
            follows_up=args.follows_up,
            relates_to=args.relates_to,
            idempotency_key=req.idempotency_key or args.idempotency_key,
            due_at_ns=args.due_at_ns,
            validation_spec_json=(
                dump_json(args.validation_spec, sort_keys=True)
                if args.validation_spec is not None
                else None
            ),
            budget_usd_minor=args.budget_usd_minor,
            budget_tokens=args.budget_tokens,
            budget_max_shifts=args.budget_max_shifts,
            trigger_loop_depth=req.trigger_loop_depth,
            correlation_id=req.correlation_id,
            causation_id=req.causation_id,
        )
    )
    out = _serialize_work(saved, concise=False)
    out["deduplicated"] = deduped
    return out


async def _handle_update(
    board: WorkBoardService, req: ActionCallRequest, args: WorkUpdateArgs
) -> JsonMapping:
    if req.dry_run:
        return {
            "dry_run": True,
            "work_id": args.work_id,
            "expected_version": args.expected_version,
            "status": args.status,
        }
    fset = args.model_fields_set
    links = args.links if "links" in fset else None
    spec_json = (
        dump_json(args.validation_spec, sort_keys=True)
        if args.validation_spec is not None
        else None
    )
    saved, unblocked = await board.update_item(
        UpdateWorkInput(
            work_id=args.work_id,
            expected_version=args.expected_version,
            actor_id=req.actor_id,
            claim=args.claim,
            override_blockers=args.override_blockers,
            status=args.status,
            title=args.title,
            description=args.description,
            priority=args.priority,
            assignee_id=args.assignee_id,
            reviewer_id=args.reviewer_id,
            parent_id=args.parent_id,
            expected_outcome=args.expected_outcome,
            outcome_review_at_ns=args.outcome_review_at_ns,
            outcome_review_after_seconds=args.outcome_review_after_seconds,
            due_at_ns=args.due_at_ns,
            validation_spec_set="validation_spec" in fset,
            validation_spec_json=spec_json,
            budget_usd_minor_set="budget_usd_minor" in fset,
            budget_usd_minor=args.budget_usd_minor,
            budget_tokens_set="budget_tokens" in fset,
            budget_tokens=args.budget_tokens,
            budget_max_shifts_set="budget_max_shifts" in fset,
            budget_max_shifts=args.budget_max_shifts,
            links=links,
            add_blocked_by=args.add_blocked_by,
            remove_blocked_by=args.remove_blocked_by,
            add_follows_up=args.add_follows_up,
            add_relates_to=args.add_relates_to,
            review_feedback=args.review_feedback,
            shift_id=req.shift_id,
            trigger_loop_depth=req.trigger_loop_depth,
            correlation_id=req.correlation_id,
            causation_id=req.causation_id,
        )
    )
    out = _serialize_work(saved, concise=False)
    out["unblocked_work_ids"] = list(unblocked)
    return out


async def _handle_comment(
    board: WorkBoardService, req: ActionCallRequest, args: WorkCommentArgs
) -> JsonMapping:
    inp = AddWorkEntryInput(
        work_id=args.work_id,
        author_id=req.actor_id,
        body=args.body,
        kind=args.kind,
        reply_to_entry_id=args.reply_to_entry_id,
        target_id=args.target_id,
        await_input=args.await_input,
        question_schema=args.question_schema,
        health=args.health,
        audience=args.audience,
        verification=args.verification,
        mentions=args.mentions,
        links=args.links,
        idempotency_key=req.idempotency_key or args.idempotency_key,
        shift_id=req.shift_id,
        trigger_loop_depth=req.trigger_loop_depth,
        correlation_id=req.correlation_id,
        causation_id=req.causation_id,
    )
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
    board: WorkBoardService, req: ActionCallRequest, args: WorkRecordOutcomeArgs
) -> JsonMapping:
    follow_ups = tuple(
        FollowUpWorkSpec(
            title=fu.title,
            description=fu.description,
            priority=fu.priority,
            assignee_id=fu.assignee_id,
            reviewer_id=fu.reviewer_id,
            expected_outcome=fu.expected_outcome,
        )
        for fu in args.follow_ups
    )
    inp = RecordOutcomeInput(
        work_id=args.work_id,
        actor_id=req.actor_id,
        verdict=args.verdict,
        summary=args.summary,
        details=args.details,
        attribution=args.attribution,
        metrics=args.metrics,
        links=args.links,
        mentions=args.mentions,
        follow_ups=follow_ups,
        idempotency_key=req.idempotency_key or args.idempotency_key,
        shift_id=req.shift_id,
        trigger_loop_depth=req.trigger_loop_depth,
        correlation_id=req.correlation_id,
        causation_id=req.causation_id,
    )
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


async def _handle_validate(
    validation: WorkValidationService | None,
    req: ActionCallRequest,
    args: WorkValidateArgs,
) -> JsonMapping:
    if validation is None:
        raise PreconditionFailedError(
            "Plane 1 WorkValidationService is not configured on this instance."
        )
    res = await validation.validate_work(
        args.work_id,
        actor_id=req.actor_id,
        dry_run=req.dry_run,
    )
    return {
        "work_id": res.work_id,
        "passed": res.passed,
        "validation_status": res.validation_status,
        "spec_sha256": res.spec_sha256,
        "commit_sha": res.commit_sha,
        "entry_id": res.entry_id,
        "dry_run": res.dry_run,
        "results": [
            {
                "kind": r.kind,
                "passed": r.passed,
                "summary": r.summary,
                "details": dict(r.details),
            }
            for r in res.results
        ],
    }


def build_work_actions(
    board: WorkBoardService,
    *,
    validation: WorkValidationService | None = None,
) -> list[ActionSpec]:
    """Build the 7 canonical work.* action specs."""
    return [
        typed_action(
            WorkListArgs,
            partial(_handle_list, board),
            descriptor=ActionDescriptor(
                name="work.list",
                namespace="work",
                summary="List initiatives and work items (concise by default, cursor paginated).",
                input_schema={},
            ),
        ),
        typed_action(
            WorkGetArgs,
            partial(_handle_get, board),
            descriptor=ActionDescriptor(
                name="work.get",
                namespace="work",
                summary="Get a work item with hierarchy, relations, entries & shift economics.",
                input_schema={},
            ),
            resource_fn=_work_resource,
        ),
        typed_action(
            WorkCreateArgs,
            partial(_handle_create, board),
            descriptor=ActionDescriptor(
                name="work.create",
                namespace="work",
                summary="Create an initiative or work item with relations & expected outcome.",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
        ),
        typed_action(
            WorkUpdateArgs,
            partial(_handle_update, board),
            descriptor=ActionDescriptor(
                name="work.update",
                namespace="work",
                summary="CAS update work item (claim, status, assignee, relations, feedback).",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
            resource_fn=_work_resource,
        ),
        typed_action(
            WorkCommentArgs,
            partial(_handle_comment, board),
            descriptor=ActionDescriptor(
                name="work.comment",
                namespace="work",
                summary="Append a typed work entry (comment, elicitation, status, verification).",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
            resource_fn=_work_resource,
        ),
        typed_action(
            WorkRecordOutcomeArgs,
            partial(_handle_record_outcome, board),
            descriptor=ActionDescriptor(
                name="work.record_outcome",
                namespace="work",
                summary="Record falsifiable business outcome verdict & optional follow-up works.",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
            resource_fn=_work_resource,
        ),
        typed_action(
            WorkValidateArgs,
            partial(_handle_validate, validation),
            descriptor=ActionDescriptor(
                name="work.validate",
                namespace="work",
                summary="Evaluate work validation_spec on Plane 1 and stamp verification receipt.",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
            resource_fn=_work_resource,
        ),
    ]
