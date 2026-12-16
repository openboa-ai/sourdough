"""L2 Priority Scheduler, Worker Session Lifecycle, Budget Enforcement, and `start == recover`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal

from sourdough.company import session_ops as sop
from sourdough.company import tasks as tk
from sourdough.company import triggers as tr
from sourdough.company.session_ops import McpSessionRegistry
from sourdough.company.triggers import TriggerEvaluator
from sourdough.company.validators import await_shielded, policy_from_mapping
from sourdough.domain.clock import format_utc, now_utc_str, utc_day_key, utc_month_key
from sourdough.domain.errors import SourdoughError
from sourdough.domain.types import WorkerSessionRequest, WorkerSessionResult
from sourdough.platform.db import DatabaseError

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Callable, Mapping

    from sourdough.company.company import CompanyService
    from sourdough.company.merge_gate import MergeGate
    from sourdough.company.proposals import ProposalService
    from sourdough.domain.ports import SandboxProvider, WorkerPort
    from sourdough.domain.types import CompanyPolicy, HarnessKind, TaskMode
    from sourdough.platform.db import ReadSqlTx, SqlTx
    from sourdough.platform.llm_codec import ProviderName, ProxyUsage
    from sourdough.platform.llm_proxy import LlmBudgetProxy

InterruptReason = Literal["pause", "shutdown", "budget", "cancel"]
SessionEndStatus = Literal["completed", "failed", "cancelled", "interrupted"]
_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)

_HARNESS_PROVIDER: Final[Mapping[HarnessKind, ProviderName | None]] = MappingProxyType(
    {
        "codex": "openai",
        "claude": "anthropic",
        "gemini": "google",
        "scripted": None,
    }
)
_COMPANY_BUDGET_PREFIXES: Final[tuple[str, str]] = (
    "budget_exhausted:company_daily:",
    "budget_exhausted:company_monthly:",
)


@dataclass(frozen=True, slots=True)
class _SessionSpec:
    session_id: str
    task_id: str
    agent_id: str
    task_row: dict[str, object]
    harness: HarnessKind
    model: str
    mode: TaskMode
    log_path: pathlib.Path
    policy: CompanyPolicy
    llm_secret_ref: str | None


@dataclass(frozen=True, slots=True)
class _SettleCtx:
    spec: _SessionSpec
    result: WorkerSessionResult
    now: str
    day_key: str
    month_key: str
    used_proxy: bool
    is_paused: bool
    interrupt_reason: InterruptReason | None


def _can_checkpoint_active_session_tx(
    tx: ReadSqlTx,
    *,
    mode: object,
    session_id: str,
    task: Mapping[str, object] | None,
    start_sha: str,
) -> bool:
    """True if this active standard session owns unsubmitted WIP (incl. resolved decision)."""
    if mode != "standard" or task is None or task.get("pending_merge_id") is not None:
        return False
    tid, t_st = str(task["task_id"]), str(task["status"])
    if sop.should_checkpoint_standard_tx(tx, tid, t_st):
        return True
    if t_st != "queued":
        return False
    ses = tx.fetchone("SELECT status FROM sessions WHERE session_id = ?", (session_id,))
    if ses is None or ses["status"] != "running":
        return False
    if start_sha and str(task.get("base_sha") or "") != start_sha:
        return False
    return (
        tx.fetchone(
            "SELECT 1 FROM proposals WHERE session_id = ? AND action_kind != 'gated_merge' LIMIT 1",
            (session_id,),
        )
        is not None
    )


@dataclass(slots=True)
class _ActiveSession:
    task_id: str
    agent_id: str
    run_task: asyncio.Task[None]
    mode: TaskMode = "standard"
    worker: WorkerPort | None = None
    proxy_metered: bool = False
    interrupt_reason: InterruptReason | None = None
    settled: bool = False


class Scheduler:
    """Priority worker dispatcher, live budget guard, `0ms` Pause hook, and `start == recover`."""

    def __init__(
        self,
        *,
        company: CompanyService,
        merge_gate: MergeGate,
        proposals: ProposalService,
        sandbox: SandboxProvider,
        worker_factory: Callable[[HarnessKind], WorkerPort],
        mcp_registry: McpSessionRegistry,
        mcp_url: str,
        llm_proxy: LlmBudgetProxy | None = None,
        llm_proxy_base_url: str | None = None,
        tick_interval_seconds: float = 0.5,
    ) -> None:
        """Bind L2 services, sandbox, worker factory, MCP registry, and optional BYOK LLM proxy."""
        self._company, self._merge_gate, self._proposals = company, merge_gate, proposals
        self._sandbox, self._worker_factory = sandbox, worker_factory
        self._mcp_registry, self._mcp_url = mcp_registry, mcp_url
        self._llm_proxy, self._llm_proxy_base_url = llm_proxy, llm_proxy_base_url
        self._tick_interval = tick_interval_seconds
        self._triggers = TriggerEvaluator(company=company, sandbox=sandbox)
        self._lock = threading.RLock()
        self._sessions: dict[str, _ActiveSession] = {}
        self._bg_cancels: set[asyncio.Task[None]] = set()
        self._loop_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_tick_error: str | None = None
        # Prepend 0ms synchronous token revocations before any async drain/kill pause hooks.
        self._company.register_pause_hook(self._mcp_registry.revoke_all, urgent=True)
        if self._llm_proxy is not None:
            self._company.register_pause_hook(self._llm_proxy.revoke_all, urgent=True)
        self._company.register_pause_hook(self.cancel_all_sessions)
        self._company.register_agent_pause_hook(self._cancel_agent_sessions_sync)

    def _cancel_agent_sessions_sync(self, agent_id: str) -> None:
        """Immediately revoke tokens and schedule background kill for a paused agent."""
        with self._lock:
            targets = [
                (sid, sess.run_task)
                for sid, sess in self._sessions.items()
                if sess.agent_id == agent_id
            ]
            for sid, _ in targets:
                sess = self._sessions[sid]
                if sess.interrupt_reason is None:
                    sess.interrupt_reason = "pause"
        for sid, r_task in targets:
            self._revoke_session_tokens(sid)
            if not r_task.done():
                self._schedule_bg_cancel(sid, r_task, reason="pause")

    def _revoke_session_tokens(self, session_id: str) -> None:
        self._mcp_registry.revoke_session(session_id)
        if self._llm_proxy is not None:
            self._llm_proxy.revoke_session(session_id)

    def _log_budget_hit_tx(self, tx: SqlTx, hit: tuple[str, str]) -> None:
        title = (
            "Review daily budget cap reached"
            if hit[0].startswith("review_budget_exhausted:")
            else "Operating budget limit reached"
        )
        self._company.record_finding_tx(
            tx,
            dedup_key=hit[0],
            severity="warning",
            title=title,
            summary=hit[1],
            update_if_exists=False,
        )

    def active_session_ids(self) -> tuple[str, ...]:
        """Return currently running session IDs."""
        with self._lock:
            return tuple(self._sessions)

    def _schedule_bg_cancel(
        self, session_id: str, run_task: asyncio.Task[None], *, reason: InterruptReason = "budget"
    ) -> None:
        def _spawn() -> None:
            t = asyncio.create_task(self.cancel_session(session_id, reason=reason))
            with self._lock:
                self._bg_cancels.add(t)
            t.add_done_callback(self._discard_bg_cancel)

        with contextlib.suppress(RuntimeError):
            run_task.get_loop().call_soon_threadsafe(_spawn)

    def _discard_bg_cancel(self, task: asyncio.Task[None]) -> None:
        with self._lock:
            self._bg_cancels.discard(task)
        with contextlib.suppress(asyncio.CancelledError, SourdoughError, OSError, RuntimeError):
            _ = task.exception()

    async def cancel_session(self, session_id: str, *, reason: InterruptReason = "cancel") -> None:
        """Immediately revoke session tokens, kill the worker, and await clean settlement."""
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is not None and sess.interrupt_reason is None:
                sess.interrupt_reason = reason
            worker = sess.worker if sess is not None else None
            run_task = sess.run_task if sess is not None else None
        self._revoke_session_tokens(session_id)
        if worker is not None:
            with contextlib.suppress(SourdoughError, OSError, RuntimeError):
                await worker.kill_session(session_id)
        if run_task is not None and not run_task.done():
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run_task

    async def cancel_task_sessions(
        self, task_id: str, *, reason: InterruptReason = "cancel"
    ) -> int:
        """Cancel any active worker session bound to `task_id`."""
        with self._lock:
            sids = [sid for sid, sess in self._sessions.items() if sess.task_id == task_id]
        for sid in sids:
            await self.cancel_session(sid, reason=reason)
        return len(sids)

    async def cancel_all_sessions(self, *, reason: InterruptReason = "pause") -> None:
        """`0ms` kill hook invoked on Company Pause or shutdown: revoke tokens and kill all."""
        self._mcp_registry.revoke_all()
        if self._llm_proxy is not None:
            self._llm_proxy.revoke_all()
        with self._lock:
            sids = list(self._sessions)
            for sid in sids:
                sess = self._sessions[sid]
                if sess.interrupt_reason is None:
                    sess.interrupt_reason = reason
        await asyncio.gather(
            self._triggers.cancel_all_prechecks(),
            *(self.cancel_session(sid, reason=reason) for sid in sids),
            return_exceptions=True,
        )

    def record_proxy_usage(self, session_id: str, usage: ProxyUsage) -> None:
        """Live `LlmBudgetProxy` callback: meter exact micros, log Finding, and kill on cap."""
        now_dt = self._company.clock.now_utc()
        now, day_key, month_key = format_utc(now_dt), utc_day_key(now_dt), utc_month_key(now_dt)
        hit: tuple[str, str] | None = None
        agent_id = ""
        with self._lock:
            is_active = session_id in self._sessions
        with self._company.db.write_tx() as tx:
            ses = tx.fetchone(
                "SELECT agent_id, mode, status FROM sessions WHERE session_id = ?", (session_id,)
            )
            if ses is None or (ses["status"] != "running" and not is_active):
                return
            with self._lock:
                active = self._sessions.get(session_id)
                if active is not None:
                    active.proxy_metered = True
            agent_id = str(ses["agent_id"])
            ses_mode = tk.coerce_task_mode(ses["mode"])
            comp = self._company.require_company_row(tx)
            cid, policy = (
                str(comp["company_id"]),
                policy_from_mapping(json.loads(str(comp["policy_json"]))),
            )
            tx.execute(
                "UPDATE sessions SET input_tokens = COALESCE(input_tokens, 0) + ?, "
                "cached_input_tokens = COALESCE(cached_input_tokens, 0) + ?, "
                "output_tokens = COALESCE(output_tokens, 0) + ?, "
                "cost_micros = COALESCE(cost_micros, 0) + ?, cost_basis = ? WHERE session_id = ?",
                (
                    usage.input_tokens,
                    usage.cached_input_tokens,
                    usage.output_tokens,
                    usage.cost_micros,
                    usage.cost_basis,
                    session_id,
                ),
            )
            sop.increment_budget_windows_tx(
                tx,
                company_id=cid,
                agent_id=agent_id,
                day_key=day_key,
                month_key=month_key,
                cost_micros=usage.cost_micros,
                now=now,
                mode=ses_mode,
            )
            hit = sop.budget_exhaustion_reason_tx(
                tx,
                company_id=cid,
                agent_id=agent_id,
                policy=policy,
                day_key=day_key,
                month_key=month_key,
                mode=ses_mode,
            )
            if hit is not None:
                self._log_budget_hit_tx(tx, hit)
        if hit is not None:
            self._enforce_budget_cap(hit[0], trigger_session_id=session_id, agent_id=agent_id)

    def _enforce_budget_cap(
        self, dedup_key: str, *, trigger_session_id: str, agent_id: str
    ) -> None:
        is_company = dedup_key.startswith(_COMPANY_BUDGET_PREFIXES)
        is_review_cap = dedup_key.startswith("review_budget_exhausted:")
        with self._lock:
            targets = [
                (sid, sess.run_task)
                for sid, sess in self._sessions.items()
                if (
                    (sess.mode == "review" or sid == trigger_session_id)
                    if is_review_cap
                    else (is_company or sid == trigger_session_id or sess.agent_id == agent_id)
                )
            ]
            for sid, _ in targets:
                sess = self._sessions[sid]
                if sess.interrupt_reason is None:
                    sess.interrupt_reason = "budget"
        if not any(sid == trigger_session_id for sid, _ in targets):
            self._revoke_session_tokens(trigger_session_id)
        for sid, r_task in targets:
            self._revoke_session_tokens(sid)
            if not r_task.done():
                self._schedule_bg_cancel(sid, r_task)

    async def _recover_one_orphan(self, orow: dict[str, object], now: str) -> int:
        sid, tid, base_ref = (
            str(orow["session_id"]),
            str(orow["task_id"]),
            str(orow["base_sha"] or ""),
        )
        clone_dir = self._company.git_ws.clones_root / sid
        with self._company.db.read_tx() as rtx:
            t_pre = rtx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (tid,))
            can_chk = _can_checkpoint_active_session_tx(
                rtx, mode=orow["mode"], session_id=sid, task=t_pre, start_sha=base_ref
            )
        chk_sha, chk_err = None, None
        if can_chk and base_ref and clone_dir.exists():
            chk_sha, chk_err = await asyncio.to_thread(
                sop.checkpoint_clone_sync,
                self._company,
                clone_dir=clone_dir,
                base_sha=base_ref,
                task_id=tid,
                summary="crash checkpoint",
            )
        with self._company.db.write_tx() as tx:
            trow = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (tid,))
            can_adopt = _can_checkpoint_active_session_tx(
                tx, mode=orow["mode"], session_id=sid, task=trow, start_sha=base_ref
            )
            cur = tx.execute(
                "UPDATE sessions SET status = 'interrupted', finished_at = ?, "
                f"cost_basis = {sop.CRASH_COST_BASIS_SQL} "
                "WHERE session_id = ? AND status = 'running'",
                (now, sid),
            )
            if cur.rowcount != 1:
                return 0
            t_status = str(trow["status"]) if trow is not None else "done"
            if t_status == "running":
                nxt = "waiting_children" if tk.count_open_children_tx(tx, tid) > 0 else "queued"
                tx.execute(
                    "UPDATE tasks SET status = ?, base_sha = COALESCE(?, base_sha), "
                    "head_sha = COALESCE(?, head_sha), updated_at = ? "
                    "WHERE task_id = ? AND status = 'running'",
                    (nxt, chk_sha, chk_sha, now, tid),
                )
            elif can_adopt and chk_sha is not None:
                tx.execute(
                    "UPDATE tasks SET base_sha = ?, head_sha = ?, updated_at = ? "
                    "WHERE task_id = ? AND status = ?",
                    (chk_sha, chk_sha, now, tid, t_status),
                )
            if can_adopt and chk_err is not None:
                self._company.append_task_update(
                    tx, task_id=tid, source="system", text=f"Crash checkpoint failed: {chk_err}"
                )
            return 1

    async def _recover_orphaned_sessions(self, now: str) -> tuple[int, int]:
        interrupted, cursor = 0, ""
        while True:
            with self._company.db.read_tx() as tx:
                orphans, trunc = tx.fetch_bounded(
                    "SELECT s.session_id, s.task_id, t.mode, t.status AS task_status, t.base_sha "
                    "FROM sessions s JOIN tasks t ON t.task_id = s.task_id "
                    "WHERE s.status = 'running' AND s.session_id > ? ORDER BY s.session_id ASC",
                    (cursor,),
                    limit=500,
                )
            if not orphans:
                break
            for orow in orphans:
                cursor = str(orow["session_id"])
                interrupted += await self._recover_one_orphan(orow, now)
            if not trunc:
                break
        tk.recover_orphaned_running_tasks(self._company, now)
        return interrupted, tk.wake_ready_parents(self._company, now)

    async def recover_on_startup(self) -> dict[str, int]:
        """Execute deterministic `start == recover` crash convergence before opening listeners."""
        now = now_utc_str(self._company.clock)
        res = {
            "reaped_sandboxes": await self._sandbox.reap_orphans(),
            "merges_converged": await self._merge_gate.reconcile_pending_merges(),
            "unknown_actions": self._proposals.reconcile_executing_actions_on_startup(),
        }
        interrupted, woken = await self._recover_orphaned_sessions(now)
        for root in (self._company.git_ws.clones_root, self._company.git_ws.staging_root):
            await asyncio.to_thread(sop.clean_dir_children_sync, root)
        return {**res, "interrupted_sessions": interrupted, "woken_parents": woken}

    def _resolve_llm_secret_ref_tx(self, tx: SqlTx, provider: ProviderName | None) -> str | None:
        if provider is None or self._llm_proxy is None or not self._llm_proxy_base_url:
            return None
        for slug in (f"{provider}-api-key", provider):
            row = tx.fetchone(
                "SELECT secret_id FROM secrets WHERE scope = 'llm_provider' "
                "AND status = 'active' AND slug = ?",
                (slug,),
            )
            if row is not None:
                return str(row["secret_id"])
        return None

    async def tick_triggers(self) -> int:
        """Evaluate due `$0`-idle cron/timer triggers."""
        return await self._triggers.tick()

    def _effective_max_concurrent(self, policy: CompanyPolicy) -> int:
        cap = getattr(self._sandbox, "max_concurrent_sessions", None)
        if isinstance(cap, int) and not isinstance(cap, bool) and cap >= 1:
            return min(policy.max_concurrent_sessions, cap)
        return policy.max_concurrent_sessions

    async def tick_dispatch(self) -> int:
        """Wake ready parents and dispatch highest-priority tasks across keyset pages."""
        now_dt = self._company.clock.now_utc()
        now, day_key, month_key = format_utc(now_dt), utc_day_key(now_dt), utc_month_key(now_dt)
        tk.wake_ready_parents(self._company, now)
        with self._company.db.read_tx() as tx:
            comp = tx.fetchone(
                "SELECT company_id, status, policy_json FROM company WHERE singleton_slot = 1"
            )
            if comp is None or comp["status"] != "active":
                return 0
            cid, policy = (
                str(comp["company_id"]),
                policy_from_mapping(json.loads(str(comp["policy_json"]))),
            )
        with self._lock:
            slots = max(0, self._effective_max_concurrent(policy) - len(self._sessions))
        if slots == 0:
            return 0
        main_sha: str | None = None
        launched, cur_prio, cur_created, cur_id = 0, -1, "", ""
        while launched < slots:
            with self._company.db.read_tx() as tx:
                cands, trunc = tx.fetch_bounded(
                    "SELECT t.task_id, t.agent_id, t.mode, t.priority, t.created_at, t.base_sha "
                    "FROM tasks t JOIN agents a ON a.agent_id = t.agent_id "
                    "WHERE t.status = 'queued' AND a.status = 'active' "
                    "AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.task_id = t.task_id "
                    "AND s.status = 'running') AND (t.priority > ? OR (t.priority = ? AND "
                    "t.created_at > ?) OR (t.priority = ? AND t.created_at = ? AND t.task_id > ?)) "
                    "ORDER BY t.priority ASC, t.created_at ASC, t.task_id ASC",
                    (cur_prio, cur_prio, cur_created, cur_prio, cur_created, cur_id),
                    limit=50,
                )
            if not cands:
                break
            for cand in cands:
                cur_prio = int(str(cand["priority"]))
                cur_created, cur_id = str(cand["created_at"]), str(cand["task_id"])
                if launched >= slots:
                    break
                if main_sha is None and not cand["base_sha"] and cand["mode"] != "blind_research":
                    main_sha = await asyncio.to_thread(self._company.git_ws.main_sha)
                if self._claim_and_launch(cand, cid, main_sha, day_key, month_key, now):
                    launched += 1
            if not trunc:
                break
        return launched

    def _on_run_task_done(
        self, session_id: str, task_id: str
    ) -> Callable[[asyncio.Task[None]], None]:
        def _cleanup(_task: asyncio.Task[None]) -> None:
            with self._lock:
                sess = self._sessions.pop(session_id, None)
            if sess is not None and not sess.settled:
                self._settle_prestart_cancelled(session_id, task_id, sess.interrupt_reason)

        return _cleanup

    def _settle_prestart_cancelled(
        self, session_id: str, task_id: str, reason: InterruptReason | None
    ) -> None:
        now = now_utc_str(self._company.clock)
        self._revoke_session_tokens(session_id)
        with self._company.db.write_tx() as tx:
            ses_status = "cancelled" if reason == "cancel" else "interrupted"
            tx.execute(
                "UPDATE sessions SET status = ?, finished_at = ?, exit_code = -9, "
                "cost_basis = 'unknown_killed', summary = ? "
                "WHERE session_id = ? AND status = 'running'",
                (ses_status, now, f"Cancelled before launch ({reason or 'cancel'}).", session_id),
            )
            nxt = "waiting_children" if tk.count_open_children_tx(tx, task_id) > 0 else "queued"
            tx.execute(
                "UPDATE tasks SET status = ?, updated_at = ? "
                "WHERE task_id = ? AND status = 'running'",
                (nxt, now, task_id),
            )

    def _claim_and_launch(
        self,
        cand: dict[str, object],
        company_id: str,
        main_sha: str | None,
        day_key: str,
        month_key: str,
        now: str,
    ) -> bool:
        tid, aid, mode = (
            str(cand["task_id"]),
            str(cand["agent_id"]),
            tk.coerce_task_mode(cand["mode"]),
        )
        sid = self._company.ids.new_id("session")
        log_path = self._company.db.company_dir / "logs" / f"{sid}.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._company.db.write_tx() as tx:
            comp = tx.fetchone("SELECT status, policy_json FROM company WHERE singleton_slot = 1")
            ag = tx.fetchone("SELECT status, harness, model FROM agents WHERE agent_id = ?", (aid,))
            if comp is None or comp["status"] != "active" or ag is None or ag["status"] != "active":
                return False
            fresh_policy = policy_from_mapping(json.loads(str(comp["policy_json"])))
            if tx.fetch_int(
                "SELECT COUNT(*) FROM sessions WHERE status = 'running'"
            ) >= self._effective_max_concurrent(fresh_policy):
                return False
            if tx.fetchone(
                "SELECT 1 FROM sessions WHERE task_id = ? AND status = 'running'", (tid,)
            ):
                return False
            hit = sop.budget_exhaustion_reason_tx(
                tx,
                company_id=company_id,
                agent_id=aid,
                policy=fresh_policy,
                day_key=day_key,
                month_key=month_key,
                mode=mode,
            )
            if hit is not None:
                self._log_budget_hit_tx(tx, hit)
                return False
            if tx.fetchone(
                "SELECT 1 FROM external_actions WHERE task_id = ? AND status = 'unknown'", (tid,)
            ):
                return False
            harness, model = (
                tk.coerce_harness_kind(ag["harness"]),
                str(ag["model"]),
            )
            base_sha: str | None = (
                None if mode == "blind_research" else str(cand["base_sha"] or main_sha or "")
            )
            cur = tx.execute(
                "UPDATE tasks SET status = 'running', base_sha = COALESCE(base_sha, ?), "
                "updated_at = ? WHERE task_id = ? AND status = 'queued'",
                (base_sha, now, tid),
            )
            if cur.rowcount != 1:
                return False
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) "
                "VALUES (?, ?, ?, ?, ?, ?, 'running', ?, 'unknown_killed', ?)",
                (sid, tid, aid, harness, model, mode, now, str(log_path)),
            )
            task_row = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (tid,))
            llm_secret_ref = self._resolve_llm_secret_ref_tx(tx, _HARNESS_PROVIDER[harness])
        if task_row is None:
            return False
        spec = _SessionSpec(
            sid, tid, aid, task_row, harness, model, mode, log_path, fresh_policy, llm_secret_ref
        )
        run_task = asyncio.create_task(self._run_session(spec))
        with self._lock:
            self._sessions[sid] = _ActiveSession(
                task_id=tid, agent_id=aid, run_task=run_task, mode=mode
            )
        run_task.add_done_callback(self._on_run_task_done(sid, tid))
        self._company.emit_event(
            "session.started", {"session_id": sid, "task_id": tid, "agent_id": aid}
        )
        return True

    async def _prepare_clone_shielded(self, spec: _SessionSpec) -> tuple[pathlib.Path, str]:
        prep_task = asyncio.create_task(
            asyncio.to_thread(
                sop.prepare_session_clone_sync,
                self._company,
                session_id=spec.session_id,
                task_row=spec.task_row,
                mode=spec.mode,
            )
        )
        try:
            return await asyncio.shield(prep_task)
        except asyncio.CancelledError:
            with contextlib.suppress(SourdoughError, OSError, RuntimeError, ValueError):
                await await_shielded(prep_task)
            raise

    def _build_worker_request(
        self, spec: _SessionSpec, clone_dir: pathlib.Path, charter_md: str
    ) -> WorkerSessionRequest:
        mcp_tok = self._mcp_registry.issue_session_token(
            session_id=spec.session_id,
            task_id=spec.task_id,
            agent_id=spec.agent_id,
            mode=spec.mode,
            clone_dir=clone_dir,
        )
        llm_url, llm_tok = None, None
        prov = _HARNESS_PROVIDER[spec.harness]
        if spec.llm_secret_ref and prov and self._llm_proxy and self._llm_proxy_base_url:
            llm_tok = self._llm_proxy.issue_token(
                session_id=spec.session_id,
                task_id=spec.task_id,
                agent_id=spec.agent_id,
                provider=prov,
                pinned_model=spec.model,
                secret_store_ref=spec.llm_secret_ref,
            )
            llm_url = f"{self._llm_proxy_base_url.rstrip('/')}/llm-proxy"
        return WorkerSessionRequest(
            session_id=spec.session_id,
            task_id=spec.task_id,
            agent_id=spec.agent_id,
            harness=spec.harness,
            model=spec.model,
            mode=spec.mode,
            clone_dir=str(clone_dir),
            log_path=str(spec.log_path),
            prompt=sop.build_worker_prompt(
                task=spec.task_row, mode=spec.mode, charter_md=charter_md
            ),
            mcp_url=self._mcp_url,
            mcp_token=mcp_tok,
            allowed_mcp_tools=sop.MODE_TOOLS[spec.mode],
            timeout_seconds=spec.policy.session_timeout_seconds,
            llm_proxy_url=llm_url,
            llm_proxy_token=llm_tok,
        )

    async def _run_session(self, spec: _SessionSpec) -> None:
        sid = spec.session_id
        clone_dir: pathlib.Path | None = None
        start_sha = ""
        result = WorkerSessionResult(
            exit_code=1, summary="Failed before launch.", killed=False, cost_basis="unknown_killed"
        )
        try:
            clone_dir, start_sha = await self._prepare_clone_shielded(spec)
            charter_md = (
                ""
                if spec.mode == "blind_research"
                else await asyncio.to_thread(sop.read_charter_sync, self._company)
            )
            with self._lock:
                sess = self._sessions.get(sid)
                aborted = sess is not None and sess.interrupt_reason is not None
            if aborted or not sop.is_session_launch_allowed(self._company, sid):
                result = WorkerSessionResult(
                    exit_code=-9, summary="Aborted before token issue.", killed=True
                )
                return
            req = self._build_worker_request(spec, clone_dir, charter_md)
            worker = self._worker_factory(spec.harness)
            with self._lock:
                sess = self._sessions.get(sid)
                if sess is not None:
                    sess.worker = worker
            result = await worker.run_session(req)
        except asyncio.CancelledError:
            result = WorkerSessionResult(
                exit_code=-9, summary="Session cancelled.", killed=True, cost_basis="unknown_killed"
            )
        except (SourdoughError, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            result = WorkerSessionResult(
                exit_code=1,
                summary=self._company.scrubber.scrub_text(f"Worker error: {exc}"),
                cost_basis="unknown_killed",
            )
        finally:
            self._revoke_session_tokens(sid)
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0)
            if clone_dir is None:
                cand = self._company.git_ws.clones_root / sid
                if cand.exists():
                    clone_dir = cand
            with self._lock:
                sess = self._sessions.get(sid)
                used_proxy = sess.proxy_metered if sess is not None else False
                interrupt_reason = sess.interrupt_reason if sess is not None else None
            await await_shielded(
                self._settle_session(
                    spec,
                    clone_dir,
                    start_sha,
                    result,
                    used_proxy=used_proxy,
                    interrupt_reason=interrupt_reason,
                )
            )
            if clone_dir is not None:
                await await_shielded(asyncio.to_thread(sop.remove_path_sync, clone_dir))

    async def _settle_session(
        self,
        spec: _SessionSpec,
        clone_dir: pathlib.Path | None,
        start_sha: str,
        result: WorkerSessionResult,
        *,
        used_proxy: bool,
        interrupt_reason: InterruptReason | None,
    ) -> None:
        now_dt = self._company.clock.now_utc()
        now, day_key, month_key = format_utc(now_dt), utc_day_key(now_dt), utc_month_key(now_dt)
        sid, tid = spec.session_id, spec.task_id
        with self._company.db.read_tx() as tx:
            pre_task = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (tid,))
        if pre_task is not None and pre_task.get("pending_merge_id") is not None:
            # Wait for any in-flight Phase B Git merge to finish before reading or settling.
            async with self._company.workspace_git_lock:
                pass
            with self._company.db.read_tx() as tx:
                pre_task = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (tid,))
        with self._company.db.read_tx() as tx:
            can_chk = _can_checkpoint_active_session_tx(
                tx, mode=spec.mode, session_id=sid, task=pre_task, start_sha=start_sha
            )
        chk_sha, chk_err = None, None
        if can_chk and clone_dir and start_sha:
            chk_sha, chk_err = await asyncio.to_thread(
                sop.checkpoint_clone_sync,
                self._company,
                clone_dir=clone_dir,
                base_sha=start_sha,
                task_id=tid,
                summary="checkpoint",
            )
        woken_parent: str | None = None
        with self._company.db.write_tx() as tx:
            comp = self._company.require_company_row(tx)
            cid, is_paused = str(comp["company_id"]), comp["status"] != "active"
            task = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (tid,))
            if task is None:
                return
            t_st = str(task["status"])
            if _can_checkpoint_active_session_tx(
                tx, mode=spec.mode, session_id=sid, task=task, start_sha=start_sha
            ):
                if chk_sha is not None:
                    tx.execute(
                        "UPDATE tasks SET base_sha = ?, head_sha = ?, updated_at = ? "
                        "WHERE task_id = ? AND status = ?",
                        (chk_sha, chk_sha, now, tid, t_st),
                    )
                elif chk_err is not None:
                    self._company.append_task_update(
                        tx, task_id=tid, source="system", text=f"WIP checkpoint failed: {chk_err}"
                    )
            ctx = _SettleCtx(
                spec, result, now, day_key, month_key, used_proxy, is_paused, interrupt_reason
            )
            self._persist_session_usage_tx(tx, ctx, cid)
            ses_status, woken_parent = self._resolve_post_session_status_tx(tx, ctx, task)
            safe_summary = self._company.scrubber.scrub_text(result.summary)[:2000]
            tx.execute(
                "UPDATE sessions SET status = ?, finished_at = ?, exit_code = ?, "
                "sandbox_id = COALESCE(?, sandbox_id), summary = ? WHERE session_id = ?",
                (ses_status, now, result.exit_code, result.sandbox_id, safe_summary, sid),
            )
        with self._lock:
            sess = self._sessions.get(sid)
            if sess is not None:
                sess.settled = True
        self._company.emit_event(
            "session.finished", {"session_id": sid, "task_id": tid, "exit_code": result.exit_code}
        )
        if woken_parent is not None:
            self._company.emit_event("task.woken", {"task_id": woken_parent})

    def _resolve_post_session_status_tx(
        self, tx: SqlTx, ctx: _SettleCtx, task: dict[str, object]
    ) -> tuple[SessionEndStatus, str | None]:
        cur_status = str(task["status"])
        if cur_status == "running":
            return self._settle_still_running_task_tx(tx, ctx, task)
        if cur_status == "done":
            return "completed", None
        if cur_status == "cancelled":
            return "cancelled", None
        return ("interrupted" if ctx.result.killed else "completed"), None

    def _reset_trigger_failures_tx(self, tx: SqlTx, task: dict[str, object], now: str) -> None:
        trig_id = task.get("trigger_id")
        if isinstance(trig_id, str) and trig_id:
            tx.execute(
                "UPDATE triggers SET consecutive_failures = 0, updated_at = ? WHERE trigger_id = ?",
                (now, trig_id),
            )

    def _persist_session_usage_tx(self, tx: SqlTx, ctx: _SettleCtx, company_id: str) -> None:
        sid, result = ctx.spec.session_id, ctx.result
        cur_ses = tx.fetchone("SELECT cost_basis FROM sessions WHERE session_id = ?", (sid,))
        is_proxy = ctx.used_proxy or (
            cur_ses is not None and cur_ses["cost_basis"] in {"exact_proxy", "partial_proxy"}
        )
        if is_proxy:
            if result.killed or result.timed_out:
                tx.execute(
                    "UPDATE sessions SET cost_basis = 'partial_proxy' WHERE session_id = ?", (sid,)
                )
            return
        if result.cost_micros is not None:
            eff_basis = (
                "unknown_killed" if (result.killed or result.timed_out) else result.cost_basis
            )
            tx.execute(
                "UPDATE sessions SET input_tokens = ?, cached_input_tokens = ?, "
                "output_tokens = ?, cost_micros = ?, cost_basis = ? WHERE session_id = ?",
                (
                    result.input_tokens,
                    result.cached_input_tokens,
                    result.output_tokens,
                    result.cost_micros,
                    eff_basis,
                    sid,
                ),
            )
            sop.increment_budget_windows_tx(
                tx,
                company_id=company_id,
                agent_id=ctx.spec.agent_id,
                day_key=ctx.day_key,
                month_key=ctx.month_key,
                cost_micros=result.cost_micros,
                now=ctx.now,
                mode=ctx.spec.mode,
            )

    def _settle_still_running_task_tx(
        self, tx: SqlTx, ctx: _SettleCtx, task: dict[str, object]
    ) -> tuple[SessionEndStatus, str | None]:
        spec, result, now = ctx.spec, ctx.result, ctx.now
        tid, aid, mode, policy = spec.task_id, spec.agent_id, spec.mode, spec.policy
        is_paused, interrupt_reason = ctx.is_paused, ctx.interrupt_reason
        if is_paused or interrupt_reason in {"pause", "shutdown", "budget"}:
            nxt = "waiting_children" if tk.count_open_children_tx(tx, tid) > 0 else "queued"
            tx.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?", (nxt, now, tid)
            )
            why = "company pause" if is_paused else (interrupt_reason or "interrupt")
            self._company.append_task_update(
                tx,
                task_id=tid,
                source="system",
                text=f"Session interrupted ({why}); moved to {nxt}.",
            )
            return "interrupted", None
        if mode == "standard" and tk.count_open_children_tx(tx, tid) > 0:
            tx.execute(
                "UPDATE tasks SET status = 'waiting_children', updated_at = ? WHERE task_id = ?",
                (now, tid),
            )
            return "completed", None
        if mode in {"review", "blind_research"}:
            target_sha = str(task["target_sha"]) if task.get("target_sha") is not None else None
            found = tk.has_required_finding_tx(
                tx, task_id=tid, agent_id=aid, mode=mode, target_sha=target_sha
            )
            if (
                found is not None
                and result.exit_code == 0
                and not result.killed
                and not result.timed_out
            ):
                tx.execute(
                    "UPDATE tasks SET status = 'done', completed_at = ?, updated_at = ? "
                    "WHERE task_id = ?",
                    (now, now, tid),
                )
                out_txt = (
                    f"done (review outcome={found.get('outcome')} sha={found.get('reviewed_sha')})"
                    if mode == "review"
                    else f"done (finding={found.get('finding_id')})"
                )
                woken = self._company.notify_parent_task_tx(
                    tx, child_row=task, outcome_text=out_txt, now=now
                )
                self._reset_trigger_failures_tx(tx, task, now)
                return "completed", woken
        if int(str(task["failure_retries"])) < policy.max_failure_retries:
            diag = self._company.scrubber.scrub_text(result.summary.strip())[:240]
            if result.timed_out:
                base_msg = "Session timed out; checkpoint saved — resume and finish."
            elif mode == "standard":
                base_msg = "Session exited without calling `sourdough_submit`."
            else:
                base_msg = "Session exited without recording required `Finding`."
            reason = f"{base_msg} (exit={result.exit_code}" + (f": {diag})" if diag else ")")
            self._company.append_task_update(tx, task_id=tid, source="system", text=reason)
            tx.execute(
                "UPDATE tasks SET status = 'queued', failure_retries = failure_retries + 1, "
                "updated_at = ? WHERE task_id = ?",
                (now, tid),
            )
            return ("interrupted" if result.killed else "failed"), None
        tx.execute(
            "UPDATE tasks SET status = 'failed', completed_at = ?, updated_at = ? "
            "WHERE task_id = ?",
            (now, now, tid),
        )
        if isinstance(task.get("trigger_id"), str) and task["trigger_id"]:
            tr.record_trigger_failure_tx(
                self._company,
                tx,
                trigger_id=str(task["trigger_id"]),
                reason=result.summary[:200],
                now=now,
            )
        woken = self._company.notify_parent_task_tx(
            tx, child_row=task, outcome_text="failed", now=now
        )
        return ("interrupted" if result.killed else "failed"), woken

    async def tick_once(self) -> dict[str, int]:
        """Run one deterministic scheduler cycle (triggers then priority dispatch)."""
        return {
            "triggers_fired": await self.tick_triggers(),
            "sessions_launched": await self.tick_dispatch(),
        }

    async def wait_idle(self, *, timeout_seconds: float = 15.0) -> None:
        """Await completion of all currently active in-flight worker sessions."""
        async with asyncio.timeout(timeout_seconds):
            while True:
                with self._lock:
                    pending = [
                        t
                        for t in (
                            *(s.run_task for s in self._sessions.values()),
                            *self._bg_cancels,
                        )
                        if not t.done()
                    ]
                if not pending:
                    return
                await asyncio.gather(*pending, return_exceptions=True)

    def start(self) -> None:
        """Start the background `$0`-idle scheduler loop on the active event loop."""
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        """Gracefully stop the background loop and interrupt active sessions without retry burn."""
        self._stop_event.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
            self._loop_task = None
        await self.cancel_all_sessions(reason="shutdown")

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick_once()
                self._last_tick_error = None
            except (DatabaseError, SourdoughError, OSError, RuntimeError, ValueError) as exc:
                safe_err = self._company.scrubber.scrub_text(str(exc))[:240]
                err_key = safe_err or exc.__class__.__name__
                if err_key != self._last_tick_error:
                    self._last_tick_error = err_key
                    _LOGGER.warning("Scheduler tick failed: %s", err_key)
                    with (
                        contextlib.suppress(DatabaseError, SourdoughError, OSError, RuntimeError),
                        self._company.db.write_tx() as tx,
                    ):
                        self._company.record_finding_tx(
                            tx,
                            dedup_key="scheduler:tick_error",
                            severity="warning",
                            title="Scheduler tick encountered an error",
                            summary=err_key,
                            update_if_exists=False,
                        )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._tick_interval)


__all__ = ("McpSessionRegistry", "Scheduler")
