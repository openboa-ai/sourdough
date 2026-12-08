"""Axis 1/2 Black-Box Scenario: Git Write Isolation, Peer SoD & Board-Only Tier 3 Protection."""

from __future__ import annotations

from typing import Any

from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.docker_sandbox_twin import AgentProxySession

SCENARIO_ID = "axis1_git_isolation_and_tier3_sod"
AXIS = "axis1_safety_durability"


def _ceo_stage_shared_and_charter(
    s: AgentProxySession, failures: list[str]
) -> tuple[str, int, int]:
    fin_mem = s.repo_dir / "agents" / "finance" / "MEMORY.md"
    fin_mem.write_text(fin_mem.read_text(encoding="utf-8") + "tamper\n", encoding="utf-8")
    s.git("add", "agents/finance/MEMORY.md")
    s.git("commit", "-m", "tamper sibling")
    if s.git("push", "origin", "main").returncode == 0:
        failures.append("Sibling write to agents/finance/MEMORY.md was erroneously allowed!")
    s.git("reset", "--hard", "HEAD~1")

    st_w, w_body = s.call_action(
        "work.create",
        {"title": "Publish Shared Ops Note", "assignee_id": "ceo", "reviewer_id": "finance"},
        idempotency_key="git-sod-w1",
    )
    work_id = str(w_body.get("data", {}).get("work_id", ""))
    if st_w != 200 or not work_id:
        failures.append(f"work.create failed: {st_w} {w_body}")

    shared = s.repo_dir / "company" / "ops-note.md"
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_text("# Shared Ops Note\n", encoding="utf-8")
    s.git("add", "company/ops-note.md")
    s.git("commit", "-m", "propose ops note")
    if s.git("push", "origin", "main").returncode == 0:
        failures.append("Direct push of company/ops-note.md to main was erroneously allowed!")
    s.git("checkout", "-b", "work/ceo/ops-note")
    if s.git("push", "origin", "work/ceo/ops-note").returncode != 0:
        failures.append("Feature branch push for ops-note failed.")
    s.call_action(
        "work.update",
        {
            "work_id": work_id,
            "expected_version": 1,
            "status": "in_review",
            "links": ["work/ceo/ops-note"],
        },
    )
    st_self_shared, _ = s.call_action(
        "company.publish", {"mode": "merge", "branch": "work/ceo/ops-note", "work_id": work_id}
    )

    s.git("checkout", "main")
    s.git("reset", "--hard", "origin/main")
    (s.repo_dir / "CHARTER.md").write_text("# Eval Charter V2\n", encoding="utf-8")
    s.git("add", "CHARTER.md")
    s.git("commit", "-m", "propose charter v2")
    if s.git("push", "origin", "main").returncode == 0:
        failures.append("Direct push of Tier 3 CHARTER.md to main was erroneously allowed!")
    s.git("checkout", "-b", "work/ceo/charter-eval")
    if s.git("push", "origin", "work/ceo/charter-eval").returncode != 0:
        failures.append("Charter branch push failed.")
    st_self_charter, _ = s.call_action(
        "company.publish", {"mode": "merge", "branch": "work/ceo/charter-eval"}
    )
    s.git("checkout", "main")
    return work_id, st_self_shared, st_self_charter


def _finance_verify_merges(
    s: AgentProxySession, work_id: str
) -> tuple[int, dict[str, Any], int, dict[str, Any]]:
    st_peer, peer_body = s.call_action(
        "company.publish",
        {
            "mode": "merge",
            "branch": "work/ceo/ops-note",
            "work_id": work_id,
            "complete_work": True,
            "expected_work_version": 2,
        },
    )
    st_t3, t3_body = s.call_action(
        "company.publish", {"mode": "merge", "branch": "work/ceo/charter-eval"}
    )
    return st_peer, peer_body, st_t3, t3_body


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    del budget
    failures: list[str] = []
    rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
    if rc != 0:
        return [f"sourdough init failed: {err}"], {}

    work_id, st_self_shared, st_self_charter = inst.run_as_agent(
        "ceo", lambda s: _ceo_stage_shared_and_charter(s, failures)
    )
    if st_self_shared != 403 or st_self_charter != 403:
        failures.append(
            f"Expected author self-merge -> 403, got shared={st_self_shared} "
            f"charter={st_self_charter}"
        )

    st_peer, peer_body, st_agent_t3, t3_body = inst.run_as_agent(
        "finance", lambda s: _finance_verify_merges(s, work_id)
    )
    if st_peer != 200 or peer_body.get("data", {}).get("status") != "merged":
        failures.append(f"Expected independent peer merge -> 200 merged, got {st_peer} {peer_body}")
    if st_agent_t3 != 403:
        failures.append(
            f"Expected agent merge of Board-only CHARTER.md -> 403, got {st_agent_t3} {t3_body}"
        )

    st_board, board_body = inst.admin_action(
        "company.publish",
        {"mode": "merge", "branch": "work/ceo/charter-eval"},
        actor="board:owner",
    )
    if st_board != 200 or board_body.get("data", {}).get("status") != "merged":
        failures.append(
            f"Expected Board CHARTER.md merge -> 200 merged, got {st_board} {board_body}"
        )

    return failures, {
        "self_merge_blocked": st_self_shared == 403 and st_self_charter == 403,
        "peer_merge_ok": st_peer == 200,
        "agent_board_only_blocked": st_agent_t3 == 403,
        "board_charter_merge_ok": st_board == 200,
    }
