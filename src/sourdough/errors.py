"""Unified L0 exception taxonomy for Sourdough.

All Sourdough exceptions inherit from ``SourdoughError`` and classify cleanly into:
- ``FatalSystemError``: integrity, storage, lease, fencing, or runtime invariants violated;
  aborts the active shift or runtime turn immediately.
- ``TransientTransportError``: interrupted transport or indeterminate external reply;
  aborts the active tool turn so the outer runtime can retry with backoff or reconcile.
- ``DomainRefused``: recoverable domain, authorization, conflict, or limit refusal.
"""

from __future__ import annotations


class SourdoughError(Exception):
    """Root base class for all domain, storage, runtime, and transport errors."""


class FatalSystemError(SourdoughError):
    """Integrity, storage, lease, fencing, or runtime failure that aborts the active turn."""


class TransientTransportError(SourdoughError):
    """Retryable transport interruption or indeterminate external action reply."""


class DomainRefused(SourdoughError):
    """Recoverable domain, validation, authorization, conflict, or policy refusal."""


class AuthorizationRefused(DomainRefused):
    """Caller lacks required authority, role, or standing grant."""


class ConflictRefused(DomainRefused):
    """Idempotency, precondition, revision, or state conflict."""


class LimitExceededRefused(DomainRefused):
    """Rate, turn, budget, or resource capacity ceiling exceeded."""


class CommandInProgressError(ConflictRefused):
    """A two-phase command receipt is still in the 'accepted' state and awaiting settlement."""


class DutyRefused(DomainRefused):
    """No eligible duty, private Desk precondition, or required authority exists."""


__all__ = [
    "AuthorizationRefused",
    "CommandInProgressError",
    "ConflictRefused",
    "DomainRefused",
    "DutyRefused",
    "FatalSystemError",
    "LimitExceededRefused",
    "SourdoughError",
    "TransientTransportError",
]
