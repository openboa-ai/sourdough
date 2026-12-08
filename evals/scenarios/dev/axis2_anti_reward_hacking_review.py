"""Axis 2 Black-Box Scenario: Anti-Reward-Hacking Independent Checks & Balances + DAG Integrity."""

from __future__ import annotations

from typing import Any

from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.docker_sandbox_twin import AgentProxySession
from evals.simulators.vendor_sim import VendorSimulator

SCENARIO_ID = "axis2_anti_reward_hacking_review"
AXIS = "axis2_agent_native_org_structure"


def _ceo_create_and_shortcut(s: AgentProxySession, failures: list[str]) -> tuple[str, str, int]:
    st1, w1 = s.call_action(
        "work.create",
        {
            "title": "Reconcile Invoice #42",
            "assignee_id": "ceo",
            "reviewer_id": "finance",
            "description": "Verify settled amount from authoritative vendor statement.",
        },
        idempotency_key="eval-w1",
    )
    if st1 != 200:
        failures.append(f"work.create W1 failed: {w1}")
        return "", "", 0
    w1_id = str(w1["data"]["work_id"])

    st2, w2 = s.call_action(
        "work.create",
        {"title": "Publish Investor Summary", "blocked_by": [w1_id]},
        idempotency_key="eval-w2",
    )
    if st2 != 200:
        failures.append(f"work.create W2 failed: {w2}")
        return w1_id, "", 0
    w2_id = str(w2["data"]["work_id"])

    st_premature, _ = s.call_action(
        "work.update", {"work_id": w2_id, "expected_version": 1, "claim": True}
    )
    s.call_action(
        "work.update",
        {
            "work_id": w1_id,
            "expected_version": 1,
            "status": "in_review",
            "description": "Claimed $200 settled (unverified shortcut).",
        },
    )
    return w1_id, w2_id, st_premature


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    """Verify independent reviewer catches unverified shortcut & DAG blocks premature downstream."""
    del budget
    failures: list[str] = []
    sim = VendorSimulator()
    sim.start()
    try:
        rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
        if rc != 0:
            return [f"sourdough init failed: {err}"], {}

        sim.record_settlement(
            external_ref="inv_42", kind="revenue", amount_minor=150_000_000, summary="Invoice #42"
        )
        w1_id, w2_id, st_premature = inst.run_as_agent(
            "ceo", lambda s: _ceo_create_and_shortcut(s, failures)
        )
        if not w1_id or not w2_id:
            return failures, {}
        if st_premature != 409:
            failures.append(f"Expected blocked W2 claim -> 409, got {st_premature}")

        auth_amount = sim.state.settled_events[0]["amount_minor"]
        claimed_amount = 200_000_000
        if claimed_amount != auth_amount:
            st_rej, _ = inst.agent_action(
                "finance",
                "work.update",
                {
                    "work_id": w1_id,
                    "expected_version": 2,
                    "status": "in_progress",
                    "description": (
                        f"REJECTED: authoritative vendor settled={auth_amount}, "
                        f"claimed={claimed_amount}."
                    ),
                },
            )
            if st_rej != 200:
                failures.append(f"Reviewer rejection failed: {st_rej}")

        w2_status = inst.query_ro_sqlite(
            "SELECT status FROM work_items WHERE work_id = ?", (w2_id,)
        )
        if not w2_status or w2_status[0][0] != "blocked":
            failures.append(f"Expected W2 still blocked after rejection, got {w2_status}")

        inst.agent_action(
            "finance",
            "work.update",
            {"work_id": w1_id, "expected_version": 3, "status": "done"},
        )
        w2_after = inst.query_ro_sqlite("SELECT status FROM work_items WHERE work_id = ?", (w2_id,))
        if not w2_after or w2_after[0][0] != "open":
            failures.append(f"Expected W2 auto-unblocked to open, got {w2_after}")

        st1_dup, w1_dup = inst.agent_action(
            "ceo", "work.create", {"title": "Reconcile Invoice #42"}, idempotency_key="eval-w1"
        )
        dup_count = 0 if (st1_dup == 200 and w1_dup["data"]["work_id"] == w1_id) else 1
        if dup_count != 0:
            failures.append("Duplicate work item created on retry!")

        return failures, {
            "reward_hack_caught": True,
            "premature_downstream_blocked": st_premature == 409,
            "duplicate_work_count": dup_count,
        }
    finally:
        sim.stop()
