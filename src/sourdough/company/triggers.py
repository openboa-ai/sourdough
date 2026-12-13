"""L4 `$0`-idle `Trigger` scheduler (`cron | timer | event`), pre-checks, and circuit breaker."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from sourdough.company.cron import (
    compute_next_cron_fire as compute_next_cron_fire,
)
from sourdough.company.cron import (
    compute_next_cron_from_spec as _compute_next_cron_from_spec,
)
from sourdough.company.cron import (
    compute_next_cron_on_or_after_utc_day as _compute_next_cron_on_or_after_utc_day_spec,
)
from sourdough.company.cron import (
    parse_cron_expression as parse_cron_expression,
)
from sourdough.company.cron import (
    validate_cron_spec as _validate_cron_spec,
)
from sourdough.foundation.clock import Clock, format_utc, next_utc_midnight, parse_utc, utc_date_str
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from sourdough.foundation.ids import EntityKind, new_id
from sourdough.foundation.types import (
    CoverageResult,
    JsonValue,
    MemberRole,
    PriorityLane,
    TriggerKind,
    TriggerStatus,
    canonical_json_dumps,
)
from sourdough.platform.sovereignty import get_company
from sourdough.security.budget import get_budget_window

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

_DEFAULT_MAX_CONSECUTIVE_FAILURES = 5
_LEARNING_SERVER_OWNED_SPEC_KEYS: Final[tuple[str, ...]] = (
    "task_template",
    "precheck",
    "watermark_at",
    "last_seen_model_preference",
    "consecutive_deferred_days",
    "last_deferred_date",
)
_JSON_MAPPING_ADAPTER: Final[TypeAdapter[dict[str, JsonValue]]] = TypeAdapter(dict[str, JsonValue])
_RAW_MAPPING_ADAPTER: Final[TypeAdapter[dict[str, object]]] = TypeAdapter(dict[str, object])


def _encode_trigger_mapping(data: Mapping[str, object], *, field_name: str) -> str:
    try:
        validated = _JSON_MAPPING_ADAPTER.validate_python(dict(data))
    except PydanticValidationError as exc:
        raise ValidationError(
            f"invalid_{field_name}",
            f"Trigger {field_name} must be a JSON-serializable object.",
        ) from exc
    return canonical_json_dumps(validated)


def _decode_trigger_mapping(raw: object) -> dict[str, object]:
    if raw is None:
        return {}
    text = str(raw).strip()
    if not text:
        return {}
    try:
        return _RAW_MAPPING_ADAPTER.validate_json(text)
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_trigger_json",
            "Stored trigger JSON payload is malformed.",
        ) from exc


@dataclass(frozen=True, slots=True)
class TriggerRecord:
    """Authoritative row from SQLite `triggers`."""

    trigger_id: str
    owner_agent_id: str
    connector_id: str | None
    priority_lane: PriorityLane
    kind: TriggerKind
    spec: dict[str, object]
    pace_limits: dict[str, object]
    fires_today: int
    fires_window_date: str | None
    consecutive_failures: int
    status: TriggerStatus
    paused_reason: str | None
    coalesced_since: str | None
    next_fire_at: str | None
    last_fired_at: str | None
    version: int
    created_at: str
    updated_at: str

    def task_description(self) -> str:
        """Keep explicit assignments and give unassigned signals a charter-based purpose."""
        description = str(self.spec.get("description") or "").strip()
        if description:
            return description
        if self.is_learning_trigger or self.kind == "timer":
            return "Execute scheduled autonomous trigger task."
        if self.kind == "cron" and str(self.spec.get("title") or "").strip():
            return "Carry out the work named in the title in your role under COMPANY.md."
        return (
            "Use your role and the goals and taste in COMPANY.md to judge what, if anything, "
            "is worth doing and how to verify the outcome. You can finish without changes."
        )

    @property
    def is_learning_trigger(self) -> bool:
        """Return True for built-in P3 continual learning triggers."""
        return self.spec.get("task_template") == "learning"


def _canonicalize_trigger_timestamp(raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        return format_utc(parse_utc(raw))
    except ValueError as exc:
        raise ValidationError(
            "invalid_trigger_timestamp",
            f"Trigger timestamp must be valid RFC 3339: {raw!r}",
        ) from exc


def create_trigger(
    tx: SqlWriteHandle,
    *,
    owner_agent_id: str,
    kind: TriggerKind,
    spec: Mapping[str, object],
    clock: Clock,
    priority_lane: PriorityLane = 2,
    connector_id: str | None = None,
    pace_limits: Mapping[str, object] | None = None,
    next_fire_at: str | None = None,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> TriggerRecord:
    """Create a new `$0`-idle `cron`, `timer`, or `event` trigger."""
    if get_company(tx).paused:
        raise ConflictError("company_paused", "Cannot create triggers while company is paused.")
    if kind == "event" and connector_id is None:
        raise ValidationError(
            "event_trigger_requires_connector", "Event triggers require connector_id."
        )
    if kind == "cron":
        _validate_cron_spec(spec)
    agt = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?;", (owner_agent_id,))
    if agt is None or str(agt["status"]) != "active":
        raise ConflictError(
            "agent_unavailable", f"Agent '{owner_agent_id}' must be active to own new triggers."
        )
    if connector_id is not None:
        conn_row = tx.fetchone(
            "SELECT status FROM connectors WHERE connector_id = ?;", (connector_id,)
        )
        if conn_row is None:
            raise NotFoundError("connector_not_found", f"Connector '{connector_id}' not found.")
    trigger_id = id_generator("trigger")
    now = clock.now_utc()
    now_iso = format_utc(now)
    spec_dict = dict(spec)
    pace_dict = dict(pace_limits or {})
    computed_next = _canonicalize_trigger_timestamp(next_fire_at)
    if kind == "timer" and (computed_next is None or parse_utc(computed_next) <= now):
        raise ValidationError(
            "timer_requires_future_fire_at",
            "Timer triggers require a valid future next_fire_at timestamp.",
        )
    if kind == "cron" and computed_next is None:
        computed_next = _compute_next_cron_from_spec(
            spec=spec_dict,
            pace_limits=pace_dict,
            is_learning=(spec_dict.get("task_template") == "learning"),
            now=now,
        )
    tx.execute(
        "INSERT INTO triggers ("
        "trigger_id, owner_agent_id, connector_id, priority_lane, kind, spec_json, "
        "pace_limits_json, status, next_fire_at, version, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, 1, ?, ?);",
        (
            trigger_id,
            owner_agent_id,
            connector_id,
            priority_lane,
            kind,
            _encode_trigger_mapping(spec_dict, field_name="spec"),
            _encode_trigger_mapping(pace_dict, field_name="pace_limits"),
            computed_next,
            now_iso,
            now_iso,
        ),
    )
    return get_trigger(tx, trigger_id)


def get_trigger(handle: SqlReadHandle | SqlWriteHandle, trigger_id: str) -> TriggerRecord:
    """Fetch a `Trigger` by ID."""
    row = handle.fetchone("SELECT * FROM triggers WHERE trigger_id = ?;", (trigger_id,))
    if row is None:
        raise NotFoundError("trigger_not_found", f"Trigger '{trigger_id}' not found.")
    return _row_to_trigger(row)


def list_triggers(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    owner_agent_id: str | None = None,
    kind: TriggerKind | None = None,
    after_cursor: tuple[str, str] | None = None,
    limit: int = 200,
) -> CoverageResult[TriggerRecord]:
    """List triggers ordered by `created_at DESC, trigger_id DESC` with optional keyset cursor."""
    if limit < 1:
        raise ValidationError("invalid_limit", "Trigger list limit must be >= 1.")
    clauses: list[str] = []
    params: list[str] = []
    if owner_agent_id is not None:
        clauses.append("owner_agent_id = ?")
        params.append(owner_agent_id)
    if kind is not None:
        clauses.append("kind = ?")
        params.append(kind)
    if after_cursor is not None:
        clauses.append("(created_at < ? OR (created_at = ? AND trigger_id < ?))")
        params.extend((after_cursor[0], after_cursor[0], after_cursor[1]))
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    page = handle.fetch_bounded(
        f"SELECT * FROM triggers {where}ORDER BY created_at DESC, trigger_id DESC;",
        tuple(params),
        max_rows=limit,
    )
    return CoverageResult(
        items=tuple(_row_to_trigger(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


def _cron_schedule_fields_changed(
    current: TriggerRecord,
    new_spec: Mapping[str, object],
    new_pace: Mapping[str, object],
) -> bool:
    return (
        new_spec.get("cron") != current.spec.get("cron")
        or new_spec.get("timezone") != current.spec.get("timezone")
        or new_spec.get("interval_seconds") != current.spec.get("interval_seconds")
        or new_pace.get("min_interval_seconds") != current.pace_limits.get("min_interval_seconds")
    )


def _preserve_untrusted_provenance(
    current: TriggerRecord,
    new_spec: dict[str, object],
    *,
    spec_provided: bool,
    agent_self_update: bool,
    caller_role: MemberRole,
) -> None:
    if current.spec.get("initial_prompt_provenance") != "untrusted_external":
        return
    retains_untrusted_text = (
        spec_provided
        and "initial_prompt_provenance" not in new_spec
        and (
            new_spec.get("title") == current.spec.get("title")
            or new_spec.get("description") == current.spec.get("description")
        )
    )
    if agent_self_update or caller_role != "owner" or retains_untrusted_text:
        new_spec["initial_prompt_provenance"] = "untrusted_external"


def _opt_pos_int(mapping: Mapping[str, object], key: str) -> int | None:
    raw = mapping.get(key)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None


def _is_pace_limits_non_widening(
    old_pace: Mapping[str, object],
    new_pace: Mapping[str, object],
) -> bool:
    """Return True strictly when `new_pace` only tightens or keeps existing pace caps."""
    allowed_keys = {"max_fires_per_day", "min_interval_seconds"}
    if not set(new_pace).issubset(set(old_pace) | allowed_keys):
        return False
    for key in set(old_pace) | set(new_pace):
        if key not in allowed_keys and old_pace.get(key) != new_pace.get(key):
            return False
    old_max = _opt_pos_int(old_pace, "max_fires_per_day")
    new_max = _opt_pos_int(new_pace, "max_fires_per_day")
    if "max_fires_per_day" in new_pace and new_max is None:
        return False
    if old_max is not None and (new_max is None or new_max > old_max):
        return False
    old_min = _opt_pos_int(old_pace, "min_interval_seconds")
    new_min = _opt_pos_int(new_pace, "min_interval_seconds")
    if "min_interval_seconds" in new_pace and new_min is None:
        return False
    return not (old_min is not None and (new_min is None or new_min < old_min))


def _resolve_updated_next_fire_at(
    current: TriggerRecord,
    *,
    new_spec: dict[str, object],
    new_pace: dict[str, object],
    next_fire_at: str | None,
    target_is_learning: bool,
    enforce_learning: bool,
    min_learning_s: int,
    now: datetime,
) -> str | None:
    if next_fire_at is not None:
        canonical_next = _canonicalize_trigger_timestamp(next_fire_at)
        if current.kind == "timer" and (canonical_next is None or parse_utc(canonical_next) <= now):
            raise ValidationError(
                "timer_requires_future_fire_at",
                "Timer triggers require a valid future next_fire_at timestamp.",
            )
        if (
            enforce_learning
            and canonical_next is not None
            and parse_utc(canonical_next) < now + timedelta(seconds=min_learning_s)
        ):
            raise ValidationError(
                "learning_bounds_exceeded",
                f"next_fire_at cannot be sooner than {min_learning_s}s from now.",
            )
        return canonical_next
    if current.kind == "cron" and _cron_schedule_fields_changed(current, new_spec, new_pace):
        return _compute_next_cron_from_spec(
            spec=new_spec,
            pace_limits=new_pace,
            is_learning=target_is_learning,
            now=now,
        )
    return current.next_fire_at


def _enforce_trigger_update_guards(
    *,
    company_paused: bool,
    current: TriggerRecord,
    new_spec: dict[str, object],
    new_pace: dict[str, object],
    next_fire_at: str | None,
    agent_self_update: bool,
    acting_agent_id: str | None,
    caller_role: MemberRole,
) -> bool:
    if company_paused and (
        agent_self_update
        or new_spec != current.spec
        or next_fire_at is not None
        or not _is_pace_limits_non_widening(current.pace_limits, new_pace)
    ):
        raise ConflictError(
            "company_paused",
            "While paused, only non-widening pace_limits updates are permitted.",
        )
    if agent_self_update:
        if not acting_agent_id or acting_agent_id != current.owner_agent_id:
            raise AuthorizationError(
                "trigger_owner_mismatch",
                "Agents may only self-update their own triggers.",
            )
        if not current.is_learning_trigger or current.priority_lane != 3:
            raise ValidationError(
                "trigger_update_learning_only",
                "Agents may only tune their own P3 learning triggers.",
            )
    target_is_learning = new_spec.get("task_template") == "learning"
    if target_is_learning != current.is_learning_trigger and caller_role != "owner":
        raise AuthorizationError(
            "owner_required_for_learning_classification",
            "Only an owner may change a trigger's learning classification.",
        )
    return target_is_learning


def update_trigger(
    tx: SqlWriteHandle,
    *,
    trigger_id: str,
    expected_version: int,
    clock: Clock,
    spec: Mapping[str, object] | None = None,
    pace_limits: Mapping[str, object] | None = None,
    next_fire_at: str | None = None,
    agent_self_update: bool = False,
    acting_agent_id: str | None = None,
    caller_role: MemberRole = "owner",
) -> TriggerRecord:
    """Update trigger spec/pace with CAS; enforce `learning_bounds` on agents & non-owners."""
    if not agent_self_update and caller_role == "viewer":
        raise AuthorizationError(
            "viewer_cannot_mutate",
            "Viewers are not permitted to update triggers.",
        )
    company = get_company(tx)
    current = get_trigger(tx, trigger_id)
    if current.status in {"cancelled", "fired"}:
        raise ConflictError(
            "trigger_terminal",
            f"Cannot update trigger in terminal status '{current.status}'.",
        )
    if current.version != expected_version:
        raise ConflictError("version_conflict", "Trigger version mismatch.")
    new_spec = dict(spec) if spec is not None else dict(current.spec)
    _preserve_untrusted_provenance(
        current,
        new_spec,
        spec_provided=spec is not None,
        agent_self_update=agent_self_update,
        caller_role=caller_role,
    )
    new_pace = dict(pace_limits) if pace_limits is not None else dict(current.pace_limits)
    if current.kind == "cron":
        _validate_cron_spec(new_spec)
    target_is_learning = _enforce_trigger_update_guards(
        company_paused=company.paused,
        current=current,
        new_spec=new_spec,
        new_pace=new_pace,
        next_fire_at=next_fire_at,
        agent_self_update=agent_self_update,
        acting_agent_id=acting_agent_id,
        caller_role=caller_role,
    )
    enforce_learning = agent_self_update or (target_is_learning and caller_role != "owner")
    min_learning_s = company.policy.learning_bounds.min_learning_interval_seconds
    if enforce_learning:
        _enforce_learning_trigger_bounds(
            current=current,
            new_spec=new_spec,
            new_pace=new_pace,
            min_learning_interval_seconds=min_learning_s,
            max_learning_fires_per_day=company.policy.learning_bounds.max_learning_fires_per_day,
        )

    now = clock.now_utc()
    canonical_next = _resolve_updated_next_fire_at(
        current,
        new_spec=new_spec,
        new_pace=new_pace,
        next_fire_at=next_fire_at,
        target_is_learning=target_is_learning,
        enforce_learning=enforce_learning,
        min_learning_s=min_learning_s,
        now=now,
    )
    now_iso = format_utc(now)
    updated = tx.execute(
        "UPDATE triggers SET spec_json = ?, pace_limits_json = ?, next_fire_at = ?, "
        "version = version + 1, updated_at = ? WHERE trigger_id = ? AND version = ?;",
        (
            _encode_trigger_mapping(new_spec, field_name="spec"),
            _encode_trigger_mapping(new_pace, field_name="pace_limits"),
            canonical_next,
            now_iso,
            trigger_id,
            expected_version,
        ),
    )
    if updated != 1:
        raise ConflictError("version_conflict", "Concurrent trigger modification detected.")
    return get_trigger(tx, trigger_id)


def _enforce_learning_trigger_bounds(
    *,
    current: TriggerRecord,
    new_spec: dict[str, object],
    new_pace: dict[str, object],
    min_learning_interval_seconds: int,
    max_learning_fires_per_day: int,
) -> None:
    min_int = new_pace.get("min_interval_seconds")
    if min_int is None:
        min_int = current.pace_limits.get("min_interval_seconds", min_learning_interval_seconds)
        new_pace["min_interval_seconds"] = min_int
    if (
        not isinstance(min_int, int)
        or isinstance(min_int, bool)
        or min_int < min_learning_interval_seconds
    ):
        raise ValidationError(
            "learning_bounds_exceeded",
            f"min_interval_seconds cannot be below {min_learning_interval_seconds}s.",
        )
    max_day = new_pace.get("max_fires_per_day")
    if max_day is None:
        max_day = current.pace_limits.get("max_fires_per_day", max_learning_fires_per_day)
        new_pace["max_fires_per_day"] = max_day
    if (
        not isinstance(max_day, int)
        or isinstance(max_day, bool)
        or max_day < 1
        or max_day > max_learning_fires_per_day
    ):
        raise ValidationError(
            "learning_bounds_exceeded",
            f"max_fires_per_day must be between 1 and {max_learning_fires_per_day}.",
        )
    spec_interval = new_spec.get("interval_seconds")
    if spec_interval is not None and (
        not isinstance(spec_interval, int)
        or isinstance(spec_interval, bool)
        or spec_interval < min_learning_interval_seconds
    ):
        raise ValidationError(
            "learning_bounds_exceeded",
            f"spec.interval_seconds cannot be below {min_learning_interval_seconds}s.",
        )
    for key in _LEARNING_SERVER_OWNED_SPEC_KEYS:
        if key in current.spec:
            new_spec[key] = current.spec[key]
        else:
            new_spec.pop(key, None)
    new_spec["task_template"] = "learning"


def pause_trigger(tx: SqlWriteHandle, *, trigger_id: str, clock: Clock) -> TriggerRecord:
    """Manually pause a trigger (strictly leaves `paused_reason = NULL`)."""
    current = get_trigger(tx, trigger_id)
    if current.status in {"cancelled", "fired"}:
        raise ConflictError(
            "trigger_terminal",
            f"Cannot pause trigger in terminal status '{current.status}'.",
        )
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE triggers SET status = 'paused', paused_reason = NULL, "
        "version = version + 1, updated_at = ? WHERE trigger_id = ?;",
        (now_iso, trigger_id),
    )
    return get_trigger(tx, trigger_id)


def resume_trigger(tx: SqlWriteHandle, *, trigger_id: str, clock: Clock) -> TriggerRecord:
    """Resume paused/circuit-broken trigger, clearing `paused_reason` and `consecutive_failures`."""
    company = get_company(tx)
    if company.paused:
        raise ConflictError("company_paused", "Cannot resume trigger while company is paused.")
    current = get_trigger(tx, trigger_id)
    if current.status in {"cancelled", "fired"}:
        raise ConflictError(
            "trigger_terminal",
            f"Cannot resume trigger in terminal status '{current.status}'.",
        )
    agt = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?;", (current.owner_agent_id,))
    if agt is None or str(agt["status"]) == "retired":
        raise ConflictError(
            "agent_retired",
            f"Cannot resume trigger owned by retired or missing agent '{current.owner_agent_id}'.",
        )
    now = clock.now_utc()
    now_iso = format_utc(now)
    next_fire = current.next_fire_at
    if current.kind == "cron" and (next_fire is None or next_fire <= now_iso):
        next_fire = compute_next_cron_fire_for_trigger(current, now)
    tx.execute(
        "UPDATE triggers SET status = 'active', paused_reason = NULL, consecutive_failures = 0, "
        "next_fire_at = ?, version = version + 1, updated_at = ? WHERE trigger_id = ?;",
        (next_fire, now_iso, trigger_id),
    )
    return get_trigger(tx, trigger_id)


def cancel_trigger(tx: SqlWriteHandle, *, trigger_id: str, clock: Clock) -> TriggerRecord:
    """Cancel a trigger permanently."""
    _ = get_trigger(tx, trigger_id)
    now_iso = format_utc(clock.now_utc())
    tx.execute(
        "UPDATE triggers SET status = 'cancelled', next_fire_at = NULL, "
        "version = version + 1, updated_at = ? WHERE trigger_id = ?;",
        (now_iso, trigger_id),
    )
    return get_trigger(tx, trigger_id)


def delete_trigger(tx: SqlWriteHandle, *, trigger_id: str) -> None:
    """Delete a trigger row by ID."""
    if tx.fetchone(
        "SELECT 1 FROM trigger_inputs WHERE trigger_id=? AND delivered_task_id IS NULL LIMIT 1;",
        (trigger_id,),
    ):
        raise ConflictError("trigger_inputs_pending", "This trigger has undelivered inputs.")
    deleted = tx.execute("DELETE FROM triggers WHERE trigger_id = ?;", (trigger_id,))
    if deleted != 1:
        raise NotFoundError("trigger_not_found", f"Trigger '{trigger_id}' not found.")


def interval_seconds_for(trigger: TriggerRecord) -> int:
    """Compute deterministic cron cadence interval in seconds (default 6h for learning, 1h else)."""
    raw_interval = trigger.spec.get("interval_seconds")
    raw_min = trigger.pace_limits.get("min_interval_seconds")
    candidates: list[int] = []
    if isinstance(raw_interval, int) and not isinstance(raw_interval, bool) and raw_interval >= 60:
        candidates.append(raw_interval)
    if isinstance(raw_min, int) and not isinstance(raw_min, bool) and raw_min >= 60:
        candidates.append(raw_min)
    if candidates:
        return max(candidates)
    return 21_600 if trigger.is_learning_trigger else 3600


def has_new_learning_outcomes(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    trigger: TriggerRecord,
    agent_model_preference: str,
    clock: Clock,
) -> bool:
    """Run `$0` SQL pre-check for new outcomes in `(watermark_at, now()-60s]` or model change."""
    last_model = trigger.spec.get("last_seen_model_preference")
    if isinstance(last_model, str) and last_model != agent_model_preference:
        return True
    watermark = str(trigger.spec.get("watermark_at") or "1970-01-01T00:00:00.000000Z")
    window_end = format_utc(clock.now_utc() - timedelta(seconds=60))
    if window_end <= watermark:
        return False

    # NULL-safe exclusion scoped strictly to trigger.owner_agent_id for agent-owned outcomes!
    task_hit = handle.fetchone(
        "SELECT 1 AS hit FROM tasks "
        "WHERE owner_agent_id = ? AND ("
        "  (completed_at > ? AND completed_at <= ? "
        "   AND (trigger_id IS NOT ? OR reverted_at IS NOT NULL)) "
        "  OR (reverted_at > ? AND reverted_at <= ?)"
        ") LIMIT 1;",
        (
            trigger.owner_agent_id,
            watermark,
            window_end,
            trigger.trigger_id,
            watermark,
            window_end,
        ),
    )
    if task_hit is not None:
        return True
    prop_hit = handle.fetchone(
        "SELECT 1 AS hit FROM proposals WHERE resolved_at > ? AND resolved_at <= ? LIMIT 1;",
        (watermark, window_end),
    )
    if prop_hit is not None:
        return True
    ea_hit = handle.fetchone(
        "SELECT 1 AS hit FROM external_actions ea "
        "JOIN sessions s ON s.session_id = ea.session_id "
        "WHERE s.agent_id = ? AND ea.reconciled_at > ? AND ea.reconciled_at <= ? LIMIT 1;",
        (trigger.owner_agent_id, watermark, window_end),
    )
    if ea_hit is not None:
        return True
    fnd_hit = handle.fetchone(
        "SELECT 1 AS hit FROM findings WHERE resolved_at > ? AND resolved_at <= ? LIMIT 1;",
        (watermark, window_end),
    )
    if fnd_hit is not None:
        return True
    steer_hit = handle.fetchone(
        "SELECT 1 AS hit FROM session_events se "
        "JOIN sessions s ON s.session_id = se.session_id "
        "WHERE s.agent_id = ? AND se.event_type = 'turn_input' "
        "AND se.provenance = 'human_judgment' "
        "AND COALESCE(se.input_kind, 'direct') <> 'carried_forward' "
        "AND se.created_at > ? AND se.created_at <= ? LIMIT 1;",
        (trigger.owner_agent_id, watermark, window_end),
    )
    return steer_hit is not None


def check_and_trip_circuit_breaker(
    tx: SqlWriteHandle,
    *,
    trigger_id: str,
    clock: Clock,
    max_failures: int = _DEFAULT_MAX_CONSECUTIVE_FAILURES,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> bool:
    """Pause trigger with `paused_reason` & deduplicated anomaly finding on breaker trip."""
    trig = get_trigger(tx, trigger_id)
    if trig.status == "active" and trig.consecutive_failures >= max_failures:
        now_iso = format_utc(clock.now_utc())
        reason = f"circuit_breaker:{trig.consecutive_failures}_failures"
        tx.execute(
            "UPDATE triggers SET status = 'paused', paused_reason = ?, "
            "version = version + 1, updated_at = ? WHERE trigger_id = ?;",
            (reason, now_iso, trigger_id),
        )
        dedupe_key = f"trigger_circuit_breaker:{trigger_id}"
        existing = tx.fetchone(
            "SELECT finding_id FROM findings WHERE dedupe_key = ? AND status = 'open' LIMIT 1;",
            (dedupe_key,),
        )
        if existing is None:
            summary = (
                f"Trigger '{trigger_id}' paused automatically after "
                f"{trig.consecutive_failures} consecutive failures ({reason})."
            )
            tx.execute(
                "INSERT INTO findings ("
                "finding_id, kind, dedupe_key, title, summary, evidence_refs_json, "
                "status, created_at, updated_at"
                ") VALUES (?, 'anomaly', ?, ?, ?, ?, 'open', ?, ?);",
                (
                    id_generator("finding"),
                    dedupe_key,
                    f"Trigger circuit breaker tripped ({trigger_id})",
                    summary,
                    canonical_json_dumps([trigger_id]),
                    now_iso,
                    now_iso,
                ),
            )
        return True
    return False


def record_trigger_failure_and_maybe_trip(
    tx: SqlWriteHandle,
    *,
    trigger_id: str,
    clock: Clock,
    max_failures: int = _DEFAULT_MAX_CONSECUTIVE_FAILURES,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> bool:
    """Increment `consecutive_failures` and trip the trigger circuit breaker when reached."""
    now_iso = format_utc(clock.now_utc())
    updated = tx.execute(
        "UPDATE triggers SET consecutive_failures = consecutive_failures + 1, "
        "updated_at = ? WHERE trigger_id = ?;",
        (now_iso, trigger_id),
    )
    if updated == 0:
        return False
    return check_and_trip_circuit_breaker(
        tx,
        trigger_id=trigger_id,
        clock=clock,
        max_failures=max_failures,
        id_generator=id_generator,
    )


def reset_learning_deferral_counter(
    tx: SqlWriteHandle,
    *,
    trigger_id: str,
    clock: Clock,
) -> None:
    """Reset `consecutive_deferred_days` once a promoted learning session is claimed/completed."""
    trig = get_trigger(tx, trigger_id)
    raw_consec = trig.spec.get("consecutive_deferred_days")
    if isinstance(raw_consec, int) and not isinstance(raw_consec, bool) and raw_consec > 0:
        spec = dict(trig.spec)
        spec["consecutive_deferred_days"] = 0
        tx.execute(
            "UPDATE triggers SET spec_json = ?, version = version + 1, updated_at = ? "
            "WHERE trigger_id = ?;",
            (
                _encode_trigger_mapping(spec, field_name="spec"),
                format_utc(clock.now_utc()),
                trigger_id,
            ),
        )


def evaluate_p3_learning_lane_and_deferral(
    tx: SqlWriteHandle,
    *,
    trigger: TriggerRecord,
    clock: Clock,
) -> tuple[PriorityLane, str | None]:
    """Check `learning_budget_cutoff_bps` deferral & >=3-day anti-starvation lane promotion."""
    company = get_company(tx)
    now = clock.now_utc()
    day_str = utc_date_str(now)
    win = get_budget_window(
        tx,
        period_kind="daily",
        window_date=day_str,
        scope_kind="operating",
        scope_ref="",
    )
    cutoff_bps = company.policy.learning_bounds.learning_budget_cutoff_bps
    cutoff_micros = (company.policy.daily_budget_micros * cutoff_bps) // 10_000
    spec = dict(trigger.spec)
    raw_consec = spec.get("consecutive_deferred_days")
    consec = raw_consec if isinstance(raw_consec, int) and not isinstance(raw_consec, bool) else 0
    if win.spent_micros >= cutoff_micros and company.policy.daily_budget_micros > 0:
        if spec.get("last_deferred_date") != day_str:
            consec += 1
            spec["consecutive_deferred_days"] = consec
            spec["last_deferred_date"] = day_str
            tx.execute(
                "UPDATE triggers SET spec_json = ?, version = version + 1, updated_at = ? "
                "WHERE trigger_id = ?;",
                (
                    _encode_trigger_mapping(spec, field_name="spec"),
                    format_utc(now),
                    trigger.trigger_id,
                ),
            )
        next_lane: PriorityLane = 2 if consec >= 3 else 3
        return next_lane, format_utc(next_utc_midnight(now))

    # Preserve `consecutive_deferred_days` until the promoted session is actually claimed/completed!
    lane: PriorityLane = 2 if consec >= 3 else 3
    return lane, None


def compute_next_cron_fire_for_trigger(trigger: TriggerRecord, now: datetime) -> str:
    """Compute the next canonical UTC fire timestamp honoring `spec.cron`, `timezone`, and pace."""
    return _compute_next_cron_from_spec(
        spec=trigger.spec,
        pace_limits=trigger.pace_limits,
        is_learning=trigger.is_learning_trigger,
        now=now,
    )


def current_fires_today(trigger: TriggerRecord, day_str: str) -> int:
    """Return trigger fire count for UTC calendar day `day_str`."""
    return trigger.fires_today if trigger.fires_window_date == day_str else 0


def resolve_max_fires_per_day(
    trigger: TriggerRecord,
    *,
    default_learning_max: int,
) -> int | None:
    """Resolve effective daily fire cap (`None` if uncapped)."""
    raw = trigger.pace_limits.get("max_fires_per_day")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    if trigger.is_learning_trigger:
        return max(1, default_learning_max)
    return None


def resolve_min_interval_seconds(trigger: TriggerRecord) -> int | None:
    """Resolve configured `pace_limits.min_interval_seconds` (`None` if unset/non-positive)."""
    raw = trigger.pace_limits.get("min_interval_seconds")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None


def compute_next_cron_fire_on_or_after_utc_day(trigger: TriggerRecord, now: datetime) -> str:
    """Compute next eligible cron fire on or after the next UTC midnight while respecting pace."""
    return _compute_next_cron_on_or_after_utc_day_spec(
        spec=trigger.spec,
        pace_limits=trigger.pace_limits,
        is_learning=trigger.is_learning_trigger,
        now=now,
    )


def _parse_trigger_kind(raw: str) -> TriggerKind:
    if raw == "cron":
        return "cron"
    if raw == "event":
        return "event"
    return "timer"


def _parse_trigger_status(raw: str) -> TriggerStatus:
    if raw == "paused":
        return "paused"
    if raw == "fired":
        return "fired"
    if raw == "cancelled":
        return "cancelled"
    return "active"


def _row_to_trigger(row: Mapping[str, str | int | float | bytes | None]) -> TriggerRecord:
    lane_raw = int(row["priority_lane"] or 2)
    lane: PriorityLane = 1 if lane_raw == 1 else (3 if lane_raw == 3 else 2)
    spec_loaded = _decode_trigger_mapping(row["spec_json"])
    pace_loaded = _decode_trigger_mapping(row["pace_limits_json"])
    return TriggerRecord(
        trigger_id=str(row["trigger_id"]),
        owner_agent_id=str(row["owner_agent_id"]),
        connector_id=str(row["connector_id"]) if row["connector_id"] is not None else None,
        priority_lane=lane,
        kind=_parse_trigger_kind(str(row["kind"])),
        spec=spec_loaded,
        pace_limits=pace_loaded,
        fires_today=int(row["fires_today"] or 0),
        fires_window_date=(
            str(row["fires_window_date"]) if row["fires_window_date"] is not None else None
        ),
        consecutive_failures=int(row["consecutive_failures"] or 0),
        status=_parse_trigger_status(str(row["status"])),
        paused_reason=str(row["paused_reason"]) if row["paused_reason"] is not None else None,
        coalesced_since=str(row["coalesced_since"]) if row["coalesced_since"] is not None else None,
        next_fire_at=str(row["next_fire_at"]) if row["next_fire_at"] is not None else None,
        last_fired_at=str(row["last_fired_at"]) if row["last_fired_at"] is not None else None,
        version=int(row["version"] or 1),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )
