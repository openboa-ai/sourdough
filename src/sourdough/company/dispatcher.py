"""CompanyDispatcher orchestrating Shift FSM, Context VM, ShiftToken lifecycle & settlement."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import urlparse

from sourdough.company.context_vm import SessionDecision, SessionLifecycleTracker
from sourdough.foundation.config import ExecutionProfileConfig, RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.execution import (
    SessionStore,
    ShiftExecutionInput,
    ShiftExecutionResult,
    ShiftRunner,
    ShiftTriggerEvent,
)
from sourdough.foundation.contracts.proxy import PauseGuard, ShiftPrincipal
from sourdough.foundation.contracts.sandbox import (
    NetworkEndpointRule,
    ReconcileReport,
    RepoMountSpec,
    SandboxPolicy,
    SandboxResourceLimits,
)
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import AgentRecord, InboxItemRecord, ShiftRecord
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import DomainRefused

MAX_INBOX_BATCH_SIZE = 16
MAX_INBOX_ATTEMPTS = 5
MAX_BACKOFF_SECONDS = 300


def _retry_backoff_seconds(attempt: int) -> int:
    delay = 5 * (1 << max(0, attempt - 1))
    return min(MAX_BACKOFF_SECONDS, delay)


def _classify_shift_exception(exc: Exception) -> str:
    """Map unexpected provisioning/sync/runner exceptions to stable error codes (ADR-35)."""
    msg = str(exc).lower()
    if any(tok in msg for tok in ("git", "clone", "fetch", "reconcile", "conflict")):
        return "git_sync_error"
    if any(tok in msg for tok in ("sandbox", "acquire", "provision", "container", "layer1")):
        return "provisioning_error"
    return "runner_error"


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


def _build_sandbox_policy(config: RuntimeConfig) -> SandboxPolicy:
    parsed = urlparse(config.sandbox_proxy.advertised_url)
    host = parsed.hostname or "control-plane"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    proto: Literal["http", "https"] = "https" if parsed.scheme == "https" else "http"
    proxy_rule = NetworkEndpointRule(name="sandbox_proxy", host=host, port=port, protocol=proto)
    p = config.sandbox.policy
    return SandboxPolicy(
        read_only_root=p.read_only_root,
        allow_network=p.allow_network,
        allowed_endpoints=(proxy_rule,),
        limits=SandboxResourceLimits(
            memory_mb=p.memory_mb,
            cpu_cores=p.cpu_cores,
            pids_limit=p.pids_limit,
            disk_mb=p.disk_mb,
            idle_timeout_seconds=p.idle_timeout_seconds,
        ),
        frozen=p.frozen,
    )


def _resolve_profile(agent: AgentRecord, config: RuntimeConfig) -> ExecutionProfileConfig:
    profile = config.execution_profiles.get(agent.execution_profile_ref)
    if profile is None:
        raise DomainRefused(
            f"ExecutionProfile '{agent.execution_profile_ref}' missing for '{agent.agent_id}'."
        )
    if profile.adapter != agent.adapter or profile.provider != agent.provider:
        raise DomainRefused(
            f"ExecutionProfile '{agent.execution_profile_ref}' provider mismatch for "
            f"agent '{agent.agent_id}' (immutable {agent.adapter}/{agent.provider}, REQ-AGT-03)."
        )
    return profile


def _to_triggers(items: Sequence[InboxItemRecord]) -> tuple[ShiftTriggerEvent, ...]:
    triggers: list[ShiftTriggerEvent] = []
    for item in items:
        try:
            payload = json.loads(item.event_payload_json)
        except json.JSONDecodeError:
            payload = {}
        is_ext = item.topic.startswith("connector.")
        triggers.append(
            ShiftTriggerEvent(
                event_id=item.event_id,
                topic=item.topic,
                payload=payload if isinstance(payload, dict) else {"value": payload},
                trust="untrusted_external" if is_ext else "internal",
                source=item.topic.split(".", 1)[0],
            )
        )
    return tuple(triggers)


@dataclass(frozen=True, slots=True)
class DispatcherHooks:
    """Optional lifecycle hooks & clocks for CompanyDispatcher."""

    pause_guard: PauseGuard | None = None
    transport: EventTransport | None = None
    sessions: SessionStore | None = None
    on_shift_settled: Callable[[str], None] | None = None
    reconcile_sandboxes: Callable[[str], ReconcileReport] | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


@dataclass(frozen=True, slots=True)
class _ShiftBuildParams:
    cfg: RuntimeConfig
    agent: AgentRecord
    profile: ExecutionProfileConfig
    shift_id: str
    fencing: int
    token: str
    batch: Sequence[InboxItemRecord]
    decision: SessionDecision
    is_cons: bool
    repo_proxy_url: str | None
    authorized_actions: Sequence[str]


def _build_shift_input(params: _ShiftBuildParams) -> ShiftExecutionInput:
    cfg = params.cfg
    agent = params.agent
    profile = params.profile
    proxy_url = params.repo_proxy_url or f"{cfg.sandbox_proxy.advertised_url}/v1/git/repo.git"
    return ShiftExecutionInput(
        instance_id=cfg.instance_id,
        shift_id=params.shift_id,
        agent_id=agent.agent_id,
        display_name=agent.display_name,
        fencing_token=params.fencing,
        adapter=agent.adapter,
        provider=agent.provider,
        model=profile.model,
        reasoning_effort=profile.reasoning_effort,
        mission=agent.mission,
        sandbox_image=profile.sandbox_image or cfg.sandbox.image,
        sandbox_policy=_build_sandbox_policy(cfg),
        repo_mount=RepoMountSpec(
            mount_path="/repo",
            agent_dir=agent.agent_dir,
            proxy_url=proxy_url,
            branch=cfg.repo.default_branch,
            git_author_name=agent.display_name,
            git_author_email=f"{agent.agent_id}@{cfg.instance_id}.sourdough",
        ),
        gateway_url=cfg.sandbox_proxy.advertised_url,
        shift_token=params.token,
        triggers=_to_triggers(params.batch),
        authorized_actions=tuple(params.authorized_actions),
        is_consolidation=params.is_cons,
        reset_session=params.decision.reset_session,
        shift_timeout_seconds=float(cfg.sandbox.policy.shift_timeout_seconds),
        session_scope=params.decision.session_scope,
        shift_kind="consolidation" if params.is_cons else "standard",
        wake_context_md=params.decision.rollover_handoff_md,
    )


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
        self._on_shift_settled = h.on_shift_settled
        self._reconcile_sandboxes = h.reconcile_sandboxes
        self._clock: Clock = h.clock or SystemClock()
        self._ids: IdGenerator = h.ids or UuidIdGenerator()
        self._context_vm = SessionLifecycleTracker(sessions=h.sessions)

    def mark_work_closed(self, work_id: str) -> None:
        """Mark a completed/cancelled work item's session scope for fresh reset on next touch."""
        self._context_vm.mark_work_closed(work_id)

    async def _publish_lifecycle(
        self,
        *,
        topic: str,
        agent_id: str,
        shift_id: str,
        occurred_at_ns: int,
        payload: dict[str, object],
    ) -> None:
        if self._transport is None:
            return
        with contextlib.suppress(Exception):
            await self._transport.publish(
                EventEnvelope(
                    event_id=self._ids.new_id("ev"),
                    topic=topic,
                    source="core.dispatcher",
                    actor_id=f"agent:{agent_id}",
                    resource_ref=f"shift:{shift_id}",
                    target_ids=(),
                    dedupe_key=f"{topic}:{shift_id}",
                    occurred_at_ns=occurred_at_ns,
                    payload=payload,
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
        self,
        *,
        agent_id: str,
        cfg: RuntimeConfig,
        shift_id: str,
        now_ns: int,
    ) -> tuple[AgentRecord | None, ExecutionProfileConfig | None, int, Sequence[InboxItemRecord]]:
        lease_ns = int(cfg.sandbox.policy.shift_timeout_seconds * 1_000_000_000)
        with self._state.begin_write() as uow:
            agent = uow.agents.get(agent_id)
            if agent is None or agent.status != "active":
                return None, None, 0, ()
            profile = _resolve_profile(agent, cfg)
            fencing, batch = uow.scheduler.claim_next_batch(
                agent_id,
                shift_id=shift_id,
                now_ns=now_ns,
                lease_expires_at_ns=now_ns + lease_ns,
                max_batch_size=MAX_INBOX_BATCH_SIZE,
            )
            if not batch:
                return agent, profile, fencing, ()
            snapshot = json.dumps(profile.model_dump(mode="json"), sort_keys=True)
            uow.scheduler.insert_shift(
                ShiftRecord(
                    shift_id=shift_id,
                    agent_id=agent_id,
                    fencing_token=fencing,
                    execution_profile_snapshot_json=snapshot,
                    status="running",
                    started_at_ns=now_ns,
                )
            )
            uow.commit()
            return agent, profile, fencing, batch

    async def dispatch_agent(
        self,
        agent_id: str,
        *,
        repo_proxy_url: str | None = None,
        authorized_actions: Sequence[str] = (),
    ) -> DispatchOutcome:
        """Claim and execute one Shift with guaranteed terminal settlement (ADR-35)."""
        if self._pause_guard is not None:
            paused = self._pause_guard.is_paused(agent_id=agent_id)
            if paused is not None:
                return DispatchOutcome(dispatched=False, reason=f"paused:{paused.scope}")

        cfg = self._config_provider()
        now_ns = self._clock.now_ns()
        shift_id = self._ids.new_id("sh")
        agent, profile, fencing, batch = self._claim_shift(
            agent_id=agent_id, cfg=cfg, shift_id=shift_id, now_ns=now_ns
        )
        if agent is None or profile is None:
            return DispatchOutcome(dispatched=False, reason="agent_inactive")
        if not batch:
            return DispatchOutcome(dispatched=False, reason="inbox_empty")

        is_cons = any(it.topic == "memory.consolidation_due" for it in batch)
        decision = self._context_vm.decide(
            agent_id,
            batch,
            is_consolidation=is_cons,
            profile=profile,
            agent_dir=agent.agent_dir,
        )
        settled_result: ShiftExecutionResult | None = None
        token_minted = False
        failure_reason = ""
        try:
            ttl_ns = cfg.sandbox_proxy.shift_token_ttl_seconds * 1_000_000_000
            token = self._tokens.mint(
                ShiftPrincipal(
                    instance_id=cfg.instance_id,
                    agent_id=agent_id,
                    shift_id=shift_id,
                    fencing_token=fencing,
                    expires_at_ns=now_ns + ttl_ns,
                    repo_access="rw",
                    agent_dir=agent.agent_dir,
                    is_consolidation=is_cons,
                )
            )
            token_minted = True
            shift_input = _build_shift_input(
                _ShiftBuildParams(
                    cfg=cfg,
                    agent=agent,
                    profile=profile,
                    shift_id=shift_id,
                    fencing=fencing,
                    token=token,
                    batch=batch,
                    decision=decision,
                    is_cons=is_cons,
                    repo_proxy_url=repo_proxy_url,
                    authorized_actions=authorized_actions,
                )
            )
            await self._publish_lifecycle(
                topic="shift.started",
                agent_id=agent_id,
                shift_id=shift_id,
                occurred_at_ns=now_ns,
                payload={
                    "shift_id": shift_id,
                    "agent_id": agent_id,
                    "fencing_token": fencing,
                    "trigger_count": len(batch),
                    "is_consolidation": is_cons,
                    "session_scope": decision.session_scope,
                    "reset_session": decision.reset_session,
                },
            )
            settled_result = await self._runner.run_shift(shift_input)
        except asyncio.CancelledError:
            settled_result = ShiftExecutionResult(
                shift_id=shift_id,
                status="interrupted",
                error_code="shift_cancelled",
            )
            raise
        except Exception as exc:
            failure_reason = _classify_shift_exception(exc)
            settled_result = ShiftExecutionResult(
                shift_id=shift_id,
                status="failed",
                error_code=failure_reason,
                summary=str(exc)[:400],
            )
        finally:
            if token_minted:
                self._tokens.revoke_shift(shift_id)
            if self._on_shift_settled is not None:
                with contextlib.suppress(Exception):
                    self._on_shift_settled(shift_id)
            if settled_result is not None:
                self._context_vm.record_outcome(
                    agent_id=agent_id,
                    session_scope=decision.session_scope,
                    result=settled_result,
                    profile=profile,
                    agent_dir=agent.agent_dir,
                )
                await self._settle_shift(
                    agent_id=agent_id,
                    shift_id=shift_id,
                    batch=batch,
                    result=settled_result,
                )

        return DispatchOutcome(
            dispatched=True, shift_id=shift_id, result=settled_result, reason=failure_reason
        )

    async def _settle_shift(
        self,
        *,
        agent_id: str,
        shift_id: str,
        batch: Sequence[InboxItemRecord],
        result: ShiftExecutionResult,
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
            next_attempt_ns = finished_ns + _retry_backoff_seconds(max_attempt) * 1_000_000_000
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
        conflict_branch = result.sync_conflict_branch
        if (
            conflict_branch
            or result.error_code == "sync_conflict"
            or "conflict/" in (result.summary or "")
        ):
            await self._publish_lifecycle(
                topic="agent.sync_conflict",
                agent_id=agent_id,
                shift_id=shift_id,
                occurred_at_ns=finished_ns,
                payload={
                    "shift_id": shift_id,
                    "agent_id": agent_id,
                    "conflict_branch": conflict_branch or "",
                    "error_code": result.error_code or "sync_conflict",
                    "summary": result.summary or "",
                },
            )
