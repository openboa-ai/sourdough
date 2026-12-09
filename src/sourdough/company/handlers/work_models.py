"""Single-source Pydantic v2 input models for the 7 work.* Core actions."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, StrictBool, StrictInt

from sourdough.company.handlers.common import ActionArgsModel, NonEmptyStr
from sourdough.company.work import OutcomeAttribution, OutcomeVerdict
from sourdough.foundation.contracts.state_models import (
    WorkHealth,
    WorkKind,
    WorkOutcomeStatus,
    WorkStatus,
)
from sourdough.foundation.json_codec import JsonObject


class WorkListArgs(ActionArgsModel):
    kind: WorkKind | None = None
    status: WorkStatus | None = None
    outcome_status: WorkOutcomeStatus | None = None
    parent_id: str | None = None
    assignee_id: str | None = None
    reviewer_id: str | None = None
    priority_max: StrictInt | None = None
    concise: StrictBool = True
    cursor: str | None = None
    limit: StrictInt | None = None


class WorkGetArgs(ActionArgsModel):
    work_id: NonEmptyStr = Field(description="Work item ID (e.g. wrk_...).")
    entries_limit: StrictInt = Field(default=20, ge=1)
    after_entry_id: StrictInt | None = None


class WorkCreateArgs(ActionArgsModel):
    title: NonEmptyStr = Field(description="Concise deliverable or initiative title.")
    kind: WorkKind = "work"
    status: Literal["open", "triage"] = "open"
    description: str = Field(default="", description="Detailed scope and acceptance criteria.")
    parent_id: str | None = Field(default=None, description="Parent initiative/work ID (depth<=3).")
    assignee_id: str | None = Field(default=None, description="Assigned agent_id (triggers wake).")
    reviewer_id: str | None = Field(
        default=None, description="Independent reviewer agent_id or board:owner for SoD."
    )
    priority: StrictInt = Field(
        default=2, ge=0, le=4, description="0 (urgent) .. 4 (low); default 2."
    )
    expected_outcome: str = Field(
        default="", description="Falsifiable target outcome & kill criteria declared upfront."
    )
    outcome_review_at_ns: StrictInt | None = Field(
        default=None, description="Optional timestamp (ns) to auto-schedule outcome review."
    )
    outcome_review_after_seconds: StrictInt | None = Field(
        default=None,
        ge=1,
        le=31_536_000,
        description="Optional relative delay (seconds) to auto-schedule outcome review.",
    )
    blocked_by: tuple[str, ...] = Field(
        default=(), description="Prerequisite work_ids (blocks DAG)."
    )
    follows_up: tuple[str, ...] = Field(default=(), description="Prior work_ids followed up on.")
    relates_to: tuple[str, ...] = Field(default=(), description="Cross-referenced work_ids.")
    links: tuple[str, ...] = Field(default=(), description="Branch names, file paths, or refs.")
    due_at_ns: StrictInt | None = None
    validation_spec: JsonObject | None = Field(
        default=None, description="Optional declarative Plane 1 ValidationSpec assertions."
    )
    budget_usd_minor: StrictInt | None = Field(
        default=None, ge=0, description="Optional mission USD budget cap (minor units)."
    )
    budget_tokens: StrictInt | None = Field(
        default=None, ge=0, description="Optional mission token budget cap."
    )
    budget_max_shifts: StrictInt | None = Field(
        default=None, ge=0, description="Optional mission shift count cap."
    )
    idempotency_key: str | None = None


class WorkUpdateArgs(ActionArgsModel):
    work_id: NonEmptyStr = Field(description="Target work item ID.")
    expected_version: StrictInt = Field(description="Current version for CAS safety.")
    claim: StrictBool = Field(default=False, description="Claim and set status='in_progress'.")
    status: WorkStatus | None = None
    title: str | None = None
    description: str | None = None
    priority: StrictInt | None = Field(default=None, ge=0, le=4)
    assignee_id: str | None = None
    reviewer_id: str | None = None
    parent_id: str | None = None
    expected_outcome: str | None = None
    outcome_review_at_ns: StrictInt | None = None
    outcome_review_after_seconds: StrictInt | None = Field(default=None, ge=1, le=31_536_000)
    due_at_ns: StrictInt | None = None
    validation_spec: JsonObject | None = Field(
        default=None, description="Declarative Plane 1 ValidationSpec (assignee cannot tamper)."
    )
    budget_usd_minor: StrictInt | None = Field(default=None, ge=0)
    budget_tokens: StrictInt | None = Field(default=None, ge=0)
    budget_max_shifts: StrictInt | None = Field(default=None, ge=0)
    links: tuple[str, ...] | None = Field(
        default=None, description="Full links array (include 'work/<agent>/<slug>' for in_review)."
    )
    add_blocked_by: tuple[str, ...] = ()
    remove_blocked_by: tuple[str, ...] = ()
    add_follows_up: tuple[str, ...] = ()
    add_relates_to: tuple[str, ...] = ()
    override_blockers: StrictBool = False
    review_feedback: str | None = Field(
        default=None, description="Plain-language critique when returning in_review -> in_progress."
    )


class WorkValidateArgs(ActionArgsModel):
    work_id: NonEmptyStr = Field(description="Target work_id whose validation_spec to evaluate.")


class WorkCommentArgs(ActionArgsModel):
    work_id: NonEmptyStr = Field(description="Target work_id owning this thread.")
    body: NonEmptyStr = Field(description="Markdown remark, question, or status update.")
    kind: Literal["comment", "elicitation", "status_update", "verification"] = "comment"
    reply_to_entry_id: StrictInt | None = Field(
        default=None, description="Root entry_id for 1-level reply (resolves open elicitation)."
    )
    target_id: str | None = Field(
        default=None, description="Required for kind='elicitation' (agent_id or 'board:owner')."
    )
    await_input: StrictBool = Field(
        default=True, description="For elicitation: pause in_progress -> needs_input."
    )
    question_schema: JsonObject | None = None
    health: WorkHealth | None = None
    audience: Literal["board", "internal"] | None = None
    verification: JsonObject | None = None
    mentions: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    idempotency_key: str | None = None


class WorkFollowUpArg(ActionArgsModel):
    title: NonEmptyStr
    description: str = ""
    priority: StrictInt = Field(default=2, ge=0, le=4)
    assignee_id: str | None = None
    reviewer_id: str | None = None
    expected_outcome: str = ""


class WorkRecordOutcomeArgs(ActionArgsModel):
    work_id: NonEmptyStr = Field(description="Completed or cancelled work_id to evaluate.")
    verdict: OutcomeVerdict
    summary: NonEmptyStr = Field(description="Concise 1-2 sentence observed business outcome.")
    details: str = Field(default="", description="Optional retrospective or root-cause analysis.")
    attribution: OutcomeAttribution | None = None
    metrics: JsonObject | None = None
    links: tuple[str, ...] = ()
    mentions: tuple[str, ...] = ()
    follow_ups: tuple[WorkFollowUpArg, ...] = ()
    idempotency_key: str | None = None
