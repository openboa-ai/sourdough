"""CompanyDispatcher orchestrating Shift FSM, Context VM, ShiftToken lifecycle & settlement."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from sourdough.company.context_vm import (
    SessionDecision,
    SessionLifecycleTracker,
    extract_primary_work_id,
    resolve_session_scope,
)
from sourdough.company.dispatch_inputs import (
    DispatcherHooks,
    DispatchOutcome,
    LifecycleEventSpec,
    ShiftBuildParams,
    ShiftTokenMinter,
    build_shift_input,
    build_wake_context_options,
    classify_shift_exception,
    plan_agent_consolidation,
    resolve_execution_profile,
    resolve_shift_max_turns,
    retry_backoff_seconds,
)
from sourdough.company.events.causal import extract_batch_causal_context
from sourdough.company.wake_context import build_wake_context_md
from sourdough.foundation.config import ExecutionProfileConfig, RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.execution import (
    ConsolidationPlan,
    ShiftExecutionInput,
    ShiftExecutionResult,
    ShiftRunner,
)
from sourdough.foundation.contracts.proxy import ShiftPrincipal
from sourdough.foundation.contracts.sandbox import ReconcileReport
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import AgentRecord, InboxItemRecord, ShiftRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator

MAX_INBOX_BATCH_SIZE = 16
MAX_INBOX_ATTEMPTS = 5
__all__ = ["CompanyDispatcher", "DispatchOutcome", "DispatcherHooks", "ShiftTokenMinter"]


@dataclass(frozen=True, slots=True)
class _ClaimedShift:
    agent: AgentRecord
    profile: ExecutionProfileConfig
    shift_id: str
    fencing: int
    now_ns: int
    batch: Sequence[InboxItemRecord]
    is_cons: bool
    decision: SessionDecision
    work_id: str | None = None


class CompanyDispatcher:
    """Transactional Shift FSM: CLAIMED -> PROVISIONING -> RUNNING -> FINALIZING -> SETTLED."""

    def __init__(
        self,
        *,
        state: StateStore,
        config_provider: Callable[[], RuntimeConfig],
        runner: ShiftRunner,
        tokens: ShiftTokenMinter,
        hooks: DispatcherHooks | None = None,
    ) -> None:
        h = hooks or DispatcherHooks()
        self._state = state
        self._config_provider = config_provider
        self._runner = runner
        self._tokens = tokens
        self._pause_guard = h.pause_guard
        self._transport = h.transport
        self._sessions = h.sessions
        self._repo = h.repo
        self._consolidation = h.consolidation
        self._on_shift_settled = h.on_shift_settled
        self._reconcile_sandboxes = h.reconcile_sandboxes
        self._clock: Clock = h.clock or SystemClock()
        self._ids: IdGenerator = h.ids or UuidIdGenerator()
        self._context_vm = SessionLifecycleTracker(sessions=h.sessions)

    def mark_work_closed(self, work_id: str) -> None:
        """Mark a completed/cancelled work item's session scope for fresh reset on next touch."""
        self._context_vm.mark_work_closed(work_id)

    async def _publish_lifecycle(self, spec: LifecycleEventSpec) -> None:
        if self._transport is None:
            return
        with contextlib.suppress(Exception):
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

    def startup_reconcile(self) -> tuple[Sequence[str], ReconcileReport | None]:
        """Reclaim expired pre-crash shift leases and reconcile instance-scoped sandboxes."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            reclaimed = list(uow.scheduler.reclaim_expired_shifts(now_ns=now_ns))
            uow.commit()
        report: ReconcileReport | None = None
        if self._reconcile_sandboxes is not None:
            cfg = self._config_provider()
            report = self._reconcile_sandboxes(cfg.instance_id)
        return reclaimed, report

    def _claim_shift(
        self, *, agent_id: str, cfg: RuntimeConfig, shift_id: str, now_ns: int
    ) -> tuple[_ClaimedShift | None, str]:
        lease_ns = int(cfg.sandbox.policy.shift_timeout_seconds * 1_000_000_000)
        with self._state.begin_write() as uow:
            agent = uow.agents.get(agent_id)
            if agent is None or agent.status != "active":
                return None, "agent_inactive"
            fencing, batch = uow.scheduler.claim_next_batch(
                agent_id,
                shift_id=shift_id,
                now_ns=now_ns,
                lease_expires_at_ns=now_ns + lease_ns,
                max_batch_size=MAX_INBOX_BATCH_SIZE,
            )
            if not batch:
                return None, "inbox_empty"
            is_cons = any(it.topic == "memory.consolidation_due" for it in batch)
            profile = resolve_execution_profile(agent, cfg, is_consolidation=is_cons)
            primary_work_id = extract_primary_work_id(batch, is_consolidation=is_cons)
            if primary_work_id and uow.collab.get_work_item(primary_work_id) is None:
                primary_work_id = None
            scope = resolve_session_scope(batch, is_consolidation=is_cons)
            snapshot = json.dumps(profile.model_dump(mode="json"), sort_keys=True)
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
            agent_id, batch, is_consolidation=is_cons, profile=profile, agent_dir=agent.agent_dir
        )
        return (
            _ClaimedShift(
                agent, profile, shift_id, fencing, now_ns, batch, is_cons, decision, primary_work_id
            ),
            "",
        )

    def _plan_consolidation(self, claimed: _ClaimedShift) -> ConsolidationPlan | None:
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
        claimed: _ClaimedShift,
        *,
        cfg: RuntimeConfig,
        repo_proxy_url: str | None,
        authorized_actions: Sequence[str],
        cons_plan: ConsolidationPlan | None = None,
    ) -> ShiftExecutionInput:
        trigger_depth, corr_id, caus_id = extract_batch_causal_context(claimed.batch)
        max_turns = resolve_shift_max_turns(claimed.batch, cfg)
        wake_ctx = build_wake_context_md(
            self._state,
            claimed.batch,
            repo=self._repo,
            default_branch=cfg.repo.default_branch,
            rollover_handoff_md=claimed.decision.rollover_handoff_md,
            options=build_wake_context_options(
                claimed.agent,
                claimed.decision,
                is_cons=claimed.is_cons,
                authorized_actions=authorized_actions,
            ),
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
                consolidation_digest=cons_plan.digest_bytes if cons_plan else None,
                consolidation_outcomes_digest=(
                    cons_plan.outcome_digest_bytes if cons_plan else None
                ),
                consolidation_feedback_digest=(
                    cons_plan.feedback_digest_bytes if cons_plan else None
                ),
                max_turns=max_turns,
            )
        )

    async def dispatch_agent(
        self,
        agent_id: str,
        *,
        repo_proxy_url: str | None = None,
        authorized_actions: Sequence[str] = (),
    ) -> DispatchOutcome:
        """Claim and execute one Shift with guaranteed terminal settlement (ADR-35, ADR-40)."""
        if self._pause_guard is not None:
            paused = self._pause_guard.is_paused(agent_id=agent_id)
            if paused is not None:
                return DispatchOutcome(dispatched=False, reason=f"paused:{paused.scope}")

        cfg = self._config_provider()
        claimed, skip_reason = self._claim_shift(
            agent_id=agent_id,
            cfg=cfg,
            shift_id=self._ids.new_id("sh"),
            now_ns=self._clock.now_ns(),
        )
        if claimed is None:
            return DispatchOutcome(dispatched=False, reason=skip_reason)

        cons_plan: ConsolidationPlan | None = None
        settled_result: ShiftExecutionResult | None = None
        failure_reason = ""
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
                await self._publish_lifecycle(
                    LifecycleEventSpec(
                        topic="shift.started",
                        agent_id=agent_id,
                        shift_id=claimed.shift_id,
                        occurred_at_ns=claimed.now_ns,
                        payload={
                            "shift_id": claimed.shift_id,
                            "agent_id": agent_id,
                            "work_id": claimed.work_id,
                            "fencing_token": claimed.fencing,
                            "trigger_count": len(claimed.batch),
                            "is_consolidation": claimed.is_cons,
                            "session_scope": claimed.decision.session_scope,
                            "reset_session": claimed.decision.reset_session,
                        },
                    )
                )
                settled_result = await self._runner.run_shift(shift_input)
        except asyncio.CancelledError:
            settled_result = ShiftExecutionResult(
                shift_id=claimed.shift_id, status="interrupted", error_code="shift_cancelled"
            )
            raise
        except Exception as exc:
            failure_reason = classify_shift_exception(exc)
            settled_result = ShiftExecutionResult(
                shift_id=claimed.shift_id,
                status="failed",
                error_code=failure_reason,
                summary=str(exc)[:400],
            )
        finally:
            self._tokens.revoke_shift(claimed.shift_id)
            if self._on_shift_settled is not None:
                with contextlib.suppress(Exception):
                    self._on_shift_settled(claimed.shift_id)
            if settled_result is not None:
                self._context_vm.record_outcome(
                    agent_id=agent_id,
                    session_scope=claimed.decision.session_scope,
                    result=settled_result,
                    profile=claimed.profile,
                    agent_dir=claimed.agent.agent_dir,
                )
                await self._settle_shift(
                    agent_id=agent_id,
                    shift_id=claimed.shift_id,
                    batch=claimed.batch,
                    result=settled_result,
                    cons_plan=cons_plan,
                )

        return DispatchOutcome(
            dispatched=True, shift_id=claimed.shift_id, result=settled_result, reason=failure_reason
        )

    async def _finalize_consolidation_outcome(
        self,
        *,
        agent_id: str,
        shift_id: str,
        result: ShiftExecutionResult,
        cons_plan: ConsolidationPlan | None,
        finished_ns: int,
    ) -> None:
        if result.consolidation_diverted_branch:
            if self._consolidation is not None:
                self._consolidation.record_diversion(
                    agent_id,
                    result.consolidation_diverted_branch,
                    shift_id=cons_plan.newest_shift_id if cons_plan else None,
                    updated_at_ns=finished_ns,
                )
            await self._publish_lifecycle(
                LifecycleEventSpec(
                    topic="agent.consolidation_flagged",
                    agent_id=agent_id,
                    shift_id=shift_id,
                    occurred_at_ns=finished_ns,
                    payload={
                        "shift_id": shift_id,
                        "agent_id": agent_id,
                        "branch": result.consolidation_diverted_branch,
                        "reason": "memory_drop_exceeds_50_percent",
                        "summary": result.summary or "",
                    },
                )
            )
            return
        if (
            cons_plan is not None
            and cons_plan.should_run
            and (
                cons_plan.newest_shift_id
                or cons_plan.newest_outcome_entry_id is not None
                or cons_plan.newest_feedback_entry_id is not None
            )
            and result.status == "succeeded"
            and self._consolidation is not None
        ):
            self._consolidation.advance_cursor(
                agent_id,
                cons_plan.newest_shift_id,
                updated_at_ns=finished_ns,
                outcome_entry_id=cons_plan.newest_outcome_entry_id,
                feedback_entry_id=cons_plan.newest_feedback_entry_id,
            )

    async def _settle_shift(
        self,
        *,
        agent_id: str,
        shift_id: str,
        batch: Sequence[InboxItemRecord],
        result: ShiftExecutionResult,
        cons_plan: ConsolidationPlan | None = None,
    ) -> None:
        finished_ns = self._clock.now_ns()
        max_attempt = max((it.attempt_count for it in batch), default=1)
        final_inbox: Literal["done", "queued", "dead_letter"]
        next_attempt_ns = finished_ns
        if result.status == "succeeded":
            final_inbox = "done"
        elif max_attempt >= MAX_INBOX_ATTEMPTS:
            final_inbox = "dead_letter"
        else:
            final_inbox = "queued"
            next_attempt_ns = finished_ns + retry_backoff_seconds(max_attempt) * 1_000_000_000
        with self._state.begin_write() as uow:
            uow.scheduler.set_shift_metadata(
                shift_id,
                sandbox_id=result.sandbox_id,
                repo_before_sha=result.repo_before_sha,
            )
            uow.scheduler.finish_shift(
                shift_id,
                status=result.status,
                finished_at_ns=finished_ns,
                repo_after_sha=result.repo_after_sha,
                error_code=result.error_code,
            )
            uow.scheduler.settle_inbox_shift(
                shift_id,
                final_state=final_inbox,
                updated_at_ns=finished_ns,
                next_attempt_at_ns=next_attempt_ns,
                last_error=result.error_code,
            )
            uow.commit()
        await self._publish_lifecycle(
            LifecycleEventSpec(
                topic="shift.finished",
                agent_id=agent_id,
                shift_id=shift_id,
                occurred_at_ns=finished_ns,
                payload={
                    "shift_id": shift_id,
                    "agent_id": agent_id,
                    "status": result.status,
                    "error_code": result.error_code,
                    "repo_before_sha": result.repo_before_sha,
                    "repo_after_sha": result.repo_after_sha,
                    "final_inbox_state": final_inbox,
                    "attempt_count": max_attempt,
                    "next_attempt_at_ns": next_attempt_ns,
                    "no_op": result.no_op,
                },
            )
        )
        await self._finalize_consolidation_outcome(
            agent_id=agent_id,
            shift_id=shift_id,
            result=result,
            cons_plan=cons_plan,
            finished_ns=finished_ns,
        )
        conflict_branch = result.sync_conflict_branch
        if (
            conflict_branch
            or result.error_code == "sync_conflict"
            or "conflict/" in (result.summary or "")
        ):
            conflict_targets = tuple(dict.fromkeys((agent_id, "ceo")))
            await self._publish_lifecycle(
                LifecycleEventSpec(
                    topic="agent.sync_conflict",
                    agent_id=agent_id,
                    shift_id=shift_id,
                    occurred_at_ns=finished_ns,
                    actor_id="system",
                    resource_ref=f"agent:{agent_id}",
                    target_ids=conflict_targets,
                    payload={
                        "shift_id": shift_id,
                        "agent_id": agent_id,
                        "conflict_branch": conflict_branch or "",
                        "error_code": result.error_code or "sync_conflict",
                        "summary": result.summary or "",
                    },
                )
            )
