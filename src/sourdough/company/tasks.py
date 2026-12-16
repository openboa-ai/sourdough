"""Single-owner L2 task lifecycle, persistence, parent wakeups, and finding checks."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING, Final

from sourdough.company.validators import (
    HEX_40_RE,
    assert_no_inflight_task_work_tx,
    count_open_children_tx,
    require_row,
    supersede_task_proposals_and_held_actions_tx,
    validate_page_bounds,
)
from sourdough.domain import policy as kp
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
    from collections.abc import Awaitable, Callable, Sequence

    from sourdough.company.company import CompanyService
    from sourdough.domain.types import HarnessKind, TaskMode
    from sourdough.platform.db import ReadSqlTx, SqlTx

_MAX_TASK_DEPTH: Final[int] = 3
_TERMINAL_TASK_STATUSES: Final[frozenset[str]] = frozenset({"done", "failed", "cancelled"})
_ACTIVE_STATUSES_SQL: Final[str] = "('queued', 'running', 'waiting_children', 'blocked_proposal')"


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


def parse_stored_owned_paths(raw_json: object) -> tuple[str, ...]:
    """Parse stored `tasks.owned_paths_json`, failing closed on corrupt JSON or invalid entries."""
    if raw_json is None:
        return ()
    if not isinstance(raw_json, str):
        raise InvariantError("corrupt_owned_paths", "Stored tasks.owned_paths_json must be text.")
    try:
        parsed = json.loads(raw_json)
    except ValueError as exc:
        raise InvariantError(
            "corrupt_owned_paths", "Stored tasks.owned_paths_json is malformed JSON."
        ) from exc
    if not isinstance(parsed, list):
        raise InvariantError(
            "corrupt_owned_paths", "Stored tasks.owned_paths_json must be a JSON array."
        )
    try:
        return kp.validate_owned_paths(parsed)
    except ValidationError as exc:
        raise InvariantError("corrupt_owned_paths", exc.message) from exc


def load_ancestor_task_ids_tx(tx: ReadSqlTx, parent_task_id: str | None) -> frozenset[str]:
    """Return all ancestor task IDs reachable upward from `parent_task_id` (bounded by depth)."""
    ancestors: set[str] = set()
    cur = parent_task_id
    for _ in range(_MAX_TASK_DEPTH + 1):
        if not cur or cur in ancestors:
            break
        ancestors.add(cur)
        row = tx.fetchone("SELECT parent_task_id FROM tasks WHERE task_id = ?", (cur,))
        cur = str(row["parent_task_id"]) if row is not None and row["parent_task_id"] else None
    return frozenset(ancestors)


def collect_foreign_active_owned_paths_tx(
    tx: ReadSqlTx, *, task_id: str | None, parent_task_id: str | None
) -> list[tuple[str, tuple[str, ...]]]:
    """Return `(other_task_id, owned_paths)` for active non-ancestor tasks."""
    ancestors = load_ancestor_task_ids_tx(tx, parent_task_id)
    out: list[tuple[str, tuple[str, ...]]] = []
    cursor_id = ""
    while True:
        rows, trunc = tx.fetch_bounded(
            "SELECT task_id, owned_paths_json FROM tasks "
            f"WHERE status IN {_ACTIVE_STATUSES_SQL} AND owned_paths_json != '[]' "
            "AND task_id > ? ORDER BY task_id ASC",
            (cursor_id,),
            limit=500,
        )
        for row in rows:
            other_id = str(row["task_id"])
            if other_id == task_id or other_id in ancestors:
                continue
            other_paths = parse_stored_owned_paths(row["owned_paths_json"])
            if other_paths:
                out.append((other_id, other_paths))
        if not trunc or not rows:
            return out
        cursor_id = str(rows[-1]["task_id"])


def _validate_claim_and_owned_inputs(
    company: CompanyService,
    *,
    claim_key: str | None,
    owned_paths: Sequence[str] | None,
) -> tuple[str | None, tuple[str, ...]]:
    if claim_key is not None and company.scrubber.contains_secret(claim_key):
        raise ValidationError("secret_leak_detected", "claim_key cannot contain a secret.")
    clean_claim = kp.normalize_claim_key(claim_key)
    if clean_claim is not None and company.scrubber.contains_secret(clean_claim):
        raise ValidationError("secret_leak_detected", "claim_key cannot contain a secret.")
    if owned_paths is not None and not isinstance(owned_paths, (str, bytes)):
        for raw_path in owned_paths:
            if isinstance(raw_path, str) and company.scrubber.contains_secret(raw_path):
                raise ValidationError("secret_leak_detected", "owned_paths cannot contain secrets.")
    clean_owned = kp.validate_owned_paths(owned_paths)
    for norm_path in clean_owned:
        if company.scrubber.contains_secret(norm_path):
            raise ValidationError("secret_leak_detected", "owned_paths cannot contain secrets.")
    return clean_claim, clean_owned


def _assert_no_foreign_inflight_merge_tx(tx: ReadSqlTx, *, parent_task_id: str | None) -> None:
    ancestors = load_ancestor_task_ids_tx(tx, parent_task_id)
    cursor_id = ""
    while True:
        rows, trunc = tx.fetch_bounded(
            "SELECT task_id FROM tasks WHERE pending_merge_id IS NOT NULL "
            f"AND status IN {_ACTIVE_STATUSES_SQL} AND task_id > ? ORDER BY task_id ASC",
            (cursor_id,),
            limit=500,
        )
        for row in rows:
            other_id = str(row["task_id"])
            if other_id not in ancestors:
                raise ConflictError(
                    "merge_in_flight",
                    f"Cannot acquire owned_paths while task {other_id} has a merge in flight.",
                )
        if not trunc or not rows:
            return
        cursor_id = str(rows[-1]["task_id"])


def assert_task_claim_and_paths_available_tx(
    tx: ReadSqlTx,
    *,
    parent_task_id: str | None,
    mode: TaskMode,
    claim_key: str | None,
    owned_paths: Sequence[str],
    agent_writable_globs: Sequence[str],
) -> None:
    """Enforce active `claim_key` uniqueness and non-ancestor `owned_paths` disjointness."""
    if owned_paths and mode != "standard":
        raise ValidationError(
            "invalid_owned_paths", "owned_paths may only be declared on standard tasks."
        )
    if owned_paths and agent_writable_globs:
        unw = kp.find_unwritable_owned_prefixes(owned_paths, agent_writable_globs)
        if unw:
            raise ValidationError(
                "owned_paths_outside_writable",
                f"owned_paths not recursively covered by agent writable_path_globs: "
                f"{', '.join(unw)}",
            )
    if claim_key is not None:
        conflict = tx.fetchone(
            f"SELECT task_id FROM tasks WHERE claim_key = ? AND status IN {_ACTIVE_STATUSES_SQL} "
            "LIMIT 1",
            (claim_key,),
        )
        if conflict is not None:
            raise ConflictError(
                "claim_key_active",
                f"Active task {conflict['task_id']} already holds claim_key {claim_key!r}.",
            )
    if owned_paths:
        _assert_no_foreign_inflight_merge_tx(tx, parent_task_id=parent_task_id)
        for other_id, other_paths in collect_foreign_active_owned_paths_tx(
            tx, task_id=None, parent_task_id=parent_task_id
        ):
            hit = kp.owned_paths_overlap(owned_paths, other_paths)
            if hit is not None:
                raise ConflictError(
                    "owned_paths_conflict",
                    f"Owned path {hit[0]!r} overlaps active task {other_id} lease {hit[1]!r}.",
                )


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
    claim_key: str | None = None,
    owned_paths: Sequence[str] = (),
) -> dict[str, object]:
    """Single canonical `INSERT INTO tasks ... RETURNING *` writer across all L2/L3 callers."""
    owned_json = json.dumps(list(owned_paths))
    row = tx.returning_one(
        "INSERT INTO tasks (task_id, parent_task_id, agent_id, trigger_id, mode, priority, "
        "depth, title, instructions, claim_key, owned_paths_json, target_sha, base_sha, status, "
        "created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?) RETURNING *",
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
            claim_key,
            owned_json,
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
        if raw_sha is None or not HEX_40_RE.fullmatch(raw_sha.strip()):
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
    claim_key: str | None = None,
    owned_paths: Sequence[str] | None = None,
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
    clean_claim, clean_owned = _validate_claim_and_owned_inputs(
        company, claim_key=claim_key, owned_paths=owned_paths
    )
    norm_sha, base_sha = await resolve_task_shas(company, eff_mode, target_sha)
    clean_title = company.scrubber.scrub_text(raw_title)
    clean_instr = company.scrubber.scrub_text(raw_instr)
    task_id, now = company.ids.new_id("task"), now_utc_str(company.clock)
    async with contextlib.AsyncExitStack() as stack:
        if clean_owned:
            await stack.enter_async_context(company.workspace_git_lock)
        with company.db.write_tx() as tx:
            company.require_company_row(tx)
            ag = (
                tx.fetchone(
                    "SELECT agent_id, status, writable_path_globs_json FROM agents "
                    "WHERE agent_id = ?",
                    (agent_ref,),
                )
                if agent_ref
                else tx.fetchone(
                    "SELECT agent_id, status, writable_path_globs_json FROM agents WHERE slug = ?",
                    (slug_ref,),
                )
            )
            if ag is None:
                raise NotFoundError("agent_not_found", "Target agent not found.")
            if ag["status"] != "active":
                raise ConflictError("agent_not_active", "Target agent is not active.")
            aid = str(ag["agent_id"])
            globs = tuple(str(g) for g in json.loads(str(ag["writable_path_globs_json"])))
            assert_task_claim_and_paths_available_tx(
                tx,
                parent_task_id=None,
                mode=eff_mode,
                claim_key=clean_claim,
                owned_paths=clean_owned,
                agent_writable_globs=globs,
            )
            created = insert_task_tx(
                tx,
                task_id=task_id,
                agent_id=aid,
                mode=eff_mode,
                priority=eff_prio,
                depth=0,
                title=clean_title,
                instructions=clean_instr,
                claim_key=clean_claim,
                owned_paths=clean_owned,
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
                detail={
                    "agent_id": aid,
                    "mode": eff_mode,
                    "priority": eff_prio,
                    "claim_key": clean_claim,
                    "owned_paths": list(clean_owned),
                },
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
    claim_key: str | None = None,
    owned_paths: Sequence[str] | None = None,
) -> dict[str, object]:
    """Validate and enqueue a depth-bounded child task on behalf of a running parent session."""
    eff_mode, _, raw_title, raw_instr = _validate_task_inputs(
        mode=mode,
        priority=3 if priority is None else priority,
        title=title,
        instructions=instructions,
    )
    clean_claim, clean_owned = _validate_claim_and_owned_inputs(
        company, claim_key=claim_key, owned_paths=owned_paths
    )
    norm_sha, base_sha = await resolve_task_shas(company, eff_mode, target_sha)
    clean_title = company.scrubber.scrub_text(raw_title)
    clean_instr = company.scrubber.scrub_text(raw_instr)
    clean_slug = agent_slug.strip()
    now, child_id = now_utc_str(company.clock), company.ids.new_id("task")
    async with contextlib.AsyncExitStack() as stack:
        if clean_owned:
            await stack.enter_async_context(company.workspace_git_lock)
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
                tx.fetch_int(
                    "SELECT COUNT(*) FROM tasks WHERE parent_task_id = ?", (parent_task_id,)
                )
                >= policy.max_children_per_task
            ):
                raise ConflictError("max_children_exceeded", "Task reached max_children_per_task.")
            if (
                eff_mode == "review"
                and tx.fetch_int(
                    "SELECT COUNT(*) FROM tasks WHERE parent_task_id = ? AND mode = 'review'",
                    (parent_task_id,),
                )
                >= policy.max_review_rounds_per_task
            ):
                raise ConflictError(
                    "max_review_rounds_exceeded",
                    f"Task reached max_review_rounds_per_task "
                    f"({policy.max_review_rounds_per_task}).",
                )
            ag = tx.fetchone(
                "SELECT agent_id, status, writable_path_globs_json FROM agents WHERE slug = ?",
                (clean_slug,),
            )
            if ag is None:
                raise NotFoundError("agent_not_found", f"Agent not found: {clean_slug!r}")
            if str(ag["status"]) != "active":
                raise ConflictError("agent_not_active", f"Agent {clean_slug!r} is not active.")
            if eff_mode == "review" and str(ag["agent_id"]) == caller_agent_id:
                raise ForbiddenError("self_review_forbidden", "Agent cannot assign review to self.")
            globs = tuple(str(g) for g in json.loads(str(ag["writable_path_globs_json"])))
            assert_task_claim_and_paths_available_tx(
                tx,
                parent_task_id=parent_task_id,
                mode=eff_mode,
                claim_key=clean_claim,
                owned_paths=clean_owned,
                agent_writable_globs=globs,
            )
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
                claim_key=clean_claim,
                owned_paths=clean_owned,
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
                detail={
                    "parent_task_id": parent_task_id,
                    "mode": mode,
                    "depth": child_depth,
                    "claim_key": clean_claim,
                    "owned_paths": list(clean_owned),
                },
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
            assert_no_inflight_task_work_tx(
                tx, task_id=task_id, pending_merge_id=task["pending_merge_id"], verb="cancel task"
            )
            tx.execute(
                "UPDATE tasks SET status = 'cancelled', completed_at = ?, updated_at = ? "
                "WHERE task_id = ?",
                (now, now, task_id),
            )
            supersede_task_proposals_and_held_actions_tx(tx, task_id=task_id, now=now)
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
    if mode != "review":
        return tx.fetchone(
            "SELECT finding_id, created_at, title, evidence_json FROM findings "
            "WHERE task_id = ? AND agent_id = ? AND status != 'dismissed' "
            "ORDER BY created_at DESC, finding_id DESC LIMIT 1",
            (task_id, agent_id),
        )
    if not target_sha:
        return None
    row = tx.fetchone(
        "SELECT finding_id, json_extract(evidence_json, '$.outcome') AS outcome, "
        "json_extract(evidence_json, '$.reviewed_sha') AS reviewed_sha FROM findings "
        "WHERE task_id = ? AND agent_id = ? AND status != 'dismissed' "
        "AND json_type(evidence_json) = 'object' "
        "AND json_type(evidence_json, '$.reviewed_sha') = 'text' "
        "AND json_extract(evidence_json, '$.reviewed_sha') = ? "
        "AND json_type(evidence_json, '$.outcome') = 'text' "
        "AND json_extract(evidence_json, '$.outcome') IN ('approved', 'changes_requested') "
        "ORDER BY created_at DESC, finding_id DESC LIMIT 1",
        (task_id, agent_id, target_sha),
    )
    if row is None:
        return None
    return {
        "finding_id": row["finding_id"],
        "outcome": row["outcome"],
        "reviewed_sha": row["reviewed_sha"],
    }


def wake_ready_parents(company: CompanyService, now: str) -> int:
    """Atomically wake all `waiting_children` parents with zero open children."""
    with company.db.read_tx() as rtx:
        if rtx.fetchone("SELECT 1 FROM tasks WHERE status = 'waiting_children' LIMIT 1") is None:
            return 0
    with company.db.write_tx() as tx:
        cur = tx.execute(
            "UPDATE tasks SET status = 'queued', updated_at = ? "
            "WHERE status = 'waiting_children' AND NOT EXISTS ("
            "  SELECT 1 FROM tasks c WHERE c.parent_task_id = tasks.task_id "
            "  AND c.status IN ('queued','running','waiting_children','blocked_proposal')"
            ")",
            (now,),
        )
        return cur.rowcount


def recover_orphaned_running_tasks(company: CompanyService, now: str) -> int:
    """Requeue any task stranded in `running` without an active running session row."""
    with company.db.write_tx() as tx:
        cur = tx.execute(
            "UPDATE tasks SET status = CASE WHEN EXISTS ("
            "  SELECT 1 FROM tasks c WHERE c.parent_task_id = tasks.task_id "
            "  AND c.status IN ('queued','running','waiting_children','blocked_proposal')"
            ") THEN 'waiting_children' ELSE 'queued' END, updated_at = ? "
            "WHERE status = 'running' AND NOT EXISTS ("
            "  SELECT 1 FROM sessions s WHERE s.task_id = tasks.task_id "
            "  AND s.status = 'running'"
            ")",
            (now,),
        )
        return cur.rowcount


__all__ = (
    "assert_task_claim_and_paths_available_tx",
    "cancel_task",
    "coerce_harness_kind",
    "coerce_task_mode",
    "collect_foreign_active_owned_paths_tx",
    "count_open_children_tx",
    "create_task",
    "get_task_detail",
    "has_required_finding_tx",
    "insert_task_tx",
    "list_tasks",
    "load_ancestor_task_ids_tx",
    "parse_stored_owned_paths",
    "recover_orphaned_running_tasks",
    "resolve_task_shas",
    "spawn_child_task",
    "steer_task",
    "wake_ready_parents",
)
