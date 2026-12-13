"""L3 session-bound operating budget reservations, settlement, and contention wakeups."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, StrictInt
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.clock import Clock, format_utc, utc_date_str
from sourdough.foundation.errors import ValidationError
from sourdough.foundation.ids import new_id
from sourdough.security.budget import (
    BudgetReservationOutcome,
    reserve_operating_windows,
    settle_operating_windows,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from sourdough.foundation.ids import EntityKind
    from sourdough.foundation.types import AgentPolicy, CompanyPolicy
    from sourdough.platform.db.runtime import SqlWriteHandle

CONTENTION_DEFERRAL_WAIT_SPEC_JSON = '{"deferral_kind":"contention_backoff"}'


class _SessionLimitsCodec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    max_cost_micros: StrictInt | None = Field(default=None, ge=0)


def _read_session_spend_caps(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    task_id: str,
    default_session_cost_cap: int,
) -> tuple[int, int, int, int]:
    """Read L3 task-tree and session spend/cap totals inside the reservation transaction."""
    task_row = tx.fetchone(
        "SELECT COALESCE(SUM(cost_micros), 0) AS s, "
        "COALESCE(SUM(active_reservation_micros), 0) AS r "
        "FROM sessions WHERE task_id = ?;",
        (task_id,),
    )
    task_spent = int(task_row["s"] or 0) if task_row is not None else 0
    task_res = int(task_row["r"] or 0) if task_row is not None else 0

    ses_row = tx.fetchone(
        "SELECT cost_micros, limits_json FROM sessions WHERE session_id = ?;",
        (session_id,),
    )
    ses_spent = int(ses_row["cost_micros"] or 0) if ses_row is not None else 0
    ses_cap = default_session_cost_cap
    if ses_row is not None and ses_row["limits_json"] is not None:
        try:
            limits = _SessionLimitsCodec.model_validate_json(str(ses_row["limits_json"]))
        except PydanticValidationError as exc:
            raise ValidationError(
                "invalid_session_limits",
                f"Session '{session_id}' carries invalid limits_json.",
            ) from exc
        if limits.max_cost_micros is not None:
            ses_cap = min(ses_cap, limits.max_cost_micros)
    return task_spent, task_res, ses_spent, ses_cap


def conservatively_settle_session_reservation(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    agent_id: str,
    trace_id: str,
    clock: Clock,
    reason: str = "spend.crash_conservative_settle",
    id_generator: Callable[[EntityKind], str] = new_id,
) -> int:
    """Conservatively settle any lingering `active_reservation_micros` on a session idempotently."""
    row = tx.fetchone(
        "SELECT active_reservation_micros, active_reservation_call_id, "
        "active_reservation_window_date FROM sessions WHERE session_id = ?;",
        (session_id,),
    )
    if row is None:
        return 0
    reserved = int(row["active_reservation_micros"] or 0)
    call_id = str(row["active_reservation_call_id"]) if row["active_reservation_call_id"] else None
    window_date = (
        str(row["active_reservation_window_date"])
        if row["active_reservation_window_date"]
        else utc_date_str(clock.now_utc())
    )
    if reserved <= 0 or call_id is None:
        return 0
    settled = settle_operating_spend(
        tx,
        session_id=session_id,
        agent_id=agent_id,
        call_id=call_id,
        exact_cost_micros=reserved,
        window_date=window_date,
        trace_id=trace_id,
        clock=clock,
        event_name=reason,
        id_generator=id_generator,
    )
    return reserved if settled else 0


def reserve_operating_budget(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    task_id: str,
    agent_id: str,
    call_id: str,
    call_max_micros: int,
    min_viable_micros: int,
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    default_session_cost_cap: int,
    trace_id: str,
    clock: Clock,
    fit_call_micros: Callable[[int], int | None] | None = None,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> BudgetReservationOutcome:
    """Atomically reserve operating spend across L2 `budget_windows` and L3 `sessions`."""
    conservatively_settle_session_reservation(
        tx,
        session_id=session_id,
        agent_id=agent_id,
        trace_id=trace_id,
        clock=clock,
        id_generator=id_generator,
    )
    task_spent, task_res, ses_spent, ses_cap = _read_session_spend_caps(
        tx,
        session_id=session_id,
        task_id=task_id,
        default_session_cost_cap=default_session_cost_cap,
    )
    outcome = reserve_operating_windows(
        tx,
        agent_id=agent_id,
        call_id=call_id,
        call_max_micros=call_max_micros,
        min_viable_micros=min_viable_micros,
        company_policy=company_policy,
        agent_policy=agent_policy,
        task_spent_micros=task_spent,
        task_reserved_micros=task_res,
        session_spent_micros=ses_spent,
        session_cap_micros=ses_cap,
        clock=clock,
        fit_call_micros=fit_call_micros,
    )
    if outcome.kind != "reserved":
        return outcome

    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE sessions SET active_reservation_micros = ?, active_reservation_call_id = ?, "
        "active_reservation_window_date = ?, updated_at = ? WHERE session_id = ?;",
        (outcome.reserved_micros, call_id, outcome.window_date, now_iso, session_id),
    )
    return outcome


def settle_operating_spend(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    agent_id: str,
    call_id: str,
    exact_cost_micros: int,
    window_date: str,
    trace_id: str,
    clock: Clock,
    event_name: str = "spend.operating.settled",
    id_generator: Callable[[EntityKind], str] = new_id,
) -> bool:
    """Call-bound, lease-independent, idempotent spend settlement releasing session reservations."""
    ses_row = tx.fetchone(
        "SELECT active_reservation_micros, active_reservation_call_id, "
        "active_reservation_window_date FROM sessions WHERE session_id = ?;",
        (session_id,),
    )
    released = 0
    anchor_day = window_date
    matches_active_call = ses_row is not None and ses_row["active_reservation_call_id"] == call_id
    if matches_active_call and ses_row is not None:
        released = int(ses_row["active_reservation_micros"] or 0)
        if ses_row["active_reservation_window_date"]:
            anchor_day = str(ses_row["active_reservation_window_date"])

    settled = settle_operating_windows(
        tx,
        session_id=session_id,
        agent_id=agent_id,
        call_id=call_id,
        exact_cost_micros=exact_cost_micros,
        released_micros=released,
        anchor_day=anchor_day,
        trace_id=trace_id,
        clock=clock,
        event_name=event_name,
        id_generator=id_generator,
    )
    if not settled:
        return False

    now_iso = format_utc(clock.now_utc())
    if matches_active_call:
        tx.execute(
            "UPDATE sessions SET active_reservation_micros = 0, "
            "active_reservation_call_id = NULL, active_reservation_window_date = NULL "
            "WHERE session_id = ? AND active_reservation_call_id = ?;",
            (session_id, call_id),
        )
    tx.execute(
        "UPDATE sessions SET cost_micros = cost_micros + ?, updated_at = ? WHERE session_id = ?;",
        (exact_cost_micros, now_iso, session_id),
    )

    # Wake ONLY sessions explicitly parked for reservation contention (never midnight/P3 deferrals)!
    if released > 0:
        tx.execute(
            "UPDATE sessions SET not_before_at = NULL, wait_spec_json = NULL, updated_at = ? "
            "WHERE status = 'queued' AND not_before_at IS NOT NULL "
            "AND json_extract(wait_spec_json, '$.deferral_kind') = 'contention_backoff';",
            (now_iso,),
        )
    return True


def sweep_expired_and_terminal_reservations(
    tx: SqlWriteHandle,
    *,
    trace_id: str,
    clock: Clock,
    batch_size: int = 500,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> int:
    """Pause-exempt sweeper settling lingering reservations in bounded keyset pages."""
    now_iso = format_utc(clock.now_utc())
    settled = 0
    cursor_session_id = ""
    while True:
        page = tx.fetch_bounded(
            "SELECT session_id, agent_id FROM sessions "
            "WHERE session_id > ? AND active_reservation_micros > 0 AND ("
            "status IN ('completed', 'failed', 'cancelled', 'queued') "
            "OR (lease_expires_at IS NOT NULL AND lease_expires_at <= ?)"
            ") ORDER BY session_id ASC;",
            (cursor_session_id, now_iso),
            max_rows=batch_size,
        )
        if not page.items:
            break
        for row in page.items:
            sid = str(row["session_id"])
            cursor_session_id = sid
            amt = conservatively_settle_session_reservation(
                tx,
                session_id=sid,
                agent_id=str(row["agent_id"]),
                trace_id=trace_id,
                clock=clock,
                id_generator=id_generator,
            )
            if amt > 0:
                settled += 1
        if not page.has_more:
            break
    return settled
