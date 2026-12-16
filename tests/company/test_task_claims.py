"""Contract tests for task `claim_key` deduplication and exclusive `owned_paths` leases."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.company.company import CompanyService
from sourdough.company.mcp_tools import McpToolServer
from sourdough.company.merge_gate import MergeGate
from sourdough.company.outbound import OutboundExecutor
from sourdough.company.proposals import ProposalService
from sourdough.company.session_ops import build_worker_prompt
from sourdough.company.tasks import cancel_task, create_task, spawn_child_task
from sourdough.domain import policy as kp
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import ConflictError, InvariantError, ValidationError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.egress import OutboundGateway
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber
from tests.sandbox_helpers import LocalSubprocessSandbox

if TYPE_CHECKING:
    import pathlib


def test_claim_key_and_owned_paths_pure_domain_helpers() -> None:
    assert kp.normalize_claim_key(None) is None
    assert kp.normalize_claim_key("  Alpha/Factor:v1  ") == "alpha/factor:v1"
    for bad in ("", "   ", "../bad", "has space", "-leading", "a" * 129):
        with pytest.raises(ValidationError):
            kp.normalize_claim_key(bad)

    assert kp.validate_owned_paths(None) == ()
    assert kp.validate_owned_paths(["src/b/", "src/a", "SRC/A"]) == ("src/a", "src/b")
    for bad_list in (["src/**"], ["src/*.py"], ["../escape"], ["/abs"]):
        with pytest.raises(ValidationError):
            kp.validate_owned_paths(bad_list)

    # Segment-boundary prefix overlap (no false overlap between src/alpha and src/alpha_v2).
    assert kp.paths_overlap("src/alpha", "src/alpha/core.py")
    assert kp.paths_overlap("SRC/Alpha/core.py", "src/alpha")
    assert not kp.paths_overlap("src/alpha", "src/alpha_v2")
    assert not kp.paths_overlap("src/alpha", "src/beta")
    assert kp.find_paths_outside_owned(["src/alpha/x.py", "docs/a.md"], ["src/alpha"]) == (
        "docs/a.md",
    )
    assert kp.find_paths_hitting_owned(["src/alpha/x.py", "src/alpha_v2/y.py"], ["src/alpha"]) == (
        "src/alpha/x.py",
    )
    # Symmetric ancestor obstruction check: submitting file "src/new" blocks lease "src/new/mod.py".
    assert kp.find_paths_hitting_owned(["src/new", "src/newer"], ["src/new/mod.py"]) == ("src/new",)


async def test_task_claim_key_and_owned_paths_lifecycle_and_merge_gate(
    tmp_path: pathlib.Path,
) -> None:
    clock = FixedClock(datetime(2026, 6, 15, 15, 0, 0, tzinfo=UTC))
    db = CompanyDatabase(tmp_path)
    try:
        ws = GitWorkspace(tmp_path)
        svc = CompanyService(
            db=db,
            git_ws=ws,
            secret_store=LocalAesGcmSecretStore(tmp_path),
            scrubber=SecretScrubber(("top-secret-token-123456",)),
            clock=clock,
            ids=Uuid7IdGenerator(),
        )
        gate = MergeGate(company=svc, sandbox=LocalSubprocessSandbox())
        await svc.init_company(name="Claims Co", charter_md="# Claims Co\n")
        lead = svc.create_agent(
            slug="lead",
            name="Lead",
            harness="scripted",
            model="m",
            writable_path_globs=("src/**",),
        )
        lead_id = str(lead["agent_id"])

        # Secret in claim_key, non-standard owned_paths, and outside writable_path_globs rejected.
        with pytest.raises(ValidationError) as exc_sec:
            await create_task(
                svc,
                agent_id=lead_id,
                agent_slug=None,
                mode="standard",
                target_sha=None,
                priority=2,
                title="Bad claim",
                instructions="Do",
                claim_key="top-secret-token-123456",
            )
        assert exc_sec.value.code == "secret_leak_detected"

        with pytest.raises(ValidationError) as exc_mode:
            await create_task(
                svc,
                agent_id=lead_id,
                agent_slug=None,
                mode="blind_research",
                target_sha=None,
                priority=2,
                title="Research",
                instructions="Do",
                owned_paths=("src/a",),
            )
        assert exc_mode.value.code == "invalid_owned_paths"

        with pytest.raises(ValidationError) as exc_unw:
            await create_task(
                svc,
                agent_id=lead_id,
                agent_slug=None,
                mode="standard",
                target_sha=None,
                priority=2,
                title="Out of writable",
                instructions="Do",
                owned_paths=("docs/plan.md",),
            )
        assert exc_unw.value.code == "owned_paths_outside_writable"

        # Root task leases src/alpha with claim_key="work/alpha".
        t1 = await create_task(
            svc,
            agent_id=lead_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=2,
            title="Alpha Root",
            instructions="Own alpha",
            claim_key="Work/Alpha",
            owned_paths=("src/alpha",),
        )
        t1_id = str(t1["task_id"])
        assert t1["claim_key"] == "work/alpha"
        assert json.loads(str(t1["owned_paths_json"])) == ["src/alpha"]

        # Duplicate active claim_key (case-insensitive) fails closed.
        with pytest.raises(ConflictError) as exc_ck:
            await create_task(
                svc,
                agent_id=lead_id,
                agent_slug=None,
                mode="standard",
                target_sha=None,
                priority=2,
                title="Dup",
                instructions="Do",
                claim_key="work/alpha",
            )
        assert exc_ck.value.code == "claim_key_active"

        # Overlapping owned_paths on unrelated root task fails closed.
        with pytest.raises(ConflictError) as exc_ov:
            await create_task(
                svc,
                agent_id=lead_id,
                agent_slug=None,
                mode="standard",
                target_sha=None,
                priority=2,
                title="Overlap",
                instructions="Do",
                owned_paths=("src/alpha/sub.py",),
            )
        assert exc_ov.value.code == "owned_paths_conflict"

        # Disjoint sibling path src/alpha_v2 succeeds.
        t2 = await create_task(
            svc,
            agent_id=lead_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=2,
            title="Alpha v2",
            instructions="Own alpha_v2",
            owned_paths=("src/alpha_v2",),
        )
        t2_id = str(t2["task_id"])

        # Promote t1 to running so it can delegate a sub-lease to child c1.
        now = now_utc_str(clock)
        with db.write_tx() as tx:
            for tid, sid in ((t1_id, "ses_t1"), (t2_id, "ses_t2")):
                tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (tid,))
                tx.execute(
                    "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                    "status, started_at, cost_basis, log_path) VALUES (?, ?, ?, 'scripted', 'm', "
                    "'standard', 'running', ?, 'unknown_killed', '/l.jsonl')",
                    (sid, tid, lead_id, now),
                )

        c1 = await spawn_child_task(
            svc,
            parent_task_id=t1_id,
            caller_agent_id=lead_id,
            agent_slug="lead",
            mode="standard",
            priority=2,
            target_sha=None,
            title="Child sub",
            instructions="Own sub",
            verify_parent_tx=lambda tx: dict(
                tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (t1_id,)) or {}
            ),
            owned_paths=("src/alpha/sub",),
        )
        assert json.loads(str(c1["owned_paths_json"])) == ["src/alpha/sub"]

        # Sibling child under same parent CANNOT overlap c1's lease.
        with pytest.raises(ConflictError) as exc_sib:
            await spawn_child_task(
                svc,
                parent_task_id=t1_id,
                caller_agent_id=lead_id,
                agent_slug="lead",
                mode="standard",
                priority=2,
                target_sha=None,
                title="Child overlap",
                instructions="Conflict",
                verify_parent_tx=lambda tx: dict(
                    tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (t1_id,)) or {}
                ),
                owned_paths=("src/alpha/sub/mod.py",),
            )
        assert exc_sib.value.code == "owned_paths_conflict"

        # Unscoped task t3 CANNOT merge files inside t1's active lease; t2 CANNOT write outside own.
        t3 = await create_task(
            svc,
            agent_id=lead_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=2,
            title="Unscoped",
            instructions="Edit",
        )
        t3_id = str(t3["task_id"])
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (t3_id,))
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) VALUES ('ses_t3', ?, ?, 'scripted', "
                "'m', 'standard', 'running', ?, 'unknown_killed', '/l3.jsonl')",
                (t3_id, lead_id, now),
            )

        clone_t2 = ws.prepare_worker_clone("ses_t2", mode="standard", ref_sha=ws.main_sha())
        clone_t3 = ws.prepare_worker_clone("ses_t3", mode="standard", ref_sha=ws.main_sha())
        try:
            (clone_t2 / "src" / "other").mkdir(parents=True, exist_ok=True)
            (clone_t2 / "src" / "other" / "x.py").write_text("x=1\n", encoding="utf-8")
            rej_scope = await gate.submit_from_worker(
                session_id="ses_t2",
                task_id=t2_id,
                clone_dir=clone_t2,
                summary="out of scope",
                expected_update_seq=0,
            )
            assert rej_scope.status == "rejected"
            assert rej_scope.failed_checks[0]["name"] == "owned_paths"

            (clone_t3 / "src" / "alpha").mkdir(parents=True, exist_ok=True)
            (clone_t3 / "src" / "alpha" / "hijack.py").write_text("h=1\n", encoding="utf-8")
            rej_lease = await gate.submit_from_worker(
                session_id="ses_t3",
                task_id=t3_id,
                clone_dir=clone_t3,
                summary="foreign lease",
                expected_update_seq=0,
            )
            assert rej_lease.status == "rejected"
            assert rej_lease.failed_checks[0]["name"] == "owned_paths_conflict"
        finally:
            shutil.rmtree(clone_t2, ignore_errors=True)
            shutil.rmtree(clone_t3, ignore_errors=True)

        # Cancelling c1 and t1 releases BOTH claim_key="work/alpha" and lease "src/alpha"!
        async def _noop(_tid: str) -> int:
            return 0

        await cancel_task(svc, task_id=str(c1["task_id"]), cancel_sessions=_noop)
        await cancel_task(svc, task_id=t1_id, cancel_sessions=_noop)
        reclaimed = await create_task(
            svc,
            agent_id=lead_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=2,
            title="Reclaimed",
            instructions="Reuse claim & path",
            claim_key="work/alpha",
            owned_paths=("src/alpha",),
        )
        assert reclaimed["claim_key"] == "work/alpha"
    finally:
        db.close()


async def test_task_claim_security_descendant_leases_and_mcp_contract_hardening(
    tmp_path: pathlib.Path,
) -> None:
    """Regressions for descendant lease bypass, case-sensitive secrets, single-star globs, MCP."""
    clock = FixedClock(datetime(2026, 6, 15, 16, 0, 0, tzinfo=UTC))
    db = CompanyDatabase(tmp_path)
    egress = OutboundGateway(scrubber=SecretScrubber(("Top-Secret-Token-123456",)))
    try:
        ws = GitWorkspace(tmp_path)
        scrubber = SecretScrubber(("Top-Secret-Token-123456",))
        svc = CompanyService(
            db=db,
            git_ws=ws,
            secret_store=LocalAesGcmSecretStore(tmp_path),
            scrubber=scrubber,
            clock=clock,
            ids=Uuid7IdGenerator(),
        )
        gate = MergeGate(company=svc, sandbox=LocalSubprocessSandbox())
        outbound = OutboundExecutor(company=svc, egress=egress)
        proposals = ProposalService(company=svc, merge_gate=gate, outbound=outbound)
        mcp = McpToolServer(company=svc, merge_gate=gate, proposals=proposals, outbound=outbound)
        await svc.init_company(name="Hardening Co", charter_md="# Hardening Co\n")
        lead = svc.create_agent(
            slug="lead",
            name="Lead",
            harness="scripted",
            model="m",
            writable_path_globs=("src/**",),
        )
        shallow = svc.create_agent(
            slug="shallow",
            name="Shallow",
            harness="scripted",
            model="m",
            writable_path_globs=("src/*",),
        )
        lead_id, shallow_id = str(lead["agent_id"]), str(shallow["agent_id"])

        # 1. Mixed-case registered secret in claim_key & secret in owned_paths MUST fail closed.
        with pytest.raises(ValidationError) as exc_mc:
            await create_task(
                svc,
                agent_id=lead_id,
                agent_slug=None,
                mode="standard",
                target_sha=None,
                priority=2,
                title="Mixed case secret",
                instructions="Do",
                claim_key="Top-Secret-Token-123456",
            )
        assert exc_mc.value.code == "secret_leak_detected"

        with pytest.raises(ValidationError) as exc_op_sec:
            await create_task(
                svc,
                agent_id=lead_id,
                agent_slug=None,
                mode="standard",
                target_sha=None,
                priority=2,
                title="Secret in path",
                instructions="Do",
                owned_paths=("src/Top-Secret-Token-123456",),
            )
        assert exc_op_sec.value.code == "secret_leak_detected"

        # 2. Single-star writable_path_globs ("src/*") cannot claim recursive subtree lease "src/a".
        with pytest.raises(ValidationError) as exc_glob:
            await create_task(
                svc,
                agent_id=shallow_id,
                agent_slug=None,
                mode="standard",
                target_sha=None,
                priority=2,
                title="Subtree escalation",
                instructions="Do",
                owned_paths=("src/a",),
            )
        assert exc_glob.value.code == "owned_paths_outside_writable"

        # 3. Active grandchild lease MUST still block grandparent MergeGate after parent cancelled.
        gp = await create_task(
            svc,
            agent_id=lead_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=2,
            title="Grandparent",
            instructions="GP",
            owned_paths=("src",),
        )
        gp_id = str(gp["task_id"])
        now = now_utc_str(clock)
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (gp_id,))
            tx.execute(
                "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, "
                "status, started_at, cost_basis, log_path) VALUES ('ses_gp', ?, ?, 'scripted', "
                "'m', 'standard', 'running', ?, 'unknown_killed', '/gp.jsonl')",
                (gp_id, lead_id, now),
            )
        p = await spawn_child_task(
            svc,
            parent_task_id=gp_id,
            caller_agent_id=lead_id,
            agent_slug="lead",
            mode="standard",
            priority=2,
            target_sha=None,
            title="Parent",
            instructions="P",
            verify_parent_tx=lambda tx: dict(
                tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (gp_id,)) or {}
            ),
            owned_paths=("src/a",),
        )
        p_id = str(p["task_id"])
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (p_id,))
        gc = await spawn_child_task(
            svc,
            parent_task_id=p_id,
            caller_agent_id=lead_id,
            agent_slug="lead",
            mode="standard",
            priority=2,
            target_sha=None,
            title="Grandchild",
            instructions="GC",
            verify_parent_tx=lambda tx: dict(
                tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (p_id,)) or {}
            ),
            owned_paths=("src/a/sub",),
        )
        assert gc["parent_task_id"] == p_id

        # 4. Verify sourdough_company_state returns parsed owned_paths on BOTH task and children.
        tok = mcp.issue_session_token(
            session_id="ses_gp",
            task_id=gp_id,
            agent_id=lead_id,
            mode="standard",
            clone_dir=tmp_path,
        )
        status_code, rpc = await mcp.handle_jsonrpc(
            bearer_token=tok,
            raw_body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "sourdough_company_state", "arguments": {}},
                }
            ).encode("utf-8"),
        )
        assert status_code == 200
        assert rpc is not None
        res_obj = rpc["result"]
        assert isinstance(res_obj, dict)
        sc = res_obj["structuredContent"]
        assert isinstance(sc, dict)
        assert sc["task"]["owned_paths"] == ["src"]
        assert sc["children"][0]["owned_paths"] == ["src/a"]
        assert "owned_paths_json" not in sc["children"][0]

        # Cancel intermediate parent p while grandchild gc remains active -> GP submit MUST reject!
        async def _noop(_tid: str) -> int:
            return 0

        await cancel_task(svc, task_id=p_id, cancel_sessions=_noop)
        clone_gp = ws.prepare_worker_clone("ses_gp", mode="standard", ref_sha=ws.main_sha())
        try:
            (clone_gp / "src" / "a" / "sub").mkdir(parents=True, exist_ok=True)
            (clone_gp / "src" / "a" / "sub" / "f.py").write_text("x=1\n", encoding="utf-8")
            with db.read_tx() as rtx:
                gp_row = rtx.fetchone(
                    "SELECT latest_update_seq FROM tasks WHERE task_id = ?", (gp_id,)
                )
            assert gp_row is not None
            rej_gc = await gate.submit_from_worker(
                session_id="ses_gp",
                task_id=gp_id,
                clone_dir=clone_gp,
                summary="overwrite grandchild lease",
                expected_update_seq=int(str(gp_row["latest_update_seq"])),
            )
            assert rej_gc.status == "rejected"
            assert rej_gc.failed_checks[0]["name"] == "owned_paths_conflict"
        finally:
            shutil.rmtree(clone_gp, ignore_errors=True)

        # 5. Corrupt owned_paths_json fails closed in build_worker_prompt & sourdough_company_state.
        with db.write_tx() as tx:
            tx.execute(
                "UPDATE tasks SET owned_paths_json = ? WHERE task_id = ?",
                ('["../escape"]', gp_id),
            )
            corrupt_row = tx.fetchone("SELECT * FROM tasks WHERE task_id = ?", (gp_id,))
        assert corrupt_row is not None
        with pytest.raises(InvariantError) as exc_p:
            build_worker_prompt(task=corrupt_row, mode="standard", charter_md="")
        assert exc_p.value.code == "corrupt_owned_paths"

        status_c2, rpc2 = await mcp.handle_jsonrpc(
            bearer_token=tok,
            raw_body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "sourdough_company_state", "arguments": {}},
                }
            ).encode("utf-8"),
        )
        assert status_c2 == 200
        assert rpc2 is not None
        res2 = rpc2["result"]
        assert isinstance(res2, dict)
        assert res2["isError"] is True
        assert res2["structuredContent"]["error"]["code"] == "corrupt_owned_paths"

        # 6. Active pending_merge_id blocks new non-ancestor owned_paths acquisition fail-closed,
        # and submitting ancestor file "src/new" cannot obstruct active lease "src/new/module.py".
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET owned_paths_json = '[]' WHERE task_id = ?", (gp_id,))
            tx.execute(
                "UPDATE tasks SET pending_merge_id = 'mrg_inflight' WHERE task_id = ?", (gp_id,)
            )
        with pytest.raises(ConflictError) as exc_inf:
            await create_task(
                svc,
                agent_id=lead_id,
                agent_slug=None,
                mode="standard",
                target_sha=None,
                priority=2,
                title="Blocked by inflight merge",
                instructions="Do",
                owned_paths=("src/new/module.py",),
            )
        assert exc_inf.value.code == "merge_in_flight"
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET pending_merge_id = NULL WHERE task_id = ?", (gp_id,))

        leased_new = await create_task(
            svc,
            agent_id=lead_id,
            agent_slug=None,
            mode="standard",
            target_sha=None,
            priority=2,
            title="Lease new module",
            instructions="Create src/new/module.py",
            owned_paths=("src/new/module.py",),
        )
        assert json.loads(str(leased_new["owned_paths_json"])) == ["src/new/module.py"]
        clone_anc = ws.prepare_worker_clone("ses_gp_anc", mode="standard", ref_sha=ws.main_sha())
        try:
            (clone_anc / "src").mkdir(parents=True, exist_ok=True)
            (clone_anc / "src" / "new").write_text("file blocking dir\n", encoding="utf-8")
            with db.read_tx() as rtx2:
                gp_row2 = rtx2.fetchone(
                    "SELECT latest_update_seq FROM tasks WHERE task_id = ?", (gp_id,)
                )
            assert gp_row2 is not None
            rej_anc = await gate.submit_from_worker(
                session_id="ses_gp",
                task_id=gp_id,
                clone_dir=clone_anc,
                summary="obstruct leased subtree with ancestor file",
                expected_update_seq=int(str(gp_row2["latest_update_seq"])),
            )
            assert rej_anc.status == "rejected"
            assert rej_anc.failed_checks[0]["name"] == "owned_paths_conflict"
        finally:
            shutil.rmtree(clone_anc, ignore_errors=True)
    finally:
        await egress.aclose()
        db.close()
