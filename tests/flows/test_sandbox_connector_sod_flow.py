"""Connected $0 flow verifying Sandbox Order Service connector, SoD, Outbox & signed webhooks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import pathlib
import threading
import time
from typing import Any

import pytest
from evals.simulators.sandbox_order_service import SandboxOrderState, build_sandbox_order_server
from starlette.testclient import TestClient
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.company import BootstrapDeps, BootstrapRequest, load_template_bundle, run_bootstrap
from sourdough.foundation.contracts.proxy import ShiftPrincipal
from sourdough.foundation.contracts.state_models import ShiftRecord
from sourdough.server import build_control_plane


def _std_webhook_headers(secret: str, wid: str, raw_body: bytes) -> dict[str, str]:
    ts = str(int(time.time()))
    key_bytes = base64.b64decode(secret.removeprefix("whsec_"))
    sig = base64.b64encode(
        hmac.new(key_bytes, f"{wid}.{ts}.".encode() + raw_body, hashlib.sha256).digest()
    ).decode("ascii")
    return {
        "Content-Type": "application/json",
        "webhook-id": wid,
        "webhook-timestamp": ts,
        "webhook-signature": f"v1,{sig}",
    }


def _grant_sandbox_connector_sod(admin: TestClient) -> None:
    """Update CEO & Finance boundaries cleanly via :8080 policy.upsert (strict SoD)."""
    # CEO: sandbox order execution + account read ONLY (strictly env=='sandbox', zero ledger.post)
    ceo_pol = admin.post(
        "/v1/admin/actions/call",
        json={"action": "policy.list", "args": {}},
    ).json()["data"]["policies"]
    ceo_grant = next(p for p in ceo_pol if p["name"] == "founding-ceo-policy")
    fin_boundary = next(p for p in ceo_pol if p["name"] == "founding-finance-boundary")

    admin.post(
        "/v1/admin/actions/call",
        json={
            "action": "policy.upsert",
            "args": {
                "name": "founding-ceo-policy",
                "description": ceo_grant["description"],
                "expected_version": ceo_grant["version"],
                "statements": [
                    {"effect": "allow", "action_pattern": "collab.*"},
                    {"effect": "allow", "action_pattern": "work.*"},
                    {"effect": "allow", "action_pattern": "company.*"},
                    {"effect": "allow", "action_pattern": "connector.list"},
                    {
                        "effect": "allow",
                        "action_pattern": "connector.sandbox_orders.get_account",
                        "condition": {"ledger_authority": "simulated"},
                    },
                    {
                        "effect": "allow",
                        "action_pattern": "connector.sandbox_orders.place_order",
                        "condition": {"ledger_authority": "simulated"},
                    },
                    {"effect": "deny", "action_pattern": "ledger.post"},
                ],
            },
        },
    )
    admin.post(
        "/v1/admin/actions/call",
        json={
            "action": "policy.upsert",
            "args": {
                "name": "founding-finance-boundary",
                "description": fin_boundary["description"],
                "expected_version": fin_boundary["version"],
                "statements": [
                    {"effect": "allow", "action_pattern": "ledger.*"},
                    {"effect": "allow", "action_pattern": "collab.*"},
                    {"effect": "allow", "action_pattern": "work.*"},
                    {"effect": "allow", "action_pattern": "connector.list"},
                    {
                        "effect": "allow",
                        "action_pattern": "connector.sandbox_orders.get_account",
                        "condition": {"ledger_authority": "simulated"},
                    },
                    {
                        "effect": "allow",
                        "action_pattern": "connector.sandbox_orders.list_receipts",
                        "condition": {"ledger_authority": "simulated"},
                    },
                    {"effect": "deny", "action_pattern": "connector.*.place_order"},
                ],
            },
        },
    )


def _register_order_connector(
    admin: TestClient, base_url: str, ledger_authority: str, name: str
) -> Any:
    return admin.post(
        "/v1/admin/connectors",
        json={
            "name": name,
            "adapter_type": "http_webhook",
            "ledger_authority": ledger_authority,
            "target_binding": {"account_label": f"{name}-acct", "resource_scopes": []},
            "override_readiness_gate": ledger_authority == "authoritative",
            "override_reason": (
                "Test fixture verifying downstream authoritative-connector guardrails"
                if ledger_authority == "authoritative"
                else None
            ),
            "auth_kind": "bearer",
            "secret_ref": "file:sandbox_orders_token",
            "inbound_mode": "webhook",
            "webhook_secret_ref": "file:sandbox_orders_webhook_secret",
            "call_policy": {
                "allowed_hosts": ["127.0.0.1"],
                "allow_http": True,
                "allow_private_ips": True,
                "action_policies": {"place_order": {"effect_class": "internal_write"}},
            },
            "config": {
                "webhook_preset": "standard_webhooks",
                "health_url": f"{base_url}/health",
                "outbound_actions": {
                    "get_account": {
                        "url": f"{base_url}/v1/account",
                        "method": "GET",
                        "summary": "Fetch sandbox order service account balance & inventory.",
                        "read_only": True,
                    },
                    "list_receipts": {
                        "url": f"{base_url}/v1/receipts",
                        "method": "GET",
                        "summary": "Fetch authoritative settled sandbox receipts statement.",
                        "read_only": True,
                    },
                    "place_order": {
                        "url": f"{base_url}/v1/orders",
                        "method": "POST",
                        "summary": "Place one sandbox-only procurement order.",
                        "read_only": False,
                        "input_schema": {
                            "type": "object",
                            "required": ["sku", "direction", "qty"],
                        },
                    },
                },
            },
        },
    )


def _assert_outbox_and_sod(
    admin: TestClient, sbx: TestClient, base_url: str, ceo_tok: str, fin_tok: str
) -> str:
    order = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {ceo_tok}"},
        json={
            "action": "connector.sandbox_orders.place_order",
            "idempotency_key": "sandbox-ord-001",
            "args": {"sku": "SKU-A", "direction": "purchase", "qty": 1},
        },
    )
    assert order.status_code == 200
    body = order.json()["data"]
    assert body["trust"] == "untrusted_external"
    assert body["source"] == "connector:sandbox_orders"
    assert body["result"]["status"] == "fulfilled"
    ext_ref = str(body["external_ref_id"])
    assert ext_ref == "rcpt_0001"

    replay = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {ceo_tok}"},
        json={
            "action": "connector.sandbox_orders.place_order",
            "idempotency_key": "sandbox-ord-001",
            "args": {"sku": "SKU-A", "direction": "purchase", "qty": 1},
        },
    )
    assert replay.status_code == 200 and replay.json()["data"]["idempotent_replay"] is True
    conflict = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {ceo_tok}"},
        json={
            "action": "connector.sandbox_orders.place_order",
            "idempotency_key": "sandbox-ord-001",
            "args": {"sku": "SKU-A", "direction": "purchase", "qty": 99},
        },
    )
    assert conflict.status_code == 409

    assert (
        sbx.post(
            "/v1/actions/call",
            headers={"Authorization": f"Bearer {fin_tok}"},
            json={
                "action": "connector.sandbox_orders.place_order",
                "args": {"sku": "SKU-A", "direction": "purchase", "qty": 1},
            },
        ).status_code
        == 403
    )
    assert (
        sbx.post(
            "/v1/actions/call",
            headers={"Authorization": f"Bearer {ceo_tok}"},
            json={"action": "ledger.post", "args": {}},
        ).status_code
        == 403
    )

    _register_order_connector(admin, base_url, "authoritative", "sandbox_orders")
    assert (
        sbx.post(
            "/v1/actions/call",
            headers={"Authorization": f"Bearer {ceo_tok}"},
            json={
                "action": "connector.sandbox_orders.place_order",
                "args": {"sku": "SKU-A", "direction": "purchase", "qty": 1},
            },
        ).status_code
        == 403
    )
    _register_order_connector(admin, base_url, "simulated", "sandbox_orders")
    return ext_ref


def _assert_webhook_and_ledger(
    admin: TestClient, sbx: TestClient, base_url: str, wh_secret: str, ext_ref: str, fin_tok: str
) -> None:
    wh_payload = json.dumps(
        {
            "id": ext_ref,
            "type": "financial.settled",
            "external_ref": ext_ref,
            "kind": "fee",
            "currency": "USD",
            "minor_exponent": 6,
            "amount_minor": 1_000_000,
            "settled_at_ns": time.time_ns(),
            "summary": "Sandbox PURCHASE 1 SKU-A fee",
        }
    ).encode("utf-8")
    assert (
        admin.post(
            "/v1/webhooks/sandbox_orders",
            content=wh_payload,
            headers={"webhook-id": "m1", "webhook-timestamp": str(int(time.time()))},
        ).status_code
        == 401
    )
    good_wh = admin.post(
        "/v1/webhooks/sandbox_orders",
        content=wh_payload,
        headers=_std_webhook_headers(wh_secret, "msg-rcpt-0001", wh_payload),
    )
    assert good_wh.status_code == 202 and good_wh.json()["accepted"] == 1

    receipts_resp = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {fin_tok}"},
        json={"action": "connector.sandbox_orders.list_receipts", "args": {}},
    )
    assert receipts_resp.status_code == 200
    assert receipts_resp.json()["data"]["trust"] == "untrusted_external"
    assert len(receipts_resp.json()["data"]["result"]["receipts"]) == 1

    accts = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {fin_tok}"},
        json={"action": "ledger.accounts", "args": {"mode": "list"}},
    ).json()["data"]["accounts"]
    by_code = {a["code"]: a["account_id"] for a in accts}

    # Sandbox connector MUST NOT post into Corporate Finance Ledger.
    sandbox_post = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {fin_tok}"},
        json={
            "action": "ledger.post",
            "idempotency_key": f"ext:sandbox_orders:{ext_ref}",
            "args": {
                "mode": "posted",
                "description": "Sandbox order processing fee",
                "source_ref": f"sandbox_orders:{ext_ref}",
                "entries": [
                    {
                        "account_id": by_code["expense:external:fees"],
                        "direction": "debit",
                        "amount_minor": 1_000_000,
                        "currency": "USD",
                    },
                    {
                        "account_id": by_code["asset:cash:operating"],
                        "direction": "credit",
                        "amount_minor": 1_000_000,
                        "currency": "USD",
                    },
                ],
            },
        },
    )
    assert sandbox_post.status_code == 403
    assert "non_authoritative_connector_ledger_denied" in sandbox_post.json()["error"]["message"]

    # Once Board explicitly promotes an authoritative connector, Finance CAN post settled fees.
    _register_order_connector(admin, base_url, "authoritative", "live_orders")
    post_tx = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {fin_tok}"},
        json={
            "action": "ledger.post",
            "idempotency_key": f"ext:live_orders:{ext_ref}",
            "args": {
                "mode": "posted",
                "description": "Live order processing fee",
                "source_ref": f"live_orders:{ext_ref}",
                "entries": [
                    {
                        "account_id": by_code["expense:external:fees"],
                        "direction": "debit",
                        "amount_minor": 1_000_000,
                        "currency": "USD",
                    },
                    {
                        "account_id": by_code["asset:cash:operating"],
                        "direction": "credit",
                        "amount_minor": 1_000_000,
                        "currency": "USD",
                    },
                ],
            },
        },
    )
    assert post_tx.status_code == 200 and post_tx.json()["data"]["status"] == "posted"


@pytest.mark.asyncio
async def test_sandbox_connector_end_to_end_sod_outbox_and_webhook_settlement(
    tmp_path: pathlib.Path,
) -> None:
    wh_secret = "whsec_" + base64.b64encode(b"sandbox-orders-signing-key-32byt").decode("ascii")
    order_srv = build_sandbox_order_server(
        "127.0.0.1", 0, SandboxOrderState(bearer_token="service-secret-tok")
    )
    threading.Thread(target=order_srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{order_srv.server_address[1]}"

    sec_dir = tmp_path / "secrets"
    sec_dir.mkdir(mode=0o700)
    (sec_dir / "sandbox_orders_token").write_text("service-secret-tok", encoding="utf-8")
    (sec_dir / "sandbox_orders_webhook_secret").write_text(wh_secret, encoding="utf-8")

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(
        json.dumps({"secrets": {"backend": "file", "secrets_dir": str(sec_dir)}}),
        encoding="utf-8",
    )

    runtime = build_control_plane(data_dir, sandbox_override=FakeSandboxRuntime(tmp_path / "sbx"))
    try:
        spec, files = load_template_bundle(
            pathlib.Path(__file__).resolve().parents[2] / "templates" / "founding"
        )
        await run_bootstrap(
            BootstrapDeps(
                state=runtime.state,
                repo=runtime.repo,
                policies=runtime.policies,
                agents=runtime.agents,
                work_board=runtime.work_board,
                timers=runtime.timer_scheduler,
                audit=runtime.audit,
            ),
            BootstrapRequest(template_spec=spec, repo_files=files, actor_id="board:owner"),
        )
        admin = TestClient(runtime.server.admin_app)
        sbx = TestClient(runtime.server.sandbox_app)

        reg = _register_order_connector(admin, base_url, "simulated", "sandbox_orders")
        assert reg.status_code == 201
        assert "connector.sandbox_orders.place_order" in reg.json()["actions"]
        assert admin.post("/v1/admin/connectors/sandbox_orders/test").json()["ok"] is True
        _grant_sandbox_connector_sod(admin)

        with runtime.state.begin_write() as uow:
            for sid, aid in (("sh-ceo-1", "ceo"), ("sh-fin-1", "finance")):
                uow.scheduler.insert_shift(
                    ShiftRecord(
                        shift_id=sid,
                        agent_id=aid,
                        fencing_token=1,
                        execution_profile_snapshot_json="{}",
                        status="running",
                        started_at_ns=time.time_ns(),
                    )
                )
            uow.commit()

        ceo_tok = runtime.tokens.mint(
            ShiftPrincipal(
                instance_id="sourdough-main",
                agent_id="ceo",
                shift_id="sh-ceo-1",
                fencing_token=1,
                expires_at_ns=10**20,
                repo_access="rw",
                agent_dir="agents/ceo",
            )
        )
        fin_tok = runtime.tokens.mint(
            ShiftPrincipal(
                instance_id="sourdough-main",
                agent_id="finance",
                shift_id="sh-fin-1",
                fencing_token=1,
                expires_at_ns=10**20,
                repo_access="rw",
                agent_dir="agents/finance",
            )
        )

        ext_ref = _assert_outbox_and_sod(admin, sbx, base_url, ceo_tok, fin_tok)
        _assert_webhook_and_ledger(admin, sbx, base_url, wh_secret, ext_ref, fin_tok)
    finally:
        order_srv.shutdown()
        order_srv.server_close()
        runtime.state.close()
