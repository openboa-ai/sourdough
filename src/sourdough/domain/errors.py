"""Typed domain error hierarchy mapped cleanly to HTTP and MCP error envelopes."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping


class SourdoughError(Exception):
    """Base error carrying machine-readable code, HTTP status, and structured detail."""

    status_code: int = 500

    def __init__(
        self,
        code: str,
        message: str,
        *,
        detail: Mapping[str, object] | None = None,
    ) -> None:
        """Create a structured Sourdough error."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail: Mapping[str, object] = MappingProxyType(dict(detail or {}))

    def to_envelope(self) -> dict[str, object]:
        """Serialize into the canonical `/api/v1` error envelope."""
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "detail": dict(self.detail),
            }
        }


class ValidationError(SourdoughError):
    """Input or boundary validation rejection (HTTP 422)."""

    status_code = 422


class UnauthorizedError(SourdoughError):
    """Authentication or webhook signature verification failure (HTTP 401)."""

    status_code = 401


class ForbiddenError(SourdoughError):
    """Policy, scope, trust-boundary, or containment denial (HTTP 403)."""

    status_code = 403


class NotFoundError(SourdoughError):
    """Requested entity does not exist (HTTP 404)."""

    status_code = 404


class ConflictError(SourdoughError):
    """CAS, idempotency, ownership, or state-transition conflict (HTTP 409)."""

    status_code = 409


class PausedError(ConflictError):
    """Mutation refused because the company is paused (HTTP 409)."""

    def __init__(self, message: str = "Company is currently paused.") -> None:
        """Initialize with canonical `company_paused` error code."""
        super().__init__("company_paused", message)


class BudgetExceededError(SourdoughError):
    """Exact integer spend or financial budget ceiling reached (HTTP 429)."""

    status_code = 429


class RateLimitError(SourdoughError):
    """Commons quota, peer post cap, or trigger frequency ceiling reached (HTTP 429)."""

    status_code = 429


class ExternalGatewayError(SourdoughError):
    """Upstream external connector, SSRF, or MCP gateway failure (HTTP 502)."""

    status_code = 502


class InvariantError(SourdoughError):
    """Internal safety invariant or host runtime prerequisite failure (HTTP 500)."""

    status_code = 500
