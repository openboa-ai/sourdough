"""Sovereign Node lifecycle: `init`, `policy`, `agents`, `0ms` Pause, `start == recover`."""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING, Final

from sourdough.company.outbound import mark_write_unknown_and_probe
from sourdough.company.proposals import settle_pending_fulfillments
from sourdough.company.runtime import (
    CompanyRuntime,
    get_company_required,
    parse_policy_json,
    row_to_agent,
    row_to_audit,
    row_to_company,
    sweep_terminal_sandboxes,
    write_audit,
)
from sourdough.company.verification_gate import converge_merging_changesets
from sourdough.company.work import wake_dependent_works_tx
from sourdough.company.workspaces import parse_standing_checks_json
from sourdough.domain.errors import ConflictError, InvariantError, NotFoundError, ValidationError
from sourdough.domain.ids import new_id
from sourdough.domain.policy import normalize_scoped_glob, validate_harness_slug, validate_slug
from sourdough.domain.types import (
    AgentRecord,
    AgentStatus,
    AuditEntryRecord,
    CompanyPolicy,
    CompanyRecord,
)
from sourdough.platform.git_cli import init_bare_company_repo
from sourdough.platform.harnesses.runner import scrub_harness_home_ephemeral_files
from sourdough.platform.host_files import rmtree_nofollow_force

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.platform.db import WriteTransaction

DEFAULT_LEARNING_SKILL: Final[str] = (
    "---\n"
    "name: learning\n"
    "description: Capture Agent Memory lessons and propose Company Memory promotions.\n"
    "---\n\n"
    "# Learning Meta-Skill\n"
    "Record private scratch notes under `company:memory/agents/<your-slug>/`. "
    "Propose verified institutional rules to `company:memory/company/` with evidence.\n"
)
DEFAULT_VERIFICATION_SKILL: Final[str] = (
    "---\n"
    "name: verification\n"
    "description: Verify reality with clean-room observations before certifying completion.\n"
    "---\n\n"
    "# Verification Meta-Skill\n"
    "1. **Verify primary reality first:** Before any mutation or external write, inspect all "
    "authoritative primary records—workspace files, ledger state, and connected read-only "
    "sources—rather than acting on partial summaries or assumptions.\n"
    "2. **Strict change minimality:** Mutate only records, fields, files, or external state "
    "directly warranted by verified requirements. Before every irreversible submission or external "
    "write, read back and diff live changes and revert any out-of-scope or speculative edits.\n"
    "3. **Respect human attention:** Exhaust local documentation and accessible read-only sources "
    "before escalating or messaging externally; keep each external request specific, "
    "non-overlapping, and never duplicate an already-resolved inquiry.\n"
    "4. **Reality-grounded self-check:** Never certify completion without directly observed "
    "command, test, or ledger evidence covering edge cases, boundary inputs, and negative paths.\n"
)


async def init_company(
    rt: CompanyRuntime,
    *,
    name: str,
    charter_md: str = "# Company Charter\n",
    checks_json: str | None = None,
    policy: CompanyPolicy | None = None,
) -> CompanyRecord:
    """Initialize singleton Sovereign Node (`409` once initialized), seeding `company.git`."""
    if not name.strip():
        raise ValidationError("invalid_company_name", "Company name cannot be blank.")
    checks_str = checks_json if checks_json is not None else json.dumps({"checks": []}, indent=2)
    parse_standing_checks_json(checks_str)

    if rt.db.fetchone("SELECT 1 FROM company WHERE singleton_slot = 1") is not None:
        raise ConflictError("company_already_initialized", "Company is already initialized.")

    company_git = rt.company_dir / "company.git"
    initial_files = {
        "COMPANY.md": charter_md,
        ".sourdough/checks.json": checks_str,
        "memory/company/founder-decisions.md": "# Founder Taste Anchors & Sovereign Decisions\n\n",
        "skills/learning/SKILL.md": DEFAULT_LEARNING_SKILL,
        "skills/verification/SKILL.md": DEFAULT_VERIFICATION_SKILL,
    }
    await init_bare_company_repo(company_git, initial_files=initial_files, default_branch="main")

    cid = new_id("company")
    wid = new_id("workspace")
    now = rt.now_iso()
    eff_policy = policy if policy is not None else CompanyPolicy()

    with rt.db.write_tx() as tx:
        tx.execute(
            """
            INSERT INTO company (
              company_id, singleton_slot, name, status, pause_reason,
              policy_json, created_at, updated_at
            )
            VALUES (?, 1, ?, 'active', NULL, ?, ?, ?)
            """,
            (cid, name.strip(), json.dumps(eff_policy.to_dict(), sort_keys=True), now, now),
        )
        tx.execute(
            """
            INSERT INTO workspaces
              (workspace_id, slug, kind, root_path, default_branch, check_policy_json,
               enabled, created_at, updated_at)
            VALUES (?, 'company', 'company', ?, 'main', '{}', 1, ?, ?)
            """,
            (wid, str(company_git), now, now),
        )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="company.initialized",
            resource_type="company",
            resource_id=cid,
            detail={"name": name.strip(), "workspace_id": wid},
        )
        row = tx.fetchone("SELECT * FROM company WHERE singleton_slot = 1")
    if row is None:
        raise InvariantError("company_missing", "Initialized company disappeared.")
    rec = row_to_company(dict(row))
    rt.events.publish("company.initialized", now, {"company_id": cid, "name": rec.name})
    return rec


def get_company(rt: CompanyRuntime) -> CompanyRecord:
    """Fetch singleton `CompanyRecord`."""
    return get_company_required(rt)


def update_company_policy(rt: CompanyRuntime, policy_patch: Mapping[str, object]) -> CompanyRecord:
    """Merge validated policy fields into `company.policy_json`."""
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        company = get_company_required(rt, tx=tx)
        merged = company.policy.to_dict()
        merged.update(dict(policy_patch))
        parsed = parse_policy_json(json.dumps(merged))
        if parsed.max_concurrent_runs < 1 or parsed.p1_reserved_slots < 0:
            raise ValidationError("invalid_policy", "Concurrency limits must be non-negative.")
        if parsed.p1_reserved_slots > parsed.max_concurrent_runs:
            raise ValidationError(
                "invalid_policy", "p1_reserved_slots cannot exceed max_concurrent_runs."
            )
        tx.execute(
            "UPDATE company SET policy_json = ?, updated_at = ? WHERE singleton_slot = 1",
            (json.dumps(parsed.to_dict(), sort_keys=True), now),
        )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="company.policy_updated",
            resource_type="company",
            resource_id=company.company_id,
            detail={"updated_keys": sorted(policy_patch.keys())},
        )
        row = tx.fetchone("SELECT * FROM company WHERE singleton_slot = 1")
    if row is None:
        raise InvariantError("company_missing", "Company disappeared.")
    return row_to_company(dict(row))


def create_agent(
    rt: CompanyRuntime,
    *,
    slug: str,
    name: str,
    mandate: str,
    harness: str,
    model: str,
    harness_options: Mapping[str, object] | None = None,
    writable_paths: Sequence[str] = (),
    allowed_connectors: Sequence[str] | None = None,
    daily_budget_micros: int = 10_000_000,
    max_concurrent_runs: int = 2,
) -> AgentRecord:
    """Register a persistent living `Agent` with open `harness` validation."""
    clean_slug = validate_slug(slug, label="agent_slug")
    clean_harness = validate_harness_slug(harness)
    if not name.strip() or not model.strip():
        raise ValidationError("invalid_agent", "Agent name and model cannot be blank.")
    if daily_budget_micros < 0 or max_concurrent_runs < 1:
        raise ValidationError(
            "invalid_agent_bounds", "Budget >= 0 and max_concurrent_runs >= 1 required."
        )
    norm_writable = [
        f"{ws_s}:{g_s}" for ws_s, g_s in (normalize_scoped_glob(p) for p in writable_paths)
    ]
    aid = new_id("agent")
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        get_company_required(rt, tx=tx)
        tx.execute(
            """
            INSERT INTO agents (
              agent_id, slug, name, mandate, harness, harness_options_json, model,
              writable_paths_json, allowed_connectors_json, daily_budget_micros,
              max_concurrent_runs, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                aid,
                clean_slug,
                name.strip(),
                mandate.strip() or f"Execute assigned work for {name.strip()}",
                clean_harness,
                json.dumps(dict(harness_options or {}), sort_keys=True),
                model.strip(),
                json.dumps(norm_writable),
                json.dumps(list(allowed_connectors)) if allowed_connectors is not None else None,
                daily_budget_micros,
                max_concurrent_runs,
                now,
                now,
            ),
        )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="agent.created",
            resource_type="agent",
            resource_id=aid,
            detail={"slug": clean_slug, "harness": clean_harness, "model": model.strip()},
        )
        row = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (aid,))
    if row is None:
        raise InvariantError("agent_missing", "Created agent missing.")
    rec = row_to_agent(dict(row))
    rt.events.publish("agent.created", now, {"agent_id": aid, "slug": clean_slug})
    return rec


_RETIRE_CANCEL_BATCH_LIMIT: Final[int] = 200


def _cancel_retired_agent_work_batch_tx(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    agent_id: str | None,
    now: str,
    batch_limit: int = _RETIRE_CANCEL_BATCH_LIMIT,
) -> tuple[str, ...]:
    agent_clause = "AND w.agent_id = ?" if agent_id is not None else ""
    params: tuple[str | int, ...] = (
        (agent_id, batch_limit) if agent_id is not None else (batch_limit,)
    )
    owned_rows = tx.fetchall(
        f"""
        SELECT w.work_id
        FROM work w
        JOIN agents a ON a.agent_id = w.agent_id
        WHERE a.status = 'retired'
          AND w.status IN ('queued', 'waiting')
          {agent_clause}
          AND NOT EXISTS (
              SELECT 1 FROM external_actions ea
              WHERE ea.work_id = w.work_id AND ea.status = 'unknown'
          )
        ORDER BY w.created_at ASC, w.work_id ASC
        LIMIT ?
        """,
        params,
    )
    batch_ids = tuple(str(r["work_id"]) for r in owned_rows)
    if not batch_ids:
        return ()
    placeholders = ",".join("?" for _ in batch_ids)
    cur = tx.execute(
        f"""
        UPDATE work
        SET status = 'cancelled', lease_until = NULL, wait_connector_id = NULL,
            wait_correlation_key = NULL, wait_since_at = NULL,
            completed_at = ?, updated_at = ?
        WHERE work_id IN ({placeholders})
          AND status IN ('queued', 'waiting')
          AND EXISTS (
              SELECT 1 FROM agents a
              WHERE a.agent_id = work.agent_id AND a.status = 'retired'
          )
          AND NOT EXISTS (
              SELECT 1 FROM external_actions ea
              WHERE ea.work_id = work.work_id AND ea.status = 'unknown'
          )
        RETURNING work_id
        """,
        (now, now, *batch_ids),
    )
    cancelled_ids = tuple(str(r["work_id"]) for r in cur.fetchall())
    if not cancelled_ids:
        return ()
    wake_dependent_works_tx(
        rt,
        tx,
        finished_work_ids=cancelled_ids,
        terminal_status="cancelled",
    )
    return cancelled_ids


def _drain_retired_agent_work(rt: CompanyRuntime, *, agent_id: str | None = None) -> int:
    """Cancel remaining `queued`/`waiting` work of retired agent(s) in bounded short txs."""
    total = 0
    while True:
        batch_now = rt.now_iso()
        with rt.db.write_tx() as tx:
            batch = _cancel_retired_agent_work_batch_tx(
                rt, tx, agent_id=agent_id, now=batch_now, batch_limit=_RETIRE_CANCEL_BATCH_LIMIT
            )
        total += len(batch)
        if len(batch) < _RETIRE_CANCEL_BATCH_LIMIT:
            break
    if total:
        rt.signal_wakeup()
    return total


def update_agent(
    rt: CompanyRuntime,
    agent_id: str,
    *,
    status: AgentStatus | None = None,
    mandate: str | None = None,
    daily_budget_micros: int | None = None,
    max_concurrent_runs: int | None = None,
) -> AgentRecord:
    """Update agent config or retire an agent (disabling triggers and freezing memory)."""
    now = rt.now_iso()
    first_batch: tuple[str, ...] = ()
    with rt.db.write_tx() as tx:
        row = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (agent_id,))
        if row is None:
            raise NotFoundError("agent_not_found", f"Agent {agent_id!r} not found.")
        cur = row_to_agent(dict(row))
        new_status = cur.status if status is None else status
        new_mandate = cur.mandate if mandate is None else mandate
        new_budget = cur.daily_budget_micros if daily_budget_micros is None else daily_budget_micros
        new_conc = cur.max_concurrent_runs if max_concurrent_runs is None else max_concurrent_runs
        tx.execute(
            """
            UPDATE agents
            SET status = ?, mandate = ?, daily_budget_micros = ?,
                max_concurrent_runs = ?, updated_at = ?
            WHERE agent_id = ?
            """,
            (new_status, new_mandate, new_budget, new_conc, now, agent_id),
        )
        if new_mandate != cur.mandate:
            tx.execute(
                """
                UPDATE work
                SET harness_session_id = NULL, harness_session_harness = NULL,
                    harness_session_agent_id = NULL, updated_at = ?
                WHERE agent_id = ? AND status NOT IN ('done', 'no_op', 'failed', 'cancelled')
                  AND harness_session_id IS NOT NULL
                """,
                (now, agent_id),
            )
        if new_status == "retired":
            tx.execute(
                "UPDATE triggers SET enabled = 0, updated_at = ? WHERE agent_id = ?",
                (now, agent_id),
            )
            first_batch = _cancel_retired_agent_work_batch_tx(
                rt, tx, agent_id=agent_id, now=now, batch_limit=_RETIRE_CANCEL_BATCH_LIMIT
            )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="agent.retired" if new_status == "retired" else "agent.updated",
            resource_type="agent",
            resource_id=agent_id,
            detail={"status": new_status},
        )
        updated = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (agent_id,))
    if new_status == "retired" and len(first_batch) == _RETIRE_CANCEL_BATCH_LIMIT:
        _drain_retired_agent_work(rt, agent_id=agent_id)
    if first_batch:
        rt.signal_wakeup()
    if updated is None:
        raise NotFoundError("agent_not_found", f"Agent {agent_id!r} missing.")
    return row_to_agent(dict(updated))


def list_agents(rt: CompanyRuntime) -> tuple[AgentRecord, ...]:
    """List all agents ordered by slug."""
    rows = rt.db.fetchall("SELECT * FROM agents ORDER BY slug LIMIT 200")
    return tuple(row_to_agent(dict(r)) for r in rows)


def list_audit_entries(rt: CompanyRuntime, *, limit: int = 100) -> tuple[AuditEntryRecord, ...]:
    """List recent scrubbed append-only audit log entries."""
    rows = rt.db.fetchall(
        "SELECT * FROM audit_log ORDER BY occurred_at DESC LIMIT ?", (max(1, min(limit, 500)),)
    )
    return tuple(row_to_audit(dict(r)) for r in rows)


async def pause_company(rt: CompanyRuntime, *, reason: str = "Founder pause") -> CompanyRecord:
    """Serialized `0ms` Pause: immediate revoke/kill -> lock -> DB paused -> re-revoke."""
    now = rt.now_iso()
    clean_reason = rt.scrubber.scrub_text(reason.strip() or "Paused by founder")
    # 0ms revocation & immediate kill BEFORE waiting for any in-flight Git operation
    rt.mcp_tokens.revoke_all()
    rt.llm_proxy.revoke_all()
    await rt.worker.kill_all()

    async with rt.workspace_git_lock:
        with rt.db.write_tx() as tx:
            company = get_company_required(rt, tx=tx)
            tx.execute(
                """
                UPDATE company
                SET status = 'paused', pause_reason = ?, updated_at = ?
                WHERE singleton_slot = 1
                """,
                (clean_reason, now),
            )
            tx.execute(
                """
                UPDATE runs
                SET status = 'interrupted', finished_at = ?,
                    cost_basis = CASE
                        WHEN cost_micros IS NULL THEN 'unknown_killed'
                        ELSE cost_basis
                    END
                WHERE status = 'running'
                """,
                (now,),
            )
            tx.execute(
                """
                UPDATE work
                SET status = 'queued', lease_until = NULL, updated_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            tx.execute(
                """
                UPDATE external_actions SET status = 'failed', updated_at = ?
                WHERE status = 'executing' AND action_risk = 'read'
                """,
                (now,),
            )
            tx.execute(
                """
                UPDATE external_actions SET status = 'unknown', updated_at = ?
                WHERE status = 'executing' AND action_risk != 'read'
                """,
                (now,),
            )
            write_audit(
                rt,
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="company.paused",
                resource_type="company",
                resource_id=company.company_id,
                detail={"reason": clean_reason},
            )
            row = tx.fetchone("SELECT * FROM company WHERE singleton_slot = 1")

        # Re-revoke & kill inside lock to catch any run launched in the pre-lock window
        rt.mcp_tokens.revoke_all()
        rt.llm_proxy.revoke_all()
        await rt.worker.kill_all()

    if row is None:
        raise InvariantError("company_missing", "Company disappeared.")
    paused = row_to_company(dict(row))
    rt.events.publish("company.paused", now, {"reason": clean_reason})
    return paused


async def resume_company(rt: CompanyRuntime) -> CompanyRecord:
    """Resume a paused company, run Query-First probes on unknown writes, and wake scheduler."""
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        company = get_company_required(rt, tx=tx)
        tx.execute(
            """
            UPDATE company
            SET status = 'active', pause_reason = NULL, updated_at = ?
            WHERE singleton_slot = 1
            """,
            (now,),
        )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="company.resumed",
            resource_type="company",
            resource_id=company.company_id,
        )
        row = tx.fetchone("SELECT * FROM company WHERE singleton_slot = 1")
    if row is None:
        raise InvariantError("company_missing", "Company disappeared.")

    # Probe any unprobed `unknown` external writes before resuming work
    unknown_rows = rt.db.fetchall(
        """
        SELECT external_action_id FROM external_actions
        WHERE status = 'unknown' AND reconcile_probe_status = 'none'
        """
    )
    for ur in unknown_rows:
        await mark_write_unknown_and_probe(rt, str(ur["external_action_id"]))

    _drain_retired_agent_work(rt)

    resumed = row_to_company(dict(row))
    rt.events.publish("company.resumed", now, {"company_id": resumed.company_id})
    rt.signal_wakeup()
    return resumed


def _scrub_all_persistent_harness_homes(rt: CompanyRuntime) -> None:
    if not rt.sandboxes_dir.is_dir() or rt.sandboxes_dir.is_symlink():
        return
    for child in list(rt.sandboxes_dir.iterdir()):
        if child.is_dir() and not child.is_symlink():
            harness_home = child / "harness-home"
            if harness_home.is_dir() and not harness_home.is_symlink():
                scrub_harness_home_ephemeral_files(harness_home)


async def start_recover(rt: CompanyRuntime) -> dict[str, int]:
    """Unified crash convergence (`start == recover`) executed unconditionally on every startup."""
    reaped_sandboxes = await rt.sandbox.reap_orphans()
    for ephemeral_dir in (rt.clones_dir, rt.staging_dir, rt.checks_dir):
        if ephemeral_dir.is_dir():
            for child in list(ephemeral_dir.iterdir()):
                rmtree_nofollow_force(child)
    _scrub_all_persistent_harness_homes(rt)

    # Re-hydrate active secrets into scrubber
    for secret_row in rt.db.fetchall("SELECT * FROM secrets WHERE status = 'active'"):
        sec_id = str(secret_row["secret_id"])
        ver = int(secret_row["version"])
        with contextlib.suppress(NotFoundError):
            rt.scrubber.register_secret(sec_id, rt.secret_store.get(sec_id, version=ver))

    if rt.db.fetchone("SELECT 1 FROM company WHERE singleton_slot = 1") is None:
        return {"reaped_sandboxes": reaped_sandboxes}

    converged_changesets = await converge_merging_changesets(rt)

    now = rt.now_iso()
    unknown_writes: list[str] = []
    with rt.db.write_tx() as tx:
        cur_runs = tx.execute(
            """
            UPDATE runs
            SET status = 'interrupted', finished_at = ?,
                cost_basis = CASE
                    WHEN cost_micros IS NULL THEN 'unknown_killed'
                    ELSE cost_basis
                END
            WHERE status = 'running'
            """,
            (now,),
        )
        interrupted_runs = cur_runs.rowcount
        tx.execute(
            """
            UPDATE work SET status = 'queued', lease_until = NULL, updated_at = ?
            WHERE status = 'running'
            """,
            (now,),
        )
        tx.execute(
            """
            UPDATE external_actions SET status = 'failed', updated_at = ?
            WHERE status = 'executing' AND action_risk = 'read'
            """,
            (now,),
        )
        company_row = tx.fetchone("SELECT status FROM company WHERE singleton_slot = 1")
        company_active = company_row is not None and str(company_row["status"]) == "active"
        if company_active:
            w_rows = tx.fetchall(
                """
                SELECT external_action_id FROM external_actions
                WHERE (status = 'executing' AND action_risk != 'read')
                   OR (status = 'unknown' AND reconcile_probe_status = 'none')
                """
            )
            unknown_writes = [str(r["external_action_id"]) for r in w_rows]
        else:
            tx.execute(
                """
                UPDATE external_actions SET status = 'unknown', updated_at = ?
                WHERE status = 'executing' AND action_risk != 'read'
                """,
                (now,),
            )

    for aid in unknown_writes:
        await mark_write_unknown_and_probe(rt, aid)

    settled_proposals = await settle_pending_fulfillments(rt)
    retired_work_cancelled = _drain_retired_agent_work(rt)
    swept_sandboxes = await sweep_terminal_sandboxes(rt)

    return {
        "reaped_sandboxes": reaped_sandboxes + swept_sandboxes,
        "converged_changesets": converged_changesets,
        "settled_proposals": settled_proposals,
        "interrupted_runs": interrupted_runs,
        "recovered_unknown_writes": len(unknown_writes),
        "retired_work_cancelled": retired_work_cancelled,
    }
