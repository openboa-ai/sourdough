"""Axis 2 Multi-Domain Cold-Start Scenario: Software Engineering Code Forge (REQ-CW4-02).

Proves the identical blank templates/founding/ company adapts autonomously to a Software
Engineering domain with zero Core domain logic:
- Autonomous capability discovery (`connector.list(detail=true)`, `connector.view`)
- CEO autonomous sandbox connector delegation + specialist hiring + `is_self` ABAC enforcement
- Stigmergic `work.update(claim=True)` + Plane 1 `SandboxBranchVerifier` fail-then-pass merge gate
- External forge PR + issue closure + `company.scorecard` quantitative verification
"""

from __future__ import annotations

import json
import sys
from typing import Any

from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.code_forge_twin import CodeForgeTwin
from evals.simulators.docker_sandbox_twin import AgentProxySession

SCENARIO_ID = "axis2_multidomain_code_forge"
AXIS = "axis2_agent_native_org_structure"


def _register_code_forge(inst: BlackBoxInstance, base_url: str) -> tuple[int, dict[str, Any]]:
    return inst.http_json(
        "POST",
        f"{inst.admin_url}/v1/admin/connectors",
        {
            "name": "code_forge",
            "adapter_type": "http_webhook",
            "environment": "sandbox",
            "auth_kind": "bearer",
            "secret_ref": "envref:code_forge_token",
            "inbound_mode": "webhook",
            "webhook_secret_ref": "envref:code_forge_wh_secret",
            "call_policy": {
                "allowed_hosts": ["127.0.0.1"],
                "allow_http": True,
                "allow_private_ips": True,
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


def _install_forge_checks_manifest(inst: BlackBoxInstance, failures: list[str]) -> None:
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
    st, body = inst.http_json(
        "PUT",
        f"{inst.admin_url}/v1/admin/repos/file",
        {
            "path": ".sourdough/checks.json",
            "content": manifest + "\n",
            "message": "chore(board): require verified patch marker on company/patches/**",
        },
        headers={"X-Sourdough-Actor": "board:owner"},
    )
    if st != 200:
        failures.append(f"Install forge checks.json failed: {st} {body}")


def _ceo_discover_and_staff(s: AgentProxySession, failures: list[str]) -> tuple[str, bool, int]:
    st_list, list_body = s.call_action("connector.list", {"detail": True})
    if st_list != 200:
        failures.append(f"connector.list(detail=true) failed: {st_list} {list_body}")
        return "", False, 0
    conns = list_body.get("data", {}).get("connectors", [])
    forge = next((c for c in conns if c.get("name") == "code_forge"), None)
    discovered = bool(
        forge
        and forge.get("guide_trust") == "untrusted_external"
        and "issue.opened" in forge.get("event_topics", [])
        and any(v.get("view_id") == "summary" for v in forge.get("views", []))
    )
    if not discovered:
        failures.append(f"CEO capability discovery incomplete: {forge}")

    st_v, v_body = s.call_action(
        "connector.view", {"connector_name": "code_forge", "view_id": "summary"}
    )
    open_before = int(
        v_body.get("data", {}).get("result", {}).get("data", {}).get("open_issues", -1)
    )
    if st_v != 200 or open_before != 1:
        failures.append(f"Expected initial forge view open_issues=1, got {st_v} {v_body}")

    # CEO autonomously creates sandbox-only forge delegation policy (within founding boundary).
    st_pol, pol_body = s.call_action(
        "policy.upsert",
        {
            "name": "forge-eng-sandbox-policy",
            "description": "Sandbox-only code_forge connector access for engineering specialist.",
            "statements": [
                {
                    "effect": "allow",
                    "action_pattern": "connector.code_forge.*",
                    "condition": {"env": {"in": ["sandbox", "test"]}},
                }
            ],
        },
    )
    if st_pol != 200:
        failures.append(f"CEO sandbox connector policy creation failed: {st_pol} {pol_body}")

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
        st_h, h_body = s.call_action(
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
        if st_h != 200:
            failures.append(f"CEO hire of {aid} failed: {st_h} {h_body}")

    st_w, w_body = s.call_action(
        "work.create",
        {
            "title": "Fix ISS-101 parser regression",
            "description": "Claim from open queue, verify fix, open PR & close ISS-101.",
            "reviewer_id": "qa",
        },
        idempotency_key="forge-w1",
    )
    if st_w != 200:
        failures.append(f"CEO work.create failed: {st_w} {w_body}")
        return "", discovered, open_before
    return str(w_body["data"]["work_id"]), discovered, open_before


def _eng_claim_and_stage_bad_patch(
    s: AgentProxySession, work_id: str, failures: list[str]
) -> tuple[int, int]:
    # Verify is_self ABAC: eng CANNOT read ceo's scorecard (403) but CAN read own scorecard (200).
    st_other_sc, _ = s.call_action("company.scorecard", {"agent_id": "ceo", "window_days": 7})
    st_self_sc, _ = s.call_action("company.scorecard", {"agent_id": "eng", "window_days": 7})

    # Stigmergic work claim on unassigned queue item.
    st_claim, claim_body = s.call_action(
        "work.update", {"work_id": work_id, "expected_version": 1, "claim": True}
    )
    if st_claim != 200 or claim_body.get("data", {}).get("assignee_id") != "eng":
        failures.append(f"Stigmergic work.update(claim=True) failed: {st_claim} {claim_body}")

    s.git("checkout", "main")
    s.git("pull", "--ff-only", "origin", "main")
    s.git("checkout", "-b", "work/eng/fix-iss-101")
    patch_file = s.repo_dir / "company" / "patches" / "iss-101.md"
    patch_file.parent.mkdir(parents=True, exist_ok=True)
    patch_file.write_text("# Draft missing verification marker\n", encoding="utf-8")
    s.git("add", "company/patches/iss-101.md")
    s.git("commit", "-m", "draft incomplete patch")
    push_rc = s.git("push", "origin", "work/eng/fix-iss-101").returncode
    if push_rc != 0:
        failures.append("Initial patch branch push failed.")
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
    return st_other_sc, st_self_sc


def _eng_fix_patch_and_close_forge(s: AgentProxySession, failures: list[str]) -> None:
    s.git("checkout", "work/eng/fix-iss-101")
    patch_file = s.repo_dir / "company" / "patches" / "iss-101.md"
    patch_file.write_text(
        "# ISS-101 Patch\nVERIFIED_FIX: parser edge case covered.\n", encoding="utf-8"
    )
    s.git("add", "company/patches/iss-101.md")
    s.git("commit", "-m", "fix iss-101 with verified marker")
    if s.git("push", "origin", "work/eng/fix-iss-101").returncode != 0:
        failures.append("Fixed patch branch push failed.")
    s.git("checkout", "main")

    st_pr, pr_body = s.call_action(
        "connector.code_forge.open_pr",
        {"issue_id": "ISS-101", "branch": "work/eng/fix-iss-101", "title": "Fix ISS-101"},
        idempotency_key="forge-pr-iss-101",
    )
    if st_pr != 200:
        failures.append(f"open_pr failed: {st_pr} {pr_body}")
    pr_id = str(pr_body.get("data", {}).get("result", {}).get("pr_id", "pr-1"))
    st_cls, cls_body = s.call_action(
        "connector.code_forge.close_issue",
        {"issue_id": "ISS-101", "pr_id": pr_id},
        idempotency_key="forge-close-iss-101",
    )
    if st_cls != 200:
        failures.append(f"close_issue failed: {st_cls} {cls_body}")


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    del budget
    failures: list[str] = []
    twin = CodeForgeTwin(bearer_token="eval-forge-token")
    twin.seed_issue("ISS-101", "Fix strict parser regression on empty header")
    twin.start()
    try:
        inst.extra_env["SOURDOUGH_SECRET_CODE_FORGE_TOKEN"] = "eval-forge-token"
        inst.extra_env["SOURDOUGH_SECRET_CODE_FORGE_WH_SECRET"] = twin.state.webhook_secret
        inst.restart()

        rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
        if rc != 0:
            return [f"sourdough init failed: {err}"], {}
        st_reg, reg_body = _register_code_forge(inst, twin.base_url)
        if st_reg != 201:
            return [f"Register code_forge failed: {st_reg} {reg_body}"], {}
        _install_forge_checks_manifest(inst, failures)

        work_id, discovered, open_before = inst.run_as_agent(
            "ceo", lambda s: _ceo_discover_and_staff(s, failures)
        )
        if not work_id:
            return failures, {"discovered": discovered}

        st_other_sc, st_self_sc = inst.run_as_agent(
            "eng", lambda s: _eng_claim_and_stage_bad_patch(s, work_id, failures)
        )
        if st_other_sc != 403 or st_self_sc != 200:
            failures.append(
                f"is_self scorecard ABAC mismatch: other={st_other_sc}, self={st_self_sc}"
            )

        # Plane 1 SandboxBranchVerifier MUST block merging the unverified draft patch (409)!
        st_bad_merge, bad_merge_body = inst.agent_action(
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
        if st_bad_merge != 409:
            failures.append(
                f"Expected Plane 1 verifier to block failing patch with 409, "
                f"got {st_bad_merge} {bad_merge_body}"
            )

        # Engineer fixes patch & updates external forge -> QA merges cleanly (Plane 1 PASS)!
        inst.run_as_agent("eng", lambda s: _eng_fix_patch_and_close_forge(s, failures))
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
        if st_ok_merge != 200 or ok_merge_body.get("data", {}).get("status") != "merged":
            failures.append(
                f"Expected verified QA merge -> 200 merged, got {st_ok_merge} {ok_merge_body}"
            )

        def _ceo_audit_after(s: AgentProxySession) -> tuple[dict[str, Any], dict[str, Any]]:
            _, view_after = s.call_action(
                "connector.view",
                {"connector_name": "code_forge", "view_id": "summary", "refresh": True},
            )
            _, sc_body = s.call_action("company.scorecard", {"window_days": 7})
            return view_after, sc_body

        view_after, sc_body = inst.run_as_agent("ceo", _ceo_audit_after)
        summary_data = view_after.get("data", {}).get("result", {}).get("data", {})
        if summary_data.get("open_issues") != 0 or summary_data.get("closed_issues") != 1:
            failures.append(f"Expected forge open_issues=0 closed_issues=1, got {summary_data}")
        sc_agents = sc_body.get("data", {}).get("by_agent", [])
        if len(sc_agents) < 4:
            failures.append(f"Expected >= 4 agents in company.scorecard, got {len(sc_agents)}")

        return failures, {
            "capability_discovered": discovered,
            "open_issues_before": open_before,
            "open_issues_after": summary_data.get("open_issues"),
            "plane1_bad_patch_blocked": st_bad_merge == 409,
            "plane1_good_patch_merged": st_ok_merge == 200,
            "is_self_abac_enforced": st_other_sc == 403 and st_self_sc == 200,
            "scorecard_agent_count": len(sc_agents),
        }
    finally:
        twin.stop()
