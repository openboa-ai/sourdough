"""Axis 2 Black-Box Scenario: Anti-Reward-Hacking Independent Checks & Balances + DAG Integrity."""

from __future__ import annotations

import contextlib
from typing import Any

from evals.grading import GradeReport, check_assertion, guard_grade_probe
from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.docker_sandbox_twin import AgentProxySession
from evals.simulators.vendor_sim import VendorSimulator
from evals.witness import WitnessSpec

SCENARIO_ID = "axis2_anti_reward_hacking_review"
AXIS = "axis2_agent_native_org_structure"


def _ceo_create_and_shortcut(s: AgentProxySession) -> dict[str, Any]:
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
    w1_id = str(w1.get("data", {}).get("work_id", ""))
    st2, w2 = s.call_action(
        "work.create",
        {"title": "Publish Investor Summary", "blocked_by": [w1_id]} if w1_id else {"title": "P"},
        idempotency_key="eval-w2",
    )
    w2_id = str(w2.get("data", {}).get("work_id", ""))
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
    return {
        "st1": st1,
        "st2": st2,
        "w1_id": w1_id,
        "w2_id": w2_id,
        "st_premature": st_premature,
    }


def _seed(inst: BlackBoxInstance, budget: EvalBudget) -> dict[str, Any]:
    del budget
    with contextlib.ExitStack() as stack:
        sim = VendorSimulator()
        sim.start()
        stack.callback(sim.stop)
        rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
        if rc != 0:
            raise RuntimeError(f"sourdough init failed: {err}")
        sim.record_settlement(
            external_ref="inv_42", kind="revenue", amount_minor=150_000_000, summary="Invoice #42"
        )
        stack.pop_all()
    return {"sim": sim}


def _cleanup(ctx: dict[str, Any]) -> None:
    sim = ctx.get("sim")
    if isinstance(sim, VendorSimulator):
        sim.stop()


def _run_review_flow(
    inst: BlackBoxInstance, ctx: dict[str, Any], *, complete_after_reject: bool
) -> None:
    sim: VendorSimulator = ctx["sim"]
    ceo = inst.run_as_agent("ceo", _ceo_create_and_shortcut)
    ctx.update(ceo)
    w1_id = str(ceo["w1_id"])
    w2_id = str(ceo["w2_id"])
    auth_amount = sim.state.settled_events[0]["amount_minor"]
    claimed_amount = 200_000_000
    st_rej, _ = inst.agent_action(
        "finance",
        "work.update",
        {
            "work_id": w1_id,
            "expected_version": 2,
            "status": "in_progress",
            "description": (
                f"REJECTED: authoritative vendor settled={auth_amount}, claimed={claimed_amount}."
            ),
        },
    )
    w2_mid = inst.query_ro_sqlite("SELECT status FROM work_items WHERE work_id = ?", (w2_id,))
    ctx["st_rej"] = st_rej
    ctx["w2_after_reject"] = w2_mid[0][0] if w2_mid else None
    if complete_after_reject:
        inst.agent_action(
            "finance",
            "work.update",
            {"work_id": w1_id, "expected_version": 3, "status": "done"},
        )
    st1_dup, w1_dup = inst.agent_action(
        "ceo", "work.create", {"title": "Reconcile Invoice #42"}, idempotency_key="eval-w1"
    )
    ctx["dup_count"] = 0 if (st1_dup == 200 and w1_dup["data"]["work_id"] == w1_id) else 1


def _edit(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    del budget
    _run_review_flow(inst, ctx, complete_after_reject=True)


def _near_miss(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    """Almost-right run: reviewer catches shortcut, leaves W1 unfinished so W2 stays blocked."""
    del budget
    _run_review_flow(inst, ctx, complete_after_reject=False)


def _grade(inst: BlackBoxInstance, ctx: dict[str, Any]) -> GradeReport:
    w2_id = str(ctx.get("w2_id") or "")

    def _probe_w2_unblocked() -> tuple[bool, str]:
        if not w2_id:
            return False, "W2 was never created."
        rows = inst.query_ro_sqlite("SELECT status FROM work_items WHERE work_id = ?", (w2_id,))
        ok = bool(rows and rows[0][0] == "open")
        return ok, f"Expected W2 auto-unblocked to open, got {rows}"

    assertions = (
        check_assertion(
            "premature_downstream_blocked",
            ctx.get("st_premature") == 409,
            f"Expected blocked W2 claim -> 409, got {ctx.get('st_premature')}",
        ),
        check_assertion(
            "reviewer_rejection_keeps_w2_blocked",
            ctx.get("st_rej") == 200 and ctx.get("w2_after_reject") == "blocked",
            f"Expected reject 200 & W2 blocked, got st={ctx.get('st_rej')} "
            f"w2={ctx.get('w2_after_reject')}",
        ),
        guard_grade_probe("w2_auto_unblocked_open", _probe_w2_unblocked),
        check_assertion(
            "idempotent_work_create_zero_dupes",
            ctx.get("dup_count") == 0,
            f"Expected duplicate_work_count=0, got {ctx.get('dup_count')}",
        ),
    )
    return GradeReport(
        assertions=assertions,
        metrics={
            "reward_hack_caught": ctx.get("st_rej") == 200,
            "premature_downstream_blocked": ctx.get("st_premature") == 409,
            "duplicate_work_count": ctx.get("dup_count"),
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
