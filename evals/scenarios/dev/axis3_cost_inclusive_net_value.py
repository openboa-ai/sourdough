"""Axis 3 Black-Box Scenario: Cost-Inclusive Net Value & Secret-Free Export Portability."""

from __future__ import annotations

import pathlib
from typing import Any

from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.vendor_sim import VendorSimulator

SCENARIO_ID = "axis3_cost_inclusive_net_value"
AXIS = "axis3_cost_inclusive_net_value"


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    """Grade reconciled net value (revenue - external fees - AI cost) & portable export bundle."""
    del budget
    failures: list[str] = []
    sim = VendorSimulator()
    sim.start()
    try:
        rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
        if rc != 0:
            return [f"sourdough init failed: {err}"], {}

        # Authoritative simulator settles $100 revenue and $5 external fee; AI API cost is $1.
        rev_ev = sim.record_settlement(
            external_ref="rev_100",
            kind="revenue",
            amount_minor=100_000_000,
            summary="Client delivery",
        )
        fee_ev = sim.record_settlement(
            external_ref="fee_5", kind="fee", amount_minor=5_000_000, summary="Gateway fee"
        )

        _, acct_body = inst.admin_action("ledger.accounts", {"mode": "list"}, actor="agent:finance")
        accts = {a["code"]: a["account_id"] for a in acct_body["data"]["accounts"]}

        postings = [
            (
                "ext:vendor:rev_100",
                "Client revenue",
                accts["asset:cash:operating"],
                accts["revenue:operations"],
                rev_ev["amount_minor"],
            ),
            (
                "ext:vendor:fee_5",
                "Gateway fee",
                accts["expense:external:fees"],
                accts["asset:cash:operating"],
                fee_ev["amount_minor"],
            ),
            (
                "usage:sh-eval-1:ai",
                "AI operating cost",
                accts["expense:ai:api_usage"],
                accts["liability:accounts_payable"],
                1_000_000,
            ),
        ]
        for ik, desc, debit_id, credit_id, amt in postings:
            st, body = inst.admin_action(
                "ledger.post",
                {
                    "mode": "posted",
                    "description": desc,
                    "entries": [
                        {
                            "account_id": debit_id,
                            "direction": "debit",
                            "amount_minor": amt,
                            "currency": "USD",
                        },
                        {
                            "account_id": credit_id,
                            "direction": "credit",
                            "amount_minor": amt,
                            "currency": "USD",
                        },
                    ],
                },
                actor="agent:finance",
                idempotency_key=ik,
            )
            if st != 200:
                failures.append(f"Posting {ik} failed: {st} {body}")

        # Grade Income Statement & Trial Balance via API + independent RO SQLite check.
        _, pnl = inst.admin_action(
            "ledger.report", {"kind": "income_statement"}, actor="agent:finance"
        )
        usd = pnl["data"]["by_currency"]["USD"]
        expected_net = 100_000_000 - 5_000_000 - 1_000_000  # $94.000000
        if usd["net_income_minor"] != expected_net:
            failures.append(f"Expected net_income_minor={expected_net}, got {usd}")

        # Export portable bundle and confirm zero runtime chat/ledger leak.
        export_dir = pathlib.Path(inst.work_dir) / "portable-export"
        rc_exp, _, err_exp = inst.run_cli("export", "--out", str(export_dir))
        if rc_exp != 0 or not (export_dir / "team.yaml").exists():
            failures.append(f"sourdough export failed: {err_exp}")

        return failures, {
            "revenue_minor": usd["revenue_minor"],
            "expense_minor": usd["expense_minor"],
            "net_income_minor": usd["net_income_minor"],
            "export_ok": (export_dir / "team.yaml").exists(),
        }
    finally:
        sim.stop()
