"""Typed domain exception hierarchy mapped deterministically to HTTP status codes."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping


class SourdoughError(Exception):
    """Base typed exception carrying stable machine code, message, and HTTP status."""

    http_status: int = 500

    def __init__(
        self,
        code: str,
        message: str,
        *,
        detail: Mapping[str, object] | None = None,
        http_status: int | None = None,
    ) -> None:
        """Initialize domain error with stable machine `code` and optional structured `detail`."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail: dict[str, object] = dict(detail) if detail is not None else {}
        if http_status is not None:
            self.http_status = http_status

    def to_envelope(self) -> dict[str, object]:
        """Serialize error into the canonical `/api/v1` error JSON envelope."""
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "detail": dict(self.detail),
            }
        }


class ValidationError(SourdoughError):
    """Invalid request payload, domain field, or policy configuration (`422`)."""

    http_status = 422


class AuthError(SourdoughError):
    """Missing, invalid, or revoked bearer authentication (`401`)."""

    http_status = 401


class ForbiddenError(SourdoughError):
    """Authenticated caller lacks authority or host/origin check failed (`403`)."""

    http_status = 403


class NotFoundError(SourdoughError):
    """Requested resource does not exist (`404`)."""

    http_status = 404


class ConflictError(SourdoughError):
    """State transition, idempotency, or optimistic concurrency conflict (`409`)."""

    http_status = 409


class PausedError(ConflictError):
    """Company is paused; mutating execution and dispatches fail closed (`409`)."""

    http_status = 409


class PolicyDeniedError(SourdoughError):
    """Deterministic server policy or budget ceiling blocked an action (`403`)."""

    http_status = 403


class InvariantError(SourdoughError):
    """Internal persistence, cryptographic, or containment integrity violation (`500`)."""

    http_status = 500
