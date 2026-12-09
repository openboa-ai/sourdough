"""Input and detail DTOs for WorkBoardService."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from sourdough.company.governance.audit import AuditService
from sourdough.company.governance.policy_service import PolicyService
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.repos import RepoBranch, RepoStore
from sourdough.foundation.contracts.state_models import (
    WorkEntryRecord,
    WorkExecutionStats,
    WorkItemRecord,
    WorkKind,
    WorkStatus,
)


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
