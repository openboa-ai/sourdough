"""Canonical Sourdough domain exception hierarchy, 11 error codes, and RFC 9457 serialization."""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    """Eleven canonical self-correcting error codes shared across :8000 and :8080."""

    UNAUTHORIZED = "unauthorized"
    SHIFT_FENCED = "shift_fenced"
    PAUSED = "paused"
    POLICY_DENIED = "policy_denied"
    THRASHING_DETECTED = "thrashing_detected"
    VALIDATION_ERROR = "validation_error"
    NOT_FOUND = "not_found"
    VERSION_CONFLICT = "version_conflict"
    PRECONDITION_FAILED = "precondition_failed"
    OUTCOME_UNKNOWN = "outcome_unknown"
    RATE_LIMITED = "rate_limited"


_HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.SHIFT_FENCED: 409,
    ErrorCode.PAUSED: 503,
    ErrorCode.POLICY_DENIED: 403,
    ErrorCode.THRASHING_DETECTED: 429,
    ErrorCode.VALIDATION_ERROR: 422,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.VERSION_CONFLICT: 409,
    ErrorCode.PRECONDITION_FAILED: 409,
    ErrorCode.OUTCOME_UNKNOWN: 504,
    ErrorCode.RATE_LIMITED: 429,
}

_DEFAULT_RETRYABLE: dict[ErrorCode, bool] = {
    ErrorCode.UNAUTHORIZED: False,
    ErrorCode.SHIFT_FENCED: False,
    ErrorCode.PAUSED: False,
    ErrorCode.POLICY_DENIED: False,
    ErrorCode.THRASHING_DETECTED: False,
    ErrorCode.VALIDATION_ERROR: False,
    ErrorCode.NOT_FOUND: False,
    ErrorCode.VERSION_CONFLICT: True,
    ErrorCode.PRECONDITION_FAILED: False,
    ErrorCode.OUTCOME_UNKNOWN: False,
    ErrorCode.RATE_LIMITED: True,
}

_TITLES: dict[ErrorCode, str] = {
    ErrorCode.UNAUTHORIZED: "Unauthorized",
    ErrorCode.SHIFT_FENCED: "Shift Fenced",
    ErrorCode.PAUSED: "Operational Pause Active",
    ErrorCode.POLICY_DENIED: "Policy Denied",
    ErrorCode.THRASHING_DETECTED: "Repeated Action Blocked",
    ErrorCode.VALIDATION_ERROR: "Validation Error",
    ErrorCode.NOT_FOUND: "Not Found",
    ErrorCode.VERSION_CONFLICT: "Version Conflict",
    ErrorCode.PRECONDITION_FAILED: "Precondition Failed",
    ErrorCode.OUTCOME_UNKNOWN: "External Outcome Unknown",
    ErrorCode.RATE_LIMITED: "Rate Limited",
}


class SourdoughError(Exception):
    """Typed domain/boundary error carrying structured self-correcting metadata."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        hint: str = "",
        retryable: bool | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.retryable = _DEFAULT_RETRYABLE[code] if retryable is None else retryable
        self.status_code = _HTTP_STATUS[code] if status_code is None else status_code

    def to_action_error_payload(self, *, trace_id: str = "") -> dict[str, Any]:
        """Serialize into the :8000 /v1/actions/call self-correcting error envelope."""
        return {
            "ok": False,
            "error": {
                "code": self.code.value,
                "message": self.message,
                "hint": self.hint,
                "retryable": self.retryable,
            },
            "meta": {"trace_id": trace_id},
        }

    def to_problem_details(
        self,
        *,
        instance: str = "",
        trace_id: str = "",
    ) -> dict[str, Any]:
        """Serialize into an RFC 9457 application/problem+json payload for :8080."""
        payload: dict[str, Any] = {
            "type": f"urn:sourdough:error:{self.code.value}",
            "title": _TITLES[self.code],
            "status": self.status_code,
            "detail": self.message,
            "code": self.code.value,
            "retryable": self.retryable,
            "trace_id": trace_id,
        }
        if self.hint:
            payload["hint"] = self.hint
        if instance:
            payload["instance"] = instance
        return payload


class DomainRefused(SourdoughError):
    """Fail-closed domain or infrastructure refusal (default precondition_failed)."""

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.PRECONDITION_FAILED,
        hint: str = "",
    ) -> None:
        super().__init__(code, message, hint=hint)


class UnauthorizedError(SourdoughError):
    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(ErrorCode.UNAUTHORIZED, message, hint=hint)


class ShiftFencedError(SourdoughError):
    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(ErrorCode.SHIFT_FENCED, message, hint=hint)


class PausedError(SourdoughError):
    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(ErrorCode.PAUSED, message, hint=hint)


class PolicyDeniedError(SourdoughError):
    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(ErrorCode.POLICY_DENIED, message, hint=hint)


class ThrashingDetectedError(SourdoughError):
    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(ErrorCode.THRASHING_DETECTED, message, hint=hint)


class ValidationFailedError(SourdoughError):
    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(ErrorCode.VALIDATION_ERROR, message, hint=hint)


class NotFoundError(SourdoughError):
    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(ErrorCode.NOT_FOUND, message, hint=hint)


class VersionConflictError(SourdoughError):
    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(ErrorCode.VERSION_CONFLICT, message, hint=hint, retryable=True)


class PreconditionFailedError(SourdoughError):
    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(ErrorCode.PRECONDITION_FAILED, message, hint=hint)


class SchemaDriftError(PreconditionFailedError):
    """Raised when an external connector tool schema deviates from its pinned digest."""


class OutcomeUnknownError(SourdoughError):
    def __init__(
        self,
        message: str,
        *,
        hint: str = "",
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(
            ErrorCode.OUTCOME_UNKNOWN,
            message,
            hint=hint,
            retryable=retryable,
            status_code=status_code,
        )


class ExternalTransportError(OutcomeUnknownError):
    """Normalized outbound HTTP/transport failure whose remote side effect is ambiguous."""


class CircuitBreakerOpenError(SourdoughError):
    """Fail-fast local rejection when a connector circuit breaker is open (no bytes sent)."""

    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(
            ErrorCode.PRECONDITION_FAILED,
            message,
            hint=hint or "Wait for the connector circuit breaker recovery window before retrying.",
            retryable=True,
            status_code=503,
        )


class RateLimitedError(SourdoughError):
    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(ErrorCode.RATE_LIMITED, message, hint=hint, retryable=True)
