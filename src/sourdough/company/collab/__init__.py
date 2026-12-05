"""Unified Work-Centric Company Collaboration Layer (ADR-41..ADR-43)."""

from sourdough.company.collab.publish import PublishCoordinator, PublishFlowInput, PublishResult
from sourdough.company.collab.work_board import WorkBoardService
from sourdough.company.collab.work_entries_ops import AddWorkEntryInput, WorkEntryResult
from sourdough.company.collab.work_outcomes_ops import (
    FollowUpWorkSpec,
    OutcomeAttribution,
    OutcomeRecordResult,
    OutcomeVerdict,
    RecordOutcomeInput,
)
from sourdough.company.collab.work_types import (
    CreateWorkInput,
    UpdateWorkInput,
    WorkBoardHooks,
    WorkItemDetails,
)

__all__ = [
    "AddWorkEntryInput",
    "CreateWorkInput",
    "FollowUpWorkSpec",
    "OutcomeAttribution",
    "OutcomeRecordResult",
    "OutcomeVerdict",
    "PublishCoordinator",
    "PublishFlowInput",
    "PublishResult",
    "RecordOutcomeInput",
    "UpdateWorkInput",
    "WorkBoardHooks",
    "WorkBoardService",
    "WorkEntryResult",
    "WorkItemDetails",
]
