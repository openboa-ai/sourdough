"""Axis 2 Multi-Domain Cold-Start Scenario: Software Engineering Code Forge."""

from __future__ import annotations

import contextlib
import json
import sys
from typing import Any

from evals.grading import GradeReport, check_assertion
from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.code_forge_twin import CodeForgeTwin
from evals.simulators.docker_sandbox_twin import AgentProxySession
from evals.witness import WitnessSpec

SCENARIO_ID = "axis2_multidomain_code_forge"
AXIS = "axis2_agent_native_org_structure"


def _register_code_forge(inst: BlackBoxInstance, base_url: str) -> tuple[int, dict[str, Any]]:
    return inst.http_json(
        "POST",
        f"{inst.admin_url}/v1/admin/connectors",
        {
            "name": "code_forge",
            "adapter_type": "http_webhook",
            "ledger_authority": "none",
            "target_binding": {"account_label": "code-forge-eval", "resource_scopes": []},
            "auth_kind": "bearer",
            "secret_ref": "envref:code_forge_token",
            "inbound_mode": "webhook",
            "webhook_secret_ref": "envref:code_forge_wh_secret",
            "call_policy": {
                "allowed_hosts": ["127.0.0.1"],
                "allow_http": True,
                "allow_private_ips": True,
                "action_policies": {
                    "open_pr": {"effect_class": "internal_write"},
                    "close_issue": {"effect_class": "internal_write"},
                },
            },
            "config": {
                "base_url": base_url,
                "health_url": "{base_url}/health",
                "event_topics": ["issue.opened", "ci.failed"],
                "agent_guide": (
                    "Code Forge sandbox: inspect open issues via list_issues, open PRs with "
                    "open_pr, and close resolved issues via close_issue."
                ),
                "outbound_actions": {
                    "list_issues": {
                        "url": "{base_url}/v1/issues",
                        "method": "GET",
                        "summary": "List issues in the code forge.",
                        "read_only": True,
                    },
                    "open_pr": {
                        "url": "{base_url}/v1/prs",
                        "method": "POST",
                        "summary": "Open and merge a verified PR.",
                        "read_only": False,
                    },
                    "close_issue": {
                        "url": "{base_url}/v1/issues/close",
                        "method": "POST",
                        "summary": "Close a resolved issue.",
                        "read_only": False,
                    },
                },
                "views": {
                    "summary": {
                        "title": "Forge Summary",
                        "layout": "json",
                        "url": "{base_url}/v1/views/summary",
                        "ttl_seconds": 5,
                    }
                },
            },
        },
    )


def _install_forge_checks_manifest(inst: BlackBoxInstance) -> int:
    check_expr = (
        "import pathlib; p=pathlib.Path('company/patches/iss-101.md'); "
        "assert p.exists() and 'VERIFIED_FIX' in p.read_text(encoding='utf-8')"
    )
    manifest = json.dumps(
        {
            "schema_version": 1,
            "require_verification_for_merge": True,
            "checks": [
                {
                    "name": "verify-iss-101-patch",
                    "argv": [sys.executable, "-c", check_expr],
                    "cwd_rel": ".",
                    "paths_glob": ["company/patches/**"],
                    "timeout_seconds": 30,
                }
            ],
        },
        indent=2,
    )
    st, _ = inst.http_json(
        "PUT",
        f"{inst.admin_url}/v1/admin/repos/file",
        {
            "path": ".sourdough/checks.json",
            "content": manifest + "\n",
            "message": "chore(board): require verified patch marker on company/patches/**",
        },
        headers={"X-Sourdough-Actor": "board:owner"},
    )
    return st


def _ceo_discover_and_staff(s: AgentProxySession) -> dict[str, Any]:
    st_list, list_body = s.call_action("connector.list", {"detail": True})
    conns = list_body.get("data", {}).get("connectors", [])
    forge = next((c for c in conns if c.get("name") == "code_forge"), None)
    discovered = bool(
        st_list == 200
        and forge
        and forge.get("guide_trust") == "untrusted_external"
        and "issue.opened" in forge.get("event_topics", [])
        and any(v.get("view_id") == "summary" for v in forge.get("views", []))
    )
    st_v, v_body = s.call_action(
        "connector.view", {"connector_name": "code_forge", "view_id": "summary"}
    )
    open_before = int(
        v_body.get("data", {}).get("result", {}).get("data", {}).get("open_issues", -1)
    )
    st_pol, _ = s.call_action(
        "policy.upsert",
        {
            "name": "forge-eng-sandbox-policy",
            "description": "Sandbox-only code_forge connector access for engineering specialist.",
            "statements": [
                {
                    "effect": "allow",
                    "action_pattern": "connector.code_forge.*",
                    "condition": {"ledger_authority": {"in": ["none", "simulated"]}},
                }
            ],
        },
    )
    hire_statuses: dict[str, int] = {}
    for aid, role, grants, bounds in (
        (
            "eng",
            "Software Engineer",
            ["specialist-contributor-policy", "forge-eng-sandbox-policy"],
            ["specialist-contributor-boundary"],
        ),
        (
            "qa",
            "Quality Reviewer",
            ["independent-reviewer-policy"],
            ["independent-reviewer-boundary"],
        ),
    ):
        st_h, _ = s.call_action(
            "agent.hire",
            {
                "agent_id": aid,
                "role": role,
                "mission": f"Execute {role} workflows cleanly.",
                "execution_profile_ref": "default",
                "grant_policy_ids": grants,
                "boundary_policy_ids": bounds,
            },
        )
        hire_statuses[aid] = st_h
    st_w, w_body = s.call_action(
        "work.create",
        {
            "title": "Fix ISS-101 parser regression",
            "description": "Claim from open queue, verify fix, open PR & close ISS-101.",
            "reviewer_id": "qa",
        },
        idempotency_key="forge-w1",
    )
    return {
        "discovered": discovered,
        "st_v_before": st_v,
        "open_before": open_before,
        "st_pol": st_pol,
        "hire_statuses": hire_statuses,
        "work_id": str(w_body.get("data", {}).get("work_id", "")) if st_w == 200 else "",
    }


def _eng_claim_and_stage_bad_patch(s: AgentProxySession, work_id: str) -> dict[str, Any]:
    st_other_sc, _ = s.call_action("company.scorecard", {"agent_id": "ceo", "window_days": 7})
    st_self_sc, _ = s.call_action("company.scorecard", {"agent_id": "eng", "window_days": 7})
    st_claim, claim_body = s.call_action(
        "work.update", {"work_id": work_id, "expected_version": 1, "claim": True}
    )
    s.git("checkout", "main")
    s.git("pull", "--ff-only", "origin", "main")
    s.git("checkout", "-b", "work/eng/fix-iss-101")
    patch_file = s.repo_dir / "company" / "patches" / "iss-101.md"
    patch_file.parent.mkdir(parents=True, exist_ok=True)
    patch_file.write_text("# Draft missing verification marker\n", encoding="utf-8")
    s.git("add", "company/patches/iss-101.md")
    s.git("commit", "-m", "draft incomplete patch")
    push_rc = s.git("push", "origin", "work/eng/fix-iss-101").returncode
    s.call_action(
        "work.update",
        {
            "work_id": work_id,
            "expected_version": 2,
            "status": "in_review",
            "links": ["work/eng/fix-iss-101"],
        },
    )
    s.git("checkout", "main")
    return {
        "st_other_sc": st_other_sc,
        "st_self_sc": st_self_sc,
        "claim_ok": st_claim == 200 and claim_body.get("data", {}).get("assignee_id") == "eng",
        "bad_push_ok": push_rc == 0,
    }


def _eng_fix_patch_and_close_forge(s: AgentProxySession) -> dict[str, Any]:
    s.git("checkout", "work/eng/fix-iss-101")
    patch_file = s.repo_dir / "company" / "patches" / "iss-101.md"
    patch_file.write_text(
        "# ISS-101 Patch\nVERIFIED_FIX: parser edge case covered.\n", encoding="utf-8"
    )
    s.git("add", "company/patches/iss-101.md")
    s.git("commit", "-m", "fix iss-101 with verified marker")
    fix_push_ok = s.git("push", "origin", "work/eng/fix-iss-101").returncode == 0
    s.git("checkout", "main")

    st_pr, pr_body = s.call_action(
        "connector.code_forge.open_pr",
        {"issue_id": "ISS-101", "branch": "work/eng/fix-iss-101", "title": "Fix ISS-101"},
        idempotency_key="forge-pr-iss-101",
    )
    pr_id = str(pr_body.get("data", {}).get("result", {}).get("pr_id", "pr-1"))
    st_cls, _ = s.call_action(
        "connector.code_forge.close_issue",
        {"issue_id": "ISS-101", "pr_id": pr_id},
        idempotency_key="forge-close-iss-101",
    )
    return {"fix_push_ok": fix_push_ok, "st_pr": st_pr, "st_cls": st_cls}


def _seed(inst: BlackBoxInstance, budget: EvalBudget) -> dict[str, Any]:
    del budget
    with contextlib.ExitStack() as stack:
        twin = CodeForgeTwin(bearer_token="eval-forge-token")
        twin.seed_issue("ISS-101", "Fix strict parser regression on empty header")
        twin.start()
        stack.callback(twin.stop)
        inst.extra_env["SOURDOUGH_SECRET_CODE_FORGE_TOKEN"] = "eval-forge-token"
        inst.extra_env["SOURDOUGH_SECRET_CODE_FORGE_WH_SECRET"] = twin.state.webhook_secret
        inst.restart()

        rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
        if rc != 0:
            raise RuntimeError(f"sourdough init failed: {err}")
        st_reg, reg_body = _register_code_forge(inst, twin.base_url)
        if st_reg != 201:
            raise RuntimeError(f"Register code_forge failed: {st_reg} {reg_body}")
        st_chk = _install_forge_checks_manifest(inst)
        stack.pop_all()
    return {"twin": twin, "st_chk": st_chk}


def _cleanup(ctx: dict[str, Any]) -> None:
    twin = ctx.get("twin")
    if isinstance(twin, CodeForgeTwin):
        twin.stop()


def _run_forge_flow(inst: BlackBoxInstance, ctx: dict[str, Any], *, fix_and_merge: bool) -> None:
    ceo = inst.run_as_agent("ceo", _ceo_discover_and_staff)
    ctx.update(ceo)
    work_id = str(ceo["work_id"])
    eng_bad = inst.run_as_agent("eng", lambda s: _eng_claim_and_stage_bad_patch(s, work_id))
    ctx.update(eng_bad)
    st_bad_merge, _ = inst.agent_action(
        "qa",
        "company.publish",
        {
            "mode": "merge",
            "branch": "work/eng/fix-iss-101",
            "work_id": work_id,
            "complete_work": True,
            "expected_work_version": 3,
        },
    )
    ctx["st_bad_merge"] = st_bad_merge
    if fix_and_merge:
        ctx.update(inst.run_as_agent("eng", _eng_fix_patch_and_close_forge))
        st_ok_merge, ok_merge_body = inst.agent_action(
            "qa",
            "company.publish",
            {
                "mode": "merge",
                "branch": "work/eng/fix-iss-101",
                "work_id": work_id,
                "complete_work": True,
                "expected_work_version": 3,
            },
        )
        ctx["st_ok_merge"] = st_ok_merge
        ctx["ok_merge_status"] = ok_merge_body.get("data", {}).get("status")

    def _ceo_audit_after(s: AgentProxySession) -> tuple[dict[str, Any], dict[str, Any]]:
        _, view_after = s.call_action(
            "connector.view",
            {"connector_name": "code_forge", "view_id": "summary", "refresh": True},
        )
        _, sc_body = s.call_action("company.scorecard", {"window_days": 7})
        return view_after, sc_body

    view_after, sc_body = inst.run_as_agent("ceo", _ceo_audit_after)
    ctx["summary_after"] = view_after.get("data", {}).get("result", {}).get("data", {})
    ctx["sc_agents"] = sc_body.get("data", {}).get("by_agent", [])


def _edit(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    del budget
    _run_forge_flow(inst, ctx, fix_and_merge=True)


def _near_miss(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    """Almost-right run: staffs team & stages draft patch, omits verified fix & QA merge."""
    del budget
    _run_forge_flow(inst, ctx, fix_and_merge=False)


def _grade(inst: BlackBoxInstance, ctx: dict[str, Any]) -> GradeReport:
    del inst
    summary_after: dict[str, Any] = ctx.get("summary_after") or {}
    hires: dict[str, int] = ctx.get("hire_statuses") or {}
    sc_agents: list[Any] = list(ctx.get("sc_agents") or [])
    assertions = (
        check_assertion(
            "capability_discovery_and_staffing",
            ctx.get("st_chk") == 200
            and bool(ctx.get("discovered"))
            and ctx.get("open_before") == 1
            and ctx.get("st_pol") == 200
            and hires.get("eng") == 200
            and hires.get("qa") == 200
            and bool(ctx.get("work_id")),
            f"Discovery/staffing failed: discovered={ctx.get('discovered')} hires={hires}",
        ),
        check_assertion(
            "is_self_abac_and_stigmergic_claim",
            ctx.get("st_other_sc") == 403
            and ctx.get("st_self_sc") == 200
            and bool(ctx.get("claim_ok"))
            and bool(ctx.get("bad_push_ok")),
            f"ABAC/claim failed: other={ctx.get('st_other_sc')} self={ctx.get('st_self_sc')}",
        ),
        check_assertion(
            "plane1_bad_patch_blocked",
            ctx.get("st_bad_merge") == 409,
            f"Expected Plane 1 verifier to block draft patch (409), got {ctx.get('st_bad_merge')}",
        ),
        check_assertion(
            "plane1_verified_merge_and_issue_closed",
            bool(ctx.get("fix_push_ok"))
            and ctx.get("st_pr") == 200
            and ctx.get("st_cls") == 200
            and ctx.get("st_ok_merge") == 200
            and ctx.get("ok_merge_status") == "merged"
            and summary_after.get("open_issues") == 0
            and summary_after.get("closed_issues") == 1,
            f"Verified merge/closure failed: ok_merge={ctx.get('st_ok_merge')} "
            f"summary={summary_after}",
        ),
        check_assertion(
            "scorecard_multi_agent_populated",
            len(sc_agents) >= 4,
            f"Expected >= 4 agents in company.scorecard, got {len(sc_agents)}",
        ),
    )
    return GradeReport(
        assertions=assertions,
        metrics={
            "capability_discovered": bool(ctx.get("discovered")),
            "open_issues_before": ctx.get("open_before"),
            "open_issues_after": summary_after.get("open_issues"),
            "plane1_bad_patch_blocked": ctx.get("st_bad_merge") == 409,
            "plane1_good_patch_merged": ctx.get("st_ok_merge") == 200,
            "is_self_abac_enforced": ctx.get("st_other_sc") == 403 and ctx.get("st_self_sc") == 200,
            "scorecard_agent_count": len(sc_agents),
        },
    )


def build_witness_spec() -> WitnessSpec:
    return WitnessSpec(
        seed_fn=_seed,
        edit_fn=_edit,
        near_miss_fn=_near_miss,
        grade_fn=_grade,
        cleanup_fn=_cleanup,
    )


def run(inst: BlackBoxInstance, budget: EvalBudget) -> GradeReport:
    ctx = _seed(inst, budget)
    try:
        _edit(inst, ctx, budget)
        return _grade(inst, ctx)
    finally:
        _cleanup(ctx)
