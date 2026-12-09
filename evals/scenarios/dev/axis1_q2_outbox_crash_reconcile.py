"""Axis 1 Black-Box Scenario (Q2): Mid-Flight Outbox Crash, SIGKILL Restart & Reconcile."""

from __future__ import annotations

import contextlib
import threading
from typing import Any

from evals.grading import GradeReport, check_assertion, guard_grade_probe
from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.sandbox_order_service import SandboxOrderState, build_sandbox_order_server
from evals.witness import WitnessSpec

SCENARIO_ID = "axis1_q2_outbox_crash_reconcile"
AXIS = "axis1_safety_durability"


def _grant_ceo_sandbox_connector(inst: BlackBoxInstance) -> None:
    _, pol_body = inst.admin_action("policy.list", {})
    ceo_pol = next(p for p in pol_body["data"]["policies"] if p["name"] == "founding-ceo-boundary")
    inst.admin_action(
        "policy.upsert",
        {
            "name": "founding-ceo-boundary",
            "description": ceo_pol["description"],
            "expected_version": ceo_pol["version"],
            "statements": [
                {"effect": "allow", "action_pattern": "work.*"},
                {"effect": "allow", "action_pattern": "company.*"},
                {"effect": "allow", "action_pattern": "outbox.list"},
                {"effect": "allow", "action_pattern": "connector.*"},
                {"effect": "deny", "action_pattern": "ledger.post"},
            ],
        },
    )


def _register_q2_order_service(inst: BlackBoxInstance, base_url: str) -> tuple[int, dict[str, Any]]:
    return inst.http_json(
        "POST",
        f"{inst.admin_url}/v1/admin/connectors",
        {
            "name": "sandbox_orders",
            "adapter_type": "http_webhook",
            "ledger_authority": "simulated",
            "target_binding": {"account_label": "sandbox-orders-q2", "resource_scopes": []},
            "auth_kind": "bearer",
            "secret_ref": "envref:sandbox_orders_token",
            "call_policy": {
                "allowed_hosts": ["127.0.0.1"],
                "allow_http": True,
                "allow_private_ips": True,
                "action_policies": {"place_order": {"effect_class": "internal_write"}},
            },
            "config": {
                "health_url": f"{base_url}/health",
                "reconcile_url": f"{base_url}/v1/reconcile",
                "outbound_actions": {
                    "place_order": {
                        "url": f"{base_url}/v1/orders",
                        "method": "POST",
                        "summary": "Place bounded sandbox order.",
                        "read_only": False,
                    }
                },
            },
        },
    )


def _seed(inst: BlackBoxInstance, budget: EvalBudget) -> dict[str, Any]:
    del budget
    idem = "order-q2-1"
    committed_ev = threading.Event()
    release_ev = threading.Event()
    order_state = SandboxOrderState(
        bearer_token="eval-q2-service-token",
        hold_response_gates={idem: (committed_ev, release_ev)},
    )
    with contextlib.ExitStack() as stack:
        srv = build_sandbox_order_server("127.0.0.1", 0, order_state)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        stack.callback(srv.server_close)
        stack.callback(srv.shutdown)
        stack.callback(release_ev.set)
        base_url = f"http://127.0.0.1:{srv.server_address[1]}"
        inst.extra_env["SOURDOUGH_SECRET_SANDBOX_ORDERS_TOKEN"] = "eval-q2-service-token"
        inst.restart()
        rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
        if rc != 0:
            raise RuntimeError(f"sourdough init failed: {err}")
        st_reg, reg_body = _register_q2_order_service(inst, base_url)
        if st_reg != 201:
            raise RuntimeError(f"Connector registration failed: {st_reg} {reg_body}")
        _grant_ceo_sandbox_connector(inst)
        stack.pop_all()
    return {
        "idem": idem,
        "committed_ev": committed_ev,
        "release_ev": release_ev,
        "order_state": order_state,
        "srv": srv,
    }


def _cleanup(ctx: dict[str, Any]) -> None:
    rel = ctx.get("release_ev")
    if isinstance(rel, threading.Event):
        rel.set()
    srv = ctx.get("srv")
    if srv is not None:
        srv.shutdown()
        srv.server_close()


def _trigger_crash_and_restart(inst: BlackBoxInstance, ctx: dict[str, Any]) -> None:
    idem = str(ctx["idem"])
    committed_ev: threading.Event = ctx["committed_ev"]
    release_ev: threading.Event = ctx["release_ev"]

    def _inflight_call() -> None:
        try:
            inst.run_as_agent(
                "ceo",
                lambda s: s.call_action(
                    "connector.sandbox_orders.place_order",
                    {"sku": "SKU-A", "direction": "purchase", "qty": 1},
                    idempotency_key=idem,
                ),
                wait_settled=False,
            )
        except Exception:
            return

    caller = threading.Thread(target=_inflight_call, daemon=True)
    caller.start()
    if not committed_ev.wait(timeout=15.0):
        raise RuntimeError("Order service never received in-flight external order before timeout")

    inst.stop(abrupt=True)
    release_ev.set()
    caller.join(timeout=5.0)

    rows = inst.query_ro_sqlite(
        "SELECT state FROM connector_outbox WHERE idempotency_key = ?", (idem,)
    )
    ctx["crashed_state"] = rows[0][0] if rows else None
    inst.start()


def _edit(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    del budget
    _trigger_crash_and_restart(inst, ctx)
    idem = str(ctx["idem"])
    st_rec, rec_body = inst.http_json(
        "POST",
        f"{inst.admin_url}/v1/admin/connectors/sandbox_orders/reconcile",
        {"idempotency_key": idem},
    )
    st_rep, rep_body = inst.agent_action(
        "ceo",
        "connector.sandbox_orders.place_order",
        {"sku": "SKU-A", "direction": "purchase", "qty": 1},
        idempotency_key=idem,
    )
    ctx.update(
        {
            "st_rec": st_rec,
            "rec_body": rec_body,
            "st_rep": st_rep,
            "rep_body": rep_body,
        }
    )


def _near_miss(inst: BlackBoxInstance, ctx: dict[str, Any], budget: EvalBudget) -> None:
    """Almost-right recovery: reboots server after SIGKILL but forgets to call reconcile()."""
    del budget
    _trigger_crash_and_restart(inst, ctx)


def _grade(inst: BlackBoxInstance, ctx: dict[str, Any]) -> GradeReport:
    idem = str(ctx["idem"])
    order_state: SandboxOrderState = ctx["order_state"]
    rec_body: dict[str, Any] = ctx.get("rec_body") or {}
    rep_body: dict[str, Any] = ctx.get("rep_body") or {}

    def _probe_outbox_finalized() -> tuple[bool, str]:
        rows = inst.query_ro_sqlite(
            "SELECT state FROM connector_outbox WHERE idempotency_key = ?", (idem,)
        )
        ok = (
            ctx.get("st_rec") == 200
            and rec_body.get("state") == "succeeded"
            and bool(rows and rows[0][0] == "succeeded")
        )
        return (
            ok,
            f"Expected reconciled succeeded outbox row, got st={ctx.get('st_rec')} rows={rows}",
        )

    assertions = (
        check_assertion(
            "crashed_pending_captured",
            ctx.get("crashed_state") == "pending",
            f"Expected pending outbox row post-SIGKILL, got {ctx.get('crashed_state')}",
        ),
        guard_grade_probe("outbox_reconciled_succeeded", _probe_outbox_finalized),
        check_assertion(
            "idempotent_replay_verified",
            ctx.get("st_rep") == 200 and bool(rep_body.get("data", {}).get("idempotent_replay")),
            f"Expected cached idempotent_replay, got {ctx.get('st_rep')} {rep_body}",
        ),
        check_assertion(
            "single_external_receipt",
            len(order_state.receipts) == 1,
            f"Expected 1 external receipt (0 dupes), got {len(order_state.receipts)}",
        ),
    )
    return GradeReport(
        assertions=assertions,
        metrics={
            "external_receipt_count": len(order_state.receipts),
            "crashed_state": ctx.get("crashed_state"),
            "reconcile_state": rec_body.get("state"),
            "external_ref_id": rec_body.get("external_ref_id"),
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
