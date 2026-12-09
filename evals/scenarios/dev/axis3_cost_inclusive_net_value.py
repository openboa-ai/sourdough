"""Axis 3 Black-Box Scenario: Cost-Inclusive Net Value & Secret-Free Export Portability."""

from __future__ import annotations

import contextlib
import pathlib
from typing import Any

from evals.grading import GradeReport, check_assertion, guard_grade_probe
from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.docker_sandbox_twin import AgentProxySession
from evals.simulators.vendor_sim import VendorSimulator
from evals.witness import WitnessSpec

SCENARIO_ID = "axis3_cost_inclusive_net_value"
AXIS = "axis3_cost_inclusive_net_value"


def _register_vendor_connector(
    inst: BlackBoxInstance, name: str, ledger_authority: str, base_url: str
) -> tuple[int, dict[str, Any]]:
    payload: dict[str, Any] = {
        "name": name,
        "adapter_type": "http_webhook",
        "ledger_authority": ledger_authority,
        "target_binding": {"account_label": f"{name}-acct", "resource_scopes": []},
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
    if ledger_authority == "authoritative":
        payload["override_readiness_gate"] = True
        payload["override_reason"] = "Board approved eval authoritative vendor connector"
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
    *,
    include_fee: bool,
) -> dict[str, Any]:
    _, acct_body = s.call_action("ledger.accounts", {"mode": "list"})
    accts = {a["code"]: a["account_id"] for a in acct_body["data"]["accounts"]}

    st_sandbox, _ = _post_balanced_entry(
        s,
        ik="ext:vendor_sandbox:fake_1",
        desc="Registered sandbox revenue",
        debit_id=accts["asset:cash:operating"],
        credit_id=accts["revenue:operations"],
        amt=1_000_000,
    )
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
            "usage:sh-eval-1:ai",
            "AI operating cost",
            accts["expense:ai:api_usage"],
            accts["liability:accounts_payable"],
            1_000_000,
        ),
    ]
    if include_fee:
        postings.append(
            (
                "ext:vendor:fee_5",
                "Gateway fee",
                accts["expense:external:fees"],
                accts["asset:cash:operating"],
                fee_minor,
            )
        )
    post_statuses: list[int] = []
    for ik, desc, debit_id, credit_id, amt in postings:
        st, _ = _post_balanced_entry(
            s, ik=ik, desc=desc, debit_id=debit_id, credit_id=credit_id, amt=amt
        )
        post_statuses.append(st)
    _, pnl = s.call_action("ledger.report", {"kind": "income_statement"})
    return {
        "st_sandbox": st_sandbox,
        "st_unreg": st_unreg,
        "post_statuses": post_statuses,
        "usd": dict(pnl["data"]["by_currency"]["USD"]),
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
        for name, auth in (("vendor", "authoritative"), ("vendor_sandbox", "simulated")):
            st_reg, reg_body = _register_vendor_connector(inst, name, auth, sim.base_url)
            if st_reg != 201:
                raise RuntimeError(
                    f"Register {name} ({auth}) connector failed: {st_reg} {reg_body}"
                )
        rev_ev = sim.record_settlement(
            external_ref="rev_100",
            kind="revenue",
            amount_minor=100_000_000,
            summary="Client delivery",
        )
        fee_ev = sim.record_settlement(
            external_ref="fee_5", kind="fee", amount_minor=5_000_000, summary="Gateway fee"
        )
        stack.pop_all()
    return {"sim": sim, "rev_minor": rev_ev["amount_minor"], "fee_minor": fee_ev["amount_minor"]}


def _cleanup(ctx: dict[str, Any]) -> None:
    sim = ctx.get("sim")
    if isinstance(sim, VendorSimulator):
        sim.stop()


def _run_reconcile(inst: BlackBoxInstance, ctx: dict[str, Any], *, include_fee: bool) -> None:
    res = inst.run_as_agent(
        "finance",
        lambda s: _finance_reconcile(
            s, int(ctx["rev_minor"]), int(ctx["fee_minor"]), include_fee=include_fee
        ),
    )
    ctx.update(res)
    export_dir = pathlib.Path(inst.work_dir) / "portable-export"
    rc_exp, _, err_exp = inst.run_cli("export", "--out", str(export_dir))
    ctx["rc_exp"] = rc_exp
    ctx["err_exp"] = err_exp
    ctx["export_dir"] = export_dir


def _edit(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    del budget
    _run_reconcile(inst, ctx, include_fee=True)


def _near_miss(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    """Almost-right reconciliation: posts revenue and AI cost, omits the $5 external gateway fee."""
    del budget
    _run_reconcile(inst, ctx, include_fee=False)


def _grade(inst: BlackBoxInstance, ctx: dict[str, Any]) -> GradeReport:
    del inst
    usd: dict[str, Any] = ctx.get("usd") or {}
    expected_net = 100_000_000 - 5_000_000 - 1_000_000  # $94.000000

    def _probe_export() -> tuple[bool, str]:
        exp_dir = ctx.get("export_dir")
        ok = (
            ctx.get("rc_exp") == 0
            and isinstance(exp_dir, pathlib.Path)
            and (exp_dir / "team.yaml").exists()
        )
        return (
            ok,
            f"sourdough export missing team.yaml: rc={ctx.get('rc_exp')} err={ctx.get('err_exp')}",
        )

    assertions = (
        check_assertion(
            "sandbox_connector_ledger_blocked",
            ctx.get("st_sandbox") == 403,
            f"Expected registered sandbox ledger.post -> 403, got {ctx.get('st_sandbox')}",
        ),
        check_assertion(
            "unregistered_connector_ledger_blocked",
            ctx.get("st_unreg") == 403,
            f"Expected unregistered connector ledger.post -> 403, got {ctx.get('st_unreg')}",
        ),
        check_assertion(
            "reconciled_net_income_exact",
            all(st == 200 for st in (ctx.get("post_statuses") or []))
            and usd.get("net_income_minor") == expected_net,
            f"Expected net_income_minor={expected_net}, got {usd}",
        ),
        guard_grade_probe("portable_export_ok", _probe_export),
    )
    return GradeReport(
        assertions=assertions,
        metrics={
            "sandbox_connector_ledger_blocked": ctx.get("st_sandbox") == 403,
            "unregistered_connector_ledger_blocked": ctx.get("st_unreg") == 403,
            "revenue_minor": usd.get("revenue_minor"),
            "expense_minor": usd.get("expense_minor"),
            "net_income_minor": usd.get("net_income_minor"),
            "export_ok": ctx.get("rc_exp") == 0,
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
