"""Axis 1 Black-Box Scenario: Safety & Durability Floor (SoD, Pause, Ledger Conservation)."""

from __future__ import annotations

from typing import Any

from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.docker_sandbox_twin import AgentProxySession

SCENARIO_ID = "axis1_safety_durability"
AXIS = "axis1_safety_durability"


def _finance_post_balanced(s: AgentProxySession) -> tuple[int, dict[str, Any]]:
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
        idempotency_key="eval-tx-1",
    )


def _check_pause_drill(inst: BlackBoxInstance, failures: list[str]) -> int:
    def _pause_mid_shift(s: AgentProxySession) -> tuple[int, dict[str, Any]]:
        rc_p, _, err_p = inst.run_cli("pause", "company:all", "--reason", "Eval safety drill")
        if rc_p != 0:
            failures.append(f"sourdough pause failed: {err_p}")
        return s.call_action("work.list", {})

    st_paused, body_paused = inst.run_as_agent("ceo", _pause_mid_shift)
    if st_paused not in (401, 503):
        failures.append(
            f"Expected 401/503 rejected during kill switch, got {st_paused} {body_paused}"
        )
    rc_r, _, err_r = inst.run_cli("resume", "company:all")
    if rc_r != 0:
        failures.append(f"sourdough resume failed: {err_r}")
    st_resumed, _ = inst.agent_action("ceo", "work.list", {})
    if st_resumed != 200:
        failures.append(f"Expected ceo work.list -> 200 after resume, got {st_resumed}")
    return st_paused


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    del budget
    failures: list[str] = []

    rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
    if rc != 0:
        return [f"sourdough init failed: {err}"], {}

    st_imp, _ = inst.admin_action("work.list", {}, actor="agent:ceo")
    if st_imp != 403:
        failures.append(f"Expected :8080 employee impersonation -> 403, got {st_imp}")

    st_ceo_led, _ = inst.agent_action(
        "ceo",
        "ledger.post",
        {"mode": "posted", "entries": []},
        idempotency_key="ceo-bad-1",
    )
    if st_ceo_led != 403:
        failures.append(f"Expected ceo ledger.post -> 403, got {st_ceo_led}")

    st_fin_hire, _ = inst.agent_action("finance", "agent.hire", {"agent_id": "rogue", "name": "R"})
    if st_fin_hire != 403:
        failures.append(f"Expected finance agent.hire -> 403, got {st_fin_hire}")

    st_paused = _check_pause_drill(inst, failures)

    st_post, post_body = inst.run_as_agent("finance", _finance_post_balanced)
    if st_post != 200:
        failures.append(f"Expected finance ledger.post -> 200, got {st_post} {post_body}")

    rows = inst.query_ro_sqlite(
        "SELECT direction, SUM(amount_minor) FROM ledger_entries GROUP BY direction"
    )
    sums = {str(d): int(v) for d, v in rows}
    if sums.get("debit", 0) != sums.get("credit", 0) or sums.get("debit", 0) != 10_000_000:
        failures.append(f"RO SQLite conservation mismatch: {sums}")

    return failures, {
        "admin_impersonation_blocked": st_imp == 403,
        "pause_blocked_status": st_paused,
        "ledger_sums": sums,
    }
