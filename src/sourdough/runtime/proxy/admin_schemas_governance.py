"""Pydantic v2 wire schemas for :8080 approvals & Plane 1 work validation routes."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

ApprovalDecisionLiteral = Literal["approve", "reject"]


class ApprovalItemResponse(BaseModel):
    """Serialized approval_requests record."""

    approval_id: str
    requester_id: str
    action: str
    resource: str
    args_redacted: dict[str, Any] = Field(default_factory=dict)
    args_hash: str
    preview: dict[str, Any] = Field(default_factory=dict)
    work_id: str | None = None
    required_approver: str
    status: str
    decided_by: str | None = None
    decision_note: str = ""
    expires_at_ns: int | None = None
    consumed_at_ns: int | None = None
    executed_at_ns: int | None = None
    created_at_ns: int
    has_local_payload: bool = False


class ApprovalListResponse(BaseModel):
    """List of approval requests (GET /v1/admin/approvals)."""

    items: list[ApprovalItemResponse]


class ApprovalDecideRequest(BaseModel):
    """Request body for POST /v1/admin/approvals/{approval_id}/decide."""

    model_config = ConfigDict(extra="forbid")

    decision: ApprovalDecisionLiteral
    note: StrictStr = ""


class ApprovalDecideResponse(BaseModel):
    """Decision outcome for POST /v1/admin/approvals/{approval_id}/decide."""

    approval: ApprovalItemResponse
    execution_result: dict[str, Any] | None = None
    execution_error: str | None = None


class WorkValidateRequest(BaseModel):
    """Optional request body for POST /v1/admin/work/{work_id}/validate."""

    model_config = ConfigDict(extra="forbid")

    dry_run: StrictBool = False


class WorkValidationAssertionResponse(BaseModel):
    """Result of one Plane 1 AssertionVerifier check."""

    kind: str
    passed: bool
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)


class WorkValidationResponse(BaseModel):
    """Result of POST /v1/admin/work/{work_id}/validate."""

    work_id: str
    passed: bool
    validation_status: str
    spec_sha256: str
    commit_sha: str | None = None
    entry_id: int | None = None
    dry_run: bool = False
    results: list[WorkValidationAssertionResponse] = Field(default_factory=list)


__all__ = [
    "ApprovalDecideRequest",
    "ApprovalDecideResponse",
    "ApprovalDecisionLiteral",
    "ApprovalItemResponse",
    "ApprovalListResponse",
    "WorkValidateRequest",
    "WorkValidationAssertionResponse",
    "WorkValidationResponse",
]
