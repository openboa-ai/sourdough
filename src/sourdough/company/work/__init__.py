"""Unified Work-Centric Company Collaboration bounded context."""

from sourdough.company.work.board import WorkBoardService
from sourdough.company.work.entries import AddWorkEntryInput, WorkEntryResult
from sourdough.company.work.models import (
    CreateWorkInput,
    UpdateWorkInput,
    WorkBoardHooks,
    WorkItemDetails,
)
from sourdough.company.work.outcomes import (
    FollowUpWorkSpec,
    OutcomeAttribution,
    OutcomeRecordResult,
    OutcomeVerdict,
    RecordOutcomeInput,
)
from sourdough.company.work.publish import (
    PublishCoordinator,
    PublishFlowInput,
    PublishResult,
    VerificationGateContext,
    enforce_plane1_verification_gate,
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
    "VerificationGateContext",
    "WorkBoardHooks",
    "WorkBoardService",
    "WorkEntryResult",
    "WorkItemDetails",
    "enforce_plane1_verification_gate",
]
