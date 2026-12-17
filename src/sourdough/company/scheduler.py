"""Partitioned priority scheduler, `$0` deadline wakes, lease recovery, and dual-clone execution."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import pathlib
import shutil
from typing import TYPE_CHECKING

from sourdough.company.memory import build_lazy_memory_index, run_sleep_time_memory_gc
from sourdough.company.runtime import (
    ActiveRunContext,
    CompanyRuntime,
    add_budget_window,
    get_company_required,
    read_budget_window,
    row_to_agent,
    row_to_secret,
    row_to_work,
    write_audit,
)
from sourdough.company.triggers import evaluate_due_triggers
from sourdough.company.work import append_work_update_tx, wake_dependent_works_tx
from sourdough.company.workspaces import get_workspace_by_id, get_workspace_by_slug
from sourdough.domain.clock import format_utc, utc_day_key, utc_month_key
from sourdough.domain.errors import ConflictError, NotFoundError
from sourdough.domain.ids import new_ephemeral_token, new_id, new_trace_id
from sourdough.domain.scheduling import compute_audit_daily_cap_micros, select_next_dispatchable
from sourdough.domain.types import (
    AgentRecord,
    CompanyRecord,
    TokenUsage,
    WorkerRunResult,
    WorkerRunSpec,
    WorkRecord,
)
from sourdough.platform.egress.llm_proxy import RegisteredProxyGrant
from sourdough.platform.git_cli import clone_standalone, resolve_ref_sha

if TYPE_CHECKING:
    from sourdough.platform.db import WriteTransaction

logger = logging.getLogger("sourdough.scheduler")


def wake_due_waiting_work(rt: CompanyRuntime) -> int:
    """Transition `waiting` works whose `available_at <= now` (not awaiting audit) to `queued`."""
    now = rt.now_iso()
    woken = 0
    with rt.db.write_tx() as tx:
        rows = tx.fetchall(
            """
            SELECT work_id FROM work
            WHERE status = 'waiting'
              AND available_at <= ?
              AND NOT EXISTS (
                SELECT 1 FROM changesets c
                WHERE c.work_id = work.work_id
                  AND c.status IN ('staged', 'pending_audit', 'pending_proposal', 'merging')
              )
            LIMIT 100
            """,
            (now,),
        )
        for row in rows:
            append_work_update_tx(
                rt,
                tx,
                work_id=str(row["work_id"]),
                actor_type="system",
                actor_id="scheduler",
                kind="wait_deadline_expired",
                note="Wait deadline expired; resuming work.",
                requeue_if_waiting_or_blocked=True,
            )
            woken += 1
    if woken:
        rt.signal_wakeup()
    return woken


async def recover_expired_leases(rt: CompanyRuntime) -> int:
    """Requeue expired `running` works, mark runs `interrupted`, revoke tokens, and kill."""
    now = rt.now_iso()
    recovered = 0
    expired_run_ids: list[str] = []
    with rt.db.write_tx() as tx:
        rows = tx.fetchall(
            """
            SELECT work_id FROM work
            WHERE status = 'running' AND lease_until IS NOT NULL AND lease_until < ?
            LIMIT 100
            """,
            (now,),
        )
        for row in rows:
            wid = str(row["work_id"])
            run_rows = tx.fetchall(
                "SELECT run_id FROM runs WHERE work_id = ? AND status = 'running'", (wid,)
            )
            expired_run_ids.extend(str(r["run_id"]) for r in run_rows)
            tx.execute(
                """
                UPDATE runs
                SET status = 'interrupted', finished_at = ?,
                    cost_basis = CASE
                        WHEN cost_micros IS NULL THEN 'unknown_killed'
                        ELSE cost_basis
                    END
                WHERE work_id = ? AND status = 'running'
                """,
                (now, wid),
            )
            tx.execute(
                """
                UPDATE work
                SET status = 'queued', lease_until = NULL, updated_at = ?
                WHERE work_id = ?
                """,
                (now, wid),
            )
            recovered += 1
    for rid in expired_run_ids:
        rt.mcp_tokens.revoke_run(rid)
        rt.llm_proxy.revoke_run(rid)
        await rt.worker.kill_run(rid)
    if recovered:
        rt.signal_wakeup()
    return recovered


def _work_tree_cost_micros(tx: WriteTransaction, work: WorkRecord) -> int:
    root_id = work.work_id
    seen: set[str] = {root_id}
    cur_parent = work.parent_work_id
    while cur_parent is not None and cur_parent not in seen:
        seen.add(cur_parent)
        root_id = cur_parent
        prow = tx.fetchone("SELECT parent_work_id FROM work WHERE work_id = ?", (cur_parent,))
        cur_parent = str(prow["parent_work_id"]) if prow and prow["parent_work_id"] else None
    row = tx.fetchone(
        """
        WITH RECURSIVE tree(wid) AS (
          SELECT ?
          UNION ALL
          SELECT w.work_id FROM work w JOIN tree t ON w.parent_work_id = t.wid
        )
        SELECT COALESCE(SUM(r.cost_micros), 0) AS total
        FROM runs r JOIN tree t ON r.work_id = t.wid
        """,
        (root_id,),
    )
    return int(row["total"]) if row is not None and row["total"] is not None else 0


def _compute_remaining_budget_micros(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    company: CompanyRecord,
    agent: AgentRecord,
    work: WorkRecord,
) -> int:
    now_dt = rt.clock.now()
    day_k, mon_k = utc_day_key(now_dt), utc_month_key(now_dt)
    c_day, _, _ = read_budget_window(
        tx, window_kind="company_daily", scope_ref=company.company_id, window_key=day_k
    )
    c_mon, _, _ = read_budget_window(
        tx, window_kind="company_monthly", scope_ref=company.company_id, window_key=mon_k
    )
    a_day, _, _ = read_budget_window(
        tx, window_kind="agent_daily", scope_ref=agent.agent_id, window_key=day_k
    )
    tree_cost = _work_tree_cost_micros(tx, work)
    effective_tree_cap = (
        min(company.policy.max_tree_cost_micros, work.max_tree_cost_micros)
        if work.max_tree_cost_micros is not None
        else company.policy.max_tree_cost_micros
    )
    headrooms = [
        company.policy.company_daily_limit_micros - c_day,
        company.policy.company_monthly_limit_micros - c_mon,
        agent.daily_budget_micros - a_day,
        effective_tree_cap - tree_cost,
    ]
    if work.mode == "audit":
        audit_cap = compute_audit_daily_cap_micros(
            company.policy.company_daily_limit_micros, company.policy.audit_budget_cap_bps
        )
        audit_spent, _, _ = read_budget_window(
            tx, window_kind="audit_daily", scope_ref=company.company_id, window_key=day_k
        )
        headrooms.append(audit_cap - audit_spent)
    return min(headrooms)


def _has_budget_headroom(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    company: CompanyRecord,
    agent: AgentRecord,
    work: WorkRecord,
) -> bool:
    return _compute_remaining_budget_micros(rt, tx, company=company, agent=agent, work=work) > 0


def _claim_next_work_for_run(
    rt: CompanyRuntime,
) -> tuple[WorkRecord, AgentRecord, str, str] | None:
    now_dt = rt.clock.now()
    now_iso = format_utc(now_dt)
    with rt.db.write_tx() as tx:
        company = get_company_required(rt, tx=tx)
        if company.status != "active":
            return None
        queued = [
            row_to_work(dict(r))
            for r in tx.fetchall("SELECT * FROM work WHERE status = 'queued' LIMIT 200")
        ]
        if not queued:
            return None
        running = [
            row_to_work(dict(r))
            for r in tx.fetchall("SELECT * FROM work WHERE status = 'running' LIMIT 200")
        ]
        done_ids = frozenset(
            str(r["work_id"])
            for r in tx.fetchall("SELECT work_id FROM work WHERE status IN ('done', 'no_op')")
        )
        agents = {
            str(r["agent_id"]): row_to_agent(dict(r))
            for r in tx.fetchall("SELECT * FROM agents WHERE status = 'active'")
        }
        eligible = [
            w
            for w in queued
            if w.agent_id in agents
            and _has_budget_headroom(rt, tx, company=company, agent=agents[w.agent_id], work=w)
        ]
        caps = {aid: ag.max_concurrent_runs for aid, ag in agents.items()}
        picked = select_next_dispatchable(
            eligible,
            running_works=running,
            agent_caps=caps,
            max_concurrent_total=company.policy.max_concurrent_runs,
            p1_reserved_slots=company.policy.p1_reserved_slots,
            aging_seconds=company.policy.priority_aging_seconds,
            completed_ids=done_ids,
            now=now_dt,
        )
        if picked is None or picked.agent_id is None:
            return None
        agent = agents[picked.agent_id]
        run_id = new_id("run")
        trace_id = new_trace_id()
        lease_until = format_utc(
            now_dt + dt.timedelta(seconds=company.policy.default_lease_seconds)
        )
        tx.execute(
            """
            UPDATE work SET status = 'running', lease_until = ?, updated_at = ?
            WHERE work_id = ? AND status = 'queued'
            """,
            (lease_until, now_iso, picked.work_id),
        )
        tx.execute(
            """
            INSERT INTO runs (
              run_id, work_id, agent_id, harness, model, mode, status, trace_id,
              submit_attempts, started_at, input_tokens, cached_input_tokens,
              output_tokens, cost_micros, cost_basis, log_path
            ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, 0, ?, 0, 0, 0, NULL, 'unpriced_tokens', ?)
            """,
            (
                run_id,
                picked.work_id,
                agent.agent_id,
                agent.harness,
                agent.model,
                picked.mode,
                trace_id,
                now_iso,
                str(rt.logs_dir / f"{run_id}.jsonl"),
            ),
        )
        write_audit(
            rt,
            tx,
            actor_type="system",
            actor_id="scheduler",
            event_type="run.started",
            resource_type="run",
            resource_id=run_id,
            detail={"work_id": picked.work_id, "agent_slug": agent.slug, "mode": picked.mode},
            trace_id=trace_id,
        )
        w_updated = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (picked.work_id,))
        if w_updated is None:
            return None
        return row_to_work(dict(w_updated)), agent, run_id, trace_id


def _resolve_llm_secret(rt: CompanyRuntime, provider: str | None) -> str | None:
    if not provider:
        return None
    row = rt.db.fetchone(
        "SELECT * FROM secrets WHERE scope = 'llm_provider' AND status = 'active' AND slug = ?",
        (provider,),
    )
    if row is None:
        return None
    sec = row_to_secret(dict(row))
    return rt.secret_store.get(sec.secret_id, version=sec.version)


async def execute_claimed_run(
    rt: CompanyRuntime,
    *,
    work: WorkRecord,
    agent: AgentRecord,
    run_id: str,
    trace_id: str,
) -> None:
    """Prepare dual-plane standalone clones, register `0ms` tokens, execute `WorkerPort`, settle."""
    run_clone_root = rt.clones_dir / run_id
    work_clone = run_clone_root / "repo"
    company_clone: pathlib.Path | None = None
    company_base_sha: str | None = None
    mcp_token = new_ephemeral_token()
    llm_token: str | None = None
    finalized = False
    try:
        with rt.db.write_tx() as tx:
            company = get_company_required(rt, tx=tx)
            ws = get_workspace_by_id(rt, work.workspace_id, tx=tx)
            company_ws = get_workspace_by_slug(rt, "company", tx=tx)
            budget_remaining = max(
                0,
                _compute_remaining_budget_micros(rt, tx, company=company, agent=agent, work=work),
            )
        repo_path = pathlib.Path(ws.root_path)
        if work.mode == "audit" and work.target_changeset_id:
            c_row = rt.db.fetchone(
                "SELECT checked_sha FROM changesets WHERE changeset_id = ?",
                (work.target_changeset_id,),
            )
            base_sha = (
                str(c_row["checked_sha"])
                if c_row is not None
                else await resolve_ref_sha(repo_path, f"refs/heads/{ws.default_branch}")
            )
        else:
            base_sha = await resolve_ref_sha(repo_path, f"refs/heads/{ws.default_branch}")

        if work.mode == "isolated_research":
            work_clone.mkdir(parents=True, exist_ok=True)
        else:
            await clone_standalone(repo_path, work_clone, commit_sha=base_sha, wip_ref=work.wip_ref)
            if ws.kind == "attached_git" and work.mode == "execute":
                company_clone = run_clone_root / "company"
                company_base_sha = await resolve_ref_sha(
                    pathlib.Path(company_ws.root_path), f"refs/heads/{company_ws.default_branch}"
                )
                await clone_standalone(
                    pathlib.Path(company_ws.root_path),
                    company_clone,
                    commit_sha=company_base_sha,
                )

        ctx = ActiveRunContext(
            token=mcp_token,
            run_id=run_id,
            work_id=work.work_id,
            agent_id=agent.agent_id,
            agent_slug=agent.slug,
            workspace_id=ws.workspace_id,
            workspace_slug=ws.slug,
            mode=work.mode,
            base_sha=base_sha,
            work_clone_dir=work_clone,
            company_clone_dir=company_clone,
            trace_id=trace_id,
            company_base_sha=company_base_sha,
        )
        rt.mcp_tokens.register(ctx)

        provider = rt.worker.default_provider_for_harness(agent.harness)
        llm_secret = _resolve_llm_secret(rt, provider)
        if provider and llm_secret:
            llm_token = new_ephemeral_token()
            rt.llm_proxy.register_run(
                RegisteredProxyGrant(
                    token=llm_token,
                    run_id=run_id,
                    work_id=work.work_id,
                    agent_id=agent.agent_id,
                    provider=provider,
                    model=agent.model,
                    secret_plaintext=llm_secret,
                    budget_remaining_micros=budget_remaining,
                )
            )

        mem_index = (
            ""
            if work.mode in {"audit", "isolated_research"}
            else await build_lazy_memory_index(rt, agent_slug=agent.slug)
        )
        prompt = work.instructions
        if agent.harness != "scripted":
            updates_block = "\n".join(
                f"- [seq={u.seq}] ({u.kind}) {u.note}" for u in work.updates[-10:]
            )
            prompt = (
                f"# Mandate ({agent.slug})\n{agent.mandate}\n\n"
                + (f"{mem_index}\n" if mem_index else "")
                + f"# Work `{work.work_id}` (latest_update_seq={work.latest_update_seq})\n"
                f"## {work.title}\n{work.instructions}\n\n"
                + (f"## Updates\n{updates_block}\n" if updates_block else "")
            )

        spec = WorkerRunSpec(
            run_id=run_id,
            work_id=work.work_id,
            agent_id=agent.agent_id,
            agent_slug=agent.slug,
            harness=agent.harness,
            harness_options=agent.harness_options,
            model=agent.model,
            mode=work.mode,
            prompt=prompt,
            work_dir=work_clone,
            company_clone_dir=company_clone,
            worker_plane_url=rt.worker_plane_url,
            mcp_token=mcp_token,
            llm_proxy_token=llm_token,
            llm_provider=provider,
            log_path=rt.logs_dir / f"{run_id}.jsonl",
            timeout_seconds=company.policy.default_lease_seconds,
            trace_id=trace_id,
            writable=(work.mode != "audit"),
            internal_network=rt.internal_network,
        )
        res = await rt.worker.run(spec)
        _finalize_run(rt, work=work, agent=agent, run_id=run_id, trace_id=trace_id, res=res)
        finalized = True
    except BaseException as exc:
        if not finalized:
            is_cancelled = isinstance(exc, asyncio.CancelledError)
            err_res = WorkerRunResult(
                exit_code=-9 if is_cancelled else -1,
                usage=TokenUsage(),
                cost_micros=None,
                cost_basis="unknown_killed" if is_cancelled else "unpriced_tokens",
                killed=is_cancelled,
                error_message=rt.scrubber.scrub_text(str(exc))[:500] or type(exc).__name__,
            )
            _finalize_run(rt, work=work, agent=agent, run_id=run_id, trace_id=trace_id, res=err_res)
        if isinstance(exc, asyncio.CancelledError):
            raise
        logger.exception("execute_claimed_run failed for run_id=%s", run_id)
    finally:
        rt.mcp_tokens.revoke_run(run_id)
        rt.llm_proxy.revoke_run(run_id)
        shutil.rmtree(run_clone_root, ignore_errors=True)
        rt.signal_wakeup()


def _finalize_run(
    rt: CompanyRuntime,
    *,
    work: WorkRecord,
    agent: AgentRecord,
    run_id: str,
    trace_id: str,
    res: WorkerRunResult,
) -> None:
    now_dt = rt.clock.now()
    now_iso = format_utc(now_dt)
    day_k, mon_k = utc_day_key(now_dt), utc_month_key(now_dt)
    run_status = "interrupted" if res.killed else ("completed" if res.exit_code == 0 else "failed")

    with rt.db.write_tx() as tx:
        company = get_company_required(rt, tx=tx)
        run_cur = tx.execute(
            """
            UPDATE runs
            SET status = ?, sandbox_id = ?, finished_at = ?,
                input_tokens = ?, cached_input_tokens = ?, output_tokens = ?,
                cost_micros = ?, cost_basis = ?, exit_code = ?, summary = ?
            WHERE run_id = ? AND status = 'running'
            """,
            (
                run_status,
                res.sandbox_id,
                now_iso,
                res.usage.input_tokens,
                res.usage.cached_input_tokens,
                res.usage.output_tokens,
                res.cost_micros,
                res.cost_basis,
                res.exit_code,
                res.summary,
                run_id,
            ),
        )
        run_owned = run_cur.rowcount > 0
        cost_recorded = run_owned
        if not run_owned and res.cost_micros is not None:
            cost_cur = tx.execute(
                """
                UPDATE runs
                SET input_tokens = ?, cached_input_tokens = ?, output_tokens = ?,
                    cost_micros = ?, cost_basis = ?, exit_code = COALESCE(exit_code, ?),
                    summary = COALESCE(summary, ?)
                WHERE run_id = ? AND cost_micros IS NULL
                """,
                (
                    res.usage.input_tokens,
                    res.usage.cached_input_tokens,
                    res.usage.output_tokens,
                    res.cost_micros,
                    res.cost_basis,
                    res.exit_code,
                    res.summary,
                    run_id,
                ),
            )
            cost_recorded = cost_cur.rowcount > 0
        if cost_recorded and res.cost_micros and res.cost_micros > 0:
            add_budget_window(
                rt,
                tx,
                window_kind="company_daily",
                scope_ref=company.company_id,
                window_key=day_k,
                spent_delta_micros=res.cost_micros,
            )
            add_budget_window(
                rt,
                tx,
                window_kind="company_monthly",
                scope_ref=company.company_id,
                window_key=mon_k,
                spent_delta_micros=res.cost_micros,
            )
            add_budget_window(
                rt,
                tx,
                window_kind="agent_daily",
                scope_ref=agent.agent_id,
                window_key=day_k,
                spent_delta_micros=res.cost_micros,
            )
            if work.mode == "audit":
                add_budget_window(
                    rt,
                    tx,
                    window_kind="audit_daily",
                    scope_ref=company.company_id,
                    window_key=day_k,
                    spent_delta_micros=res.cost_micros,
                )

        if run_owned:
            w_row = tx.fetchone(
                "SELECT status, failure_retries FROM work WHERE work_id = ?", (work.work_id,)
            )
            if w_row is not None and str(w_row["status"]) == "running":
                if res.killed:
                    tx.execute(
                        """
                        UPDATE work
                        SET status = 'queued', lease_until = NULL, updated_at = ?
                        WHERE work_id = ?
                        """,
                        (now_iso, work.work_id),
                    )
                else:
                    retries = int(w_row["failure_retries"]) + 1
                    next_st = "failed" if retries >= 3 else "queued"
                    tx.execute(
                        """
                        UPDATE work
                        SET status = ?, failure_retries = ?, lease_until = NULL,
                            completed_at = CASE WHEN ? = 'failed' THEN ? ELSE completed_at END,
                            updated_at = ?
                        WHERE work_id = ?
                        """,
                        (next_st, retries, next_st, now_iso, now_iso, work.work_id),
                    )
                    if next_st == "failed":
                        wake_dependent_works_tx(
                            rt, tx, finished_work_ids=(work.work_id,), terminal_status="failed"
                        )
        write_audit(
            rt,
            tx,
            actor_type="system",
            actor_id="scheduler",
            event_type="run.finished",
            resource_type="run",
            resource_id=run_id,
            detail={
                "status": run_status,
                "exit_code": res.exit_code,
                "cost_basis": res.cost_basis,
            },
            trace_id=trace_id,
        )


class WorkScheduler:
    """Async scheduler loop dispatching multi-partition runs with `<0.01ms` wakeups."""

    def __init__(
        self,
        rt: CompanyRuntime,
        *,
        poll_interval_seconds: float = 1.0,
        memory_gc_interval_seconds: float = 60.0,
    ) -> None:
        """Bind scheduler loop to `CompanyRuntime`."""
        self._rt = rt
        self._poll_interval = poll_interval_seconds
        self._gc_interval = dt.timedelta(seconds=memory_gc_interval_seconds)
        self._last_gc_at: dt.datetime | None = None
        self._stop = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._run_tasks: set[asyncio.Task[None]] = set()

    def start(self) -> None:
        """Launch the background scheduler task."""
        if self._loop_task is None or self._loop_task.done():
            self._stop.clear()
            self._loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Stop scheduler loop and await cancellation of active run tasks."""
        self._stop.set()
        self._rt.signal_wakeup()
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
        for t in tuple(self._run_tasks):
            t.cancel()
        if self._run_tasks:
            await asyncio.gather(*tuple(self._run_tasks), return_exceptions=True)

    async def tick_once(self) -> int:
        """Execute one deterministic scheduler tick (wakes, leases, triggers, dispatch, GC)."""
        try:
            company = get_company_required(self._rt)
        except NotFoundError:
            return 0
        if company.status != "active":
            return 0
        wake_due_waiting_work(self._rt)
        await recover_expired_leases(self._rt)
        await evaluate_due_triggers(self._rt)
        launched = 0
        while True:
            claimed = _claim_next_work_for_run(self._rt)
            if claimed is None:
                break
            work, agent, run_id, trace_id = claimed
            task = asyncio.create_task(
                execute_claimed_run(
                    self._rt, work=work, agent=agent, run_id=run_id, trace_id=trace_id
                )
            )
            self._run_tasks.add(task)
            task.add_done_callback(self._run_tasks.discard)
            launched += 1
        now_dt = self._rt.clock.now()
        if (
            launched == 0
            and not self._run_tasks
            and (self._last_gc_at is None or (now_dt - self._last_gc_at) >= self._gc_interval)
        ):
            self._last_gc_at = now_dt
            with contextlib.suppress(ConflictError, NotFoundError):
                await run_sleep_time_memory_gc(self._rt)
        return launched

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick_once()
            except Exception:
                logger.exception("scheduler tick_once failed")
            self._rt.wakeup_event.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._rt.wakeup_event.wait(), timeout=self._poll_interval)
