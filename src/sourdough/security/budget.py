"""L2 exact 64-bit integer `budget_windows` reservation, settlement, and contention/exhaustion."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.clock import (
    Clock,
    format_utc,
    next_utc_midnight,
    next_utc_month_start,
    utc_date_str,
    utc_month_start_str,
)
from sourdough.foundation.errors import ValidationError
from sourdough.foundation.ids import new_id
from sourdough.security.audit import append_audit_event
from sourdough.security.idempotency import insert_idempotency_key_once

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from sourdough.foundation.ids import EntityKind
    from sourdough.foundation.types import AgentPolicy, CompanyPolicy
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

type ReservationOutcomeKind = Literal[
    "reserved",
    "contention_backoff",
    "company_daily_exhausted",
    "company_monthly_exhausted",
    "agent_daily_exhausted",
    "task_cap_exhausted",
    "session_cap_exhausted",
]

_CONTENTION_BACKOFF_SECONDS = 5
_SPEND_IDEMPOTENCY_TTL_SECONDS = 86_400 * 2
CONTENTION_DEFERRAL_WAIT_SPEC_JSON = '{"deferral_kind":"contention_backoff"}'


class _SessionLimitsCodec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    max_cost_micros: StrictInt | None = Field(default=None, ge=0)


@dataclass(frozen=True, slots=True)
class BudgetReservationOutcome:
    """Result of atomic pre-dispatch operating spend reservation."""

    kind: ReservationOutcomeKind
    reserved_micros: int = 0
    call_id: str | None = None
    window_date: str | None = None
    remaining_micros: int = 0
    defer_until_utc: str | None = None


@dataclass(frozen=True, slots=True)
class BudgetWindowRow:
    """Exact integer spend & reservation window snapshot."""

    period_kind: str
    window_date: str
    scope_kind: str
    scope_ref: str
    spent_micros: int
    reserved_micros: int


def _upsert_window(
    tx: SqlWriteHandle,
    *,
    period_kind: str,
    window_date: str,
    scope_kind: str,
    scope_ref: str,
    now_iso: str,
) -> BudgetWindowRow:
    tx.execute(
        "INSERT OR IGNORE INTO budget_windows ("
        "period_kind, window_date, scope_kind, scope_ref, spent_micros, reserved_micros, updated_at"
        ") VALUES (?, ?, ?, ?, 0, 0, ?);",
        (period_kind, window_date, scope_kind, scope_ref, now_iso),
    )
    row = tx.fetchone(
        "SELECT * FROM budget_windows "
        "WHERE period_kind = ? AND window_date = ? AND scope_kind = ? AND scope_ref = ?;",
        (period_kind, window_date, scope_kind, scope_ref),
    )
    if row is None:
        return BudgetWindowRow(period_kind, window_date, scope_kind, scope_ref, 0, 0)
    return BudgetWindowRow(
        period_kind=str(row["period_kind"]),
        window_date=str(row["window_date"]),
        scope_kind=str(row["scope_kind"]),
        scope_ref=str(row["scope_ref"]),
        spent_micros=int(row["spent_micros"] or 0),
        reserved_micros=int(row["reserved_micros"] or 0),
    )


def get_budget_window(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    period_kind: str,
    window_date: str,
    scope_kind: str,
    scope_ref: str,
) -> BudgetWindowRow:
    """Read a `budget_windows` row, returning zeros if absent."""
    row = handle.fetchone(
        "SELECT * FROM budget_windows "
        "WHERE period_kind = ? AND window_date = ? AND scope_kind = ? AND scope_ref = ?;",
        (period_kind, window_date, scope_kind, scope_ref),
    )
    if row is None:
        return BudgetWindowRow(period_kind, window_date, scope_kind, scope_ref, 0, 0)
    return BudgetWindowRow(
        period_kind=str(row["period_kind"]),
        window_date=str(row["window_date"]),
        scope_kind=str(row["scope_kind"]),
        scope_ref=str(row["scope_ref"]),
        spent_micros=int(row["spent_micros"] or 0),
        reserved_micros=int(row["reserved_micros"] or 0),
    )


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
    """Atomically reserve worst-case operating spend or classify contention vs. true exhaustion."""
    # First conservatively settle any lingering prior reservation on this session slot!
    conservatively_settle_session_reservation(
        tx,
        session_id=session_id,
        agent_id=agent_id,
        trace_id=trace_id,
        clock=clock,
        id_generator=id_generator,
    )

    now = clock.now_utc()
    now_iso = format_utc(now)
    day_str = utc_date_str(now)
    month_str = utc_month_start_str(now)

    comp_daily = _upsert_window(
        tx,
        period_kind="daily",
        window_date=day_str,
        scope_kind="operating",
        scope_ref="",
        now_iso=now_iso,
    )
    comp_monthly = _upsert_window(
        tx,
        period_kind="monthly",
        window_date=month_str,
        scope_kind="operating",
        scope_ref="",
        now_iso=now_iso,
    )
    agent_daily = _upsert_window(
        tx,
        period_kind="daily",
        window_date=day_str,
        scope_kind="operating",
        scope_ref=agent_id,
        now_iso=now_iso,
    )

    # Evaluate every ceiling in strict priority order.
    caps = _collect_operating_caps(
        tx,
        session_id=session_id,
        task_id=task_id,
        comp_daily=comp_daily,
        comp_monthly=comp_monthly,
        agent_daily=agent_daily,
        company_policy=company_policy,
        agent_policy=agent_policy,
        default_session_cost_cap=default_session_cost_cap,
    )
    tightest = min(caps, key=lambda c: c.available)
    min_req = max(1, min_viable_micros)
    full_req = max(min_req, call_max_micros)
    if tightest.available >= full_req:
        chosen = full_req
    else:
        if fit_call_micros is None or tightest.available < min_req:
            return _classify_shortfall(
                caps,
                required_micros=full_req if fit_call_micros is None else min_req,
                now=now,
            )
        fitted = fit_call_micros(tightest.available)
        if fitted is None or fitted < min_req or fitted > tightest.available:
            return _classify_shortfall(caps, required_micros=min_req, now=now)
        chosen = fitted

    # Record reservation atomically on company daily, company monthly, agent daily, and session.
    _add_reserved(tx, "daily", day_str, "", chosen, now_iso)
    _add_reserved(tx, "monthly", month_str, "", chosen, now_iso)
    _add_reserved(tx, "daily", day_str, agent_id, chosen, now_iso)

    tx.execute(
        "UPDATE sessions SET active_reservation_micros = ?, active_reservation_call_id = ?, "
        "active_reservation_window_date = ?, updated_at = ? WHERE session_id = ?;",
        (chosen, call_id, day_str, now_iso, session_id),
    )
    return BudgetReservationOutcome(
        kind="reserved",
        reserved_micros=chosen,
        call_id=call_id,
        window_date=day_str,
        remaining_micros=tightest.available - chosen,
    )


@dataclass(frozen=True, slots=True)
class _CapCheck:
    exhaustion_kind: ReservationOutcomeKind
    limit: int
    spent: int
    reserved: int

    @property
    def available(self) -> int:
        return max(0, self.limit - self.spent - self.reserved)

    @property
    def settled_headroom(self) -> int:
        return max(0, self.limit - self.spent)


def _collect_operating_caps(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    task_id: str,
    comp_daily: BudgetWindowRow,
    comp_monthly: BudgetWindowRow | None,
    agent_daily: BudgetWindowRow,
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    default_session_cost_cap: int,
) -> list[_CapCheck]:
    caps: list[_CapCheck] = [
        _CapCheck(
            "company_daily_exhausted",
            company_policy.daily_budget_micros,
            comp_daily.spent_micros,
            comp_daily.reserved_micros,
        ),
    ]
    if company_policy.monthly_budget_micros is not None and comp_monthly is not None:
        caps.append(
            _CapCheck(
                "company_monthly_exhausted",
                company_policy.monthly_budget_micros,
                comp_monthly.spent_micros,
                comp_monthly.reserved_micros,
            ),
        )
    if agent_policy.daily_operating_budget_micros is not None:
        caps.append(
            _CapCheck(
                "agent_daily_exhausted",
                agent_policy.daily_operating_budget_micros,
                agent_daily.spent_micros,
                agent_daily.reserved_micros,
            ),
        )

    task_row = tx.fetchone(
        "SELECT COALESCE(SUM(cost_micros), 0) AS s, "
        "COALESCE(SUM(active_reservation_micros), 0) AS r "
        "FROM sessions WHERE task_id = ?;",
        (task_id,),
    )
    task_spent = int(task_row["s"] or 0) if task_row is not None else 0
    task_res = int(task_row["r"] or 0) if task_row is not None else 0
    caps.append(
        _CapCheck("task_cap_exhausted", company_policy.max_task_cost_micros, task_spent, task_res),
    )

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
    caps.append(_CapCheck("session_cap_exhausted", ses_cap, ses_spent, 0))
    return caps


def _classify_shortfall(
    caps: Sequence[_CapCheck],
    *,
    required_micros: int,
    now: datetime,
) -> BudgetReservationOutcome:
    # Contention vs. True Exhaustion Separation (policy-and-audit.md §2.1):
    # True exhaustion on ANY ceiling overrides transient contention on another ceiling.
    truly_exhausted = [c for c in caps if c.settled_headroom < required_micros]
    if truly_exhausted:
        exhausted = min(truly_exhausted, key=lambda c: c.settled_headroom)
        defer_until: str | None = None
        if exhausted.exhaustion_kind in {"company_daily_exhausted", "agent_daily_exhausted"}:
            defer_until = format_utc(next_utc_midnight(now))
        elif exhausted.exhaustion_kind == "company_monthly_exhausted":
            defer_until = format_utc(next_utc_month_start(now))
        return BudgetReservationOutcome(
            kind=exhausted.exhaustion_kind,
            remaining_micros=exhausted.available,
            defer_until_utc=defer_until,
        )
    tightest = min(caps, key=lambda c: c.available)
    if tightest.reserved > 0:
        return BudgetReservationOutcome(
            kind="contention_backoff",
            remaining_micros=tightest.available,
            defer_until_utc=format_utc(now + timedelta(seconds=_CONTENTION_BACKOFF_SECONDS)),
        )
    defer_until = None
    if tightest.exhaustion_kind in {"company_daily_exhausted", "agent_daily_exhausted"}:
        defer_until = format_utc(next_utc_midnight(now))
    elif tightest.exhaustion_kind == "company_monthly_exhausted":
        defer_until = format_utc(next_utc_month_start(now))
    return BudgetReservationOutcome(
        kind=tightest.exhaustion_kind,
        remaining_micros=tightest.available,
        defer_until_utc=defer_until,
    )


def _add_reserved(
    tx: SqlWriteHandle,
    period_kind: str,
    window_date: str,
    scope_ref: str,
    amount_micros: int,
    now_iso: str,
) -> None:
    tx.execute(
        "UPDATE budget_windows SET reserved_micros = reserved_micros + ?, updated_at = ? "
        "WHERE period_kind = ? AND window_date = ? AND scope_kind = 'operating' AND scope_ref = ?;",
        (amount_micros, now_iso, period_kind, window_date, scope_ref),
    )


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
    """Call-bound, lease-independent, idempotent spend settlement releasing reservations."""
    if isinstance(exact_cost_micros, bool) or exact_cost_micros < 0:
        raise ValidationError(
            "invalid_spend_amount", "exact_cost_micros must be a non-negative integer."
        )
    inserted = insert_idempotency_key_once(
        tx,
        scope_kind="spend",
        dedupe_key=call_id,
        ttl_seconds=_SPEND_IDEMPOTENCY_TTL_SECONDS,
        clock=clock,
    )
    if not inserted:
        return False

    now_iso = format_utc(clock.now_utc())
    cost = exact_cost_micros

    # Release reserved_micros strictly when sessions.active_reservation_call_id == call_id!
    ses_row = tx.fetchone(
        "SELECT active_reservation_micros, active_reservation_call_id, "
        "active_reservation_window_date FROM sessions WHERE session_id = ?;",
        (session_id,),
    )
    released = 0
    anchor_day = window_date
    if ses_row is not None and ses_row["active_reservation_call_id"] == call_id:
        released = int(ses_row["active_reservation_micros"] or 0)
        if ses_row["active_reservation_window_date"]:
            anchor_day = str(ses_row["active_reservation_window_date"])
        tx.execute(
            "UPDATE sessions SET active_reservation_micros = 0, "
            "active_reservation_call_id = NULL, active_reservation_window_date = NULL "
            "WHERE session_id = ? AND active_reservation_call_id = ?;",
            (session_id, call_id),
        )
    anchor_month = f"{anchor_day[:7]}-01"

    for period_kind, wdate, sref in (
        ("daily", anchor_day, ""),
        ("monthly", anchor_month, ""),
        ("daily", anchor_day, agent_id),
    ):
        _upsert_window(
            tx,
            period_kind=period_kind,
            window_date=wdate,
            scope_kind="operating",
            scope_ref=sref,
            now_iso=now_iso,
        )
        tx.execute(
            "UPDATE budget_windows SET "
            "spent_micros = spent_micros + ?, "
            "reserved_micros = MAX(0, reserved_micros - ?), "
            "updated_at = ? "
            "WHERE period_kind = ? AND window_date = ? AND scope_kind = 'operating' "
            "AND scope_ref = ?;",
            (cost, released, now_iso, period_kind, wdate, sref),
        )

    tx.execute(
        "UPDATE sessions SET cost_micros = cost_micros + ?, updated_at = ? WHERE session_id = ?;",
        (cost, now_iso, session_id),
    )

    # Wake ONLY sessions explicitly parked for reservation contention (never midnight/P3 deferrals)!
    if released > 0:
        tx.execute(
            "UPDATE sessions SET not_before_at = NULL, wait_spec_json = NULL, updated_at = ? "
            "WHERE status = 'queued' AND not_before_at IS NOT NULL "
            "AND json_extract(wait_spec_json, '$.deferral_kind') = 'contention_backoff';",
            (now_iso,),
        )

    append_audit_event(
        tx,
        actor_type="agent",
        actor_id=agent_id,
        event_name=event_name,
        target_ref=session_id,
        outcome="succeeded",
        cost_micros=cost,
        trace_id=trace_id,
        clock=clock,
        id_generator=id_generator,
        details={"call_id": call_id, "released_micros": released, "window_date": anchor_day},
    )
    return True


def settle_financial_spend(
    tx: SqlWriteHandle,
    *,
    external_action_id: str,
    agent_id: str,
    amount_micros: int,
    window_date: str,
    is_owner_approved: bool,
    trace_id: str,
    clock: Clock,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> bool:
    """Idempotently settle confirmed financial spend into autonomous vs. approved windows."""
    if isinstance(amount_micros, bool) or amount_micros < 0:
        raise ValidationError(
            "invalid_spend_amount", "amount_micros must be a non-negative integer."
        )
    inserted = insert_idempotency_key_once(
        tx,
        scope_kind="spend",
        dedupe_key=f"fin:{external_action_id}",
        ttl_seconds=_SPEND_IDEMPOTENCY_TTL_SECONDS,
        clock=clock,
    )
    if not inserted:
        return False

    now_iso = format_utc(clock.now_utc())
    amount = amount_micros
    month_str = f"{window_date[:7]}-01"
    targets: tuple[tuple[str, str, str, str], ...]
    if is_owner_approved:
        targets = (("daily", window_date, "approved_financial", ""),)
    else:
        targets = (
            ("daily", window_date, "autonomous_financial", ""),
            ("monthly", month_str, "autonomous_financial", ""),
            ("daily", window_date, "autonomous_financial", agent_id),
        )
    for period_kind, wdate, skind, sref in targets:
        _upsert_window(
            tx,
            period_kind=period_kind,
            window_date=wdate,
            scope_kind=skind,
            scope_ref=sref,
            now_iso=now_iso,
        )
        tx.execute(
            "UPDATE budget_windows SET spent_micros = spent_micros + ?, updated_at = ? "
            "WHERE period_kind = ? AND window_date = ? AND scope_kind = ? AND scope_ref = ?;",
            (amount, now_iso, period_kind, wdate, skind, sref),
        )
    append_audit_event(
        tx,
        actor_type="agent",
        actor_id=agent_id,
        event_name="spend.financial.settled",
        action_risk="financial",
        target_ref=external_action_id,
        outcome="succeeded",
        cost_micros=amount,
        trace_id=trace_id,
        clock=clock,
        id_generator=id_generator,
        details={"approved": is_owner_approved, "window_date": window_date},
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
