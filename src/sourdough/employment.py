"""Core employment, turn-capacity, and execution-claim primitives (L2).

Extracted from ``duty_run.py`` so ``runtime/kernel/*`` and ``legacy_duty.py`` depend strictly
downward without circular imports.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from .errors import DomainRefused
from .storage.company_identity import read_company_identity
from .storage.db import scoped_reader

ASSESSMENT_REVIEW = "assessment_review"
STAFFING_REVIEW = "staffing_review"


class DutyRefused(DomainRefused):
    """No eligible duty or required authority exists."""


@runtime_checkable
class ExecutionClaim(Protocol):
    """Common structural claim contract shared by WorkRunClaim and legacy DutyClaim."""

    @property
    def company_id(self) -> str: ...

    @property
    def founder_id(self) -> str: ...

    @property
    def duty_id(self) -> str: ...

    @property
    def run_id(self) -> str: ...

    @property
    def grant_id(self) -> str: ...

    @property
    def agent_id(self) -> str: ...

    @property
    def work_item_id(self) -> str: ...


@dataclass(frozen=True)
class WorkRunClaim:
    """Fenced execution claim for a Work Kernel run.

    Retains ``founder_id`` (semantic ``agent_id``) and ``duty_id`` (semantic
    ``work_item_id``) field names for structural compatibility with ``ExecutionClaim``.
    """

    company_id: str
    founder_id: str
    duty_id: str
    run_id: str
    fencing_token: int
    grant_id: str
    grant_scope: str
    purpose: str
    _clock: int | Callable[[], int] | None = field(
        default=None, repr=False, compare=False
    )

    @property
    def agent_id(self) -> str:
        return self.founder_id

    @property
    def work_item_id(self) -> str:
        return self.duty_id

    def current_now_ns(self) -> int | None:
        if self._clock is None:
            return None
        return self._clock() if callable(self._clock) else self._clock


@dataclass(frozen=True)
class RunAuthority:
    purpose: str
    issued_scope: str
    current_scope: str
    duty_state: str
    is_current: bool

    def require_current(self, purpose: str) -> None:
        if (
            not self.is_current
            or self.purpose != purpose
            or self.issued_scope != self.current_scope
        ):
            raise DutyRefused("Duty claim or grant is no longer current")


def employment_cutoff(connection: sqlite3.Connection, agent_id: str) -> int | None:
    row = connection.execute(
        "SELECT cutoff FROM agent_archive WHERE agent_id=?", (agent_id,)
    ).fetchone()
    return row[0] if row else None


def has_turn_capacity(connection: sqlite3.Connection, agent_id: str) -> bool:
    if employment_cutoff(connection, agent_id) is not None:
        return False
    row = connection.execute(
        """SELECT h.allocated_turns > (
               SELECT count(*) FROM (
                   SELECT spent.run_id
                   FROM duty owned
                   JOIN duty_run spent ON spent.duty_id = owned.id
                   WHERE owned.agent_id = h.agent_id
                   UNION
                   SELECT wr.run_id
                   FROM work_runs wr
                   WHERE wr.agent_id = h.agent_id
               )
           ) FROM hire_receipt h WHERE h.agent_id=?""",
        (agent_id,),
    ).fetchone()
    return row != (0,)


def has_active_work_run(connection: sqlite3.Connection, agent_id: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM work_runs WHERE agent_id = ? AND status = 'running' LIMIT 1",
            (agent_id,),
        ).fetchone()
        is not None
    )


def count_company_runs_in_tx(connection: sqlite3.Connection, company_id: str) -> int:
    if read_company_identity(connection) != company_id:
        raise DutyRefused("Company identity mismatch")
    return int(
        connection.execute(
            """SELECT count(*) FROM (
                   SELECT r.run_id
                   FROM duty_run r
                   JOIN duty d ON d.id = r.duty_id
                   JOIN agent a ON a.id = d.agent_id
                   WHERE a.company_id = ?
                   UNION
                   SELECT wr.run_id
                   FROM work_runs wr
                   WHERE wr.company_id = ?
               )""",
            (company_id, company_id),
        ).fetchone()[0]
    )


def count_company_runs(store: Path, company_id: str) -> int:
    with scoped_reader(store) as connection:
        return count_company_runs_in_tx(connection, company_id)


__all__ = [
    "ASSESSMENT_REVIEW",
    "DutyRefused",
    "ExecutionClaim",
    "RunAuthority",
    "STAFFING_REVIEW",
    "WorkRunClaim",
    "count_company_runs",
    "count_company_runs_in_tx",
    "employment_cutoff",
    "has_active_work_run",
    "has_turn_capacity",
]
