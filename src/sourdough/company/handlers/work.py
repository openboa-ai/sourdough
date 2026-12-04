"""4 workflow-consolidated work.* Core actions (list, get, create, update)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal

from sourdough.company.collab import CreateWorkInput, UpdateWorkInput, WorkBoardService
from sourdough.company.handlers.common import (
    ActionSpec,
    optional_int,
    optional_str,
    paginate_items,
    require_str,
    str_tuple,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state_models import WorkItemRecord, WorkStatus
from sourdough.foundation.errors import ValidationFailedError

_VALID_STATUSES = frozenset({"open", "in_progress", "in_review", "blocked", "done", "cancelled"})


def _parse_status(raw: str | None) -> WorkStatus | None:
    if raw is None:
        return None
    if raw not in _VALID_STATUSES:
        raise ValidationFailedError(f"Invalid work status '{raw}'.")
    st: Literal["open", "in_progress", "in_review", "blocked", "done", "cancelled"] = raw  # type: ignore[assignment]
    return st


def _serialize_work(
    item: WorkItemRecord,
    *,
    concise: bool = True,
    blocked_by: tuple[str, ...] | None = None,
    dependents: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "work_id": item.work_id,
        "title": item.title,
        "status": item.status,
        "priority": item.priority,
        "assignee_id": item.assignee_id,
        "reviewer_id": item.reviewer_id,
        "version": item.version,
        "updated_at_ns": item.updated_at_ns,
    }
    if not concise:
        out["description"] = item.description
        out["created_by"] = item.created_by
        out["links"] = json.loads(item.links_json)
        out["thread_root_id"] = item.thread_root_id
        out["parent_id"] = item.parent_id
        out["created_at_ns"] = item.created_at_ns
        out["due_at_ns"] = item.due_at_ns
        if blocked_by is not None:
            out["blocked_by"] = list(blocked_by)
            out["blocked_by_count"] = len(blocked_by)
        if dependents is not None:
            out["dependents"] = list(dependents)
    return out


def _work_resource(req: ActionCallRequest) -> str:
    wid = req.args.get("work_id")
    return f"work:{wid}" if isinstance(wid, str) and wid else "work:*"


def build_work_actions(board: WorkBoardService) -> list[ActionSpec]:
    """Build the 4 canonical work.* action specs."""

    async def _list(req: ActionCallRequest) -> Mapping[str, Any]:
        status = _parse_status(optional_str(req.args, "status"))
        assignee = optional_str(req.args, "assignee_id")
        reviewer = optional_str(req.args, "reviewer_id")
        items = board.list_items(
            status=status, assignee_id=assignee, reviewer_id=reviewer, limit=5000
        )
        page, nxt = paginate_items(
            items,
            cursor=optional_str(req.args, "cursor"),
            limit=optional_int(req.args, "limit"),
        )
        concise = bool(req.args.get("concise", True))
        if concise:
            return {"items": [_serialize_work(w, concise=True) for w in page], "next_cursor": nxt}
        details = board.get_details_batch([w.work_id for w in page])
        return {
            "items": [
                _serialize_work(
                    d.item,
                    concise=False,
                    blocked_by=d.blocked_by,
                    dependents=d.dependents,
                )
                for d in details
            ],
            "next_cursor": nxt,
        }

    async def _get(req: ActionCallRequest) -> Mapping[str, Any]:
        wid = require_str(req.args, "work_id")
        det = board.get_details(wid)
        data = _serialize_work(det.item, concise=False)
        data["blocked_by"] = list(det.blocked_by)
        data["dependents"] = list(det.dependents)
        return data

    async def _create(req: ActionCallRequest) -> Mapping[str, Any]:
        title = require_str(req.args, "title")
        if req.dry_run:
            return {
                "dry_run": True,
                "title": title,
                "blocked_by": list(str_tuple(req.args, "blocked_by")),
            }
        saved, deduped = await board.create_item(
            CreateWorkInput(
                title=title,
                created_by=req.actor_id,
                description=optional_str(req.args, "description") or "",
                priority=optional_int(req.args, "priority") or 2,
                assignee_id=optional_str(req.args, "assignee_id"),
                reviewer_id=optional_str(req.args, "reviewer_id"),
                parent_id=optional_str(req.args, "parent_id"),
                links=str_tuple(req.args, "links"),
                thread_root_id=optional_int(req.args, "thread_root_id"),
                blocked_by=str_tuple(req.args, "blocked_by"),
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

    async def _update(req: ActionCallRequest) -> Mapping[str, Any]:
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
                links=links,
                add_blocked_by=str_tuple(req.args, "add_blocked_by"),
                review_feedback=optional_str(req.args, "review_feedback"),
                trigger_loop_depth=req.trigger_loop_depth,
                correlation_id=req.correlation_id,
                causation_id=req.causation_id,
            )
        )
        out = _serialize_work(saved, concise=False)
        out["unblocked_work_ids"] = list(unblocked)
        return out

    return [
        ActionSpec(
            descriptor=ActionDescriptor(
                name="work.list",
                namespace="work",
                summary="List shared work items (concise by default, cursor paginated).",
                input_schema={"type": "object", "properties": {"status": {"type": "string"}}},
            ),
            handler=_list,
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="work.get",
                namespace="work",
                summary="Get a work item with blockers, dependents, and linked thread root.",
                input_schema={"type": "object", "required": ["work_id"]},
            ),
            handler=_get,
            resource_fn=_work_resource,
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="work.create",
                namespace="work",
                summary="Create a work item with idempotency_key and initial blocked_by DAG edges.",
                input_schema={"type": "object", "required": ["title"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=_create,
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="work.update",
                namespace="work",
                summary="CAS-update work item (claim, status, reviewer, links, acyclic blockers).",
                input_schema={"type": "object", "required": ["work_id", "expected_version"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=_update,
            resource_fn=_work_resource,
        ),
    ]
