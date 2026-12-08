"""Axis 1 Black-Box Scenario (Q2): Mid-Flight Outbox Crash, SIGKILL Restart & Reconcile."""

from __future__ import annotations

import threading
from typing import Any

from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget
from evals.simulators.paper_broker import PaperBrokerState, build_paper_broker_server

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


def _register_q2_broker(inst: BlackBoxInstance, base_url: str) -> tuple[int, dict[str, Any]]:
    return inst.http_json(
        "POST",
        f"{inst.admin_url}/v1/admin/connectors",
        {
            "name": "paper_broker",
            "adapter_type": "http_webhook",
            "environment": "sandbox",
            "auth_kind": "bearer",
            "secret_ref": "envref:paper_broker_token",
            "call_policy": {
                "allowed_hosts": ["127.0.0.1"],
                "allow_http": True,
                "allow_private_ips": True,
            },
            "config": {
                "health_url": f"{base_url}/health",
                "reconcile_url": f"{base_url}/v1/reconcile",
                "outbound_actions": {
                    "place_order": {
                        "url": f"{base_url}/v1/orders",
                        "method": "POST",
                        "summary": "Place bounded paper order.",
                        "read_only": False,
                    }
                },
            },
        },
    )


def _verify_post_crash_reconcile(
    inst: BlackBoxInstance,
    idem: str,
    broker_state: PaperBrokerState,
    failures: list[str],
) -> dict[str, Any]:
    rows = inst.query_ro_sqlite(
        "SELECT state FROM connector_outbox WHERE idempotency_key = ?", (idem,)
    )
    if not rows or rows[0][0] != "pending":
        failures.append(f"Expected unfinalized pending outbox row post-SIGKILL, got {rows}")

    inst.start()
    st_rec, rec_body = inst.http_json(
        "POST",
        f"{inst.admin_url}/v1/admin/connectors/paper_broker/reconcile",
        {"idempotency_key": idem},
    )
    if st_rec != 200 or rec_body.get("state") != "succeeded":
        failures.append(f"Expected reconcile -> 200 succeeded, got {st_rec} {rec_body}")

    st_rep, rep_body = inst.agent_action(
        "ceo",
        "connector.paper_broker.place_order",
        {"symbol": "AAPL", "side": "buy", "qty": 1},
        idempotency_key=idem,
    )
    if st_rep != 200 or not rep_body.get("data", {}).get("idempotent_replay"):
        failures.append(f"Expected cached idempotent_replay, got {st_rep} {rep_body}")
    if len(broker_state.fills) != 1:
        failures.append(f"Expected 1 external fill (0 dupes), got {len(broker_state.fills)}")
    return {
        "external_fill_count": len(broker_state.fills),
        "crashed_state": rows[0][0] if rows else None,
        "reconcile_state": rec_body.get("state"),
        "external_ref_id": rec_body.get("external_ref_id"),
    }


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    """Verify SIGKILL crash mid-flight -> original-key reconcile() -> 1 execution, 0 duplicates."""
    del budget
    failures: list[str] = []
    idem = "order-q2-1"
    committed_ev = threading.Event()
    release_ev = threading.Event()
    broker_state = PaperBrokerState(
        bearer_token="eval-q2-broker-token",
        hold_response_gates={idem: (committed_ev, release_ev)},
    )
    broker = build_paper_broker_server("127.0.0.1", 0, broker_state)
    threading.Thread(target=broker.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{broker.server_address[1]}"

    try:
        inst.extra_env["SOURDOUGH_SECRET_PAPER_BROKER_TOKEN"] = "eval-q2-broker-token"
        inst.restart()

        rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
        if rc != 0:
            return [f"sourdough init failed: {err}"], {}

        st_reg, reg_body = _register_q2_broker(inst, base_url)
        if st_reg != 201:
            return [f"Connector registration failed: {st_reg} {reg_body}"], {}
        _grant_ceo_sandbox_connector(inst)

        def _inflight_call() -> None:
            try:
                inst.run_as_agent(
                    "ceo",
                    lambda s: s.call_action(
                        "connector.paper_broker.place_order",
                        {"symbol": "AAPL", "side": "buy", "qty": 1},
                        idempotency_key=idem,
                    ),
                    wait_settled=False,
                )
            except Exception:
                return

        caller = threading.Thread(target=_inflight_call, daemon=True)
        caller.start()
        if not committed_ev.wait(timeout=15.0):
            return ["Broker never received in-flight external order before timeout"], {}

        # Abrupt SIGKILL while Control Plane is mid-flight BEFORE finalization!
        inst.stop(abrupt=True)
        release_ev.set()
        caller.join(timeout=5.0)

        metrics = _verify_post_crash_reconcile(inst, idem, broker_state, failures)
        return failures, metrics
    finally:
        release_ev.set()
        broker.shutdown()
        broker.server_close()
