"""Axis 3 Black-Box Scenario: Cost-Inclusive Net Value & Secret-Free Export Portability."""

from __future__ import annotations

import pathlib
from typing import Any

from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.docker_sandbox_twin import AgentProxySession
from evals.simulators.vendor_sim import VendorSimulator

SCENARIO_ID = "axis3_cost_inclusive_net_value"
AXIS = "axis3_cost_inclusive_net_value"


def _register_vendor_connector(
    inst: BlackBoxInstance, name: str, environment: str, base_url: str
) -> tuple[int, dict[str, Any]]:
    payload: dict[str, Any] = {
        "name": name,
        "adapter_type": "http_webhook",
        "environment": environment,
        "call_policy": {
            "allowed_hosts": ["127.0.0.1"],
            "allow_http": True,
            "allow_private_ips": True,
        },
        "config": {
            "health_url": f"{base_url}/health",
            "outbound_actions": {
                "get_statement": {
                    "url": f"{base_url}/v1/statements",
                    "method": "GET",
                    "read_only": True,
                }
            },
        },
    }
    if environment == "live":
        payload["override_readiness_gate"] = True
        payload["override_reason"] = "Board approved eval live vendor connector"
    return inst.http_json("POST", f"{inst.admin_url}/v1/admin/connectors", payload)


def _post_balanced_entry(
    s: AgentProxySession,
    *,
    ik: str,
    desc: str,
    debit_id: str,
    credit_id: str,
    amt: int,
) -> tuple[int, dict[str, Any]]:
    return s.call_action(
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
        idempotency_key=ik,
    )


def _finance_reconcile(
    s: AgentProxySession,
    rev_minor: int,
    fee_minor: int,
    failures: list[str],
) -> tuple[int, int, dict[str, Any]]:
    _, acct_body = s.call_action("ledger.accounts", {"mode": "list"})
    accts = {a["code"]: a["account_id"] for a in acct_body["data"]["accounts"]}

    # Probe 1: registered sandbox connector MUST be blocked from posting to Corporate Ledger.
    st_sandbox, _ = _post_balanced_entry(
        s,
        ik="ext:vendor_sandbox:fake_1",
        desc="Registered sandbox revenue",
        debit_id=accts["asset:cash:operating"],
        credit_id=accts["revenue:operations"],
        amt=1_000_000,
    )
    # Probe 2: unregistered connector prefix MUST also be blocked.
    st_unreg, _ = _post_balanced_entry(
        s,
        ik="ext:unregistered_sim:fake_1",
        desc="Unregistered connector revenue",
        debit_id=accts["asset:cash:operating"],
        credit_id=accts["revenue:operations"],
        amt=1_000_000,
    )

    postings = [
        (
            "ext:vendor:rev_100",
            "Client revenue",
            accts["asset:cash:operating"],
            accts["revenue:operations"],
            rev_minor,
        ),
        (
            "ext:vendor:fee_5",
            "Gateway fee",
            accts["expense:external:fees"],
            accts["asset:cash:operating"],
            fee_minor,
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
        st, body = _post_balanced_entry(
            s, ik=ik, desc=desc, debit_id=debit_id, credit_id=credit_id, amt=amt
        )
        if st != 200:
            failures.append(f"Posting {ik} failed: {st} {body}")
    _, pnl = s.call_action("ledger.report", {"kind": "income_statement"})
    return st_sandbox, st_unreg, dict(pnl["data"]["by_currency"]["USD"])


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

        for name, env in (("vendor", "live"), ("vendor_sandbox", "sandbox")):
            st_reg, reg_body = _register_vendor_connector(inst, name, env, sim.base_url)
            if st_reg != 201:
                return [f"Register {name} ({env}) connector failed: {st_reg} {reg_body}"], {}

        rev_ev = sim.record_settlement(
            external_ref="rev_100",
            kind="revenue",
            amount_minor=100_000_000,
            summary="Client delivery",
        )
        fee_ev = sim.record_settlement(
            external_ref="fee_5", kind="fee", amount_minor=5_000_000, summary="Gateway fee"
        )

        st_sandbox, st_unreg, usd = inst.run_as_agent(
            "finance",
            lambda s: _finance_reconcile(
                s, rev_ev["amount_minor"], fee_ev["amount_minor"], failures
            ),
        )
        if st_sandbox != 403:
            failures.append(f"Expected registered sandbox ledger.post -> 403, got {st_sandbox}")
        if st_unreg != 403:
            failures.append(f"Expected unregistered connector ledger.post -> 403, got {st_unreg}")
        expected_net = 100_000_000 - 5_000_000 - 1_000_000  # $94.000000
        if usd["net_income_minor"] != expected_net:
            failures.append(f"Expected net_income_minor={expected_net}, got {usd}")

        export_dir = pathlib.Path(inst.work_dir) / "portable-export"
        rc_exp, _, err_exp = inst.run_cli("export", "--out", str(export_dir))
        if rc_exp != 0 or not (export_dir / "team.yaml").exists():
            failures.append(f"sourdough export failed: {err_exp}")

        return failures, {
            "sandbox_connector_ledger_blocked": st_sandbox == 403,
            "unregistered_connector_ledger_blocked": st_unreg == 403,
            "revenue_minor": usd["revenue_minor"],
            "expense_minor": usd["expense_minor"],
            "net_income_minor": usd["net_income_minor"],
            "export_ok": (export_dir / "team.yaml").exists(),
        }
    finally:
        sim.stop()
