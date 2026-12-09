"""Pydantic v2 wire schemas for :8080 Company Readiness & Operational Signals routes."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictStr


class ReadinessCheckResponse(BaseModel):
    """Single deterministic, semantic, or custom Company Readiness check result."""

    check_id: str
    pillar_id: str
    level: str
    scope: str
    mode: str
    status: str
    severity: str
    title: str
    detail: str
    target_path: str = ""
    remediation_prompt: str = ""


class ReadinessPillarResponse(BaseModel):
    """Aggregated score for one of the 8 domain-neutral readiness pillars."""

    pillar_id: str
    title: str
    passed: int
    failed: int
    skipped: int
    score: float


class ReadinessLevelSummaryResponse(BaseModel):
    """Per-level maturity gate score and unlock state."""

    level: str
    label: str
    passed: int
    failed: int
    skipped: int
    danger_failures: int
    score: float
    unlocked: bool


class ReadinessCustomSummaryResponse(BaseModel):
    """Separate Board custom-criteria summary (never alters L1-L5)."""

    total: int
    passed: int
    failed: int
    skipped: int
    score: float


class CompanyReadinessResponse(BaseModel):
    """Company Readiness report returned by GET /v1/admin/readiness."""

    level: str
    level_label: str
    overall_score: float
    live_gate_ready: bool
    evaluated_at_ns: int
    pillars: list[ReadinessPillarResponse] = Field(default_factory=list)
    levels: list[ReadinessLevelSummaryResponse] = Field(default_factory=list)
    checks: list[ReadinessCheckResponse] = Field(default_factory=list)
    custom_criteria: list[ReadinessCheckResponse] = Field(default_factory=list)
    custom_summary: ReadinessCustomSummaryResponse
    coverage: dict[str, Any] = Field(default_factory=dict)
    report_artifact_id: str | None = None
    prior_report_artifact_id: str | None = None


class AssignReadinessFixRequest(BaseModel):
    """Request body for POST /v1/admin/readiness/assign-fix."""

    model_config = ConfigDict(extra="forbid")

    check_id: StrictStr
    assignee_id: StrictStr | None = None


class AssignReadinessFixResponse(BaseModel):
    """Created or deduplicated remediation WorkItem for a failing readiness check."""

    check_id: str
    work_id: str
    title: str
    status: str
    assignee_id: str | None = None
    deduplicated: bool = False


class OperationalSignalResponse(BaseModel):
    """Serialized operational_signals row."""

    signal_id: str
    category: str
    severity: str
    dedupe_key: str
    resource_ref: str
    status: str
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)
    detected_at_ns: int
    updated_at_ns: int
    acked_by: str | None = None
    resolved_at_ns: int | None = None


class OperationalSignalListResponse(BaseModel):
    """Filtered list of operational signals (GET /v1/admin/signals)."""

    items: list[OperationalSignalResponse] = Field(default_factory=list)
    coverage: dict[str, Any] = Field(default_factory=dict)


class SignalResolveRequest(BaseModel):
    """Optional request body for POST /v1/admin/signals/{signal_id}/resolve."""

    model_config = ConfigDict(extra="forbid")

    note: StrictStr = ""


__all__ = [
    "AssignReadinessFixRequest",
    "AssignReadinessFixResponse",
    "CompanyReadinessResponse",
    "OperationalSignalListResponse",
    "OperationalSignalResponse",
    "ReadinessCheckResponse",
    "ReadinessCustomSummaryResponse",
    "ReadinessLevelSummaryResponse",
    "ReadinessPillarResponse",
    "SignalResolveRequest",
]
