"""Unified 3-Tier `Verification Gate`, multi-`Changeset` CAS landing, clean-room audit, `[Undo]`."""

from __future__ import annotations

import json
import pathlib
import shutil
import tempfile
from typing import TYPE_CHECKING

from sourdough.company.memory import validate_memory_and_skill_changes
from sourdough.company.runtime import (
    ActiveRunContext,
    CompanyRuntime,
    assert_company_active,
    row_to_agent,
    row_to_changeset,
    row_to_work,
    write_audit,
)
from sourdough.company.work import (
    _ancestor_work_ids,
    _check_owned_paths_disjoint,
    append_work_update_tx,
    create_work,
    record_finding,
    wake_dependent_works_tx,
)
from sourdough.company.workspaces import (
    get_workspace_by_id,
    get_workspace_by_slug,
    load_standing_checks,
)
from sourdough.domain.errors import (
    ConflictError,
    ForbiddenError,
    InvariantError,
    NotFoundError,
    PausedError,
    ValidationError,
)
from sourdough.domain.ids import new_id
from sourdough.domain.policy import (
    canonical_json_sha256,
    check_writable_paths,
    classify_changeset_tier,
    paths_overlap,
)
from sourdough.platform.git_cli import (
    find_commit_by_trailer,
    merge_changeset_cas,
    prepare_merged_check_tree,
    resolve_ref_sha,
    revert_changeset_cas,
    stage_mirror_commit,
    sync_clone_non_overlapping_files,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.domain.types import (
        AgentRecord,
        ChangesetRecord,
        CompanyPolicy,
        CompanyRecord,
        FindingOutcome,
        FindingRecord,
        SubmitAction,
        WorkRecord,
        WorkspaceRecord,
    )
    from sourdough.platform.db import WriteTransaction


def _read_dir_files_bytes(root: pathlib.Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for item in root.rglob("*"):
        if ".git" in item.parts or not item.is_file():
            continue
        rel = item.relative_to(root).as_posix()
        out[rel] = item.read_bytes()
    return out


async def run_standing_checks_on_commit(
    rt: CompanyRuntime,
    workspace: WorkspaceRecord,
    *,
    commit_sha: str,
    target_branch_sha: str | None = None,
) -> tuple[bool, list[dict[str, object]]]:
    """Run trusted `main` `.sourdough/checks.json` air-gapped on merged candidate tree."""
    repo_path = pathlib.Path(workspace.root_path)
    pinned_head = (
        target_branch_sha
        if target_branch_sha is not None
        else await resolve_ref_sha(repo_path, f"refs/heads/{workspace.default_branch}")
    )
    # Always load standing checks from pinned trusted default branch (never untrusted candidate!)
    checks = await load_standing_checks(workspace, ref=pinned_head)
    if not checks:
        return True, []
    rt.checks_dir.mkdir(parents=True, exist_ok=True)
    check_dir = pathlib.Path(tempfile.mkdtemp(prefix="sd-chk-", dir=str(rt.checks_dir)))
    receipts: list[dict[str, object]] = []
    all_passed = True
    try:
        await prepare_merged_check_tree(
            repo_path,
            check_dir,
            branch_head_sha=pinned_head,
            checked_sha=commit_sha,
        )
        for chk in checks:
            res = await rt.sandbox.run_airgapped_command(
                work_dir=check_dir,
                command=chk.command,
                timeout_seconds=chk.timeout_seconds,
            )
            passed = res.exit_code == 0 and not res.timed_out
            receipts.append(
                {
                    "name": chk.name,
                    "exit_code": res.exit_code,
                    "timed_out": res.timed_out,
                    "duration_ms": res.duration_ms,
                    "stdout": rt.scrubber.scrub_text(res.stdout[:2000]),
                    "stderr": rt.scrubber.scrub_text(res.stderr[:2000]),
                }
            )
            if not passed:
                all_passed = False
                break
        return all_passed, receipts
    finally:
        shutil.rmtree(check_dir, ignore_errors=True)


def _land_phase_a_prepare(
    rt: CompanyRuntime,
    *,
    changeset_id: str,
    merge_id: str,
    expected_update_seq: int | None,
) -> tuple[ChangesetRecord, WorkRecord | None, WorkspaceRecord | None]:
    with rt.db.write_tx() as tx:
        assert_company_active(rt, tx=tx)
        c_row = tx.fetchone("SELECT * FROM changesets WHERE changeset_id = ?", (changeset_id,))
        if c_row is None:
            raise NotFoundError("changeset_not_found", f"Changeset {changeset_id!r} not found.")
        chg = row_to_changeset(dict(c_row))
        if chg.status == "merged":
            return chg, None, None
        if chg.status in {"rejected", "reverted"}:
            raise ConflictError(
                "changeset_terminal",
                f"Cannot land {chg.status} changeset {changeset_id!r}.",
            )
        w_row = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (chg.work_id,))
        if w_row is None:
            raise NotFoundError("work_not_found", f"Work {chg.work_id!r} missing.")
        work = row_to_work(dict(w_row))
        reject_err: tuple[str, str] | None = None
        if work.status in {"done", "no_op", "failed", "cancelled"}:
            reject_err = (
                "work_terminal",
                f"Cannot land changeset for terminal work {work.work_id} ({work.status}).",
            )
        elif expected_update_seq is not None and expected_update_seq != work.latest_update_seq:
            reject_err = (
                "stale_context",
                f"expected_update_seq={expected_update_seq} != latest={work.latest_update_seq}.",
            )
        if reject_err is not None:
            tx.execute(
                """
                UPDATE changesets
                SET status = 'rejected', pending_merge_id = NULL, updated_at = ?
                WHERE changeset_id = ?
                """,
                (rt.now_iso(), changeset_id),
            )
            ws: WorkspaceRecord | None = None
        else:
            ws = get_workspace_by_id(rt, chg.workspace_id, tx=tx)
            tx.execute(
                """
                UPDATE changesets
                SET status = 'merging', pending_merge_id = ?, updated_at = ?
                WHERE changeset_id = ?
                """,
                (merge_id, rt.now_iso(), changeset_id),
            )
    if reject_err is not None:
        raise ConflictError(reject_err[0], reject_err[1])
    return chg, work, ws


async def land_changeset_three_step(
    rt: CompanyRuntime,
    *,
    changeset_id: str,
    expected_update_seq: int | None = None,
    expected_branch_sha: str | None = None,
    audited_by: str | None = None,
    close_work_done: bool = False,
) -> ChangesetRecord:
    """3-step CAS `Changeset` landing (Phase A DB -> Phase B Git -> Phase C DB)."""
    merge_id = f"mrg_{new_id('changeset')[4:]}"
    async with rt.workspace_git_lock:
        chg, work, ws = _land_phase_a_prepare(
            rt,
            changeset_id=changeset_id,
            merge_id=merge_id,
            expected_update_seq=expected_update_seq,
        )
        if work is None or ws is None:
            return chg

        # Phase B: Git merge --no-ff with authoritative trailers + CAS force-with-lease
        repo_path = pathlib.Path(ws.root_path)
        branch_sha = await resolve_ref_sha(repo_path, f"refs/heads/{ws.default_branch}")
        if expected_branch_sha is not None and branch_sha != expected_branch_sha:
            with rt.db.write_tx() as tx:
                tx.execute(
                    """
                    UPDATE changesets
                    SET status = 'rejected', pending_merge_id = NULL, updated_at = ?
                    WHERE changeset_id = ?
                    """,
                    (rt.now_iso(), changeset_id),
                )
            raise ConflictError(
                "stale_base_main_sha",
                f"Branch head {branch_sha} advanced past approved base {expected_branch_sha}.",
            )
        trailers = {
            "Sourdough-Changeset-Id": chg.changeset_id,
            "Sourdough-Merge-Id": merge_id,
            "Sourdough-Work-Id": chg.work_id,
            "Sourdough-Agent-Id": chg.agent_id,
            "Sourdough-Run-Id": chg.run_id,
            "Sourdough-Audited-By": audited_by or "tier0_deterministic",
        }
        try:
            merge_sha = await merge_changeset_cas(
                repo_path,
                rt.staging_dir,
                branch=ws.default_branch,
                checked_sha=chg.checked_sha,
                expected_branch_sha=branch_sha,
                commit_subject=f"Land changeset {chg.changeset_id} ({work.title[:60]})",
                trailers=trailers,
            )
        except ConflictError:
            with rt.db.write_tx() as tx:
                tx.execute(
                    """
                    UPDATE changesets
                    SET status = 'rejected', pending_merge_id = NULL, updated_at = ?
                    WHERE changeset_id = ?
                    """,
                    (rt.now_iso(), changeset_id),
                )
            raise

        # Phase C: Commit merged SHA, dismiss stale audit findings, optionally close Work done
        now_c = rt.now_iso()
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                UPDATE changesets
                SET status = 'merged', merge_sha = ?, pending_merge_id = NULL, updated_at = ?
                WHERE changeset_id = ?
                """,
                (merge_sha, now_c, changeset_id),
            )
            tx.execute(
                """
                UPDATE findings SET status = 'dismissed', updated_at = ?
                WHERE work_id = ? AND outcome = 'changes_requested' AND status = 'open'
                """,
                (now_c, chg.work_id),
            )
            if close_work_done:
                cur_done = tx.execute(
                    """
                    UPDATE work
                    SET status = 'done', lease_until = NULL, wip_ref = NULL,
                        company_wip_ref = NULL, completed_at = ?, updated_at = ?
                    WHERE work_id = ? AND status NOT IN ('done', 'no_op', 'failed', 'cancelled')
                    """,
                    (now_c, now_c, chg.work_id),
                )
                if cur_done.rowcount > 0:
                    wake_dependent_works_tx(
                        rt, tx, finished_work_ids=(chg.work_id,), terminal_status="done"
                    )
            elif chg.workspace_id == work.workspace_id:
                tx.execute(
                    "UPDATE work SET wip_ref = NULL, updated_at = ? WHERE work_id = ?",
                    (now_c, chg.work_id),
                )
            else:
                tx.execute(
                    "UPDATE work SET company_wip_ref = NULL, updated_at = ? WHERE work_id = ?",
                    (now_c, chg.work_id),
                )
            write_audit(
                rt,
                tx,
                actor_type="system",
                actor_id="verification_gate",
                event_type="changeset.merged",
                resource_type="changeset",
                resource_id=changeset_id,
                detail={"merge_sha": merge_sha, "work_id": chg.work_id, "audited_by": audited_by},
            )
            final_row = tx.fetchone(
                "SELECT * FROM changesets WHERE changeset_id = ?", (changeset_id,)
            )
    if final_row is None:
        raise InvariantError(
            "changeset_missing", f"Changeset {changeset_id!r} missing after merge."
        )
    landed = row_to_changeset(dict(final_row))
    rt.events.publish(
        "changeset.merged", now_c, {"changeset_id": changeset_id, "merge_sha": merge_sha}
    )
    return landed


def _assert_work_running_and_fresh_tx(
    tx: WriteTransaction, *, work_id: str, expected_update_seq: int
) -> None:
    cur_w = tx.fetchone("SELECT status, latest_update_seq FROM work WHERE work_id = ?", (work_id,))
    if cur_w is None or str(cur_w["status"]) != "running":
        raise ConflictError("work_not_running", f"Work {work_id!r} is no longer running.")
    latest_seq = int(cur_w["latest_update_seq"])
    if latest_seq != expected_update_seq:
        raise ConflictError(
            "stale_context",
            f"expected_update_seq={expected_update_seq} != latest={latest_seq}.",
            detail={"latest_update_seq": latest_seq},
        )


def _handle_noop_submit(
    rt: CompanyRuntime,
    *,
    ctx: ActiveRunContext,
    work: WorkRecord,
    agent: AgentRecord,
    expected_update_seq: int,
    changed_paths: tuple[str, ...],
    summary: str,
    now: str,
) -> dict[str, object]:
    if changed_paths:
        raise ValidationError(
            "noop_has_dirty_diff",
            "no_op requires zero workspace edits; revert edits or submit a Changeset.",
            detail={"changed_paths": list(changed_paths)},
        )
    with rt.db.write_tx() as tx:
        assert_company_active(rt, tx=tx)
        _assert_work_running_and_fresh_tx(
            tx, work_id=work.work_id, expected_update_seq=expected_update_seq
        )
        cur = tx.execute(
            """
            UPDATE work
            SET status = 'no_op', lease_until = NULL, wip_ref = NULL, company_wip_ref = NULL,
                completed_at = ?, updated_at = ?
            WHERE work_id = ? AND status = 'running' AND latest_update_seq = ?
            """,
            (now, now, work.work_id, expected_update_seq),
        )
        if cur.rowcount == 0:
            raise ConflictError("work_not_running", f"Work {work.work_id!r} is no longer running.")
        wake_dependent_works_tx(rt, tx, finished_work_ids=(work.work_id,), terminal_status="no_op")
        write_audit(
            rt,
            tx,
            actor_type="agent",
            actor_id=agent.agent_id,
            event_type="work.no_op",
            resource_type="work",
            resource_id=work.work_id,
            detail={"summary": rt.scrubber.scrub_text(summary)},
            trace_id=ctx.trace_id,
        )
    rt.mcp_tokens.revoke_run(ctx.run_id)
    rt.events.publish("work.no_op", now, {"work_id": work.work_id})
    return {"status": "no_op", "work_id": work.work_id}


def _handle_zero_diff_submit(
    rt: CompanyRuntime,
    *,
    ctx: ActiveRunContext,
    work: WorkRecord,
    agent: AgentRecord,
    expected_update_seq: int,
    action: SubmitAction,
    summary: str,
    now: str,
) -> dict[str, object]:
    if action == "checkpoint":
        raise ValidationError("empty_checkpoint", "checkpoint requires at least one file change.")
    with rt.db.write_tx() as tx:
        assert_company_active(rt, tx=tx)
        _assert_work_running_and_fresh_tx(
            tx, work_id=work.work_id, expected_update_seq=expected_update_seq
        )
        has_effect = (
            tx.fetchone(
                "SELECT 1 FROM changesets WHERE work_id = ? AND status = 'merged' LIMIT 1",
                (work.work_id,),
            )
            is not None
            or tx.fetchone(
                """
                SELECT 1 FROM external_actions
                WHERE work_id = ? AND status IN ('succeeded', 'reconciled') LIMIT 1
                """,
                (work.work_id,),
            )
            is not None
            or tx.fetchone("SELECT 1 FROM findings WHERE work_id = ? LIMIT 1", (work.work_id,))
            is not None
        )
        if not has_effect:
            raise ValidationError(
                "no_observable_effect",
                "Zero-diff complete requires a merged Changeset, succeeded Action, "
                "or Finding; use action='no_op' if nothing to do.",
            )
        cur = tx.execute(
            """
            UPDATE work
            SET status = 'done', lease_until = NULL, wip_ref = NULL, company_wip_ref = NULL,
                completed_at = ?, updated_at = ?
            WHERE work_id = ? AND status = 'running' AND latest_update_seq = ?
            """,
            (now, now, work.work_id, expected_update_seq),
        )
        if cur.rowcount == 0:
            raise ConflictError("work_not_running", f"Work {work.work_id!r} is no longer running.")
        wake_dependent_works_tx(rt, tx, finished_work_ids=(work.work_id,), terminal_status="done")
        write_audit(
            rt,
            tx,
            actor_type="agent",
            actor_id=agent.agent_id,
            event_type="work.completed",
            resource_type="work",
            resource_id=work.work_id,
            detail={"ledger_only": True, "summary": rt.scrubber.scrub_text(summary)},
            trace_id=ctx.trace_id,
        )
    rt.mcp_tokens.revoke_run(ctx.run_id)
    rt.events.publish("work.completed", now, {"work_id": work.work_id})
    return {"status": "done", "work_id": work.work_id, "changeset_id": None}


def _validate_submission_files(
    rt: CompanyRuntime,
    *,
    stage_dir: pathlib.Path,
    agent: AgentRecord,
    work: WorkRecord,
    target_ws: WorkspaceRecord,
    changed_paths: tuple[str, ...],
    retired_slugs: frozenset[str],
    policy: CompanyPolicy,
) -> None:
    workspace_files = _read_dir_files_bytes(stage_dir)
    for rel in changed_paths:
        raw_b = workspace_files.get(rel, b"")
        if rt.scrubber.contains_secret(raw_b.decode("utf-8", errors="ignore")):
            raise ForbiddenError(
                "secret_leak_detected", f"Active secret detected in {rel!r}; rejected."
            )
    denied = check_writable_paths(agent.slug, target_ws.slug, changed_paths, agent.writable_paths)
    if denied:
        raise ForbiddenError(
            "path_not_writable",
            f"Agent {agent.slug!r} cannot modify paths: {list(denied)}.",
            detail={"denied_paths": list(denied)},
        )
    scoped_changed = tuple(f"{target_ws.slug}:{p}" for p in changed_paths)
    if work.owned_paths and not all(paths_overlap([sc], work.owned_paths) for sc in scoped_changed):
        raise ForbiddenError("outside_owned_paths", "Edited files fall outside work.owned_paths.")
    with rt.db.write_tx() as lease_tx:
        excluded = frozenset({work.work_id}) | _ancestor_work_ids(lease_tx, work.parent_work_id)
        _check_owned_paths_disjoint(
            lease_tx, candidate_paths=scoped_changed, exclude_work_ids=excluded
        )
    validate_memory_and_skill_changes(
        agent_slug=agent.slug,
        retired_agent_slugs=retired_slugs,
        workspace_slug=target_ws.slug,
        changed_paths=changed_paths,
        workspace_files=workspace_files,
        policy=policy,
    )


async def _persist_staged_changeset(
    rt: CompanyRuntime,
    *,
    ctx: ActiveRunContext,
    work: WorkRecord,
    agent: AgentRecord,
    expected_update_seq: int,
    target_ws: WorkspaceRecord,
    chg_id: str,
    base_sha: str,
    checked_sha: str,
    pinned_main_sha: str,
    changed_paths: tuple[str, ...],
    tier: str,
    action: SubmitAction,
    receipt_json: str,
    summary: str,
    peer_ids: tuple[str, ...],
    now: str,
) -> str:
    initial_chg_status = (
        "pending_audit"
        if tier == "tier1_audit"
        else ("pending_proposal" if tier == "tier2_proposal" else "merging")
    )
    head_sha = pinned_main_sha if tier == "tier2_proposal" else None
    with rt.db.write_tx() as tx:
        assert_company_active(rt, tx=tx)
        _assert_work_running_and_fresh_tx(
            tx, work_id=work.work_id, expected_update_seq=expected_update_seq
        )
        tx.execute(
            """
            INSERT INTO changesets (
              changeset_id, work_id, run_id, workspace_id, agent_id, base_sha, checked_sha,
              status, check_receipt_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chg_id,
                work.work_id,
                ctx.run_id,
                target_ws.workspace_id,
                agent.agent_id,
                base_sha,
                checked_sha,
                initial_chg_status,
                receipt_json,
                now,
                now,
            ),
        )
        if tier == "tier1_audit":
            tx.execute(
                """
                UPDATE work
                SET status = 'waiting', lease_until = NULL, updated_at = ?
                WHERE work_id = ? AND status = 'running'
                """,
                (now, work.work_id),
            )
            tx.execute(
                """
                UPDATE runs SET status = 'completed', finished_at = ?
                WHERE run_id = ? AND status = 'running'
                """,
                (now, ctx.run_id),
            )
            create_work(
                rt,
                title=f"Audit changeset {chg_id} ({work.title[:60]})",
                instructions=(
                    f"Clean-room audit of changeset `{chg_id}` (SHA `{checked_sha}`) on workspace "
                    f"`{target_ws.slug}`. Inspect files and call `sourdough_record_finding` with "
                    f"`audited_changeset_id='{chg_id}'`, `outcome='approved'|'changes_requested'`, "
                    "and verbatim `evidence.observations`."
                ),
                origin="agent",
                trust_level="system",
                mode="audit",
                agent_id=peer_ids[0],
                workspace_id=target_ws.workspace_id,
                partition_key=f"audit:{chg_id}",
                priority=1,
                parent_work_id=work.work_id,
                target_changeset_id=chg_id,
                actor_type="system",
                actor_id="verification_gate",
                tx=tx,
            )
        elif tier == "tier2_proposal":
            p_payload = {
                "changeset_id": chg_id,
                "workspace_slug": target_ws.slug,
                "checked_sha": checked_sha,
                "base_main_sha": head_sha,
                "changed_paths": list(changed_paths),
                "action": action,
            }
            pid = new_id("proposal")
            tx.execute(
                """
                INSERT INTO proposals (
                  proposal_id, work_id, run_id, agent_id, changeset_id, stop_kind, action_kind,
                  title, summary, base_main_sha, payload_sha256, payload_json, status,
                  fulfillment_status, created_at
                ) VALUES (
                  ?, ?, ?, ?, ?, 'authority_expansion', 'gated_changeset',
                  ?, ?, ?, ?, ?, 'pending', 'none', ?
                )
                """,
                (
                    pid,
                    work.work_id,
                    ctx.run_id,
                    agent.agent_id,
                    chg_id,
                    f"Approve gated changeset {chg_id}: {work.title[:60]}",
                    rt.scrubber.scrub_text(
                        summary or f"Protected paths: {', '.join(changed_paths)}"
                    ),
                    head_sha,
                    canonical_json_sha256(p_payload),
                    json.dumps(p_payload, sort_keys=True),
                    now,
                ),
            )
            tx.execute(
                """
                UPDATE work SET status = 'blocked', lease_until = NULL, updated_at = ?
                WHERE work_id = ? AND status = 'running'
                """,
                (now, work.work_id),
            )
            tx.execute(
                """
                UPDATE runs SET status = 'completed', finished_at = ?
                WHERE run_id = ? AND status = 'running'
                """,
                (now, ctx.run_id),
            )
    return initial_chg_status


def _resolve_mounted_target(
    ctx: ActiveRunContext, target_ws: WorkspaceRecord
) -> tuple[pathlib.Path, str]:
    if not target_ws.enabled:
        raise ForbiddenError("workspace_disabled", f"Workspace {target_ws.slug!r} is disabled.")
    if target_ws.workspace_id == ctx.workspace_id:
        return ctx.work_clone_dir, ctx.base_sha
    if target_ws.slug == "company" and ctx.company_clone_dir is not None:
        if not ctx.company_base_sha:
            raise InvariantError(
                "company_base_sha_missing",
                "ActiveRunContext missing clone-time company_base_sha.",
            )
        return ctx.company_clone_dir, ctx.company_base_sha
    raise ForbiddenError(
        "workspace_not_mounted",
        f"Workspace {target_ws.slug!r} is not mounted for this run.",
    )


def _load_submit_context(
    rt: CompanyRuntime,
    *,
    ctx: ActiveRunContext,
    expected_update_seq: int,
    workspace_slug: str | None,
) -> tuple[
    CompanyRecord,
    WorkRecord,
    AgentRecord,
    WorkspaceRecord,
    frozenset[str],
    tuple[str, ...],
]:
    with rt.db.write_tx() as tx:
        company = assert_company_active(rt, tx=tx)
        w_row = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (ctx.work_id,))
        a_row = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (ctx.agent_id,))
        r_row = tx.fetchone("SELECT submit_attempts FROM runs WHERE run_id = ?", (ctx.run_id,))
        if w_row is None or a_row is None or r_row is None:
            raise NotFoundError("run_context_missing", "Active run/work/agent missing.")
        work = row_to_work(dict(w_row))
        agent = row_to_agent(dict(a_row))
        if work.status != "running":
            raise ConflictError("work_not_running", f"Work is {work.status}, not running.")
        if int(r_row["submit_attempts"]) >= company.policy.max_submit_attempts_per_run:
            raise ForbiddenError("submit_attempts_exceeded", "Max submit attempts per run reached.")
        tx.execute(
            "UPDATE runs SET submit_attempts = submit_attempts + 1 WHERE run_id = ?", (ctx.run_id,)
        )
        if expected_update_seq != work.latest_update_seq:
            raise ConflictError(
                "stale_context",
                f"expected_update_seq={expected_update_seq} != latest={work.latest_update_seq}.",
                detail={"latest_update_seq": work.latest_update_seq},
            )
        target_ws = (
            get_workspace_by_slug(rt, workspace_slug, tx=tx)
            if workspace_slug
            else get_workspace_by_id(rt, ctx.workspace_id, tx=tx)
        )
        retired_slugs = frozenset(
            str(r["slug"]) for r in tx.fetchall("SELECT slug FROM agents WHERE status = 'retired'")
        )
        peer_ids = tuple(
            str(r["agent_id"])
            for r in tx.fetchall(
                "SELECT agent_id FROM agents WHERE status = 'active' AND agent_id != ? "
                "ORDER BY slug",
                (agent.agent_id,),
            )
        )
    return company, work, agent, target_ws, retired_slugs, peer_ids


async def submit_work(
    rt: CompanyRuntime,
    *,
    ctx: ActiveRunContext,
    action: SubmitAction,
    expected_update_seq: int,
    summary: str = "",
    workspace_slug: str | None = None,
) -> dict[str, object]:
    """Unified `sourdough_submit` (`complete | checkpoint | no_op`) clearing through 3-Tier Gate."""
    now = rt.now_iso()
    company, work, agent, target_ws, retired_slugs, peer_ids = _load_submit_context(
        rt,
        ctx=ctx,
        expected_update_seq=expected_update_seq,
        workspace_slug=workspace_slug,
    )

    live_ctx = rt.mcp_tokens.get_by_run(ctx.run_id) or ctx
    clone_dir, base_sha = _resolve_mounted_target(live_ctx, target_ws)
    repo_path = pathlib.Path(target_ws.root_path)
    chg_id = new_id("changeset")

    def _validate_before_commit(stage_dir: pathlib.Path, changed: tuple[str, ...]) -> None:
        if action == "no_op":
            raise ValidationError(
                "noop_has_dirty_diff",
                "no_op requires zero workspace edits; revert edits or submit a Changeset.",
                detail={"changed_paths": list(changed)},
            )
        _validate_submission_files(
            rt,
            stage_dir=stage_dir,
            agent=agent,
            work=work,
            target_ws=target_ws,
            changed_paths=changed,
            retired_slugs=retired_slugs,
            policy=company.policy,
        )

    checked_sha, changed_paths = await stage_mirror_commit(
        repo_path,
        clone_dir,
        rt.staging_dir,
        base_sha=base_sha,
        target_ref=f"refs/changesets/{chg_id}",
        commit_message=f"Stage {chg_id} for {work.work_id}: {summary[:120] or work.title[:120]}",
        author_name=agent.name,
        author_email=f"{agent.slug}@sourdough.local",
        validate_staged=_validate_before_commit,
    )

    if action == "no_op":
        return _handle_noop_submit(
            rt,
            ctx=ctx,
            work=work,
            agent=agent,
            expected_update_seq=expected_update_seq,
            changed_paths=changed_paths,
            summary=summary,
            now=now,
        )
    if not changed_paths:
        return _handle_zero_diff_submit(
            rt,
            ctx=ctx,
            work=work,
            agent=agent,
            expected_update_seq=expected_update_seq,
            action=action,
            summary=summary,
            now=now,
        )

    pinned_main_sha = await resolve_ref_sha(repo_path, f"refs/heads/{target_ws.default_branch}")
    checks_ok, receipts = await run_standing_checks_on_commit(
        rt,
        target_ws,
        commit_sha=checked_sha,
        target_branch_sha=pinned_main_sha,
    )
    if not checks_ok:
        raise ValidationError(
            "standing_checks_failed",
            "Standing checks failed on staged submission.",
            detail={"receipts": receipts},
        )
    tier = classify_changeset_tier(
        target_ws.slug,
        changed_paths,
        company.policy,
        has_distinct_peer=bool(peer_ids),
        audit_rounds=work.audit_rounds,
    )
    receipt_json = json.dumps(
        {
            "checks": receipts,
            "changed_paths": list(changed_paths),
            "submit_action": action,
            "expected_update_seq": expected_update_seq,
        },
        sort_keys=True,
    )
    initial_status = await _persist_staged_changeset(
        rt,
        ctx=live_ctx,
        work=work,
        agent=agent,
        expected_update_seq=expected_update_seq,
        target_ws=target_ws,
        chg_id=chg_id,
        base_sha=base_sha,
        checked_sha=checked_sha,
        pinned_main_sha=pinned_main_sha,
        changed_paths=changed_paths,
        tier=tier,
        action=action,
        receipt_json=receipt_json,
        summary=summary,
        peer_ids=peer_ids,
        now=now,
    )
    if tier == "tier0_auto":
        landed = await land_changeset_three_step(
            rt,
            changeset_id=chg_id,
            expected_update_seq=expected_update_seq,
            expected_branch_sha=pinned_main_sha,
            close_work_done=(action == "complete"),
        )
        if action == "complete":
            rt.mcp_tokens.revoke_run(ctx.run_id)
        elif landed.merge_sha is not None:
            await sync_clone_non_overlapping_files(
                repo_path,
                clone_dir,
                old_base_sha=checked_sha,
                new_base_sha=landed.merge_sha,
            )
            rt.mcp_tokens.update_base_sha(
                ctx.run_id, workspace_slug=target_ws.slug, new_base_sha=landed.merge_sha
            )
        return {
            "status": "merged",
            "work_status": "done" if action == "complete" else "running",
            "changeset_id": landed.changeset_id,
            "merge_sha": landed.merge_sha,
        }

    rt.schedule_run_termination(ctx.run_id)
    rt.signal_wakeup()
    return {"status": initial_status, "changeset_id": chg_id, "tier": tier}


def _extract_submit_action(receipt_json: str | None) -> str:
    if not receipt_json:
        return "complete"
    try:
        parsed = json.loads(receipt_json)
    except json.JSONDecodeError:
        return "complete"
    if isinstance(parsed, dict) and parsed.get("submit_action") == "checkpoint":
        return "checkpoint"
    return "complete"


def _extract_expected_update_seq(receipt_json: str | None) -> int | None:
    if not receipt_json:
        return None
    try:
        parsed = json.loads(receipt_json)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict):
        raw_seq = parsed.get("expected_update_seq")
        if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 0:
            return raw_seq
    return None


async def _verify_and_land_audit(
    rt: CompanyRuntime,
    *,
    ctx: ActiveRunContext,
    ws: WorkspaceRecord,
    chg: ChangesetRecord,
    audited_changeset_id: str,
    expected_seq: int | None,
    submit_action: str,
) -> ChangesetRecord:
    pinned_main_sha = await resolve_ref_sha(
        pathlib.Path(ws.root_path), f"refs/heads/{ws.default_branch}"
    )
    checks_ok, _ = await run_standing_checks_on_commit(
        rt, ws, commit_sha=chg.checked_sha, target_branch_sha=pinned_main_sha
    )
    if not checks_ok:
        raise ConflictError(
            "standing_checks_failed_on_current_main",
            f"Standing checks failed on combined tree {pinned_main_sha[:8]} + "
            f"{chg.checked_sha[:8]}.",
        )
    return await land_changeset_three_step(
        rt,
        changeset_id=audited_changeset_id,
        expected_update_seq=expected_seq,
        expected_branch_sha=pinned_main_sha,
        audited_by=ctx.agent_slug,
        close_work_done=(submit_action == "complete"),
    )


async def _land_approved_audit_changeset(
    rt: CompanyRuntime,
    *,
    ctx: ActiveRunContext,
    chg: ChangesetRecord,
    audited_changeset_id: str,
    submit_action: str,
) -> ChangesetRecord:
    ws = get_workspace_by_id(rt, chg.workspace_id)
    expected_seq = _extract_expected_update_seq(chg.check_receipt_json)
    try:
        landed = await _verify_and_land_audit(
            rt,
            ctx=ctx,
            ws=ws,
            chg=chg,
            audited_changeset_id=audited_changeset_id,
            expected_seq=expected_seq,
            submit_action=submit_action,
        )
    except PausedError:
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                UPDATE changesets SET status = 'rejected', updated_at = ?
                WHERE changeset_id = ? AND status = 'merging' AND pending_merge_id IS NULL
                """,
                (rt.now_iso(), audited_changeset_id),
            )
            append_work_update_tx(
                rt,
                tx,
                work_id=chg.work_id,
                actor_type="system",
                actor_id="verification_gate",
                kind="landing_paused",
                note=(
                    f"Audit approved {audited_changeset_id} but landing aborted because "
                    "company is paused; re-queued for resume."
                ),
                requeue_if_waiting_or_blocked=True,
            )
        raise
    except ConflictError as exc:
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                UPDATE changesets SET status = 'rejected', updated_at = ?
                WHERE changeset_id = ? AND status = 'merging' AND pending_merge_id IS NULL
                """,
                (rt.now_iso(), audited_changeset_id),
            )
            append_work_update_tx(
                rt,
                tx,
                work_id=chg.work_id,
                actor_type="system",
                actor_id="verification_gate",
                kind="merge_conflict",
                note=(
                    f"Audit approved {audited_changeset_id} but landing conflicted: {exc.message}"
                ),
                requeue_if_waiting_or_blocked=True,
            )
        rt.signal_wakeup()
        raise
    if submit_action == "checkpoint":
        with rt.db.write_tx() as tx:
            append_work_update_tx(
                rt,
                tx,
                work_id=chg.work_id,
                actor_type="system",
                actor_id="verification_gate",
                kind="checkpoint_merged",
                note=(f"Audited checkpoint {audited_changeset_id} merged; resume remaining work."),
                requeue_if_waiting_or_blocked=True,
            )
    return landed


def _assert_verbatim_observations(evidence: Mapping[str, object]) -> None:
    observations = evidence.get("observations")
    if (
        not isinstance(observations, list)
        or not observations
        or not all(isinstance(x, str) and x.strip() for x in observations)
    ):
        raise ValidationError(
            "missing_verbatim_observations",
            "Audit findings require non-empty verbatim evidence.observations list.",
        )


async def record_audit_verdict(
    rt: CompanyRuntime,
    *,
    ctx: ActiveRunContext,
    audited_changeset_id: str,
    outcome: FindingOutcome,
    title: str,
    summary: str,
    evidence: Mapping[str, object],
) -> tuple[FindingRecord, ChangesetRecord | None]:
    """Record clean-room `audit` verdict with verbatim observations and converge on `approved`."""
    _assert_verbatim_observations(evidence)
    with rt.db.write_tx() as tx:
        assert_company_active(rt, tx=tx)
        c_row = tx.fetchone(
            "SELECT * FROM changesets WHERE changeset_id = ?", (audited_changeset_id,)
        )
        if c_row is None:
            raise NotFoundError(
                "changeset_not_found", f"Changeset {audited_changeset_id!r} missing."
            )
        chg = row_to_changeset(dict(c_row))
        if chg.status != "pending_audit":
            raise ConflictError("changeset_not_pending_audit", f"Changeset is {chg.status}.")
        if chg.agent_id == ctx.agent_id:
            raise ForbiddenError("self_audit_forbidden", "Author agent cannot audit own changeset.")
        aw_row = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (ctx.work_id,))
        if aw_row is None:
            raise NotFoundError("work_not_found", f"Audit work {ctx.work_id!r} missing.")
        audit_work = row_to_work(dict(aw_row))
        if audit_work.mode != "audit" or audit_work.target_changeset_id != audited_changeset_id:
            raise ForbiddenError(
                "audit_target_mismatch",
                f"Audit work {ctx.work_id!r} is pinned to {audit_work.target_changeset_id!r}, "
                f"not {audited_changeset_id!r}.",
            )
        submit_action = _extract_submit_action(chg.check_receipt_json)
        now = rt.now_iso()
        cur_aw = tx.execute(
            """
            UPDATE work
            SET status = 'done', lease_until = NULL, completed_at = ?, updated_at = ?
            WHERE work_id = ? AND status = 'running'
            """,
            (now, now, ctx.work_id),
        )
        if cur_aw.rowcount == 0:
            raise ConflictError(
                "audit_work_not_running",
                f"Audit work {ctx.work_id!r} was already settled concurrently.",
            )
        next_cs_status = "rejected" if outcome == "changes_requested" else "merging"
        cur_cs = tx.execute(
            """
            UPDATE changesets
            SET status = ?, updated_at = ?
            WHERE changeset_id = ? AND status = 'pending_audit'
            """,
            (next_cs_status, now, audited_changeset_id),
        )
        if cur_cs.rowcount == 0:
            raise ConflictError(
                "changeset_not_pending_audit",
                f"Changeset {audited_changeset_id!r} was already settled concurrently.",
            )
        finding = record_finding(
            rt,
            title=title,
            summary=summary,
            severity="info" if outcome == "approved" else "warning",
            evidence=evidence,
            work_id=chg.work_id,
            run_id=ctx.run_id,
            agent_id=ctx.agent_id,
            audited_changeset_id=audited_changeset_id,
            outcome=outcome,
            tx=tx,
        )
        if outcome == "changes_requested":
            w_ws_row = tx.fetchone(
                "SELECT workspace_id FROM work WHERE work_id = ?", (chg.work_id,)
            )
            wip_col = (
                "wip_ref"
                if (w_ws_row is not None and str(w_ws_row["workspace_id"]) == chg.workspace_id)
                else "company_wip_ref"
            )
            tx.execute(
                f"""
                UPDATE work
                SET audit_rounds = audit_rounds + 1, {wip_col} = ?, updated_at = ?
                WHERE work_id = ?
                """,
                (f"refs/changesets/{chg.changeset_id}", now, chg.work_id),
            )
            append_work_update_tx(
                rt,
                tx,
                work_id=chg.work_id,
                actor_type="agent",
                actor_id=ctx.agent_id,
                kind="audit_changes_requested",
                note=f"Audit {finding.finding_id} requested changes: {summary}",
                requeue_if_waiting_or_blocked=True,
            )

    rt.mcp_tokens.revoke_run(ctx.run_id)
    if outcome == "approved":
        landed = await _land_approved_audit_changeset(
            rt,
            ctx=ctx,
            chg=chg,
            audited_changeset_id=audited_changeset_id,
            submit_action=submit_action,
        )
        rt.signal_wakeup()
        return finding, landed
    rt.signal_wakeup()
    return finding, None


async def undo_changeset(
    rt: CompanyRuntime,
    *,
    changeset_id: str,
    reason: str = "Founder 1-click undo",
) -> tuple[ChangesetRecord, bool]:
    """Idempotently revert a merged `Changeset` via `git revert -m 1` + CAS (`409` on conflict)."""
    async with rt.workspace_git_lock:
        c_row = rt.db.fetchone("SELECT * FROM changesets WHERE changeset_id = ?", (changeset_id,))
        if c_row is None:
            raise NotFoundError("changeset_not_found", f"Changeset {changeset_id!r} not found.")
        chg = row_to_changeset(dict(c_row))
        if chg.status == "reverted" and chg.reverted_sha is not None:
            return chg, True
        if chg.status != "merged" or chg.merge_sha is None:
            raise ConflictError("changeset_not_merged", f"Changeset is {chg.status}, cannot undo.")
        ws = get_workspace_by_id(rt, chg.workspace_id)
        repo_path = pathlib.Path(ws.root_path)
        head_sha = await resolve_ref_sha(repo_path, f"refs/heads/{ws.default_branch}")
        reverted_sha = await revert_changeset_cas(
            repo_path,
            rt.staging_dir,
            branch=ws.default_branch,
            merge_sha=chg.merge_sha,
            expected_branch_sha=head_sha,
            reason=reason,
        )
        now = rt.now_iso()
        with rt.db.write_tx() as tx:
            tx.execute(
                """
                UPDATE changesets
                SET status = 'reverted', reverted_sha = ?, undone_at = ?, updated_at = ?
                WHERE changeset_id = ?
                """,
                (reverted_sha, now, now, changeset_id),
            )
            write_audit(
                rt,
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="changeset.reverted",
                resource_type="changeset",
                resource_id=changeset_id,
                detail={"reverted_sha": reverted_sha, "reason": reason},
            )
            updated = tx.fetchone(
                "SELECT * FROM changesets WHERE changeset_id = ?", (changeset_id,)
            )
    if updated is None:
        raise InvariantError("changeset_missing", f"Changeset {changeset_id!r} missing.")
    rec = row_to_changeset(dict(updated))
    rt.events.publish(
        "changeset.reverted", now, {"changeset_id": changeset_id, "reverted_sha": reverted_sha}
    )
    return rec, False


async def converge_merging_changesets(rt: CompanyRuntime) -> int:
    """Crash recovery (`start == recover`): converge `status='merging'` rows via Git trailers."""
    rows = rt.db.fetchall("SELECT * FROM changesets WHERE status = 'merging'")
    converged = 0
    for row in rows:
        chg = row_to_changeset(dict(row))
        ws = get_workspace_by_id(rt, chg.workspace_id)
        found_sha: str | None = None
        if chg.pending_merge_id:
            found_sha = await find_commit_by_trailer(
                pathlib.Path(ws.root_path),
                branch=ws.default_branch,
                trailer_key="Sourdough-Merge-Id",
                trailer_value=chg.pending_merge_id,
            )
        now = rt.now_iso()
        with rt.db.write_tx() as tx:
            if found_sha is not None:
                tx.execute(
                    """
                    UPDATE changesets
                    SET status = 'merged', merge_sha = ?, pending_merge_id = NULL, updated_at = ?
                    WHERE changeset_id = ?
                    """,
                    (found_sha, now, chg.changeset_id),
                )
                if _extract_submit_action(chg.check_receipt_json) == "complete":
                    cur = tx.execute(
                        """
                        UPDATE work
                        SET status = 'done', lease_until = NULL, wip_ref = NULL,
                            company_wip_ref = NULL, completed_at = ?, updated_at = ?
                        WHERE work_id = ? AND status IN ('running', 'waiting', 'blocked')
                        """,
                        (now, now, chg.work_id),
                    )
                    if cur.rowcount > 0:
                        wake_dependent_works_tx(
                            rt, tx, finished_work_ids=(chg.work_id,), terminal_status="done"
                        )
                else:
                    tx.execute(
                        """
                        UPDATE work
                        SET status = 'queued', lease_until = NULL, wip_ref = NULL,
                            company_wip_ref = NULL, updated_at = ?
                        WHERE work_id = ? AND status IN ('waiting', 'blocked')
                        """,
                        (now, chg.work_id),
                    )
            else:
                tx.execute(
                    """
                    UPDATE changesets
                    SET status = 'rejected', pending_merge_id = NULL, updated_at = ?
                    WHERE changeset_id = ?
                    """,
                    (now, chg.changeset_id),
                )
                tx.execute(
                    """
                    UPDATE work SET status = 'queued', lease_until = NULL, updated_at = ?
                    WHERE work_id = ? AND status IN ('running', 'waiting', 'blocked')
                    """,
                    (now, chg.work_id),
                )
        converged += 1
    return converged


def list_changesets(rt: CompanyRuntime, *, limit: int = 100) -> tuple[ChangesetRecord, ...]:
    """List recent changesets newest first."""
    rows = rt.db.fetchall(
        "SELECT * FROM changesets ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 500)),)
    )
    return tuple(row_to_changeset(dict(r)) for r in rows)
