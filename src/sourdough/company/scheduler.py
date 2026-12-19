"""Partitioned priority scheduler, `$0` deadline wakes, lease recovery, and work sandboxes."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import pathlib
import urllib.parse
from dataclasses import replace
from typing import TYPE_CHECKING

from sourdough.company.runtime import (
    TERMINAL_WORK_STATUSES,
    ActiveRunContext,
    CompanyRuntime,
    add_budget_window,
    destroy_work_sandbox,
    get_company_required,
    read_budget_window,
    row_to_agent,
    row_to_secret,
    row_to_work,
    sweep_terminal_sandboxes,
    write_audit,
)
from sourdough.company.triggers import evaluate_due_triggers
from sourdough.company.work import append_work_update_tx, wake_dependent_works_tx
from sourdough.company.workspaces import get_workspace_by_id
from sourdough.domain.clock import format_utc, utc_day_key, utc_month_key
from sourdough.domain.errors import ForbiddenError, InvariantError, NotFoundError
from sourdough.domain.ids import new_ephemeral_token, new_id, new_trace_id
from sourdough.domain.scheduling import select_next_dispatchable
from sourdough.domain.types import (
    AgentRecord,
    CompanyRecord,
    CostBasis,
    RunActivityPulse,
    TokenUsage,
    WorkerRunResult,
    WorkerRunSpec,
    WorkRecord,
)
from sourdough.platform.egress.llm_proxy import RegisteredProxyGrant
from sourdough.platform.egress.web_proxy import RegisteredWebProxyGrant
from sourdough.platform.git_cli import clone_work_repo
from sourdough.platform.harnesses.registry import try_parse_session_id
from sourdough.platform.host_files import (
    assert_safe_external_workspace_root,
    assert_safe_sandbox_path,
    read_relpath_nofollow,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from sourdough.domain.types import WorkspaceRecord
    from sourdough.platform.db import ReadSnapshot, WriteTransaction

logger = logging.getLogger("sourdough.scheduler")


def wake_due_waiting_work(rt: CompanyRuntime) -> int:
    """Transition `waiting` works whose `available_at <= now` to `queued`."""
    now = rt.now_iso()
    woken = 0
    with rt.db.write_tx() as tx:
        rows = tx.fetchall(
            """
            SELECT work_id FROM work
            WHERE status = 'waiting' AND available_at <= ?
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
        rt.web_proxy.revoke_run(rid)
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


def _build_shared_budget_scopes(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    company: CompanyRecord,
    agent: AgentRecord,
    work: WorkRecord,
) -> tuple[tuple[str, int, int], ...]:
    """Return `(scope_key, cap_micros, db_settled_micros)` across all active budget ceilings."""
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
    scopes: list[tuple[str, int, int]] = [
        (
            f"company_daily:{company.company_id}:{day_k}",
            company.policy.company_daily_limit_micros,
            c_day,
        ),
        (
            f"company_monthly:{company.company_id}:{mon_k}",
            company.policy.company_monthly_limit_micros,
            c_mon,
        ),
        (f"agent_daily:{agent.agent_id}:{day_k}", agent.daily_budget_micros, a_day),
        (f"work_tree:{work.root_work_id}", effective_tree_cap, tree_cost),
    ]
    return tuple(scopes)


def _compute_remaining_budget_micros(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    company: CompanyRecord,
    agent: AgentRecord,
    work: WorkRecord,
) -> int:
    scopes = _build_shared_budget_scopes(rt, tx, company=company, agent=agent, work=work)
    return min(
        cap - db_settled - rt.llm_proxy.unsettled_scope_committed(scope_key)
        for scope_key, cap, db_settled in scopes
    )


def _has_budget_headroom(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    company: CompanyRecord,
    agent: AgentRecord,
    work: WorkRecord,
) -> bool:
    return _compute_remaining_budget_micros(rt, tx, company=company, agent=agent, work=work) > 0


def _select_dispatchable_from_db(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    company: CompanyRecord,
    agents: dict[str, AgentRecord],
    running: list[WorkRecord],
    done_ids: frozenset[str],
    now_dt: dt.datetime,
    now_iso: str,
) -> WorkRecord | None:
    caps = {aid: ag.max_concurrent_runs for aid, ag in agents.items()}
    batch_size = 200
    offset = 0
    while True:
        rows = tx.fetchall(
            """
            SELECT w.* FROM work w
            JOIN agents a ON a.agent_id = w.agent_id AND a.status = 'active'
            WHERE w.status = 'queued'
              AND w.agent_id IS NOT NULL
              AND w.available_at <= ?
              AND NOT EXISTS (
                SELECT 1 FROM work r
                WHERE r.status = 'running' AND r.partition_key = w.partition_key
              )
              AND NOT EXISTS (
                SELECT 1 FROM runs rn
                WHERE rn.work_id = w.work_id AND rn.status = 'running'
              )
            ORDER BY w.priority ASC, w.available_at ASC, w.created_at ASC, w.work_id ASC
            LIMIT ? OFFSET ?
            """,
            (now_iso, batch_size, offset),
        )
        if not rows:
            return None
        queued = [row_to_work(dict(r)) for r in rows]
        eligible = [
            w
            for w in queued
            if w.agent_id in agents
            and not rt.is_work_active(w.work_id)
            and _has_budget_headroom(rt, tx, company=company, agent=agents[w.agent_id], work=w)
        ]
        picked = select_next_dispatchable(
            eligible,
            running_works=running,
            agent_caps=caps,
            max_concurrent_total=company.policy.max_concurrent_runs,
            completed_ids=done_ids,
            now=now_dt,
        )
        if picked is not None:
            return picked
        if len(rows) < batch_size:
            return None
        offset += batch_size


def _claim_next_work_for_run(
    rt: CompanyRuntime,
) -> tuple[WorkRecord, AgentRecord, str, str] | None:
    now_dt = rt.clock.now()
    now_iso = format_utc(now_dt)
    with rt.db.write_tx() as tx:
        company = get_company_required(rt, tx=tx)
        if company.status != "active":
            return None
        running = [
            row_to_work(dict(r))
            for r in tx.fetchall("SELECT * FROM work WHERE status = 'running' LIMIT 200")
        ]
        done_ids = frozenset(
            str(r["work_id"]) for r in tx.fetchall("SELECT work_id FROM work WHERE status = 'done'")
        )
        agents = {
            str(r["agent_id"]): row_to_agent(dict(r))
            for r in tx.fetchall("SELECT * FROM agents WHERE status = 'active'")
        }
        if not agents:
            return None
        picked = _select_dispatchable_from_db(
            rt,
            tx,
            company=company,
            agents=agents,
            running=running,
            done_ids=done_ids,
            now_dt=now_dt,
            now_iso=now_iso,
        )
        if picked is None or picked.agent_id is None:
            return None
        agent = agents[picked.agent_id]
        run_id = new_id("run")
        trace_id = new_trace_id()
        lease_until = _lease_deadline(now_dt, company.policy.default_lease_seconds)
        tx.execute(
            """
            UPDATE work SET status = 'running', lease_until = ?, updated_at = ?
            WHERE work_id = ? AND status = 'queued' AND agent_id IS NOT NULL
            """,
            (lease_until, now_iso, picked.work_id),
        )
        tx.execute(
            """
            INSERT INTO runs (
              run_id, work_id, agent_id, harness, model, status, trace_id,
              started_at, input_tokens, cached_input_tokens,
              output_tokens, cost_micros, cost_basis, log_path
            ) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, 0, 0, 0, NULL, 'unpriced_tokens', ?)
            """,
            (
                run_id,
                picked.work_id,
                agent.agent_id,
                agent.harness,
                agent.model,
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
            detail={"work_id": picked.work_id, "agent_slug": agent.slug},
            trace_id=trace_id,
        )
        w_updated = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (picked.work_id,))
        if w_updated is None:
            return None
        return row_to_work(dict(w_updated)), agent, run_id, trace_id


def _build_exception_run_result(
    rt: CompanyRuntime, *, run_id: str, exc: BaseException
) -> WorkerRunResult:
    is_cancelled = isinstance(exc, asyncio.CancelledError)
    p_usage, p_micros, p_unpriced = rt.llm_proxy.get_run_telemetry(run_id)
    has_proxy = p_usage.input_tokens > 0 or p_usage.output_tokens > 0 or p_unpriced
    err_cost: int | None = None
    err_basis: CostBasis = "unknown_killed" if is_cancelled else "unpriced_tokens"
    if has_proxy and not p_unpriced and p_micros is not None:
        err_cost = p_micros
        err_basis = "partial_proxy" if is_cancelled else "exact_proxy"
    return WorkerRunResult(
        exit_code=-9 if is_cancelled else -1,
        usage=p_usage if has_proxy else TokenUsage(),
        cost_micros=err_cost,
        cost_basis=err_basis,
        killed=is_cancelled,
        error_message=rt.scrubber.scrub_text(str(exc))[:500] or type(exc).__name__,
    )


def _read_charter_context(charter_dir: pathlib.Path | None) -> str:
    if charter_dir is None or not charter_dir.is_dir():
        return ""
    limit, sections = 32_768, []
    for rel, heading, tail in (
        ("COMPANY.md", "# Company Charter (Read-Only)", False),
        ("founder-decisions.md", "# Founder Taste Anchors (Read-Only)", True),
    ):
        try:
            raw = read_relpath_nofollow(
                charter_dir, rel, max_bytes=limit + 1, truncate=True, from_tail=tail
            )
        except NotFoundError:
            continue
        clipped = len(raw) > limit
        text = (raw[-limit:] if tail else raw[:limit]).decode("utf-8", errors="replace").strip()
        if text:
            if clipped:
                text = f"...[truncated]\n{text}" if tail else f"{text}\n...[truncated]"
            sections.append(f"{heading}\n{text}\n")
    return "\n".join(sections) + ("\n" if sections else "")


def _build_run_prompt(
    *,
    work: WorkRecord,
    agent: AgentRecord,
    resume_session_id: str | None = None,
    charter_dir: pathlib.Path | None = None,
) -> str:
    if agent.harness == "scripted":
        return work.instructions
    charter_block = _read_charter_context(charter_dir)
    if resume_session_id is not None:
        new_updates = [u for u in work.updates if u.seq > work.harness_session_update_seq]
        updates_block = "\n".join(f"- [seq={u.seq}] ({u.kind}) {u.note}" for u in new_updates[-20:])
        body = (
            f"## New Updates Since Last Turn\n{updates_block}\n"
            if updates_block
            else "Continue from your preserved workspace and conversation state.\n"
        )
        return (
            f"{charter_block}"
            f"# Resumed Work `{work.work_id}` (latest_update_seq={work.latest_update_seq})\n{body}"
        )
    updates_block = "\n".join(f"- [seq={u.seq}] ({u.kind}) {u.note}" for u in work.updates[-10:])
    return (
        f"{charter_block}"
        f"# Mandate ({agent.slug})\n{agent.mandate}\n\n"
        f"# Work `{work.work_id}` (latest_update_seq={work.latest_update_seq})\n"
        f"## {work.title}\n{work.instructions}\n\n"
        + (f"## Updates\n{updates_block}\n" if updates_block else "")
    )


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


def _has_any_llm_secret_row(rt: CompanyRuntime, provider: str | None) -> bool:
    if not provider:
        return False
    row = rt.db.fetchone(
        "SELECT 1 FROM secrets WHERE scope = 'llm_provider' AND slug = ? LIMIT 1",
        (provider,),
    )
    return row is not None


def _prepare_agent_home(rt: CompanyRuntime, agent_id: str) -> pathlib.Path:
    """Provision persistent per-agent computer home at `sandboxes/agents/<agent_id>/home`."""
    if not agent_id or agent_id in {".", ".."} or "/" in agent_id or "\\" in agent_id:
        raise ForbiddenError(
            "unsafe_agent_home", f"Unsafe agent_id for computer home: {agent_id!r}"
        )
    agents_root = rt.sandboxes_dir / "agents"
    agent_dir = agents_root / agent_id
    home_dir = agent_dir / "home"
    for p in (rt.sandboxes_dir, agents_root, agent_dir, home_dir):
        if p.is_symlink():
            raise ForbiddenError("unsafe_agent_home", f"Symlink forbidden in agent home path: {p}")
    home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return assert_safe_sandbox_path(rt.company_dir, home_dir)


def _read_committed_run_web_domains(snap: ReadSnapshot, run_id: str) -> tuple[str, ...]:
    row = snap.fetchone(
        """
        SELECT r.status AS run_status,
               c.status AS company_status,
               a.status AS agent_status,
               a.allowed_web_domains_json AS allowed_web_domains_json
        FROM runs r
        JOIN agents a ON a.agent_id = r.agent_id
        JOIN company c ON c.singleton_slot = 1
        WHERE r.run_id = ?
        """,
        (run_id,),
    )
    if row is None or (
        str(row["run_status"]),
        str(row["company_status"]),
        str(row["agent_status"]),
    ) != ("running", "active", "active"):
        return ()
    return tuple(str(x) for x in json.loads(str(row["allowed_web_domains_json"] or "[]")))


def _build_web_proxy_env(
    rt: CompanyRuntime, *, run_id: str, agent: AgentRecord
) -> tuple[str | None, str | None, str | None]:
    """Register ephemeral `WebEgressProxy` grant atomically with committed DB policy."""
    if not rt.web_proxy_url:
        return None, None, None
    parsed = urllib.parse.urlsplit(rt.web_proxy_url)
    if not parsed.hostname or parsed.port is None:
        return None, None, None
    tok = new_ephemeral_token()
    with rt.db.serialized_read() as snap:
        domains = _read_committed_run_web_domains(snap, run_id)
        if not domains:
            return None, None, None
        rt.web_proxy.register_run(
            RegisteredWebProxyGrant(
                token=tok,
                run_id=run_id,
                agent_id=agent.agent_id,
                allowed_domains=domains,
            )
        )
    host_part = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    auth_url = f"http://sd:{tok}@{host_part}:{parsed.port}"
    no_proxy_hosts = ["127.0.0.1", "localhost", "::1"]
    wrk_host = urllib.parse.urlsplit(rt.worker_plane_url).hostname
    if wrk_host and wrk_host not in no_proxy_hosts:
        no_proxy_hosts.append(wrk_host)
    return auth_url, tok, ",".join(no_proxy_hosts)


def _abort_prelaunch_for_inactive_agent(
    rt: CompanyRuntime, *, run_id: str, work_id: str, agent_status: str
) -> None:
    now = rt.now_iso()
    next_work_status = "cancelled" if agent_status == "retired" else "queued"
    with rt.db.write_tx() as tx:
        tx.execute(
            "UPDATE runs SET status = 'interrupted', finished_at = ?, "
            "cost_basis = 'unknown_killed' WHERE run_id = ? AND status = 'running'",
            (now, run_id),
        )
        tx.execute(
            "UPDATE work SET status = ?, lease_until = NULL, "
            "completed_at = CASE WHEN ? = 'cancelled' THEN ? ELSE completed_at END, updated_at = ? "
            "WHERE work_id = ? AND status = 'running'",
            (next_work_status, next_work_status, now, now, work_id),
        )
        if next_work_status == "cancelled":
            wake_dependent_works_tx(
                rt, tx, finished_work_ids=(work_id,), terminal_status="cancelled"
            )


async def _prepare_work_sandbox(
    rt: CompanyRuntime, *, work: WorkRecord, agent: AgentRecord, ws: WorkspaceRecord
) -> tuple[pathlib.Path, pathlib.Path | None, pathlib.Path, bool]:
    """Provision work sandbox dir, returning `(work_dir, company_dir, harness_home, resumed)`."""
    sandbox_root = rt.sandboxes_dir / work.work_id
    harness_home = sandbox_root / "harness-home"
    resumed = harness_home.is_dir() and not harness_home.is_symlink()
    await rt.sandbox.provision_sandbox(work.work_id)
    harness_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if ws.kind == "company":
        rt.company_workspace_dir.mkdir(parents=True, exist_ok=True)
        return rt.company_workspace_dir, None, harness_home, resumed
    safe_root = assert_safe_external_workspace_root(rt.company_dir, pathlib.Path(ws.root_path))
    if ws.kind == "directory":
        return safe_root, rt.company_workspace_dir, harness_home, resumed
    work_repo = sandbox_root / "repo"
    if not ((work_repo / ".git").exists() and not work_repo.is_symlink()):
        resumed = False
        await clone_work_repo(
            safe_root,
            work_repo,
            default_branch=ws.default_branch,
            author_name=agent.name,
            author_email=f"{agent.slug}@sourdough.local",
        )
    return work_repo, rt.company_workspace_dir, harness_home, resumed


async def _settle_run_sandbox(rt: CompanyRuntime, *, work_id: str) -> None:
    w_row = rt.db.fetchone(
        "SELECT w.status, ws.kind AS ws_kind FROM work w "
        "JOIN workspaces ws ON ws.workspace_id = w.workspace_id WHERE w.work_id = ?",
        (work_id,),
    )
    if w_row is None or str(w_row["status"]) in TERMINAL_WORK_STATUSES:
        repo_dir = rt.sandboxes_dir / work_id / "repo"
        has_repo = repo_dir.is_dir() and not repo_dir.is_symlink()
        keep_repo = (
            w_row is not None and str(w_row["status"]) == "done" and str(w_row["ws_kind"]) == "git"
        )
        await destroy_work_sandbox(rt, work_id, preserve_git_repo=keep_repo)
        if keep_repo and has_repo:
            with rt.db.write_tx() as tx:
                write_audit(
                    rt,
                    tx,
                    actor_type="system",
                    actor_id="scheduler",
                    event_type="work.git_artifact_retained",
                    resource_type="work",
                    resource_id=work_id,
                    detail={"repo_path": str(repo_dir)},
                )
    else:
        await rt.sandbox.hibernate_sandbox(work_id)


def _lease_renew_min_gap(lease_seconds: int) -> dt.timedelta:
    return dt.timedelta(seconds=min(15.0, max(0.25, lease_seconds / 6.0)))


def _lease_deadline(now_dt: dt.datetime, lease_seconds: int) -> str:
    """Compute persisted `lease_until` including throttle headroom so full idle window holds."""
    return format_utc(
        now_dt + dt.timedelta(seconds=lease_seconds) + _lease_renew_min_gap(lease_seconds)
    )


def _make_lease_renewer(
    rt: CompanyRuntime, *, work_id: str, run_id: str, lease_seconds: int
) -> Callable[[], None]:
    """Build a throttled, race-safe activity heartbeat extending `work.lease_until`."""
    min_gap = _lease_renew_min_gap(lease_seconds)
    last_renewed = [rt.clock.now()]

    def _renew() -> None:
        now_dt = rt.clock.now()
        if (now_dt - last_renewed[0]) < min_gap:
            return
        new_lease = _lease_deadline(now_dt, lease_seconds)
        now_iso = format_utc(now_dt)
        with contextlib.suppress(InvariantError), rt.db.write_tx() as tx:
            tx.execute(
                """
                UPDATE work SET lease_until = ?, updated_at = ?
                WHERE work_id = ? AND status = 'running'
                  AND EXISTS (
                    SELECT 1 FROM runs
                    WHERE run_id = ? AND work_id = ? AND status = 'running'
                  )
                """,
                (new_lease, now_iso, work_id, run_id, work_id),
            )
        last_renewed[0] = now_dt

    return _renew


async def execute_claimed_run(
    rt: CompanyRuntime,
    *,
    work: WorkRecord,
    agent: AgentRecord,
    run_id: str,
    trace_id: str,
) -> None:
    """Prepare work-scoped sandbox, register `0ms` tokens, run harness, and settle."""
    mcp_token = new_ephemeral_token()
    llm_token: str | None = None
    finalized = False
    used_resume = False
    rt.mark_work_active(work.work_id)
    try:
        with rt.db.write_tx() as tx:
            company = get_company_required(rt, tx=tx)
            ws = get_workspace_by_id(rt, work.workspace_id, tx=tx)
            shared_scopes = _build_shared_budget_scopes(
                rt, tx, company=company, agent=agent, work=work
            )
            budget_remaining = max(
                0,
                min(
                    cap - db_settled - rt.llm_proxy.unsettled_scope_committed(scope_key)
                    for scope_key, cap, db_settled in shared_scopes
                ),
            )
        work_dir, company_dir, harness_home, resumed_sandbox = await _prepare_work_sandbox(
            rt, work=work, agent=agent, ws=ws
        )
        agent_home = _prepare_agent_home(rt, agent.agent_id)

        run_live = rt.db.fetchone(
            """
            SELECT r.status AS run_status, w.status AS work_status, c.status AS company_status,
                   a.status AS agent_status, a.allowed_web_domains_json AS allowed_web_domains_json
            FROM runs r
            JOIN work w ON w.work_id = r.work_id
            JOIN agents a ON a.agent_id = r.agent_id
            JOIN company c ON c.singleton_slot = 1
            WHERE r.run_id = ?
            """,
            (run_id,),
        )
        if (
            run_live is None
            or str(run_live["run_status"]) != "running"
            or str(run_live["work_status"]) != "running"
            or str(run_live["company_status"]) != "active"
        ):
            finalized = True
            return
        if str(run_live["agent_status"]) != "active":
            _abort_prelaunch_for_inactive_agent(
                rt, run_id=run_id, work_id=work.work_id, agent_status=str(run_live["agent_status"])
            )
            finalized = True
            return
        agent = replace(
            agent,
            allowed_web_domains=tuple(
                str(x) for x in json.loads(str(run_live["allowed_web_domains_json"] or "[]"))
            ),
        )

        responses_dir = rt.sandboxes_dir / work.work_id / "responses"
        responses_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        guest_paths = rt.sandbox.resolve_guest_paths(
            host_work_dir=work_dir,
            company_clone_dir=company_dir,
            staged_config_dir=harness_home,
            responses_dir=responses_dir,
            agent_home_dir=agent_home,
        )
        renew_lease = _make_lease_renewer(
            rt,
            work_id=work.work_id,
            run_id=run_id,
            lease_seconds=company.policy.default_lease_seconds,
        )
        pulse = RunActivityPulse(on_beat=renew_lease)
        ctx = ActiveRunContext(
            token=mcp_token,
            run_id=run_id,
            work_id=work.work_id,
            agent_id=agent.agent_id,
            agent_slug=agent.slug,
            workspace_id=ws.workspace_id,
            workspace_slug=ws.slug,
            work_clone_dir=work_dir,
            company_clone_dir=company_dir,
            trace_id=trace_id,
            observed_update_seq=work.latest_update_seq,
            activity_pulse=pulse,
            response_spill_host_dir=responses_dir,
            response_spill_guest_dir=guest_paths.responses_dir,
        )
        rt.mcp_tokens.register(ctx)

        provider = rt.worker.default_provider_for_harness(agent.harness)
        llm_secret = _resolve_llm_secret(rt, provider)
        has_vault_provider = _has_any_llm_secret_row(rt, provider)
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
                    shared_scopes=shared_scopes,
                )
            )

        web_proxy_url, web_proxy_token, no_proxy = _build_web_proxy_env(
            rt, run_id=run_id, agent=agent
        )
        can_resume = (
            resumed_sandbox
            and work.harness_session_id is not None
            and work.harness_session_harness == agent.harness
            and work.harness_session_agent_id == agent.agent_id
            and harness_home.is_dir()
        )
        resume_session_id = work.harness_session_id if can_resume else None
        used_resume = resume_session_id is not None
        prompt = _build_run_prompt(
            work=work,
            agent=agent,
            resume_session_id=resume_session_id,
            charter_dir=rt.charter_dir,
        )

        spec = WorkerRunSpec(
            run_id=run_id,
            work_id=work.work_id,
            agent_id=agent.agent_id,
            agent_slug=agent.slug,
            harness=agent.harness,
            harness_options=agent.harness_options,
            model=agent.model,
            prompt=prompt,
            work_dir=work_dir,
            company_clone_dir=company_dir,
            worker_plane_url=rt.worker_plane_url,
            mcp_token=mcp_token,
            llm_proxy_token=llm_token,
            llm_provider=provider,
            log_path=rt.logs_dir / f"{run_id}.jsonl",
            timeout_seconds=company.policy.default_lease_seconds,
            max_wall_seconds=company.policy.default_lease_seconds * 12,
            activity_pulse=pulse,
            trace_id=trace_id,
            writable=True,
            internal_network=rt.internal_network,
            is_production=rt.is_production,
            allow_host_auth=(not rt.is_production and not has_vault_provider),
            harness_home_dir=harness_home,
            agent_home_dir=agent_home,
            response_spill_dir=responses_dir,
            web_proxy_url=web_proxy_url,
            web_proxy_token=web_proxy_token,
            no_proxy=no_proxy,
            resume_session_id=resume_session_id,
            persistent_home=True,
        )
        res = await rt.worker.run(spec)
        live_ctx = rt.mcp_tokens.get_by_run(run_id)
        obs_seq = live_ctx.observed_update_seq if live_ctx is not None else work.latest_update_seq
        _finalize_run(
            rt,
            work=work,
            agent=agent,
            run_id=run_id,
            trace_id=trace_id,
            res=res,
            used_resume_session=used_resume,
            observed_update_seq=obs_seq,
        )
        finalized = True
    except BaseException as exc:
        if not finalized:
            err_res = _build_exception_run_result(rt, run_id=run_id, exc=exc)
            _finalize_run(
                rt,
                work=work,
                agent=agent,
                run_id=run_id,
                trace_id=trace_id,
                res=err_res,
                used_resume_session=used_resume,
            )
        if isinstance(exc, asyncio.CancelledError):
            raise
        logger.exception("execute_claimed_run failed for run_id=%s", run_id)
    finally:
        rt.mcp_tokens.revoke_run(run_id)
        rt.llm_proxy.revoke_run(run_id)
        rt.web_proxy.revoke_run(run_id)
        rt.llm_proxy.mark_run_settled(run_id)
        try:
            await _settle_run_sandbox(rt, work_id=work.work_id)
        except Exception:
            logger.exception("Failed to settle sandbox for work_id=%s", work.work_id)
        finally:
            rt.unmark_work_active(work.work_id)
            rt.signal_wakeup()


def _settle_natural_exit_tx(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    work: WorkRecord,
    agent: AgentRecord,
    trace_id: str,
    now: str,
    observed_update_seq: int,
) -> str:
    """Settle a clean `exit 0` run: requeue on unseen founder steer, else mark `done`."""
    live = tx.fetchone("SELECT latest_update_seq FROM work WHERE work_id = ?", (work.work_id,))
    if observed_update_seq < (int(live["latest_update_seq"]) if live else work.latest_update_seq):
        tx.execute(
            "UPDATE work SET status='queued', lease_until=NULL, updated_at=? "
            "WHERE work_id=? AND status='running'",
            (now, work.work_id),
        )
        return "queued"
    tx.execute(
        "UPDATE work SET status='done', lease_until=NULL, completed_at=?, updated_at=? "
        "WHERE work_id=? AND status='running'",
        (now, now, work.work_id),
    )
    wake_dependent_works_tx(rt, tx, finished_work_ids=(work.work_id,), terminal_status="done")
    write_audit(
        rt,
        tx,
        actor_type="agent",
        actor_id=agent.agent_id,
        event_type="work.completed",
        resource_type="work",
        resource_id=work.work_id,
        detail={"agent_slug": agent.slug},
        trace_id=trace_id,
    )
    return "done"


def _update_work_session_tx(
    tx: WriteTransaction,
    *,
    work: WorkRecord,
    agent: AgentRecord,
    res: WorkerRunResult,
    used_resume_session: bool,
    run_owned: bool,
    persisted_status: str,
) -> None:
    if not run_owned and persisted_status != "completed":
        return
    if used_resume_session and persisted_status != "completed" and not res.killed:
        tx.execute(
            "UPDATE work SET harness_session_id = NULL, harness_session_harness = NULL, "
            "harness_session_agent_id = NULL WHERE work_id = ?",
            (work.work_id,),
        )
        return
    if persisted_status != "completed":
        return
    ag_row = tx.fetchone("SELECT mandate FROM agents WHERE agent_id = ?", (agent.agent_id,))
    if ag_row is None or str(ag_row["mandate"]) != agent.mandate:
        return
    if (parsed_sid := try_parse_session_id(res.session_id)) is not None:
        tx.execute(
            "UPDATE work SET harness_session_id = ?, harness_session_harness = ?, "
            "harness_session_agent_id = ?, harness_session_update_seq = ? WHERE work_id = ?",
            (parsed_sid, agent.harness, agent.agent_id, work.latest_update_seq, work.work_id),
        )


def _requeue_or_fail_work_tx(
    rt: CompanyRuntime, tx: WriteTransaction, *, work_id: str, retries: int, now_iso: str
) -> None:
    next_st = "failed" if retries >= 3 else "queued"
    tx.execute(
        "UPDATE work SET status = ?, failure_retries = ?, lease_until = NULL, "
        "completed_at = CASE WHEN ? = 'failed' THEN ? ELSE completed_at END, updated_at = ? "
        "WHERE work_id = ?",
        (next_st, retries, next_st, now_iso, now_iso, work_id),
    )
    if next_st == "failed":
        wake_dependent_works_tx(rt, tx, finished_work_ids=(work_id,), terminal_status="failed")


def _finalize_run(
    rt: CompanyRuntime,
    *,
    work: WorkRecord,
    agent: AgentRecord,
    run_id: str,
    trace_id: str,
    res: WorkerRunResult,
    used_resume_session: bool = False,
    observed_update_seq: int | None = None,
) -> None:
    now_dt = rt.clock.now()
    now_iso = format_utc(now_dt)
    day_k, mon_k = utc_day_key(now_dt), utc_month_key(now_dt)
    run_status = "interrupted" if res.killed else ("completed" if res.exit_code == 0 else "failed")

    settled_natural_status: str | None = None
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
        persisted_status = run_status
        if not run_owned:
            existing_run = tx.fetchone("SELECT status FROM runs WHERE run_id = ?", (run_id,))
            if existing_run is not None:
                persisted_status = str(existing_run["status"])
            tx.execute(
                """
                UPDATE runs
                SET sandbox_id = COALESCE(sandbox_id, ?),
                    exit_code = COALESCE(exit_code, ?),
                    summary = COALESCE(summary, ?)
                WHERE run_id = ?
                """,
                (res.sandbox_id, res.exit_code, res.summary, run_id),
            )
            cost_cur = tx.execute(
                """
                UPDATE runs
                SET input_tokens = ?, cached_input_tokens = ?, output_tokens = ?,
                    cost_micros = ?, cost_basis = ?
                WHERE run_id = ? AND cost_micros IS NULL
                  AND input_tokens = 0 AND output_tokens = 0
                """,
                (
                    res.usage.input_tokens,
                    res.usage.cached_input_tokens,
                    res.usage.output_tokens,
                    res.cost_micros,
                    res.cost_basis,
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
                elif res.exit_code == 0:
                    settled_natural_status = _settle_natural_exit_tx(
                        rt,
                        tx,
                        work=work,
                        agent=agent,
                        trace_id=trace_id,
                        now=now_iso,
                        observed_update_seq=(
                            observed_update_seq
                            if observed_update_seq is not None
                            else work.latest_update_seq
                        ),
                    )
                else:
                    _requeue_or_fail_work_tx(
                        rt,
                        tx,
                        work_id=work.work_id,
                        retries=int(w_row["failure_retries"]) + 1,
                        now_iso=now_iso,
                    )
        _update_work_session_tx(
            tx,
            work=work,
            agent=agent,
            res=res,
            used_resume_session=used_resume_session,
            run_owned=run_owned,
            persisted_status=persisted_status,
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
                "status": persisted_status,
                "exit_code": res.exit_code,
                "cost_basis": res.cost_basis,
            },
            trace_id=trace_id,
        )
    if settled_natural_status == "done":
        rt.events.publish("work.completed", now_iso, {"work_id": work.work_id})
    rt.llm_proxy.mark_run_settled(run_id)


class WorkScheduler:
    """Async scheduler loop dispatching multi-partition runs with `<0.01ms` wakeups."""

    def __init__(
        self,
        rt: CompanyRuntime,
        *,
        poll_interval_seconds: float = 1.0,
        sandbox_sweep_interval_seconds: float = 60.0,
    ) -> None:
        """Bind scheduler loop to `CompanyRuntime`."""
        self._rt = rt
        self._poll_interval = poll_interval_seconds
        self._sweep_interval = dt.timedelta(seconds=sandbox_sweep_interval_seconds)
        self._last_sandbox_sweep_at: dt.datetime | None = None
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
            self._last_sandbox_sweep_at is None
            or (now_dt - self._last_sandbox_sweep_at) >= self._sweep_interval
        ):
            self._last_sandbox_sweep_at = now_dt
            await sweep_terminal_sandboxes(self._rt)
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
