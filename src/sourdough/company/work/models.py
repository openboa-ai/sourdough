"""Input and detail DTOs for WorkBoardService."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from sourdough.company.governance.audit import AuditService
from sourdough.company.governance.policy_service import PolicyService
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.repos import RepoBranch, RepoStore
from sourdough.foundation.contracts.state import UnitOfWork
from sourdough.foundation.contracts.state_models import (
    WorkEntryRecord,
    WorkExecutionStats,
    WorkItemRecord,
    WorkKind,
    WorkStatus,
)
from sourdough.foundation.errors import PolicyDeniedError, ValidationFailedError


@dataclass(frozen=True, slots=True)
class RepoValidationSnapshot:
    """Immutable Git snapshot (all branch heads, checks.json & oracle tree digest)."""

    branches: tuple[RepoBranch, ...]
    checks_manifest_raw: bytes | None = None
    oracle_tree_sha256: str = ""


@dataclass(frozen=True, slots=True)
class CreateWorkInput:
    """Parameters for creating a WorkItem (initiative or work) with optional relations."""

    title: str
    created_by: str
    kind: WorkKind = "work"
    status: WorkStatus = "open"
    description: str = ""
    priority: int = 2
    assignee_id: str | None = None
    reviewer_id: str | None = None
    parent_id: str | None = None
    expected_outcome: str = ""
    outcome_review_at_ns: int | None = None
    outcome_review_after_seconds: int | None = None
    links: tuple[str, ...] = ()
    blocked_by: tuple[str, ...] = ()
    follows_up: tuple[str, ...] = ()
    relates_to: tuple[str, ...] = ()
    idempotency_key: str | None = None
    due_at_ns: int | None = None
    validation_spec_json: str | None = None
    budget_usd_minor: int | None = None
    budget_tokens: int | None = None
    budget_max_shifts: int | None = None
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None


@dataclass(frozen=True, slots=True)
class UpdateWorkInput:
    """Consolidated CAS update (claim, status, assignment, links, relations, review_feedback)."""

    work_id: str
    expected_version: int
    actor_id: str
    claim: bool = False
    override_blockers: bool = False
    status: WorkStatus | None = None
    title: str | None = None
    description: str | None = None
    priority: int | None = None
    assignee_id: str | None = None
    reviewer_id: str | None = None
    parent_id: str | None = None
    expected_outcome: str | None = None
    outcome_review_at_ns: int | None = None
    outcome_review_after_seconds: int | None = None
    due_at_ns: int | None = None
    validation_spec_set: bool = False
    validation_spec_json: str | None = None
    budget_usd_minor_set: bool = False
    budget_usd_minor: int | None = None
    budget_tokens_set: bool = False
    budget_tokens: int | None = None
    budget_max_shifts_set: bool = False
    budget_max_shifts: int | None = None
    candidate_commit_sha: str | None = None
    repo_validation_snapshot: RepoValidationSnapshot | None = None
    links: tuple[str, ...] | None = None
    add_blocked_by: tuple[str, ...] = ()
    remove_blocked_by: tuple[str, ...] = ()
    add_follows_up: tuple[str, ...] = ()
    add_relates_to: tuple[str, ...] = ()
    review_feedback: str | None = None
    shift_id: str | None = None
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None


@dataclass(frozen=True, slots=True)
class WorkItemDetails:
    """Rich work item view bundling item, hierarchy, relations, entries & shift economics."""

    item: WorkItemRecord
    blocked_by: tuple[str, ...]
    dependents: tuple[str, ...]
    follows_up: tuple[str, ...] = ()
    followed_by: tuple[str, ...] = ()
    relates_to: tuple[str, ...] = ()
    parent_title: str | None = None
    children: tuple[WorkItemRecord, ...] = ()
    entries: tuple[WorkEntryRecord, ...] = ()
    open_elicitations: tuple[WorkEntryRecord, ...] = ()
    execution_stats: WorkExecutionStats = field(default_factory=WorkExecutionStats)


@dataclass(frozen=True, slots=True)
class WorkBoardHooks:
    """Optional collaborator hooks for WorkBoardService."""

    config_provider: Callable[[], RuntimeConfig] | None = None
    repo: RepoStore | None = None
    audit: AuditService | None = None
    policies: PolicyService | None = None
    on_work_closed: Callable[[str], None] | None = None


def validate_work_budget_fields(
    budget_usd_minor: int | None,
    budget_tokens: int | None,
    budget_max_shifts: int | None,
) -> None:
    """Reject negative per-mission delivery budget ceilings."""
    for name, val in (
        ("budget_usd_minor", budget_usd_minor),
        ("budget_tokens", budget_tokens),
        ("budget_max_shifts", budget_max_shifts),
    ):
        if val is not None and val < 0:
            raise ValidationFailedError(f"{name} must be >= 0 (got {val}).")


@dataclass(frozen=True, slots=True)
class MissionBudgetActor:
    """Authority context for evaluating mission budget and reparenting guards."""

    actor_id: str
    is_board: bool
    has_budget_manage_permission: bool


@dataclass(frozen=True, slots=True)
class MissionBudgetCaps:
    """Target per-mission budget ceilings validated against existing work caps."""

    usd_minor: int | None
    tokens: int | None
    max_shifts: int | None


def assert_can_raise_mission_budget(
    cur: WorkItemRecord,
    *,
    actor: MissionBudgetActor,
    next_caps: MissionBudgetCaps,
) -> list[str]:
    """Require Board or explicit 'budget.manage' authority to raise or clear mission caps."""
    checks = (
        ("budget_usd_minor", cur.budget_usd_minor, next_caps.usd_minor),
        ("budget_tokens", cur.budget_tokens, next_caps.tokens),
        ("budget_max_shifts", cur.budget_max_shifts, next_caps.max_shifts),
    )
    raised = [
        field_name
        for field_name, old_val, new_val in checks
        if old_val is not None and (new_val is None or new_val > old_val)
    ]
    if not raised or actor.is_board or actor.has_budget_manage_permission:
        return raised
    raise PolicyDeniedError(
        f"Actor '{actor.actor_id}' cannot raise or clear '{raised[0]}' on work '{cur.work_id}'.",
        hint="Raising or clearing mission budgets requires Board or explicit 'budget.manage'.",
    )


def _walk_work_ancestors(uow: UnitOfWork, start_parent_id: str | None) -> list[WorkItemRecord]:
    out: list[WorkItemRecord] = []
    seen: set[str] = set()
    cur_pid = start_parent_id
    while cur_pid and cur_pid not in seen and len(out) < 64:
        seen.add(cur_pid)
        anc = uow.collab.get_work_item(cur_pid)
        if anc is None:
            break
        out.append(anc)
        cur_pid = anc.parent_id
    return out


def assert_can_reparent_capped_mission(
    uow: UnitOfWork,
    cur: WorkItemRecord,
    next_parent_id: str | None,
    *,
    actor: MissionBudgetActor,
) -> list[str]:
    """Require Board or 'budget.manage' whenever reparenting escapes a budget-capped ancestor."""
    if next_parent_id == cur.parent_id:
        return []
    old_capped = {
        a.work_id
        for a in _walk_work_ancestors(uow, cur.parent_id)
        if a.budget_usd_minor is not None
        or a.budget_tokens is not None
        or a.budget_max_shifts is not None
    }
    if not old_capped:
        return []
    new_ancestors = {a.work_id for a in _walk_work_ancestors(uow, next_parent_id)}
    escaped = sorted(old_capped - new_ancestors)
    if not escaped or actor.is_board or actor.has_budget_manage_permission:
        return escaped
    raise PolicyDeniedError(
        f"Actor '{actor.actor_id}' cannot reparent work '{cur.work_id}' out of budget-capped "
        f"ancestor(s) {escaped}.",
        hint="Moving work out of a budget-capped mission requires Board or 'budget.manage'.",
    )
