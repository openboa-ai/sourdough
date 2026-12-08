"""Dual USD + Token BudgetConfig thermostat with UTC auto-resume & supervisor raise (REQ-CW3-04)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sourdough.company.access.service import is_board_actor
from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.executive import resolve_executive_id
from sourdough.company.ledger.service import compute_api_cost_minor
from sourdough.company.pause import OperationalPauseService
from sourdough.foundation.config import ConfigManager, RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import BudgetCheckDecision, UsageRecordInput
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    normalize_agent_id,
    normalize_usd_micro,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PolicyDeniedError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.budgets")


def utc_day_window_ns(now_ns: int) -> tuple[int, int]:
    """Return [00:00:00Z, next 00:00:00Z) UTC window boundaries in nanoseconds."""
    dt = datetime.fromtimestamp(max(0, now_ns) / 1_000_000_000, tz=UTC)
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    nxt = start + timedelta(days=1)
    return int(start.timestamp() * 1_000_000_000), int(nxt.timestamp() * 1_000_000_000)


@dataclass(frozen=True, slots=True)
class BudgetOverrideRequest:
    """Validated inputs for Board or supervisor subordinate daily budget override."""

    agent_id: str
    actor_id: str
    daily_usd_minor: int | None = None
    daily_tokens: int | None = None
    reason: str = ""
    work_id: str | None = None


@dataclass(frozen=True, slots=True)
class BudgetGuardDeps:
    """Bounded dependencies wired into CompanyBudgetGuard."""

    state: StateStore
    config_mgr: ConfigManager
    pause: OperationalPauseService
    transport: EventTransport | None = None
    audit: AuditService | None = None
    inflight_provider: Callable[[], Sequence[UsageRecordInput]] | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


def _clamp_cap(candidate: int, company_cap: int) -> int:
    if company_cap > 0 and (candidate <= 0 or candidate > company_cap):
        return company_cap
    return candidate


def _effective_agent_limits(cfg: RuntimeConfig, agent_id: str) -> tuple[int, int]:
    b = cfg.budgets
    ov = b.agent_overrides.get(agent_id)
    usd = (
        ov.daily_usd_minor
        if (ov is not None and ov.daily_usd_minor is not None)
        else b.agent_daily_usd_minor
    )
    tok = (
        ov.daily_tokens
        if (ov is not None and ov.daily_tokens is not None)
        else b.agent_daily_tokens
    )
    return (
        _clamp_cap(usd, b.company_daily_usd_minor),
        _clamp_cap(tok, b.company_daily_tokens),
    )


class CompanyBudgetGuard:
    """Dual USD + Token daily thermostat enforcing company hard ceilings & UTC auto-resume."""

    def __init__(self, deps: BudgetGuardDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._ids: IdGenerator = deps.ids or UuidIdGenerator()

    def _aggregate_daily(
        self,
        cfg: RuntimeConfig,
        *,
        day_start_ns: int,
        inflight: Sequence[UsageRecordInput],
    ) -> tuple[int, int, dict[str, int], dict[str, int]]:
        usd_by_agent: dict[str, int] = {}
        tok_by_agent: dict[str, int] = {}
        with self._deps.state.begin_read() as ro:
            settled_by_agent = ro.ledger.summarize_usage_since(day_start_ns)
        for raw_aid, (api_usd, tot_tok) in settled_by_agent.items():
            aid = normalize_agent_id(raw_aid)
            tok_by_agent[aid] = tok_by_agent.get(aid, 0) + tot_tok
            if api_usd:
                usd_by_agent[aid] = usd_by_agent.get(aid, 0) + api_usd
        for live in inflight:
            if live.recorded_at_ns > 0 and live.recorded_at_ns < day_start_ns:
                continue
            aid = normalize_agent_id(live.agent_id)
            tok_by_agent[aid] = tok_by_agent.get(aid, 0) + live.input_tokens + live.output_tokens
            cost, curr, exp = compute_api_cost_minor(live, cfg)
            if cost:
                usd_by_agent[aid] = usd_by_agent.get(aid, 0) + normalize_usd_micro(cost, curr, exp)
        return (
            sum(usd_by_agent.values()),
            sum(tok_by_agent.values()),
            usd_by_agent,
            tok_by_agent,
        )

    async def _emit_budget_alert(
        self, *, kind: str, scope: str, summary: str, targets: tuple[str, ...], now_ns: int
    ) -> None:
        if self._deps.transport is None:
            return
        ev_id = self._ids.new_id("ev")
        try:
            await self._deps.transport.publish(
                EventEnvelope(
                    event_id=ev_id,
                    topic="company.health_alert",
                    source="core.budgets",
                    actor_id="system",
                    resource_ref=f"budget:{scope}",
                    target_ids=targets,
                    dedupe_key=f"budget:{kind}:{scope}:{utc_day_window_ns(now_ns)[0]}",
                    correlation_id=ev_id,
                    occurred_at_ns=now_ns,
                    payload={"kind": kind, "scope": scope, "summary": summary},
                )
            )
        except Exception as exc:
            _log.warning("budget_alert_publish_failed", kind=kind, scope=scope, error=str(exc))

    async def check_turn(
        self, agent_id: str, *, inflight_usage: Sequence[UsageRecordInput]
    ) -> BudgetCheckDecision:
        """Evaluate daily USD + token ceilings before forwarding an LLM proxy turn."""
        self._deps.pause.resume_expired()
        cfg = self._deps.config_mgr.get().config
        if not cfg.budgets.enabled:
            return BudgetCheckDecision(allowed=True)
        now_ns = self._clock.now_ns()
        day_start_ns, next_mid_ns = utc_day_window_ns(now_ns)
        comp_usd, comp_tok, usd_map, tok_map = self._aggregate_daily(
            cfg, day_start_ns=day_start_ns, inflight=inflight_usage
        )
        b = cfg.budgets
        if (b.company_daily_usd_minor > 0 and comp_usd >= b.company_daily_usd_minor) or (
            b.company_daily_tokens > 0 and comp_tok >= b.company_daily_tokens
        ):
            msg = (
                f"Company daily budget ceiling reached "
                f"(usd_minor={comp_usd}/{b.company_daily_usd_minor}, "
                f"tokens={comp_tok}/{b.company_daily_tokens}); Board manual resume required."
            )
            self._deps.pause.engage("company:all", reason=msg, actor_id="system")
            await self._emit_budget_alert(
                kind="company_budget_exceeded",
                scope="company:all",
                summary=msg,
                targets=(),
                now_ns=now_ns,
            )
            return BudgetCheckDecision(False, "company:all", msg, None)

        clean_aid = normalize_agent_id(agent_id)
        lim_usd, lim_tok = _effective_agent_limits(cfg, clean_aid)
        ag_usd = usd_map.get(clean_aid, 0)
        ag_tok = tok_map.get(clean_aid, 0)
        if (lim_usd > 0 and ag_usd >= lim_usd) or (lim_tok > 0 and ag_tok >= lim_tok):
            msg = (
                f"Agent '{clean_aid}' daily budget reached "
                f"(usd_minor={ag_usd}/{lim_usd}, tokens={ag_tok}/{lim_tok}); "
                "auto-resumes at UTC midnight unless raised by supervisor/Board."
            )
            self._deps.pause.engage(
                f"agent:{clean_aid}",
                reason=msg,
                actor_id="system",
                auto_resume_at_ns=next_mid_ns,
            )
            exec_id = resolve_executive_id(cfg)
            targets = (exec_id,) if exec_id and exec_id != clean_aid else ()
            await self._emit_budget_alert(
                kind="agent_budget_exceeded",
                scope=f"agent:{clean_aid}",
                summary=msg,
                targets=targets,
                now_ns=now_ns,
            )
            return BudgetCheckDecision(False, f"agent:{clean_aid}", msg, next_mid_ns)
        return BudgetCheckDecision(allowed=True)

    def _validate_override(self, req: BudgetOverrideRequest, cfg: RuntimeConfig) -> str:
        clean_aid = normalize_agent_id(req.agent_id)
        with self._deps.state.begin_read() as ro:
            ag = ro.agents.get(clean_aid)
            work = ro.collab.get_work_item(req.work_id) if req.work_id else None
        if ag is None or ag.status != "active":
            raise NotFoundError(f"Active agent '{clean_aid}' not found.")
        if req.daily_usd_minor is None and req.daily_tokens is None:
            raise ValidationFailedError("Specify daily_usd_minor and/or daily_tokens.")
        if is_board_actor(req.actor_id, cfg):
            return clean_aid
        if req.actor_id.startswith("agent:") and normalize_agent_id(req.actor_id) == clean_aid:
            raise PolicyDeniedError(
                f"Agent '{clean_aid}' cannot raise its own daily budget.",
                hint="Request a supervisor or Board operator to raise your daily budget.",
            )
        if not req.reason.strip():
            raise ValidationFailedError("Supervisor budget override requires a non-empty 'reason'.")
        if not req.work_id or work is None:
            raise ValidationFailedError(
                "Supervisor budget override requires an existing 'work_id' justification."
            )
        b = cfg.budgets
        if (
            req.daily_usd_minor is not None
            and b.company_daily_usd_minor > 0
            and req.daily_usd_minor > b.company_daily_usd_minor
        ):
            raise PolicyDeniedError(
                f"Override daily_usd_minor={req.daily_usd_minor} exceeds company ceiling "
                f"{b.company_daily_usd_minor}."
            )
        if (
            req.daily_tokens is not None
            and b.company_daily_tokens > 0
            and req.daily_tokens > b.company_daily_tokens
        ):
            raise PolicyDeniedError(
                f"Override daily_tokens={req.daily_tokens} exceeds company ceiling "
                f"{b.company_daily_tokens}."
            )
        return clean_aid

    def validate_agent_override(self, req: BudgetOverrideRequest) -> str:
        """Pre-validate a budget override request before committing sibling agent mutations."""
        return self._validate_override(req, self._deps.config_mgr.get().config)

    def set_agent_override(self, req: BudgetOverrideRequest) -> dict[str, Any]:
        """Persist audited per-agent budget override and clear auto-pause on headroom."""
        now_ns = self._clock.now_ns()
        for attempt in range(3):
            snap = self._deps.config_mgr.get()
            cfg = snap.config
            clean_aid = self._validate_override(req, cfg)
            prev = cfg.budgets.agent_overrides.get(clean_aid)
            next_usd = (
                req.daily_usd_minor
                if req.daily_usd_minor is not None
                else (prev.daily_usd_minor if prev else None)
            )
            next_tok = (
                req.daily_tokens
                if req.daily_tokens is not None
                else (prev.daily_tokens if prev else None)
            )
            entry = {
                "daily_usd_minor": next_usd,
                "daily_tokens": next_tok,
                "updated_by": req.actor_id,
                "reason": req.reason.strip(),
                "work_id": req.work_id,
                "updated_at_ns": now_ns,
            }
            try:
                updated_snap = self._deps.config_mgr.patch(
                    {"budgets": {"agent_overrides": {clean_aid: entry}}},
                    base_hash=snap.base_hash,
                )
                break
            except VersionConflictError:
                if attempt >= 2:
                    raise
        if self._deps.audit is not None:
            self._deps.audit.record(
                AuditEventInput(
                    actor_id=req.actor_id,
                    action="agent.budget_override",
                    resource=f"agent:{clean_aid}",
                    outcome="allowed",
                    reason_code="budget_override_updated",
                    metadata=entry,
                )
            )
        paused = self._deps.pause.is_paused(agent_id=clean_aid)
        if paused is not None and paused.scope == f"agent:{clean_aid}" and paused.auto_resume_at_ns:
            day_start_ns, _ = utc_day_window_ns(now_ns)
            inflight = self._deps.inflight_provider() if self._deps.inflight_provider else ()
            _, _, usd_map, tok_map = self._aggregate_daily(
                updated_snap.config, day_start_ns=day_start_ns, inflight=inflight
            )
            lim_usd, lim_tok = _effective_agent_limits(updated_snap.config, clean_aid)
            usd_ok = lim_usd <= 0 or usd_map.get(clean_aid, 0) < lim_usd
            tok_ok = lim_tok <= 0 or tok_map.get(clean_aid, 0) < lim_tok
            if usd_ok and tok_ok:
                self._deps.pause.resume(
                    f"agent:{clean_aid}",
                    reason=f"Budget override raised by {req.actor_id}",
                    actor_id=req.actor_id,
                )
        return entry

    def snapshot(self) -> dict[str, Any]:
        """Return authoritative daily budget status for :8080 Board overview & Finance UI."""
        cfg = self._deps.config_mgr.get().config
        now_ns = self._clock.now_ns()
        day_start_ns, next_mid_ns = utc_day_window_ns(now_ns)
        inflight = self._deps.inflight_provider() if self._deps.inflight_provider else ()
        comp_usd, comp_tok, usd_map, tok_map = self._aggregate_daily(
            cfg, day_start_ns=day_start_ns, inflight=inflight
        )
        with self._deps.state.begin_read() as ro:
            agents = ro.agents.list(status="active")
        by_agent = []
        for ag in agents:
            lim_usd, lim_tok = _effective_agent_limits(cfg, ag.agent_id)
            ov = cfg.budgets.agent_overrides.get(ag.agent_id)
            paused = self._deps.pause.is_paused(agent_id=ag.agent_id)
            by_agent.append(
                {
                    "agent_id": ag.agent_id,
                    "usd_used_minor": usd_map.get(ag.agent_id, 0),
                    "usd_limit_minor": lim_usd,
                    "tokens_used": tok_map.get(ag.agent_id, 0),
                    "tokens_limit": lim_tok,
                    "has_override": ov is not None,
                    "override_reason": ov.reason if ov is not None else "",
                    "override_by": ov.updated_by if ov is not None else "",
                    "override_work_id": ov.work_id if ov is not None else None,
                    "paused_until_ns": paused.auto_resume_at_ns if paused else None,
                }
            )
        return {
            "enabled": cfg.budgets.enabled,
            "day_start_ns": day_start_ns,
            "resets_at_ns": next_mid_ns,
            "company": {
                "usd_used_minor": comp_usd,
                "usd_limit_minor": cfg.budgets.company_daily_usd_minor,
                "tokens_used": comp_tok,
                "tokens_limit": cfg.budgets.company_daily_tokens,
            },
            "defaults": {
                "agent_daily_usd_minor": cfg.budgets.agent_daily_usd_minor,
                "agent_daily_tokens": cfg.budgets.agent_daily_tokens,
            },
            "by_agent": by_agent,
        }


__all__ = ["BudgetGuardDeps", "BudgetOverrideRequest", "CompanyBudgetGuard", "utc_day_window_ns"]
