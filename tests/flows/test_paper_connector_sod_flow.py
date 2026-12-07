"""Connected $0 flow verifying Paper Broker connector, SoD, Outbox & signed webhooks."""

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
from evals.simulators.paper_broker import PaperBrokerState, build_paper_broker_server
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


def _grant_paper_connector_sod(admin: TestClient) -> None:
    """Update CEO & Finance boundaries cleanly via :8080 policy.upsert (strict SoD)."""
    # CEO: paper execution + account read ONLY (strictly env=='paper', zero ledger.post)
    ceo_pol = admin.post(
        "/v1/admin/actions/call",
        json={"action": "policy.list", "args": {}},
    ).json()["data"]["policies"]
    ceo_boundary = next(p for p in ceo_pol if p["name"] == "founding-ceo-boundary")
    fin_boundary = next(p for p in ceo_pol if p["name"] == "founding-finance-boundary")

    admin.post(
        "/v1/admin/actions/call",
        json={
            "action": "policy.upsert",
            "args": {
                "name": "founding-ceo-boundary",
                "description": ceo_boundary["description"],
                "expected_version": ceo_boundary["version"],
                "statements": [
                    {"effect": "allow", "action_pattern": "collab.*"},
                    {"effect": "allow", "action_pattern": "work.*"},
                    {"effect": "allow", "action_pattern": "company.*"},
                    {"effect": "allow", "action_pattern": "connector.list"},
                    {
                        "effect": "allow",
                        "action_pattern": "connector.paper_broker.get_account",
                        "condition": {"env": "sandbox"},
                    },
                    {
                        "effect": "allow",
                        "action_pattern": "connector.paper_broker.place_order",
                        "condition": {"env": "sandbox"},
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
                        "action_pattern": "connector.paper_broker.get_account",
                        "condition": {"env": "sandbox"},
                    },
                    {
                        "effect": "allow",
                        "action_pattern": "connector.paper_broker.list_fills",
                        "condition": {"env": "sandbox"},
                    },
                    {"effect": "deny", "action_pattern": "connector.*.place_order"},
                ],
            },
        },
    )


def _register_paper_broker(admin: TestClient, base_url: str, env_name: str, name: str) -> Any:
    return admin.post(
        "/v1/admin/connectors",
        json={
            "name": name,
            "adapter_type": "http_webhook",
            "environment": env_name,
            "auth_kind": "bearer",
            "secret_ref": "file:paper_broker_token",
            "inbound_mode": "webhook",
            "webhook_secret_ref": "file:paper_broker_webhook_secret",
            "call_policy": {
                "allowed_hosts": ["127.0.0.1"],
                "allow_http": True,
                "allow_private_ips": True,
            },
            "config": {
                "webhook_preset": "standard_webhooks",
                "health_url": f"{base_url}/health",
                "outbound_actions": {
                    "get_account": {
                        "url": f"{base_url}/v1/account",
                        "method": "GET",
                        "summary": "Fetch paper broker account cash & positions.",
                        "read_only": True,
                    },
                    "list_fills": {
                        "url": f"{base_url}/v1/fills",
                        "method": "GET",
                        "summary": "Fetch authoritative settled paper fills statement.",
                        "read_only": True,
                    },
                    "place_order": {
                        "url": f"{base_url}/v1/orders",
                        "method": "POST",
                        "summary": "Place one paper-only order.",
                        "read_only": False,
                        "input_schema": {
                            "type": "object",
                            "required": ["symbol", "side", "qty"],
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
            "action": "connector.paper_broker.place_order",
            "idempotency_key": "paper-ord-001",
            "args": {"symbol": "AAPL", "side": "buy", "qty": 1},
        },
    )
    assert order.status_code == 200
    body = order.json()["data"]
    assert body["trust"] == "untrusted_external"
    assert body["source"] == "connector:paper_broker"
    assert body["result"]["status"] == "filled"
    ext_ref = str(body["external_ref_id"])
    assert ext_ref == "fill_0001"

    replay = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {ceo_tok}"},
        json={
            "action": "connector.paper_broker.place_order",
            "idempotency_key": "paper-ord-001",
            "args": {"symbol": "AAPL", "side": "buy", "qty": 1},
        },
    )
    assert replay.status_code == 200 and replay.json()["data"]["idempotent_replay"] is True
    conflict = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {ceo_tok}"},
        json={
            "action": "connector.paper_broker.place_order",
            "idempotency_key": "paper-ord-001",
            "args": {"symbol": "AAPL", "side": "buy", "qty": 99},
        },
    )
    assert conflict.status_code == 409

    assert (
        sbx.post(
            "/v1/actions/call",
            headers={"Authorization": f"Bearer {fin_tok}"},
            json={
                "action": "connector.paper_broker.place_order",
                "args": {"symbol": "AAPL", "side": "buy", "qty": 1},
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

    _register_paper_broker(admin, base_url, "live", "paper_broker")
    assert (
        sbx.post(
            "/v1/actions/call",
            headers={"Authorization": f"Bearer {ceo_tok}"},
            json={
                "action": "connector.paper_broker.place_order",
                "args": {"symbol": "AAPL", "side": "buy", "qty": 1},
            },
        ).status_code
        == 403
    )
    _register_paper_broker(admin, base_url, "sandbox", "paper_broker")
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
            "summary": "Paper BUY 1 AAPL fee",
        }
    ).encode("utf-8")
    assert (
        admin.post(
            "/v1/webhooks/paper_broker",
            content=wh_payload,
            headers={"webhook-id": "m1", "webhook-timestamp": str(int(time.time()))},
        ).status_code
        == 401
    )
    good_wh = admin.post(
        "/v1/webhooks/paper_broker",
        content=wh_payload,
        headers=_std_webhook_headers(wh_secret, "msg-fill-0001", wh_payload),
    )
    assert good_wh.status_code == 202 and good_wh.json()["accepted"] == 1

    fills_resp = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {fin_tok}"},
        json={"action": "connector.paper_broker.list_fills", "args": {}},
    )
    assert fills_resp.status_code == 200
    assert fills_resp.json()["data"]["trust"] == "untrusted_external"
    assert len(fills_resp.json()["data"]["result"]["fills"]) == 1

    accts = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {fin_tok}"},
        json={"action": "ledger.accounts", "args": {"mode": "list"}},
    ).json()["data"]["accounts"]
    by_code = {a["code"]: a["account_id"] for a in accts}

    # REQ-CONN-05: Sandbox/paper connector MUST NOT post into Corporate Finance Ledger.
    sandbox_post = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {fin_tok}"},
        json={
            "action": "ledger.post",
            "idempotency_key": f"ext:paper_broker:{ext_ref}",
            "args": {
                "mode": "posted",
                "description": "Paper execution commission fee",
                "source_ref": f"paper_broker:{ext_ref}",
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
    assert "non_live_connector_ledger_denied" in sandbox_post.json()["error"]["message"]

    # Once Board explicitly promotes a live connector, Finance CAN post real settled fees.
    _register_paper_broker(admin, base_url, "live", "live_broker")
    post_tx = sbx.post(
        "/v1/actions/call",
        headers={"Authorization": f"Bearer {fin_tok}"},
        json={
            "action": "ledger.post",
            "idempotency_key": f"ext:live_broker:{ext_ref}",
            "args": {
                "mode": "posted",
                "description": "Live execution commission fee",
                "source_ref": f"live_broker:{ext_ref}",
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
async def test_paper_connector_end_to_end_sod_outbox_and_webhook_settlement(
    tmp_path: pathlib.Path,
) -> None:
    wh_secret = "whsec_" + base64.b64encode(b"paper-broker-signing-key-32bytes").decode("ascii")
    broker_srv = build_paper_broker_server(
        "127.0.0.1", 0, PaperBrokerState(bearer_token="broker-secret-tok")
    )
    threading.Thread(target=broker_srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{broker_srv.server_address[1]}"

    sec_dir = tmp_path / "secrets"
    sec_dir.mkdir(mode=0o700)
    (sec_dir / "paper_broker_token").write_text("broker-secret-tok", encoding="utf-8")
    (sec_dir / "paper_broker_webhook_secret").write_text(wh_secret, encoding="utf-8")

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

        reg = _register_paper_broker(admin, base_url, "sandbox", "paper_broker")
        assert reg.status_code == 201
        assert "connector.paper_broker.place_order" in reg.json()["actions"]
        assert admin.post("/v1/admin/connectors/paper_broker/test").json()["ok"] is True
        _grant_paper_connector_sod(admin)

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
        broker_srv.shutdown()
        broker_srv.server_close()
        runtime.state.close()
