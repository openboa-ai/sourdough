"""L3 unified `SessionRunner`: single authoritative server-side agent execution loop."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import ValidationError
from sourdough.foundation.ids import new_trace_id
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import CancellationToken, LlmAdapterKind
from sourdough.runtime.runner_convergence import converge_interrupted_tool_calls
from sourdough.runtime.runner_helpers import (
    ApprovedExternalDispatcher,
    CompanyLifecycleSink,
    PostCommitTeardownHook,
    SessionLimits,
    SessionYield,
    SessionYieldKind,
    TaskCompletionRecovery,
    has_identical_thrash,
)
from sourdough.runtime.runner_llm_turn import (
    commit_llm_turn,
    invoke_llm_for_turn,
    prepare_turn_and_reserve,
)
from sourdough.runtime.runner_rollover import check_ceilings_or_rollover
from sourdough.runtime.runner_tools import (
    ToolDispatchContext,
    execute_ordered_tool_calls,
    teardown_session_sandbox,
)
from sourdough.runtime.sessions import get_session, renew_session_lease

if TYPE_CHECKING:
    from collections.abc import Callable

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import (
        BlobStore,
        GitProvider,
        LlmGateway,
        LlmTargetResolver,
        SandboxProvider,
        StreamDeltaCallback,
        ToolRegistry,
    )
    from sourdough.platform.db.runtime import CompanyDatabase

__all__ = (
    "ApprovedExternalDispatcher",
    "CompanyLifecycleSink",
    "PostCommitTeardownHook",
    "SessionLimits",
    "SessionRunner",
    "SessionYield",
    "SessionYieldKind",
)


class SessionRunner:
    """Single authoritative server-side agent execution loop (`harness.md` §1-§2)."""

    def __init__(
        self,
        *,
        company_id: str,
        db: CompanyDatabase,
        git: GitProvider,
        blob_store: BlobStore,
        llm: LlmGateway,
        sandbox: SandboxProvider,
        tools: ToolRegistry,
        recover_task_completion: TaskCompletionRecovery,
        company_sink: CompanyLifecycleSink,
        config: RuntimeConfig,
        clock: Clock,
        scrubber: SecretScrubber | None = None,
        on_stream_delta: StreamDeltaCallback | None = None,
        on_sandbox_teardown: PostCommitTeardownHook | None = None,
        llm_target_resolver: LlmTargetResolver | None = None,
        llm_key_resolver: Callable[[LlmAdapterKind], str | None] | None = None,
        llm_base_url_resolver: Callable[[LlmAdapterKind], str | None] | None = None,
        external_dispatcher: ApprovedExternalDispatcher | None = None,
        lease_heartbeat_interval_seconds: float | None = None,
    ) -> None:
        """Initialize `SessionRunner` wired to L0 ports and L1/L2 stores."""
        self._company_id = company_id
        self._db = db
        self._git = git
        self._blob_store = blob_store
        self._llm = llm
        self._sandbox = sandbox
        self._tools = tools
        self._recover_task_completion = recover_task_completion
        self._company_sink = company_sink
        self._config = config
        self._clock = clock
        self._scrubber = scrubber or SecretScrubber()
        self._on_stream_delta = on_stream_delta
        self._on_sandbox_teardown = on_sandbox_teardown
        self._llm_target_resolver = llm_target_resolver
        self._llm_key_resolver = llm_key_resolver
        self._llm_base_url_resolver = llm_base_url_resolver
        self._external_dispatcher = external_dispatcher
        self._lease_heartbeat_interval = lease_heartbeat_interval_seconds

    def _start_lease_heartbeat(
        self,
        *,
        session_id: str,
        lease_epoch: int,
        token: CancellationToken,
    ) -> asyncio.Task[None] | None:
        with self._db.read_conn() as ro:
            ses = get_session(ro, session_id)
            lease_holder = ses.lease_holder
        if not lease_holder:
            return None
        interval = (
            self._lease_heartbeat_interval
            if self._lease_heartbeat_interval is not None
            else max(1.0, min(self._config.lease_ttl_seconds / 3.0, 20.0))
        )

        async def _beat() -> None:
            while not token.is_cancelled:
                try:
                    await asyncio.wait_for(token.wait(), timeout=interval)
                except TimeoutError:
                    pass
                else:
                    return
                with self._db.write_tx() as tx:
                    renewed = renew_session_lease(
                        tx,
                        session_id=session_id,
                        lease_holder=lease_holder,
                        lease_epoch=lease_epoch,
                        lease_ttl_seconds=self._config.lease_ttl_seconds,
                        clock=self._clock,
                    )
                if not renewed:
                    token.cancel("lease_lost")
                    return

        return asyncio.create_task(_beat())

    def _accumulate_tool_duration(
        self,
        *,
        session_id: str,
        lease_epoch: int,
        elapsed_ms: int,
    ) -> None:
        now_iso = format_utc(self._clock.now_utc())
        with self._db.write_tx() as tx:
            tx.execute(
                "UPDATE sessions SET active_duration_ms = active_duration_ms + ?, "
                "updated_at = ? WHERE session_id = ? AND lease_epoch = ?;",
                (elapsed_ms, now_iso, session_id, lease_epoch),
            )

    async def _teardown(self, session_id: str, *, lease_epoch: int) -> None:
        await teardown_session_sandbox(
            self._db,
            sandbox=self._sandbox,
            session_id=session_id,
            expected_lease_epoch=lease_epoch,
            on_sandbox_teardown=self._on_sandbox_teardown,
        )

    def _load_grace_turns_used(self, session_id: str) -> int:
        with self._db.read_conn() as ro:
            row = ro.fetchone(
                "SELECT COUNT(*) AS cnt FROM session_events "
                "WHERE session_id = ? AND event_type = 'system_notice' "
                "AND payload_json LIKE '%Turn ceiling reached with %active children%';",
                (session_id,),
            )
            return int(row["cnt"] or 0) if row is not None else 0

    async def run_until_yield(
        self,
        *,
        session_id: str,
        lease_epoch: int,
        limits: SessionLimits | None = None,
        cancel_token: CancellationToken | None = None,
    ) -> SessionYield:
        """Drive one leased `Session` until completion, Human Stop, async wait, or failure."""
        eff_limits = limits or SessionLimits(
            max_turns=self._config.max_turns_per_session,
            max_wall_clock_seconds=self._config.max_wall_clock_seconds,
            max_session_cost_micros=self._config.max_session_cost_micros,
            max_parallel_tool_calls=self._config.max_parallel_tool_calls,
            max_inline_tool_result_bytes=self._config.max_inline_tool_result_bytes,
        )
        if isinstance(eff_limits.max_parallel_tool_calls, bool) or (
            eff_limits.max_parallel_tool_calls < 1
        ):
            raise ValidationError(
                "invalid_max_parallel_tool_calls",
                "max_parallel_tool_calls must be >= 1, "
                f"got {eff_limits.max_parallel_tool_calls!r}.",
            )
        token = cancel_token or CancellationToken()
        if token.is_cancelled:
            await self._teardown(session_id, lease_epoch=lease_epoch)
            return SessionYield(kind="paused", session_id=session_id, reason="cancelled")
        heartbeat = self._start_lease_heartbeat(
            session_id=session_id,
            lease_epoch=lease_epoch,
            token=token,
        )
        try:
            return await self._drive_session_loop(
                session_id=session_id,
                lease_epoch=lease_epoch,
                eff_limits=eff_limits,
                token=token,
            )
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat

    async def _preflight_and_converge(
        self,
        *,
        session_id: str,
        lease_epoch: int,
        trace_id: str,
        token: CancellationToken,
    ) -> SessionYield | None:
        if token.is_cancelled:
            return SessionYield(kind="paused", session_id=session_id, reason="cancelled")
        return await converge_interrupted_tool_calls(
            self._db,
            git=self._git,
            company_id=self._company_id,
            session_id=session_id,
            lease_epoch=lease_epoch,
            trace_id=trace_id,
            cancel_token=token,
            config=self._config,
            clock=self._clock,
            recover_task_completion=self._recover_task_completion,
            company_sink=self._company_sink,
            external_dispatcher=self._external_dispatcher,
            sandbox=self._sandbox,
            scrubber=self._scrubber,
        )

    async def _drive_session_loop(
        self,
        *,
        session_id: str,
        lease_epoch: int,
        eff_limits: SessionLimits,
        token: CancellationToken,
    ) -> SessionYield:
        trace_id = new_trace_id()
        recent_fail_sigs: list[str] = []
        consecutive_prose_only = 0
        grace_turns_used = self._load_grace_turns_used(session_id)

        conv_yield = await self._preflight_and_converge(
            session_id=session_id, lease_epoch=lease_epoch, trace_id=trace_id, token=token
        )
        if conv_yield is not None:
            await self._teardown(session_id, lease_epoch=lease_epoch)
            return conv_yield

        while not token.is_cancelled:
            turn_started_mono = self._clock.monotonic()
            fence_yield = await check_ceilings_or_rollover(
                company_id=self._company_id,
                db=self._db,
                git=self._git,
                sandbox=self._sandbox,
                session_id=session_id,
                lease_epoch=lease_epoch,
                limits=eff_limits,
                grace_turns_used=grace_turns_used,
                had_thrash=has_identical_thrash(recent_fail_sigs),
                trace_id=trace_id,
                config=self._config,
                clock=self._clock,
                company_sink=self._company_sink,
                scrubber=self._scrubber,
                blob_store=self._blob_store,
            )
            if fence_yield is not None:
                if fence_yield.reason == "grace_turn_granted":
                    grace_turns_used += 1
                else:
                    await self._teardown(session_id, lease_epoch=lease_epoch)
                    return fence_yield

            prep = await prepare_turn_and_reserve(
                self._db,
                company_id=self._company_id,
                git=self._git,
                llm=self._llm,
                tools=self._tools,
                session_id=session_id,
                lease_epoch=lease_epoch,
                limits=eff_limits,
                trace_id=trace_id,
                config=self._config,
                clock=self._clock,
                company_sink=self._company_sink,
                llm_target_resolver=self._llm_target_resolver,
                llm_key_resolver=self._llm_key_resolver,
                llm_base_url_resolver=self._llm_base_url_resolver,
                sandbox=self._sandbox,
                scrubber=self._scrubber,
                blob_store=self._blob_store,
            )
            if isinstance(prep, SessionYield):
                await self._teardown(session_id, lease_epoch=lease_epoch)
                return prep

            llm_resp, llm_err = await invoke_llm_for_turn(
                self._llm,
                prep.request,
                cancel_token=token,
                scrubber=self._scrubber,
                on_stream_delta=self._on_stream_delta,
            )
            elapsed_ms = max(1, int((self._clock.monotonic() - turn_started_mono) * 1000))
            usage_unknown = bool(llm_err is not None and llm_err.details.get("usage_unknown"))

            post_llm = await commit_llm_turn(
                self._db,
                prep=prep,
                llm_resp=llm_resp,
                elapsed_ms=elapsed_ms,
                consecutive_prose_only=consecutive_prose_only,
                trace_id=trace_id,
                clock=self._clock,
                company_sink=self._company_sink,
                usage_unknown=usage_unknown,
                llm_err=llm_err,
                sandbox=self._sandbox,
                scrubber=self._scrubber,
                blob_store=self._blob_store,
                company_id=self._company_id,
                config=self._config,
            )
            if isinstance(post_llm, SessionYield):
                await self._teardown(session_id, lease_epoch=lease_epoch)
                return post_llm
            consecutive_prose_only = post_llm.next_prose_count
            if not post_llm.tool_calls:
                continue

            tool_started_mono = self._clock.monotonic()
            tool_yield = await execute_ordered_tool_calls(
                ToolDispatchContext(
                    company_id=self._company_id,
                    db=self._db,
                    blob_store=self._blob_store,
                    tools=self._tools,
                    config=self._config,
                    clock=self._clock,
                    scrubber=self._scrubber,
                    session_id=session_id,
                    task_id=prep.session.task_id,
                    agent_id=prep.session.agent_id,
                    agent_slug=prep.agent_slug,
                    isolation_scope=prep.session.isolation_scope,
                    priority_lane=prep.session.priority_lane,
                    lease_epoch=lease_epoch,
                    llm_event_seq=post_llm.llm_event_seq,
                    tool_batch_started_at=tool_started_mono,
                    limits=eff_limits,
                    cancel_token=token,
                    trace_id=trace_id,
                ),
                tool_calls=post_llm.tool_calls,
                recent_fail_sigs=recent_fail_sigs,
            )
            tool_elapsed_ms = max(0, int((self._clock.monotonic() - tool_started_mono) * 1000))
            # session_wait closes the batch before releasing the lease and retiring its sandbox.
            if tool_elapsed_ms > 0 and (tool_yield is None or tool_yield.kind != "waiting_async"):
                self._accumulate_tool_duration(
                    session_id=session_id,
                    lease_epoch=lease_epoch,
                    elapsed_ms=tool_elapsed_ms,
                )
            if tool_yield is not None:
                await self._teardown(session_id, lease_epoch=lease_epoch)
                return tool_yield

        await self._teardown(session_id, lease_epoch=lease_epoch)
        return SessionYield(kind="paused", session_id=session_id, reason="cancelled")
