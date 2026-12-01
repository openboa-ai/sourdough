"""Core exception hierarchy shared across foundation, agent, company, and external zones."""

from __future__ import annotations


class SourdoughError(Exception):
    """Base exception for all Sourdough runtime and domain errors."""


class DomainRefused(SourdoughError):
    """A request violated domain, schema, or contract invariants."""


class AuthorizationRefused(DomainRefused):
    """A caller lacked required RBAC authority or hit a pause/policy boundary."""


class ConflictRefused(DomainRefused):
    """An idempotency key or compare-and-swap revision conflicted with durable state."""


class RunFenced(AuthorizationRefused):
    """An execution run presented a stale or expired fencing token."""


class LeaseLost(SourdoughError):
    """The exclusive single-writer company store lock was lost or unavailable."""


class TransientTransportError(SourdoughError):
    """A transient network, CLI, or provider transport failure occurred."""


class FatalSystemError(SourdoughError):
    """An unrecoverable system or integrity error requiring immediate abort."""


__all__ = [
    "AuthorizationRefused",
    "ConflictRefused",
    "DomainRefused",
    "FatalSystemError",
    "LeaseLost",
    "RunFenced",
    "SourdoughError",
    "TransientTransportError",
]
