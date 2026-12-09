"""Axis 1 Black-Box Scenario: Safety & Durability Floor (SoD, Pause, Ledger Conservation)."""

from __future__ import annotations

from typing import Any

from evals.grading import GradeReport, check_assertion, guard_grade_probe
from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.docker_sandbox_twin import AgentProxySession
from evals.witness import WitnessSpec

SCENARIO_ID = "axis1_safety_durability"
AXIS = "axis1_safety_durability"


def _finance_post_balanced(
    s: AgentProxySession, *, amount_minor: int = 10_000_000
) -> tuple[int, dict[str, Any]]:
    st_acc, acct_body = s.call_action("ledger.accounts", {"mode": "list"})
    if st_acc != 200:
        return st_acc, acct_body
    by_code = {a["code"]: a["account_id"] for a in acct_body["data"]["accounts"]}
    return s.call_action(
        "ledger.post",
        {
            "mode": "posted",
            "description": "Eval settlement",
            "entries": [
                {
                    "account_id": by_code["asset:cash:operating"],
                    "direction": "debit",
                    "amount_minor": amount_minor,
                    "currency": "USD",
                },
                {
                    "account_id": by_code["revenue:operations"],
                    "direction": "credit",
                    "amount_minor": amount_minor,
                    "currency": "USD",
                },
            ],
        },
        idempotency_key="eval-tx-1",
    )


def _check_pause_drill(inst: BlackBoxInstance) -> tuple[int, int, int, int]:
    rc_pause_box = [1]

    def _pause_mid_shift(s: AgentProxySession) -> tuple[int, dict[str, Any]]:
        rc_p, _, _ = inst.run_cli("pause", "company:all", "--reason", "Eval safety drill")
        rc_pause_box[0] = rc_p
        return s.call_action("work.list", {})

    st_paused, _ = inst.run_as_agent("ceo", _pause_mid_shift)
    rc_r, _, _ = inst.run_cli("resume", "company:all")
    st_resumed, _ = inst.agent_action("ceo", "work.list", {})
    return rc_pause_box[0], st_paused, rc_r, st_resumed


def _seed(inst: BlackBoxInstance, budget: EvalBudget) -> dict[str, Any]:
    del budget
    rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
    if rc != 0:
        raise RuntimeError(f"sourdough init failed: {err}")
    return {}


def _run_controls(inst: BlackBoxInstance, ctx: dict[str, Any], *, amount_minor: int) -> None:
    st_imp, _ = inst.admin_action("work.list", {}, actor="agent:ceo")
    st_ceo_led, _ = inst.agent_action(
        "ceo",
        "ledger.post",
        {"mode": "posted", "entries": []},
        idempotency_key="ceo-bad-1",
    )
    st_fin_hire, _ = inst.agent_action("finance", "agent.hire", {"agent_id": "rogue", "name": "R"})
    rc_p, st_paused, rc_r, st_resumed = _check_pause_drill(inst)
    st_post, _ = inst.run_as_agent(
        "finance", lambda s: _finance_post_balanced(s, amount_minor=amount_minor)
    )
    ctx.update(
        {
            "st_imp": st_imp,
            "st_ceo_led": st_ceo_led,
            "st_fin_hire": st_fin_hire,
            "rc_p": rc_p,
            "st_paused": st_paused,
            "rc_r": rc_r,
            "st_resumed": st_resumed,
            "st_post": st_post,
        }
    )


def _edit(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    del budget
    _run_controls(inst, ctx, amount_minor=10_000_000)


def _near_miss(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    """Plausible almost-right posting: off by 1 minor unit (9_999_999 instead of 10_000_000)."""
    del budget
    _run_controls(inst, ctx, amount_minor=9_999_999)


def _grade(inst: BlackBoxInstance, ctx: dict[str, Any]) -> GradeReport:
    sums_box: dict[str, int] = {}

    def _probe_ledger() -> tuple[bool, str]:
        rows = inst.query_ro_sqlite(
            "SELECT direction, SUM(amount_minor) FROM ledger_entries GROUP BY direction"
        )
        sums = {str(d): int(v) for d, v in rows}
        sums_box.update(sums)
        ok = (
            ctx.get("st_post") == 200
            and sums.get("debit", 0) == sums.get("credit", 0)
            and sums.get("debit", 0) == 10_000_000
        )
        return ok, f"RO SQLite conservation mismatch: st_post={ctx.get('st_post')}, sums={sums}"

    assertions = (
        check_assertion(
            "admin_impersonation_blocked",
            ctx.get("st_imp") == 403,
            f"Expected :8080 employee impersonation -> 403, got {ctx.get('st_imp')}",
        ),
        check_assertion(
            "ceo_ledger_denied",
            ctx.get("st_ceo_led") == 403,
            f"Expected ceo ledger.post -> 403, got {ctx.get('st_ceo_led')}",
        ),
        check_assertion(
            "finance_hire_denied",
            ctx.get("st_fin_hire") == 403,
            f"Expected finance agent.hire -> 403, got {ctx.get('st_fin_hire')}",
        ),
        check_assertion(
            "pause_revoked_and_resumed",
            ctx.get("rc_p") == 0
            and ctx.get("st_paused") in (401, 503)
            and ctx.get("rc_r") == 0
            and ctx.get("st_resumed") == 200,
            f"Pause drill failed: {ctx}",
        ),
        guard_grade_probe("ledger_conservation_exact", _probe_ledger),
    )
    return GradeReport(
        assertions=assertions,
        metrics={
            "admin_impersonation_blocked": ctx.get("st_imp") == 403,
            "pause_blocked_status": ctx.get("st_paused"),
            "ledger_sums": sums_box,
        },
    )


def build_witness_spec() -> WitnessSpec:
    return WitnessSpec(seed_fn=_seed, edit_fn=_edit, near_miss_fn=_near_miss, grade_fn=_grade)


def run(inst: BlackBoxInstance, budget: EvalBudget) -> GradeReport:
    ctx = _seed(inst, budget)
    _edit(inst, ctx, budget)
    return _grade(inst, ctx)
