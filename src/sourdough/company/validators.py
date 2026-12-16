"""Leaf L2 validation, policy parsing, JSON/SQL guard helpers, and cancellation shielding."""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Final, Literal, get_args

from cronsim import CronSim, CronSimError
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic import ValidationError as PydanticValidationError

from sourdough.domain.clock import parse_utc
from sourdough.domain.errors import (
    ConflictError,
    ForbiddenError,
    InvariantError,
    NotFoundError,
    PolicyDeniedError,
    ValidationError,
    format_pydantic_errors,
)
from sourdough.domain.ids import SLUG_PATTERN
from sourdough.domain.policy import (
    auth_injection_to_dict,
    canonical_ascii_host,
    has_ascii_ctl,
    normalize_http_path,
    parse_auth_injection,
    parse_rate_limit_policy,
)
from sourdough.domain.types import (
    ActionRisk,
    AgentStatus,
    BasicAuth,
    CompanyPolicy,
    ConnectorKind,
    ConnectorOperationRule,
    ConnectorRateLimitPolicy,
    FindingSeverity,
    FindingStatus,
    HarnessKind,
    HeaderAuth,
    SecretScope,
    TriggerKind,
    validate_glob_sequence,
)

if TYPE_CHECKING:
    from collections.abc import Coroutine, Sequence

    from sourdough.domain.types import TaskMode
    from sourdough.platform.db import ReadSqlTx, SqlTx
    from sourdough.platform.secrets import SecretScrubber

VALID_HARNESSES: Final[frozenset[str]] = frozenset(get_args(HarnessKind))
VALID_AGENT_STATUSES: Final[frozenset[str]] = frozenset(get_args(AgentStatus))
VALID_SECRET_SCOPES: Final[frozenset[str]] = frozenset(get_args(SecretScope))
VALID_CONNECTOR_KINDS: Final[frozenset[str]] = frozenset(get_args(ConnectorKind))
VALID_TRIGGER_KINDS: Final[frozenset[str]] = frozenset(get_args(TriggerKind))
VALID_FINDING_STATUSES: Final[frozenset[str]] = frozenset(get_args(FindingStatus))
VALID_FINDING_SEVERITIES: Final[frozenset[str]] = frozenset(get_args(FindingSeverity))
HTTP_METHOD_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{2,16}\Z")
HEX_40_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40}\Z")
MAX_JSON_DEPTH: Final[int] = 64
CRASH_COST_BASIS_SQL: Final[str] = (
    "CASE WHEN cost_micros IS NULL THEN 'unknown_killed' "
    "WHEN cost_basis = 'exact_proxy' THEN 'partial_proxy' "
    "WHEN cost_basis = 'harness_reported' THEN 'unknown_killed' "
    "ELSE cost_basis END"
)
NonNegInt = Annotated[int, Field(ge=0)]
TaskPriority = Annotated[int, Field(ge=1, le=3)]


class StrictModel(BaseModel):
    """Base frozen, extra-forbidding, strict, finite-number Pydantic v2 model."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)


def require_non_blank(value: str) -> str:
    """Reject blank or whitespace-only strings inside Pydantic validators."""
    if not value.strip():
        raise ValueError("Field must be a non-empty string.")
    return value


def strip_if_str(value: object) -> object:
    """Strip surrounding whitespace when `value` is a `str`, otherwise return unchanged."""
    return value.strip() if isinstance(value, str) else value


class TriggerTaskTemplate(StrictModel):
    """Validated task template embedded inside a cron/timer trigger."""

    title: str
    instructions: str | None = None
    mode: Literal["standard", "blind_research"] | None = None
    priority: TaskPriority | None = None

    @field_validator("mode", mode="before")
    @classmethod
    def _v_mode(cls, value: object) -> object:
        return strip_if_str(value)

    @field_validator("title")
    @classmethod
    def _v_title(cls, value: str) -> str:
        return require_non_blank(value)


def _reject_non_finite(token: str) -> object:
    raise ValueError(f"Non-finite JSON constant rejected: {token!r}")


def _parse_finite_float(raw: str) -> float:
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"Non-finite float literal rejected: {raw!r}")
    return val


def check_json_depth(value: object, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Iteratively reject JSON payloads nested deeper than `max_depth`."""
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        cur, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"JSON nesting depth exceeds {max_depth}.")
        if isinstance(cur, dict):
            stack.extend((v, depth + 1) for v in cur.values())
        elif isinstance(cur, list):
            stack.extend((item, depth + 1) for item in cur)


def parse_finite_json(raw: bytes, *, max_depth: int = MAX_JSON_DEPTH) -> object:
    """Decode UTF-8 bytes as strictly finite, depth-bounded JSON (raises ValueError/JSON error)."""
    parsed = json.loads(
        raw.decode("utf-8"),
        parse_constant=_reject_non_finite,
        parse_float=_parse_finite_float,
    )
    check_json_depth(parsed, max_depth=max_depth)
    return parsed


async def await_shielded[T](
    awaitable: Coroutine[object, object, T] | asyncio.Future[T],
) -> tuple[T, bool]:
    """Run `awaitable` shielded from outer cancellation, returning `(result, cancelled)`."""
    task: asyncio.Future[T] = (
        awaitable if isinstance(awaitable, asyncio.Future) else asyncio.create_task(awaitable)
    )
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    return task.result(), cancelled


def assert_no_inflight_task_work_tx(
    tx: ReadSqlTx, *, task_id: str, pending_merge_id: object, verb: str
) -> None:
    """Fail closed if `task_id` has an unrecovered merge, executing egress, or pending fulfill."""
    if pending_merge_id is not None:
        raise ConflictError(
            "merge_in_flight", f"Cannot {verb} while task has an unrecovered pending merge."
        )
    if tx.fetchone(
        "SELECT 1 FROM external_actions WHERE task_id = ? AND status = 'executing'", (task_id,)
    ):
        raise ConflictError(
            "external_action_executing",
            f"Cannot {verb} while an external action is executing.",
        )
    if tx.fetchone(
        "SELECT 1 FROM proposals WHERE task_id = ? AND fulfillment_status = 'pending'", (task_id,)
    ):
        raise ConflictError(
            "proposal_fulfillment_in_flight",
            f"Cannot {verb} while a proposal fulfillment is in flight.",
        )


def supersede_task_proposals_and_held_actions_tx(
    tx: SqlTx, *, task_id: str, now: str, exclude_proposal_id: str | None = None
) -> None:
    """Supersede pending non-unknown proposals and cancel held external actions for `task_id`."""
    if exclude_proposal_id is None:
        tx.execute(
            "UPDATE proposals SET status = 'superseded', resolved_at = ? "
            "WHERE task_id = ? AND status = 'pending' AND NOT EXISTS ("
            "  SELECT 1 FROM external_actions ea "
            "  WHERE ea.external_action_id = proposals.external_action_id "
            "  AND ea.status = 'unknown'"
            ")",
            (now, task_id),
        )
    else:
        tx.execute(
            "UPDATE proposals SET status = 'superseded', resolved_at = ? "
            "WHERE task_id = ? AND proposal_id != ? AND status = 'pending' AND NOT EXISTS ("
            "  SELECT 1 FROM external_actions ea "
            "  WHERE ea.external_action_id = proposals.external_action_id "
            "  AND ea.status = 'unknown'"
            ")",
            (now, task_id, exclude_proposal_id),
        )
    tx.execute(
        "UPDATE external_actions SET status = 'cancelled', updated_at = ? "
        "WHERE task_id = ? AND status = 'held'",
        (now, task_id),
    )


def require_company_row(tx: ReadSqlTx) -> dict[str, object]:
    """Fetch the singleton company row or fail closed with `404 company_not_initialized`."""
    row = tx.fetchone("SELECT * FROM company WHERE singleton_slot = 1")
    if row is None:
        raise NotFoundError("company_not_initialized", "Company has not been initialized.")
    return row


def count_open_children_tx(tx: ReadSqlTx, task_id: str) -> int:
    """Count non-terminal child tasks belonging to `task_id`."""
    return tx.fetch_int(
        "SELECT COUNT(*) FROM tasks WHERE parent_task_id = ? "
        "AND status IN ('queued','running','waiting_children','blocked_proposal')",
        (task_id,),
    )


def require_running_worker_tx(
    tx: ReadSqlTx,
    *,
    session_id: str,
    task_id: str,
    agent_id: str,
    expected_mode: TaskMode | None = None,
    forbid_review: bool = False,
    missing_as_not_found: bool = True,
) -> dict[str, object]:
    """Verify active agent, running owned task, and running owned session; return task row."""
    ag = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?", (agent_id,))
    if ag is None:
        if missing_as_not_found:
            raise NotFoundError("agent_not_found", f"Agent not found: {agent_id}")
        raise ConflictError("agent_not_active", "Agent is not active.")
    if str(ag["status"]) != "active":
        raise ConflictError("agent_not_active", "Agent is not active.")
    task = tx.fetchone(
        "SELECT agent_id, mode, status, priority, depth FROM tasks WHERE task_id = ?",
        (task_id,),
    )
    if task is None:
        if missing_as_not_found:
            raise NotFoundError("task_not_found", f"Task not found: {task_id}")
        raise ConflictError("task_not_running", "Task is not running.")
    if forbid_review and str(task["mode"]) == "review":
        raise ForbiddenError("review_egress_forbidden", "Review tasks cannot call connectors.")
    if (
        str(task["status"]) != "running"
        or str(task["agent_id"]) != agent_id
        or (expected_mode is not None and str(task["mode"]) != expected_mode)
    ):
        raise ConflictError("task_not_running", "Task is not running.")
    ses = tx.fetchone(
        "SELECT task_id, agent_id, mode, status FROM sessions WHERE session_id = ?",
        (session_id,),
    )
    if (
        ses is None
        or str(ses["status"]) != "running"
        or str(ses["task_id"]) != task_id
        or str(ses["agent_id"]) != agent_id
    ):
        raise ConflictError("session_not_running", "Session is not actively running.")
    if forbid_review and str(ses["mode"]) == "review":
        raise ForbiddenError("review_egress_forbidden", "Review sessions cannot call egress.")
    return task


def scrub_json_value(scrubber: SecretScrubber, value: object) -> object:
    """Recursively scrub all strings and dict keys BEFORE JSON serialization."""
    if isinstance(value, str):
        return scrubber.scrub_text(value)
    if isinstance(value, dict):
        return {
            scrubber.scrub_text(str(k)): scrub_json_value(scrubber, v) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [scrub_json_value(scrubber, item) for item in value]
    return value


def policy_from_mapping(data: Mapping[str, object] | None) -> CompanyPolicy:
    """Strictly parse and validate `CompanyPolicy` via Pydantic v2 (fail-closed on typos)."""
    if not data:
        return CompanyPolicy()
    try:
        return CompanyPolicy.model_validate(dict(data))
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_policy", f"Invalid policy configuration: {format_pydantic_errors(exc)}"
        ) from exc


def policy_to_json(policy: CompanyPolicy) -> str:
    """Serialize `CompanyPolicy` canonically to JSON."""
    return json.dumps(policy.model_dump(mode="json"), sort_keys=True)


def validate_slug(slug: str, label: str) -> str:
    """Validate lowercase slug format."""
    clean = slug.strip()
    if not SLUG_PATTERN.fullmatch(clean):
        raise ValidationError("invalid_slug", f"Invalid {label} slug: {slug!r}")
    return clean


def require_row(row: dict[str, object] | None, label: str) -> dict[str, object]:
    """Fail closed if an expected persisted SQLite row is unexpectedly missing."""
    if row is None:
        raise InvariantError("missing_persisted_row", f"Expected persisted {label} row.")
    return row


def validate_page_bounds(
    limit: int, offset: int, *, max_limit: int = 1_000, max_offset: int = 100_000
) -> tuple[int, int]:
    """Validate integer pagination bounds failing closed on bools, negatives, or overflows."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= max_limit):
        raise ValidationError("invalid_limit", f"limit must be int in 1..{max_limit}.")
    if isinstance(offset, bool) or not isinstance(offset, int) or not (0 <= offset <= max_offset):
        raise ValidationError("invalid_offset", f"offset must be int in 0..{max_offset}.")
    return limit, offset


_CRON_ANCHOR_UTC: Final[datetime] = datetime(2023, 12, 31, 23, 59, tzinfo=UTC)
_CRON_CYCLE_YEARS: Final[int] = 29


def _collect_cron_day_slots(min_expr: str, hour_expr: str) -> list[int]:
    it = CronSim(f"{min_expr} {hour_expr} * * *", _CRON_ANCHOR_UTC)
    slots: list[int] = []
    for dt in it:
        if dt.year != 2024 or dt.month != 1 or dt.day != 1:
            break
        slots.append(dt.hour * 60 + dt.minute)
    return slots


def _min_cron_day_gap(dom_expr: str, mon_expr: str, dow_expr: str) -> int | None:
    it = CronSim(f"0 0 {dom_expr} {mon_expr} {dow_expr}", _CRON_ANCHOR_UTC)
    prev = next(it, None)
    if prev is None:
        return None
    end_year = prev.year + _CRON_CYCLE_YEARS
    min_gap: int | None = None
    for cur in it:
        if cur.year > end_year:
            break
        gap = (cur.date() - prev.date()).days
        if min_gap is None or gap < min_gap:
            min_gap = gap
            if min_gap == 1:
                return 1
        prev = cur
    return min_gap


def validate_cron_min_interval(expr: str, min_interval_seconds: int) -> None:
    """Validate 5-field Vixie cron via `cronsim` and enforce exact calendar-aware cadence."""
    clean = expr.strip()
    parts = clean.split()
    if not clean or len(clean) > 256 or len(parts) != 5:
        raise ValidationError("invalid_schedule", f"Expected 5-field cron expression: {expr!r}")
    try:
        full_it = CronSim(clean, _CRON_ANCHOR_UTC)
        if next(full_it, None) is None:
            raise ValidationError("invalid_schedule", f"Cron never fires: {expr!r}")
        slots = _collect_cron_day_slots(parts[0], parts[1])
        min_day_gap = _min_cron_day_gap(parts[2], parts[3], parts[4])
    except CronSimError as exc:
        raise ValidationError(
            "invalid_schedule", f"Invalid cron expression {expr!r}: {exc}"
        ) from exc
    if not slots:
        raise ValidationError("invalid_schedule", f"Cron has no daily slots: {expr!r}")
    gaps_min = [b - a for a, b in itertools.pairwise(slots)]
    if min_day_gap is not None:
        gaps_min.append(min_day_gap * 1440 - slots[-1] + slots[0])
    if not gaps_min:
        raise ValidationError(
            "invalid_schedule", f"Cron expression never repeats within calendar cycle: {expr!r}"
        )
    min_gap_s = min(gaps_min) * 60
    if min_gap_s < min_interval_seconds:
        raise ValidationError(
            "trigger_interval_too_short",
            f"Cron cadence ({min_gap_s}s) is below policy min {min_interval_seconds}s.",
        )


def validate_timer_schedule(
    schedule_expr: str, next_fire_at: str, now_utc: datetime, min_interval_seconds: int
) -> None:
    """Validate one-shot timer timestamp equality and minimum lead time."""
    try:
        sched_dt = parse_utc(schedule_expr)
        fire_dt = parse_utc(next_fire_at)
    except ValueError as exc:
        raise ValidationError("invalid_schedule", "Timer schedule must be UTC ISO-8601.") from exc
    if sched_dt != fire_dt:
        raise ValidationError(
            "invalid_schedule", "Timer schedule_expr must match next_fire_at timestamp."
        )
    if fire_dt < now_utc + timedelta(seconds=min_interval_seconds):
        raise ValidationError(
            "trigger_interval_too_short",
            f"Timer next_fire_at must be at least {min_interval_seconds}s in the future.",
        )


def validate_precheck_cmd(precheck_cmd: object) -> list[str] | None:
    """Validate an explicit argv list (`shell=False`) for trigger pre-checks."""
    if precheck_cmd is None:
        return None
    if isinstance(precheck_cmd, (str, bytes)) or not isinstance(precheck_cmd, (list, tuple)):
        raise ValidationError("invalid_precheck_cmd", "precheck_cmd must be an argv list.")
    if not precheck_cmd or not all(
        isinstance(a, str) and a and "\x00" not in a for a in precheck_cmd
    ):
        raise ValidationError(
            "invalid_precheck_cmd", "precheck_cmd requires non-empty NUL-free str."
        )
    if not precheck_cmd[0].strip():
        raise ValidationError("invalid_precheck_cmd", "precheck_cmd executable cannot be blank.")
    return list(precheck_cmd)


def validate_str_list(raw: object, label: str, *, allow_empty: bool = False) -> list[str]:
    """Validate a sequence of non-blank strings."""
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ValidationError("invalid_connector", f"{label} must be a sequence of strings.")
    out = [x.strip() for x in raw if isinstance(x, str) and x.strip()]
    if len(out) != len(raw) or (not allow_empty and not out):
        raise ValidationError("invalid_connector", f"{label} requires non-blank string entries.")
    return out


def _validate_single_host(raw: str) -> str:
    try:
        return canonical_ascii_host(raw)
    except ValidationError as exc:
        raise ValidationError("invalid_connector_host", exc.message) from exc


def validate_allowed_hosts(raw: Sequence[str]) -> list[str]:
    """Validate connector `allowed_hosts` entries as clean canonical hostnames or IPs."""
    return [_validate_single_host(h) for h in validate_str_list(raw, "allowed_hosts")]


def validate_connector_path_glob(raw_path: str) -> str:
    """Validate a connector HTTP path glob, rejecting fragments, backslashes, and traversal."""
    p = raw_path.strip()
    if (
        not p.startswith("/")
        or has_ascii_ctl(p)
        or any(c.isspace() for c in p)
        or any(ch in p for ch in ("#", "\\", "\x00"))
        or ".." in p.split("/")
    ):
        raise ValidationError(
            "invalid_connector_path", f"Invalid connector path glob: {raw_path!r}"
        )
    normalize_http_path(p.replace("*", "x").replace("?", "x"))
    return p


class _OperationRuleModel(StrictModel):
    action_risk: ActionRisk
    requires_approval: bool = False
    methods: list[str] | None = None
    path_globs: list[str] | None = None
    tool_names: list[str] | None = None
    amount_field: str | None = None

    @field_validator("methods", mode="before")
    @classmethod
    def _check_methods(cls, value: object) -> list[str]:
        try:
            cleaned = validate_str_list(value, "rule.methods", allow_empty=True)
        except ValidationError as exc:
            raise ValueError(exc.message) from exc
        out: list[str] = []
        for m in cleaned:
            upper = m.upper()
            if not HTTP_METHOD_RE.fullmatch(upper):
                raise ValueError("Invalid HTTP method in rule.methods.")
            out.append(upper)
        return out

    @field_validator("path_globs", mode="before")
    @classmethod
    def _check_path_globs(cls, value: object) -> list[str]:
        try:
            return [
                validate_connector_path_glob(p)
                for p in validate_str_list(value, "rule.path_globs", allow_empty=True)
            ]
        except ValidationError as exc:
            raise ValueError(exc.message) from exc

    @field_validator("tool_names", mode="before")
    @classmethod
    def _check_tool_names(cls, value: object) -> list[str]:
        try:
            return validate_str_list(value, "rule.tool_names", allow_empty=True)
        except ValidationError as exc:
            raise ValueError(exc.message) from exc

    @field_validator("amount_field")
    @classmethod
    def _check_amount_field(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or has_ascii_ctl(value)):
            raise ValueError("rule.amount_field must be None or non-blank str.")
        return value


def validate_operation_rules(rules: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Validate server-owned connector operation classification rules via Pydantic v2."""
    out: list[dict[str, object]] = []
    for idx, rule in enumerate(rules):
        if not isinstance(rule, Mapping):
            raise ValidationError("invalid_connector_rule", f"Rule #{idx} must be an object.")
        try:
            parsed = _OperationRuleModel.model_validate(dict(rule))
        except PydanticValidationError as exc:
            raise ValidationError(
                "invalid_connector_rule", f"Rule #{idx}: {format_pydantic_errors(exc)}"
            ) from exc
        out.append(parsed.model_dump(exclude_none=True))
    return out


def parse_operation_rules(raw_json: str) -> tuple[ConnectorOperationRule, ...]:
    """Parse stored connector `operation_rules_json` via canonical `_OperationRuleModel`."""
    try:
        raw = json.loads(raw_json)
    except (TypeError, ValueError) as exc:
        raise InvariantError(
            "corrupt_operation_rules", "Stored connector operation_rules_json is malformed JSON."
        ) from exc
    if not isinstance(raw, list):
        raise InvariantError(
            "corrupt_operation_rules", "Stored connector operation_rules_json must be a JSON list."
        )
    out: list[ConnectorOperationRule] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise InvariantError(
                "corrupt_operation_rules",
                f"Stored connector operation rule #{idx} must be a JSON object.",
            )
        try:
            m = _OperationRuleModel.model_validate(item)
        except PydanticValidationError as exc:
            raise InvariantError(
                "corrupt_operation_rules",
                f"Stored connector operation rule #{idx} is invalid: {format_pydantic_errors(exc)}",
            ) from exc
        out.append(
            ConnectorOperationRule(
                action_risk=m.action_risk,
                requires_approval=m.requires_approval,
                methods=tuple(m.methods or ()),
                path_globs=tuple(m.path_globs or ()),
                tool_names=tuple(m.tool_names or ()),
                amount_field=m.amount_field.strip() if m.amount_field else None,
            )
        )
    return tuple(out)


def validate_rate_limit_policy(raw: Mapping[str, object] | None) -> dict[str, object]:
    """Validate optional connector `rate_limit_policy` into canonical JSON-ready dict form."""
    parsed = parse_rate_limit_policy(raw)
    return {} if parsed is None else parsed.model_dump(mode="json")


def parse_stored_rate_limit_policy(raw_json: str) -> ConnectorRateLimitPolicy | None:
    """Parse stored connector `rate_limit_policy_json` failing closed on corrupt JSON/schema."""
    try:
        raw = json.loads(raw_json)
    except (TypeError, ValueError) as exc:
        raise InvariantError(
            "corrupt_rate_limit_policy", "Stored connector rate_limit_policy_json is invalid JSON."
        ) from exc
    if not isinstance(raw, dict):
        raise InvariantError(
            "corrupt_rate_limit_policy",
            "Stored connector rate_limit_policy_json must be an object.",
        )
    if not raw:
        return None
    try:
        return parse_rate_limit_policy(raw)
    except ValidationError as exc:
        raise InvariantError("corrupt_rate_limit_policy", exc.message) from exc


def validate_allowed_connectors(slugs: Sequence[str] | None) -> list[str] | None:
    """Validate optional per-agent connector slug allowlist (`None`=all, `[]`=none)."""
    if slugs is None:
        return None
    if isinstance(slugs, (str, bytes)):
        raise ValidationError(
            "invalid_allowed_connectors", "allowed_connectors must be a sequence of slugs."
        )
    cleaned: set[str] = set()
    for item in slugs:
        if not isinstance(item, str):
            raise ValidationError(
                "invalid_allowed_connectors", "Each allowed connector slug must be a string."
            )
        cleaned.add(validate_slug(item, "connector"))
    if len(cleaned) > 128:
        raise ValidationError(
            "invalid_allowed_connectors", "allowed_connectors cannot exceed 128 slugs."
        )
    return sorted(cleaned)


def parse_agent_allowed_connectors(raw_json: object) -> frozenset[str] | None:
    """Parse stored `agents.allowed_connectors_json` failing closed on corrupt JSON/items."""
    if raw_json is None:
        return None
    if not isinstance(raw_json, str):
        raise InvariantError(
            "corrupt_allowed_connectors", "Stored agent allowed_connectors_json must be text."
        )
    try:
        parsed = json.loads(raw_json)
    except ValueError as exc:
        raise InvariantError(
            "corrupt_allowed_connectors", "Stored agent allowed_connectors_json is invalid JSON."
        ) from exc
    if not isinstance(parsed, list):
        raise InvariantError(
            "corrupt_allowed_connectors", "Stored agent allowed_connectors_json must be a list."
        )
    out: set[str] = set()
    for item in parsed:
        if not isinstance(item, str) or not SLUG_PATTERN.fullmatch(item):
            raise InvariantError(
                "corrupt_allowed_connectors",
                "Stored agent allowed_connectors_json contains an invalid connector slug.",
            )
        out.add(item)
    return frozenset(out)


def assert_agent_connector_allowed_tx(tx: ReadSqlTx, *, agent_id: str, connector_slug: str) -> None:
    """Fail closed (`403`) when an agent's connector allowlist excludes `connector_slug`."""
    row = tx.fetchone("SELECT allowed_connectors_json FROM agents WHERE agent_id = ?", (agent_id,))
    if row is None:
        raise NotFoundError("agent_not_found", f"Agent not found: {agent_id}")
    allowed = parse_agent_allowed_connectors(row["allowed_connectors_json"])
    if allowed is not None and connector_slug not in allowed:
        raise PolicyDeniedError(
            "connector_not_permitted_for_agent",
            f"Agent {agent_id} is not permitted to call connector {connector_slug!r}.",
        )


def validate_auth_injection(
    auth: Mapping[str, object] | None, *, has_secret: bool, scrubber: SecretScrubber
) -> dict[str, object]:
    """Validate per-kind connector `auth_injection` via canonical `domain/policy.py` parser."""
    if not auth:
        return {}
    if not has_secret:
        raise ValidationError("invalid_auth_injection", "auth_injection requires active secret_id.")
    parsed = parse_auth_injection(auth)
    if isinstance(parsed, BasicAuth) and scrubber.contains_secret(parsed.username):
        raise ValidationError("invalid_auth_injection", "Invalid Basic auth username.")
    if isinstance(parsed, HeaderAuth) and parsed.prefix and scrubber.contains_secret(parsed.prefix):
        raise ValidationError("invalid_auth_injection", "Invalid auth header prefix.")
    return auth_injection_to_dict(parsed)


__all__ = (
    "CRASH_COST_BASIS_SQL",
    "HEX_40_RE",
    "HTTP_METHOD_RE",
    "MAX_JSON_DEPTH",
    "VALID_AGENT_STATUSES",
    "VALID_CONNECTOR_KINDS",
    "VALID_FINDING_SEVERITIES",
    "VALID_FINDING_STATUSES",
    "VALID_HARNESSES",
    "VALID_SECRET_SCOPES",
    "VALID_TRIGGER_KINDS",
    "NonNegInt",
    "StrictModel",
    "TaskPriority",
    "TriggerTaskTemplate",
    "assert_agent_connector_allowed_tx",
    "assert_no_inflight_task_work_tx",
    "await_shielded",
    "check_json_depth",
    "count_open_children_tx",
    "parse_agent_allowed_connectors",
    "parse_finite_json",
    "parse_operation_rules",
    "parse_stored_rate_limit_policy",
    "policy_from_mapping",
    "policy_to_json",
    "require_company_row",
    "require_non_blank",
    "require_row",
    "require_running_worker_tx",
    "scrub_json_value",
    "strip_if_str",
    "supersede_task_proposals_and_held_actions_tx",
    "validate_allowed_connectors",
    "validate_allowed_hosts",
    "validate_auth_injection",
    "validate_connector_path_glob",
    "validate_cron_min_interval",
    "validate_glob_sequence",
    "validate_operation_rules",
    "validate_page_bounds",
    "validate_precheck_cmd",
    "validate_rate_limit_policy",
    "validate_slug",
    "validate_str_list",
    "validate_timer_schedule",
)
