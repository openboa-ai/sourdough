"""L4 in-process SSE `EventBus` and deterministic `$0`-LLM `CompanyNodeSupervisor`."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from sourdough.company.agents import get_agent
from sourdough.company.event_triggers import dispatch_event_task
from sourdough.company.findings import record_finding
from sourdough.company.presence import compute_presence
from sourdough.company.tasks import (
    WaitOutput,
    block_task,
    create_task,
    prepare_task_creation_git_context,
)
from sourdough.company.triggers import (
    TriggerRecord,
    check_and_trip_circuit_breaker,
    compute_next_cron_fire_for_trigger,
    compute_next_cron_fire_on_or_after_utc_day,
    current_fires_today,
    evaluate_p3_learning_lane_and_deferral,
    get_trigger,
    has_new_learning_outcomes,
    resolve_max_fires_per_day,
)
from sourdough.foundation.clock import Clock, format_utc, utc_date_str, utc_month_start_str
from sourdough.foundation.errors import RateLimitError, SourdoughError
from sourdough.foundation.ids import new_trace_id
from sourdough.foundation.ports import PushWakeSignal
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import CancellationToken
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.session_budget import sweep_expired_and_terminal_reservations
from sourdough.runtime.sessions import (
    claim_next_runnable_session,
    sweep_expired_waiting_sessions,
    transition_session_terminal,
)
from sourdough.security.budget import get_budget_window
from sourdough.security.idempotency import gc_expired_idempotency_keys
from sourdough.security.proposals import mark_expired_proposals

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from sourdough.company.merge_gate import MergeGateService
    from sourdough.company.tasks import PreparedTaskGitContext
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import (
        BlobStore,
        GitProvider,
        RemoteTransport,
        SandboxProvider,
    )
    from sourdough.foundation.types import JsonValue, Provenance
    from sourdough.platform.db.runtime import CompanyDatabase, SqlWriteHandle
    from sourdough.runtime.sessions import SessionRecord
    from sourdough.security.secrets import SecretService

_SANDBOX_SCAN_BATCH = 500
_TRIGGER_SCAN_BATCH = 500
_GATED_MERGE_BATCH = 5


class SessionYieldLike(Protocol):
    """Minimal yield contract returned by `SessionRunner.run_until_yield`."""

    @property
    def kind(self) -> str:
        """Yield category string."""

    @property
    def reason(self) -> str:
        """Human/audit reason string."""


class SessionRunnerPort(Protocol):
    """Decoupled execution port satisfied structurally by `SessionRunner`."""

    async def run_until_yield(
        self,
        *,
        session_id: str,
        lease_epoch: int,
        cancel_token: CancellationToken | None = None,
    ) -> SessionYieldLike:
        """Execute one leased session until terminal state or yield boundary."""


@dataclass(frozen=True, slots=True)
class BusEvent:
    """Ephemeral scrubbed in-process SSE event hint."""

    event: str
    data: dict[str, object]


class CompanyEventBus:
    """In-process pub/sub bus broadcasting ephemeral SSE hints & scrubbed stream deltas."""

    def __init__(
        self,
        *,
        scrubber: SecretScrubber | None = None,
        max_subscribers: int = 32,
    ) -> None:
        """Initialize bounded subscriber registry."""
        self._subscribers: set[asyncio.Queue[BusEvent]] = set()
        self._scrubber = scrubber
        self._max_subscribers = max(1, max_subscribers)

    @property
    def subscriber_count(self) -> int:
        """Return currently active subscriber queue count."""
        return len(self._subscribers)

    def publish(self, event: str, data: dict[str, object]) -> None:
        """Broadcast an ephemeral event to all connected subscribers without blocking."""
        clean_data: dict[str, object] = {}
        for k, v in data.items():
            clean_data[k] = (
                self._scrubber.scrub_text(v) if (isinstance(v, str) and self._scrubber) else v
            )
        msg = BusEvent(event=event, data=clean_data)
        for q in list(self._subscribers):
            if q.full():
                continue
            q.put_nowait(msg)

    async def subscribe(self) -> AsyncGenerator[BusEvent]:
        """Yield live events until the consumer disconnects."""
        if len(self._subscribers) >= self._max_subscribers:
            raise RateLimitError(
                "sse_company_limit_exceeded",
                "Maximum concurrent SSE subscribers for this company reached.",
                remediation="Close existing SSE streams before opening new subscriptions.",
            )
        q: asyncio.Queue[BusEvent] = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        try:
            while True:
                yield await q.get()
        finally:
            self._subscribers.discard(q)


@dataclass(frozen=True, slots=True)
class SupervisorTickSummary:
    """Deterministic summary of one supervisor maintenance + scheduling tick."""

    expired_proposals: int
    settled_reservations: int
    swept_secrets: int
    woken_waits: int
    fired_triggers: int
    claimed_sessions: int
    fulfilled_merges: int
    reaped_blobs: int
    reaped_sandboxes: int


class CompanyNodeSupervisor:
    """Deterministic `$0`-LLM OS monitor, pause-exempt sweepers, trigger firing, and worker loop."""

    def __init__(
        self,
        *,
        company_id: str,
        db: CompanyDatabase,
        git: GitProvider,
        blob_store: BlobStore,
        sandbox: SandboxProvider,
        secret_service: SecretService,
        merge_gate: MergeGateService,
        runner: SessionRunnerPort,
        event_bus: CompanyEventBus,
        config: RuntimeConfig,
        clock: Clock,
        transport: RemoteTransport | None = None,
        is_serving: Callable[[], bool] | None = None,
        scrubber: SecretScrubber | None = None,
    ) -> None:
        """Initialize sovereign node supervisor for one mounted company."""
        self._company_id = company_id
        self._db = db
        self._git = git
        self._blob_store = blob_store
        self._sandbox = sandbox
        self._secrets = secret_service
        self._merge_gate = merge_gate
        self._runner = runner
        self._is_serving = is_serving
        self._bus = event_bus
        self._config = config
        self._clock = clock
        self._transport = transport
        self._event_scrubber = scrubber or SecretScrubber()
        self._last_presence: str | None = None
        self._pending_wake_event_id: str | None = None
        self._active_session_tasks: set[asyncio.Task[None]] = set()
        self._active_session_tokens: set[CancellationToken] = set()
        self._active_merge_tasks: dict[str, asyncio.Task[None]] = {}

    def cancel_active_sessions(self, reason: str = "company_paused") -> int:
        """Signal all in-flight leased sessions immediately (0ms `Company Pause` kill switch)."""
        tokens = tuple(self._active_session_tokens)
        for token in tokens:
            token.cancel(reason)
        return len(tokens)

    def set_transport(self, transport: RemoteTransport | None) -> None:
        """Attach or detach live outbound `RemoteTransport` for push wake notifications."""
        self._transport = transport

    def active_session_count(self) -> int:
        """Count local runners, including attempts still cleaning up after releasing a lease."""
        self._reap_finished_session_tasks()
        return len(self._active_session_tasks)

    def active_merge_count(self) -> int:
        """Return count of currently executing background gated-merge fulfillment tasks."""
        self._reap_finished_merge_tasks()
        return len(self._active_merge_tasks)

    def _reap_finished_session_tasks(self) -> None:
        for task in tuple(self._active_session_tasks):
            if task.done():
                self._on_session_done(task)

    def _on_session_done(self, task: asyncio.Task[None]) -> None:
        # A resumed session may already have a different runner while this one winds down.
        if task not in self._active_session_tasks:
            return
        self._active_session_tasks.remove(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logging.getLogger(__name__).warning(
                "Session worker %s failed: %s", task.get_name(), exc
            )

    def _reap_finished_merge_tasks(self) -> None:
        done_ids = [pid for pid, t in self._active_merge_tasks.items() if t.done()]
        for pid in done_ids:
            task = self._active_merge_tasks.pop(pid)
            if not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    logging.getLogger(__name__).warning(
                        "Gated merge worker %s failed: %s", pid, exc
                    )

    async def drain_active_sessions(self, *, timeout_seconds: float = 10.0) -> None:
        """Wait bounded time for in-flight session & merge tasks, then cancel cleanly."""
        self._reap_finished_session_tasks()
        self._reap_finished_merge_tasks()
        pending = list(self._active_session_tasks) + list(self._active_merge_tasks.values())
        if not pending:
            return
        done, still = await asyncio.wait(pending, timeout=timeout_seconds)
        _ = done
        for task in still:
            task.cancel()
        if still:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*still, return_exceptions=True)
        self._reap_finished_session_tasks()
        self._reap_finished_merge_tasks()

    async def tick(
        self,
        *,
        worker_id: str = "supervisor",
        run_claimed: bool = True,
        wait_for_sessions: bool = True,
    ) -> SupervisorTickSummary:
        """Execute one deterministic `$0`-LLM maintenance, trigger, and worker scheduling pass."""
        trace_id = new_trace_id()
        now = self._clock.now_utc()
        now_iso = format_utc(now)

        expired_count = 0
        settled_res = 0
        woken_waits = 0
        expired_sandboxes: list[str] = []
        with self._db.write_tx() as tx:
            expired_page = mark_expired_proposals(tx, clock=self._clock)
            expired_count = len(expired_page.items)
            for ep in expired_page.items:
                tx.execute(
                    "UPDATE external_actions SET status = 'cancelled', updated_at = ? "
                    "WHERE proposal_id = ? AND status = 'held';",
                    (now_iso, ep.proposal_id),
                )
                _, sbx_ids = transition_session_terminal(
                    tx,
                    session_id=ep.session_id,
                    target_status="cancelled",
                    trace_id=trace_id,
                    clock=self._clock,
                    max_child_result_bytes=self._config.max_child_result_bytes,
                    max_blob_bytes=self._config.max_blob_bytes,
                    max_company_blob_bytes=self._config.max_company_blob_bytes,
                    blob_store=self._blob_store,
                    company_id=self._company_id,
                )
                expired_sandboxes.extend(sbx_ids)
                woken_waits += block_task(
                    tx,
                    cause="proposal_closed",
                    task_id=ep.task_id,
                    clock=self._clock,
                    wait_output=WaitOutput(self._config, self._blob_store, self._company_id),
                )
            settled_res = sweep_expired_and_terminal_reservations(
                tx,
                trace_id=trace_id,
                clock=self._clock,
            )
            gc_expired_idempotency_keys(tx, clock=self._clock)
            woken_waits += sweep_expired_waiting_sessions(
                tx,
                clock=self._clock,
                max_child_result_bytes=self._config.max_child_result_bytes,
                max_blob_bytes=self._config.max_blob_bytes,
                max_company_blob_bytes=self._config.max_company_blob_bytes,
                blob_store=self._blob_store,
                company_id=self._company_id,
            )
            self._run_deterministic_os_sensors(tx)

        for sbx_id in dict.fromkeys(expired_sandboxes):
            with contextlib.suppress(SourdoughError, OSError, RuntimeError):
                await self._sandbox.destroy(sbx_id)

        swept_secrets = self._secrets.sweep_orphaned_and_revoked()
        reaped_blobs = self._blob_store.reap_ephemeral(
            self._company_id,
            cutoff_utc_iso=format_utc(now - timedelta(days=30)),
        )
        reaped_sbx = await self._reap_orphan_sandboxes()

        fired_triggers = 0
        fulfilled_merges = 0
        claimed_sessions = 0
        if not self._config.execution_suspended:
            fired_triggers = self._fire_due_triggers(trace_id=trace_id)
            fulfilled_merges = await self._fulfill_pending_gated_merges(
                worker_id=worker_id,
                trace_id=trace_id,
                wait_for_merges=wait_for_sessions,
            )
            if run_claimed:
                claimed_sessions = await self._claim_and_dispatch_sessions(
                    worker_id=worker_id,
                    wait_for_sessions=wait_for_sessions,
                )

        await self._emit_waiting_on_you_edge_wake(trace_id=trace_id)
        return SupervisorTickSummary(
            expired_proposals=expired_count,
            settled_reservations=settled_res,
            swept_secrets=swept_secrets,
            woken_waits=woken_waits,
            fired_triggers=fired_triggers,
            claimed_sessions=claimed_sessions,
            fulfilled_merges=fulfilled_merges,
            reaped_blobs=reaped_blobs,
            reaped_sandboxes=reaped_sbx,
        )

    def _run_deterministic_os_sensors(self, tx: SqlWriteHandle) -> None:
        now = self._clock.now_utc()
        now_iso = format_utc(now)
        month_str = utc_month_start_str(now)
        month_prefix = month_str[:7]
        company = get_company(tx)

        monthly_dedupe_key = f"critical:operating_budget.monthly_exhausted:{month_prefix}"
        tx.execute(
            "UPDATE findings SET status = 'dismissed', resolved_at = ?, updated_at = ? "
            "WHERE status = 'open' "
            "AND dedupe_key LIKE 'critical:operating_budget.monthly_exhausted:%' "
            "AND dedupe_key <> ?;",
            (now_iso, now_iso, monthly_dedupe_key),
        )
        monthly_exhausted = False
        if company.policy.monthly_budget_micros is not None:
            m_win = get_budget_window(
                tx,
                period_kind="monthly",
                window_date=month_str,
                scope_kind="operating",
                scope_ref="",
            )
            if m_win.spent_micros >= company.policy.monthly_budget_micros:
                monthly_exhausted = True
                cap_micros = company.policy.monthly_budget_micros
                record_finding(
                    tx,
                    kind="anomaly",
                    title=f"Monthly operating budget reached ({month_prefix})",
                    summary=f"Spent {m_win.spent_micros} of {cap_micros} micros.",
                    evidence_refs=(f"budget_window:monthly:{month_str}",),
                    dedupe_key=monthly_dedupe_key,
                    dedupe_across_resolved=True,
                    clock=self._clock,
                )
        if not monthly_exhausted:
            tx.execute(
                "UPDATE findings SET status = 'dismissed', resolved_at = ?, updated_at = ? "
                "WHERE status = 'open' AND dedupe_key = ?;",
                (now_iso, now_iso, monthly_dedupe_key),
            )

        cursor_tid = ""
        while True:
            page = tx.fetch_bounded(
                "SELECT trigger_id FROM triggers "
                "WHERE status = 'active' AND consecutive_failures > 0 AND trigger_id > ? "
                "ORDER BY trigger_id ASC;",
                (cursor_tid,),
                max_rows=_TRIGGER_SCAN_BATCH,
            )
            for row in page.items:
                tid = str(row["trigger_id"])
                cursor_tid = tid
                check_and_trip_circuit_breaker(tx, trigger_id=tid, clock=self._clock)
            if not page.has_more:
                break

    def _is_company_operating_budget_exhausted(
        self,
        tx: SqlWriteHandle,
        *,
        daily_cap: int,
        monthly_cap: int | None,
        day_str: str,
        month_str: str,
    ) -> bool:
        day_win = get_budget_window(
            tx, period_kind="daily", window_date=day_str, scope_kind="operating", scope_ref=""
        )
        if day_win.spent_micros >= daily_cap:
            return True
        if monthly_cap is None:
            return False
        month_win = get_budget_window(
            tx, period_kind="monthly", window_date=month_str, scope_kind="operating", scope_ref=""
        )
        return month_win.spent_micros >= monthly_cap

    def _is_agent_operating_budget_exhausted(
        self,
        tx: SqlWriteHandle,
        *,
        agent_id: str,
        daily_cap: int | None,
        day_str: str,
    ) -> bool:
        if daily_cap is None:
            return False
        agent_win = get_budget_window(
            tx, period_kind="daily", window_date=day_str, scope_kind="operating", scope_ref=agent_id
        )
        return agent_win.spent_micros >= daily_cap

    def _fire_due_triggers(self, *, trace_id: str) -> int:
        fired = 0
        now = self._clock.now_utc()
        now_iso = format_utc(now)
        day_str = utc_date_str(now)
        month_str = utc_month_start_str(now)
        git_ctx = prepare_task_creation_git_context(self._git, company_id=self._company_id)

        with self._db.write_tx() as tx:
            company = get_company(tx)
            if company.status != "active" or company.paused:
                return 0
            company_budget_exhausted = self._is_company_operating_budget_exhausted(
                tx,
                daily_cap=company.policy.daily_budget_micros,
                monthly_cap=company.policy.monthly_budget_micros,
                day_str=day_str,
                month_str=month_str,
            )
            cursor_tid = ""
            while True:
                page = tx.fetch_bounded(
                    "SELECT trigger_id FROM triggers "
                    "WHERE status='active' AND kind <> 'event' "
                    "AND next_fire_at <= ? AND trigger_id > ? "
                    "UNION SELECT i.trigger_id FROM trigger_inputs i "
                    "JOIN triggers tr ON tr.trigger_id=i.trigger_id "
                    "WHERE i.delivered_task_id IS NULL AND tr.status='active' AND i.trigger_id > ? "
                    "AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.trigger_id=i.trigger_id "
                    "AND t.status NOT IN ('done','cancelled')) ORDER BY 1;",
                    (now_iso, cursor_tid, cursor_tid),
                    max_rows=_TRIGGER_SCAN_BATCH,
                )
                for row in page.items:
                    tid = str(row["trigger_id"])
                    cursor_tid = tid
                    trig = get_trigger(tx, tid)
                    if trig.kind == "event":
                        if (
                            dispatch_event_task(
                                tx,
                                trigger=trig,
                                git_ctx=git_ctx,
                                config=self._config,
                                clock=self._clock,
                                trace_id=trace_id,
                                scrubber=self._event_scrubber,
                            )
                            is not None
                        ):
                            fired += 1
                    elif self._try_fire_single_trigger(
                        tx,
                        trig=trig,
                        company_budget_exhausted=company_budget_exhausted,
                        trace_id=trace_id,
                        git_ctx=git_ctx,
                    ):
                        fired += 1
                if not page.has_more:
                    break
        return fired

    def _defer_if_operating_budget_exhausted(
        self,
        tx: SqlWriteHandle,
        *,
        trig: TriggerRecord,
        agent_id: str,
        agent_daily_cap: int | None,
        company_budget_exhausted: bool,
        now: datetime,
        now_iso: str,
        day_str: str,
    ) -> bool:
        exhausted = company_budget_exhausted or self._is_agent_operating_budget_exhausted(
            tx,
            agent_id=agent_id,
            daily_cap=agent_daily_cap,
            day_str=day_str,
        )
        if not exhausted:
            return False
        if trig.kind == "cron":
            tx.execute(
                "UPDATE triggers SET next_fire_at = ?, updated_at = ? WHERE trigger_id = ?;",
                (compute_next_cron_fire_for_trigger(trig, now), now_iso, trig.trigger_id),
            )
        return True

    def _try_fire_single_trigger(
        self,
        tx: SqlWriteHandle,
        *,
        trig: TriggerRecord,
        company_budget_exhausted: bool,
        trace_id: str,
        git_ctx: PreparedTaskGitContext,
    ) -> bool:
        now = self._clock.now_utc()
        now_iso = format_utc(now)
        day_str = utc_date_str(now)
        agent = get_agent(tx, trig.owner_agent_id)
        if agent.status != "active":
            return False

        if self._defer_if_operating_budget_exhausted(
            tx,
            trig=trig,
            agent_id=agent.agent_id,
            agent_daily_cap=agent.policy.daily_operating_budget_micros,
            company_budget_exhausted=company_budget_exhausted,
            now=now,
            now_iso=now_iso,
            day_str=day_str,
        ):
            return False

        active_task = tx.fetchone(
            "SELECT task_id, status FROM tasks WHERE trigger_id = ? "
            "AND status NOT IN ('done', 'cancelled') LIMIT 1;",
            (trig.trigger_id,),
        )
        if active_task is not None:
            if str(active_task["status"]) in {"blocked", "waiting_human"}:
                tx.execute(
                    "UPDATE triggers SET coalesced_since = COALESCE(coalesced_since, ?), "
                    "updated_at = ? WHERE trigger_id = ?;",
                    (now_iso, now_iso, trig.trigger_id),
                )
            if trig.kind == "cron":
                tx.execute(
                    "UPDATE triggers SET next_fire_at = ?, updated_at = ? WHERE trigger_id = ?;",
                    (
                        compute_next_cron_fire_for_trigger(trig, now),
                        now_iso,
                        trig.trigger_id,
                    ),
                )
            return False

        company = get_company(tx)
        fires_so_far = current_fires_today(trig, day_str)
        max_per_day = resolve_max_fires_per_day(
            trig,
            default_learning_max=company.policy.learning_bounds.max_learning_fires_per_day,
        )
        if self._defer_if_trigger_admission_blocked(
            tx,
            trig=trig,
            fires_so_far=fires_so_far,
            max_per_day=max_per_day,
            now=now,
            now_iso=now_iso,
        ):
            return False

        learning_ctx: dict[str, JsonValue] | None = None
        ses_lane = trig.priority_lane
        ses_not_before: str | None = None
        if trig.is_learning_trigger:
            if not has_new_learning_outcomes(
                tx,
                trigger=trig,
                agent_model_preference=agent.model_preference,
                clock=self._clock,
            ):
                tx.execute(
                    "UPDATE triggers SET next_fire_at = ?, updated_at = ? WHERE trigger_id = ?;",
                    (
                        compute_next_cron_fire_for_trigger(trig, now),
                        now_iso,
                        trig.trigger_id,
                    ),
                )
                return False
            ses_lane, ses_not_before = evaluate_p3_learning_lane_and_deferral(
                tx,
                trigger=trig,
                clock=self._clock,
            )
            learning_ctx = {
                "window_end_at": format_utc(now - timedelta(seconds=60)),
                "launch_model_preference": agent.model_preference,
            }

        title = str(trig.spec.get("title") or "").strip() or (
            f"Continual learning ({agent.slug})"
            if trig.is_learning_trigger
            else f"Trigger {trig.trigger_id}"
        )
        desc = trig.task_description()
        raw_prov = trig.spec.get("initial_prompt_provenance")
        initial_prov: Provenance | None = (
            "untrusted_external" if raw_prov == "untrusted_external" else None
        )
        create_task(
            tx,
            git_context=git_ctx,
            title=title,
            description=desc,
            clock=self._clock,
            config=self._config,
            actor_type="system",
            actor_id=trig.trigger_id,
            trace_id=trace_id,
            owner_agent_id=trig.owner_agent_id,
            priority_lane=trig.priority_lane,
            session_priority_lane=ses_lane,
            trigger_id=trig.trigger_id,
            learning_context=learning_ctx,
            session_not_before_at=ses_not_before,
            initial_prompt_provenance=initial_prov,
        )
        fires_today = fires_so_far + 1
        if trig.kind == "timer":
            tx.execute(
                "UPDATE triggers SET status = 'fired', fires_today = ?, fires_window_date = ?, "
                "last_fired_at = ?, next_fire_at = NULL, coalesced_since = NULL, updated_at = ? "
                "WHERE trigger_id = ?;",
                (fires_today, day_str, now_iso, now_iso, trig.trigger_id),
            )
        else:
            next_fire = (
                compute_next_cron_fire_on_or_after_utc_day(trig, now)
                if (max_per_day is not None and fires_today >= max_per_day)
                else compute_next_cron_fire_for_trigger(trig, now)
            )
            tx.execute(
                "UPDATE triggers SET fires_today = ?, fires_window_date = ?, last_fired_at = ?, "
                "next_fire_at = ?, coalesced_since = NULL, updated_at = ? WHERE trigger_id = ?;",
                (fires_today, day_str, now_iso, next_fire, now_iso, trig.trigger_id),
            )
        return True

    def _defer_if_trigger_admission_blocked(
        self,
        tx: SqlWriteHandle,
        *,
        trig: TriggerRecord,
        fires_so_far: int,
        max_per_day: int | None,
        now: datetime,
        now_iso: str,
    ) -> bool:
        if self._defer_if_trigger_capped(
            tx,
            trig=trig,
            fires_so_far=fires_so_far,
            max_per_day=max_per_day,
            now=now,
            now_iso=now_iso,
        ):
            return True
        return self._defer_if_company_saturated(tx, trig=trig, now=now, now_iso=now_iso)

    def _defer_if_trigger_capped(
        self,
        tx: SqlWriteHandle,
        *,
        trig: TriggerRecord,
        fires_so_far: int,
        max_per_day: int | None,
        now: datetime,
        now_iso: str,
    ) -> bool:
        if max_per_day is None or fires_so_far < max_per_day:
            return False
        if trig.kind == "cron":
            tx.execute(
                "UPDATE triggers SET next_fire_at = ?, updated_at = ? WHERE trigger_id = ?;",
                (
                    compute_next_cron_fire_on_or_after_utc_day(trig, now),
                    now_iso,
                    trig.trigger_id,
                ),
            )
        return True

    def _defer_if_company_saturated(
        self,
        tx: SqlWriteHandle,
        *,
        trig: TriggerRecord,
        now: datetime,
        now_iso: str,
    ) -> bool:
        cnt_row = tx.fetchone(
            "SELECT COUNT(*) AS c FROM tasks WHERE status NOT IN ('done', 'cancelled');"
        )
        if cnt_row is None or int(cnt_row["c"] or 0) < self._config.max_active_tasks_per_company:
            return False
        if trig.kind == "cron":
            tx.execute(
                "UPDATE triggers SET coalesced_since = COALESCE(coalesced_since, ?), "
                "next_fire_at = ?, updated_at = ? WHERE trigger_id = ?;",
                (
                    now_iso,
                    compute_next_cron_fire_for_trigger(trig, now),
                    now_iso,
                    trig.trigger_id,
                ),
            )
        else:
            tx.execute(
                "UPDATE triggers SET coalesced_since = COALESCE(coalesced_since, ?), "
                "updated_at = ? WHERE trigger_id = ?;",
                (now_iso, now_iso, trig.trigger_id),
            )
        return True

    async def _run_gated_merge_fulfillment(
        self,
        *,
        proposal_id: str,
        worker_id: str,
        trace_id: str,
    ) -> bool:
        sha = await self._merge_gate.fulfill_approved_gated_merge(
            proposal_id=proposal_id,
            worker_id=worker_id,
            trace_id=trace_id,
        )
        if sha is not None:
            self._bus.publish("task.merged", {"proposal_id": proposal_id, "commit_sha": sha})
            return True
        return False

    def _select_claimable_gated_merges(
        self,
        *,
        max_rows: int,
        exclude_ids: frozenset[str] = frozenset(),
    ) -> tuple[str, ...]:
        now_iso = format_utc(self._clock.now_utc())
        selected: list[str] = []
        last_created = ""
        last_pid = ""
        with self._db.read_conn() as ro:
            company = get_company(ro)
            if company.status != "active" or company.paused:
                return ()
            while len(selected) < max_rows:
                page = ro.fetch_bounded(
                    "SELECT p.proposal_id, p.created_at "
                    "FROM proposals p "
                    "JOIN tasks t ON t.task_id = p.task_id "
                    "JOIN agents a ON a.agent_id = t.owner_agent_id "
                    "WHERE p.status = 'approved' "
                    "AND p.fulfillment_status = 'pending' "
                    "AND t.status = 'waiting_human' "
                    "AND a.status = 'active' "
                    "AND (p.fulfillment_lease_expires_at IS NULL "
                    "OR p.fulfillment_lease_expires_at < ?) "
                    "AND (p.created_at > ? OR (p.created_at = ? AND p.proposal_id > ?)) "
                    "ORDER BY p.created_at ASC, p.proposal_id ASC;",
                    (now_iso, last_created, last_created, last_pid),
                    max_rows=max(max_rows, _GATED_MERGE_BATCH),
                )
                for row in page.items:
                    pid = str(row["proposal_id"])
                    last_created = str(row["created_at"])
                    last_pid = pid
                    if pid in exclude_ids:
                        continue
                    selected.append(pid)
                    if len(selected) >= max_rows:
                        break
                if not page.has_more:
                    break
        return tuple(selected)

    async def _fulfill_pending_gated_merges(
        self,
        *,
        worker_id: str,
        trace_id: str,
        wait_for_merges: bool = True,
    ) -> int:
        self._reap_finished_merge_tasks()
        if wait_for_merges:
            proposal_ids = self._select_claimable_gated_merges(max_rows=_GATED_MERGE_BATCH)
            fulfilled = 0
            for pid in proposal_ids:
                if await self._run_gated_merge_fulfillment(
                    proposal_id=pid,
                    worker_id=worker_id,
                    trace_id=trace_id,
                ):
                    fulfilled += 1
            return fulfilled

        max_concurrent_merges = 2
        slots = max_concurrent_merges - len(self._active_merge_tasks)
        if slots <= 0:
            return 0
        proposal_ids = self._select_claimable_gated_merges(
            max_rows=slots,
            exclude_ids=frozenset(self._active_merge_tasks),
        )
        spawned = 0
        for pid in proposal_ids:

            async def _bg_fulfill(target_pid: str = pid) -> None:
                await self._run_gated_merge_fulfillment(
                    proposal_id=target_pid,
                    worker_id=worker_id,
                    trace_id=trace_id,
                )

            self._active_merge_tasks[pid] = asyncio.create_task(_bg_fulfill())
            spawned += 1
        return spawned

    def _claim_session(self, worker_id: str, *, reusing_worker: bool) -> SessionRecord | None:
        if self._config.execution_suspended or (self._is_serving and not self._is_serving()):
            return None
        with self._db.write_tx() as tx:
            limit = get_company(tx).policy.max_concurrent_sessions
            # Bound attempts still cleaning up. SQLite owns live capacity and priority.
            projected = len(self._active_session_tasks) + (0 if reusing_worker else 1)
            if projected > 2 * limit:
                return None
            return claim_next_runnable_session(
                tx,
                worker_id=worker_id,
                lease_ttl_seconds=self._config.lease_ttl_seconds,
                max_concurrent_sessions=limit,
                clock=self._clock,
            )

    async def _run_claimed_session(self, claimed: SessionRecord) -> str:
        token = CancellationToken()
        self._active_session_tokens.add(token)
        try:
            result = await self._runner.run_until_yield(
                session_id=claimed.session_id,
                lease_epoch=claimed.lease_epoch,
                cancel_token=token,
            )
        finally:
            self._active_session_tokens.discard(token)
        self._bus.publish(
            "session.yield",
            {"session_id": claimed.session_id, "kind": result.kind, "reason": result.reason},
        )
        return result.kind

    async def _run_worker(self, worker_id: str, claimed: SessionRecord) -> None:
        """Reuse a released slot while the mounted node is serving and work is ready."""
        while True:
            kind = await self._run_claimed_session(claimed)
            if self._is_serving is None or kind not in (
                "completed",
                "waiting_async",
                "waiting_proposal",
                "rolled_over",
            ):
                return
            # Let other leases, shutdown and cancellation proceed even for synchronous tools.
            await asyncio.sleep(0)
            following = self._claim_session(worker_id, reusing_worker=True)
            if following is None:
                return
            claimed = following
            task = asyncio.current_task()
            if task is not None:
                task.set_name(f"{claimed.session_id}/{claimed.lease_epoch}")

    async def _claim_and_dispatch_sessions(
        self,
        *,
        worker_id: str,
        wait_for_sessions: bool,
    ) -> int:
        self._reap_finished_session_tasks()
        spawned = 0
        while (claimed := self._claim_session(worker_id, reusing_worker=False)) is not None:
            if wait_for_sessions:
                await self._run_claimed_session(claimed)
                return 1
            task = asyncio.create_task(
                self._run_worker(worker_id, claimed),
                name=f"{claimed.session_id}/{claimed.lease_epoch}",
            )
            self._active_session_tasks.add(task)
            task.add_done_callback(self._on_session_done)
            spawned += 1
        return spawned

    async def _reap_orphan_sandboxes(self) -> int:
        active_ids: set[str] = set(self._merge_gate.active_sandbox_ids())
        cursor_sid = ""
        with self._db.read_conn() as ro:
            while True:
                page = ro.fetch_bounded(
                    "SELECT session_id, sandbox_id FROM sessions "
                    "WHERE sandbox_id IS NOT NULL AND session_id > ? ORDER BY session_id ASC;",
                    (cursor_sid,),
                    max_rows=_SANDBOX_SCAN_BATCH,
                )
                for row in page.items:
                    cursor_sid = str(row["session_id"])
                    if row["sandbox_id"]:
                        active_ids.add(str(row["sandbox_id"]))
                if not page.has_more:
                    break
        return await self._sandbox.reap_orphans(
            batch_limit=100,
            min_age_seconds=60,
            is_active_fn=lambda sid: (
                sid in active_ids or sid in self._merge_gate.active_sandbox_ids()
            ),
            company_id=self._company_id,
        )

    async def _emit_waiting_on_you_edge_wake(self, *, trace_id: str) -> None:
        with self._db.read_conn() as ro:
            company = get_company(ro)
            snap = compute_presence(ro, clock=self._clock)
        prev = self._last_presence
        self._last_presence = snap.presence
        if snap.presence != "waiting_on_you":
            self._pending_wake_event_id = None
            return
        if prev != "waiting_on_you":
            self._bus.publish(
                "presence.changed", {"presence": snap.presence, "reasons": list(snap.reasons)}
            )
            self._pending_wake_event_id = trace_id
        if (
            self._pending_wake_event_id is not None
            and self._transport is not None
            and self._transport.is_connected
        ):
            delivered = await self._transport.emit_push_wake(
                PushWakeSignal(
                    node_id=company.node_id,
                    urgency="waiting_on_you",
                    event_id=self._pending_wake_event_id,
                ),
            )
            if delivered:
                self._pending_wake_event_id = None
