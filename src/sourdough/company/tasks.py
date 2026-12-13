"""L4 hierarchical single-owner `Task` creation, lineage/quotas, pagination, and parent wake."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from sourdough.company.agents import get_agent
from sourdough.company.task_attestations import TaskRecord, _row_to_task, get_task
from sourdough.foundation.clock import Clock, format_utc, parse_utc, utc_date_str
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import ConflictError, ValidationError
from sourdough.foundation.ids import new_id
from sourdough.foundation.types import (
    CoverageResult,
    JsonValue,
    PriorityLane,
    Provenance,
    TaskStatus,
    canonical_json_dumps,
    canonical_json_sha256,
)
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.continuity_store import has_settling_task_publication
from sourdough.runtime.sessions import (
    SessionRecord,
    append_session_event,
    create_session,
    evaluate_waiting_session,
    get_session,
)
from sourdough.security.audit import append_audit_event

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.foundation.ports import BlobStore, GitProvider
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

__all__ = (
    "PreparedTaskGitContext",
    "TaskRecord",
    "WaitOutput",
    "assignment_digest",
    "block_task",
    "create_task",
    "ensure_no_pending_proposal",
    "ensure_no_unresolved_task_blockers",
    "get_task",
    "has_active_dependents",
    "list_tasks",
    "prepare_task_creation_git_context",
    "require_settled_dependents",
    "resolve_default_owner_agent_id",
    "wake_parent_sessions_waiting_on_task",
)


@dataclass(frozen=True, slots=True)
class PreparedTaskGitContext:
    """Off-lock Git snapshot prepared before `create_task` enters `BEGIN IMMEDIATE`."""

    base_commit_sha: str
    verified_review_branch: str | None = None


def prepare_task_creation_git_context(
    git: GitProvider,
    *,
    company_id: str,
    review_branch: str | None = None,
) -> PreparedTaskGitContext:
    """Read `main` head and verify any `review_branch` ref exists OUTSIDE SQLite write locks."""
    base_sha = git.head_sha(company_id, "main")
    if base_sha is None:
        raise ConflictError("workspace_uninitialized", "Company workspace main branch is missing.")
    verified_review: str | None = None
    if review_branch is not None:
        if not review_branch.startswith("task/"):
            raise ValidationError(
                "invalid_review_branch",
                "review_branch must reference an active company 'task/<task_id>' branch.",
            )
        if git.head_sha(company_id, review_branch) is None:
            raise ValidationError(
                "review_branch_unmaterialized",
                f"review_branch '{review_branch}' has no materialized Git ref yet.",
            )
        verified_review = review_branch
    return PreparedTaskGitContext(
        base_commit_sha=base_sha,
        verified_review_branch=verified_review,
    )


def resolve_default_owner_agent_id(
    handle: SqlReadHandle | SqlWriteHandle,
    explicit_owner_agent_id: str | None,
) -> str:
    """Resolve `owner_agent_id` via explicit ID -> `default_agent_id` -> sole active agent."""
    if explicit_owner_agent_id is not None:
        agt = get_agent(handle, explicit_owner_agent_id)
        if agt.status != "active":
            raise ConflictError(
                "agent_not_active", f"Agent '{explicit_owner_agent_id}' is '{agt.status}'."
            )
        return agt.agent_id
    company = get_company(handle)
    if company.policy.default_agent_id is not None:
        row = handle.fetchone(
            "SELECT agent_id, status FROM agents WHERE agent_id = ?;",
            (company.policy.default_agent_id,),
        )
        if row is not None and str(row["status"]) == "active":
            return str(row["agent_id"])
    active_rows = handle.fetch_bounded(
        "SELECT agent_id FROM agents WHERE status = 'active';",
        max_rows=2,
    ).items
    if len(active_rows) == 1:
        return str(active_rows[0]["agent_id"])
    raise ValidationError(
        "owner_agent_required",
        "Specify owner_agent_id or set company.policy.default_agent_id.",
    )


def _enforce_agent_spinoff_quotas_in_tx(
    tx: SqlWriteHandle,
    *,
    actor_id: str,
    origin_session_id: str | None,
    config: RuntimeConfig,
    clock: Clock,
) -> None:
    if not origin_session_id:
        raise ValidationError(
            "origin_session_required",
            "Agent spinoff tasks require origin_session_id for per-session quota enforcement.",
        )
    if tx.fetchone("SELECT 1 FROM sessions WHERE session_id = ?;", (origin_session_id,)) is None:
        raise ValidationError(
            "invalid_origin_session",
            f"Unknown origin_session_id '{origin_session_id}'.",
        )
    ses_cnt = tx.fetchone(
        "SELECT COUNT(*) AS c FROM audit_log "
        "WHERE event_name = 'task.created' "
        "AND json_extract(details_json, '$.is_spinoff') = 1 "
        "AND json_extract(details_json, '$.origin_session_id') = ?;",
        (origin_session_id,),
    )
    if ses_cnt is not None and int(ses_cnt["c"] or 0) >= config.max_spinoff_tasks_per_session:
        raise ConflictError(
            "max_session_spinoffs_reached",
            f"Session reached max_spinoff_tasks_per_session "
            f"({config.max_spinoff_tasks_per_session}).",
        )
    day_prefix = f"{utc_date_str(clock.now_utc())}T00:00:00.000000Z"
    day_cnt = tx.fetchone(
        "SELECT COUNT(*) AS c FROM audit_log "
        "WHERE event_name = 'task.created' AND actor_type = 'agent' AND actor_id = ? "
        "AND json_extract(details_json, '$.is_spinoff') = 1 AND created_at >= ?;",
        (actor_id, day_prefix),
    )
    if day_cnt is not None and int(day_cnt["c"] or 0) >= config.max_agent_spinoffs_per_day:
        raise ConflictError(
            "max_agent_spinoffs_per_day_reached",
            f"Agent reached max_agent_spinoffs_per_day ({config.max_agent_spinoffs_per_day}).",
        )


def _resolve_lineage_and_quotas_in_tx(
    tx: SqlWriteHandle,
    *,
    parent_task_id: str | None,
    origin_task_id: str | None,
    origin_session_id: str | None,
    priority_lane: PriorityLane,
    actor_type: str,
    actor_id: str,
    config: RuntimeConfig,
    clock: Clock,
) -> tuple[int, PriorityLane, str | None, int, bool]:
    """Derive depth, lane, origin_task_id, spinoff_depth, and enforce fan-out/spinoff quotas."""
    if parent_task_id is not None:
        parent = get_task(tx, parent_task_id)
        if parent.status in {"done", "cancelled"}:
            raise ConflictError(
                "parent_task_terminal", "Cannot attach child to terminal parent task."
            )
        ensure_no_pending_proposal(tx, parent_task_id, gated_only=True)
        require_settled_publication(tx, parent_task_id)
        if parent.depth >= 5:
            raise ValidationError("max_task_depth", "Maximum task nesting depth (5) exceeded.")
        child_cnt = tx.fetchone(
            "SELECT COUNT(*) AS c FROM tasks WHERE parent_task_id = ?;",
            (parent_task_id,),
        )
        if child_cnt is not None and int(child_cnt["c"] or 0) >= config.max_child_tasks_per_task:
            raise ConflictError(
                "max_child_tasks_reached", "Parent task child fan-out limit reached."
            )
        return (
            parent.depth + 1,
            parent.priority_lane,
            parent.origin_task_id,
            parent.spinoff_depth,
            False,
        )

    if origin_task_id is None:
        if actor_type == "agent":
            raise ValidationError(
                "agent_task_requires_lineage",
                "Agent-created independent tasks require origin_task_id and origin_session_id.",
            )
        return 0, priority_lane, None, 0, False

    origin = get_task(tx, origin_task_id)
    derived_depth = origin.spinoff_depth + 1
    if derived_depth > config.max_spinoff_depth:
        raise ValidationError(
            "max_spinoff_depth",
            f"Derived spinoff depth ({derived_depth}) exceeds max ({config.max_spinoff_depth}).",
        )
    derived_lane: PriorityLane = 3 if (origin.priority_lane == 3 or priority_lane == 3) else 2
    if actor_type == "agent":
        _enforce_agent_spinoff_quotas_in_tx(
            tx,
            actor_id=actor_id,
            origin_session_id=origin_session_id,
            config=config,
            clock=clock,
        )
    return 0, derived_lane, origin_task_id, derived_depth, True


def _validate_active_review_branch(
    tx: SqlReadHandle | SqlWriteHandle,
    *,
    review_branch: str,
    git_context: PreparedTaskGitContext | None,
) -> None:
    if not review_branch.startswith("task/"):
        raise ValidationError(
            "invalid_review_branch",
            "review_branch must reference an active company 'task/<task_id>' branch.",
        )
    if git_context is None or git_context.verified_review_branch != review_branch:
        raise ValidationError(
            "review_branch_unmaterialized",
            "review_branch must be verified as a materialized Git ref outside the DB transaction.",
        )
    row = tx.fetchone(
        "SELECT status FROM tasks WHERE git_branch = ? AND status NOT IN ('done', 'cancelled');",
        (review_branch,),
    )
    if row is None:
        raise ValidationError(
            "invalid_review_branch",
            f"review_branch '{review_branch}' does not match any active task branch.",
        )


def _default_task_prompt(
    *,
    title: str,
    description: str,
    acceptance_criteria: str | None,
    review_branch: str | None,
) -> str:
    parts = [f"Task: {title}"]
    if description:
        parts.append(f"Goal:\n{description}")
    if acceptance_criteria:
        parts.append(f"Acceptance Criteria:\n{acceptance_criteria}")
    if review_branch:
        parts.append(f"Peer Review Target Branch: `{review_branch}`")
    return "\n\n".join(parts)


def create_task(
    tx: SqlWriteHandle,
    *,
    title: str,
    description: str,
    clock: Clock,
    config: RuntimeConfig,
    actor_type: str,
    actor_id: str,
    trace_id: str,
    git_context: PreparedTaskGitContext | None = None,
    base_commit_sha_override: str | None = None,
    owner_agent_id: str | None = None,
    priority_lane: PriorityLane = 1,
    session_priority_lane: PriorityLane | None = None,
    parent_task_id: str | None = None,
    origin_task_id: str | None = None,
    origin_session_id: str | None = None,
    trigger_id: str | None = None,
    acceptance_criteria: str | None = None,
    review_branch: str | None = None,
    learning_context: Mapping[str, JsonValue] | None = None,
    session_not_before_at: str | None = None,
    initial_prompt: str | None = None,
    initial_prompt_provenance: Provenance | None = None,
    device_id: str | None = None,
    scrubber: SecretScrubber | None = None,
) -> tuple[TaskRecord, SessionRecord]:
    """Atomically create a `Task` (using off-lock `git_context`) and enqueue its initial Session."""
    if not title.strip():
        raise ValidationError("invalid_task_title", "Task title must not be empty.")
    if session_not_before_at is not None:
        try:
            _ = parse_utc(session_not_before_at)
        except ValueError as exc:
            raise ValidationError(
                "invalid_timestamp", f"Invalid session_not_before_at: {session_not_before_at!r}"
            ) from exc

    company = get_company(tx)
    if company.status != "active" or company.paused:
        raise ConflictError("company_paused", "Cannot create tasks while company is paused.")

    active_row = tx.fetchone(
        "SELECT COUNT(*) AS c FROM tasks WHERE status NOT IN ('done', 'cancelled');",
    )
    max_active = config.max_active_tasks_per_company
    if active_row is not None and int(active_row["c"] or 0) >= max_active:
        raise ConflictError(
            "max_active_tasks_reached",
            f"Company reached max_active_tasks_per_company ({max_active}).",
        )

    depth, resolved_lane, resolved_origin, resolved_spinoff_depth, is_spinoff = (
        _resolve_lineage_and_quotas_in_tx(
            tx,
            parent_task_id=parent_task_id,
            origin_task_id=origin_task_id,
            origin_session_id=origin_session_id,
            priority_lane=priority_lane,
            actor_type=actor_type,
            actor_id=actor_id,
            config=config,
            clock=clock,
        )
    )
    if review_branch is not None:
        _validate_active_review_branch(tx, review_branch=review_branch, git_context=git_context)

    base_sha = (
        base_commit_sha_override
        if base_commit_sha_override is not None
        else (git_context.base_commit_sha if git_context is not None else None)
    )
    if not base_sha or not base_sha.strip():
        raise ValidationError(
            "base_commit_sha_required",
            "Task creation requires off-lock PreparedTaskGitContext or base_commit_sha_override.",
        )

    resolved_owner = resolve_default_owner_agent_id(tx, owner_agent_id)
    task_id = new_id("task")
    now_iso = format_utc(clock.now_utc())
    git_branch = f"task/{task_id}"
    learning_json = canonical_json_dumps(dict(learning_context)) if learning_context else None
    tx.execute(
        "INSERT INTO tasks ("
        "task_id, parent_task_id, origin_task_id, spinoff_depth, trigger_id, depth, "
        "owner_agent_id, priority_lane, title, description, acceptance_criteria, status, "
        "git_branch, base_commit_sha, review_branch, learning_context_json, version, "
        "created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, 1, ?, ?);",
        (
            task_id,
            parent_task_id,
            resolved_origin,
            resolved_spinoff_depth,
            trigger_id,
            depth,
            resolved_owner,
            resolved_lane,
            title.strip(),
            description.strip(),
            acceptance_criteria,
            git_branch,
            base_sha.strip(),
            review_branch,
            learning_json,
            now_iso,
            now_iso,
        ),
    )

    ses = create_session(
        tx,
        task_id=task_id,
        agent_id=resolved_owner,
        priority_lane=session_priority_lane or resolved_lane,
        isolation_scope="standard",
        not_before_at=session_not_before_at,
        clock=clock,
    )
    prompt_text = initial_prompt or _default_task_prompt(
        title=title.strip(),
        description=description.strip(),
        acceptance_criteria=acceptance_criteria,
        review_branch=review_branch,
    )
    prompt_provenance: Provenance = (
        initial_prompt_provenance
        if initial_prompt_provenance is not None
        else ("human_judgment" if actor_type == "member" else "internal_workspace")
    )
    append_session_event(
        tx,
        session_id=ses.session_id,
        event_type="turn_input",
        provenance=prompt_provenance,
        payload={"text": prompt_text},
        clock=clock,
        scrubber=scrubber,
    )
    audit_details: dict[str, JsonValue] = {
        "owner_agent_id": resolved_owner,
        "priority_lane": resolved_lane,
        "is_spinoff": 1 if is_spinoff else 0,
    }
    if resolved_origin is not None:
        audit_details["origin_task_id"] = resolved_origin
    if origin_session_id is not None:
        audit_details["origin_session_id"] = origin_session_id
    append_audit_event(
        tx,
        actor_type=actor_type,
        actor_id=actor_id,
        device_id=device_id,
        event_name="task.created",
        target_ref=task_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details=audit_details,
    )
    return get_task(tx, task_id), get_session(tx, ses.session_id)


def list_tasks(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    status: TaskStatus | None = None,
    owner_agent_id: str | None = None,
    parent_task_id: str | None = None,
    after_cursor: tuple[str, str] | None = None,
    limit: int = 100,
) -> CoverageResult[TaskRecord]:
    """List tasks newest-first with `(created_at, task_id)` cursor pagination and SQL `LIMIT`."""
    clauses: list[str] = []
    params: list[str | int] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if owner_agent_id is not None:
        clauses.append("owner_agent_id = ?")
        params.append(owner_agent_id)
    if parent_task_id is not None:
        clauses.append("parent_task_id = ?")
        params.append(parent_task_id)
    if after_cursor is not None:
        cur_created_at, cur_task_id = after_cursor
        clauses.append("(created_at < ? OR (created_at = ? AND task_id < ?))")
        params.extend((cur_created_at, cur_created_at, cur_task_id))
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    bounded = max(1, min(limit, 500))
    page = handle.fetch_bounded(
        f"SELECT * FROM tasks {where}ORDER BY created_at DESC, task_id DESC LIMIT ?;",
        (*params, bounded + 1),
        max_rows=bounded,
    )
    return CoverageResult(
        items=tuple(_row_to_task(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=not page.has_more,
    )


def assignment_digest(task: TaskRecord) -> str:
    """Bind the submitted scope without including counters changed by approval itself."""
    return canonical_json_sha256(
        {
            "owner": task.owner_agent_id,
            "title": task.title,
            "description": task.description,
            "priority": task.priority_lane,
            "acceptance_criteria": task.acceptance_criteria,
        }
    )


def has_active_dependents(handle: SqlReadHandle | SqlWriteHandle, task_id: str) -> bool:
    """Each child must settle its own dependencies before its parent may finish."""
    return (
        handle.fetchone(
            "SELECT 1 FROM tasks WHERE parent_task_id=? "
            "AND status NOT IN ('done','cancelled') LIMIT 1;",
            (task_id,),
        )
        is not None
    )


def require_settled_dependents(handle: SqlReadHandle | SqlWriteHandle, task_id: str) -> None:
    """Reject completion while dependent work is outstanding."""
    if has_active_dependents(handle, task_id):
        raise ConflictError(
            "dependent_child_tasks_active",
            "Complete or cancel all dependent child tasks before calling task_complete.",
        )


def ensure_no_pending_proposal(
    handle: SqlReadHandle | SqlWriteHandle, task_id: str, *, gated_only: bool
) -> None:
    """Freeze the scope of a final submission until its approval and landing settle."""
    prop_row = handle.fetchone(
        "SELECT status FROM proposals WHERE task_id = ? AND (? = 0 OR action_kind='gated_merge') "
        "AND (status = 'pending' OR fulfillment_status = 'pending') LIMIT 1;",
        (task_id, int(gated_only)),
    )
    if prop_row is not None:
        if str(prop_row["status"]) == "pending":
            raise ConflictError(
                "pending_proposal_active", "Resolve the pending proposal before changing this task."
            )
        raise ConflictError(
            "fulfillment_pending",
            "Wait for the approved merge to settle before changing this task.",
        )


def ensure_no_unresolved_task_blockers(
    handle: SqlReadHandle | SqlWriteHandle, task_id: str
) -> None:
    """Fail closed if pending proposals, gated-merge fulfillments, or live actions block control."""
    ensure_no_pending_proposal(handle, task_id, gated_only=False)
    ea_row = handle.fetchone(
        "SELECT 1 AS hit FROM external_actions ea "
        "JOIN sessions s ON s.session_id = ea.session_id "
        "WHERE s.task_id = ? AND ea.status IN ('executing', 'unknown') LIMIT 1;",
        (task_id,),
    )
    if ea_row is not None:
        raise ConflictError(
            "active_external_actions_unresolved",
            "Reconcile executing or unknown external actions before steering or handoff.",
        )


@dataclass(frozen=True, slots=True)
class WaitOutput:
    """Company storage and limits for child results delivered when a task changes state."""

    config: RuntimeConfig
    blob_store: BlobStore | None
    company_id: str | None


def block_task(
    tx: SqlWriteHandle,
    *,
    cause: Literal["proposal_closed", "session_cancelled"],
    task_id: str,
    clock: Clock,
    wait_output: WaitOutput | None = None,
    scrubber: SecretScrubber | None = None,
) -> int:
    """Block eligible tasks and reevaluate parent waits in the same transaction."""
    row = tx.fetchone(
        "UPDATE tasks SET status = 'blocked', version = version + 1, updated_at = ? "
        "WHERE task_id = ? AND (status = 'waiting_human' "
        "OR (? = 'session_cancelled' AND status IN ('open', 'running'))) RETURNING parent_task_id;",
        (format_utc(clock.now_utc()), task_id, cause),
    )
    if row is not None and row["parent_task_id"] is not None:
        return wake_parent_sessions_waiting_on_task(
            tx,
            parent_task_id=str(row["parent_task_id"]),
            clock=clock,
            wait_output=wait_output,
            scrubber=scrubber,
        )
    return 0


def require_settled_publication(handle: SqlReadHandle | SqlWriteHandle, task_id: str) -> None:
    """Keep the publishing session recoverable and its dependency set closed."""
    if has_settling_task_publication(handle, task_id):
        raise ConflictError(
            "merge_in_progress",
            "Publication is settling. Use a separate task for new work "
            "or cancel the task to reconcile it.",
        )


def restore_submitted_task_metadata(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    title: str,
    description: str,
    priority_lane: PriorityLane,
) -> None:
    """Restore the published task row to the exact metadata submitted at merge admission."""
    tx.execute(
        "UPDATE tasks SET title = ?, description = ?, priority_lane = ? WHERE task_id = ?;",
        (title, description, priority_lane, task_id),
    )


def advance_unbranched_task_base(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    new_base_sha: str,
    clock: Clock,
) -> None:
    """Advance `base_commit_sha` on a task whose branch has not yet materialized."""
    tx.execute(
        "UPDATE tasks SET base_commit_sha = ?, version = version + 1, updated_at = ? "
        "WHERE task_id = ?;",
        (new_base_sha, format_utc(clock.now_utc()), task_id),
    )


def create_publication_successor_task(
    tx: SqlWriteHandle,
    *,
    origin: TaskRecord,
    commit_sha: str,
    now_iso: str,
    trace_id: str,
    source_session_id: str,
    after_event_seq: int,
    clock: Clock,
) -> tuple[str, SessionRecord]:
    """Transfer the released work slot atomically into a successor task for late inputs."""
    next_id = new_id("task")
    tx.execute(
        "INSERT INTO tasks (task_id,origin_task_id,spinoff_depth,owner_agent_id,priority_lane,"
        "title,description,acceptance_criteria,status,git_branch,base_commit_sha,"
        "parent_task_id,depth,review_branch,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,'open',?,?,?,?,?,?,?);",
        (
            next_id,
            origin.task_id,
            origin.spinoff_depth,
            origin.owner_agent_id,
            origin.priority_lane,
            origin.title,
            origin.description,
            origin.acceptance_criteria,
            f"task/{next_id}",
            commit_sha,
            origin.parent_task_id,
            origin.depth,
            origin.review_branch,
            now_iso,
            now_iso,
        ),
    )
    prior = get_session(tx, source_session_id)
    successor = create_session(
        tx,
        task_id=next_id,
        agent_id=origin.owner_agent_id,
        priority_lane=prior.priority_lane,
        not_before_at=prior.not_before_at,
        clock=clock,
    )
    append_audit_event(
        tx,
        actor_type="system",
        actor_id="merge_gate",
        event_name="task.created",
        target_ref=next_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details={
            "origin_task_id": origin.task_id,
            "owner_agent_id": origin.owner_agent_id,
            "priority_lane": origin.priority_lane,
            "is_spinoff": 0,
            "after_event_seq": after_event_seq,
            "origin_session_id": source_session_id,
            "commit_sha": commit_sha,
        },
    )
    return next_id, successor


def wake_parent_sessions_waiting_on_task(
    tx: SqlWriteHandle,
    *,
    parent_task_id: str,
    clock: Clock,
    wait_output: WaitOutput | None = None,
    scrubber: SecretScrubber | None = None,
) -> int:
    """Re-evaluate `waiting_async` sessions on `parent_task_id`, forwarding child spill bounds."""
    rows = tx.fetch_bounded(
        "SELECT session_id FROM sessions WHERE task_id = ? AND status = 'waiting_async';",
        (parent_task_id,),
        max_rows=200,
    ).items
    if not rows:
        return 0
    output = wait_output or WaitOutput(RuntimeConfig(), None, None)
    return sum(
        evaluate_waiting_session(
            tx,
            session_id=str(row["session_id"]),
            clock=clock,
            max_child_result_bytes=output.config.max_child_result_bytes,
            max_blob_bytes=output.config.max_blob_bytes,
            max_company_blob_bytes=output.config.max_company_blob_bytes,
            scrubber=scrubber,
            blob_store=output.blob_store,
            company_id=output.company_id,
        )
        for row in rows
    )


def mark_task_waiting_human_in_tx(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    clock: Clock,
) -> None:
    """Park `task_id` in `waiting_human` inside an existing write transaction."""
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE tasks SET status = 'waiting_human', version = version + 1, updated_at = ? "
        "WHERE task_id = ?;",
        (now_iso, task_id),
    )


def cancel_p3_task_in_tx(
    tx: SqlWriteHandle,
    *,
    task_id: str,
    clock: Clock,
) -> None:
    """Auto-cancel a failed P3 learning task inside an existing write transaction."""
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE tasks SET status = 'cancelled', completed_at = ?, "
        "version = version + 1, updated_at = ? WHERE task_id = ?;",
        (now_iso, now_iso, task_id),
    )
