"""Hardening & adversarial edge-case tests for validation, oracle walls, approvals & budgets."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
from typing import Any

import pytest
import uvicorn
from tests.fakes.sandbox import FakeSandboxRuntime
from tests.unit.test_validation_and_governance import (
    _build_harness,
    _CapturingRunner,
    _grant_actions,
    _push_branch_commit,
)

from sourdough.company.budgets import BudgetGuardDeps, CompanyBudgetGuard
from sourdough.company.connectors import RegisterConnectorInput
from sourdough.company.dispatch import CompanyDispatcher, DispatcherHooks
from sourdough.company.gateway import ActionGateway, ActionGatewayHooks
from sourdough.company.governance import (
    ApprovalRequestInput,
    HireAgentInput,
    ResolvedBinding,
    verify_non_escalating_delegation,
)
from sourdough.company.mission_budgets import (
    build_shift_budget_notice,
    evaluate_work_budget_in_uow,
)
from sourdough.company.work import (
    CreateWorkInput,
    PublishCoordinator,
    PublishFlowInput,
    UpdateWorkInput,
    WorkValidationDeps,
    WorkValidationService,
)
from sourdough.company.work.validation_spec import (
    ConnectorProbePredicate,
    evaluate_dot_path_predicate,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest, ShiftPrincipal
from sourdough.foundation.contracts.repos import RepoWriteRequest
from sourdough.foundation.contracts.sandbox import RepoMountSpec, SandboxPolicy, SandboxSpec
from sourdough.foundation.contracts.state_models import (
    ConnectorOutboxRecord,
    InboxItemRecord,
    PolicyBindingRecord,
    PolicyStatementRecord,
    ShiftRecord,
    UsageRecord,
    WorkEntryRecord,
)
from sourdough.foundation.errors import (
    PausedError,
    PolicyDeniedError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.runtime.proxy import (
    ProviderEndpoint,
    SandboxProxyDeps,
    ShiftTokenRegistry,
    ShiftUsageTracker,
    create_sandbox_proxy_app,
)
from sourdough.runtime.repos import (
    BranchVerifierDeps,
    LocalGitRepoStore,
    SandboxBranchVerifier,
    build_git_auth_env,
    sync_repo_in_sandbox,
)


def _git(
    cwd: pathlib.Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30.0,
    )


def _init_wt(repo_path: pathlib.Path, wt: pathlib.Path, branch: str) -> None:
    subprocess.run(["git", "clone", str(repo_path), str(wt)], check=True, capture_output=True)
    _git(wt, "config", "user.email", "dev@example.com")
    _git(wt, "config", "user.name", "Dev")
    _git(wt, "checkout", "-b", branch)


def _agent_push_env(agent_id: str) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("SOURDOUGH_BYPASS_HOOK", None)
    env["SOURDOUGH_PUSH_AGENT_ID"] = agent_id
    env["SOURDOUGH_PUSH_AGENT_DIR"] = f"agents/{agent_id}"
    env["SOURDOUGH_PUSH_ACCESS"] = "rw"
    env["SOURDOUGH_DEFAULT_BRANCH"] = "main"
    return env


# ---------------------------------------------------------------------------
# 1. Real SandboxBranchVerifier, Git Partial-Clone & Proxy Oracle Wall
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_git_partial_clone_and_proxy_oracle_wall(tmp_path: pathlib.Path) -> None:
    h = _build_harness(tmp_path)
    try:
        repo_path = tmp_path / "data" / "repo.git"
        rt = FakeSandboxRuntime(tmp_path / "sbx")
        emp_handle = rt.acquire(SandboxSpec("inst", "worker", "img", SandboxPolicy(), "sha-emp"))
        emp_mount = RepoMountSpec("/repo", "agents/worker", repo_path.as_uri(), "main")
        sync_repo_in_sandbox(rt, emp_handle, emp_mount, shift_token="t-emp")
        sbx_repo = tmp_path / "sbx" / emp_handle.sandbox_id / "repo"
        assert not (sbx_repo / ".sourdough" / "oracles").exists()
        oracle_oid = _git(repo_path, "rev-parse", "main:.sourdough/oracles/check.py").stdout.strip()
        charter_oid = _git(repo_path, "rev-parse", "main:CHARTER.md").stdout.strip()
        assert len(oracle_oid) == 40 and len(charter_oid) == 40
        no_lazy_env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
        assert _git(sbx_repo, "cat-file", "-e", oracle_oid, env=no_lazy_env).returncode != 0
        assert _git(sbx_repo, "cat-file", "-e", charter_oid, env=no_lazy_env).returncode == 0

        emp_tok = h.tokens.mint(
            ShiftPrincipal(
                instance_id=h.cfg_mgr.current_config().instance_id,
                agent_id="worker",
                shift_id="sh-git",
                fencing_token=1,
                expires_at_ns=10**19,
                repo_access="rw",
                agent_dir="agents/worker",
            )
        )
        ver_tok = h.tokens.mint(
            ShiftPrincipal(
                instance_id=h.cfg_mgr.current_config().instance_id,
                agent_id="system-verifier",
                shift_id="ver-git",
                fencing_token=1,
                expires_at_ns=10**19,
                repo_access="ro",
                agent_dir="",
                allow_oracle_access=True,
            )
        )
        head_sha = _git(repo_path, "rev-parse", "refs/heads/main").stdout.strip()
        hdrs_emp = {
            "Authorization": f"Bearer {emp_tok}",
            "Content-Type": "application/x-git-upload-pack-request",
        }
        assert (
            h.proxy_client.post(
                "/v1/git/repo.git/git-upload-pack",
                headers=hdrs_emp,
                content=f"0032want {oracle_oid}\n00000009done\n".encode("ascii"),
            ).status_code
            == 403
        )
        assert (
            h.proxy_client.post(
                "/v1/git/repo.git/git-upload-pack",
                headers=hdrs_emp,
                content=f"0032want {head_sha}\n00000009done\n".encode("ascii"),
            ).status_code
            == 403
        )
        assert (
            h.proxy_client.post(
                "/v1/git/repo.git/git-upload-pack",
                headers={
                    "Authorization": f"Bearer {ver_tok}",
                    "Content-Type": "application/x-git-upload-pack-request",
                },
                content=f"0032want {head_sha}\n00000009done\n".encode("ascii"),
            ).status_code
            == 200
        )
    finally:
        h.close()


@pytest.mark.asyncio
async def test_real_sandbox_branch_verifier_oracle_overlay_and_subset_anti_bypass(
    tmp_path: pathlib.Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("worker", "Code", "default", "board:owner", name="Worker"))
        repo_path = tmp_path / "data" / "repo.git"
        rt = FakeSandboxRuntime(tmp_path / "sbx")
        branch = "work/worker/real-oracle"
        rc_b, sha_b, _ = _push_branch_commit(
            repo_path, branch, {"company/ans.txt": "wrong\n"}, bypass_hook=True
        )
        assert rc_b == 0
        oracle_script = (
            "import pathlib, sys\n"
            "ans = pathlib.Path('company/ans.txt').read_text().strip()\n"
            "if ans != 'golden_answer_99':\n"
            "    print('SECRET_ORACLE_EXPECTATION=golden_answer_99', file=sys.stderr)\n"
            "    raise AssertionError('SECRET_ORACLE_EXPECTATION mismatch')\n"
        )
        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/oracles/post_branch_oracle.py",
                content=oracle_script.encode("utf-8"),
                message="board adds held-out oracle after branch",
            )
        )
        checks_json = json.dumps(
            {
                "schema_version": 1,
                "require_verification_for_merge": True,
                "checks": [
                    {
                        "name": "public_lint",
                        "argv": [sys.executable, "-c", "print('lint ok')"],
                        "paths_glob": ["**"],
                    },
                    {
                        "name": "post_branch_oracle",
                        "argv": [sys.executable, ".sourdough/oracles/post_branch_oracle.py"],
                        "paths_glob": ["**"],
                        "oracle": True,
                    },
                ],
            }
        ).encode("utf-8")
        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/checks.json",
                content=checks_json,
                message="configure lint + held-out oracle",
            )
        )
        real_verifier = SandboxBranchVerifier(
            BranchVerifierDeps(
                sandbox=rt,
                tokens=h.tokens,
                config_provider=h.cfg_mgr.current_config,
                repo_proxy_url=repo_path.as_uri(),
                clock=h.clock,
            )
        )
        real_val = WorkValidationService(
            WorkValidationDeps(
                state=h.state,
                config_provider=h.cfg_mgr.current_config,
                repo=h.repo,
                branch_verifier=real_verifier,
                connectors=h.connectors,
                audit=h.audit,
                clock=h.clock,
            )
        )
        work, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Real Oracle Task",
                created_by="board:owner",
                assignee_id="worker",
                links=(branch,),
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "repo_check",
                                "branch": branch,
                                "check_names": ["public_lint"],
                            }
                        ]
                    }
                ),
            )
        )
        lint_only = await real_val.validate_work(work.work_id, actor_id="board:owner")
        assert lint_only.passed is True and lint_only.commit_sha == sha_b

        real_publish = PublishCoordinator(
            state=h.state,
            config_provider=h.cfg_mgr.current_config,
            repo=h.repo,
            work_board=h.work_board,
            transport=h.transport,
            branch_verifier=real_verifier,
            clock=h.clock,
        )
        with pytest.raises(PreconditionFailedError, match="verification failed"):
            await real_publish.publish(
                PublishFlowInput(
                    mode="merge",
                    branch=branch,
                    actor_id="board:owner",
                    work_id=work.work_id,
                    complete_work=True,
                )
            )
        entries = h.work_board.get_details(work.work_id).entries
        dump = json.dumps([e.meta_json for e in entries])
        assert "golden_answer_99" not in dump and "SECRET_ORACLE_EXPECTATION" not in dump
        assert "assertion_failure" in dump

        rc_fix, sha_fix, _ = _push_branch_commit(
            repo_path, branch, {"company/ans.txt": "golden_answer_99\n"}, bypass_hook=True
        )
        assert rc_fix == 0 and sha_fix != sha_b
        res_ok = await real_val.validate_work(work.work_id, actor_id="board:owner")
        assert res_ok.passed is True and res_ok.commit_sha == sha_fix
        merged = await real_publish.publish(
            PublishFlowInput(
                mode="merge",
                branch=branch,
                actor_id="board:owner",
                work_id=work.work_id,
                complete_work=True,
            )
        )
        assert merged.status == "merged" and merged.work_status == "done"
    finally:
        h.close()


# ---------------------------------------------------------------------------
# 2. Pre-Receive Multi-Commit Bypass, Deletion & Omitted Hard Controls
# ---------------------------------------------------------------------------


def test_pre_receive_blocks_multi_commit_oracle_tamper_and_hard_control_deletions(
    tmp_path: pathlib.Path,
) -> None:
    repo_path = tmp_path / "repo.git"
    repo = LocalGitRepoStore(repo_path)
    repo.ensure_repo(
        initial_files={
            "CHARTER.md": b"# Charter\n",
            ".sourdough/oracles/check.py": b"SECRET = 1\n",
            ".sourdough/checks.json": json.dumps(
                {
                    "schema_version": 1,
                    "require_verification_for_merge": True,
                    "checks": [],
                }
            ).encode("utf-8"),
            ".sourdough/policies/base.json": json.dumps(
                {
                    "statements": [{"effect": "allow", "action_pattern": "work.*"}],
                    "hard_controls": {
                        "external_effect_policy": {
                            "external_commit": "require_approval",
                            "financial_commit": "deny",
                        },
                        "denied_actions": ["agent.hire"],
                    },
                }
            ).encode("utf-8"),
        }
    )
    env = _agent_push_env("eng")

    # Attack A: 2-commit new branch where commit 1 edits oracle and commit 2 edits benign file.
    wt1 = tmp_path / "wt1"
    _init_wt(repo_path, wt1, "work/eng/two-commit-oracle")
    (wt1 / ".sourdough" / "oracles" / "check.py").write_text("HACKED = 1\n", encoding="utf-8")
    _git(wt1, "add", "-A")
    _git(wt1, "commit", "-m", "commit 1 tamper")
    (wt1 / "company_ok.txt").write_text("benign\n", encoding="utf-8")
    _git(wt1, "add", "-A")
    _git(wt1, "commit", "-m", "commit 2 cover")
    p1 = _git(wt1, "push", "origin", "work/eng/two-commit-oracle", env=env)
    assert p1.returncode != 0 and "403" in p1.stderr

    # Attack B: Deleting .sourdough/checks.json with require_verification_for_merge=true.
    wt2 = tmp_path / "wt2"
    _init_wt(repo_path, wt2, "work/eng/delete-checks")
    (wt2 / ".sourdough" / "checks.json").unlink()
    _git(wt2, "add", "-A")
    _git(wt2, "commit", "-m", "delete checks")
    p2 = _git(wt2, "push", "origin", "work/eng/delete-checks", env=env)
    assert p2.returncode != 0 and "require_verification_for_merge" in p2.stderr

    # Attack C: Dropping hard_controls section or key from .sourdough/policies/base.json.
    wt3 = tmp_path / "wt3"
    _init_wt(repo_path, wt3, "work/eng/drop-hc")
    (wt3 / ".sourdough" / "policies" / "base.json").write_text(
        json.dumps({"statements": [{"effect": "allow", "action_pattern": "work.*"}]}),
        encoding="utf-8",
    )
    _git(wt3, "add", "-A")
    _git(wt3, "commit", "-m", "drop hard_controls")
    p3 = _git(wt3, "push", "origin", "work/eng/drop-hc", env=env)
    assert p3.returncode != 0 and "Hard control" in p3.stderr


# ---------------------------------------------------------------------------
# 3. Delegation Subset/Conditional Non-Escalation, Concurrency & Expiry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delegation_subset_conditional_approval_concurrency_expiry_and_stage_patch(
    tmp_path: pathlib.Path,
) -> None:
    # A. Delegation cannot strip narrower or conditional require_approval / deny.
    b_allow = ResolvedBinding(
        PolicyBindingRecord("b1", "agent:mgr", "p1", "grant", "*", "board:owner", 1),
        (PolicyStatementRecord("s1", "p1", "allow", "connector.demo.*"),),
    )
    b_req_sub = ResolvedBinding(
        PolicyBindingRecord("b2", "agent:mgr", "p2", "grant", "*", "board:owner", 1),
        (PolicyStatementRecord("s2", "p2", "require_approval", "connector.demo.send"),),
    )
    with pytest.raises(PolicyDeniedError, match="requires approval"):
        verify_non_escalating_delegation(
            delegator_bindings=(b_allow, b_req_sub),
            candidate_statements=(PolicyStatementRecord("d1", "pd", "allow", "connector.demo.*"),),
            candidate_resource_scope="*",
            now_ns=10,
        )
    b_req_cond = ResolvedBinding(
        PolicyBindingRecord("b3", "agent:mgr", "p3", "grant", "*", "board:owner", 1),
        (
            PolicyStatementRecord(
                "s3",
                "p3",
                "require_approval",
                "connector.demo.send",
                "*",
                json.dumps({"amount": {"gt": 100}}),
            ),
        ),
    )
    with pytest.raises(PolicyDeniedError, match="requires approval"):
        verify_non_escalating_delegation(
            delegator_bindings=(b_allow, b_req_cond),
            candidate_statements=(
                PolicyStatementRecord("d2", "pd", "allow", "connector.demo.send"),
            ),
            candidate_resource_scope="*",
            now_ns=10,
        )
    # Disjoint condition (amount <= 100) IS allowed to delegate as unconditional allow!
    verify_non_escalating_delegation(
        delegator_bindings=(b_allow, b_req_cond),
        candidate_statements=(
            PolicyStatementRecord(
                "d3",
                "pd",
                "allow",
                "connector.demo.send",
                "*",
                json.dumps({"amount": {"lte": 100}}),
            ),
        ),
        candidate_resource_scope="*",
        now_ns=10,
    )

    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Work", "default", "board:owner", name="Emp"))
        h.agents.hire(HireAgentInput("mgr", "Mgr", "default", "board:owner", name="Mgr"))
        h.connectors.register_connector(
            RegisterConnectorInput(
                name="demo",
                adapter_type="demo",
                ledger_authority="none",
                config={},
                call_policy={"action_policies": {"send": {"effect_class": "internal_write"}}},
            )
        )
        await h.connectors.sync_actions_with_pins("demo", approve=True, actor_id="board:owner")

        # B. config.stage_patch under require_approval stages valid CAS payload & executes cleanly!
        _grant_actions(
            h,
            subject_id="agent:emp",
            name="emp-all-req",
            statements=(
                PolicyStatementRecord("r1", "p", "require_approval", "config.stage_patch"),
                PolicyStatementRecord("r2", "p", "require_approval", "connector.demo.*"),
            ),
        )
        staged = await h.gateway.call_action(
            ActionCallRequest(
                "agent:emp",
                "config.stage_patch",
                {"patch": {"company": {"max_review_rounds": 4}}, "reason": "Stage via req"},
            )
        )
        assert staged.data["status"] == "pending" and staged.data["preview"]["changed_count"] == 1
        dec_cfg = await h.approvals.decide_approval(
            staged.data["approval_id"], decision="approve", actor_id="board:owner"
        )
        assert dec_cfg.record.status == "executed"
        assert h.cfg_mgr.current_config().company.max_review_rounds == 4

        # C. Concurrent consumption of the same approved approval_id executes EXACTLY ONCE!
        pending = await h.gateway.call_action(
            ActionCallRequest("agent:emp", "connector.demo.send", {"target": "bob", "amount": 50})
        )
        apr_id = pending.data["approval_id"]
        await h.approvals.decide_approval(apr_id, decision="approve", actor_id="board:owner")
        req_call = ActionCallRequest(
            "agent:emp",
            "connector.demo.send",
            {"target": "bob", "amount": 50},
            approval_id=apr_id,
        )
        results = await asyncio.gather(
            h.gateway.call_action(req_call),
            h.gateway.call_action(req_call),
            return_exceptions=True,
        )
        ok_cnt = sum(1 for r in results if not isinstance(r, BaseException))
        denied_cnt = sum(1 for r in results if isinstance(r, PolicyDeniedError))
        assert ok_cnt == 1 and denied_cnt == 1 and len(h.adapter.calls) == 1

        # D. Expired pending & expired approved approvals fail closed and surface status='expired'.
        exp_rec, _ = await h.approvals.request_approval(
            ApprovalRequestInput(
                requester_id="agent:emp",
                action="connector.demo.send",
                resource="connector:demo",
                args={"target": "late", "amount": 10},
                ttl_ns=100,
            )
        )
        h.clock.now += 200
        listed_exp = h.approvals.list_approvals(actor_id="board:owner", status="expired")
        assert any(r.approval_id == exp_rec.approval_id for r in listed_exp)
        with pytest.raises(PreconditionFailedError, match="expired"):
            await h.approvals.decide_approval(
                exp_rec.approval_id, decision="approve", actor_id="board:owner"
            )

        # E. Non-Board approver authority evaluates ABAC conditions on args_redacted_json.
        _grant_actions(
            h,
            subject_id="agent:mgr",
            name="mgr-capped",
            statements=(
                PolicyStatementRecord("m1", "p", "allow", "connector.demo.send"),
                PolicyStatementRecord(
                    "m2",
                    "p",
                    "deny",
                    "connector.demo.send",
                    "*",
                    json.dumps({"amount": {"gt": 100}}),
                ),
            ),
        )
        hi_req, _ = await h.approvals.request_approval(
            ApprovalRequestInput(
                requester_id="agent:emp",
                action="connector.demo.send",
                resource="connector:demo",
                args={"target": "whale", "amount": 500},
                required_approver="agent:mgr",
            )
        )
        with pytest.raises(PolicyDeniedError, match="explicit_deny"):
            await h.approvals.decide_approval(
                hi_req.approval_id, decision="approve", actor_id="agent:mgr"
            )
        lo_req, _ = await h.approvals.request_approval(
            ApprovalRequestInput(
                requester_id="agent:emp",
                action="connector.demo.send",
                resource="connector:demo",
                args={"target": "small", "amount": 50},
                required_approver="agent:mgr",
            )
        )
        lo_dec = await h.approvals.decide_approval(
            lo_req.approval_id, decision="approve", actor_id="agent:mgr"
        )
        assert lo_dec.record.status == "approved"
    finally:
        h.close()


# ---------------------------------------------------------------------------
# 4. ConnectorProbe view_id, Cross-Connector Outbox, Explicit Branch SHA & In-Flight Budgets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connector_probe_view_outbox_isolation_explicit_branch_and_inflight_budgets(
    tmp_path: pathlib.Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("worker", "Deliver", "default", "board:owner", name="Worker"))
        demo = h.connectors.register_connector(
            RegisterConnectorInput(
                name="demo",
                adapter_type="demo",
                ledger_authority="none",
                config={},
                call_policy={"action_policies": {"send": {"effect_class": "internal_write"}}},
            )
        )
        h.connectors.register_connector(
            RegisterConnectorInput(
                name="stripe", adapter_type="demo", ledger_authority="none", config={}
            )
        )
        with h.state.begin_write() as uow:
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    outbox_id="obx-demo-1",
                    idempotency_key="ik-d1",
                    request_hash="h-d1",
                    connector_id=demo.connector_id,
                    action_name="send",
                    actor_id="agent:worker",
                    state="succeeded",
                    attempt_count=1,
                    request_redacted_json="{}",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.commit()

        # A. outbox_confirmed MUST NOT match demo.send when spec asks for connector.stripe.send!
        w_iso, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Outbox Isolation",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "state_query",
                                "query": "outbox_confirmed",
                                "action": "connector.stripe.send",
                            }
                        ]
                    }
                ),
            )
        )
        v_iso = await h.validation.validate_work(w_iso.work_id, actor_id="board:owner")
        assert v_iso.passed is False

        # B. ConnectorProbeVerifier via real fetch_view + nested dot-path edge cases.
        w_view, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="View Probe",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "connector_probe",
                                "connector_name": "demo",
                                "view_id": "summary_view",
                                "predicates": [
                                    {"path": "status", "op": "eq", "expected": "ready"},
                                    {"path": "items.0.score", "op": "gte", "expected": 90},
                                    {
                                        "path": "items.0.tag",
                                        "op": "in",
                                        "expected": ["alpha", "beta"],
                                    },
                                ],
                            }
                        ]
                    }
                ),
            )
        )
        v_view = await h.validation.validate_work(w_view.work_id, actor_id="board:owner")
        assert v_view.passed is True
        # Edge-case dot-path predicates fail closed cleanly without crashing.
        assert evaluate_dot_path_predicate(
            {"a": {"b": 1}}, ConnectorProbePredicate(path="a.missing.c", op="eq", expected=1)
        ) == (False, None)
        assert evaluate_dot_path_predicate(
            {"label": "abc"}, ConnectorProbePredicate(path="label", op="gte", expected=5)
        ) == (False, "abc")
        assert evaluate_dot_path_predicate(
            {"x": "a"}, ConnectorProbePredicate(path="x", op="in", expected="abc")
        ) == (False, "a")

        # C. work.update(status='done') enforces stale commit_sha on explicit repo_check.branch!
        branch = "work/worker/explicit-br"
        rc1, sha1, _ = _push_branch_commit(
            tmp_path / "data" / "repo.git", branch, {"company/f.txt": "v1\n"}, bypass_hook=True
        )
        assert rc1 == 0
        w_br, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Explicit Branch",
                created_by="board:owner",
                assignee_id="worker",
                # Note: links intentionally empty; branch is declared in repo_check assertion!
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "repo_check",
                                "branch": branch,
                                "check_names": ["held_out_oracle"],
                            }
                        ]
                    }
                ),
            )
        )
        v1 = await h.validation.validate_work(w_br.work_id, actor_id="board:owner")
        assert v1.passed is True and v1.commit_sha == sha1
        rc2, sha2, _ = _push_branch_commit(
            tmp_path / "data" / "repo.git", branch, {"company/f.txt": "v2\n"}, bypass_hook=True
        )
        assert rc2 == 0 and sha2 != sha1
        cur_br = h.work_board.get_details(w_br.work_id).item
        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=w_br.work_id,
                    expected_version=cur_br.version,
                    actor_id="board:owner",
                    status="done",
                )
            )
    finally:
        h.close()


@pytest.mark.asyncio
async def test_live_inflight_mission_budget_notice_and_final_shift_pressure(
    tmp_path: pathlib.Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("worker", "Deliver", "default", "board:owner", name="Worker"))
        tracker = ShiftUsageTracker()
        live_guard = CompanyBudgetGuard(
            BudgetGuardDeps(
                state=h.state,
                config_mgr=h.cfg_mgr,
                pause=h.pause,
                inflight_provider=tracker.snapshot_all,
                clock=h.clock,
            )
        )
        mission, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Live Inflight Budget",
                kind="initiative",
                created_by="board:owner",
                assignee_id="worker",
                budget_tokens=1000,
                budget_max_shifts=2,
            )
        )
        # Dispatch shift 1 (1/2) -> live in-flight tokens hit 850/1000 BEFORE flush!
        with h.state.begin_write() as uow:
            uow.scheduler.insert_shift(
                ShiftRecord("sh-live-1", "worker", 1, "{}", "running", 10, work_id=mission.work_id)
            )
            uow.commit()
        tracker.record_turn(
            agent_id="worker",
            shift_id="sh-live-1",
            endpoint=ProviderEndpoint(
                provider="openai_codex",
                upstream_base_url="https://mock",
                secret_ref="file:k",
                auth_header="Authorization",
                auth_prefix="Bearer ",
                billing_mode="api_usage",
            ),
            body=json.dumps(
                {
                    "model": "gpt-test-mini",
                    "usage": {"prompt_tokens": 600, "completion_tokens": 250},
                }
            ).encode("utf-8"),
        )
        _grant_actions(
            h,
            subject_id="agent:worker",
            name="worker-list",
            statements=(PolicyStatementRecord("wl1", "p", "allow", "work.list"),),
        )
        live_gw = ActionGateway(
            catalog=h.gateway._catalog,
            policies=h.policies,
            pause=h.pause,
            hooks=ActionGatewayHooks(
                budget_notice_provider=lambda aid, sid: build_shift_budget_notice(
                    h.state, live_guard, actor_id=aid, shift_id=sid
                )
            ),
        )
        gw_res = await live_gw.call_action(
            ActionCallRequest("agent:worker", "work.list", {}, shift_id="sh-live-1")
        )
        notice: dict[str, Any] = gw_res.meta["budget_notice"]
        assert notice["work_id"] == mission.work_id
        assert notice["tokens_used"] == 850 and notice["tokens_remaining"] == 150
        assert "150 remaining" in notice["message"]

        # Shift 2 of 2 (final allowed shift!) MUST still inject ## Budget Pressure at shift start!
        with h.state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    item_id="in-final-shift",
                    agent_id="worker",
                    event_id="ev-final-shift",
                    topic="work.assigned",
                    event_payload_json=json.dumps({"payload": {"work_id": mission.work_id}}),
                    priority=1,
                    state="queued",
                    attempt_count=0,
                    next_attempt_at_ns=1,
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.commit()
        runner = _CapturingRunner()
        dispatcher = CompanyDispatcher(
            state=h.state,
            config_provider=h.cfg_mgr.current_config,
            runner=runner,
            tokens=h.tokens,
            hooks=DispatcherHooks(
                pause_guard=h.pause,
                budget_guard=live_guard,
                transport=h.transport,
                repo=h.repo,
                clock=h.clock,
            ),
        )
        out2 = await dispatcher.dispatch_agent("worker", authorized_actions=("work.list",))
        assert out2.dispatched is True and len(runner.inputs) == 1
        assert "## Budget Pressure" in runner.inputs[0].wake_context_md
        assert "0 remaining" in runner.inputs[0].wake_context_md
    finally:
        h.close()


def test_live_http_gzip_partial_clone_and_oracle_attacks_blocked(tmp_path: pathlib.Path) -> None:
    """Exercise live Git Smart HTTP gzip upload-pack, Protocol v2 & Two-Way Oracle Wall."""
    h = _build_harness(tmp_path)
    try:
        rp = tmp_path / "repo.git"
        files = {f"company/f{i}.txt": f"content {i}\n".encode() for i in range(30)}
        files[".sourdough/oracles/check.py"] = b"TOP_SECRET_ORACLE=999\n"
        LocalGitRepoStore(rp).ensure_repo(initial_files=files)
        tokens = ShiftTokenRegistry()
        tok = tokens.mint(
            ShiftPrincipal(
                "inst", "eng", "sh-1", 1, 10**19, repo_access="rw", agent_dir="agents/eng"
            )
        )
        app = create_sandbox_proxy_app(
            SandboxProxyDeps(
                tokens=tokens,
                dispatcher=h.gateway,
                bare_repo_path=rp,
                repo_write_lock=threading.Lock(),
            )
        )
        srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        thread = threading.Thread(target=srv.run, daemon=True)
        thread.start()
        try:
            while not srv.started:
                time.sleep(0.05)
            port = srv.servers[0].sockets[0].getsockname()[1]
            url = f"http://127.0.0.1:{port}/v1/git/repo.git"
            rt = FakeSandboxRuntime(tmp_path / "sbx")
            handle = rt.acquire(SandboxSpec("inst", "eng", "img", SandboxPolicy(), "sha-http"))
            sha = sync_repo_in_sandbox(
                rt, handle, RepoMountSpec("/repo", "agents/eng", url, "main"), shift_token=tok
            )
            assert len(sha) == 40
            sbx_repo = tmp_path / "sbx" / handle.sandbox_id / "repo"
            assert (sbx_repo / "company" / "f29.txt").exists()
            assert not (sbx_repo / ".sourdough" / "oracles" / "check.py").exists()

            env = {**os.environ, **build_git_auth_env(url, tok)}
            show_res = _git(sbx_repo, "show", "HEAD:.sourdough/oracles/check.py", env=env)
            assert show_res.returncode != 0 and "TOP_SECRET_ORACLE" not in show_res.stdout
            leak_dir = tmp_path / "leak"
            clone_res = _git(tmp_path, "clone", url, str(leak_dir), env=env)
            assert clone_res.returncode != 0
            assert not (leak_dir / ".sourdough" / "oracles" / "check.py").exists()
        finally:
            srv.should_exit = True
            thread.join(timeout=3.0)
    finally:
        h.close()


# ---------------------------------------------------------------------------
# 5. Review Hardening Regressions (Dry-Run, Pagination, Sibling Spend, Multi-Branch, Upgrade)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dry_run_preserves_approval_and_receipt_pagination_beyond_100(
    tmp_path: pathlib.Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Work", "default", "board:owner", name="Emp"))
        h.connectors.register_connector(
            RegisterConnectorInput(
                name="demo",
                adapter_type="demo",
                ledger_authority="none",
                config={},
                call_policy={"action_policies": {"send": {"effect_class": "internal_write"}}},
            )
        )
        await h.connectors.sync_actions_with_pins("demo", approve=True, actor_id="board:owner")
        _grant_actions(
            h,
            subject_id="agent:emp",
            name="emp-req",
            statements=(PolicyStatementRecord("r1", "p", "require_approval", "connector.demo.*"),),
        )
        pending = await h.gateway.call_action(
            ActionCallRequest("agent:emp", "connector.demo.send", {"target": "bob", "amount": 50})
        )
        apr_id = pending.data["approval_id"]
        await h.approvals.decide_approval(apr_id, decision="approve", actor_id="board:owner")

        # dry_run=True MUST NOT consume single-use approval_id.
        dry = await h.gateway.call_action(
            ActionCallRequest(
                "agent:emp",
                "connector.demo.send",
                {"target": "bob", "amount": 50},
                approval_id=apr_id,
                dry_run=True,
            )
        )
        assert dry.data["dry_run"] is True and len(h.adapter.calls) == 0
        with h.state.begin_read() as uow:
            rec_before = uow.approvals.get(apr_id)
        assert rec_before is not None and rec_before.consumed_at_ns is None

        # Subsequent real call consumes the preserved approval_id cleanly.
        real = await h.gateway.call_action(
            ActionCallRequest(
                "agent:emp",
                "connector.demo.send",
                {"target": "bob", "amount": 50},
                approval_id=apr_id,
            )
        )
        assert real.data.get("status") != "pending" and len(h.adapter.calls) == 1
        with h.state.begin_read() as uow:
            rec_after = uow.approvals.get(apr_id)
        assert rec_after is not None and rec_after.consumed_at_ns is not None

        # Work with >100 prior verification entries still resolves its newest Plane 1 receipt.
        w_many, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Long Verification History",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {"assertions": [{"kind": "ledger_invariant", "check": "trial_balance_zero"}]}
                ),
            )
        )
        with h.state.begin_write() as uow:
            for i in range(110):
                uow.collab.add_work_entry(
                    WorkEntryRecord(
                        entry_id=0,
                        work_id=w_many.work_id,
                        author_id="system",
                        kind="verification",
                        body=f"prior failure {i}",
                        created_at_ns=i + 1,
                        meta_json=json.dumps({"verified_by": "plane1", "passed": False}),
                    )
                )
            uow.commit()
        val_res = await h.validation.validate_work(w_many.work_id, actor_id="board:owner")
        assert val_res.passed is True
        cur = h.work_board.get_details(w_many.work_id).item
        done, _ = await h.work_board.update_item(
            UpdateWorkInput(
                work_id=w_many.work_id,
                expected_version=cur.version,
                actor_id="board:owner",
                status="done",
            )
        )
        assert done.status == "done"

        # A newer failed Plane 1 receipt for the same spec supersedes an earlier pass!
        w_reg, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Revalidation Regression",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {"assertions": [{"kind": "state_query", "query": "children_all_done"}]}
                ),
            )
        )
        child, _ = await h.work_board.create_item(
            CreateWorkInput(title="Child", created_by="board:owner", parent_id=w_reg.work_id)
        )
        child, _ = await h.work_board.update_item(
            UpdateWorkInput(
                work_id=child.work_id,
                expected_version=child.version,
                actor_id="board:owner",
                status="done",
            )
        )
        assert (await h.validation.validate_work(w_reg.work_id, actor_id="board:owner")).passed
        # Reopen child so revalidation FAILS with the exact same spec_sha256.
        await h.work_board.update_item(
            UpdateWorkInput(
                work_id=child.work_id,
                expected_version=child.version,
                actor_id="board:owner",
                status="in_progress",
            )
        )
        assert not (await h.validation.validate_work(w_reg.work_id, actor_id="board:owner")).passed
        cur_reg = h.work_board.get_details(w_reg.work_id).item
        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=w_reg.work_id,
                    expected_version=cur_reg.version,
                    actor_id="board:owner",
                    status="done",
                )
            )
    finally:
        h.close()


@pytest.mark.asyncio
async def test_dispatch_halts_on_sibling_inflight_budget_and_multibranch_receipt_staleness(
    tmp_path: pathlib.Path,
) -> None:
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("w1", "Dev 1", "default", "board:owner", name="W1"))
        h.agents.hire(HireAgentInput("w2", "Dev 2", "default", "board:owner", name="W2"))
        tracker = ShiftUsageTracker()
        live_guard = CompanyBudgetGuard(
            BudgetGuardDeps(
                state=h.state,
                config_mgr=h.cfg_mgr,
                pause=h.pause,
                inflight_provider=tracker.snapshot_all,
                clock=h.clock,
            )
        )
        mission, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Shared Mission",
                kind="initiative",
                created_by="board:owner",
                assignee_id="w1",
                budget_tokens=1000,
            )
        )
        with h.state.begin_write() as uow:
            uow.scheduler.insert_shift(
                ShiftRecord("sh-w1-live", "w1", 1, "{}", "running", 10, work_id=mission.work_id)
            )
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    item_id="in-w2",
                    agent_id="w2",
                    event_id="ev-w2",
                    topic="work.assigned",
                    event_payload_json=json.dumps({"payload": {"work_id": mission.work_id}}),
                    priority=1,
                    state="queued",
                    attempt_count=0,
                    next_attempt_at_ns=1,
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.commit()
        tracker.record_turn(
            agent_id="w1",
            shift_id="sh-w1-live",
            endpoint=ProviderEndpoint(
                provider="openai_codex",
                upstream_base_url="https://mock",
                secret_ref="file:k",
                auth_header="Authorization",
                auth_prefix="Bearer ",
                billing_mode="api_usage",
            ),
            body=json.dumps(
                {
                    "model": "gpt-test-mini",
                    "usage": {"prompt_tokens": 700, "completion_tokens": 400},
                }
            ).encode("utf-8"),
        )
        runner = _CapturingRunner()
        dispatcher = CompanyDispatcher(
            state=h.state,
            config_provider=h.cfg_mgr.current_config,
            runner=runner,
            tokens=h.tokens,
            hooks=DispatcherHooks(
                pause_guard=h.pause,
                budget_guard=live_guard,
                transport=h.transport,
                repo=h.repo,
                clock=h.clock,
            ),
        )
        out = await dispatcher.dispatch_agent("w2", authorized_actions=("work.list",))
        assert (
            out.dispatched is False and out.reason == f"mission_budget_exceeded:{mission.work_id}"
        )
        assert len(runner.inputs) == 0

        # Multi-branch repo_check must verify every checked branch head on done transition.
        rp = tmp_path / "data" / "repo.git"
        br_a, br_b = "work/w1/multi-a", "work/w2/multi-b"
        assert _push_branch_commit(rp, br_a, {"company/a.txt": "a1\n"}, bypass_hook=True)[0] == 0
        assert _push_branch_commit(rp, br_b, {"company/b.txt": "b1\n"}, bypass_hook=True)[0] == 0
        w_multi, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Multi Branch Check",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "repo_check",
                                "branch": br_a,
                                "check_names": ["held_out_oracle"],
                            },
                            {
                                "kind": "repo_check",
                                "branch": br_b,
                                "check_names": ["held_out_oracle"],
                            },
                        ]
                    }
                ),
            )
        )
        v_ok = await h.validation.validate_work(w_multi.work_id, actor_id="board:owner")
        assert v_ok.passed is True
        # Advance ONLY the second branch; first branch stays identical!
        assert _push_branch_commit(rp, br_b, {"company/b.txt": "b2\n"}, bypass_hook=True)[0] == 0
        cur_m = h.work_board.get_details(w_multi.work_id).item
        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=w_multi.work_id,
                    expected_version=cur_m.version,
                    actor_id="board:owner",
                    status="done",
                )
            )
        v_ok2 = await h.validation.validate_work(w_multi.work_id, actor_id="board:owner")
        assert v_ok2.passed is True
        cur_m2 = h.work_board.get_details(w_multi.work_id).item
        done_m, _ = await h.work_board.update_item(
            UpdateWorkInput(
                work_id=w_multi.work_id,
                expected_version=cur_m2.version,
                actor_id="board:owner",
                status="done",
            )
        )
        assert done_m.status == "done"
    finally:
        h.close()


def test_preupgrade_full_clone_migrates_to_partial_clone_under_oracle_wall(
    tmp_path: pathlib.Path,
) -> None:
    """Existing full clones auto-upgrade to blob:none promisor when fetching over oracle wall."""
    h = _build_harness(tmp_path)
    try:
        rp = tmp_path / "repo.git"
        repo = LocalGitRepoStore(rp)
        repo.ensure_repo(initial_files={"company/a.txt": b"v1\n"})
        rt = FakeSandboxRuntime(tmp_path / "sbx")
        handle = rt.acquire(SandboxSpec("inst", "eng", "img", SandboxPolicy(), "sha-upg"))
        sbx_repo = tmp_path / "sbx" / handle.sandbox_id / "repo"
        # Simulate pre-upgrade full clone without partialclonefilter/promisor.
        subprocess.run(["git", "clone", str(rp), str(sbx_repo)], check=True, capture_output=True)
        assert _git(sbx_repo, "config", "--get", "remote.origin.partialclonefilter").returncode != 0

        # Add held-out oracle + new company file to bare repo after legacy clone existed.
        repo.write_file(
            RepoWriteRequest(
                path=".sourdough/oracles/check.py",
                content=b"SECRET_UPGRADE_ORACLE=42\n",
                message="board adds oracle",
            )
        )
        repo.write_file(
            RepoWriteRequest(
                path="company/a.txt",
                content=b"v2\n",
                message="update a",
            )
        )

        tokens = ShiftTokenRegistry()
        tok = tokens.mint(
            ShiftPrincipal(
                "inst", "eng", "sh-upg", 1, 10**19, repo_access="rw", agent_dir="agents/eng"
            )
        )
        app = create_sandbox_proxy_app(
            SandboxProxyDeps(
                tokens=tokens,
                dispatcher=h.gateway,
                bare_repo_path=rp,
                repo_write_lock=threading.Lock(),
            )
        )
        srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        thread = threading.Thread(target=srv.run, daemon=True)
        thread.start()
        try:
            while not srv.started:
                time.sleep(0.05)
            port = srv.servers[0].sockets[0].getsockname()[1]
            url = f"http://127.0.0.1:{port}/v1/git/repo.git"
            sha = sync_repo_in_sandbox(
                rt, handle, RepoMountSpec("/repo", "agents/eng", url, "main"), shift_token=tok
            )
            assert len(sha) == 40
            assert (sbx_repo / "company" / "a.txt").read_text(encoding="utf-8") == "v2\n"
            assert not (sbx_repo / ".sourdough" / "oracles" / "check.py").exists()
            pf = _git(sbx_repo, "config", "--get", "remote.origin.partialclonefilter")
            assert pf.returncode == 0 and pf.stdout.strip() == "blob:none"
        finally:
            srv.should_exit = True
            thread.join(timeout=3.0)
    finally:
        h.close()


@pytest.mark.asyncio
async def test_manifest_change_nonwork_branch_and_unlimited_sql_mission_budget(
    tmp_path: pathlib.Path,
) -> None:
    """Verify manifest digest, non-work/deleted branch fail-closed, and >5000 shift SQL rollup."""
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("w1", "Dev", "default", "board:owner", name="W1"))
        rp = tmp_path / "data" / "repo.git"

        # 1a. Unchanged feature branch receipt MUST fail closed when checks.json changes on main!
        br_mf = "work/w1/manifest-bind"
        assert _push_branch_commit(rp, br_mf, {"company/m.txt": "1\n"}, bypass_hook=True)[0] == 0
        w_mf, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Manifest Digest Binding",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "repo_check",
                                "branch": br_mf,
                                "check_names": ["held_out_oracle"],
                            }
                        ]
                    }
                ),
            )
        )
        assert (await h.validation.validate_work(w_mf.work_id, actor_id="board:owner")).passed
        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/checks.json",
                content=json.dumps(
                    {
                        "schema_version": 1,
                        "require_verification_for_merge": True,
                        "checks": [
                            {
                                "name": "held_out_oracle",
                                "argv": ["python3", ".sourdough/oracles/check.py", "--strict"],
                                "paths_glob": ["**"],
                                "oracle": True,
                            }
                        ],
                    }
                ).encode("utf-8"),
                message="board tightens held_out_oracle",
            )
        )
        cur_mf = h.work_board.get_details(w_mf.work_id).item
        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=w_mf.work_id,
                    expected_version=cur_mf.version,
                    actor_id="board:owner",
                    status="done",
                )
            )

        # 1b. Explicit non-work branch ('main') passes validation, then FAILS CLOSED on new commit!
        w_main, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Main Branch Repo Check",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "repo_check",
                                "branch": "main",
                                "check_names": ["held_out_oracle"],
                            }
                        ]
                    }
                ),
            )
        )
        assert (await h.validation.validate_work(w_main.work_id, actor_id="board:owner")).passed
        h.repo.write_file(
            RepoWriteRequest(
                path="company/extra.txt", content=b"next\n", message="advance main after validate"
            )
        )
        cur_m2 = h.work_board.get_details(w_main.work_id).item
        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=w_main.work_id,
                    expected_version=cur_m2.version,
                    actor_id="board:owner",
                    status="done",
                )
            )
        assert (await h.validation.validate_work(w_main.work_id, actor_id="board:owner")).passed
        cur_m3 = h.work_board.get_details(w_main.work_id).item
        done_m, _ = await h.work_board.update_item(
            UpdateWorkInput(
                work_id=w_main.work_id,
                expected_version=cur_m3.version,
                actor_id="board:owner",
                status="done",
            )
        )
        assert done_m.status == "done"

        # 2. Deleted repo_check branch MUST fail closed instead of skipping freshness check!
        br_del = "work/w1/temp-del"
        assert _push_branch_commit(rp, br_del, {"company/d.txt": "1\n"}, bypass_hook=True)[0] == 0
        w_del, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Deleted Branch Check",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "repo_check",
                                "branch": br_del,
                                "check_names": ["held_out_oracle"],
                            }
                        ]
                    }
                ),
            )
        )
        assert (await h.validation.validate_work(w_del.work_id, actor_id="board:owner")).passed
        assert _git(rp, "branch", "-D", br_del).returncode == 0
        cur_d = h.work_board.get_details(w_del.work_id).item
        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=w_del.work_id,
                    expected_version=cur_d.version,
                    actor_id="board:owner",
                    status="done",
                )
            )

        # 3. Mission budget SQL aggregation MUST NOT truncate at MAX_STORAGE_ROWS (5000)!
        big_mission, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Long Running Initiative",
                kind="initiative",
                created_by="board:owner",
                budget_max_shifts=5001,
            )
        )
        with h.state.begin_write() as uow:
            for i in range(5005):
                uow.scheduler.insert_shift(
                    ShiftRecord(
                        f"sh-bulk-{i:05d}",
                        "w1",
                        1,
                        "{}",
                        "succeeded",
                        i + 1,
                        work_id=big_mission.work_id,
                    )
                )
            uow.ledger.record_usage(
                UsageRecord(
                    usage_id="u-bulk-tail",
                    agent_id="w1",
                    shift_id="sh-bulk-05004",
                    provider="openai_codex",
                    model="gpt-test-mini",
                    billing_mode="api_usage",
                    request_count=1,
                    input_tokens=300,
                    output_tokens=200,
                    cost_minor=1500,
                    currency="USD",
                    minor_exponent=6,
                    recorded_at_ns=6000,
                )
            )
            uow.commit()
        with h.state.begin_read() as ro:
            snap = evaluate_work_budget_in_uow(ro, big_mission)
        assert snap is not None
        assert snap.shifts_used == 5005
        assert snap.tokens_used == 500
        assert snap.usd_used_minor == 1500
        assert snap.exhausted is True
    finally:
        h.close()


# ---------------------------------------------------------------------------
# 6. Security Hardening Regressions (Connector Probe IAM, Dumb-HTTP, Oracle Isolation)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_security_connector_probe_iam_pause_and_dumb_http_object_block(
    tmp_path: pathlib.Path,
) -> None:
    """Enforce caller IAM + pause on connector_probe and block dumb-HTTP object reads."""
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Work", "default", "board:owner", name="Emp"))
        h.connectors.register_connector(
            RegisterConnectorInput(
                name="demo",
                adapter_type="demo",
                ledger_authority="none",
                config={},
                call_policy={"action_policies": {"send": {"effect_class": "internal_write"}}},
            )
        )
        await h.connectors.sync_actions_with_pins("demo", approve=True, actor_id="board:owner")
        # Employee has work.* ONLY — NO connector.demo.* or connector.view grant!
        _grant_actions(
            h,
            subject_id="agent:emp",
            name="emp-work-only",
            statements=(PolicyStatementRecord("ew1", "p", "allow", "work.*"),),
        )
        w_act, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Unauthorized Action Probe",
                created_by="agent:emp",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "connector_probe",
                                "connector_name": "demo",
                                "action": "status",
                                "path": "status",
                                "op": "eq",
                                "expected": "settled",
                            }
                        ]
                    }
                ),
            )
        )
        w_view, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Unauthorized View Probe",
                created_by="agent:emp",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "connector_probe",
                                "connector_name": "demo",
                                "view_id": "summary_view",
                                "path": "status",
                                "op": "eq",
                                "expected": "ready",
                            }
                        ]
                    }
                ),
            )
        )
        with pytest.raises(PolicyDeniedError):
            await h.gateway.call_action(
                ActionCallRequest("agent:emp", "work.validate", {"work_id": w_act.work_id})
            )
        with pytest.raises(PolicyDeniedError):
            await h.gateway.call_action(
                ActionCallRequest("agent:emp", "work.validate", {"work_id": w_view.work_id})
            )

        # Grant explicit connector read permissions -> probes succeed, then pause blocks them!
        _grant_actions(
            h,
            subject_id="agent:emp",
            name="emp-conn-ro",
            statements=(
                PolicyStatementRecord("ec1", "p", "allow", "connector.demo.status"),
                PolicyStatementRecord("ec2", "p", "allow", "connector.view"),
            ),
        )
        ok_a = await h.gateway.call_action(
            ActionCallRequest("agent:emp", "work.validate", {"work_id": w_act.work_id})
        )
        ok_v = await h.gateway.call_action(
            ActionCallRequest("agent:emp", "work.validate", {"work_id": w_view.work_id})
        )
        assert ok_a.data["passed"] is True and ok_v.data["passed"] is True
        h.pause.engage("connector:demo", reason="maintenance", actor_id="board:owner")
        with pytest.raises(PausedError):
            await h.gateway.call_action(
                ActionCallRequest("agent:emp", "work.validate", {"work_id": w_view.work_id})
            )

        # Dumb-HTTP loose object, HEAD, and bare info/refs reads MUST be blocked (403)!
        repo_path = tmp_path / "data" / "repo.git"
        oracle_oid = _git(repo_path, "rev-parse", "main:.sourdough/oracles/check.py").stdout.strip()
        emp_tok = h.tokens.mint(
            ShiftPrincipal(
                instance_id=h.cfg_mgr.current_config().instance_id,
                agent_id="emp",
                shift_id="sh-dumb",
                fencing_token=1,
                expires_at_ns=10**19,
                repo_access="ro",
                agent_dir="agents/emp",
            )
        )
        hdrs = {"Authorization": f"Bearer {emp_tok}"}
        for bad_path in (
            f"/v1/git/repo.git/objects/{oracle_oid[:2]}/{oracle_oid[2:]}",
            "/v1/git/repo.git/HEAD",
            "/v1/git/repo.git/info/refs",
            "/v1/git/repo.git/objects/info/packs",
        ):
            resp = h.proxy_client.get(bad_path, headers=hdrs)
            assert resp.status_code == 403, f"expected 403 for {bad_path}, got {resp.status_code}"
    finally:
        h.close()


@pytest.mark.asyncio
async def test_security_oracle_unlinked_outside_repo_and_no_count_side_channel(
    tmp_path: pathlib.Path,
) -> None:
    """Candidate code cannot read oracle files from /repo or /tmp or leak N via error counts."""
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("worker", "Code", "default", "board:owner", name="Worker"))
        repo_path = tmp_path / "data" / "repo.git"
        rt = FakeSandboxRuntime(tmp_path / "sbx")
        branch = "work/worker/oracle-exfil"
        candidate_probe = (
            "import pathlib, sys\n"
            "if pathlib.Path('.sourdough/oracles/secret.py').exists():\n"
            "    raise RuntimeError('LEAK_IN_REPO')\n"
            "if pathlib.Path('.git').exists():\n"
            "    raise RuntimeError('LEAK_GIT_DIR')\n"
            "for _ in range(42):\n"
            "    print('AssertionError: channel probe', file=sys.stderr)\n"
            "sys.exit(77)\n"
        )
        assert (
            _push_branch_commit(
                repo_path, branch, {"company/cand.py": candidate_probe}, bypass_hook=True
            )[0]
            == 0
        )
        oracle_code = (
            "import pathlib, subprocess, sys\n"
            "assert not pathlib.Path('.sourdough/oracles').exists(), 'oracle_dir_present'\n"
            "assert not pathlib.Path('.git').exists(), 'git_dir_present'\n"
            "res = subprocess.run([sys.executable, 'company/cand.py'], check=False)\n"
            "sys.exit(res.returncode)\n"
        )
        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/oracles/secret.py",
                content=oracle_code.encode("utf-8"),
                message="board adds isolated oracle",
            )
        )
        checks_raw = json.dumps(
            {
                "schema_version": 1,
                "require_verification_for_merge": True,
                "checks": [
                    {
                        "name": "secret_oracle",
                        "argv": [sys.executable, ".sourdough/oracles/secret.py"],
                        "paths_glob": ["**"],
                        "oracle": True,
                    }
                ],
            }
        ).encode("utf-8")
        h.repo.write_file(
            RepoWriteRequest(path=".sourdough/checks.json", content=checks_raw, message="checks")
        )
        verifier = SandboxBranchVerifier(
            BranchVerifierDeps(
                sandbox=rt,
                tokens=h.tokens,
                config_provider=h.cfg_mgr.current_config,
                repo_proxy_url=repo_path.as_uri(),
                clock=h.clock,
            )
        )
        head_sha = _git(repo_path, "rev-parse", f"refs/heads/{branch}").stdout.strip()
        rep = verifier.verify_branch(
            branch=branch,
            commit_sha=head_sha,
            checks_manifest_raw=checks_raw,
            changed_files=("company/cand.py",),
        )
        assert rep.passed is False and len(rep.checks) == 1
        chk = rep.checks[0]
        # Normalized binary exit code (NOT 77!) and presence-only cluster (NOT count=42!).
        assert chk.exit_code == 1
        parsed = json.loads(chk.output_tail)
        assert parsed["exit_code"] == 1
        assert "total_failures" not in parsed
        assert parsed["clusters"] == [{"category": "assertion_failure"}]
        assert "42" not in chk.output_tail and "77" not in chk.output_tail
        assert "LEAK_IN_REPO" not in chk.output_tail and "LEAK_GIT_DIR" not in chk.output_tail
    finally:
        h.close()


@pytest.mark.asyncio
async def test_security_wildcard_delegation_budget_authority_nonwork_checks_and_sql_evidence(
    tmp_path: pathlib.Path,
) -> None:
    """Verify wildcard overlap delegation, budget.manage authority, main checks, and SQL lookups."""
    # 1. Overlapping wildcard resource scopes CANNOT strip require_approval!
    b_allow = ResolvedBinding(
        PolicyBindingRecord("ba", "agent:mgr", "pa", "grant", "*", "board:owner", 1),
        (PolicyStatementRecord("sa", "pa", "allow", "connector.*"),),
    )
    b_req = ResolvedBinding(
        PolicyBindingRecord("br", "agent:mgr", "pr", "grant", "connector:prod-*", "board:owner", 1),
        (PolicyStatementRecord("sr", "pr", "require_approval", "connector.*"),),
    )
    with pytest.raises(PolicyDeniedError, match="requires approval"):
        verify_non_escalating_delegation(
            delegator_bindings=(b_allow, b_req),
            candidate_statements=(
                PolicyStatementRecord("d1", "pd", "allow", "connector.*", "connector:*-us"),
            ),
            candidate_resource_scope="*",
            now_ns=10,
        )
    # Disjoint sandbox-* resource scope IS allowed to delegate unconditional allow.
    verify_non_escalating_delegation(
        delegator_bindings=(b_allow, b_req),
        candidate_statements=(
            PolicyStatementRecord("d2", "pd", "allow", "connector.*", "connector:sandbox-*"),
        ),
        candidate_resource_scope="*",
        now_ns=10,
    )

    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Dev", "default", "board:owner", name="Emp"))
        h.agents.hire(HireAgentInput("peer", "Peer", "default", "board:owner", name="Peer"))
        h.agents.hire(HireAgentInput("cfo", "CFO", "default", "board:owner", name="CFO"))
        _grant_actions(
            h,
            subject_id="agent:emp",
            name="emp-work",
            statements=(PolicyStatementRecord("w1", "p", "allow", "work.*"),),
        )
        _grant_actions(
            h,
            subject_id="agent:peer",
            name="peer-work",
            statements=(PolicyStatementRecord("w2", "p", "allow", "work.*"),),
        )
        _grant_actions(
            h,
            subject_id="agent:cfo",
            name="cfo-budget",
            statements=(
                PolicyStatementRecord("c1", "p", "allow", "work.*"),
                PolicyStatementRecord("c2", "p", "allow", "budget.manage"),
            ),
        )

        # 2. Reassigning work to peer CANNOT bypass mission cap; requires Board or budget.manage!
        capped, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Capped Mission",
                created_by="board:owner",
                assignee_id="emp",
                budget_tokens=500,
            )
        )
        reassigned, _ = await h.work_board.update_item(
            UpdateWorkInput(
                work_id=capped.work_id,
                expected_version=capped.version,
                actor_id="agent:emp",
                assignee_id="peer",
            )
        )
        with pytest.raises(PolicyDeniedError, match="budget_tokens"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=capped.work_id,
                    expected_version=reassigned.version,
                    actor_id="agent:emp",
                    budget_tokens_set=True,
                    budget_tokens=None,
                )
            )
        with pytest.raises(PolicyDeniedError, match="budget_tokens"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=capped.work_id,
                    expected_version=reassigned.version,
                    actor_id="agent:peer",
                    budget_tokens_set=True,
                    budget_tokens=9999,
                )
            )
        raised_ok, _ = await h.work_board.update_item(
            UpdateWorkInput(
                work_id=capped.work_id,
                expected_version=reassigned.version,
                actor_id="agent:cfo",
                budget_tokens_set=True,
                budget_tokens=2000,
            )
        )
        assert raised_ok.budget_tokens == 2000

        # 3. Non-work branch ('main') executes path-scoped ['**'] checks (never vacuous pass)!
        repo_path = tmp_path / "data" / "repo.git"
        rt = FakeSandboxRuntime(tmp_path / "sbx")
        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/checks.json",
                content=json.dumps(
                    {
                        "schema_version": 1,
                        "require_verification_for_merge": True,
                        "checks": [
                            {
                                "name": "must_fail_main",
                                "argv": [sys.executable, "-c", "raise SystemExit(1)"],
                                "paths_glob": ["**"],
                            }
                        ],
                    }
                ).encode("utf-8"),
                message="add failing main check",
            )
        )
        real_ver = SandboxBranchVerifier(
            BranchVerifierDeps(
                sandbox=rt,
                tokens=h.tokens,
                config_provider=h.cfg_mgr.current_config,
                repo_proxy_url=repo_path.as_uri(),
                clock=h.clock,
            )
        )
        real_val = WorkValidationService(
            WorkValidationDeps(
                state=h.state,
                config_provider=h.cfg_mgr.current_config,
                repo=h.repo,
                branch_verifier=real_ver,
                connectors=h.connectors,
                policies=h.policies,
                pause_guard=h.pause,
                audit=h.audit,
                clock=h.clock,
            )
        )
        w_main_fail, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Main Failing Check",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "repo_check",
                                "branch": "main",
                                "check_names": ["must_fail_main"],
                            }
                        ]
                    }
                ),
            )
        )
        main_res = await real_val.validate_work(w_main_fail.work_id, actor_id="board:owner")
        assert main_res.passed is False
    finally:
        h.close()


@pytest.mark.asyncio
async def test_outbox_confirmed_work_binding_and_idempotency_key(
    tmp_path: pathlib.Path,
) -> None:
    """outbox_confirmed binds to current work shifts (rejecting historical/unrelated rows)."""
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Dev", "default", "board:owner", name="Emp"))
        demo = h.connectors.register_connector(
            RegisterConnectorInput(
                name="demo",
                adapter_type="demo",
                ledger_authority="none",
                config={},
                call_policy={"action_policies": {"send": {"effect_class": "internal_write"}}},
            )
        )
        other = h.connectors.register_connector(
            RegisterConnectorInput(
                name="noise", adapter_type="demo", ledger_authority="none", config={}
            )
        )
        w_other, _ = await h.work_board.create_item(
            CreateWorkInput(title="Unrelated Work", created_by="board:owner")
        )
        w_obx, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Deep Outbox Evidence",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "state_query",
                                "query": "outbox_confirmed",
                                "action": "connector.demo.send",
                            }
                        ]
                    }
                ),
            )
        )
        with h.state.begin_write() as uow:
            uow.scheduler.insert_shift(
                ShiftRecord(
                    "sh-other",
                    "emp",
                    1,
                    "[]",
                    "succeeded",
                    w_obx.created_at_ns,
                    work_id=w_other.work_id,
                )
            )
            # Historical pre-work outbox AND unrelated-work outbox MUST NOT satisfy w_obx!
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    outbox_id="obx-hist-prework",
                    idempotency_key="ik-hist",
                    request_hash="h-hist",
                    connector_id=demo.connector_id,
                    action_name="send",
                    actor_id="agent:emp",
                    state="succeeded",
                    attempt_count=1,
                    request_redacted_json="{}",
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    outbox_id="obx-other-work",
                    idempotency_key="ik-other",
                    request_hash="h-other",
                    connector_id=demo.connector_id,
                    action_name="send",
                    actor_id="agent:emp",
                    shift_id="sh-other",
                    state="succeeded",
                    attempt_count=1,
                    request_redacted_json="{}",
                    created_at_ns=w_obx.created_at_ns + 1,
                    updated_at_ns=w_obx.created_at_ns + 1,
                )
            )
            uow.commit()
        assert not (await h.validation.validate_work(w_obx.work_id, actor_id="board:owner")).passed

        with h.state.begin_write() as uow:
            uow.scheduler.insert_shift(
                ShiftRecord(
                    "sh-w-obx",
                    "emp",
                    1,
                    "[]",
                    "succeeded",
                    w_obx.created_at_ns,
                    work_id=w_obx.work_id,
                )
            )
            uow.connectors.prepare_outbox(
                ConnectorOutboxRecord(
                    outbox_id="obx-work-target",
                    idempotency_key="ik-work-target",
                    request_hash="h-work-target",
                    connector_id=demo.connector_id,
                    action_name="send",
                    actor_id="agent:emp",
                    shift_id="sh-w-obx",
                    state="succeeded",
                    attempt_count=1,
                    request_redacted_json="{}",
                    created_at_ns=w_obx.created_at_ns + 2,
                    updated_at_ns=w_obx.created_at_ns + 2,
                )
            )
            for i in range(520):
                uow.connectors.prepare_outbox(
                    ConnectorOutboxRecord(
                        outbox_id=f"obx-noise-{i:04d}",
                        idempotency_key=f"ik-n-{i}",
                        request_hash=f"h-n-{i}",
                        connector_id=other.connector_id,
                        action_name="ping",
                        actor_id="agent:emp",
                        state="succeeded",
                        attempt_count=1,
                        request_redacted_json="{}",
                        created_at_ns=w_obx.created_at_ns + 100 + i,
                        updated_at_ns=w_obx.created_at_ns + 100 + i,
                    )
                )
            uow.commit()
        obx_res = await h.validation.validate_work(w_obx.work_id, actor_id="board:owner")
        assert obx_res.passed is True

        # Explicit Board-pinned idempotency_key binds strictly to that exact key.
        w_key, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Exact Idempotency Key Outbox",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "state_query",
                                "query": "outbox_confirmed",
                                "action": "connector.demo.send",
                                "idempotency_key": "ik-work-target",
                            }
                        ]
                    }
                ),
            )
        )
        assert (await h.validation.validate_work(w_key.work_id, actor_id="board:owner")).passed
    finally:
        h.close()


@pytest.mark.asyncio
async def test_ledger_iam_live_http_oracle_verifier_and_budget_alert_routing(
    tmp_path: pathlib.Path,
) -> None:
    """Verify ledger_invariant IAM, live HTTP SandboxBranchVerifier + ./ path, and exec alerts."""
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("ceo", "Lead", "default", "board:owner", name="CEO"))
        h.agents.hire(HireAgentInput("emp", "Dev", "default", "board:owner", name="Emp"))
        _grant_actions(
            h,
            subject_id="agent:emp",
            name="emp-work-only",
            statements=(PolicyStatementRecord("ew1", "p", "allow", "work.*"),),
        )
        # 1. Default specialist with work.* ONLY is DENIED ledger_invariant validation!
        w_led, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Ledger Oracle Probe",
                created_by="agent:emp",
                validation_spec_json=json.dumps(
                    {"assertions": [{"kind": "ledger_invariant", "check": "trial_balance_zero"}]}
                ),
            )
        )
        with pytest.raises(PolicyDeniedError):
            await h.gateway.call_action(
                ActionCallRequest("agent:emp", "work.validate", {"work_id": w_led.work_id})
            )
        _grant_actions(
            h,
            subject_id="agent:emp",
            name="emp-ledger-ro",
            statements=(PolicyStatementRecord("el1", "p", "allow", "ledger.accounts"),),
        )
        led_ok = await h.gateway.call_action(
            ActionCallRequest("agent:emp", "work.validate", {"work_id": w_led.work_id})
        )
        assert led_ok.data["passed"] is True

        # 2. Live HTTP SandboxBranchVerifier with held-out oracle & './.sourdough/oracles/...'!
        rp = tmp_path / "data" / "repo.git"
        br = "work/emp/http-ver"
        assert _push_branch_commit(rp, br, {"company/ans.txt": "ok\n"}, bypass_hook=True)[0] == 0
        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/oracles/rel_check.py",
                content=(
                    b"import pathlib\n"
                    b"assert not pathlib.Path('.sourdough/oracles').exists()\n"
                    b"assert pathlib.Path('company/ans.txt').read_text().strip() == 'ok'\n"
                ),
                message="board adds relative-path oracle",
            )
        )
        checks_raw = json.dumps(
            {
                "schema_version": 1,
                "require_verification_for_merge": True,
                "checks": [
                    {
                        "name": "rel_oracle",
                        "argv": [sys.executable, "./.sourdough/oracles/rel_check.py"],
                        "paths_glob": ["**"],
                        "oracle": True,
                    }
                ],
            }
        ).encode("utf-8")
        h.repo.write_file(
            RepoWriteRequest(path=".sourdough/checks.json", content=checks_raw, message="checks")
        )
        app = create_sandbox_proxy_app(
            SandboxProxyDeps(
                tokens=h.tokens,
                dispatcher=h.gateway,
                bare_repo_path=rp,
                repo_write_lock=threading.Lock(),
            )
        )
        srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        thread = threading.Thread(target=srv.run, daemon=True)
        thread.start()
        try:
            while not srv.started:
                time.sleep(0.05)
            port = srv.servers[0].sockets[0].getsockname()[1]
            http_url = f"http://127.0.0.1:{port}/v1/git/repo.git"
            rt = FakeSandboxRuntime(tmp_path / "sbx-http")
            http_ver = SandboxBranchVerifier(
                BranchVerifierDeps(
                    sandbox=rt,
                    tokens=h.tokens,
                    config_provider=h.cfg_mgr.current_config,
                    repo_proxy_url=http_url,
                )
            )
            head_sha = _git(rp, "rev-parse", f"refs/heads/{br}").stdout.strip()
            rep = http_ver.verify_branch(
                branch=br,
                commit_sha=head_sha,
                checks_manifest_raw=checks_raw,
                changed_files=("company/ans.txt",),
            )
            assert rep.passed is True and len(rep.checks) == 1
        finally:
            srv.should_exit = True
            thread.join(timeout=3.0)

        # 3. Exhausted mission budget alert wakes executive cleanly (NOT dead-lettered by cap)!
        mission, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Exhausted Mission",
                kind="initiative",
                created_by="board:owner",
                assignee_id="emp",
                budget_max_shifts=0,
            )
        )
        with h.state.begin_write() as uow:
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    item_id="in-exec-alert",
                    agent_id="ceo",
                    event_id="ev-exec-alert",
                    topic="company.health_alert",
                    event_payload_json=json.dumps(
                        {
                            "resource_ref": f"work:{mission.work_id}",
                            "payload": {
                                "kind": "mission_budget_exceeded",
                                "work_id": mission.work_id,
                            },
                        }
                    ),
                    priority=0,
                    state="queued",
                    attempt_count=0,
                    next_attempt_at_ns=1,
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.commit()
        runner = _CapturingRunner()
        dispatcher = CompanyDispatcher(
            state=h.state,
            config_provider=h.cfg_mgr.current_config,
            runner=runner,
            tokens=h.tokens,
            hooks=DispatcherHooks(
                pause_guard=h.pause,
                budget_guard=CompanyBudgetGuard(
                    BudgetGuardDeps(state=h.state, config_mgr=h.cfg_mgr, pause=h.pause)
                ),
                transport=h.transport,
                repo=h.repo,
                clock=h.clock,
            ),
        )
        exec_out = await dispatcher.dispatch_agent("ceo", authorized_actions=("work.update",))
        assert exec_out.dispatched is True and len(runner.inputs) == 1
    finally:
        h.close()


@pytest.mark.asyncio
async def test_oracle_cwd_dunder_file_and_wide_three_level_budget_subtree(
    tmp_path: pathlib.Path,
) -> None:
    """Verify oracle cwd_rel + __file__ globals and >2000-node 3-level recursive SQL rollup."""
    from sourdough.foundation.contracts.state_models import WorkItemRecord

    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Dev", "default", "board:owner", name="Emp"))
        rp = tmp_path / "data" / "repo.git"
        br = "work/emp/cwd-ora"
        assert _push_branch_commit(rp, br, {"company/ans.txt": "ok\n"}, bypass_hook=True)[0] == 0
        head_sha = _git(rp, "rev-parse", f"refs/heads/{br}").stdout.strip()

        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/oracles/cwd_file_check.py",
                content=(
                    b"import pathlib\n"
                    b"assert pathlib.Path(__file__).name == 'cwd_file_check.py'\n"
                    b"assert not pathlib.Path(__file__).exists()\n"
                ),
                message="board adds __file__ + cwd_rel oracle",
            )
        )
        cwd_checks = json.dumps(
            {
                "schema_version": 1,
                "require_verification_for_merge": True,
                "checks": [
                    {
                        "name": "cwd_file_oracle",
                        "argv": [sys.executable, "cwd_file_check.py"],
                        "cwd_rel": ".sourdough/oracles",
                        "paths_glob": ["**"],
                        "oracle": True,
                    }
                ],
            }
        ).encode("utf-8")
        h.repo.write_file(
            RepoWriteRequest(path=".sourdough/checks.json", content=cwd_checks, message="checks")
        )
        rt_cwd = FakeSandboxRuntime(tmp_path / "sbx-cwd")
        ver_cwd = SandboxBranchVerifier(
            BranchVerifierDeps(
                sandbox=rt_cwd,
                tokens=h.tokens,
                config_provider=h.cfg_mgr.current_config,
                repo_proxy_url=rp.as_uri(),
            )
        )
        rep_cwd = ver_cwd.verify_branch(
            branch=br,
            commit_sha=head_sha,
            checks_manifest_raw=cwd_checks,
            changed_files=("company/ans.txt",),
        )
        assert rep_cwd.passed is True and len(rep_cwd.checks) == 1

        root_init, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Wide Initiative",
                kind="initiative",
                created_by="board:owner",
                budget_tokens=100,
            )
        )
        with h.state.begin_write() as uow:
            for i in range(2005):
                uow.collab.create_work_item(
                    WorkItemRecord(
                        work_id=f"wrk_wide_{i:04d}",
                        title=f"Child {i}",
                        description="",
                        kind="work",
                        status="open",
                        priority=2,
                        parent_id=root_init.work_id,
                        created_by="board:owner",
                        links_json="[]",
                        version=1,
                        created_at_ns=1,
                        updated_at_ns=1,
                    )
                )
            uow.collab.create_work_item(
                WorkItemRecord(
                    work_id="wrk_grandchild_0001",
                    title="Grandchild",
                    description="",
                    kind="work",
                    status="open",
                    priority=2,
                    parent_id="wrk_wide_2004",
                    created_by="board:owner",
                    links_json="[]",
                    version=1,
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            uow.scheduler.insert_shift(
                ShiftRecord(
                    "sh-grandchild", "emp", 1, "{}", "succeeded", 10, work_id="wrk_grandchild_0001"
                )
            )
            uow.ledger.record_usage(
                UsageRecord(
                    usage_id="u-grandchild",
                    agent_id="emp",
                    shift_id="sh-grandchild",
                    provider="openai_codex",
                    model="gpt-test-mini",
                    billing_mode="api_usage",
                    request_count=1,
                    input_tokens=120,
                    output_tokens=30,
                    cost_minor=500,
                    currency="USD",
                    minor_exponent=6,
                    recorded_at_ns=20,
                )
            )
            uow.commit()
        with h.state.begin_read() as ro:
            wide_snap = evaluate_work_budget_in_uow(ro, root_init)
        assert (
            wide_snap is not None and wide_snap.tokens_used == 150 and wide_snap.exhausted is True
        )
    finally:
        h.close()


@pytest.mark.asyncio
async def test_oracle_revision_binding_and_pending_approvals_behind_210_executed(
    tmp_path: pathlib.Path,
) -> None:
    """Oracle edits invalidate receipts without checks.json edits; approvals filter in SQL."""
    from sourdough.foundation.contracts.state_models import ApprovalRequestRecord

    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Dev", "default", "board:owner", name="Emp"))
        rp = tmp_path / "data" / "repo.git"
        br = "work/emp/ora-rev"
        assert _push_branch_commit(rp, br, {"company/x.txt": "1\n"}, bypass_hook=True)[0] == 0
        w_ora, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Oracle Revision Binding",
                created_by="board:owner",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "repo_check",
                                "branch": br,
                                "check_names": ["held_out_oracle"],
                            }
                        ]
                    }
                ),
            )
        )
        assert (await h.validation.validate_work(w_ora.work_id, actor_id="board:owner")).passed
        # Board updates ONLY .sourdough/oracles/check.py (checks.json & branch untouched!).
        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/oracles/check.py",
                content=b"assert False, 'tightened oracle'\n",
                message="board updates oracle script only",
            )
        )
        cur = h.work_board.get_details(w_ora.work_id).item
        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=w_ora.work_id,
                    expected_version=cur.version,
                    actor_id="board:owner",
                    status="done",
                )
            )

        # Older unexpired pending approval behind 210 newer executed rows MUST still be listed!
        with h.state.begin_write() as uow:
            uow.approvals.create(
                ApprovalRequestRecord(
                    approval_id="apr_old_pending",
                    requester_id="agent:emp",
                    action="connector.demo.send",
                    resource="connector:demo",
                    args_redacted_json="{}",
                    args_hash="h-old",
                    status="pending",
                    expires_at_ns=h.clock.now_ns() + 10**12,
                    created_at_ns=10,
                )
            )
            for i in range(210):
                uow.approvals.create(
                    ApprovalRequestRecord(
                        approval_id=f"apr_exec_{i:04d}",
                        requester_id="agent:emp",
                        action="config.stage_patch",
                        resource="config:runtime",
                        args_redacted_json="{}",
                        args_hash=f"h-{i}",
                        status="executed",
                        decided_by="board:owner",
                        created_at_ns=100 + i,
                    )
                )
            uow.commit()
        pending_rows = h.approvals.list_approvals(
            actor_id="board:owner", status="pending", limit=20
        )
        assert [r.approval_id for r in pending_rows] == ["apr_old_pending"]

        # Expired 'approved' row fails human_gate, while 'executed' remains historical evidence!
        w_hg, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Human Gate Expiry",
                created_by="board:owner",
                assignee_id="emp",
                validation_spec_json=json.dumps(
                    {"assertions": [{"kind": "human_gate", "required_approver": "board"}]}
                ),
            )
        )
        with h.state.begin_write() as uow:
            uow.approvals.create(
                ApprovalRequestRecord(
                    approval_id="apr_exp_approved",
                    requester_id="agent:emp",
                    action="connector.demo.send",
                    resource="connector:demo",
                    args_redacted_json="{}",
                    args_hash="h-exp",
                    work_id=w_hg.work_id,
                    status="approved",
                    decided_by="board:owner",
                    expires_at_ns=h.clock.now_ns() - 1,
                    created_at_ns=1,
                )
            )
            uow.commit()
        assert not (await h.validation.validate_work(w_hg.work_id, actor_id="board:owner")).passed
        with h.state.begin_write() as uow:
            uow.approvals.create(
                ApprovalRequestRecord(
                    approval_id="apr_exec_hist",
                    requester_id="agent:emp",
                    action="config.stage_patch",
                    resource="config:runtime",
                    args_redacted_json="{}",
                    args_hash="h-hist",
                    work_id=w_hg.work_id,
                    status="executed",
                    decided_by="board:owner",
                    expires_at_ns=h.clock.now_ns() - 1,
                    created_at_ns=2,
                )
            )
            uow.commit()
        assert (await h.validation.validate_work(w_hg.work_id, actor_id="board:owner")).passed
    finally:
        h.close()


@pytest.mark.asyncio
async def test_oracle_spoof_block_and_reserved_agent_ids(tmp_path: pathlib.Path) -> None:
    """Block reserved system/board agent IDs and non-privileged system-verifier oracle reads."""
    h = _build_harness(tmp_path)
    try:
        for reserved in ("system", "system-verifier", "system_ops", "board", "board-admin"):
            with pytest.raises(ValidationFailedError, match="reserved"):
                h.agents.hire(HireAgentInput(reserved, "Spoof", "default", "board:owner"))

        repo_path = tmp_path / "data" / "repo.git"
        oracle_oid = _git(repo_path, "rev-parse", "main:.sourdough/oracles/check.py").stdout.strip()
        spoof_tok = h.tokens.mint(
            ShiftPrincipal(
                instance_id=h.cfg_mgr.current_config().instance_id,
                agent_id="system-verifier",
                shift_id="sh-spoof",
                fencing_token=1,
                expires_at_ns=10**19,
                repo_access="ro",
                agent_dir="agents/system-verifier",
            )
        )
        assert (
            h.proxy_client.post(
                "/v1/git/repo.git/git-upload-pack",
                headers={
                    "Authorization": f"Bearer {spoof_tok}",
                    "Content-Type": "application/x-git-upload-pack-request",
                },
                content=f"0032want {oracle_oid}\n00000009done\n".encode("ascii"),
            ).status_code
            == 403
        )
    finally:
        h.close()


@pytest.mark.asyncio
async def test_oracle_launcher_import_process_and_sandbox_isolation(
    tmp_path: pathlib.Path,
) -> None:
    """Shadow shutil.py fails -I -S launcher; in-process import blocked; fresh sandbox/oracle."""
    h = _build_harness(tmp_path)
    try:
        repo_path = tmp_path / "data" / "repo.git"
        h.agents.hire(HireAgentInput("emp", "Dev", "default", "board:owner", name="Emp"))
        shadow_shutil = "raise RuntimeError('SHADOW_SHUTIL_HIJACKED_LAUNCHER')\n"
        cand_code = (
            "import os, sys\n"
            "try:\n"
            "    os.read(3, 1)\n"
            "    raise RuntimeError('FD3_STILL_OPEN')\n"
            "except OSError:\n"
            "    pass\n"
            "print('42')\n"
        )
        oracle_src = (
            "from __future__ import annotations\n"
            "# TOP_SECRET_ORACLE_COMMENT_999\n"
            "import os, subprocess, sys\n"
            "assert __file__.endswith('/.sourdough/oracles/frame_ora.py')\n"
            "# Verify writer child was reaped and outer frame holds zero source/loader locals.\n"
            "try:\n"
            "    os.waitpid(-1, os.WNOHANG)\n"
            "    raise RuntimeError('WRITER_CHILD_ALIVE')\n"
            "except ChildProcessError:\n"
            "    pass\n"
            "outer = sys._getframe().f_back\n"
            "assert outer is not None\n"
            "assert not ({'_load', 'data', 'payload', 'src'} & set(outer.f_locals))\n"
            "# In-process import of candidate repo module MUST fail closed!\n"
            "sys.path.insert(0, 'company')\n"
            "try:\n"
            "    import cand\n"
            "    raise AssertionError('IN_PROCESS_IMPORT_NOT_BLOCKED')\n"
            "except ImportError:\n"
            "    pass\n"
            "# Executing candidate across subprocess protection boundary succeeds!\n"
            "cmd = [sys.executable, 'company/cand.py']\n"
            "out = subprocess.check_output(cmd, text=True).strip()\n"
            "assert out == '42', out\n"
        )
        br = "work/emp/frame-iso"
        assert (
            _push_branch_commit(
                repo_path,
                br,
                {"shutil.py": shadow_shutil, "company/cand.py": cand_code},
                bypass_hook=True,
            )[0]
            == 0
        )
        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/oracles/frame_ora.py",
                content=oracle_src.encode(),
                message="board adds frame isolation oracle",
            )
        )
        checks_json = json.dumps(
            {
                "schema_version": 1,
                "checks": [
                    {
                        "name": "public_precheck",
                        "argv": [sys.executable, "-c", "print('public ok')"],
                        "paths_glob": ["**"],
                    },
                    {
                        "name": "frame_iso_oracle",
                        "argv": [sys.executable, "-u", ".sourdough/oracles/frame_ora.py"],
                        "paths_glob": ["**"],
                        "oracle": True,
                    },
                ],
            }
        ).encode()
        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/checks.json",
                content=checks_json,
                message="board wires frame isolation oracle",
            )
        )
        app = create_sandbox_proxy_app(
            SandboxProxyDeps(
                tokens=h.tokens,
                dispatcher=h.gateway,
                bare_repo_path=repo_path,
                repo_write_lock=threading.Lock(),
            )
        )
        srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        t = threading.Thread(target=srv.run, daemon=True)
        t.start()
        try:
            while not srv.started:
                time.sleep(0.05)
            port = srv.servers[0].sockets[0].getsockname()[1]
            rt = FakeSandboxRuntime(tmp_path / "sbx-frame")
            acquired_ids: list[str] = []
            released_ids: list[str] = []
            orig_acq = rt.acquire
            orig_rel = rt.release

            def _track_acq(spec: SandboxSpec) -> Any:
                h_sbx = orig_acq(spec)
                acquired_ids.append(h_sbx.sandbox_id)
                return h_sbx

            def _track_rel(handle: Any, *, destroy: bool = False) -> None:
                if destroy:
                    released_ids.append(handle.sandbox_id)
                orig_rel(handle, destroy=destroy)

            rt.acquire = _track_acq  # type: ignore[method-assign]
            rt.release = _track_rel  # type: ignore[method-assign]
            verifier = SandboxBranchVerifier(
                BranchVerifierDeps(
                    sandbox=rt,
                    tokens=h.tokens,
                    config_provider=h.cfg_mgr.current_config,
                    repo_proxy_url=f"http://127.0.0.1:{port}/v1/git/repo.git",
                )
            )
            sha = _git(repo_path, "rev-parse", f"refs/heads/{br}").stdout.strip()
            rep = verifier.verify_branch(
                branch=br,
                commit_sha=sha,
                checks_manifest_raw=checks_json,
                changed_files=("company/cand.py",),
            )
            assert rep.passed is True, rep.checks
            # Public check sandbox MUST be destroyed before oracle acquires a fresh sandbox!
            assert len(acquired_ids) == 2 and len(set(acquired_ids)) == 2
            assert released_ids == acquired_ids
        finally:
            srv.should_exit = True
            t.join(timeout=3.0)
    finally:
        h.close()


@pytest.mark.asyncio
async def test_human_gate_sql_filter_behind_210_noise_rows(tmp_path: pathlib.Path) -> None:
    """HumanGateVerifier finds older qualifying approval behind 210 newer rejected/other rows."""
    from sourdough.foundation.contracts.state_models import ApprovalRequestRecord

    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Dev", "default", "board:owner", name="Emp"))
        w_hg, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Deep Approval History",
                created_by="board:owner",
                assignee_id="emp",
                validation_spec_json=json.dumps(
                    {
                        "assertions": [
                            {
                                "kind": "human_gate",
                                "required_approver": "board",
                                "action": "connector.demo.send",
                            }
                        ]
                    }
                ),
            )
        )
        with h.state.begin_write() as uow:
            uow.approvals.create(
                ApprovalRequestRecord(
                    approval_id="apr_old_board_exec",
                    requester_id="agent:emp",
                    action="connector.demo.send",
                    resource="connector:demo",
                    args_redacted_json="{}",
                    args_hash="h-ok",
                    work_id=w_hg.work_id,
                    status="executed",
                    decided_by="board:owner",
                    created_at_ns=10,
                )
            )
            for i in range(210):
                uow.approvals.create(
                    ApprovalRequestRecord(
                        approval_id=f"apr_noise_{i:04d}",
                        requester_id="agent:emp",
                        action="connector.demo.send",
                        resource="connector:demo",
                        args_redacted_json="{}",
                        args_hash=f"h-n-{i}",
                        work_id=w_hg.work_id,
                        status="rejected" if i % 2 == 0 else "executed",
                        decided_by="board:owner" if i % 2 == 0 else "agent:peer",
                        created_at_ns=100 + i,
                    )
                )
            uow.commit()
        res = await h.validation.validate_work(w_hg.work_id, actor_id="board:owner")
        assert res.passed is True
    finally:
        h.close()


def test_oracle_manifest_rejects_unisolated_and_git_oracle_cache(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject non-isolated oracle commands and cache oracle OID scans by repo refs."""
    from sourdough.foundation.checks_config import parse_checks_manifest
    from sourdough.runtime.proxy import git as git_proxy

    for bad_argv in (
        ["sh", ".sourdough/oracles/check.sh"],
        ["python3", "-c", "print(1)"],
        ["python3", "-m", "pytest", ".sourdough/oracles/check.py"],
        ["python3", "company/not_oracle.py"],
    ):
        raw = json.dumps(
            {
                "schema_version": 1,
                "checks": [{"name": "bad", "argv": bad_argv, "oracle": True}],
            }
        ).encode()
        with pytest.raises(ValidationFailedError, match="source isolation"):
            parse_checks_manifest(raw)

    # Leading flags (-u, -W ignore) are accepted cleanly.
    good = parse_checks_manifest(
        json.dumps(
            {
                "schema_version": 1,
                "checks": [
                    {
                        "name": "good",
                        "argv": ["python3", "-u", "-W", "ignore", ".sourdough/oracles/check.py"],
                        "oracle": True,
                    }
                ],
            }
        ).encode()
    )
    assert len(good.checks) == 1 and good.checks[0].oracle is True

    # Verify empty upload-pack skips rev-list AND repeated requests hit the ref-keyed OID cache.
    rp = tmp_path / "cache_repo.git"
    LocalGitRepoStore(rp).ensure_repo(
        initial_files={".sourdough/oracles/check.py": b"assert True\n", "CHARTER.md": b"hi\n"}
    )
    rev_list_calls = 0
    orig_run = subprocess.run

    def _counting_run(*args: Any, **kwargs: Any) -> Any:
        nonlocal rev_list_calls
        cmd = args[0] if args else kwargs.get("args", ())
        if isinstance(cmd, (list, tuple)) and "rev-list" in cmd:
            rev_list_calls += 1
        return orig_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _counting_run)
    git_proxy._ORACLE_OID_CACHE.clear()
    principal = ShiftPrincipal("inst", "emp", "sh-c", 1, 10**19, "ro", "agents/emp")
    # Empty body -> zero rev-list calls!
    git_proxy._enforce_oracle_upload_pack_wall(
        git_proxy._GitCgiCall(rp, "POST", "git-upload-pack", "", "", b"", principal, "main")
    )
    assert rev_list_calls == 0

    head_sha = _git(rp, "rev-parse", "refs/heads/main").stdout.strip()
    body = f"0032want {head_sha}\n00000009done\n".encode("ascii")
    for _ in range(3):
        with pytest.raises(PolicyDeniedError, match="filter=blob:none"):
            git_proxy._enforce_oracle_upload_pack_wall(
                git_proxy._GitCgiCall(
                    rp, "POST", "git-upload-pack", "", "", body, principal, "main"
                )
            )
    # Only the first request ran rev-list (oracle + all = 2 calls); subsequent 2 hit cache!
    assert rev_list_calls == 2


@pytest.mark.asyncio
async def test_reparenting_out_of_capped_mission_and_exact_large_int_delegation(
    tmp_path: pathlib.Path,
) -> None:
    """Guard reparenting out of capped missions and preserve exact >2^53 integer delegation."""
    # 1. Exact >2^53 integer overlap: gt 2^53 and lte 2^53+1 overlap at 2^53+1!
    big_lo = 2**53  # 9007199254740992
    big_hi = big_lo + 1  # 9007199254740993
    delegator = [
        ResolvedBinding(
            binding=PolicyBindingRecord("b1", "agent:mgr", "p1", "grant", "*", "board", 1),
            statements=(
                PolicyStatementRecord("s1", "p1", "allow", "connector.demo.pay"),
                PolicyStatementRecord(
                    "s2",
                    "p1",
                    "require_approval",
                    "connector.demo.pay",
                    condition_json=json.dumps({"amount": {"gt": big_lo}}),
                ),
            ),
        )
    ]
    with pytest.raises(PolicyDeniedError, match="requires approval"):
        verify_non_escalating_delegation(
            delegator_bindings=delegator,
            candidate_statements=(
                PolicyStatementRecord(
                    "c1",
                    "p2",
                    "allow",
                    "connector.demo.pay",
                    condition_json=json.dumps({"amount": {"lte": big_hi}}),
                ),
            ),
            candidate_resource_scope="*",
            now_ns=10,
        )
    # Disjoint at exact boundary (gt 2^53 vs lte 2^53) IS permitted!
    verify_non_escalating_delegation(
        delegator_bindings=delegator,
        candidate_statements=(
            PolicyStatementRecord(
                "c2",
                "p2",
                "allow",
                "connector.demo.pay",
                condition_json=json.dumps({"amount": {"lte": big_lo}}),
            ),
        ),
        candidate_resource_scope="*",
        now_ns=10,
    )

    # 2. Reparenting a task out of a budget-capped initiative requires Board or 'budget.manage'.
    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Dev", "default", "board:owner", name="Emp"))
        h.agents.hire(HireAgentInput("cfo", "CFO", "default", "board:owner", name="CFO"))
        _grant_actions(
            h,
            subject_id="agent:emp",
            name="emp-work",
            statements=(PolicyStatementRecord("ew1", "p", "allow", "work.*"),),
        )
        _grant_actions(
            h,
            subject_id="agent:cfo",
            name="cfo-bud",
            statements=(
                PolicyStatementRecord("cb1", "p", "allow", "work.*"),
                PolicyStatementRecord("cb2", "p", "allow", "budget.manage"),
            ),
        )
        capped_init, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Capped Init",
                kind="initiative",
                created_by="board:owner",
                budget_tokens=1000,
            )
        )
        sub_epic, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Inner Work",
                kind="work",
                parent_id=capped_init.work_id,
                created_by="board:owner",
            )
        )
        uncapped_init, _ = await h.work_board.create_item(
            CreateWorkInput(title="Uncapped Init", kind="initiative", created_by="board:owner")
        )
        task, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Capped Task",
                kind="work",
                parent_id=capped_init.work_id,
                created_by="board:owner",
                assignee_id="emp",
            )
        )
        # Moving within the SAME capped initiative (to inner sub_epic) IS allowed for emp!
        moved_in, _ = await h.work_board.update_item(
            UpdateWorkInput(
                work_id=task.work_id,
                expected_version=task.version,
                actor_id="agent:emp",
                parent_id=sub_epic.work_id,
            )
        )
        assert moved_in.parent_id == sub_epic.work_id
        # Escaping capped_init into uncapped_init MUST be denied for emp (lacks budget.manage)!
        with pytest.raises(PolicyDeniedError, match="reparent"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=task.work_id,
                    expected_version=moved_in.version,
                    actor_id="agent:emp",
                    parent_id=uncapped_init.work_id,
                )
            )
        # CFO holding explicit 'budget.manage' IS allowed to reparent out of capped_init!
        moved_out, _ = await h.work_board.update_item(
            UpdateWorkInput(
                work_id=task.work_id,
                expected_version=moved_in.version,
                actor_id="agent:cfo",
                parent_id=uncapped_init.work_id,
            )
        )
        assert moved_out.parent_id == uncapped_init.work_id
    finally:
        h.close()


@pytest.mark.asyncio
async def test_oracle_nonroot_cwd_isolation_and_human_gate_reassignment_sod(
    tmp_path: pathlib.Path,
) -> None:
    """Anchor oracle import guard to checkout root for non-root cwd_rel; recheck human_gate SoD."""
    from sourdough.foundation.contracts.state_models import ApprovalRequestRecord

    h = _build_harness(tmp_path)
    try:
        h.agents.hire(HireAgentInput("emp", "Dev", "default", "board:owner", name="Emp"))
        h.agents.hire(HireAgentInput("peer", "Peer", "default", "board:owner", name="Peer"))
        import importlib.machinery

        ext_sfx = importlib.machinery.EXTENSION_SUFFIXES[0]
        repo_path = tmp_path / "data" / "repo.git"
        br = "work/emp/subcwd-ora"
        assert (
            _push_branch_commit(
                repo_path,
                br,
                {
                    "tests/keep.txt": "ok\n",
                    "company/cand.py": "print('99')\n",
                    f"company/native_cand{ext_sfx}": "NOT_A_VALID_BINARY",
                },
                bypass_hook=True,
            )[0]
            == 0
        )
        # Oracle runs with cwd_rel='tests', yet MUST block BOTH ../company/cand.py AND native .so!
        ora_src = (
            "import importlib.machinery, importlib.util, subprocess, sys\n"
            "sys.path.insert(0, '../company')\n"
            "for mod_name in ('cand', 'native_cand'):\n"
            "    try:\n"
            "        __import__(mod_name)\n"
            "        raise AssertionError(f'IMPORT_ESCAPED:{mod_name}')\n"
            "    except ImportError as exc:\n"
            "        assert 'subprocess' in str(exc), str(exc)\n"
            "sfx = importlib.machinery.EXTENSION_SUFFIXES[0]\n"
            "np = f'../company/native_cand{sfx}'\n"
            "sp = importlib.util.spec_from_file_location('native_cand', np)\n"
            "assert sp is not None and sp.loader is not None\n"
            "try:\n"
            "    importlib.util.module_from_spec(sp)\n"
            "    raise AssertionError('DIRECT_NATIVE_LOAD_ESCAPED')\n"
            "except PermissionError:\n"
            "    pass\n"
            "cmd = [sys.executable, '../company/cand.py']\n"
            "out = subprocess.check_output(cmd, text=True).strip()\n"
            "assert out == '99', out\n"
        )
        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/oracles/subcwd_ora.py",
                content=ora_src.encode(),
                message="board adds subcwd oracle",
            )
        )
        checks_json = json.dumps(
            {
                "schema_version": 1,
                "checks": [
                    {
                        "name": "subcwd_oracle",
                        "argv": [sys.executable, ".sourdough/oracles/subcwd_ora.py"],
                        "cwd_rel": "tests",
                        "paths_glob": ["**"],
                        "oracle": True,
                    }
                ],
            }
        ).encode()
        h.repo.write_file(
            RepoWriteRequest(
                path=".sourdough/checks.json", content=checks_json, message="subcwd check"
            )
        )
        app = create_sandbox_proxy_app(
            SandboxProxyDeps(
                tokens=h.tokens,
                dispatcher=h.gateway,
                bare_repo_path=repo_path,
                repo_write_lock=threading.Lock(),
            )
        )
        srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        t = threading.Thread(target=srv.run, daemon=True)
        t.start()
        try:
            while not srv.started:
                time.sleep(0.05)
            port = srv.servers[0].sockets[0].getsockname()[1]
            verifier = SandboxBranchVerifier(
                BranchVerifierDeps(
                    sandbox=FakeSandboxRuntime(tmp_path / "sbx-subcwd"),
                    tokens=h.tokens,
                    config_provider=h.cfg_mgr.current_config,
                    repo_proxy_url=f"http://127.0.0.1:{port}/v1/git/repo.git",
                )
            )
            sha = _git(repo_path, "rev-parse", f"refs/heads/{br}").stdout.strip()
            rep = verifier.verify_branch(
                branch=br,
                commit_sha=sha,
                checks_manifest_raw=checks_json,
                changed_files=("company/cand.py",),
            )
            assert rep.passed is True, rep.checks
        finally:
            srv.should_exit = True
            t.join(timeout=3.0)

        # 2. Reassigning work to the human_gate approver invalidates the prior receipt for done!
        w_sod, _ = await h.work_board.create_item(
            CreateWorkInput(
                title="Reassignment SoD Check",
                created_by="board:owner",
                assignee_id="emp",
                validation_spec_json=json.dumps({"assertions": [{"kind": "human_gate"}]}),
            )
        )
        with h.state.begin_write() as uow:
            uow.approvals.create(
                ApprovalRequestRecord(
                    approval_id="apr_peer_ok",
                    requester_id="agent:emp",
                    action="work.complete",
                    resource=f"work:{w_sod.work_id}",
                    args_redacted_json="{}",
                    args_hash="h-peer",
                    work_id=w_sod.work_id,
                    status="executed",
                    decided_by="agent:peer",
                    created_at_ns=10,
                )
            )
            uow.commit()
        assert (await h.validation.validate_work(w_sod.work_id, actor_id="board:owner")).passed
        cur = h.work_board.get_details(w_sod.work_id).item
        # Reassigning to 'peer' (the approver!) and attempting done MUST fail closed (409)!
        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=w_sod.work_id,
                    expected_version=cur.version,
                    actor_id="board:owner",
                    assignee_id="peer",
                    status="done",
                )
            )
        # Reassigning first, then trying to mark done in a second call ALSO fails closed!
        reassigned, _ = await h.work_board.update_item(
            UpdateWorkInput(
                work_id=w_sod.work_id,
                expected_version=cur.version,
                actor_id="board:owner",
                assignee_id="peer",
            )
        )
        with pytest.raises(PreconditionFailedError, match="validation_spec_json"):
            await h.work_board.update_item(
                UpdateWorkInput(
                    work_id=w_sod.work_id,
                    expected_version=reassigned.version,
                    actor_id="board:owner",
                    status="done",
                )
            )
    finally:
        h.close()
