"""Pure dataclasses, budget-fitting math, and unpaired-tool-call helpers for `SessionRunner`."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final, Literal, Protocol

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.clock import (
    Clock,
    format_utc,
    next_utc_midnight,
    next_utc_month_start,
    utc_date_str,
    utc_month_start_str,
)
from sourdough.foundation.ports import LlmGateway, LlmRequest, LlmToolCall, ToolContext
from sourdough.foundation.types import (
    AgentPolicy,
    CompanyPolicy,
    JsonObject,
    JsonValue,
    LlmAdapterKind,
    is_cli_adapter_kind,
)
from sourdough.security.budget import get_budget_window

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sourdough.platform.db.runtime import SqlWriteHandle
    from sourdough.runtime.session_store import SessionEventRecord, SessionRecord
    from sourdough.runtime.trigger_inputs import InputBatch

SessionYieldKind = Literal[
    "completed",
    "waiting_proposal",
    "waiting_async",
    "paused",
    "budget_exhausted",
    "contention_backoff",
    "failed",
    "rolled_over",
]

type TaskCompletionRecovery = Callable[[SessionRecord, str, str], Awaitable[bool]]
type PostCommitTeardownHook = Callable[[str], Awaitable[None]]
type ApprovedExternalDispatcher = Callable[
    [ToolContext, str, str, JsonObject], Awaitable[JsonObject]
]


class CompanyLifecycleSink(Protocol):
    """L4 company-owned state transitions injected downward into L3 `SessionRunner`."""

    def mark_task_waiting_human(
        self,
        tx: SqlWriteHandle,
        *,
        task_id: str,
        clock: Clock,
    ) -> None:
        """Park `task_id` in `waiting_human` inside the caller's write transaction."""

    def cancel_p3_task(
        self,
        tx: SqlWriteHandle,
        *,
        task_id: str,
        clock: Clock,
    ) -> None:
        """Auto-cancel a failed P3 learning task inside the caller's write transaction."""

    def record_trigger_failure_and_maybe_trip(
        self,
        tx: SqlWriteHandle,
        *,
        trigger_id: str,
        clock: Clock,
    ) -> None:
        """Increment a trigger's failure count and trip its circuit breaker when reached."""

    def record_open_anomaly_finding(
        self,
        tx: SqlWriteHandle,
        *,
        dedupe_key: str,
        title: str,
        summary: str,
        evidence_refs: Sequence[str],
        clock: Clock,
    ) -> None:
        """Persist a deduplicated open anomaly finding owned by the company layer."""


_JSON_OBJECT_ADAPTER: Final[TypeAdapter[dict[str, JsonValue]]] = TypeAdapter(dict[str, JsonValue])


@dataclass(frozen=True, slots=True)
class SessionLimits:
    """Per-run execution ceilings enforced by `SessionRunner`."""

    max_turns: int = 40
    max_wall_clock_seconds: int = 1800
    max_session_cost_micros: int = 10_000_000
    max_parallel_tool_calls: int = 8
    max_inline_tool_result_bytes: int = 32_768
    max_output_tokens: int = 4096


@dataclass(frozen=True, slots=True)
class SessionYield:
    """Terminal or parked yield outcome from `SessionRunner.run_until_yield`."""

    kind: SessionYieldKind
    session_id: str
    proposal_id: str | None = None
    continuation_session_id: str | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PreparedTurn:
    """Authoritative turn state reserved inside `BEGIN IMMEDIATE` before `LlmGateway.complete`."""

    session: SessionRecord
    lease_epoch: int
    agent_slug: str
    company_policy: CompanyPolicy
    agent_policy: AgentPolicy
    request: LlmRequest
    call_id: str
    window_date: str
    turn_start_event_seq: int
    incoming: InputBatch | None = None
    company_ref: str | None = None


@dataclass(frozen=True, slots=True)
class CommittedLlmTurn:
    """Committed `llm_output` sequence and ordered tool calls ready for post-commit dispatch."""

    llm_event_seq: int
    tool_calls: tuple[LlmToolCall, ...]
    next_prose_count: int


def parse_runner_json_object(raw: str | None) -> dict[str, JsonValue] | None:
    """Parse a JSON object string via Pydantic `TypeAdapter`; return `None` if absent/malformed."""
    if not raw:
        return None
    try:
        return _JSON_OBJECT_ADAPTER.validate_json(raw)
    except PydanticValidationError:
        return None


def iter_turn_events(
    events: Sequence[SessionEventRecord],
) -> Iterator[tuple[SessionEventRecord, dict[str, JsonValue]]]:
    """Place mid-inference corrections after the answer that could not have seen them."""
    pending: list[tuple[SessionEventRecord, dict[str, JsonValue]]] = []
    for event in events:
        parsed = parse_runner_json_object(event.payload_json)
        if parsed is None:
            continue
        if event.event_type != "llm_output":
            pending.append((event, parsed))
            continue
        seen = event.turn_start_event_seq
        late = []
        for prior, data in pending:
            if (
                prior.event_type == "turn_input"
                and seen is not None
                and prior.event_seq > seen
                and prior.input_kind != "trigger_batch"
            ):
                late.append((prior, data))
            else:
                yield prior, data
        pending.clear()
        yield event, parsed
        yield from late
    yield from pending


def infer_adapter_kind(model_name: str) -> LlmAdapterKind:
    """Select the canonical provider-native `LlmGateway` adapter from a model name."""
    low = model_name.lower()
    if low.startswith("claude") or "anthropic" in low:
        return "anthropic-native"
    if low.startswith("gemini") or "google" in low:
        return "google-native"
    if low.startswith(("gpt", "o1", "o3", "o4")) or "openai" in low:
        return "openai-native"
    return "openai-compat"


def paired_tool_call_ids(events: Sequence[SessionEventRecord]) -> set[str]:
    """Return all `tool_call_id` strings that already have a committed `tool_result` event."""
    paired: set[str] = set()
    for ev in events:
        if ev.event_type != "tool_result":
            continue
        tr = parse_runner_json_object(ev.payload_json)
        if tr is not None:
            cid = tr.get("tool_call_id")
            if isinstance(cid, str) and cid:
                paired.add(cid)
    return paired


def find_unpaired_tool_calls(events: Sequence[SessionEventRecord]) -> tuple[LlmToolCall, ...]:
    """Inspect the latest `llm_output` event and return emitted tool calls lacking `tool_result`."""
    last_llm_idx = -1
    for idx, ev in enumerate(events):
        if ev.event_type == "llm_output":
            last_llm_idx = idx
    if last_llm_idx < 0:
        return ()
    parsed = parse_runner_json_object(events[last_llm_idx].payload_json)
    raw_calls = parsed.get("tool_calls") if parsed is not None else None
    if not isinstance(raw_calls, list) or not raw_calls:
        return ()
    paired_ids = paired_tool_call_ids(events[last_llm_idx + 1 :])
    missing: list[LlmToolCall] = []
    for item in raw_calls:
        if not isinstance(item, dict):
            continue
        cid = item.get("tool_call_id")
        name = item.get("name")
        args = item.get("arguments")
        if (
            isinstance(cid, str)
            and cid
            and cid not in paired_ids
            and isinstance(name, str)
            and name
            and isinstance(args, dict)
        ):
            missing.append(LlmToolCall(tool_call_id=cid, name=name, arguments=args))
    return tuple(missing)


def effective_session_max_turns(ses: SessionRecord, default_max: int) -> int:
    """Return narrower per-session `max_turns` from `limits_json` when valid."""
    parsed = parse_runner_json_object(ses.limits_json)
    if parsed is None:
        return default_max
    raw = parsed.get("max_turns")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return min(default_max, raw)
    return default_max


def count_active_children(tx: SqlWriteHandle, parent_session_id: str) -> int:
    """Count non-terminal direct child sessions for rollover grace-turn enforcement."""
    row = tx.fetchone(
        "SELECT COUNT(*) AS c FROM sessions "
        "WHERE parent_session_id = ? "
        "AND status IN ('queued', 'running', 'waiting_proposal', 'waiting_async');",
        (parent_session_id,),
    )
    return int(row["c"] or 0) if row is not None else 0


def check_post_settle_deferral(
    tx: SqlWriteHandle,
    *,
    agent_id: str,
    window_date: str,
    company_policy: CompanyPolicy,
    agent_policy: AgentPolicy,
    clock: Clock,
) -> str | None:
    """Return latest canonical UTC `not_before_at` if settlement crossed active operating caps."""
    now = clock.now_utc()
    today_str = utc_date_str(now)
    month_str = utc_month_start_str(now)
    deadlines: list[str] = []

    if company_policy.monthly_budget_micros is not None and window_date[:7] == month_str[:7]:
        comp_monthly = get_budget_window(
            tx,
            period_kind="monthly",
            window_date=month_str,
            scope_kind="operating",
            scope_ref="",
        )
        if comp_monthly.spent_micros >= company_policy.monthly_budget_micros:
            deadlines.append(format_utc(next_utc_month_start(now)))

    # Only defer for daily ceilings if the settled window is still the current UTC day.
    if window_date == today_str:
        comp_daily = get_budget_window(
            tx, period_kind="daily", window_date=today_str, scope_kind="operating", scope_ref=""
        )
        if comp_daily.spent_micros >= company_policy.daily_budget_micros:
            deadlines.append(format_utc(next_utc_midnight(now)))
        if agent_policy.daily_operating_budget_micros is not None:
            agt_daily = get_budget_window(
                tx,
                period_kind="daily",
                window_date=today_str,
                scope_kind="operating",
                scope_ref=agent_id,
            )
            if agt_daily.spent_micros >= agent_policy.daily_operating_budget_micros:
                deadlines.append(format_utc(next_utc_midnight(now)))

    return max(deadlines) if deadlines else None


def _request_with_search_budget(request: LlmRequest, search_calls: int) -> LlmRequest:
    if not request.enable_native_web_search:
        return request
    if search_calls <= 0:
        return replace(request, enable_native_web_search=False, max_native_search_calls=0)
    return replace(request, enable_native_web_search=True, max_native_search_calls=search_calls)


def shrink_request_to_budget(
    llm: LlmGateway,
    request: LlmRequest,
    *,
    min_out_tokens: int,
    min_viable_req: LlmRequest,
    min_viable_cost: int,
    available_micros: int,
) -> tuple[LlmRequest, int] | None:
    """Binary-search largest native-search allowance & `max_output_tokens` fitting budget."""
    if available_micros < min_viable_cost:
        return None
    base_req = min_viable_req
    if request.enable_native_web_search and request.max_native_search_calls > 0:
        s_lo, s_hi = 0, request.max_native_search_calls
        best_calls = 0
        while s_lo <= s_hi:
            s_mid = (s_lo + s_hi) // 2
            probe = replace(
                _request_with_search_budget(request, s_mid),
                max_output_tokens=min_out_tokens,
            )
            if llm.estimate_max_cost_micros(probe) <= available_micros:
                best_calls = s_mid
                s_lo = s_mid + 1
            else:
                s_hi = s_mid - 1
        base_req = _request_with_search_budget(request, best_calls)
    else:
        base_req = request

    lo = min_out_tokens
    hi = request.max_output_tokens
    best_req = replace(base_req, max_output_tokens=min_out_tokens)
    best_cost = llm.estimate_max_cost_micros(best_req)
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = replace(base_req, max_output_tokens=mid)
        cand_cost = llm.estimate_max_cost_micros(cand)
        if cand_cost <= available_micros:
            best_req = cand
            best_cost = cand_cost
            lo = mid + 1
        else:
            hi = mid - 1
    return best_req, best_cost


def make_budget_fitter(
    llm: LlmGateway,
    request: LlmRequest,
) -> tuple[int, int, list[LlmRequest], Callable[[int], int | None]]:
    """Build reservation callback that narrows native web search & `max_output_tokens` near cap."""
    call_max = llm.estimate_max_cost_micros(request)
    fitted_slot: list[LlmRequest] = [request]
    if is_cli_adapter_kind(request.adapter_kind):
        # Local CLI adapters cannot reliably enforce shrunk `max_output_tokens` caps; require full
        # conservative reservation so a turn never blows past budget ceilings.
        def _fit_cli(available_micros: int) -> int | None:
            return call_max if available_micros >= call_max else None

        return call_max, call_max, fitted_slot, _fit_cli

    min_out_tokens = max(1, min(64, request.max_output_tokens))
    min_viable_req = replace(
        _request_with_search_budget(request, 0),
        max_output_tokens=min_out_tokens,
    )
    min_viable_cost = llm.estimate_max_cost_micros(min_viable_req)

    def _fit(available_micros: int) -> int | None:
        fitted = shrink_request_to_budget(
            llm,
            request,
            min_out_tokens=min_out_tokens,
            min_viable_req=min_viable_req,
            min_viable_cost=min_viable_cost,
            available_micros=available_micros,
        )
        if fitted is None:
            return None
        fitted_slot[0], fitted_cost = fitted
        return fitted_cost

    return call_max, min_viable_cost, fitted_slot, _fit


def has_identical_thrash(recent_fail_sigs: Sequence[str], *, threshold: int = 3) -> bool:
    """Return True strictly when the last `threshold` consecutive failures share one signature."""
    return len(recent_fail_sigs) >= threshold and len(set(recent_fail_sigs[-threshold:])) == 1
