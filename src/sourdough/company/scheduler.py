"""Partitioned priority scheduler, `$0` deadline wakes, lease recovery, and dual-clone execution."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import os
import pathlib
import stat
from typing import TYPE_CHECKING, Final

from sourdough.company.memory import build_lazy_memory_index, run_sleep_time_memory_gc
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
from sourdough.company.verification_gate import settle_natural_exit_tx
from sourdough.company.work import append_work_update_tx, wake_dependent_works_tx
from sourdough.company.workspaces import get_workspace_by_id, get_workspace_by_slug
from sourdough.domain.clock import format_utc, utc_day_key, utc_month_key
from sourdough.domain.errors import (
    ConflictError,
    ForbiddenError,
    InvariantError,
    NotFoundError,
    ValidationError,
)
from sourdough.domain.ids import new_ephemeral_token, new_id, new_trace_id
from sourdough.domain.scheduling import compute_audit_daily_cap_micros, select_next_dispatchable
from sourdough.domain.types import (
    AgentRecord,
    CompanyRecord,
    CostBasis,
    TokenUsage,
    WorkerRunResult,
    WorkerRunSpec,
    WorkRecord,
)
from sourdough.platform.egress.llm_proxy import RegisteredProxyGrant
from sourdough.platform.git_cli import clone_standalone, resolve_ref_sha
from sourdough.platform.harnesses.registry import try_parse_session_id
from sourdough.platform.host_files import rmtree_nofollow_force, write_relpath_nofollow

if TYPE_CHECKING:
    from sourdough.domain.types import WorkspaceRecord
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
              AND NOT EXISTS (
                SELECT 1 FROM work aw
                WHERE aw.parent_work_id = work.work_id
                  AND aw.mode = 'audit'
                  AND aw.status IN ('open', 'queued', 'running', 'waiting', 'blocked')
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
    if work.mode == "audit":
        audit_cap = compute_audit_daily_cap_micros(
            company.policy.company_daily_limit_micros, company.policy.audit_budget_cap_bps
        )
        audit_spent, _, _ = read_budget_window(
            tx, window_kind="audit_daily", scope_ref=company.company_id, window_key=day_k
        )
        scopes.append((f"audit_daily:{company.company_id}:{day_k}", audit_cap, audit_spent))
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
    aging_seconds = company.policy.priority_aging_seconds
    aging_cutoff = (
        format_utc(now_dt - dt.timedelta(seconds=aging_seconds)) if aging_seconds > 0 else None
    )
    batch_size = 200
    offset = 0
    while True:
        rows = tx.fetchall(
            """
            SELECT w.* FROM work w
            JOIN agents a ON a.agent_id = w.agent_id AND a.status = 'active'
            WHERE w.status = 'queued'
              AND w.available_at <= ?
              AND NOT EXISTS (
                SELECT 1 FROM work r
                WHERE r.status = 'running' AND r.partition_key = w.partition_key
              )
              AND NOT EXISTS (
                SELECT 1 FROM runs rn
                WHERE rn.work_id = w.work_id AND rn.status = 'running'
              )
            ORDER BY
              CASE
                WHEN w.priority = 3 AND ? IS NOT NULL AND w.available_at <= ? THEN 2
                ELSE w.priority
              END ASC,
              w.available_at ASC, w.created_at ASC, w.work_id ASC
            LIMIT ? OFFSET ?
            """,
            (now_iso, aging_cutoff, aging_cutoff, batch_size, offset),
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
            p1_reserved_slots=company.policy.p1_reserved_slots,
            aging_seconds=company.policy.priority_aging_seconds,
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
            str(r["work_id"])
            for r in tx.fetchall("SELECT work_id FROM work WHERE status IN ('done', 'no_op')")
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


def _record_wip_conflict_tx(
    rt: CompanyRuntime,
    *,
    work_id: str,
    base_sha: str,
    company_workspace: bool = False,
) -> WorkRecord | None:
    col = "company_wip_ref" if company_workspace else "wip_ref"
    ws_label = "company workspace" if company_workspace else "workspace"
    with rt.db.write_tx() as tx:
        tx.execute(
            f"UPDATE work SET {col} = NULL, updated_at = ? WHERE work_id = ?",
            (rt.now_iso(), work_id),
        )
        append_work_update_tx(
            rt,
            tx,
            work_id=work_id,
            actor_type="system",
            actor_id="scheduler",
            kind="wip_replay_conflict",
            note=(
                f"Saved {ws_label} WIP edits conflicted with newer main; resumed cleanly on "
                f"fresh base {base_sha[:8]}."
            ),
        )
        w_fresh = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (work_id,))
        return row_to_work(dict(w_fresh)) if w_fresh is not None else None


_EXECUTE_DISCIPLINE_BLOCK: Final[str] = (
    "# Operating Discipline (see `company:skills/verification/SKILL.md`)\n"
    "- Exhaust authoritative primary records (workspace, ledger, and connected read-only sources) "
    "before mutating state or escalating externally.\n"
    "- Git `origin` is authenticated and live: commit and `git push` repository changes to "
    "publish them through verification; exit cleanly when your work is complete.\n"
)
_AUDIT_DISCIPLINE_BLOCK: Final[str] = (
    "# Clean-Room Audit Mode (`mode=audit`)\n"
    "- Independently verify the target changeset and live read-only reality against all "
    "requirements, edge cases, and collateral-edit risks before recording your verdict.\n"
)
_ISOLATED_RESEARCH_DISCIPLINE_BLOCK: Final[str] = (
    "# Isolated Research Mode (`mode=isolated_research`)\n"
    "- Read-only sandbox (zero company/repo mounts; mutating external calls forbidden). "
    "Verify primary read-only observations and settle via `sourdough_record_finding`.\n"
)


async def _build_run_prompt(
    rt: CompanyRuntime,
    *,
    work: WorkRecord,
    agent: AgentRecord,
    resume_session_id: str | None = None,
) -> str:
    if agent.harness == "scripted":
        return work.instructions
    if resume_session_id is not None:
        new_updates = [u for u in work.updates if u.seq > work.harness_session_update_seq]
        updates_block = "\n".join(f"- [seq={u.seq}] ({u.kind}) {u.note}" for u in new_updates[-20:])
        body = (
            f"## New Updates Since Last Turn\n{updates_block}\n"
            if updates_block
            else "Continue from your preserved workspace and conversation state.\n"
        )
        return (
            f"# Resumed Work `{work.work_id}` (latest_update_seq={work.latest_update_seq})\n{body}"
        )
    mem_index = (
        ""
        if work.mode in {"audit", "isolated_research"}
        else await build_lazy_memory_index(rt, agent_slug=agent.slug)
    )
    if work.mode == "audit":
        discipline = _AUDIT_DISCIPLINE_BLOCK
    elif work.mode == "isolated_research":
        discipline = _ISOLATED_RESEARCH_DISCIPLINE_BLOCK
    else:
        discipline = _EXECUTE_DISCIPLINE_BLOCK
    updates_block = "\n".join(f"- [seq={u.seq}] ({u.kind}) {u.note}" for u in work.updates[-10:])
    return (
        f"# Mandate ({agent.slug})\n{agent.mandate}\n\n"
        f"{discipline}\n"
        + (f"{mem_index}\n" if mem_index else "")
        + f"# Work `{work.work_id}` (latest_update_seq={work.latest_update_seq})\n"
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


async def _prepare_run_clones(
    rt: CompanyRuntime,
    *,
    work: WorkRecord,
    agent: AgentRecord,
    ws: WorkspaceRecord,
    company_ws: WorkspaceRecord,
    run_clone_root: pathlib.Path,
) -> tuple[WorkRecord, str, pathlib.Path, pathlib.Path | None, str | None]:
    work_clone = run_clone_root / "repo"
    company_clone: pathlib.Path | None = None
    company_base_sha: str | None = None
    repo_path = pathlib.Path(ws.root_path)
    extra_fetch_refs: tuple[str, ...] = ()
    if work.mode == "audit" and work.target_changeset_id:
        c_row = rt.db.fetchone(
            "SELECT checked_sha FROM changesets WHERE changeset_id = ?",
            (work.target_changeset_id,),
        )
        if c_row is not None:
            base_sha = str(c_row["checked_sha"])
            extra_fetch_refs = (f"refs/changesets/{work.target_changeset_id}",)
        else:
            base_sha = await resolve_ref_sha(repo_path, f"refs/heads/{ws.default_branch}")
    else:
        base_sha = await resolve_ref_sha(repo_path, f"refs/heads/{ws.default_branch}")

    if work.mode == "isolated_research":
        work_clone.mkdir(parents=True, exist_ok=True)
        return work, base_sha, work_clone, None, None

    author_email = f"{agent.slug}@sourdough.local"
    wip_conflicted = await clone_standalone(
        repo_path,
        work_clone,
        commit_sha=base_sha,
        remote_url=f"http://sourdough.local/git/{ws.slug}.git",
        default_branch=ws.default_branch,
        checkout_branch=(work.mode == "execute"),
        author_name=agent.name,
        author_email=author_email,
        wip_ref=work.wip_ref,
        extra_fetch_refs=extra_fetch_refs,
    )
    if wip_conflicted:
        refreshed = _record_wip_conflict_tx(rt, work_id=work.work_id, base_sha=base_sha)
        if refreshed is not None:
            work = refreshed
    if ws.kind == "attached_git" and work.mode == "execute":
        company_clone = run_clone_root / "company"
        company_base_sha = await resolve_ref_sha(
            pathlib.Path(company_ws.root_path), f"refs/heads/{company_ws.default_branch}"
        )
        co_wip_conflicted = await clone_standalone(
            pathlib.Path(company_ws.root_path),
            company_clone,
            commit_sha=company_base_sha,
            remote_url="http://sourdough.local/git/company.git",
            default_branch=company_ws.default_branch,
            checkout_branch=True,
            author_name=agent.name,
            author_email=author_email,
            wip_ref=work.company_wip_ref,
        )
        if co_wip_conflicted:
            refreshed_co = _record_wip_conflict_tx(
                rt,
                work_id=work.work_id,
                base_sha=company_base_sha,
                company_workspace=True,
            )
            if refreshed_co is not None:
                work = refreshed_co
    return work, base_sha, work_clone, company_clone, company_base_sha


async def _can_reuse_persistent_clone(
    repo_path: pathlib.Path, clone_dir: pathlib.Path, saved_base_sha: str | None
) -> str | None:
    if (
        not saved_base_sha
        or clone_dir.is_symlink()
        or not (clone_dir / ".git").is_dir()
        or (clone_dir / ".git").is_symlink()
    ):
        return None
    try:
        return await resolve_ref_sha(repo_path, saved_base_sha)
    except NotFoundError, ValidationError, InvariantError:
        return None


def _persist_sandbox_bases_tx(
    rt: CompanyRuntime, work_id: str, base_sha: str, company_base_sha: str | None
) -> None:
    with rt.db.write_tx() as tx:
        tx.execute(
            "UPDATE work SET sandbox_base_sha = ?, sandbox_company_base_sha = ? WHERE work_id = ?",
            (base_sha, company_base_sha, work_id),
        )


def _read_text_nofollow(path: pathlib.Path) -> str | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return fh.read(256 * 1024).decode("utf-8")
    except OSError, UnicodeDecodeError:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        return None


def _ensure_reused_clone_git_remote(
    clone_dir: pathlib.Path, *, remote_url: str, default_branch: str, base_sha: str
) -> bool:
    """Migrate pre-upgrade reused sandboxes (missing `origin`/branch) strictly via `O_NOFOLLOW`."""
    git_dir = clone_dir / ".git"
    if clone_dir.is_symlink() or git_dir.is_symlink() or not git_dir.is_dir():
        return False
    cfg_text = _read_text_nofollow(git_dir / "config")
    if cfg_text is None:
        return False
    if f"url = {remote_url}" in cfg_text:
        return True
    if '[remote "origin"]' in cfg_text:
        return False
    block = (
        f'\n[remote "origin"]\n\turl = {remote_url}\n'
        f"\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
        f'[branch "{default_branch}"]\n\tremote = origin\n'
        f"\tmerge = refs/heads/{default_branch}\n"
    )
    try:
        write_relpath_nofollow(git_dir, "config", (cfg_text + block).encode("utf-8"))
        write_relpath_nofollow(
            git_dir, f"refs/remotes/origin/{default_branch}", f"{base_sha}\n".encode("ascii")
        )
        head_text = (_read_text_nofollow(git_dir / "HEAD") or "").strip()
        if len(head_text) == 40 and all(c in "0123456789abcdef" for c in head_text.lower()):
            write_relpath_nofollow(
                git_dir, f"refs/heads/{default_branch}", f"{head_text}\n".encode("ascii")
            )
            write_relpath_nofollow(
                git_dir, "HEAD", f"ref: refs/heads/{default_branch}\n".encode("ascii")
            )
    except OSError, ForbiddenError:
        return False
    return True


async def _prepare_persistent_work_sandbox(
    rt: CompanyRuntime,
    *,
    work: WorkRecord,
    agent: AgentRecord,
    ws: WorkspaceRecord,
    company_ws: WorkspaceRecord,
) -> tuple[WorkRecord, str, pathlib.Path, pathlib.Path | None, str | None, pathlib.Path, bool]:
    sandbox_root = rt.sandboxes_dir / work.work_id
    work_clone, harness_home = sandbox_root / "repo", sandbox_root / "harness-home"
    await rt.sandbox.provision_sandbox(work.work_id)

    reused_sha = await _can_reuse_persistent_clone(
        pathlib.Path(ws.root_path), work_clone, work.sandbox_base_sha
    )
    if reused_sha is not None and _ensure_reused_clone_git_remote(
        work_clone,
        remote_url=f"http://sourdough.local/git/{ws.slug}.git",
        default_branch=ws.default_branch,
        base_sha=reused_sha,
    ):
        harness_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        company_clone: pathlib.Path | None = None
        company_base_sha: str | None = None
        if ws.kind == "attached_git":
            company_clone = sandbox_root / "company"
            company_repo = pathlib.Path(company_ws.root_path)
            company_base_sha = await _can_reuse_persistent_clone(
                company_repo, company_clone, work.sandbox_company_base_sha
            )
            if company_base_sha is not None and not _ensure_reused_clone_git_remote(
                company_clone,
                remote_url="http://sourdough.local/git/company.git",
                default_branch=company_ws.default_branch,
                base_sha=company_base_sha,
            ):
                company_base_sha = None
            if company_base_sha is None:
                rmtree_nofollow_force(company_clone)
                company_base_sha = await resolve_ref_sha(
                    company_repo, f"refs/heads/{company_ws.default_branch}"
                )
                await clone_standalone(
                    company_repo,
                    company_clone,
                    commit_sha=company_base_sha,
                    remote_url="http://sourdough.local/git/company.git",
                    default_branch=company_ws.default_branch,
                    checkout_branch=True,
                    author_name=agent.name,
                    author_email=f"{agent.slug}@sourdough.local",
                )
                _persist_sandbox_bases_tx(rt, work.work_id, reused_sha, company_base_sha)
        return work, reused_sha, work_clone, company_clone, company_base_sha, harness_home, True

    rmtree_nofollow_force(sandbox_root)
    sandbox_root.mkdir(parents=True, exist_ok=True)
    harness_home.mkdir(mode=0o700, exist_ok=True)
    work, base_sha, work_clone, company_clone, company_base_sha = await _prepare_run_clones(
        rt, work=work, agent=agent, ws=ws, company_ws=company_ws, run_clone_root=sandbox_root
    )
    _persist_sandbox_bases_tx(rt, work.work_id, base_sha, company_base_sha)
    return work, base_sha, work_clone, company_clone, company_base_sha, harness_home, False


async def _settle_run_sandbox(
    rt: CompanyRuntime,
    *,
    is_persistent: bool,
    work_id: str,
    ephemeral_root: pathlib.Path,
) -> None:
    if not is_persistent:
        rmtree_nofollow_force(ephemeral_root)
        return
    w_row = rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (work_id,))
    if w_row is None or str(w_row["status"]) in TERMINAL_WORK_STATUSES:
        await destroy_work_sandbox(rt, work_id)
    else:
        await rt.sandbox.hibernate_sandbox(work_id)


async def execute_claimed_run(
    rt: CompanyRuntime,
    *,
    work: WorkRecord,
    agent: AgentRecord,
    run_id: str,
    trace_id: str,
) -> None:
    """Prepare work-scoped or clean-room sandbox, register `0ms` tokens, run, and settle."""
    is_persistent = work.mode == "execute"
    run_clone_root = rt.clones_dir / run_id
    mcp_token = new_ephemeral_token()
    llm_token: str | None = None
    finalized = False
    used_resume = False
    rt.mark_work_active(work.work_id)
    try:
        with rt.db.write_tx() as tx:
            company = get_company_required(rt, tx=tx)
            ws = get_workspace_by_id(rt, work.workspace_id, tx=tx)
            company_ws = get_workspace_by_slug(rt, "company", tx=tx)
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
        harness_home: pathlib.Path | None = None
        resumed_sandbox = False
        if is_persistent:
            (
                work,
                base_sha,
                work_clone,
                company_clone,
                company_base_sha,
                harness_home,
                resumed_sandbox,
            ) = await _prepare_persistent_work_sandbox(
                rt, work=work, agent=agent, ws=ws, company_ws=company_ws
            )
        else:
            work, base_sha, work_clone, company_clone, company_base_sha = await _prepare_run_clones(
                rt,
                work=work,
                agent=agent,
                ws=ws,
                company_ws=company_ws,
                run_clone_root=run_clone_root,
            )

        run_live = rt.db.fetchone(
            """
            SELECT r.status AS run_status, w.status AS work_status, c.status AS company_status
            FROM runs r
            JOIN work w ON w.work_id = r.work_id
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
            observed_update_seq=work.latest_update_seq,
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

        can_resume = (
            is_persistent
            and resumed_sandbox
            and work.harness_session_id is not None
            and work.harness_session_harness == agent.harness
            and work.harness_session_agent_id == agent.agent_id
            and harness_home is not None
            and harness_home.is_dir()
        )
        resume_session_id = work.harness_session_id if can_resume else None
        used_resume = resume_session_id is not None
        prompt = await _build_run_prompt(
            rt, work=work, agent=agent, resume_session_id=resume_session_id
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
            writable=(work.mode != "isolated_research"),
            internal_network=rt.internal_network,
            is_production=rt.is_production,
            allow_host_auth=(not rt.is_production and not has_vault_provider),
            harness_home_dir=harness_home,
            resume_session_id=resume_session_id,
            persistent_home=is_persistent,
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
        rt.llm_proxy.mark_run_settled(run_id)
        try:
            await _settle_run_sandbox(
                rt,
                is_persistent=is_persistent,
                work_id=work.work_id,
                ephemeral_root=run_clone_root,
            )
        except Exception:
            logger.exception("Failed to settle sandbox for work_id=%s", work.work_id)
        finally:
            rt.unmark_work_active(work.work_id)
            rt.signal_wakeup()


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
    if work.mode != "execute" or (not run_owned and persisted_status != "completed"):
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
                elif res.exit_code == 0 and work.mode == "execute":
                    settled_natural_status = settle_natural_exit_tx(
                        rt,
                        tx,
                        company=company,
                        work=work,
                        agent=agent,
                        run_id=run_id,
                        trace_id=trace_id,
                        summary=res.summary or "",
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
        memory_gc_interval_seconds: float = 60.0,
    ) -> None:
        """Bind scheduler loop to `CompanyRuntime`."""
        self._rt = rt
        self._poll_interval = poll_interval_seconds
        self._gc_interval = dt.timedelta(seconds=memory_gc_interval_seconds)
        self._last_gc_at: dt.datetime | None = None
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
            or (now_dt - self._last_sandbox_sweep_at) >= self._gc_interval
        ):
            self._last_sandbox_sweep_at = now_dt
            await sweep_terminal_sandboxes(self._rt)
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
