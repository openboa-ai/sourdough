"""CompanyDispatcher orchestrating Inbox claim, ShiftToken lifecycle, ShiftRunner & recovery."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import urlparse

from sourdough.foundation.config import ExecutionProfileConfig, RuntimeConfig
from sourdough.foundation.contracts.execution import (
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
    on_shift_settled: Callable[[str], None] | None = None
    reconcile_sandboxes: Callable[[str], ReconcileReport] | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


class CompanyDispatcher:
    """Claims due Inbox work, enforces Pause & fencing, runs ShiftRunner, and settles receipts."""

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
        self._on_shift_settled = h.on_shift_settled
        self._reconcile_sandboxes = h.reconcile_sandboxes
        self._clock: Clock = h.clock or SystemClock()
        self._ids: IdGenerator = h.ids or UuidIdGenerator()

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

    async def dispatch_agent(
        self,
        agent_id: str,
        *,
        repo_proxy_url: str | None = None,
        authorized_actions: Sequence[str] = (),
    ) -> DispatchOutcome:
        """Claim and execute at most one bounded Shift for agent_id."""
        if self._pause_guard is not None:
            paused = self._pause_guard.is_paused(agent_id=agent_id)
            if paused is not None:
                return DispatchOutcome(dispatched=False, reason=f"paused:{paused.scope}")

        cfg = self._config_provider()
        now_ns = self._clock.now_ns()
        shift_id = self._ids.new_id("sh")
        lease_ns = int(cfg.sandbox.policy.shift_timeout_seconds * 1_000_000_000)

        with self._state.begin_write() as uow:
            agent = uow.agents.get(agent_id)
            if agent is None or agent.status != "active":
                return DispatchOutcome(dispatched=False, reason="agent_inactive")
            profile = _resolve_profile(agent, cfg)
            fencing, batch = uow.scheduler.claim_next_batch(
                agent_id,
                shift_id=shift_id,
                now_ns=now_ns,
                lease_expires_at_ns=now_ns + lease_ns,
                max_batch_size=MAX_INBOX_BATCH_SIZE,
            )
            if not batch:
                return DispatchOutcome(dispatched=False, reason="inbox_empty")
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

        ttl_ns = cfg.sandbox_proxy.shift_token_ttl_seconds * 1_000_000_000
        is_cons = any(it.topic == "memory.consolidation_due" for it in batch)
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
        proxy_url = repo_proxy_url or f"{cfg.sandbox_proxy.advertised_url}/v1/git/repo.git"
        shift_input = ShiftExecutionInput(
            instance_id=cfg.instance_id,
            shift_id=shift_id,
            agent_id=agent_id,
            display_name=agent.display_name,
            fencing_token=fencing,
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
            shift_token=token,
            triggers=_to_triggers(batch),
            authorized_actions=tuple(authorized_actions),
            is_consolidation=is_cons,
            reset_session=is_cons,
            shift_timeout_seconds=float(cfg.sandbox.policy.shift_timeout_seconds),
        )

        try:
            result = await self._runner.run_shift(shift_input)
        finally:
            self._tokens.revoke_shift(shift_id)
            if self._on_shift_settled is not None:
                self._on_shift_settled(shift_id)

        finished_ns = self._clock.now_ns()
        final_inbox: Literal["done", "queued"] = (
            "done" if result.status == "succeeded" else "queued"
        )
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
                next_attempt_at_ns=finished_ns,
                last_error=result.error_code,
            )
            uow.commit()

        return DispatchOutcome(dispatched=True, shift_id=shift_id, result=result)
