"""L4 persistent `Agent` lifecycle, policy narrowing, and default P3 learning trigger."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from sourdough.company.cron import compute_next_cron_from_spec
from sourdough.company.triggers import (
    _row_to_trigger,
    compute_next_cron_fire_for_trigger,
)
from sourdough.foundation.clock import Clock, format_utc, utc_date_str
from sourdough.foundation.errors import BadRequestError, ConflictError, NotFoundError
from sourdough.foundation.ids import EntityKind, is_valid_slug, new_id
from sourdough.foundation.types import (
    AgentPolicy,
    AgentStatus,
    CompanyPolicy,
    CoverageResult,
    JsonValue,
    PolicyDecisionKind,
    canonical_json_dumps,
    validate_sandbox_image_ref,
)
from sourdough.platform.sovereignty import get_company, update_company_policy
from sourdough.security.audit import append_audit_event
from sourdough.security.budget import get_budget_window
from sourdough.security.policy import validate_agent_policy_narrowing

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

_DEFAULT_LEARNING_CRON = "0 */6 * * *"
_DECISION_STRICTNESS: Final[dict[PolicyDecisionKind, int]] = {
    "allow": 0,
    "require_proposal": 1,
    "deny": 2,
}


class _UnsetType:
    """Sentinel distinguishing omitted nullable parameters from explicit `None`."""


UNSET_SANDBOX_IMAGE: Final[_UnsetType] = _UnsetType()


@dataclass(frozen=True, slots=True)
class AgentRecord:
    """Authoritative row from SQLite `agents`."""

    agent_id: str
    slug: str
    name: str
    role_summary: str
    model_preference: str
    sandbox_image: str | None
    policy: AgentPolicy
    status: AgentStatus
    version: int
    created_at: str
    updated_at: str


def create_agent(
    tx: SqlWriteHandle,
    *,
    slug: str,
    name: str,
    role_summary: str,
    model_preference: str,
    clock: Clock,
    actor_id: str,
    device_id: str | None,
    trace_id: str,
    sandbox_image: str | None = None,
    policy: AgentPolicy | None = None,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> tuple[AgentRecord, str]:
    """Create persistent `Agent` and atomically provision its default P3 learning `Trigger`."""
    if not is_valid_slug(slug):
        raise BadRequestError("invalid_slug", f"Agent slug '{slug}' must match [a-z0-9-].")
    if not name.strip() or not model_preference.strip():
        raise BadRequestError("invalid_agent", "Agent name and model_preference are required.")
    if sandbox_image is not None:
        try:
            validate_sandbox_image_ref(sandbox_image)
        except ValueError as exc:
            raise BadRequestError("invalid_sandbox_image", str(exc)) from exc
    company = get_company(tx)
    if company.paused:
        raise ConflictError("company_paused", "Cannot create agents while company is paused.")
    if get_agent_by_slug(tx, slug) is not None:
        raise ConflictError("agent_slug_exists", f"Agent with slug '{slug}' already exists.")
    agent_policy = policy or AgentPolicy()
    validate_agent_policy_narrowing(company.policy, agent_policy)

    agent_id = id_generator("agent")
    now = clock.now_utc()
    now_iso = format_utc(now)
    tx.execute(
        "INSERT INTO agents ("
        "agent_id, slug, name, role_summary, model_preference, sandbox_image, policy_json, "
        "status, version, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?);",
        (
            agent_id,
            slug,
            name.strip(),
            role_summary.strip(),
            model_preference.strip(),
            sandbox_image,
            agent_policy.model_dump_json(),
            now_iso,
            now_iso,
        ),
    )

    # Atomically provision default P3 learning trigger (learning.md §1.4).
    trigger_id = id_generator("trigger")
    spec: dict[str, JsonValue] = {
        "task_template": "learning",
        "cron": _DEFAULT_LEARNING_CRON,
        "timezone": "UTC",
        "precheck": "new_outcomes",
        "watermark_at": None,
        "last_seen_model_preference": model_preference.strip(),
        "consecutive_deferred_days": 0,
        "last_deferred_date": None,
    }
    pace: dict[str, JsonValue] = {
        "min_interval_seconds": company.policy.learning_bounds.min_learning_interval_seconds,
        "max_fires_per_day": company.policy.learning_bounds.max_learning_fires_per_day,
    }
    next_fire_iso = compute_next_cron_from_spec(
        spec=spec,
        pace_limits=pace,
        is_learning=True,
        now=now,
    )
    tx.execute(
        "INSERT INTO triggers ("
        "trigger_id, owner_agent_id, connector_id, priority_lane, kind, spec_json, "
        "pace_limits_json, status, next_fire_at, version, created_at, updated_at"
        ") VALUES (?, ?, NULL, 3, 'cron', ?, ?, 'active', ?, 1, ?, ?);",
        (
            trigger_id,
            agent_id,
            canonical_json_dumps(spec),
            canonical_json_dumps(pace),
            next_fire_iso,
            now_iso,
            now_iso,
        ),
    )
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=actor_id,
        device_id=device_id,
        event_name="agent.created",
        target_ref=agent_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        details={"slug": slug, "learning_trigger_id": trigger_id},
        id_generator=id_generator,
    )
    return get_agent(tx, agent_id), trigger_id


def get_agent(handle: SqlReadHandle | SqlWriteHandle, agent_id: str) -> AgentRecord:
    """Fetch an `Agent` by `agent_id`."""
    row = handle.fetchone("SELECT * FROM agents WHERE agent_id = ?;", (agent_id,))
    if row is None:
        raise NotFoundError("agent_not_found", f"Agent '{agent_id}' not found.")
    return _row_to_agent(row)


def get_agent_by_slug(handle: SqlReadHandle | SqlWriteHandle, slug: str) -> AgentRecord | None:
    """Fetch an `Agent` by immutable `slug`."""
    row = handle.fetchone("SELECT * FROM agents WHERE slug = ?;", (slug,))
    return _row_to_agent(row) if row is not None else None


def list_agents(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    include_retired: bool = True,
    limit: int = 200,
) -> CoverageResult[AgentRecord]:
    """List persistent `Agents` ordered by creation time within bounded `limit`."""
    sql = (
        "SELECT * FROM agents ORDER BY created_at ASC, agent_id ASC;"
        if include_retired
        else "SELECT * FROM agents WHERE status <> 'retired' ORDER BY created_at ASC, agent_id ASC;"
    )
    page = handle.fetch_bounded(sql, max_rows=limit)
    return CoverageResult(
        items=tuple(_row_to_agent(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


def count_active_agents(handle: SqlReadHandle | SqlWriteHandle) -> int:
    """Return count of currently `active` agents."""
    row = handle.fetchone("SELECT COUNT(*) AS c FROM agents WHERE status = 'active';")
    return int(row["c"] or 0) if row is not None else 0


def _is_agent_policy_non_widening(
    company_policy: CompanyPolicy,
    old: AgentPolicy,
    new: AgentPolicy,
) -> bool:
    """Return True strictly when `new` never widens any effective permission or ceiling vs `old`."""
    eff_old_conn = (
        set(old.allowed_connectors)
        if old.allowed_connectors is not None
        else set(company_policy.allowed_connectors)
    )
    eff_new_conn = (
        set(new.allowed_connectors)
        if new.allowed_connectors is not None
        else set(company_policy.allowed_connectors)
    )
    if not eff_new_conn.issubset(eff_old_conn):
        return False

    eff_old_hosts = (
        {h.strip().lower() for h in old.allowed_hosts}
        if old.allowed_hosts is not None
        else {h.strip().lower() for h in company_policy.allowed_hosts}
    )
    eff_new_hosts = (
        {h.strip().lower() for h in new.allowed_hosts}
        if new.allowed_hosts is not None
        else {h.strip().lower() for h in company_policy.allowed_hosts}
    )
    if not eff_new_hosts.issubset(eff_old_hosts):
        return False

    caps = (
        (
            old.financial_auto_limit_micros
            if old.financial_auto_limit_micros is not None
            else company_policy.financial_auto_limit_micros,
            new.financial_auto_limit_micros
            if new.financial_auto_limit_micros is not None
            else company_policy.financial_auto_limit_micros,
        ),
        (
            old.daily_financial_limit_micros
            if old.daily_financial_limit_micros is not None
            else company_policy.daily_financial_limit_micros,
            new.daily_financial_limit_micros
            if new.daily_financial_limit_micros is not None
            else company_policy.daily_financial_limit_micros,
        ),
        (
            old.daily_operating_budget_micros
            if old.daily_operating_budget_micros is not None
            else company_policy.daily_budget_micros,
            new.daily_operating_budget_micros
            if new.daily_operating_budget_micros is not None
            else company_policy.daily_budget_micros,
        ),
        (
            old.max_concurrent_sessions
            if old.max_concurrent_sessions is not None
            else company_policy.max_concurrent_sessions,
            new.max_concurrent_sessions
            if new.max_concurrent_sessions is not None
            else company_policy.max_concurrent_sessions,
        ),
    )
    if any(n_cap > o_cap for o_cap, n_cap in caps):
        return False

    return _is_agent_overrides_and_paths_non_widening(company_policy, old, new)


def _effective_override_for_key(
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    key: str,
) -> PolicyDecisionKind:
    default_rule: PolicyDecisionKind = (
        "require_proposal" if key in {"external_write", "financial"} else "allow"
    )
    comp_rule = company_policy.action_risk_overrides.get(key)
    eff_comp = comp_rule if comp_rule is not None else default_rule
    agent_rule = agent_policy.action_risk_overrides.get(key)
    if agent_rule is None:
        return eff_comp
    return (
        agent_rule
        if _DECISION_STRICTNESS[agent_rule] >= _DECISION_STRICTNESS[eff_comp]
        else eff_comp
    )


def _is_agent_overrides_and_paths_non_widening(
    company_policy: CompanyPolicy,
    old: AgentPolicy,
    new: AgentPolicy,
) -> bool:
    for key in set(old.action_risk_overrides) | set(new.action_risk_overrides):
        old_eff = _effective_override_for_key(company_policy, old, key)
        new_eff = _effective_override_for_key(company_policy, new, key)
        if _DECISION_STRICTNESS[new_eff] < _DECISION_STRICTNESS[old_eff]:
            return False
    for conn, old_rl in old.connector_rate_limits.items():
        new_rl = new.connector_rate_limits.get(conn)
        if new_rl is None or new_rl.max_calls_per_minute > old_rl.max_calls_per_minute:
            return False
    return not (
        old.writable_path_globs is not None
        and (
            new.writable_path_globs is None
            or not set(new.writable_path_globs).issubset(set(old.writable_path_globs))
        )
    )


def _resolve_next_sandbox_image(
    sandbox_image: str | _UnsetType | None,
    current_image: str | None,
) -> str | None:
    if isinstance(sandbox_image, _UnsetType):
        return current_image
    if sandbox_image is None:
        return None
    try:
        validate_sandbox_image_ref(sandbox_image)
    except ValueError as exc:
        raise BadRequestError("invalid_sandbox_image", str(exc)) from exc
    return sandbox_image


def _enforce_agent_pause_update_bounds(
    *,
    company_paused: bool,
    company_policy: CompanyPolicy,
    current: AgentRecord,
    next_sandbox_image: str | None,
    supplied_policy: AgentPolicy | None,
) -> None:
    if not company_paused:
        return
    if next_sandbox_image != current.sandbox_image:
        raise ConflictError(
            "company_paused",
            "Cannot change agent sandbox_image while company is paused.",
        )
    if supplied_policy is not None and not _is_agent_policy_non_widening(
        company_policy, current.policy, supplied_policy
    ):
        raise ConflictError(
            "company_paused",
            "Cannot widen agent policy while company is paused; only narrowing is permitted.",
        )


def update_agent(
    tx: SqlWriteHandle,
    *,
    agent_id: str,
    expected_version: int,
    actor_id: str,
    device_id: str | None,
    trace_id: str,
    clock: Clock,
    name: str | None = None,
    role_summary: str | None = None,
    model_preference: str | None = None,
    sandbox_image: str | _UnsetType | None = UNSET_SANDBOX_IMAGE,
    policy: AgentPolicy | None = None,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> AgentRecord:
    """Update editable agent fields with optimistic CAS and monotonic policy narrowing."""
    current = get_agent(tx, agent_id)
    if current.status == "retired":
        raise ConflictError("agent_retired", f"Agent '{agent_id}' is retired and immutable.")
    if current.version != expected_version:
        raise ConflictError(
            "version_conflict",
            f"Expected agent version {expected_version}, found {current.version}.",
        )
    company = get_company(tx)
    if name is not None and not name.strip():
        raise BadRequestError("invalid_agent", "Agent name must not be blank.")
    if model_preference is not None and not model_preference.strip():
        raise BadRequestError("invalid_agent", "Agent model_preference must not be blank.")
    next_sandbox_image = _resolve_next_sandbox_image(sandbox_image, current.sandbox_image)
    if policy is not None:
        validate_agent_policy_narrowing(company.policy, policy)
    new_policy = policy if policy is not None else current.policy
    _enforce_agent_pause_update_bounds(
        company_paused=company.paused,
        company_policy=company.policy,
        current=current,
        next_sandbox_image=next_sandbox_image,
        supplied_policy=policy,
    )

    now = clock.now_utc()
    now_iso = format_utc(now)
    updated = tx.execute(
        "UPDATE agents SET name = ?, role_summary = ?, model_preference = ?, "
        "sandbox_image = ?, policy_json = ?, version = version + 1, updated_at = ? "
        "WHERE agent_id = ? AND version = ?;",
        (
            name.strip() if name is not None else current.name,
            role_summary.strip() if role_summary is not None else current.role_summary,
            model_preference.strip() if model_preference is not None else current.model_preference,
            next_sandbox_image,
            new_policy.model_dump_json(),
            now_iso,
            agent_id,
            expected_version,
        ),
    )
    if updated != 1:
        raise ConflictError("version_conflict", "Concurrent agent modification detected.")

    # Clear agent-daily-budget deferrals ONLY when new cap exceeds live daily spend (or is removed).
    old_cap = current.policy.daily_operating_budget_micros
    new_cap = new_policy.daily_operating_budget_micros
    if old_cap is not None and (new_cap is None or new_cap > old_cap):
        agt_daily = get_budget_window(
            tx,
            period_kind="daily",
            window_date=utc_date_str(now),
            scope_kind="operating",
            scope_ref=agent_id,
        )
        if new_cap is None or agt_daily.spent_micros < new_cap:
            tx.execute(
                "UPDATE sessions SET not_before_at = NULL, wait_spec_json = NULL, updated_at = ? "
                "WHERE agent_id = ? AND status = 'queued' AND not_before_at IS NOT NULL "
                "AND json_valid(wait_spec_json) = 1 "
                "AND json_extract(wait_spec_json, '$.deferral_kind') = 'agent_daily_exhausted';",
                (now_iso, agent_id),
            )

    append_audit_event(
        tx,
        actor_type="member",
        actor_id=actor_id,
        device_id=device_id,
        event_name="agent.updated",
        target_ref=agent_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        id_generator=id_generator,
    )
    return get_agent(tx, agent_id)


def pause_agent(
    tx: SqlWriteHandle,
    *,
    agent_id: str,
    actor_id: str,
    device_id: str | None,
    trace_id: str,
    clock: Clock,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> tuple[AgentRecord, tuple[str, ...]]:
    """Pause `Agent`, park its running sessions (`lease_epoch + 1`), and clear merge leases."""
    current = get_agent(tx, agent_id)
    if current.status == "retired":
        raise ConflictError("agent_retired", f"Agent '{agent_id}' is retired.")
    now_iso = format_utc(clock.now_utc())
    sandbox_list: list[str] = []
    cursor_sid = ""
    while True:
        sbx_page = tx.fetch_bounded(
            "SELECT session_id, sandbox_id FROM sessions "
            "WHERE agent_id = ? AND status = 'running' AND sandbox_id IS NOT NULL "
            "AND session_id > ? ORDER BY session_id ASC;",
            (agent_id, cursor_sid),
            max_rows=200,
        )
        if not sbx_page.items:
            break
        for row in sbx_page.items:
            cursor_sid = str(row["session_id"])
            sandbox_list.append(str(row["sandbox_id"]))
        if not sbx_page.has_more:
            break
    sandboxes = tuple(sandbox_list)

    tx.execute(
        "UPDATE agents SET status = 'paused', version = version + 1, updated_at = ? "
        "WHERE agent_id = ?;",
        (now_iso, agent_id),
    )
    tx.execute(
        "UPDATE sessions SET status = 'queued', lease_holder = NULL, lease_expires_at = NULL, "
        "sandbox_id = NULL, sandbox_created_at = NULL, "
        "lease_epoch = lease_epoch + 1, updated_at = ? "
        "WHERE agent_id = ? AND status = 'running';",
        (now_iso, agent_id),
    )
    tx.execute(
        "UPDATE proposals SET fulfillment_lease_holder = NULL, "
        "fulfillment_lease_expires_at = NULL, "
        "fulfillment_lease_epoch = fulfillment_lease_epoch + 1 "
        "WHERE fulfillment_status = 'pending' "
        "AND task_id IN (SELECT task_id FROM tasks WHERE owner_agent_id = ?);",
        (agent_id,),
    )
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=actor_id,
        device_id=device_id,
        event_name="agent.paused",
        target_ref=agent_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        id_generator=id_generator,
    )
    return get_agent(tx, agent_id), sandboxes


def resume_agent(
    tx: SqlWriteHandle,
    *,
    agent_id: str,
    actor_id: str,
    device_id: str | None,
    trace_id: str,
    clock: Clock,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> AgentRecord:
    """Resume paused `Agent` (blocked while `company.paused == 1`), advancing past-due crons."""
    company = get_company(tx)
    if company.paused:
        raise ConflictError("company_paused", "Cannot resume an agent while company is paused.")
    current = get_agent(tx, agent_id)
    if current.status == "retired":
        raise ConflictError("agent_retired", f"Agent '{agent_id}' is retired.")
    if current.status == "active":
        return current
    now = clock.now_utc()
    now_iso = format_utc(now)
    tx.execute(
        "UPDATE agents SET status = 'active', version = version + 1, updated_at = ? "
        "WHERE agent_id = ?;",
        (now_iso, agent_id),
    )
    # Advance past-due active cron triggers according to each trigger's real cron & pace schedule.
    cursor_tid = ""
    while True:
        trig_page = tx.fetch_bounded(
            "SELECT * FROM triggers "
            "WHERE owner_agent_id = ? AND kind = 'cron' AND status = 'active' "
            "AND (next_fire_at IS NULL OR next_fire_at <= ?) "
            "AND trigger_id > ? ORDER BY trigger_id ASC;",
            (agent_id, now_iso, cursor_tid),
            max_rows=200,
        )
        if not trig_page.items:
            break
        for row in trig_page.items:
            trig = _row_to_trigger(row)
            cursor_tid = trig.trigger_id
            next_fire = compute_next_cron_fire_for_trigger(trig, now)
            tx.execute(
                "UPDATE triggers SET next_fire_at = ?, version = version + 1, updated_at = ? "
                "WHERE trigger_id = ?;",
                (next_fire, now_iso, trig.trigger_id),
            )
        if not trig_page.has_more:
            break
    append_audit_event(
        tx,
        actor_type="member",
        actor_id=actor_id,
        device_id=device_id,
        event_name="agent.resumed",
        target_ref=agent_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        id_generator=id_generator,
    )
    return get_agent(tx, agent_id)


def retire_agent(
    tx: SqlWriteHandle,
    *,
    agent_id: str,
    actor_id: str,
    device_id: str | None,
    trace_id: str,
    clock: Clock,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> AgentRecord:
    """Atomically retire `Agent` (requires 0 non-terminal tasks & 0 operational triggers)."""
    current = get_agent(tx, agent_id)
    if current.status == "retired":
        return current
    open_tasks = tx.fetchone(
        "SELECT COUNT(*) AS c FROM tasks WHERE owner_agent_id = ? "
        "AND status NOT IN ('done', 'cancelled');",
        (agent_id,),
    )
    if open_tasks is not None and int(open_tasks["c"] or 0) > 0:
        raise ConflictError(
            "agent_has_active_tasks",
            "Reassign or cancel all non-terminal tasks before retiring this agent.",
        )
    op_triggers = tx.fetchone(
        "SELECT COUNT(*) AS c FROM triggers WHERE owner_agent_id = ? "
        "AND status IN ('active', 'paused') "
        "AND COALESCE(json_extract(spec_json, '$.task_template'), '') <> 'learning';",
        (agent_id,),
    )
    if op_triggers is not None and int(op_triggers["c"] or 0) > 0:
        raise ConflictError(
            "agent_has_active_triggers",
            "Cancel or delete non-learning operational triggers before retiring this agent.",
        )

    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE triggers SET status = 'cancelled', next_fire_at = NULL, "
        "version = version + 1, updated_at = ? "
        "WHERE owner_agent_id = ? AND status NOT IN ('cancelled', 'fired');",
        (now_iso, agent_id),
    )
    tx.execute(
        "UPDATE sessions SET status = 'cancelled', lease_holder = NULL, lease_expires_at = NULL, "
        "lease_epoch = lease_epoch + 1, ended_at = ?, updated_at = ? "
        "WHERE agent_id = ? "
        "AND status IN ('queued', 'running', 'waiting_proposal', 'waiting_async');",
        (now_iso, now_iso, agent_id),
    )
    tx.execute(
        "UPDATE agents SET status = 'retired', version = version + 1, updated_at = ? "
        "WHERE agent_id = ?;",
        (now_iso, agent_id),
    )

    company = get_company(tx)
    if company.policy.default_agent_id == agent_id:
        cleared = company.policy.model_copy(update={"default_agent_id": None})
        update_company_policy(tx, policy=cleared, expected_version=company.version, clock=clock)

    append_audit_event(
        tx,
        actor_type="member",
        actor_id=actor_id,
        device_id=device_id,
        event_name="agent.retired",
        target_ref=agent_id,
        outcome="succeeded",
        trace_id=trace_id,
        clock=clock,
        id_generator=id_generator,
    )
    return get_agent(tx, agent_id)


def _parse_agent_status(raw: str) -> AgentStatus:
    if raw == "active":
        return "active"
    if raw == "paused":
        return "paused"
    return "retired"


def _row_to_agent(row: Mapping[str, str | int | float | bytes | None]) -> AgentRecord:
    return AgentRecord(
        agent_id=str(row["agent_id"]),
        slug=str(row["slug"]),
        name=str(row["name"]),
        role_summary=str(row["role_summary"] or ""),
        model_preference=str(row["model_preference"]),
        sandbox_image=str(row["sandbox_image"]) if row["sandbox_image"] is not None else None,
        policy=AgentPolicy.model_validate_json(str(row["policy_json"] or "{}")),
        status=_parse_agent_status(str(row["status"])),
        version=int(row["version"] or 1),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )
