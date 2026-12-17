"""Live ephemeral ITF Model-Based Conformance Tests for `verification_gate.qnt`."""

from __future__ import annotations

import http.server
import json
import pathlib
import threading
from dataclasses import asdict
from typing import cast

import pytest
from scripts.verify_formal import get_target, trace_slot_names

from sourdough.company.company import (
    create_agent,
    init_company,
    pause_company,
    resume_company,
    update_company_policy,
)
from sourdough.company.outbound import create_connector, execute_external_call
from sourdough.company.proposals import list_proposals, resolve_proposal
from sourdough.company.runtime import (
    ActiveRunContext,
    CompanyRuntime,
    row_to_changeset,
    row_to_work,
)
from sourdough.company.verification_gate import (
    converge_merging_changesets,
    record_audit_verdict,
    submit_work,
    undo_changeset,
)
from sourdough.company.work import create_work, record_finding, steer_work
from sourdough.company.workspaces import (
    attach_git_workspace,
    get_workspace_by_slug,
    write_protected_file,
)
from sourdough.domain.errors import ConflictError, ForbiddenError
from sourdough.domain.ids import new_id
from sourdough.domain.types import AgentRecord, CompanyPolicy, OperationRule, WorkspaceRecord
from sourdough.platform.git_cli import (
    merge_changeset_cas,
    resolve_ref_sha,
    stage_mirror_commit,
)
from tests.formal_mbt.itf_loader import (
    as_int_map,
    as_str_map,
    bind_running_run_ctx,
    init_attached_git_repo,
    load_trace_states,
    make_mbt_runtime,
    verify_target_slots_present,
)

TARGET = get_target("verification_gate")

_CS_STATUS_MAP: dict[str, str] = {
    "CPendingAudit": "pending_audit",
    "CPendingProposal": "pending_proposal",
    "CMerging": "merging",
    "CMerged": "merged",
    "CRejected": "rejected",
    "CReverted": "reverted",
}


def _start_audit_obs_server() -> tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def _reply(self) -> None:
            raw = json.dumps({"status": "ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            self._reply()

        def do_POST(self) -> None:
            self._reply()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}"


def _will_crash_before_phase_c(states: list[dict[str, object]], idx: int, target: str) -> bool:
    for fut in states[idx + 1 :]:
        op = cast("dict[str, str]", fut["lastOp"])
        if op["target"] != target:
            continue
        if op["kind"] == "crash_recover_merge":
            return True
        if op["kind"] == "merge_phase_c":
            return False
    return False


class _VerificationGateHarness:
    """Replays `verification_gate.qnt` against real Git repos & Verification Gate functions."""

    def __init__(self, rt: CompanyRuntime, tmp_path: pathlib.Path, obs_url: str) -> None:
        self.rt = rt
        self.tmp_path = tmp_path
        self.obs_url = obs_url
        self.attached_repo = tmp_path / "attached_repo"
        self.attached_ws: WorkspaceRecord | None = None
        self.company_ws: WorkspaceRecord | None = None
        self.author: AgentRecord | None = None
        self.auditor: AgentRecord | None = None
        self.work_id = ""
        self.ctx: ActiveRunContext | None = None
        self.cs_ids: dict[str, str] = {}
        self.pending_merge_ids: dict[str, str] = {}
        self.pre_landed: set[str] = set()
        self.edit_seq = 0
        self.revert_counts: dict[str, int] = {"c1": 0, "c2": 0}

    async def setup(self) -> None:
        init_attached_git_repo(self.attached_repo)
        await init_company(
            self.rt,
            name="Gate MBT",
            policy=CompanyPolicy(
                audit_required_paths=("attached:src/**",),
                audit_allowed_read_connectors=("obs_read",),
                max_audit_rounds_per_work=1,
            ),
        )
        self.attached_ws = await attach_git_workspace(
            self.rt, slug="attached", root_path=str(self.attached_repo)
        )
        self.company_ws = get_workspace_by_slug(self.rt, "company")
        self.author = create_agent(
            self.rt,
            slug="a1",
            name="Author",
            mandate="Build",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("attached:**", "company:memory/agents/a1/**"),
        )
        self.auditor = create_agent(
            self.rt,
            slug="a2",
            name="Auditor",
            mandate="Audit",
            harness="scripted",
            model="scripted-v1",
            writable_paths=("attached:**", "company:memory/agents/a2/**"),
        )
        create_connector(
            self.rt,
            slug="obs_read",
            kind="http",
            base_url=self.obs_url,
            allowed_methods=("GET", "POST"),
            allowed_paths=("/v1/**",),
            operation_rules=(
                cast(
                    "dict[str, object]",
                    asdict(
                        OperationRule(action_risk="read", methods=("GET",), path_prefix="/v1/check")
                    ),
                ),
                cast(
                    "dict[str, object]",
                    asdict(
                        OperationRule(
                            action_risk="external_write",
                            methods=("POST",),
                            path_prefix="/v1/mutate",
                        )
                    ),
                ),
            ),
        )
        create_connector(
            self.rt,
            slug="unlisted_ext",
            kind="http",
            base_url=self.obs_url,
            allowed_methods=("GET",),
            allowed_paths=("/v1/**",),
            operation_rules=(
                cast(
                    "dict[str, object]",
                    asdict(OperationRule(action_risk="read", methods=("GET",), path_prefix="/v1/")),
                ),
            ),
        )
        w = create_work(
            self.rt,
            title="Primary work",
            instructions="Deliver changesets",
            origin="founder",
            trust_level="founder",
            agent_id=self.author.agent_id,
            workspace_id=self.attached_ws.workspace_id,
        )
        self.work_id = w.work_id
        self.ctx = await bind_running_run_ctx(
            self.rt,
            work_id=self.work_id,
            agent_id=self.author.agent_id,
            agent_slug="a1",
            workspace_slug="attached",
        )

    async def _ensure_running_ctx(self, *, force_refresh: bool = False) -> ActiveRunContext:
        assert self.author is not None
        row = self.rt.db.fetchone("SELECT status FROM work WHERE work_id = ?", (self.work_id,))
        if force_refresh or (row is not None and str(row["status"]) != "running"):
            self.ctx = await bind_running_run_ctx(
                self.rt,
                work_id=self.work_id,
                agent_id=self.author.agent_id,
                agent_slug="a1",
                workspace_slug="attached",
            )
        assert self.ctx is not None
        return self.ctx

    async def apply_step(
        self, st: dict[str, object], *, states: list[dict[str, object]], idx: int
    ) -> None:
        op = cast("dict[str, str]", st["lastOp"])
        kind, target, outcome = op["kind"], op["target"], op["outcome"]
        self.edit_seq += 1
        if kind in {
            "dirty_ws",
            "ledger_effect",
            "work_update",
            "stale_seq_reject",
            "deny_cross_mem",
        }:
            await self._step_author_guards(kind, target)
        elif kind in {
            "submit_c1",
            "audit_read_check",
            "audit_approve_auto_merge",
            "audit_changes_requested",
            "submit_external_audit",
            "ext_audit_approve",
            "ext_audit_changes_requested",
        }:
            await self._step_audit_cycle(
                kind, target=target, outcome=outcome, states=states, idx=idx
            )
        elif kind in {
            "founder_resolve_proposal",
            "founder_resolve_ext_proposal",
            "submit_c2_phase_a",
            "merge_phase_b",
            "merge_phase_c",
            "crash_recover_merge",
        }:
            await self._step_merge_and_proposal(kind, target, outcome, states=states, idx=idx)
        elif kind in {"complete_done", "complete_no_op", "undo_changeset"}:
            await self._step_terminal_and_undo(kind, target)
        elif kind == "pause_company":
            await pause_company(self.rt, reason="MBT pause")
        elif kind == "resume_company":
            await resume_company(self.rt)
            if str(st["workStatus"]) == "WRunning":
                await self._ensure_running_ctx()

    async def _step_author_guards(self, kind: str, target: str) -> None:
        assert self.author is not None
        if kind == "work_update":
            steer_work(self.rt, work_id=self.work_id, note=f"Steer {self.edit_seq}")
            return
        ctx = await self._ensure_running_ctx()
        if kind == "dirty_ws":
            if target == "attached":
                f = ctx.work_clone_dir / "src" / "code.py"
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(f"V = {self.edit_seq}\n", encoding="utf-8")
            else:
                assert ctx.company_clone_dir is not None
                f = ctx.company_clone_dir / "memory" / "agents" / "a1" / "note.md"
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(f"Note {self.edit_seq}\n", encoding="utf-8")
        elif kind == "ledger_effect":
            record_finding(
                self.rt,
                severity="info",
                title="Verified external observation",
                summary="Recorded ledger effect",
                evidence={"observations": ["ok"]},
                work_id=self.work_id,
                run_id=ctx.run_id,
                agent_id=self.author.agent_id,
            )
        elif kind == "stale_seq_reject":
            with pytest.raises(ConflictError) as exc_stale:
                await submit_work(self.rt, ctx=ctx, action="no_op", expected_update_seq=-1)
            assert exc_stale.value.code == "stale_context"
        elif kind == "deny_cross_mem":
            assert ctx.company_clone_dir is not None
            bad = ctx.company_clone_dir / "memory" / "agents" / "a2" / "tamper.md"
            bad.parent.mkdir(parents=True, exist_ok=True)
            bad.write_text("tamper\n", encoding="utf-8")
            try:
                row = self.rt.db.fetchone(
                    "SELECT latest_update_seq FROM work WHERE work_id = ?", (self.work_id,)
                )
                seq = int(row["latest_update_seq"]) if row else 0
                with pytest.raises(ForbiddenError):
                    await submit_work(
                        self.rt,
                        ctx=ctx,
                        action="checkpoint",
                        expected_update_seq=seq,
                        workspace_slug="company",
                    )
            finally:
                bad.unlink(missing_ok=True)

    async def _step_external_audit(self, kind: str, *, outcome: str) -> None:
        assert self.auditor is not None
        assert self.author is not None
        if kind == "submit_external_audit":
            update_company_policy(self.rt, {"audit_external_actions": True})
            ctx = await self._ensure_running_ctx()
            ok_act = await execute_external_call(
                self.rt,
                work_id=self.work_id,
                run_id=ctx.run_id,
                agent_id=self.author.agent_id,
                connector_slug="obs_read",
                client_call_id=f"author-ext-{self.edit_seq}",
                method="GET",
                path="/v1/check",
            )
            assert ok_act.status == "succeeded"
            row = self.rt.db.fetchone(
                "SELECT latest_update_seq FROM work WHERE work_id = ?", (self.work_id,)
            )
            seq = int(row["latest_update_seq"]) if row else 0
            res = await submit_work(
                self.rt,
                ctx=ctx,
                action="complete",
                expected_update_seq=seq,
                summary=f"External work done {self.edit_seq}",
                workspace_slug="attached",
            )
            expected_status = "pending_proposal" if outcome == "proposal" else "pending_audit"
            assert res["status"] == expected_status
            return

        a_row = self.rt.db.fetchone(
            "SELECT work_id, instructions FROM work "
            "WHERE parent_work_id = ? AND mode = 'audit' AND target_changeset_id IS NULL "
            "ORDER BY rowid DESC LIMIT 1",
            (self.work_id,),
        )
        assert a_row is not None
        assert "Primary work" in str(a_row["instructions"])
        assert "obs_read" in str(a_row["instructions"])
        a_ctx = await bind_running_run_ctx(
            self.rt,
            work_id=str(a_row["work_id"]),
            agent_id=self.auditor.agent_id,
            agent_slug="a2",
            workspace_slug="attached",
            mode="audit",
        )
        if kind == "ext_audit_changes_requested":
            await record_audit_verdict(
                self.rt,
                ctx=a_ctx,
                audited_changeset_id=None,
                outcome="changes_requested",
                title="Missing external mutation",
                summary="Fix external state",
                evidence={"observations": ["observed external discrepancy"]},
            )
            w_after = self.rt.db.fetchone("SELECT * FROM work WHERE work_id = ?", (self.work_id,))
            assert w_after is not None
            updates = row_to_work(dict(w_after)).updates
            assert "observed external discrepancy" in updates[-1].note
            await self._ensure_running_ctx()
        elif outcome == "stale_requeued":
            with pytest.raises(ConflictError) as exc_stale:
                await record_audit_verdict(
                    self.rt,
                    ctx=a_ctx,
                    audited_changeset_id=None,
                    outcome="approved",
                    title="Stale external approval",
                    summary="Approved against stale seq",
                    evidence={"observations": ["verified /v1/check response"]},
                )
            assert exc_stale.value.code == "stale_context"
            await self._ensure_running_ctx()
        else:
            _, landed = await record_audit_verdict(
                self.rt,
                ctx=a_ctx,
                audited_changeset_id=None,
                outcome="approved",
                title="External reality verified",
                summary="Approved",
                evidence={"observations": ["verified /v1/check response"]},
            )
            assert landed is None

    async def _step_audit_cycle(
        self,
        kind: str,
        *,
        target: str,
        outcome: str,
        states: list[dict[str, object]],
        idx: int,
    ) -> None:
        assert self.auditor is not None
        if kind in {"submit_external_audit", "ext_audit_approve", "ext_audit_changes_requested"}:
            await self._step_external_audit(kind, outcome=outcome)
            return
        if kind == "submit_c1":
            ctx = await self._ensure_running_ctx()
            f = ctx.work_clone_dir / "src" / "code.py"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f"V = {self.edit_seq}\n", encoding="utf-8")
            row = self.rt.db.fetchone(
                "SELECT latest_update_seq FROM work WHERE work_id = ?", (self.work_id,)
            )
            seq = int(row["latest_update_seq"]) if row else 0
            res = await submit_work(
                self.rt,
                ctx=ctx,
                action="checkpoint",
                expected_update_seq=seq,
                workspace_slug="attached",
            )
            self.cs_ids["c1"] = str(res["changeset_id"])
        elif kind == "audit_read_check":
            if target == "ext":
                a_row = self.rt.db.fetchone(
                    "SELECT work_id FROM work "
                    "WHERE parent_work_id = ? AND mode = 'audit' AND target_changeset_id IS NULL "
                    "ORDER BY rowid DESC LIMIT 1",
                    (self.work_id,),
                )
            else:
                chg_id = self.cs_ids["c1"]
                a_row = self.rt.db.fetchone(
                    "SELECT work_id FROM work WHERE target_changeset_id = ?", (chg_id,)
                )
            assert a_row is not None
            a_ctx = await bind_running_run_ctx(
                self.rt,
                work_id=str(a_row["work_id"]),
                agent_id=self.auditor.agent_id,
                agent_slug="a2",
                workspace_slug="attached",
                mode="audit",
            )
            # 1) Allowlisted read connector succeeds in audit mode
            ok_read = await execute_external_call(
                self.rt,
                work_id=a_ctx.work_id,
                run_id=a_ctx.run_id,
                agent_id=self.auditor.agent_id,
                connector_slug="obs_read",
                client_call_id=f"audit-read-{self.edit_seq}",
                method="GET",
                path="/v1/check",
            )
            assert ok_read.status == "succeeded"
            # 2) Write call forbidden in audit mode
            with pytest.raises(ForbiddenError) as exc_wr:
                await execute_external_call(
                    self.rt,
                    work_id=a_ctx.work_id,
                    run_id=a_ctx.run_id,
                    agent_id=self.auditor.agent_id,
                    connector_slug="obs_read",
                    client_call_id=f"audit-write-{self.edit_seq}",
                    method="POST",
                    path="/v1/mutate",
                )
            assert exc_wr.value.code == "audit_external_write_forbidden"
            # 3) Non-allowlisted connector read fails closed in audit mode
            with pytest.raises(ForbiddenError) as exc_un:
                await execute_external_call(
                    self.rt,
                    work_id=a_ctx.work_id,
                    run_id=a_ctx.run_id,
                    agent_id=self.auditor.agent_id,
                    connector_slug="unlisted_ext",
                    client_call_id=f"audit-unlisted-{self.edit_seq}",
                    method="GET",
                    path="/v1/check",
                )
            assert exc_un.value.code == "audit_connector_not_allowlisted"
        elif kind in {"audit_approve_auto_merge", "audit_changes_requested"}:
            chg_id = self.cs_ids["c1"]
            a_row = self.rt.db.fetchone(
                "SELECT work_id FROM work WHERE target_changeset_id = ?", (chg_id,)
            )
            assert a_row is not None
            a_ctx = await bind_running_run_ctx(
                self.rt,
                work_id=str(a_row["work_id"]),
                agent_id=self.auditor.agent_id,
                agent_slug="a2",
                workspace_slug="attached",
                mode="audit",
            )
            if kind == "audit_changes_requested":
                await record_audit_verdict(
                    self.rt,
                    ctx=a_ctx,
                    audited_changeset_id=chg_id,
                    outcome="changes_requested",
                    title="Needs fix",
                    summary="Update code",
                    evidence={"observations": ["observed issue"]},
                )
                await self._ensure_running_ctx()
            elif not _will_crash_before_phase_c(states, idx, "c1"):
                # Non-crash path: drive real record_audit_verdict -> land_changeset_three_step
                _, landed = await record_audit_verdict(
                    self.rt,
                    ctx=a_ctx,
                    audited_changeset_id=chg_id,
                    outcome="approved",
                    title="Verified clean",
                    summary="Approved",
                    evidence={"observations": ["verified src/code.py"]},
                )
                assert landed is not None
                assert landed.status == "merged"
                self.pre_landed.add("c1")
            else:
                # Crash-injection trace: stage Phase A merging for crash_recover_merge test
                mrg_id = f"mrg_{new_id('changeset')[4:]}"
                self.pending_merge_ids["c1"] = mrg_id
                now = self.rt.now_iso()
                with self.rt.db.write_tx() as tx:
                    tx.execute(
                        "UPDATE changesets SET status = 'merging', pending_merge_id = ?, "
                        "updated_at = ? WHERE changeset_id = ?",
                        (mrg_id, now, chg_id),
                    )

    async def _step_founder_proposal(
        self, outcome: str, *, states: list[dict[str, object]], idx: int
    ) -> None:
        chg_id = self.cs_ids["c1"]
        props = [p for p in list_proposals(self.rt, status="pending") if p.changeset_id == chg_id]
        assert len(props) == 1
        prop = props[0]
        if outcome == "stale_requeued":
            await write_protected_file(
                self.rt,
                workspace_slug="attached",
                rel_path="README.md",
                content=f"# Moved {self.edit_seq}\n",
                reason="Simulate main advance",
            )
            resolved = await resolve_proposal(
                self.rt,
                proposal_id=prop.proposal_id,
                action="approve",
                expected_payload_sha256=prop.payload_sha256,
            )
            assert resolved.fulfillment_status == "failed"
            await self._ensure_running_ctx()
        elif not _will_crash_before_phase_c(states, idx, "c1"):
            resolved = await resolve_proposal(
                self.rt,
                proposal_id=prop.proposal_id,
                action="approve",
                expected_payload_sha256=prop.payload_sha256,
            )
            assert resolved.fulfillment_status == "completed"
            self.pre_landed.add("c1")
        else:
            mrg_id = f"mrg_{new_id('changeset')[4:]}"
            self.pending_merge_ids["c1"] = mrg_id
            with self.rt.db.write_tx() as tx:
                tx.execute(
                    "UPDATE proposals SET status = 'approved', fulfillment_status = 'pending' "
                    "WHERE proposal_id = ?",
                    (prop.proposal_id,),
                )
                tx.execute(
                    "UPDATE changesets SET status = 'merging', pending_merge_id = ?, "
                    "updated_at = ? WHERE changeset_id = ?",
                    (mrg_id, self.rt.now_iso(), chg_id),
                )

    async def _step_submit_c2(self, *, states: list[dict[str, object]], idx: int) -> None:
        assert self.company_ws is not None
        assert self.author is not None
        ctx = await self._ensure_running_ctx()
        assert ctx.company_clone_dir is not None
        note_f = ctx.company_clone_dir / "memory" / "agents" / "a1" / "note.md"
        note_f.parent.mkdir(parents=True, exist_ok=True)
        note_f.write_text(f"Note {self.edit_seq}\n", encoding="utf-8")
        if not _will_crash_before_phase_c(states, idx, "c2"):
            row = self.rt.db.fetchone(
                "SELECT latest_update_seq FROM work WHERE work_id = ?", (self.work_id,)
            )
            seq = int(row["latest_update_seq"]) if row else 0
            res = await submit_work(
                self.rt,
                ctx=ctx,
                action="checkpoint",
                expected_update_seq=seq,
                workspace_slug="company",
            )
            assert res["status"] == "merged"
            self.cs_ids["c2"] = str(res["changeset_id"])
            self.pre_landed.add("c2")
            return
        repo = pathlib.Path(self.company_ws.root_path)
        base_sha = await resolve_ref_sha(repo, "refs/heads/main")
        chg_id = new_id("changeset")
        checked_sha, _ = await stage_mirror_commit(
            repo,
            ctx.company_clone_dir,
            self.rt.staging_dir,
            base_sha=base_sha,
            target_ref=f"refs/changesets/{chg_id}",
            commit_message=f"Stage {chg_id}",
            author_name="Author",
            author_email="a1@sourdough.local",
        )
        mrg_id = f"mrg_{new_id('changeset')[4:]}"
        now = self.rt.now_iso()
        with self.rt.db.write_tx() as tx:
            tx.execute(
                """
                INSERT INTO changesets (
                  changeset_id, work_id, run_id, workspace_id, agent_id, base_sha,
                  checked_sha, status, pending_merge_id, check_receipt_json,
                  created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'merging', ?, ?, ?, ?)
                """,
                (
                    chg_id,
                    self.work_id,
                    ctx.run_id,
                    self.company_ws.workspace_id,
                    self.author.agent_id,
                    base_sha,
                    checked_sha,
                    mrg_id,
                    json.dumps({"submit_action": "checkpoint"}),
                    now,
                    now,
                ),
            )
        self.cs_ids["c2"] = chg_id
        self.pending_merge_ids["c2"] = mrg_id

    async def _step_founder_ext_proposal(self, outcome: str) -> None:
        props = [
            p
            for p in list_proposals(self.rt, status="pending")
            if p.work_id == self.work_id and p.action_kind == "decision"
        ]
        assert len(props) == 1
        prop = props[0]
        resolved = await resolve_proposal(
            self.rt,
            proposal_id=prop.proposal_id,
            action="approve",
            expected_payload_sha256=prop.payload_sha256,
        )
        if outcome == "stale_requeued":
            assert resolved.fulfillment_status == "failed"
            await self._ensure_running_ctx()
        else:
            assert resolved.fulfillment_status == "completed"

    async def _step_merge_and_proposal(
        self,
        kind: str,
        target: str,
        outcome: str,
        *,
        states: list[dict[str, object]],
        idx: int,
    ) -> None:
        assert self.attached_ws is not None
        assert self.company_ws is not None
        if kind == "founder_resolve_proposal":
            await self._step_founder_proposal(outcome, states=states, idx=idx)
        elif kind == "founder_resolve_ext_proposal":
            await self._step_founder_ext_proposal(outcome)
        elif kind == "submit_c2_phase_a":
            await self._step_submit_c2(states=states, idx=idx)
        elif kind == "merge_phase_b":
            if target in self.pre_landed:
                return
            chg_id = self.cs_ids[target]
            c_row = self.rt.db.fetchone(
                "SELECT * FROM changesets WHERE changeset_id = ?", (chg_id,)
            )
            assert c_row is not None
            chg = row_to_changeset(dict(c_row))
            ws = self.attached_ws if target == "c1" else self.company_ws
            repo = pathlib.Path(ws.root_path)
            head_sha = await resolve_ref_sha(repo, f"refs/heads/{ws.default_branch}")
            await merge_changeset_cas(
                repo,
                self.rt.staging_dir,
                branch=ws.default_branch,
                checked_sha=chg.checked_sha,
                expected_branch_sha=head_sha,
                commit_subject=f"Land {chg_id}",
                trailers={"Sourdough-Merge-Id": self.pending_merge_ids[target]},
            )
        elif kind in {"merge_phase_c", "crash_recover_merge"}:
            work_still_running = str(states[idx]["workStatus"]) == "WRunning"
            if target in self.pre_landed:
                self.pre_landed.discard(target)
                if work_still_running:
                    await self._ensure_running_ctx(force_refresh=True)
                return
            assert await converge_merging_changesets(self.rt) >= 1
            chg_row = self.rt.db.fetchone(
                "SELECT status FROM changesets WHERE changeset_id = ?", (self.cs_ids[target],)
            )
            assert chg_row is not None
            if work_still_running:
                await self._ensure_running_ctx(force_refresh=(str(chg_row["status"]) == "merged"))

    async def _step_terminal_and_undo(self, kind: str, target: str) -> None:
        if kind == "complete_done":
            update_company_policy(self.rt, {"audit_external_actions": False})
            ctx = await self._ensure_running_ctx()
            row = self.rt.db.fetchone(
                "SELECT latest_update_seq FROM work WHERE work_id = ?", (self.work_id,)
            )
            seq = int(row["latest_update_seq"]) if row else 0
            res = await submit_work(
                self.rt,
                ctx=ctx,
                action="complete",
                expected_update_seq=seq,
                workspace_slug="attached",
            )
            assert res["status"] == "done"
        elif kind == "complete_no_op":
            ctx = await self._ensure_running_ctx()
            row = self.rt.db.fetchone(
                "SELECT latest_update_seq FROM work WHERE work_id = ?", (self.work_id,)
            )
            seq = int(row["latest_update_seq"]) if row else 0
            res = await submit_work(
                self.rt,
                ctx=ctx,
                action="no_op",
                expected_update_seq=seq,
                workspace_slug="attached",
            )
            assert res["status"] == "no_op"
        elif kind == "undo_changeset":
            chg_id = self.cs_ids[target]
            rec, already = await undo_changeset(self.rt, changeset_id=chg_id)
            assert rec.status == "reverted"
            if not already:
                self.revert_counts[target] += 1

    def assert_parity(self, st: dict[str, object]) -> None:
        exp_cs = as_str_map(st["csStatus"])
        for c_key, chg_id in self.cs_ids.items():
            row = self.rt.db.fetchone("SELECT * FROM changesets WHERE changeset_id = ?", (chg_id,))
            assert row is not None
            actual = row_to_changeset(dict(row)).status
            if c_key in self.pre_landed and exp_cs[c_key] == "CMerging":
                assert actual == "merged"
            else:
                assert actual == _CS_STATUS_MAP[exp_cs[c_key]]
        exp_rev = as_int_map(st["csRevertCount"])
        assert self.revert_counts["c1"] == exp_rev["c1"]
        assert self.revert_counts["c2"] == exp_rev["c2"]
        w_row = self.rt.db.fetchone("SELECT * FROM work WHERE work_id = ?", (self.work_id,))
        assert w_row is not None
        w_st = row_to_work(dict(w_row)).status
        q_ws = str(st["workStatus"])
        if q_ws == "WDone":
            assert w_st == "done"
        elif q_ws == "WNoOp":
            assert w_st == "no_op"


@pytest.mark.formal_mbt
def test_verification_gate_all_trace_slots_exported() -> None:
    """Confirm every random + milestone ITF trace was freshly exported by Quint."""
    verify_target_slots_present(TARGET.name)


@pytest.mark.formal_mbt
@pytest.mark.asyncio
@pytest.mark.parametrize("slot", trace_slot_names(TARGET))
async def test_verification_gate_itf_conformance(slot: str, tmp_path: pathlib.Path) -> None:
    """Replay Quint `verification_gate.qnt` trace against real Git repos & Verification Gate."""
    states = load_trace_states(TARGET.name, slot)
    srv, obs_url = _start_audit_obs_server()
    rt, _ = make_mbt_runtime(tmp_path, allow_loopback=True)
    try:
        harness = _VerificationGateHarness(rt, tmp_path, obs_url)
        await harness.setup()
        for idx, st in enumerate(states[1:], start=1):
            await harness.apply_step(st, states=states, idx=idx)
            harness.assert_parity(st)
    finally:
        rt.db.close()
        srv.shutdown()
        srv.server_close()
