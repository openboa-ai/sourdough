"""CompanyDispatcher orchestrating Shift FSM, Context VM, ShiftToken lifecycle & settlement."""

from __future__ import annotations

import asyncio
import pathlib
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Protocol, TypedDict, Unpack

import httpx

from sourdough.company.budgets import CompanyBudgetGuard
from sourdough.company.dispatch.consolidation import (
    MAX_BACKOFF_SECONDS,
    PERMANENT_SHIFT_ERROR_CODES,
    TRANSIENT_BACKOFF_SCHEDULE_SECONDS,
    ClaimedShift,
    LifecycleEventSpec,
    PostShiftConsolidationInput,
    SettlementDisposition,
    ShiftBuildParams,
    build_shift_finished_spec,
    build_shift_input,
    build_shift_started_spec,
    build_sync_conflict_spec,
    build_wake_context_options,
    classify_shift_exception,
    collect_post_shift_consolidation_specs,
    compute_settlement_disposition,
    is_permanent_shift_error,
    plan_agent_consolidation,
    resolve_shift_max_turns,
    retry_backoff_seconds,
)
from sourdough.company.dispatch.context_vm import (
    SessionLifecycleTracker,
    extract_primary_work_id,
    resolve_session_scope,
)
from sourdough.company.dispatch.routing import (
    MissionBudgetCheckInput,
    ShiftRoutingInput,
    check_mission_budget_before_shift,
    count_work_escalations,
    select_shift_execution_profile,
)
from sourdough.company.dispatch.wake_context import (
    build_cold_start_hydration_md,
    build_wake_context_md,
)
from sourdough.company.events.causal import extract_batch_causal_context
from sourdough.company.governance.agents import resolve_executive_id
from sourdough.company.scheduler.inbox import InboxCoordinator, ShiftSettlementRequest
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.execution import (
    ConsolidationPlan,
    ConsolidationPlannerPort,
    SessionStore,
    ShiftExecutionInput,
    ShiftExecutionResult,
    ShiftRunner,
)
from sourdough.foundation.contracts.proxy import PauseGuard, ShiftPrincipal
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.sandbox import ReconcileReport
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import ShiftRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import SourdoughError
from sourdough.foundation.json_codec import dump_json
from sourdough.foundation.telemetry import get_logger

MAX_INBOX_BATCH_SIZE = 16
MAX_INBOX_ATTEMPTS = 5
LEASE_FINALIZE_GRACE_SECONDS = 60
_PUBLISH_ERRORS = (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError)
_SANDBOX_HOOK_ERRORS = (
    SourdoughError,
    httpx.HTTPError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
)
_SHIFT_EXEC_ERRORS = (
    SourdoughError,
    httpx.HTTPError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
    LookupError,
    ArithmeticError,
)


class CompanyDispatcherOptions(TypedDict, total=False):
    """Optional context-VM and lifecycle hooks passed to CompanyDispatcher."""

    context_vm: SessionLifecycleTracker | None
    hooks: DispatcherHooks | None


class ShiftTokenMinter(Protocol):
    """Narrow DIP callback minting/revoking ShiftTokens without importing runtime/proxy/."""

    def mint(self, principal: ShiftPrincipal) -> str: ...
    def revoke_shift(self, shift_id: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """Result returned by CompanyDispatcher.dispatch_agent()."""

    dispatched: bool
    shift_id: str | None = None
    result: ShiftExecutionResult | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class DispatcherHooks:
    """Optional lifecycle hooks & clocks for CompanyDispatcher."""

    pause_guard: PauseGuard | None = None
    budget_guard: CompanyBudgetGuard | None = None
    transport: EventTransport | None = None
    sessions: SessionStore | None = None
    repo: RepoStore | None = None
    consolidation: ConsolidationPlannerPort | None = None
    inbox: InboxCoordinator | None = None
    on_shift_settled: Callable[[str], None] | None = None
    on_shift_settled_async: Callable[[str], Awaitable[object]] | None = None
    reconcile_sandboxes: Callable[[str], ReconcileReport] | None = None
    reconcile_orphans: Callable[[str, str], Sequence[str]] | None = None
    destroy_agent_sandbox: Callable[[str, str], int] | None = None
    run_token: str = ""
    data_dir: pathlib.Path | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


class CompanyDispatcher:
    """Transactional Shift FSM: CLAIMED -> PROVISIONING -> RUNNING -> FINALIZING -> SETTLED."""

    def __init__(
        self,
        *,
        state: StateStore,
        config_provider: Callable[[], RuntimeConfig],
        runner: ShiftRunner,
        tokens: ShiftTokenMinter,
        **opts: Unpack[CompanyDispatcherOptions],
    ) -> None:
        h = opts.get("hooks") or DispatcherHooks()
        context_vm = opts.get("context_vm")
        self._state = state
        self._config_provider = config_provider
        self._runner = runner
        self._tokens = tokens
        self._pause_guard = h.pause_guard
        self._budget_guard = h.budget_guard
        self._transport = h.transport
        self._sessions = h.sessions
        self._repo = h.repo
        self._consolidation = h.consolidation
        self._on_shift_settled = h.on_shift_settled
        self._on_shift_settled_async = h.on_shift_settled_async
        self._reconcile_sandboxes = h.reconcile_sandboxes
        self._reconcile_orphans = h.reconcile_orphans
        self._destroy_agent_sandbox = h.destroy_agent_sandbox
        self._clock: Clock = h.clock or SystemClock()
        self._ids: IdGenerator = h.ids or UuidIdGenerator()
        self._run_token: str = h.run_token.strip() or f"run_{uuid.uuid4().hex[:16]}"
        self._inbox = h.inbox or InboxCoordinator(state, clock=self._clock)
        self._context_vm = context_vm or SessionLifecycleTracker(
            sessions=h.sessions, data_dir=h.data_dir
        )
        self._active_shifts: dict[str, str] = {}
        self._logger = get_logger("sourdough.dispatcher")

    @property
    def run_token(self) -> str:
        """Per-process run_token stamped onto acquired sandboxes for orphan reconciliation."""
        return self._run_token

    def mark_work_closed(self, work_id: str) -> None:
        """Mark a completed/cancelled work item's session scope for fresh reset on next touch."""
        self._context_vm.mark_work_closed(work_id)

    async def _publish_lifecycle(self, spec: LifecycleEventSpec) -> None:
        if self._transport is None:
            return
        try:
            await self._transport.publish(
                EventEnvelope(
                    event_id=self._ids.new_id("ev"),
                    topic=spec.topic,
                    source="core.dispatcher",
                    actor_id=spec.actor_id or f"agent:{spec.agent_id}",
                    resource_ref=spec.resource_ref or f"shift:{spec.shift_id}",
                    target_ids=spec.target_ids,
                    dedupe_key=f"{spec.topic}:{spec.shift_id}",
                    occurred_at_ns=spec.occurred_at_ns,
                    payload=spec.payload,
                )
            )
        except _PUBLISH_ERRORS as exc:
            self._logger.warning("lifecycle_event_publish_failed", topic=spec.topic, error=str(exc))

    def _reconcile_startup_sandboxes(
        self, instance_id: str, agents_to_destroy: set[str]
    ) -> ReconcileReport | None:
        if self._destroy_agent_sandbox is not None:
            for agent_id in sorted(agents_to_destroy):
                try:
                    self._destroy_agent_sandbox(instance_id, agent_id)
                except _SANDBOX_HOOK_ERRORS as exc:
                    self._logger.warning(
                        "startup_destroy_sandbox_failed", agent_id=agent_id, error=str(exc)
                    )
        orphans_removed: list[str] = []
        if self._reconcile_orphans is not None:
            try:
                orphans_removed = list(self._reconcile_orphans(instance_id, self._run_token))
            except _SANDBOX_HOOK_ERRORS as exc:
                self._logger.warning(
                    "startup_reconcile_orphans_failed",
                    instance_id=instance_id,
                    error=str(exc),
                )
        report: ReconcileReport | None = None
        if self._reconcile_sandboxes is not None:
            report = self._reconcile_sandboxes(instance_id)
            if orphans_removed:
                report = replace(
                    report, destroyed_sandboxes=report.destroyed_sandboxes + len(orphans_removed)
                )
        elif orphans_removed:
            report = ReconcileReport(
                instance_id=instance_id, destroyed_sandboxes=len(orphans_removed)
            )
        return report

    def startup_reconcile(self) -> tuple[Sequence[str], ReconcileReport | None]:
        """Reclaim all pre-crash running shifts immediately and reconcile instance sandboxes."""
        reclaimed: list[str] = []
        agents_to_destroy: set[str] = set()
        for _ in range(128):
            pairs = self._inbox.reclaim_expired(
                reclaim_all_running=True, max_attempts=MAX_INBOX_ATTEMPTS
            )
            if not pairs:
                break
            for sid, agent_id in pairs:
                reclaimed.append(sid)
                self._tokens.revoke_shift(sid)
                if agent_id:
                    agents_to_destroy.add(agent_id)
            if len(pairs) < 64:
                break
        cfg = self._config_provider()
        return reclaimed, self._reconcile_startup_sandboxes(cfg.instance_id, agents_to_destroy)

    async def reclaim_expired_shifts(self) -> list[str]:
        """Reclaim expired running leases, revoke tokens, and interrupt superseded shifts."""
        reclaimed_pairs = self._inbox.reclaim_expired(
            reclaim_all_running=False, max_attempts=MAX_INBOX_ATTEMPTS
        )
        reclaimed: list[str] = []
        for sid, agent_id in reclaimed_pairs:
            self._tokens.revoke_shift(sid)
            if agent_id:
                try:
                    await self._runner.interrupt_shift(agent_id, sid)
                except _SANDBOX_HOOK_ERRORS as exc:
                    self._logger.warning(
                        "reclaim_interrupt_failed",
                        agent_id=agent_id,
                        shift_id=sid,
                        error=str(exc),
                    )
            reclaimed.append(sid)
        return reclaimed

    async def interrupt_active_shifts(self) -> int:
        """Cooperatively interrupt all in-flight shifts prior to graceful shutdown."""
        active = list(self._active_shifts.items())
        interrupted = 0
        for sid, agent_id in active:
            self._tokens.revoke_shift(sid)
            try:
                if await self._runner.interrupt_shift(agent_id, sid):
                    interrupted += 1
            except _SANDBOX_HOOK_ERRORS as exc:
                self._logger.warning(
                    "shutdown_interrupt_failed", agent_id=agent_id, shift_id=sid, error=str(exc)
                )
        return interrupted

    def _claim_shift(
        self, *, agent_id: str, cfg: RuntimeConfig, shift_id: str, now_ns: int
    ) -> tuple[ClaimedShift | None, str, LifecycleEventSpec | None]:
        lease_s = cfg.sandbox.policy.shift_timeout_seconds + LEASE_FINALIZE_GRACE_SECONDS
        lease_ns = int(lease_s * 1_000_000_000)
        with self._state.begin_write() as uow:
            agent = uow.agents.get(agent_id)
            if agent is None or agent.status != "active":
                return None, "agent_inactive", None
            fencing, batch = uow.scheduler.claim_next_batch(
                agent_id,
                shift_id=shift_id,
                now_ns=now_ns,
                lease_expires_at_ns=now_ns + lease_ns,
                max_batch_size=MAX_INBOX_BATCH_SIZE,
            )
            if not batch:
                return None, "inbox_empty", None
            is_cons = any(it.topic == "memory.consolidation_due" for it in batch)
            primary_work_id = extract_primary_work_id(batch, is_consolidation=is_cons)
            primary_work = uow.collab.get_work_item(primary_work_id) if primary_work_id else None
            if primary_work is None:
                primary_work_id = None
            budget_alert = check_mission_budget_before_shift(
                uow,
                MissionBudgetCheckInput(
                    work_id=primary_work_id,
                    shift_id=shift_id,
                    fencing=fencing,
                    now_ns=now_ns,
                    config=cfg,
                    executive_agent_id=resolve_executive_id(cfg),
                    inflight_usage=(
                        self._budget_guard.inflight_usage()
                        if self._budget_guard is not None
                        else ()
                    ),
                ),
            )
            if budget_alert is not None:
                uow.commit()
                return (
                    None,
                    f"mission_budget_exceeded:{budget_alert.payload['work_id']}",
                    budget_alert,
                )
            routed = select_shift_execution_profile(
                ShiftRoutingInput(
                    agent=agent,
                    config=cfg,
                    is_consolidation=is_cons,
                    work_kind=primary_work.kind if primary_work else None,
                    escalation_count=count_work_escalations(uow, primary_work_id),
                )
            )
            profile_ref, profile = routed.profile_ref, routed.profile
            work_completed_at_ns = primary_work.completed_at_ns if primary_work else None
            scope = resolve_session_scope(batch, is_consolidation=is_cons)
            snapshot = dump_json(profile.model_dump(mode="json"), sort_keys=True)
            uow.scheduler.insert_shift(
                ShiftRecord(
                    shift_id=shift_id,
                    agent_id=agent_id,
                    fencing_token=fencing,
                    execution_profile_snapshot_json=snapshot,
                    status="running",
                    started_at_ns=now_ns,
                    work_id=primary_work_id,
                    session_scope=scope,
                )
            )
            uow.commit()
        decision = self._context_vm.decide(
            agent_id,
            batch,
            is_consolidation=is_cons,
            profile=profile,
            agent_dir=agent.agent_dir,
            work_completed_at_ns=work_completed_at_ns,
        )
        return (
            ClaimedShift(
                agent,
                profile,
                shift_id,
                fencing,
                now_ns,
                batch,
                is_cons,
                decision,
                primary_work_id,
                profile_ref,
                routed.router_reason,
            ),
            "",
            None,
        )

    def _plan_consolidation(self, claimed: ClaimedShift) -> ConsolidationPlan | None:
        if not claimed.is_cons or self._consolidation is None or self._sessions is None:
            return None
        return plan_agent_consolidation(
            state=self._state,
            sessions=self._sessions,
            consolidation=self._consolidation,
            agent_id=claimed.agent.agent_id,
            batch=claimed.batch,
        )

    def _provision_shift_input(
        self,
        claimed: ClaimedShift,
        *,
        cfg: RuntimeConfig,
        repo_proxy_url: str | None,
        authorized_actions: Sequence[str],
        cons_plan: ConsolidationPlan | None = None,
    ) -> ShiftExecutionInput:
        trigger_depth, corr_id, caus_id = extract_batch_causal_context(claimed.batch)
        max_turns = resolve_shift_max_turns(claimed.batch, cfg)
        daily_notice = (
            self._budget_guard.evaluate_daily_pressure(claimed.agent.agent_id)
            if self._budget_guard is not None
            else None
        )
        wake_opts = replace(
            build_wake_context_options(
                claimed.agent,
                claimed.decision,
                is_cons=claimed.is_cons,
                authorized_actions=authorized_actions,
                executive_agent_id=resolve_executive_id(cfg),
                clock=self._clock,
            ),
            budget_notices=(daily_notice,) if daily_notice else (),
        )
        wake_ctx = build_wake_context_md(
            self._state,
            claimed.batch,
            repo=self._repo,
            default_branch=cfg.repo.default_branch,
            rollover_handoff_md=claimed.decision.rollover_handoff_md,
            options=wake_opts,
        )
        cold_hydration = (
            ""
            if claimed.is_cons
            else build_cold_start_hydration_md(
                self._repo,
                agent_dir=claimed.agent.agent_dir,
                default_branch=cfg.repo.default_branch,
            )
        )
        ttl_ns = cfg.sandbox_proxy.shift_token_ttl_seconds * 1_000_000_000
        token = self._tokens.mint(
            ShiftPrincipal(
                instance_id=cfg.instance_id,
                agent_id=claimed.agent.agent_id,
                shift_id=claimed.shift_id,
                fencing_token=claimed.fencing,
                expires_at_ns=claimed.now_ns + ttl_ns,
                repo_access="rw",
                agent_dir=claimed.agent.agent_dir,
                is_consolidation=claimed.is_cons,
                trigger_loop_depth=trigger_depth,
                correlation_id=corr_id,
                causation_id=caus_id,
                max_llm_requests=max_turns,
                profile_ref=claimed.profile_ref,
                router_reason=claimed.router_reason,
            )
        )
        return build_shift_input(
            ShiftBuildParams(
                cfg=cfg,
                agent=claimed.agent,
                profile=claimed.profile,
                shift_id=claimed.shift_id,
                fencing=claimed.fencing,
                token=token,
                batch=claimed.batch,
                decision=claimed.decision,
                is_cons=claimed.is_cons,
                repo_proxy_url=repo_proxy_url,
                authorized_actions=authorized_actions,
                wake_context_md=wake_ctx,
                cold_start_hydration_md=cold_hydration,
                consolidation_digest=cons_plan.digest_bytes if cons_plan else None,
                consolidation_outcomes_digest=(
                    cons_plan.outcome_digest_bytes if cons_plan else None
                ),
                consolidation_feedback_digest=(
                    cons_plan.feedback_digest_bytes if cons_plan else None
                ),
                max_turns=max_turns,
                run_token=self._run_token,
            )
        )

    def _run_settled_callback(self, shift_id: str) -> None:
        if self._on_shift_settled is None:
            return
        try:
            self._on_shift_settled(shift_id)
        except _SHIFT_EXEC_ERRORS as exc:
            self._logger.warning("on_shift_settled_failed", shift_id=shift_id, error=str(exc))

    async def dispatch_agent(
        self,
        agent_id: str,
        *,
        repo_proxy_url: str | None = None,
        authorized_actions: Sequence[str] = (),
    ) -> DispatchOutcome:
        """Claim and execute one Shift with guaranteed terminal settlement."""
        if self._pause_guard is not None:
            paused = self._pause_guard.is_paused(agent_id=agent_id)
            if paused is not None:
                return DispatchOutcome(dispatched=False, reason=f"paused:{paused.scope}")

        cfg = self._config_provider()
        claimed, skip_reason, budget_alert = self._claim_shift(
            agent_id=agent_id,
            cfg=cfg,
            shift_id=self._ids.new_id("sh"),
            now_ns=self._clock.now_ns(),
        )
        if claimed is None:
            if budget_alert is not None:
                await self._publish_lifecycle(budget_alert)
            return DispatchOutcome(dispatched=False, reason=skip_reason)

        cons_plan: ConsolidationPlan | None = None
        settled_result: ShiftExecutionResult | None = None
        failure_reason = ""
        self._active_shifts[claimed.shift_id] = agent_id
        try:
            cons_plan = self._plan_consolidation(claimed)
            if cons_plan is not None and not cons_plan.should_run:
                settled_result = ShiftExecutionResult(
                    shift_id=claimed.shift_id,
                    status="succeeded",
                    no_op=True,
                    summary="Consolidation skipped at $0 (zero new non-no_op activity).",
                )
            else:
                shift_input = self._provision_shift_input(
                    claimed,
                    cfg=cfg,
                    repo_proxy_url=repo_proxy_url,
                    authorized_actions=authorized_actions,
                    cons_plan=cons_plan,
                )
                await self._publish_lifecycle(build_shift_started_spec(claimed))
                settled_result = await self._runner.run_shift(shift_input)
        except asyncio.CancelledError:
            settled_result = ShiftExecutionResult(
                shift_id=claimed.shift_id, status="interrupted", error_code="shift_cancelled"
            )
            raise
        except _SHIFT_EXEC_ERRORS as exc:
            failure_reason = classify_shift_exception(exc)
            settled_result = ShiftExecutionResult(
                shift_id=claimed.shift_id,
                status="failed",
                error_code=failure_reason,
                summary=str(exc)[:400],
            )
        finally:
            self._active_shifts.pop(claimed.shift_id, None)
            self._tokens.revoke_shift(claimed.shift_id)
            self._run_settled_callback(claimed.shift_id)
            if settled_result is not None:
                await self._settle_shift(
                    claimed=claimed, result=settled_result, cons_plan=cons_plan
                )

        return DispatchOutcome(
            dispatched=True, shift_id=claimed.shift_id, result=settled_result, reason=failure_reason
        )

    async def _settle_shift(
        self,
        *,
        claimed: ClaimedShift,
        result: ShiftExecutionResult,
        cons_plan: ConsolidationPlan | None = None,
    ) -> None:
        agent_id, shift_id, fencing_token = (
            claimed.agent.agent_id,
            claimed.shift_id,
            claimed.fencing,
        )
        finished_ns = self._clock.now_ns()
        disp = compute_settlement_disposition(
            claimed.batch,
            shift_status=result.status,
            finished_ns=finished_ns,
            max_inbox_attempts=MAX_INBOX_ATTEMPTS,
            error_code=result.error_code,
        )
        settled_ok, _ = self._inbox.try_settle(
            ShiftSettlementRequest(
                agent_id=agent_id,
                shift_id=shift_id,
                fencing_token=fencing_token,
                shift_status=result.status,
                final_inbox_state=disp.final_inbox_state,
                finished_at_ns=finished_ns,
                next_attempt_at_ns=disp.next_attempt_at_ns,
                sandbox_id=result.sandbox_id,
                repo_before_sha=result.repo_before_sha,
                repo_after_sha=result.repo_after_sha,
                error_code=result.error_code,
                max_attempts=disp.max_attempts,
                no_op=result.no_op,
            )
        )
        if not settled_ok:
            self._logger.warning("stale_shift_fenced", agent_id=agent_id, shift_id=shift_id)
            return
        self._context_vm.record_outcome(
            agent_id=agent_id,
            session_scope=claimed.decision.session_scope,
            result=result,
            profile=claimed.profile,
            agent_dir=claimed.agent.agent_dir,
        )
        await self._publish_lifecycle(
            build_shift_finished_spec(
                claimed,
                result,
                finished_ns=finished_ns,
                final_inbox=disp.final_inbox_state,
                next_attempt_ns=disp.next_attempt_at_ns,
            )
        )
        post_inp = PostShiftConsolidationInput(
            self._state,
            self._sessions,
            self._consolidation,
            claimed.is_cons,
            agent_id,
            shift_id,
            result,
            cons_plan,
            finished_ns,
        )
        for spec in collect_post_shift_consolidation_specs(post_inp):
            await self._publish_lifecycle(spec)
        conflict_spec = build_sync_conflict_spec(
            agent_id=agent_id,
            shift_id=shift_id,
            finished_ns=finished_ns,
            result=result,
            executive_agent_id=resolve_executive_id(self._config_provider()),
        )
        if conflict_spec is not None:
            await self._publish_lifecycle(conflict_spec)
        if self._on_shift_settled_async is not None:
            try:
                await self._on_shift_settled_async(shift_id)
            except _SHIFT_EXEC_ERRORS as exc:
                self._logger.warning(
                    "on_shift_settled_async_failed", shift_id=shift_id, error=str(exc)
                )


__all__ = [
    "LEASE_FINALIZE_GRACE_SECONDS",
    "MAX_BACKOFF_SECONDS",
    "MAX_INBOX_ATTEMPTS",
    "MAX_INBOX_BATCH_SIZE",
    "PERMANENT_SHIFT_ERROR_CODES",
    "TRANSIENT_BACKOFF_SCHEDULE_SECONDS",
    "CompanyDispatcher",
    "DispatchOutcome",
    "DispatcherHooks",
    "SettlementDisposition",
    "ShiftTokenMinter",
    "classify_shift_exception",
    "compute_settlement_disposition",
    "is_permanent_shift_error",
    "retry_backoff_seconds",
]
