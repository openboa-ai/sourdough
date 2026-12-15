"""Single-owner L2 task lifecycle, persistence, parent wakeups, and finding checks."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from typing import TYPE_CHECKING, Final

from sourdough.company.validators import (
    count_open_children_tx,
    require_row,
    validate_page_bounds,
)
from sourdough.domain.clock import now_utc_str
from sourdough.domain.errors import (
    ConflictError,
    ForbiddenError,
    InvariantError,
    NotFoundError,
    SourdoughError,
    ValidationError,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sourdough.company.company import CompanyService
    from sourdough.domain.types import HarnessKind, TaskMode
    from sourdough.platform.db import ReadSqlTx, SqlTx

_HEX_40_ANY_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40}\Z")
_MAX_TASK_DEPTH: Final[int] = 3
_TERMINAL_TASK_STATUSES: Final[frozenset[str]] = frozenset({"done", "failed", "cancelled"})


def coerce_task_mode(raw: object) -> TaskMode:
    """Strictly narrow persisted task mode into `TaskMode` (fail closed on corruption)."""
    if raw == "standard":
        return "standard"
    if raw == "review":
        return "review"
    if raw == "blind_research":
        return "blind_research"
    raise InvariantError("invalid_persisted_mode", f"Unexpected task mode: {raw!r}")


def coerce_harness_kind(raw: object) -> HarnessKind:
    """Strictly narrow persisted agent harness into `HarnessKind` (fail closed on corruption)."""
    if raw == "codex":
        return "codex"
    if raw == "claude":
        return "claude"
    if raw == "gemini":
        return "gemini"
    if raw == "scripted":
        return "scripted"
    raise InvariantError("invalid_persisted_harness", f"Unexpected agent harness: {raw!r}")


def insert_task_tx(
    tx: SqlTx,
    *,
    task_id: str,
    agent_id: str,
    mode: TaskMode,
    priority: int,
    depth: int,
    title: str,
    instructions: str,
    base_sha: str | None,
    now: str,
    parent_task_id: str | None = None,
    trigger_id: str | None = None,
    target_sha: str | None = None,
) -> dict[str, object]:
    """Single canonical `INSERT INTO tasks ... RETURNING *` writer across all L2/L3 callers."""
    row = tx.returning_one(
        "INSERT INTO tasks (task_id, parent_task_id, agent_id, trigger_id, mode, priority, "
        "depth, title, instructions, target_sha, base_sha, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?) RETURNING *",
        (
            task_id,
            parent_task_id,
            agent_id,
            trigger_id,
            mode,
            priority,
            depth,
            title,
            instructions,
            target_sha,
            base_sha,
            now,
            now,
        ),
    )
    return require_row(row, "task")


def list_tasks(
    company: CompanyService,
    *,
    status: str | None = None,
    agent_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, object]:
    """List tasks optionally filtered by `status` and/or `agent_id` with bounded pagination."""
    lim, off = validate_page_bounds(limit, offset)
    clauses: list[str] = []
    params: list[object] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if agent_id:
        clauses.append("agent_id = ?")
        params.append(agent_id)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    params.extend((lim + 1, off))
    with company.db.read_tx() as tx:
        rows, trunc = tx.fetch_bounded(
            f"SELECT * FROM tasks {where}ORDER BY priority ASC, created_at DESC, task_id ASC "
            "LIMIT ? OFFSET ?",
            tuple(params),
            limit=lim,
        )
    return {"tasks": rows, "truncated": trunc, "limit": lim, "offset": off}


def get_task_detail(company: CompanyService, task_id: str) -> dict[str, object]:
    """Fetch one task together with bounded recent sessions, proposals, and findings."""
    with company.db.read_tx() as tx:
        task = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        if task is None:
            raise NotFoundError("task_not_found", f"Task not found: {task_id}")
        sessions, s_tr = tx.fetch_bounded(
            "SELECT * FROM sessions WHERE task_id = ? ORDER BY started_at DESC, session_id ASC",
            (task_id,),
            limit=50,
        )
        props, p_tr = tx.fetch_bounded(
            "SELECT * FROM proposals WHERE task_id = ? ORDER BY created_at DESC, proposal_id ASC",
            (task_id,),
            limit=50,
        )
        findings, f_tr = tx.fetch_bounded(
            "SELECT * FROM findings WHERE task_id = ? ORDER BY created_at DESC, finding_id ASC",
            (task_id,),
            limit=50,
        )
    return {
        "task": task,
        "sessions": sessions,
        "proposals": props,
        "findings": findings,
        "truncated": {"sessions": s_tr, "proposals": p_tr, "findings": f_tr},
    }


async def resolve_task_shas(
    company: CompanyService, mode: TaskMode, raw_sha: str | None
) -> tuple[str | None, str | None]:
    """Validate optional `target_sha` (required for `review`) and resolve live `base_sha`."""
    norm_sha: str | None = None
    if mode == "review":
        if raw_sha is None or not _HEX_40_ANY_RE.fullmatch(raw_sha.strip()):
            raise ValidationError(
                "invalid_target_sha", "review task requires a 40-char hex target_sha."
            )
        norm_sha = raw_sha.strip().lower()
        try:
            await asyncio.to_thread(company.git_ws.list_changed_paths, norm_sha, norm_sha)
        except SourdoughError as exc:
            raise NotFoundError(
                "commit_not_found", f"Review target_sha not found: {norm_sha}"
            ) from exc
    elif raw_sha is not None:
        raise ValidationError("unexpected_target_sha", "target_sha is only valid for review tasks.")
    base_sha: str | None = (
        None if mode == "blind_research" else await asyncio.to_thread(company.git_ws.main_sha)
    )
    return norm_sha, base_sha


def _validate_task_inputs(
    *, mode: str, priority: int, title: str, instructions: str
) -> tuple[TaskMode, int, str, str]:
    if mode not in {"standard", "review", "blind_research"}:
        raise ValidationError("invalid_task_mode", f"Invalid task mode: {mode!r}")
    eff_mode = coerce_task_mode(mode)
    if isinstance(priority, bool) or not isinstance(priority, int) or priority not in {1, 2, 3}:
        raise ValidationError("invalid_priority", "Task priority must be 1, 2, or 3.")
    raw_title = title.strip()
    raw_instr = instructions.strip()
    if not raw_title or not raw_instr:
        raise ValidationError("invalid_task", "Task title and instructions must be non-blank.")
    return eff_mode, priority, raw_title, raw_instr


async def create_task(
    company: CompanyService,
    *,
    agent_id: str | None,
    agent_slug: str | None,
    mode: TaskMode,
    target_sha: str | None,
    priority: int,
    title: str,
    instructions: str,
) -> dict[str, object]:
    """Validate and enqueue a founder-created task using canonical `insert_task_tx`."""
    with company.db.read_tx() as tx:
        company.require_company_row(tx)
    agent_ref = agent_id.strip() if agent_id is not None else ""
    slug_ref = agent_slug.strip() if agent_slug is not None else ""
    if not agent_ref and not slug_ref:
        raise ValidationError("invalid_task", "Provide non-empty 'agent_id' or 'agent_slug'.")
    if agent_ref and slug_ref:
        raise ValidationError("invalid_task", "Provide only one of 'agent_id' or 'agent_slug'.")
    eff_mode, eff_prio, raw_title, raw_instr = _validate_task_inputs(
        mode=mode, priority=priority, title=title, instructions=instructions
    )
    norm_sha, base_sha = await resolve_task_shas(company, eff_mode, target_sha)
    clean_title = company.scrubber.scrub_text(raw_title)
    clean_instr = company.scrubber.scrub_text(raw_instr)
    task_id, now = company.ids.new_id("task"), now_utc_str(company.clock)
    with company.db.write_tx() as tx:
        company.require_company_row(tx)
        ag = (
            tx.fetchone("SELECT agent_id, status FROM agents WHERE agent_id = ?", (agent_ref,))
            if agent_ref
            else tx.fetchone("SELECT agent_id, status FROM agents WHERE slug = ?", (slug_ref,))
        )
        if ag is None:
            raise NotFoundError("agent_not_found", "Target agent not found.")
        if ag["status"] != "active":
            raise ConflictError("agent_not_active", "Target agent is not active.")
        aid = str(ag["agent_id"])
        created = insert_task_tx(
            tx,
            task_id=task_id,
            agent_id=aid,
            mode=eff_mode,
            priority=eff_prio,
            depth=0,
            title=clean_title,
            instructions=clean_instr,
            target_sha=norm_sha,
            base_sha=base_sha,
            now=now,
        )
        company.record_audit(
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="task.created",
            resource_type="task",
            resource_id=task_id,
            detail={"agent_id": aid, "mode": eff_mode, "priority": eff_prio},
        )
    company.emit_event("task.created", {"task_id": task_id, "agent_id": aid})
    return created


async def spawn_child_task(
    company: CompanyService,
    *,
    parent_task_id: str,
    caller_agent_id: str,
    agent_slug: str,
    mode: TaskMode,
    priority: int | None,
    target_sha: str | None,
    title: str,
    instructions: str,
    verify_parent_tx: Callable[[ReadSqlTx], dict[str, object]],
) -> dict[str, object]:
    """Validate and enqueue a depth-bounded child task on behalf of a running parent session."""
    eff_mode, _, raw_title, raw_instr = _validate_task_inputs(
        mode=mode,
        priority=3 if priority is None else priority,
        title=title,
        instructions=instructions,
    )
    norm_sha, base_sha = await resolve_task_shas(company, eff_mode, target_sha)
    clean_title = company.scrubber.scrub_text(raw_title)
    clean_instr = company.scrubber.scrub_text(raw_instr)
    clean_slug = agent_slug.strip()
    now, child_id = now_utc_str(company.clock), company.ids.new_id("task")
    with company.db.write_tx() as tx:
        _, policy = company.require_active_company(tx)
        parent = verify_parent_tx(tx)
        child_depth = int(str(parent["depth"])) + 1
        if child_depth > _MAX_TASK_DEPTH:
            raise ValidationError("max_depth_exceeded", "Task nesting depth cannot exceed 3.")
        parent_prio = int(str(parent["priority"]))
        eff_prio = parent_prio if priority is None else priority
        if eff_prio < parent_prio:
            raise ValidationError(
                "invalid_priority", f"Child priority ({eff_prio}) must be in {parent_prio}..3."
            )
        if (
            tx.fetch_int("SELECT COUNT(*) FROM tasks WHERE parent_task_id = ?", (parent_task_id,))
            >= policy.max_children_per_task
        ):
            raise ConflictError("max_children_exceeded", "Task reached max_children_per_task.")
        ag = tx.fetchone("SELECT agent_id, status FROM agents WHERE slug = ?", (clean_slug,))
        if ag is None:
            raise NotFoundError("agent_not_found", f"Agent not found: {clean_slug!r}")
        if str(ag["status"]) != "active":
            raise ConflictError("agent_not_active", f"Agent {clean_slug!r} is not active.")
        if eff_mode == "review" and str(ag["agent_id"]) == caller_agent_id:
            raise ForbiddenError("self_review_forbidden", "Agent cannot assign review to self.")
        created = insert_task_tx(
            tx,
            task_id=child_id,
            parent_task_id=parent_task_id,
            agent_id=str(ag["agent_id"]),
            mode=eff_mode,
            priority=eff_prio,
            depth=child_depth,
            title=clean_title,
            instructions=clean_instr,
            target_sha=norm_sha,
            base_sha=base_sha,
            now=now,
        )
        company.record_audit(
            tx,
            actor_type="agent",
            actor_id=caller_agent_id,
            event_type="task.spawned",
            resource_type="task",
            resource_id=child_id,
            detail={"parent_task_id": parent_task_id, "mode": mode, "depth": child_depth},
        )
    company.emit_event("task.created", {"task_id": child_id, "parent_task_id": parent_task_id})
    return created


def steer_task(company: CompanyService, *, task_id: str, note: str) -> dict[str, object]:
    """Append a chronological founder steering update to a non-terminal task."""
    clean_note = note.strip()
    if not clean_note:
        raise ValidationError("invalid_steer_note", "Steer note must be a non-blank string.")
    with company.db.write_tx() as tx:
        row = tx.fetchone("SELECT status FROM tasks WHERE task_id = ?", (task_id,))
        if row is None:
            raise NotFoundError("task_not_found", f"Task not found: {task_id}")
        if str(row["status"]) in _TERMINAL_TASK_STATUSES:
            raise ConflictError("task_terminal", f"Cannot steer terminal task ({row['status']}).")
        seq = company.append_task_update(tx, task_id=task_id, source="founder", text=clean_note)
        company.record_audit(
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="task.steered",
            resource_type="task",
            resource_id=task_id,
            detail={"seq": seq},
        )
    company.emit_event("task.steered", {"task_id": task_id, "latest_update_seq": seq})
    return {"task_id": task_id, "latest_update_seq": seq}


async def cancel_task(
    company: CompanyService,
    *,
    task_id: str,
    cancel_sessions: Callable[[str], Awaitable[int]],
) -> dict[str, object]:
    """Cancel a non-terminal task atomically when no merge/fulfillment/egress is in flight."""
    now = now_utc_str(company.clock)
    async with company.workspace_git_lock:
        with company.db.write_tx() as tx:
            company.require_company_row(tx)
            task = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
            if task is None:
                raise NotFoundError("task_not_found", f"Task not found: {task_id}")
            if str(task["status"]) in _TERMINAL_TASK_STATUSES:
                raise ConflictError("task_terminal", f"Task already terminal ({task['status']}).")
            has_pend_prop = tx.fetchone(
                "SELECT 1 FROM proposals WHERE task_id = ? AND fulfillment_status = 'pending'",
                (task_id,),
            )
            has_exec_ext = tx.fetchone(
                "SELECT 1 FROM external_actions WHERE task_id = ? AND status = 'executing'",
                (task_id,),
            )
            if task["pending_merge_id"] is not None or has_pend_prop or has_exec_ext:
                raise ConflictError(
                    "task_has_inflight_work",
                    "Cannot cancel task with in-flight merge, fulfillment, or outbound call.",
                )
            tx.execute(
                "UPDATE tasks SET status = 'cancelled', completed_at = ?, updated_at = ? "
                "WHERE task_id = ?",
                (now, now, task_id),
            )
            tx.execute(
                "UPDATE proposals SET status = 'superseded', resolved_at = ? "
                "WHERE task_id = ? AND status = 'pending' AND NOT EXISTS ("
                "  SELECT 1 FROM external_actions ea "
                "  WHERE ea.external_action_id = proposals.external_action_id "
                "  AND ea.status = 'unknown'"
                ")",
                (now, task_id),
            )
            tx.execute(
                "UPDATE external_actions SET status = 'cancelled', updated_at = ? "
                "WHERE task_id = ? AND status = 'held'",
                (now, task_id),
            )
            company.notify_parent_task_tx(tx, child_row=task, outcome_text="cancelled", now=now)
            company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="task.cancelled",
                resource_type="task",
                resource_id=task_id,
                detail={},
            )
    await cancel_sessions(task_id)
    with company.db.write_tx() as tx:
        tx.execute(
            "UPDATE sessions SET status = 'cancelled', finished_at = COALESCE(finished_at, ?) "
            "WHERE task_id = ? AND status = 'running'",
            (now_utc_str(company.clock), task_id),
        )
        updated = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
    company.emit_event("task.cancelled", {"task_id": task_id})
    return dict(updated) if updated is not None else {"task_id": task_id}


def has_required_finding_tx(
    tx: SqlTx, *, task_id: str, agent_id: str, mode: TaskMode, target_sha: str | None
) -> dict[str, object] | None:
    """Return qualifying non-dismissed agent finding for `review` / `blind_research` completion."""
    if mode == "review" and not target_sha:
        return None
    cursor: tuple[str, str] | None = None
    while True:
        if cursor is None:
            rows, trunc = tx.fetch_bounded(
                "SELECT finding_id, created_at, title, evidence_json FROM findings "
                "WHERE task_id = ? AND agent_id = ? AND status != 'dismissed' "
                "ORDER BY created_at DESC, finding_id DESC",
                (task_id, agent_id),
                limit=100,
            )
        else:
            rows, trunc = tx.fetch_bounded(
                "SELECT finding_id, created_at, title, evidence_json FROM findings "
                "WHERE task_id = ? AND agent_id = ? AND status != 'dismissed' "
                "AND (created_at < ? OR (created_at = ? AND finding_id < ?)) "
                "ORDER BY created_at DESC, finding_id DESC",
                (task_id, agent_id, cursor[0], cursor[0], cursor[1]),
                limit=100,
            )
        if mode != "review":
            return rows[0] if rows else None
        for row in rows:
            cursor = (str(row["created_at"]), str(row["finding_id"]))
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                ev = json.loads(str(row["evidence_json"]))
                if (
                    isinstance(ev, dict)
                    and ev.get("reviewed_sha") == target_sha
                    and ev.get("outcome") in {"approved", "changes_requested"}
                ):
                    return {
                        "finding_id": row["finding_id"],
                        "outcome": ev["outcome"],
                        "reviewed_sha": ev["reviewed_sha"],
                    }
        if not rows or not trunc:
            return None


def wake_ready_parents(company: CompanyService, now: str) -> int:
    """Keyset-paginated wakeup of all `waiting_children` parents with zero open children."""
    with company.db.read_tx() as rtx:
        if rtx.fetchone("SELECT 1 FROM tasks WHERE status = 'waiting_children' LIMIT 1") is None:
            return 0
    woken, cursor = 0, ""
    while True:
        with company.db.write_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT task_id FROM tasks WHERE status = 'waiting_children' "
                "AND task_id > ? AND NOT EXISTS ("
                "  SELECT 1 FROM tasks c WHERE c.parent_task_id = tasks.task_id "
                "  AND c.status IN ('queued','running','waiting_children','blocked_proposal')"
                ") ORDER BY task_id ASC",
                (cursor,),
                limit=200,
            )
            for row in rows:
                tid = str(row["task_id"])
                cursor = tid
                cur = tx.execute(
                    "UPDATE tasks SET status = 'queued', updated_at = ? "
                    "WHERE task_id = ? AND status = 'waiting_children'",
                    (now, tid),
                )
                woken += cur.rowcount
        if not rows or not trunc:
            return woken


def recover_orphaned_running_tasks(company: CompanyService, now: str) -> int:
    """Requeue any task stranded in `running` without an active running session row."""
    requeued, cursor = 0, ""
    while True:
        with company.db.write_tx() as tx:
            rows, trunc = tx.fetch_bounded(
                "SELECT task_id FROM tasks WHERE status = 'running' AND task_id > ? "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM sessions s WHERE s.task_id = tasks.task_id "
                "  AND s.status = 'running'"
                ") ORDER BY task_id ASC",
                (cursor,),
                limit=500,
            )
            for row in rows:
                tid = str(row["task_id"])
                cursor = tid
                nxt = "waiting_children" if count_open_children_tx(tx, tid) > 0 else "queued"
                cur = tx.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? "
                    "WHERE task_id = ? AND status = 'running'",
                    (nxt, now, tid),
                )
                requeued += cur.rowcount
        if not rows or not trunc:
            return requeued


__all__ = (
    "cancel_task",
    "coerce_harness_kind",
    "coerce_task_mode",
    "count_open_children_tx",
    "create_task",
    "get_task_detail",
    "has_required_finding_tx",
    "insert_task_tx",
    "list_tasks",
    "recover_orphaned_running_tasks",
    "resolve_task_shas",
    "spawn_child_task",
    "steer_task",
    "wake_ready_parents",
)
