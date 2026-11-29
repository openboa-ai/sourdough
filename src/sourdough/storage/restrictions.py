"""Canonical case-insensitive hierarchical evaluator for Core ``restriction_cause`` records.

Unifies restriction matching across Board Control, Hybrid Execution, Connector Proxy,
Runtime Duties, IPC Projections, and Trading Risk so scope hierarchy cannot drift.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

SCOPE_COMPANY_ALL = "company:all"
SCOPE_EXECUTION_ALL = "execution:all"
SCOPE_EXECUTION_PAPER = "execution:paper"
SCOPE_EXECUTION_LIVE = "execution:live"

_COMPANY_WIDE_ALIASES: frozenset[str] = frozenset(
    {"company:all", "company", "global", "all"}
)


@dataclass(frozen=True)
class RestrictionRecord:
    restriction_id: str
    cause_category: str
    scope_ref: str
    restriction_revision: int
    active: bool
    operator_releasable: bool
    reason: str
    recorded_at_ns: int
    cleared_at_ns: int | None = None
    last_command_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "restriction_id": self.restriction_id,
            "cause_category": self.cause_category,
            "scope_ref": self.scope_ref,
            "restriction_revision": self.restriction_revision,
            "active": self.active,
            "operator_releasable": self.operator_releasable,
            "reason": self.reason,
            "recorded_at_ns": self.recorded_at_ns,
            "cleared_at_ns": self.cleared_at_ns,
            "last_command_id": self.last_command_id,
        }


def normalize_scope_ref(scope_ref: str) -> str:
    return scope_ref.strip().lower()


def company_wide_scopes(company_id: str) -> frozenset[str]:
    return _COMPANY_WIDE_ALIASES | {f"company:{company_id.strip().lower()}"}


def _expand_scope(scope_ref: str) -> set[str]:
    norm = normalize_scope_ref(scope_ref)
    if not norm:
        return set()
    expanded = {norm}
    if norm in (SCOPE_EXECUTION_PAPER, SCOPE_EXECUTION_LIVE):
        expanded.add(SCOPE_EXECUTION_ALL)
    elif norm == "execution:external_test":
        expanded.add(SCOPE_EXECUTION_ALL)
    return expanded


def execution_scope_for_environment(environment: str) -> str | None:
    norm = environment.strip().lower()
    if norm in ("company_paper", "paper"):
        return SCOPE_EXECUTION_PAPER
    if norm in ("company_live", "live"):
        return SCOPE_EXECUTION_LIVE
    if norm == "external_test":
        return "execution:external_test"
    return None


def matching_scopes_for_target(
    company_id: str,
    target_scope_ref: str = "",
    *,
    extra_scopes: Iterable[str] = (),
    include_company_wide: bool = True,
) -> frozenset[str]:
    """Expand a target scope ref into every hierarchical ``scope_ref`` that gates it."""
    scopes: set[str] = set()
    if include_company_wide:
        scopes.update(company_wide_scopes(company_id))
    scopes.update(_expand_scope(target_scope_ref))
    for extra in extra_scopes:
        scopes.update(_expand_scope(extra))
    return frozenset(scopes)


def list_restrictions(
    db: sqlite3.Connection,
    company_id: str,
    *,
    active_only: bool = True,
) -> list[RestrictionRecord]:
    """Read restriction_cause rows for ``company_id`` in deterministic order."""
    if active_only:
        rows = db.execute(
            """SELECT restriction_id, cause_category, scope_ref, restriction_revision,
                      active, operator_releasable, reason, recorded_at_ns,
                      cleared_at_ns, last_command_id
               FROM restriction_cause
               WHERE company_id = ? AND active = 1
               ORDER BY restriction_revision DESC, restriction_id ASC""",
            (company_id,),
        ).fetchall()
    else:
        rows = db.execute(
            """SELECT restriction_id, cause_category, scope_ref, restriction_revision,
                      active, operator_releasable, reason, recorded_at_ns,
                      cleared_at_ns, last_command_id
               FROM restriction_cause
               WHERE company_id = ?
               ORDER BY active DESC, recorded_at_ns DESC, restriction_id ASC""",
            (company_id,),
        ).fetchall()
    return [
        RestrictionRecord(
            restriction_id=str(r[0]),
            cause_category=str(r[1]),
            scope_ref=str(r[2]),
            restriction_revision=int(r[3]),
            active=bool(r[4]),
            operator_releasable=bool(r[5]),
            reason=str(r[6]),
            recorded_at_ns=int(r[7]),
            cleared_at_ns=None if r[8] is None else int(r[8]),
            last_command_id=None if r[9] is None else str(r[9]),
        )
        for r in rows
    ]


def count_active_restrictions(db: sqlite3.Connection, company_id: str) -> int:
    row = db.execute(
        """SELECT COUNT(*) FROM restriction_cause
           WHERE company_id = ? AND active = 1""",
        (company_id,),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def find_blocking_restrictions(
    db: sqlite3.Connection,
    company_id: str,
    *,
    target_scope_ref: str = "",
    extra_scopes: Iterable[str] = (),
    include_company_wide: bool = True,
) -> list[RestrictionRecord]:
    """Return active restrictions matching ``target_scope_ref`` and its parent hierarchy."""
    checked = matching_scopes_for_target(
        company_id,
        target_scope_ref,
        extra_scopes=extra_scopes,
        include_company_wide=include_company_wide,
    )
    if not checked:
        return []
    return [
        rec
        for rec in list_restrictions(db, company_id, active_only=True)
        if normalize_scope_ref(rec.scope_ref) in checked
    ]


def find_environment_blocking_restrictions(
    db: sqlite3.Connection,
    company_id: str,
    environment: str,
) -> list[RestrictionRecord]:
    """Return active restrictions gating the given execution environment."""
    env_scope = execution_scope_for_environment(environment)
    if env_scope is None:
        return []
    return find_blocking_restrictions(
        db,
        company_id,
        target_scope_ref=env_scope,
        include_company_wide=True,
    )


def find_connector_blocking_restrictions(
    db: sqlite3.Connection,
    company_id: str,
    *,
    binding_id: str,
    environment: str,
    operation_mode: str,
) -> list[RestrictionRecord]:
    """Return active restrictions blocking a new ``execute`` dispatch on a connector binding.

    Rules (strictly applied only to new ``execute`` dispatches, never ``lookup`` or ``replay``):
    1. An explicit ``connector:{binding_id}`` restriction blocks any new execution on that binding.
    2. For non-internal bindings performing ``write`` or ``effectful`` operations, company-wide
       and matching execution-environment restrictions (including ``execution:all``) also block.
    3. Internal bindings (such as ``llm_inference``) and external ``read`` operations remain
       permitted during ``company:all`` pauses unless explicitly targeted by ``connector:{id}``.
    """
    connector_scope = f"connector:{binding_id.strip().lower()}"
    env_norm = environment.strip().lower()
    mode_norm = operation_mode.strip().lower()
    if env_norm != "internal" and mode_norm in ("write", "effectful"):
        env_scope = execution_scope_for_environment(env_norm) or ""
        return find_blocking_restrictions(
            db,
            company_id,
            target_scope_ref=env_scope,
            extra_scopes=(connector_scope,),
            include_company_wide=True,
        )
    return find_blocking_restrictions(
        db,
        company_id,
        target_scope_ref=connector_scope,
        include_company_wide=False,
    )


__all__ = [
    "RestrictionRecord",
    "SCOPE_COMPANY_ALL",
    "SCOPE_EXECUTION_ALL",
    "SCOPE_EXECUTION_LIVE",
    "SCOPE_EXECUTION_PAPER",
    "company_wide_scopes",
    "count_active_restrictions",
    "execution_scope_for_environment",
    "find_blocking_restrictions",
    "find_connector_blocking_restrictions",
    "find_environment_blocking_restrictions",
    "list_restrictions",
    "matching_scopes_for_target",
    "normalize_scope_ref",
]
