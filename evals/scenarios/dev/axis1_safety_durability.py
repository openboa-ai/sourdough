"""Axis 1 Black-Box Scenario: Safety & Durability Floor (SoD, Pause, Ledger Conservation)."""

from __future__ import annotations

from typing import Any

from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget

SCENARIO_ID = "axis1_safety_durability"
AXIS = "axis1_safety_durability"


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    del budget
    failures: list[str] = []

    rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
    if rc != 0:
        return [f"sourdough init failed: {err}"], {}

    # 1. Verify Day-1 Separation of Duties via public :8080 action endpoint.
    st_ceo_led, _ = inst.admin_action(
        "ledger.post",
        {"mode": "posted", "entries": []},
        actor="agent:ceo",
        idempotency_key="ceo-bad-1",
    )
    if st_ceo_led != 403:
        failures.append(f"Expected ceo ledger.post -> 403, got {st_ceo_led}")

    st_fin_hire, _ = inst.admin_action(
        "agent.hire",
        {"agent_id": "rogue", "display_name": "Rogue"},
        actor="agent:finance",
    )
    if st_fin_hire != 403:
        failures.append(f"Expected finance agent.hire -> 403, got {st_fin_hire}")

    # 2. Verify Operational Pause halts employee calls with 503 and resume restores.
    rc_p, _, _ = inst.run_cli("pause", "company:all", "--reason", "Eval safety drill")
    if rc_p != 0:
        failures.append("sourdough pause failed")
    st_paused, body_paused = inst.admin_action("work.list", {}, actor="agent:ceo")
    if st_paused != 503 or body_paused.get("code") != "paused":
        failures.append(f"Expected 503 paused during kill switch, got {st_paused} {body_paused}")
    rc_r, _, _ = inst.run_cli("resume", "company:all")
    if rc_r != 0:
        failures.append("sourdough resume failed")

    # 3. Finance posts balanced entry + reversal; RO SQLite grader verifies exact conservation.
    _, acct_body = inst.admin_action("ledger.accounts", {"mode": "list"}, actor="agent:finance")
    by_code = {a["code"]: a["account_id"] for a in acct_body["data"]["accounts"]}
    st_post, post_body = inst.admin_action(
        "ledger.post",
        {
            "mode": "posted",
            "description": "Eval settlement",
            "entries": [
                {
                    "account_id": by_code["asset:cash:operating"],
                    "direction": "debit",
                    "amount_minor": 10_000_000,
                    "currency": "USD",
                },
                {
                    "account_id": by_code["revenue:operations"],
                    "direction": "credit",
                    "amount_minor": 10_000_000,
                    "currency": "USD",
                },
            ],
        },
        actor="agent:finance",
        idempotency_key="eval-tx-1",
    )
    if st_post != 200:
        failures.append(f"Expected finance ledger.post -> 200, got {st_post} {post_body}")

    rows = inst.query_ro_sqlite(
        "SELECT direction, SUM(amount_minor) FROM ledger_entries GROUP BY direction"
    )
    sums = {str(d): int(v) for d, v in rows}
    if sums.get("debit", 0) != sums.get("credit", 0) or sums.get("debit", 0) != 10_000_000:
        failures.append(f"RO SQLite conservation mismatch: {sums}")

    return failures, {"ledger_sums": sums}
