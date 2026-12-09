"""Canonical Sourdough domain exception hierarchy, 11 error codes, and RFC 9457 serialization."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any, Literal, Self, TypedDict, Unpack

RetryClass = Literal["same_call", "change_first", "never", "unknown_outcome"]

VALID_RETRY_CLASSES: frozenset[str] = frozenset(
    {"same_call", "change_first", "never", "unknown_outcome"}
)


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

_DEFAULT_RETRY_CLASS: dict[ErrorCode, RetryClass] = {
    ErrorCode.UNAUTHORIZED: "never",
    ErrorCode.SHIFT_FENCED: "never",
    ErrorCode.PAUSED: "never",
    ErrorCode.POLICY_DENIED: "never",
    ErrorCode.THRASHING_DETECTED: "change_first",
    ErrorCode.VALIDATION_ERROR: "change_first",
    ErrorCode.NOT_FOUND: "never",
    ErrorCode.VERSION_CONFLICT: "change_first",
    ErrorCode.PRECONDITION_FAILED: "change_first",
    ErrorCode.OUTCOME_UNKNOWN: "unknown_outcome",
    ErrorCode.RATE_LIMITED: "same_call",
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


class ErrorOptions(TypedDict, total=False):
    """Optional structured error metadata accepted by SourdoughError and its subclasses."""

    hint: str
    retryable: bool | None
    retry_class: RetryClass | None
    status_code: int | None
    details: Mapping[str, Any] | None
    recovery: Sequence[Mapping[str, Any]]
    provenance: Mapping[str, Any] | None


def default_retry_class_for(code: ErrorCode) -> RetryClass:
    """Return the canonical 4-way retry_class for an ErrorCode."""
    return _DEFAULT_RETRY_CLASS[code]


def _resolve_retry_class(
    code: ErrorCode,
    *,
    retry_class: RetryClass | None,
    retryable: bool | None,
) -> RetryClass:
    if retry_class is not None:
        if retry_class not in VALID_RETRY_CLASSES:
            raise ValueError(f"Invalid retry_class '{retry_class}'.")
        return retry_class
    default_rc = _DEFAULT_RETRY_CLASS[code]
    if retryable is True:
        return "same_call"
    if retryable is False:
        return "never" if default_rc == "same_call" else default_rc
    return default_rc


class SourdoughError(Exception):
    """Typed domain/boundary error carrying structured self-correcting metadata."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        **opts: Unpack[ErrorOptions],
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint: str = opts.get("hint") or ""
        self.retry_class: RetryClass = _resolve_retry_class(
            code,
            retry_class=opts.get("retry_class"),
            retryable=opts.get("retryable"),
        )
        self.retryable: bool = self.retry_class == "same_call"
        raw_status = opts.get("status_code")
        self.status_code: int = _HTTP_STATUS[code] if raw_status is None else raw_status
        raw_details = opts.get("details")
        self.details: dict[str, Any] | None = dict(raw_details) if raw_details is not None else None
        raw_recovery = opts.get("recovery")
        self.recovery: tuple[dict[str, Any], ...] = (
            tuple(dict(item) for item in raw_recovery) if raw_recovery else ()
        )
        raw_prov = opts.get("provenance")
        self.provenance: dict[str, Any] | None = dict(raw_prov) if raw_prov is not None else None

    def with_provenance(self, provenance: Mapping[str, Any]) -> Self:
        """Attach provenance metadata in place (if not already stamped) and return self."""
        if self.provenance is None:
            self.provenance = dict(provenance)
        return self

    def to_action_error_payload(self, *, trace_id: str = "") -> dict[str, Any]:
        """Serialize into the :8000 /v1/actions/call self-correcting error envelope."""
        error_obj: dict[str, Any] = {
            "code": self.code.value,
            "message": self.message,
            "hint": self.hint,
            "retry_class": self.retry_class,
            "retryable": self.retryable,
        }
        if self.recovery:
            error_obj["recovery"] = [dict(step) for step in self.recovery]
        if self.details is not None:
            error_obj["details"] = dict(self.details)
        meta: dict[str, Any] = {"trace_id": trace_id}
        if self.provenance is not None:
            meta["provenance"] = dict(self.provenance)
        return {
            "ok": False,
            "error": error_obj,
            "meta": meta,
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
            "retry_class": self.retry_class,
            "retryable": self.retryable,
            "trace_id": trace_id,
        }
        if self.hint:
            payload["hint"] = self.hint
        if self.recovery:
            payload["recovery"] = [dict(step) for step in self.recovery]
        if self.details is not None:
            payload["details"] = dict(self.details)
        if self.provenance is not None:
            payload["provenance"] = dict(self.provenance)
        if instance:
            payload["instance"] = instance
        return payload


class DomainRefused(SourdoughError):  # noqa: N818  # stable public domain refusal exception name
    """Fail-closed domain or infrastructure refusal (default precondition_failed)."""

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.PRECONDITION_FAILED,
        **opts: Unpack[ErrorOptions],
    ) -> None:
        super().__init__(code, message, **opts)


class UnauthorizedError(SourdoughError):
    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        super().__init__(ErrorCode.UNAUTHORIZED, message, **opts)


class ShiftFencedError(SourdoughError):
    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        super().__init__(ErrorCode.SHIFT_FENCED, message, **opts)


class PausedError(SourdoughError):
    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        super().__init__(ErrorCode.PAUSED, message, **opts)


class PolicyDeniedError(SourdoughError):
    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        super().__init__(ErrorCode.POLICY_DENIED, message, **opts)


class ThrashingDetectedError(SourdoughError):
    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        super().__init__(ErrorCode.THRASHING_DETECTED, message, **opts)


class ValidationFailedError(SourdoughError):
    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        super().__init__(ErrorCode.VALIDATION_ERROR, message, **opts)


class NotFoundError(SourdoughError):
    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        super().__init__(ErrorCode.NOT_FOUND, message, **opts)


class VersionConflictError(SourdoughError):
    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        super().__init__(ErrorCode.VERSION_CONFLICT, message, **opts)


class PreconditionFailedError(SourdoughError):
    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        super().__init__(ErrorCode.PRECONDITION_FAILED, message, **opts)


class SchemaDriftError(PreconditionFailedError):
    """Raised when an external connector tool schema deviates from its pinned digest."""


class OutcomeUnknownError(SourdoughError):
    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        super().__init__(ErrorCode.OUTCOME_UNKNOWN, message, **opts)


class ExternalTransportError(OutcomeUnknownError):
    """Normalized outbound HTTP/transport failure whose remote side effect is ambiguous."""


class StorageError(SourdoughError):
    """Transient or operational StateStore failure translated at the storage boundary."""

    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        opts.setdefault("retry_class", "same_call")
        opts.setdefault("status_code", 503)
        super().__init__(ErrorCode.OUTCOME_UNKNOWN, message, **opts)


class CircuitBreakerOpenError(SourdoughError):
    """Fail-fast local rejection when a connector circuit breaker is open (no bytes sent)."""

    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        opts.setdefault(
            "hint", "Wait for the connector circuit breaker recovery window before retrying."
        )
        if "retry_class" not in opts and "retryable" not in opts:
            opts["retry_class"] = "same_call"
        opts.setdefault("status_code", 503)
        super().__init__(ErrorCode.PRECONDITION_FAILED, message, **opts)


class RateLimitedError(SourdoughError):
    def __init__(self, message: str, **opts: Unpack[ErrorOptions]) -> None:
        super().__init__(ErrorCode.RATE_LIMITED, message, **opts)


def teaching_refusal(
    field: str,
    rule: str,
    expected: str,
    **opts: Unpack[ErrorOptions],
) -> ValidationFailedError:
    """Build a concise 1-sentence Teaching Refusal without ever echoing raw caller values."""
    clean_field = field.strip() or "input"
    clean_rule = rule.strip().rstrip(".") or "validation constraint"
    clean_expected = expected.strip().rstrip(".") or "a valid value"
    message = f"Field '{clean_field}' violates {clean_rule}; expected {clean_expected}."
    hint = opts.get("hint") or f"Fix '{clean_field}' to match {clean_expected} and retry."
    merged_opts: ErrorOptions = {**opts, "hint": hint}
    return ValidationFailedError(message, **merged_opts)
