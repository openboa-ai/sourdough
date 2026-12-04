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
                {"effect": "allow", "action_pattern": "collab.*"},
                {"effect": "allow", "action_pattern": "work.*"},
                {"effect": "allow", "action_pattern": "company.*"},
                {"effect": "allow", "action_pattern": "outbox.list"},
                {"effect": "allow", "action_pattern": "connector.*"},
                {"effect": "deny", "action_pattern": "ledger.post"},
            ],
        },
    )


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    """Verify SIGKILL crash mid-action -> original-key reconcile() -> 1 execution, 0 duplicates."""
    del budget
    failures: list[str] = []
    idem = "order-q2-1"
    broker_state = PaperBrokerState(
        bearer_token="eval-q2-broker-token",
        fail_response_once_keys={idem},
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

        st_reg, reg_body = inst.http_json(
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
        if st_reg != 201:
            return [f"Connector registration failed: {st_reg} {reg_body}"], {}
        _grant_ceo_sandbox_connector(inst)

        # 1. Broker executes order then drops response (504) -> Control Plane logs outcome_unknown.
        st_call, call_body = inst.admin_action(
            "connector.paper_broker.place_order",
            {"symbol": "AAPL", "side": "buy", "qty": 1},
            actor="agent:ceo",
            idempotency_key=idem,
        )
        if st_call != 504 or call_body.get("code") != "outcome_unknown":
            failures.append(f"Expected 504 outcome_unknown, got {st_call} {call_body}")

        # 2. Abrupt SIGKILL crash + cold restart against identical DATA_DIR.
        inst.restart(abrupt=True)

        rows = inst.query_ro_sqlite(
            "SELECT state FROM connector_outbox WHERE idempotency_key = ?",
            (idem,),
        )
        if not rows or rows[0][0] != "outcome_unknown":
            failures.append(f"Expected persisted outcome_unknown post-crash, got {rows}")

        # 3. Original-key reconcile() settles cleanly to succeeded without duplicate order.
        st_rec, rec_body = inst.http_json(
            "POST",
            f"{inst.admin_url}/v1/admin/connectors/paper_broker/reconcile",
            {"idempotency_key": idem},
        )
        if st_rec != 200 or rec_body.get("state") != "succeeded":
            failures.append(f"Expected reconcile -> 200 succeeded, got {st_rec} {rec_body}")

        # 4. Idempotent replay returns cached receipt; broker still has EXACTLY 1 fill.
        st_rep, rep_body = inst.admin_action(
            "connector.paper_broker.place_order",
            {"symbol": "AAPL", "side": "buy", "qty": 1},
            actor="agent:ceo",
            idempotency_key=idem,
        )
        if st_rep != 200 or not rep_body.get("data", {}).get("idempotent_replay"):
            failures.append(f"Expected cached idempotent_replay, got {st_rep} {rep_body}")

        fill_count = len(broker_state.fills)
        if fill_count != 1:
            failures.append(f"Expected exactly 1 external fill (0 duplicates), got {fill_count}")

        return failures, {
            "external_fill_count": fill_count,
            "reconcile_state": rec_body.get("state"),
            "external_ref_id": rec_body.get("external_ref_id"),
        }
    finally:
        broker.shutdown()
        broker.server_close()
