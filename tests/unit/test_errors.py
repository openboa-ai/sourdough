"""Unit tests for canonical 11 error codes and RFC 9457 / action wire serialization."""

from __future__ import annotations

from sourdough.foundation.errors import (
    DomainRefused,
    ErrorCode,
    NotFoundError,
    OutcomeUnknownError,
    PausedError,
    PolicyDeniedError,
    PreconditionFailedError,
    RateLimitedError,
    ShiftFencedError,
    ThrashingDetectedError,
    UnauthorizedError,
    ValidationFailedError,
    VersionConflictError,
)


def test_exactly_eleven_canonical_error_codes() -> None:
    assert len(ErrorCode) == 11


def test_action_error_envelope_and_retryability() -> None:
    err = VersionConflictError(
        "Work item W-12 was updated concurrently.",
        hint="Run 'sd call work.get' first.",
    )
    payload = err.to_action_error_payload(trace_id="4bf92f3577b34da6a3ce929d0e0e4736")
    assert payload == {
        "ok": False,
        "error": {
            "code": "version_conflict",
            "message": "Work item W-12 was updated concurrently.",
            "hint": "Run 'sd call work.get' first.",
            "retry_class": "change_first",
            "retryable": False,
        },
        "meta": {"trace_id": "4bf92f3577b34da6a3ce929d0e0e4736"},
    }
    assert err.status_code == 409
    assert err.retry_class == "change_first"
    assert err.retryable is False


def test_outcome_unknown_is_never_retryable_by_default() -> None:
    err = OutcomeUnknownError("Gateway timed out mid-dispatch.")
    assert err.status_code == 504
    assert err.retryable is False


def test_rfc9457_problem_details_format() -> None:
    err = PolicyDeniedError("Missing ledger.post grant.", hint="Request Finance review.")
    problem = err.to_problem_details(
        instance="/v1/admin/actions/call",
        trace_id="abcd1234",
    )
    assert problem["type"] == "urn:sourdough:error:policy_denied"
    assert problem["status"] == 403
    assert problem["detail"] == "Missing ledger.post grant."
    assert problem["hint"] == "Request Finance review."
    assert problem["instance"] == "/v1/admin/actions/call"
    assert problem["trace_id"] == "abcd1234"


def test_all_typed_subclasses_map_expected_statuses() -> None:
    cases = [
        (UnauthorizedError("u"), 401, ErrorCode.UNAUTHORIZED),
        (ShiftFencedError("f"), 409, ErrorCode.SHIFT_FENCED),
        (PausedError("p"), 503, ErrorCode.PAUSED),
        (PolicyDeniedError("d"), 403, ErrorCode.POLICY_DENIED),
        (ThrashingDetectedError("t"), 429, ErrorCode.THRASHING_DETECTED),
        (ValidationFailedError("v"), 422, ErrorCode.VALIDATION_ERROR),
        (NotFoundError("n"), 404, ErrorCode.NOT_FOUND),
        (PreconditionFailedError("pr"), 409, ErrorCode.PRECONDITION_FAILED),
        (RateLimitedError("r"), 429, ErrorCode.RATE_LIMITED),
        (DomainRefused("dr"), 409, ErrorCode.PRECONDITION_FAILED),
    ]
    for err, expected_status, expected_code in cases:
        assert err.status_code == expected_status
        assert err.code is expected_code
