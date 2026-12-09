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
from sourdough.company.work.validation import (
    DEFAULT_ASSERTION_VERIFIERS,
    AssertionCheckResult,
    AssertionVerifier,
    ValidationEvalContext,
    WorkValidationDeps,
    WorkValidationResult,
    WorkValidationService,
)
from sourdough.company.work.validation_spec import (
    AssertionKind,
    ValidationAssertion,
    ValidationSpec,
    assert_can_mutate_validation_spec,
    assert_work_validation_satisfied,
    canonical_validation_spec_json,
    compute_validation_spec_sha256,
    has_current_validation_receipt,
    parse_validation_spec,
)

__all__ = [
    "DEFAULT_ASSERTION_VERIFIERS",
    "AddWorkEntryInput",
    "AssertionCheckResult",
    "AssertionKind",
    "AssertionVerifier",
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
    "ValidationAssertion",
    "ValidationEvalContext",
    "ValidationSpec",
    "VerificationGateContext",
    "WorkBoardHooks",
    "WorkBoardService",
    "WorkEntryResult",
    "WorkItemDetails",
    "WorkValidationDeps",
    "WorkValidationResult",
    "WorkValidationService",
    "assert_can_mutate_validation_spec",
    "assert_work_validation_satisfied",
    "canonical_validation_spec_json",
    "compute_validation_spec_sha256",
    "enforce_plane1_verification_gate",
    "has_current_validation_receipt",
    "parse_validation_spec",
]
