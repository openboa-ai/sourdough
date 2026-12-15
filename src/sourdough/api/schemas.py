"""Strict Pydantic v2 request schemas for the L3 Control Plane HTTP API."""

from __future__ import annotations

from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sourdough.company.proposals import ProposalAction, ReconcileOutcome
from sourdough.domain.types import (
    AgentStatus,
    ConnectorKind,
    FindingStatus,
    HarnessKind,
    SecretScope,
    TaskMode,
    TriggerKind,
)

_MIN_INT64: Final[int] = -(1 << 63)
_MAX_INT64: Final[int] = (1 << 63) - 1

Int64 = Annotated[int, Field(ge=_MIN_INT64, le=_MAX_INT64)]
TaskPriority = Annotated[int, Field(ge=1, le=3)]


class _StrictRequest(BaseModel):
    """Base frozen, extra-forbidding, strict, finite-number HTTP request model."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        strict=True,
        allow_inf_nan=False,
    )


def _require_non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("Field must be a non-empty string.")
    return value


def _strip_if_str(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


class InitCompanyRequest(_StrictRequest):
    """Payload for `POST /api/v1/company/init`."""

    name: str
    charter_md: str
    checks_json: str | None = None
    policy: dict[str, object] | None = None

    @field_validator("name", "charter_md")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class PauseCompanyRequest(_StrictRequest):
    """Optional payload for `POST /api/v1/company/pause`."""

    reason: str | None = None


class PutProtectedFileRequest(_StrictRequest):
    """Payload for `PUT /api/v1/workspace/protected-file`."""

    path: str
    content: str
    message: str | None = None
    expected_main_sha: str | None = None

    @field_validator("path")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class CreateAgentRequest(_StrictRequest):
    """Payload for `POST /api/v1/agents`."""

    slug: str
    name: str | None = None
    harness: HarnessKind
    model: str
    role_summary: str | None = None
    writable_path_globs: list[str] | None = None
    daily_budget_micros: Int64 | None = None

    @field_validator("harness", mode="before")
    @classmethod
    def _strip_harness(cls, value: object) -> object:
        return _strip_if_str(value)

    @field_validator("slug", "model")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class PatchAgentRequest(_StrictRequest):
    """Payload for `PATCH /api/v1/agents/{agent_id}`."""

    status: AgentStatus | None = None
    model: str | None = None
    writable_path_globs: list[str] | None = None
    daily_budget_micros: Int64 | None = None
    role_summary: str | None = None

    @field_validator("status", mode="before")
    @classmethod
    def _strip_status(cls, value: object) -> object:
        return _strip_if_str(value)


class TriggerTaskTemplate(_StrictRequest):
    """Validated task template embedded inside a cron/timer trigger."""

    title: str | None = None
    instructions: str | None = None
    mode: Literal["standard", "blind_research"] | None = None
    priority: TaskPriority | None = None

    @field_validator("mode", mode="before")
    @classmethod
    def _strip_mode(cls, value: object) -> object:
        return _strip_if_str(value)


class CreateTriggerRequest(_StrictRequest):
    """Payload for `POST /api/v1/triggers`."""

    agent_id: str
    kind: TriggerKind
    schedule_expr: str
    next_fire_at: str
    task_template: TriggerTaskTemplate
    precheck_cmd: list[str] | None = None

    @field_validator("kind", mode="before")
    @classmethod
    def _strip_kind(cls, value: object) -> object:
        return _strip_if_str(value)

    @field_validator("agent_id", "schedule_expr", "next_fire_at")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class PatchTriggerRequest(_StrictRequest):
    """Payload for `PATCH /api/v1/triggers/{trigger_id}`."""

    enabled: bool | None = None
    reset_failures: bool | None = None


class CreateTaskRequest(_StrictRequest):
    """Payload for `POST /api/v1/tasks`."""

    agent_id: str | None = None
    agent_slug: str | None = None
    mode: TaskMode | None = None
    target_sha: str | None = None
    priority: TaskPriority | None = None
    title: str
    instructions: str

    @field_validator("mode", mode="before")
    @classmethod
    def _strip_mode(cls, value: object) -> object:
        return _strip_if_str(value)

    @field_validator("title", "instructions")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class SteerTaskRequest(_StrictRequest):
    """Payload for `POST /api/v1/tasks/{task_id}/steer`."""

    note: str

    @field_validator("note")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class UndoTaskRequest(_StrictRequest):
    """Optional payload for `POST /api/v1/tasks/{task_id}/undo`."""

    reason: str | None = None


class ResolveProposalRequest(_StrictRequest):
    """Payload for `POST /api/v1/proposals/{proposal_id}/resolve`."""

    action: ProposalAction
    expected_payload_sha256: str
    resolution_note: str | None = None
    note: str | None = None
    reconcile_outcome: ReconcileOutcome | None = None

    @field_validator("action", "reconcile_outcome", mode="before")
    @classmethod
    def _strip_enums(cls, value: object) -> object:
        return _strip_if_str(value)

    @field_validator("expected_payload_sha256")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class PatchFindingRequest(_StrictRequest):
    """Payload for `PATCH /api/v1/findings/{finding_id}`."""

    status: FindingStatus

    @field_validator("status", mode="before")
    @classmethod
    def _strip_status(cls, value: object) -> object:
        return _strip_if_str(value)


class SetSecretRequest(_StrictRequest):
    """Payload for `POST /api/v1/secrets`."""

    slug: str
    scope: SecretScope
    plaintext: str

    @field_validator("scope", mode="before")
    @classmethod
    def _strip_scope(cls, value: object) -> object:
        return _strip_if_str(value)

    @field_validator("slug")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class CreateConnectorRequest(_StrictRequest):
    """Payload for `POST /api/v1/connectors`."""

    slug: str
    kind: ConnectorKind | None = None
    base_url: str
    allowed_hosts: list[str] = Field(min_length=1)
    allowed_methods: list[str] | None = None
    allowed_paths: list[str] | None = None
    allowed_tools: list[str] | None = None
    operation_rules: list[dict[str, object]] | None = None
    secret_id: str | None = None
    auth_injection: dict[str, object] | None = None

    @field_validator("kind", mode="before")
    @classmethod
    def _strip_kind(cls, value: object) -> object:
        return _strip_if_str(value)

    @field_validator("slug", "base_url")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        return _require_non_blank(value)


class PatchConnectorRequest(_StrictRequest):
    """Payload for `PATCH /api/v1/connectors/{connector_id}`."""

    enabled: bool
