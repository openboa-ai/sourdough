"""Dual USD + Token BudgetConfig thermostat with O(1) daily counters & SQLite overrides."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TypedDict

from pydantic import ValidationError

from sourdough.company.governance import (
    AuditEventInput,
    AuditService,
    OperationalPauseService,
    is_board_actor,
    resolve_executive_id,
)
from sourdough.company.ledger.service import compute_api_cost_minor
from sourdough.foundation.config import AgentBudgetOverride, ConfigManager, RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import BudgetCheckDecision, UsageRecordInput
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import AgentRecord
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
    SourdoughError,
    ValidationFailedError,
)
from sourdough.foundation.json_codec import JsonMapping, JsonObject, dump_json, parse_json_object
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.budgets")
_PUBLISH_ERRORS = (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError)


class BudgetOverrideEntry(TypedDict):
    """Persisted per-agent daily budget override metadata."""

    daily_usd_minor: int | None
    daily_tokens: int | None
    updated_by: str
    reason: str
    work_id: str | None
    updated_at_ns: int


class AgentBudgetSnapshotRow(TypedDict):
    """Per-agent daily budget usage and cap snapshot."""

    agent_id: str
    usd_used_minor: int
    usd_limit_minor: int
    tokens_used: int
    tokens_limit: int
    has_override: bool
    override_reason: str
    override_by: str
    override_work_id: str | None
    paused_until_ns: int | None


class CompanyBudgetTotals(TypedDict):
    """Company-wide daily budget usage and cap totals."""

    usd_used_minor: int
    usd_limit_minor: int
    tokens_used: int
    tokens_limit: int


class AgentBudgetDefaults(TypedDict):
    """Default per-agent daily budget limits."""

    agent_daily_usd_minor: int
    agent_daily_tokens: int


class BudgetSnapshot(TypedDict):
    """Authoritative daily budget status for Board overview and Finance views."""

    enabled: bool
    day_start_ns: int
    resets_at_ns: int
    company: CompanyBudgetTotals
    defaults: AgentBudgetDefaults
    by_agent: list[AgentBudgetSnapshotRow]


def utc_day_window_ns(now_ns: int) -> tuple[int, int]:
    """Return [00:00:00Z, next 00:00:00Z) UTC window boundaries in nanoseconds."""
    dt = datetime.fromtimestamp(max(0, now_ns) / 1_000_000_000, tz=UTC)
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    nxt = start + timedelta(days=1)
    return int(start.timestamp() * 1_000_000_000), int(nxt.timestamp() * 1_000_000_000)


def parse_agent_budget_override(raw_json: str | None) -> AgentBudgetOverride | None:
    """Decode durable SQLite agents.budget_override_json into AgentBudgetOverride."""
    if not raw_json or not raw_json.strip():
        return None
    try:
        parsed = parse_json_object(raw_json, strict=True)
        return AgentBudgetOverride.model_validate(parsed)
    except ValueError, ValidationError:
        return None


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


def _effective_agent_limits(
    cfg: RuntimeConfig, override: AgentBudgetOverride | None
) -> tuple[int, int]:
    b = cfg.budgets
    ov_usd = override.daily_usd_minor if override is not None else None
    ov_tok = override.daily_tokens if override is not None else None
    usd = ov_usd if ov_usd is not None else b.agent_daily_usd_minor
    tok = ov_tok if ov_tok is not None else b.agent_daily_tokens
    return _clamp_cap(usd, b.company_daily_usd_minor), _clamp_cap(tok, b.company_daily_tokens)


def _check_ceiling(name: str, value: int | None, ceiling: int) -> None:
    if value is not None and ceiling > 0 and value > ceiling:
        raise PolicyDeniedError(f"Override {name}={value} exceeds company ceiling {ceiling}.")


def _validate_override_fields(
    req: BudgetOverrideRequest, cfg: RuntimeConfig, *, clean_aid: str, has_work: bool
) -> None:
    if req.daily_usd_minor is None and req.daily_tokens is None:
        raise ValidationFailedError("Specify daily_usd_minor and/or daily_tokens.")
    if is_board_actor(req.actor_id, cfg):
        return
    if req.actor_id.startswith("agent:") and normalize_agent_id(req.actor_id) == clean_aid:
        raise PolicyDeniedError(
            f"Agent '{clean_aid}' cannot raise its own daily budget.",
            hint="Request a supervisor or Board operator to raise your daily budget.",
        )
    if not req.reason.strip():
        raise ValidationFailedError("Supervisor budget override requires a non-empty 'reason'.")
    if not req.work_id or not has_work:
        raise ValidationFailedError(
            "Supervisor budget override requires an existing 'work_id' justification."
        )
    _check_ceiling("daily_usd_minor", req.daily_usd_minor, cfg.budgets.company_daily_usd_minor)
    _check_ceiling("daily_tokens", req.daily_tokens, cfg.budgets.company_daily_tokens)


class CompanyBudgetGuard:
    """Dual USD + Token daily thermostat with O(1) RAM counters & atomic SQLite overrides."""

    def __init__(self, deps: BudgetGuardDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._ids: IdGenerator = deps.ids or UuidIdGenerator()
        self._lock = threading.Lock()
        self._cached_day_start_ns: int | None = None
        self._settled_usd: dict[str, int] = {}
        self._settled_tok: dict[str, int] = {}
        self._overrides: dict[str, AgentBudgetOverride | None] | None = None
        self._usage_gen: int = 0
        self._override_gen: int = 0

    def import_legacy_overrides(self) -> int:
        """Import deprecated config.json budgets.agent_overrides into SQLite once idempotently."""
        cfg = self._deps.config_mgr.current_config()
        legacy = cfg.budgets.agent_overrides
        if not legacy:
            return 0
        imported = 0
        migrated_cache: dict[str, AgentBudgetOverride] = {}
        with self._deps.state.begin_write() as uow:
            for raw_aid, ov in legacy.items():
                aid = normalize_agent_id(raw_aid)
                ag = uow.agents.get(aid)
                if ag is not None and not ag.budget_override_json:
                    uow.agents.set_budget_override(aid, ov.model_dump_json())
                    migrated_cache[aid] = ov
                    imported += 1
            uow.commit()
        if migrated_cache:
            with self._lock:
                self._override_gen += 1
                if self._overrides is not None:
                    self._overrides.update(migrated_cache)
        return imported

    def record_settled_usage(
        self, agent_id: str, *, usd_micro: int, tokens: int, recorded_at_ns: int
    ) -> None:
        """Atomically increment O(1) RAM daily counters on LedgerStore usage commit."""
        day_start_ns, _ = utc_day_window_ns(recorded_at_ns)
        aid = normalize_agent_id(agent_id)
        with self._lock:
            self._usage_gen += 1
            if self._cached_day_start_ns != day_start_ns:
                return
            if tokens:
                self._settled_tok[aid] = self._settled_tok.get(aid, 0) + tokens
            if usd_micro:
                self._settled_usd[aid] = self._settled_usd.get(aid, 0) + usd_micro

    def _apply_seed_locked(
        self,
        day_start_ns: int,
        settled_raw: Mapping[str, tuple[int, int]] | None,
        agents_raw: Sequence[AgentRecord] | None,
        gens: tuple[int, int],
    ) -> bool:
        usage_gen, ov_gen = gens
        if (
            settled_raw is not None
            and self._cached_day_start_ns != day_start_ns
            and self._usage_gen == usage_gen
        ):
            usd_map: dict[str, int] = {}
            tok_map: dict[str, int] = {}
            for raw_aid, (api_usd, tot_tok) in settled_raw.items():
                aid = normalize_agent_id(raw_aid)
                tok_map[aid] = tok_map.get(aid, 0) + tot_tok
                if api_usd:
                    usd_map[aid] = usd_map.get(aid, 0) + api_usd
            self._settled_usd, self._settled_tok = usd_map, tok_map
            self._cached_day_start_ns = day_start_ns
        if agents_raw is not None and self._overrides is None and self._override_gen == ov_gen:
            self._overrides = {
                ag.agent_id: parse_agent_budget_override(ag.budget_override_json)
                for ag in agents_raw
            }
        return self._cached_day_start_ns == day_start_ns and self._overrides is not None

    def _ensure_seeded(self, day_start_ns: int) -> None:
        while True:
            with self._lock:
                need_usage = self._cached_day_start_ns != day_start_ns
                need_overrides = self._overrides is None
                gens = (self._usage_gen, self._override_gen)
            if not need_usage and not need_overrides:
                return
            with self._deps.state.begin_read() as ro:
                settled_raw = ro.ledger.summarize_usage_since(day_start_ns) if need_usage else None
                agents_raw = ro.agents.list() if need_overrides else None
            with self._lock:
                if self._apply_seed_locked(day_start_ns, settled_raw, agents_raw, gens):
                    return

    def _aggregate_daily(
        self,
        cfg: RuntimeConfig,
        *,
        day_start_ns: int,
        inflight: Sequence[UsageRecordInput],
    ) -> tuple[int, int, dict[str, int], dict[str, int]]:
        self._ensure_seeded(day_start_ns)
        with self._lock:
            usd_by_agent = dict(self._settled_usd)
            tok_by_agent = dict(self._settled_tok)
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

    def _cached_override(self, agent_id: str) -> AgentBudgetOverride | None:
        with self._lock:
            if self._overrides is not None:
                return self._overrides.get(agent_id)
        return None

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
        except _PUBLISH_ERRORS as exc:
            _log.warning("budget_alert_publish_failed", kind=kind, scope=scope, error=str(exc))

    async def check_turn(
        self, agent_id: str, *, inflight_usage: Sequence[UsageRecordInput]
    ) -> BudgetCheckDecision:
        """Evaluate daily USD + token ceilings in O(1) RAM before forwarding an LLM turn."""
        self._deps.pause.resume_expired()
        cfg = self._deps.config_mgr.current_config()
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
            return BudgetCheckDecision(
                allowed=False, scope="company:all", reason=msg, resets_at_ns=None
            )

        clean_aid = normalize_agent_id(agent_id)
        lim_usd, lim_tok = _effective_agent_limits(cfg, self._cached_override(clean_aid))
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
            return BudgetCheckDecision(
                allowed=False,
                scope=f"agent:{clean_aid}",
                reason=msg,
                resets_at_ns=next_mid_ns,
            )
        return BudgetCheckDecision(allowed=True)

    def current_config(self) -> RuntimeConfig:
        """Return live RuntimeConfig snapshot from ConfigManager."""
        return self._deps.config_mgr.current_config()

    def inflight_usage_snapshot(self) -> tuple[UsageRecordInput, ...]:
        """Return live non-destructive snapshot of active in-flight shift LLM usage."""
        if self._deps.inflight_provider is None:
            return ()
        return tuple(self._deps.inflight_provider())

    def evaluate_daily_pressure(
        self,
        agent_id: str,
        *,
        inflight_usage: Sequence[UsageRecordInput] | None = None,
        soft_ratio: float = 0.80,
    ) -> JsonObject | None:
        """Return a soft wrap-up notice dict when daily company or agent usage is in [80%, 100%)."""
        cfg = self._deps.config_mgr.current_config()
        if not cfg.budgets.enabled:
            return None
        live = (
            inflight_usage
            if inflight_usage is not None
            else (self._deps.inflight_provider() if self._deps.inflight_provider else ())
        )
        day_start_ns, _ = utc_day_window_ns(self._clock.now_ns())
        comp_usd, comp_tok, usd_map, tok_map = self._aggregate_daily(
            cfg, day_start_ns=day_start_ns, inflight=live
        )
        b = cfg.budgets
        clean_aid = normalize_agent_id(agent_id)
        lim_usd, lim_tok = _effective_agent_limits(cfg, self._cached_override(clean_aid))
        ag_usd = usd_map.get(clean_aid, 0)
        ag_tok = tok_map.get(clean_aid, 0)
        dimensions = (
            ("company_daily_usd_minor", comp_usd, b.company_daily_usd_minor),
            ("company_daily_tokens", comp_tok, b.company_daily_tokens),
            ("agent_daily_usd_minor", ag_usd, lim_usd),
            ("agent_daily_tokens", ag_tok, lim_tok),
        )
        peak_ratio = 0.0
        peak_dim = ""
        peak_used = 0
        peak_limit = 0
        for name, used, limit in dimensions:
            if limit <= 0:
                continue
            ratio = used / limit
            if ratio >= 1.0:
                return None
            if ratio > peak_ratio:
                peak_ratio, peak_dim, peak_used, peak_limit = ratio, name, used, limit
        if peak_ratio < soft_ratio:
            return None
        remaining = max(0, peak_limit - peak_used)
        return {
            "scope": "daily",
            "dimension": peak_dim,
            "utilization": round(peak_ratio, 4),
            "used": peak_used,
            "limit": peak_limit,
            "remaining": remaining,
            "message": (
                f"Daily budget pressure ({int(peak_ratio * 100)}% of {peak_dim} used: "
                f"{peak_used}/{peak_limit}, {remaining} remaining). "
                "Wrap up current work cleanly, save state, and avoid unnecessary turns."
            ),
        }

    def validate_agent_override(self, req: BudgetOverrideRequest) -> str:
        """Pre-validate a budget override request before committing sibling agent mutations."""
        cfg = self._deps.config_mgr.current_config()
        clean_aid = normalize_agent_id(req.agent_id)
        with self._deps.state.begin_read() as ro:
            ag = ro.agents.get(clean_aid)
            work = ro.collab.get_work_item(req.work_id) if req.work_id else None
        if ag is None or ag.status != "active":
            raise NotFoundError(f"Active agent '{clean_aid}' not found.")
        _validate_override_fields(req, cfg, clean_aid=clean_aid, has_work=work is not None)
        return clean_aid

    def prepare_override_in_uow(
        self, uow: UnitOfWork, req: BudgetOverrideRequest, *, now_ns: int
    ) -> tuple[str, BudgetOverrideEntry]:
        """Validate & write agents.budget_override_json + audit inside an active write UoW."""
        cfg = self._deps.config_mgr.current_config()
        clean_aid = normalize_agent_id(req.agent_id)
        ag = uow.agents.get(clean_aid)
        if ag is None or ag.status != "active":
            raise NotFoundError(f"Active agent '{clean_aid}' not found.")
        work = uow.collab.get_work_item(req.work_id) if req.work_id else None
        _validate_override_fields(req, cfg, clean_aid=clean_aid, has_work=work is not None)
        prev = parse_agent_budget_override(ag.budget_override_json)
        entry: BudgetOverrideEntry = {
            "daily_usd_minor": (
                req.daily_usd_minor
                if req.daily_usd_minor is not None
                else (prev.daily_usd_minor if prev else None)
            ),
            "daily_tokens": (
                req.daily_tokens
                if req.daily_tokens is not None
                else (prev.daily_tokens if prev else None)
            ),
            "updated_by": req.actor_id,
            "reason": req.reason.strip(),
            "work_id": req.work_id,
            "updated_at_ns": now_ns,
        }
        uow.agents.set_budget_override(clean_aid, dump_json(entry, sort_keys=True))
        if self._deps.audit is not None:
            self._deps.audit.record_in_uow(
                uow,
                AuditEventInput(
                    actor_id=req.actor_id,
                    action="agent.budget_override",
                    resource=f"agent:{clean_aid}",
                    outcome="allowed",
                    reason_code="budget_override_updated",
                    metadata=entry,
                ),
                now_ns=now_ns,
            )
        return clean_aid, entry

    def after_override_committed(
        self, agent_id: str, entry: JsonMapping, *, actor_id: str, now_ns: int
    ) -> None:
        """Update RAM override cache and clear auto-pause when new ceiling restores headroom."""
        clean_aid = normalize_agent_id(agent_id)
        parsed = AgentBudgetOverride.model_validate(dict(entry))
        with self._lock:
            self._override_gen += 1
            if self._overrides is not None:
                self._overrides[clean_aid] = parsed
        paused = self._deps.pause.is_paused(agent_id=clean_aid)
        if paused is None or paused.scope != f"agent:{clean_aid}" or not paused.auto_resume_at_ns:
            return
        cfg = self._deps.config_mgr.current_config()
        day_start_ns, _ = utc_day_window_ns(now_ns)
        inflight = self._deps.inflight_provider() if self._deps.inflight_provider else ()
        _, _, usd_map, tok_map = self._aggregate_daily(
            cfg, day_start_ns=day_start_ns, inflight=inflight
        )
        lim_usd, lim_tok = _effective_agent_limits(cfg, parsed)
        if (lim_usd <= 0 or usd_map.get(clean_aid, 0) < lim_usd) and (
            lim_tok <= 0 or tok_map.get(clean_aid, 0) < lim_tok
        ):
            self._deps.pause.resume(
                f"agent:{clean_aid}",
                reason=f"Budget override raised by {actor_id}",
                actor_id=actor_id,
            )

    def set_agent_override(self, req: BudgetOverrideRequest) -> BudgetOverrideEntry:
        """Persist audited per-agent budget override atomically in SQLite & refresh pause."""
        now_ns = self._clock.now_ns()
        with self._deps.state.begin_write() as uow:
            clean_aid, entry = self.prepare_override_in_uow(uow, req, now_ns=now_ns)
            uow.commit()
        self.after_override_committed(clean_aid, entry, actor_id=req.actor_id, now_ns=now_ns)
        return entry

    def inflight_usage(self) -> Sequence[UsageRecordInput]:
        """Return live in-flight usage records from the LLM proxy tracker (zero I/O)."""
        return self._deps.inflight_provider() if self._deps.inflight_provider else ()

    def snapshot(self) -> BudgetSnapshot:
        """Return authoritative daily budget status for :8080 Board overview & Finance UI."""
        cfg = self._deps.config_mgr.current_config()
        now_ns = self._clock.now_ns()
        day_start_ns, next_mid_ns = utc_day_window_ns(now_ns)
        inflight = self._deps.inflight_provider() if self._deps.inflight_provider else ()
        comp_usd, comp_tok, usd_map, tok_map = self._aggregate_daily(
            cfg, day_start_ns=day_start_ns, inflight=inflight
        )
        with self._deps.state.begin_read() as ro:
            agents = ro.agents.list(status="active")
        by_agent: list[AgentBudgetSnapshotRow] = []
        for ag in agents:
            ov = parse_agent_budget_override(ag.budget_override_json)
            lim_usd, lim_tok = _effective_agent_limits(cfg, ov)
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


__all__ = [
    "BudgetGuardDeps",
    "BudgetOverrideRequest",
    "CompanyBudgetGuard",
    "parse_agent_budget_override",
    "utc_day_window_ns",
]
