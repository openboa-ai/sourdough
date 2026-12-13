"""Structured, actionable Sourdough domain and HTTP error hierarchy (PRINCIPLES.md #6)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

ErrorDetailValue = str | int | float | bool | None | tuple[str, ...] | list[str]


@dataclass(frozen=True, slots=True)
class ErrorEnvelope:
    """Wire-level structured error envelope returned by /api/v1 and CLI."""

    code: str
    message: str
    retryable: bool
    remediation: str
    trace_id: str
    details: dict[str, ErrorDetailValue] = field(default_factory=dict)

    def to_payload(self) -> dict[str, object]:
        """Serialize error envelope into canonical `{error: ...}` mapping."""
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "retryable": self.retryable,
                "remediation": self.remediation,
                "trace_id": self.trace_id,
                "details": dict(self.details),
            }
        }


class SourdoughError(Exception):
    """Base typed domain/operational error carrying HTTP semantics and remediation."""

    default_status: int = 500
    default_retryable: bool = False

    def __init__(
        self,
        code: str,
        message: str,
        *,
        remediation: str = "",
        http_status: int | None = None,
        retryable: bool | None = None,
        details: Mapping[str, ErrorDetailValue] | None = None,
    ) -> None:
        """Construct structured error with actionable remediation context."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.remediation = remediation
        self.http_status = self.default_status if http_status is None else http_status
        self.retryable = self.default_retryable if retryable is None else retryable
        self.details: dict[str, ErrorDetailValue] = dict(details) if details is not None else {}

    def to_envelope(self, *, trace_id: str) -> ErrorEnvelope:
        """Convert into wire `ErrorEnvelope` attached to a request `trace_id`."""
        return ErrorEnvelope(
            code=self.code,
            message=self.message,
            retryable=self.retryable,
            remediation=self.remediation,
            trace_id=trace_id,
            details=dict(self.details),
        )


class BadRequestError(SourdoughError):
    """400 malformed request syntax or invalid parameter."""

    default_status = 400


class AuthenticationError(SourdoughError):
    """401 missing, expired, replayed, or invalid cryptographic signature/device."""

    default_status = 401


class AuthorizationError(SourdoughError):
    """403 insufficient Member role or non-operator host key."""

    default_status = 403


class StepUpRequiredError(AuthorizationError):
    """403 high-privilege owner action missing verifiable user-presence step-up."""

    def __init__(
        self,
        message: str = "Verifiable owner step-up confirmation is required for this mutation.",
        *,
        remediation: str = "Request POST /auth/challenge and submit a fresh WebAuthn UV assertion.",
        details: Mapping[str, ErrorDetailValue] | None = None,
    ) -> None:
        """Create canonical `step_up_required` 403 error."""
        super().__init__(
            "step_up_required",
            message,
            remediation=remediation,
            http_status=403,
            retryable=False,
            details=details,
        )


class NotFoundError(SourdoughError):
    """404 target resource does not exist in active company scope."""

    default_status = 404


class ConflictError(SourdoughError):
    """409 optimistic CAS, pause, state-machine, or ownership conflict."""

    default_status = 409


class PayloadTooLargeError(SourdoughError):
    """413 payload, artifact, bundle, or webhook exceeds configured byte cap."""

    default_status = 413


class ValidationError(SourdoughError):
    """422 semantic domain invariant breach."""

    default_status = 422


class RateLimitError(SourdoughError):
    """429 backpressure or auth rate limit exceeded."""

    default_status = 429
    default_retryable = True


class ServiceUnavailableError(SourdoughError):
    """503 downstream dependency, sandbox runtime, or audit storage unavailable."""

    default_status = 503
    default_retryable = True


class InvariantViolationError(SourdoughError):
    """500 fatal internal invariant violation (never use bare `assert` in src/)."""

    default_status = 500
    default_retryable = False


class CliToolEscapeError(SourdoughError):
    """403 non-retryable security stop when a local CLI adapter attempts a host/built-in tool."""

    default_status = 403
    default_retryable = False

    def __init__(
        self,
        message: str,
        *,
        observed_event: str = "",
        remediation: str = (
            "Inspect audit_log and company findings; disable or upgrade the local CLI binding "
            "or switch to an HTTP API key."
        ),
    ) -> None:
        """Create canonical `cli_tool_escape_blocked` non-retryable security error."""
        super().__init__(
            "cli_tool_escape_blocked",
            message,
            remediation=remediation,
            http_status=403,
            retryable=False,
            details={"usage_unknown": True, "observed_event": observed_event[:200]},
        )
