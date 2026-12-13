"""End-to-end API, CLI client, and L6 driver boundary flows for Sourdough v2."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx
import pytest
from external.drivers.mcp import IsolatedBrowserDriver
from fastapi.testclient import TestClient

from sourdough.api.app import create_app
from sourdough.cli import CliIdentity, SignedApiClient
from sourdough.composition import SourdoughNode
from sourdough.foundation.clock import FixedClock, format_utc
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import AuthorizationError
from sourdough.foundation.scrubbing import REDACTED_TOKEN
from sourdough.foundation.types import sha256_hex
from sourdough.security.crypto import (
    canonical_http_signing_payload,
    canonical_pair_signing_payload,
    canonical_recover_signing_payload,
    canonical_relay_claim_payload,
    generate_ed25519_keypair,
    sign_ed25519,
    verify_ed25519,
)
from sourdough.security.idempotency import insert_idempotency_key_once
from tests.fakes.llm import ScriptedLlmGateway
from tests.fakes.sandbox import InProcessSandboxProvider

if TYPE_CHECKING:
    import pathlib


class _AsgiTransportBridge(httpx.BaseTransport):
    """Bridge synchronous `SignedApiClient` directly onto FastAPI `TestClient`."""

    def __init__(self, tc: TestClient) -> None:
        self._tc = tc

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        resp = self._tc.request(
            request.method,
            str(request.url),
            content=request.content,
            headers=dict(request.headers),
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=resp.headers,
            content=resp.content,
            request=request,
        )


def _signed_headers(
    *,
    priv_key: str,
    pub_key: str,
    scope: str,
    method: str,
    path_and_query: str,
    body: bytes,
    clock: FixedClock,
    nonce: str,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    ts = str(int(clock.now_utc().timestamp()))
    payload = canonical_http_signing_payload(
        scope=scope,
        method=method.upper(),
        path_and_query=path_and_query,
        timestamp_s=ts,
        nonce=nonce,
        body_sha256=sha256_hex(body),
    )
    sig = sign_ed25519(priv_key, payload)
    hdrs = {
        "X-Sourdough-Key-Fingerprint": sha256_hex(pub_key),
        "X-Sourdough-Timestamp": ts,
        "X-Sourdough-Nonce": nonce,
        "X-Sourdough-Signature": sig,
    }
    if extra:
        hdrs.update(extra)
    return hdrs


def _mint_local_stepup(
    tc: TestClient,
    *,
    company_id: str,
    dev_priv: str,
    dev_pub: str,
    stepup_priv: str,
    target_method: str,
    target_path_and_query: str,
    target_body: bytes,
    clock: FixedClock,
    nonce: str,
    confirm_slug: str = "",
) -> dict[str, str]:
    chg_body = json.dumps(
        {
            "method": target_method.upper(),
            "path_and_query": target_path_and_query,
            "body_sha256": sha256_hex(target_body),
            "confirm_slug_header": confirm_slug,
        },
        sort_keys=True,
    ).encode("utf-8")
    chg_path = f"/api/v1/companies/{company_id}/auth/challenge"
    chg_hdrs = _signed_headers(
        priv_key=dev_priv,
        pub_key=dev_pub,
        scope=company_id,
        method="POST",
        path_and_query=chg_path,
        body=chg_body,
        clock=clock,
        nonce=f"chg-{nonce}",
        extra={"Content-Type": "application/json"},
    )
    resp = tc.post(chg_path, content=chg_body, headers=chg_hdrs)
    assert resp.status_code == 200, resp.text
    chg = resp.json()
    assertion = sign_ed25519(stepup_priv, str(chg["canonical_digest_sha256"]).encode("ascii"))
    out = {
        "X-Sourdough-Step-Up-Challenge": str(chg["challenge_id"]),
        "X-Sourdough-Step-Up-Assertion": assertion,
    }
    if confirm_slug:
        out["X-Confirm-Company-Slug"] = confirm_slug
    return out


def test_full_sovereign_api_lifecycle_stepup_webhook_and_import_rotation(
    tmp_path: pathlib.Path,
) -> None:
    """Exercise host bootstrap, company create, step-up, secrets, webhook, export & import."""
    clock = FixedClock(datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC))
    op_kp = generate_ed25519_keypair()
    stepup_kp = generate_ed25519_keypair()
    cfg = RuntimeConfig(
        data_dir=tmp_path / "node_a",
        host="127.0.0.1",
        allow_local_dev_stepup=True,
        host_operator_public_keys=(op_kp.public_key_b64u,),
    )
    node = SourdoughNode(
        cfg,
        clock=clock,
        sandbox_provider=InProcessSandboxProvider(tmp_path / "sbx_a"),
        llm_gateway=ScriptedLlmGateway([]),
    )
    app = create_app(node)
    tc = TestClient(app)
    try:
        # 1. Public healthz & readyz + Host header DNS-rebinding rejection
        assert tc.get("/healthz").status_code == 200
        assert tc.get("/readyz").status_code == 200
        assert tc.get("/healthz", headers={"Host": "evil.example.com"}).status_code == 403

        # 2. Non-operator key rejected 403 on POST /api/v1/companies
        rogue_kp = generate_ed25519_keypair()
        create_payload = json.dumps(
            {
                "slug": "bakery-co",
                "name": "Bakery Co",
                "owner_display_name": "Founder",
                "owner_device_name": "CLI",
                "owner_device_kind": "cli",
                "step_up_credential_kind": "local_dev_key",
                "step_up_public_key_cose": stepup_kp.public_key_b64u,
            },
            sort_keys=True,
        ).encode("utf-8")
        r_rogue = tc.post(
            "/api/v1/companies",
            content=create_payload,
            headers=_signed_headers(
                priv_key=rogue_kp.private_key_b64u,
                pub_key=rogue_kp.public_key_b64u,
                scope="host",
                method="POST",
                path_and_query="/api/v1/companies",
                body=create_payload,
                clock=clock,
                nonce="n1",
                extra={"Content-Type": "application/json"},
            ),
        )
        assert r_rogue.status_code == 403

        # 3. Authorized host-operator creates company & receives one-time Owner Recovery Key
        r_create = tc.post(
            "/api/v1/companies",
            content=create_payload,
            headers=_signed_headers(
                priv_key=op_kp.private_key_b64u,
                pub_key=op_kp.public_key_b64u,
                scope="host",
                method="POST",
                path_and_query="/api/v1/companies",
                body=create_payload,
                clock=clock,
                nonce="n2",
                extra={"Content-Type": "application/json"},
            ),
        )
        assert r_create.status_code == 201, r_create.text
        created = r_create.json()
        cid = str(created["company"]["company_id"])
        owner_member_id = str(created["owner_member_id"])
        rec_priv = str(created["owner_recovery_private_key_ed25519"])
        rec_pub = str(created["owner_recovery_public_key_ed25519"])
        old_node_pub = str(created["company"]["node_public_key_ed25519"])

        # 4. Loopback bootstrap-pair enrolls browser key & GET /companies enforces zero leak
        node.host_store.mint_bootstrap_token(
            sha256_hex("boot-secret-token"),
            expires_iso=format_utc(clock.now_utc() + timedelta(seconds=60)),
        )
        browser_kp = generate_ed25519_keypair()
        r_boot = tc.post(
            "/api/v1/host/bootstrap-pair",
            json={
                "token": "boot-secret-token",
                "device_name": "Safari",
                "device_public_key_ed25519": browser_kp.public_key_b64u,
            },
        )
        assert r_boot.status_code == 200
        assert cid in r_boot.json()["enrolled_company_ids"]
        # Replaying single-use bootstrap token fails 401!
        r_boot_replay = tc.post(
            "/api/v1/host/bootstrap-pair",
            json={
                "token": "boot-secret-token",
                "device_name": "Replay",
                "device_public_key_ed25519": browser_kp.public_key_b64u,
            },
        )
        assert r_boot_replay.status_code == 401

        # 5. Agent create requires owner step-up: fails 403 without challenge, passes with one!
        agt_body = json.dumps(
            {
                "slug": "ops",
                "name": "Ops Agent",
                "role_summary": "Runs daily ops",
                "model_preference": "gpt-6-luna",
            },
            sort_keys=True,
        ).encode("utf-8")
        agt_path = f"/api/v1/companies/{cid}/agents"
        r_no_su = tc.post(
            agt_path,
            content=agt_body,
            headers=_signed_headers(
                priv_key=op_kp.private_key_b64u,
                pub_key=op_kp.public_key_b64u,
                scope=cid,
                method="POST",
                path_and_query=agt_path,
                body=agt_body,
                clock=clock,
                nonce="n3",
                extra={"Content-Type": "application/json"},
            ),
        )
        assert r_no_su.status_code == 403
        assert r_no_su.json()["error"]["code"] == "step_up_required"

        su_hdrs = _mint_local_stepup(
            tc,
            company_id=cid,
            dev_priv=op_kp.private_key_b64u,
            dev_pub=op_kp.public_key_b64u,
            stepup_priv=stepup_kp.private_key_b64u,
            target_method="POST",
            target_path_and_query=agt_path,
            target_body=agt_body,
            clock=clock,
            nonce="n4",
        )
        r_agt = tc.post(
            agt_path,
            content=agt_body,
            headers=_signed_headers(
                priv_key=op_kp.private_key_b64u,
                pub_key=op_kp.public_key_b64u,
                scope=cid,
                method="POST",
                path_and_query=agt_path,
                body=agt_body,
                clock=clock,
                nonce="n4",
                extra={
                    "Content-Type": "application/json",
                    "Idempotency-Key": "ik-agt-1",
                    **su_hdrs,
                },
            ),
        )
        assert r_agt.status_code == 201, r_agt.text
        agent_id = str(r_agt.json()["agent_id"])

        # 6. Register channel connector + secret + event trigger -> verify HMAC inbound webhook!
        conn_body = json.dumps({"slug": "alerts", "kind": "channel", "config": {}}).encode("utf-8")
        conn_path = f"/api/v1/companies/{cid}/connectors"
        conn_su = _mint_local_stepup(
            tc,
            company_id=cid,
            dev_priv=op_kp.private_key_b64u,
            dev_pub=op_kp.public_key_b64u,
            stepup_priv=stepup_kp.private_key_b64u,
            target_method="POST",
            target_path_and_query=conn_path,
            target_body=conn_body,
            clock=clock,
            nonce="n5",
        )
        r_conn = tc.post(
            conn_path,
            content=conn_body,
            headers=_signed_headers(
                priv_key=op_kp.private_key_b64u,
                pub_key=op_kp.public_key_b64u,
                scope=cid,
                method="POST",
                path_and_query=conn_path,
                body=conn_body,
                clock=clock,
                nonce="n5",
                extra={"Content-Type": "application/json", **conn_su},
            ),
        )
        assert r_conn.status_code == 201
        conn_data = r_conn.json()
        assert conn_data["config"]["outbound_events"] == ["waiting_on_you"]
        conn_id = str(conn_data["connector_id"])

        webhook_secret = "whsec_super_secret_12345"
        sec_body = json.dumps(
            {"name": "WEBHOOK_SECRET", "value": webhook_secret, "connector_id": conn_id}
        ).encode("utf-8")
        sec_path = f"/api/v1/companies/{cid}/secrets"
        sec_su = _mint_local_stepup(
            tc,
            company_id=cid,
            dev_priv=op_kp.private_key_b64u,
            dev_pub=op_kp.public_key_b64u,
            stepup_priv=stepup_kp.private_key_b64u,
            target_method="POST",
            target_path_and_query=sec_path,
            target_body=sec_body,
            clock=clock,
            nonce="n6",
        )
        r_sec = tc.post(
            sec_path,
            content=sec_body,
            headers=_signed_headers(
                priv_key=op_kp.private_key_b64u,
                pub_key=op_kp.public_key_b64u,
                scope=cid,
                method="POST",
                path_and_query=sec_path,
                body=sec_body,
                clock=clock,
                nonce="n6",
                extra={"Content-Type": "application/json", **sec_su},
            ),
        )
        assert r_sec.status_code == 201
        assert webhook_secret not in r_sec.text  # Never returns plaintext!

        # Create event trigger bound to channel connector
        trig_body = json.dumps(
            {
                "owner_agent_id": agent_id,
                "kind": "event",
                "connector_id": conn_id,
                "spec": {"title": "Handle alert"},
            }
        ).encode("utf-8")
        trig_path = f"/api/v1/companies/{cid}/triggers"
        r_trig = tc.post(
            trig_path,
            content=trig_body,
            headers=_signed_headers(
                priv_key=op_kp.private_key_b64u,
                pub_key=op_kp.public_key_b64u,
                scope=cid,
                method="POST",
                path_and_query=trig_path,
                body=trig_body,
                clock=clock,
                nonce="n7",
                extra={"Content-Type": "application/json"},
            ),
        )
        assert r_trig.status_code == 201
        trigger_id = str(r_trig.json()["trigger_id"])

        # Distinct inputs share an execution, even when all arrive at the same instant.
        wh_ts = str(int(clock.now_utc().timestamp()))
        wh_path = f"/api/v1/companies/{cid}/connectors/{conn_id}/webhook"

        def _deliver(event: dict[str, str], timestamp: str = wh_ts) -> httpx.Response:
            body = json.dumps({**event, "echo": webhook_secret}).encode("utf-8")
            signature = hmac.new(
                webhook_secret.encode("ascii"),
                f"{timestamp}.".encode("ascii") + body,
                hashlib.sha256,
            ).hexdigest()
            response = tc.post(
                wh_path,
                content=body,
                headers={
                    "X-Sourdough-Webhook-Timestamp": timestamp,
                    "X-Sourdough-Webhook-Signature": f"sha256={signature}",
                },
            )
            assert response.status_code == 202, response.text
            assert isinstance(response, httpx.Response)
            return response

        order = {"specversion": "1.0", "source": "/store", "id": "1", "type": "order"}
        details = (
            {**order, "detail": "Order A for two loaves"},
            {**order, "id": "2", "detail": "Correction to A for three"},
            {**order, "source": "/branch", "detail": "Order B for one"},
            {"detail": "Legacy notification", "id": "1"},
        )
        delivery = _deliver(details[0])
        first = delivery.json()
        assert len(first["task_ids"]) == 1
        assert first["coalesced_trigger_ids"] == []
        # Retries of the same event may be signed again and serialized differently.
        retry = dict(reversed(details[0].items()))
        assert _deliver(retry, str(int(wh_ts) - 1)).json()["duplicate"] is True
        for detail in details[1:]:
            result = _deliver(detail).json()
            assert result["task_ids"] == []
            assert result["coalesced_trigger_ids"] == [trigger_id]
        assert _deliver(details[-1]).json()["duplicate"] is True
        # Accept an exact retry of an event admitted before producer IDs were recognized.
        prior = {**order, "id": "previous"}
        raw = json.dumps({**prior, "echo": webhook_secret}).encode("utf-8")
        delivery_key = hashlib.sha256(f"{conn_id}:{wh_ts}:".encode("ascii") + raw).hexdigest()
        mounted = node.get_mounted_company(cid)
        assert mounted is not None
        with mounted.db.write_tx() as tx:
            assert insert_idempotency_key_once(
                tx, scope_kind="webhook", dedupe_key=delivery_key, ttl_seconds=86_400, clock=clock
            )
        assert _deliver(prior).json()["duplicate"] is True
        assert _deliver(prior, str(int(wh_ts) - 1)).json()["duplicate"] is True
        r_wh_bad = tc.post(
            wh_path,
            content=delivery.request.content,
            headers={
                "X-Sourdough-Webhook-Timestamp": wh_ts,
                "X-Sourdough-Webhook-Signature": "sha256=deadbeef",
            },
        )
        assert r_wh_bad.status_code == 401

        trigger_path = f"{trig_path}/{trigger_id}"
        for path, nonce in (
            (trigger_path, "delete-pending-trigger"),
            (f"{conn_path}/{conn_id}", "delete-pending-connector"),
        ):
            delete = tc.delete(
                path,
                headers=_signed_headers(
                    priv_key=op_kp.private_key_b64u,
                    pub_key=op_kp.public_key_b64u,
                    scope=cid,
                    method="DELETE",
                    path_and_query=path,
                    body=b"",
                    clock=clock,
                    nonce=nonce,
                ),
            )
            assert delete.status_code == 409, delete.text
            assert "trigger_inputs_pending" in delete.text

        def _assert_pending_inputs(host: SourdoughNode) -> None:
            mounted = host.get_mounted_company(cid)
            assert mounted is not None
            with mounted.db.read_conn() as reader:
                tasks = reader.fetch_bounded(
                    "SELECT task_id FROM tasks WHERE trigger_id = ?;", (trigger_id,), max_rows=1
                )
                inputs = reader.fetch_bounded(
                    "SELECT trigger_id, source, received_at, body, delivered_task_id "
                    "FROM trigger_inputs ORDER BY input_id;",
                    max_rows=len(details),
                )
            assert tasks.coverage_complete
            assert tasks.items == ({"task_id": first["task_ids"][0]},)
            assert inputs.coverage_complete
            assert inputs.items == tuple(
                {
                    "trigger_id": trigger_id,
                    "source": "alerts",
                    "received_at": format_utc(clock.now_utc()),
                    "body": json.dumps({**detail, "echo": REDACTED_TOKEN}),
                    "delivered_task_id": None,
                }
                for detail in details
            )

        _assert_pending_inputs(node)

        # 7. Relay claim-proof verified with server-only node.key
        claim_body = json.dumps(
            {
                "relay_host": "relay.example.net",
                "nonce": "claim_nonce_1",
                "expires_at": "2026-07-01T10:05:00.000000Z",
            }
        ).encode("utf-8")
        claim_path = f"/api/v1/companies/{cid}/relay/claim-proof"
        claim_su = _mint_local_stepup(
            tc,
            company_id=cid,
            dev_priv=op_kp.private_key_b64u,
            dev_pub=op_kp.public_key_b64u,
            stepup_priv=stepup_kp.private_key_b64u,
            target_method="POST",
            target_path_and_query=claim_path,
            target_body=claim_body,
            clock=clock,
            nonce="n8",
        )
        r_claim = tc.post(
            claim_path,
            content=claim_body,
            headers=_signed_headers(
                priv_key=op_kp.private_key_b64u,
                pub_key=op_kp.public_key_b64u,
                scope=cid,
                method="POST",
                path_and_query=claim_path,
                body=claim_body,
                clock=clock,
                nonce="n8",
                extra={"Content-Type": "application/json", **claim_su},
            ),
        )
        assert r_claim.status_code == 200
        claim_json = r_claim.json()
        expected_claim_payload = canonical_relay_claim_payload(
            relay_host="relay.example.net",
            node_id=str(claim_json["node_id"]),
            challenge_nonce="claim_nonce_1",
            expires_at="2026-07-01T10:05:00.000000Z",
        )
        assert verify_ed25519(
            old_node_pub, expected_claim_payload, str(claim_json["signature_ed25519"])
        )

        # 8. Pairing invite + PoP redemption + Offline Owner Recovery Key redemption
        inv_body = json.dumps(
            {"invited_role": "operator", "invited_display_name": "Ops Mate"}
        ).encode("utf-8")
        inv_path = f"/api/v1/companies/{cid}/pairing-invites"
        inv_su = _mint_local_stepup(
            tc,
            company_id=cid,
            dev_priv=op_kp.private_key_b64u,
            dev_pub=op_kp.public_key_b64u,
            stepup_priv=stepup_kp.private_key_b64u,
            target_method="POST",
            target_path_and_query=inv_path,
            target_body=inv_body,
            clock=clock,
            nonce="n9",
        )
        r_inv = tc.post(
            inv_path,
            content=inv_body,
            headers=_signed_headers(
                priv_key=op_kp.private_key_b64u,
                pub_key=op_kp.public_key_b64u,
                scope=cid,
                method="POST",
                path_and_query=inv_path,
                body=inv_body,
                clock=clock,
                nonce="n9",
                extra={"Content-Type": "application/json", **inv_su},
            ),
        )
        assert r_inv.status_code == 201
        raw_inv_tok = str(r_inv.json()["token"])
        mate_kp = generate_ed25519_keypair()
        pop_sig = sign_ed25519(
            mate_kp.private_key_b64u,
            canonical_pair_signing_payload(
                company_id=cid,
                invite_token_sha256=sha256_hex(raw_inv_tok),
                new_device_public_key_ed25519=mate_kp.public_key_b64u,
            ),
        )
        r_pair = tc.post(
            f"/api/v1/companies/{cid}/pair",
            json={
                "token": raw_inv_tok,
                "device_name": "Mate Laptop",
                "device_kind": "cli",
                "new_device_public_key_ed25519": mate_kp.public_key_b64u,
                "proof_of_possession_ed25519": pop_sig,
            },
        )
        assert r_pair.status_code == 201
        assert r_pair.json()["member"]["role"] == "operator"

        # Offline Owner Recovery Key enrolls replacement owner device!
        backup_kp = generate_ed25519_keypair()
        rec_body = json.dumps(
            {
                "recovery_public_key_ed25519": rec_pub,
                "target_owner_member_id": owner_member_id,
                "new_device_public_key_ed25519": backup_kp.public_key_b64u,
                "device_name": "Backup Key",
                "device_kind": "cli",
            },
            sort_keys=True,
        ).encode("utf-8")
        rec_ts = str(int(clock.now_utc().timestamp()))
        rec_sig = sign_ed25519(
            rec_priv,
            canonical_recover_signing_payload(
                company_id=cid,
                target_owner_member_id=owner_member_id,
                timestamp_s=rec_ts,
                nonce="rec_nonce_1",
                body_sha256=sha256_hex(rec_body),
            ),
        )
        r_rec = tc.post(
            f"/api/v1/companies/{cid}/recover",
            content=rec_body,
            headers={
                "Content-Type": "application/json",
                "X-Sourdough-Timestamp": rec_ts,
                "X-Sourdough-Nonce": "rec_nonce_1",
                "X-Sourdough-Signature": rec_sig,
            },
        )
        assert r_rec.status_code == 201

        # 9. Pause -> Snapshot Export -> Import onto fresh Node B verifying node.key rotation!
        export_path = f"/api/v1/companies/{cid}/export?mode=snapshot"
        # Snapshot export MUST fail 409 while unpaused!
        r_exp_unpaused = tc.get(
            export_path,
            headers=_signed_headers(
                priv_key=op_kp.private_key_b64u,
                pub_key=op_kp.public_key_b64u,
                scope=cid,
                method="GET",
                path_and_query=export_path,
                body=b"",
                clock=clock,
                nonce="n10",
            ),
        )
        assert r_exp_unpaused.status_code == 409

        pause_body = json.dumps({"reason": "Migrate to Node B"}).encode("utf-8")
        pause_path = f"/api/v1/companies/{cid}/pause"
        assert (
            tc.post(
                pause_path,
                content=pause_body,
                headers=_signed_headers(
                    priv_key=op_kp.private_key_b64u,
                    pub_key=op_kp.public_key_b64u,
                    scope=cid,
                    method="POST",
                    path_and_query=pause_path,
                    body=pause_body,
                    clock=clock,
                    nonce="n11",
                    extra={"Content-Type": "application/json"},
                ),
            ).status_code
            == 200
        )

        r_exp = tc.get(
            export_path,
            headers=_signed_headers(
                priv_key=op_kp.private_key_b64u,
                pub_key=op_kp.public_key_b64u,
                scope=cid,
                method="GET",
                path_and_query=export_path,
                body=b"",
                clock=clock,
                nonce="n12",
            ),
        )
        assert r_exp.status_code == 200
        snapshot_bytes = r_exp.content

        # Import onto Node B -> rotates node.key & transitions secrets to awaiting_rebind!
        cfg_b = RuntimeConfig(
            data_dir=tmp_path / "node_b",
            host="127.0.0.1",
            single_company=True,
            execution_suspended=True,
            allow_local_dev_stepup=True,
            host_operator_public_keys=(op_kp.public_key_b64u,),
        )
        node_b = SourdoughNode(
            cfg_b,
            clock=clock,
            sandbox_provider=InProcessSandboxProvider(tmp_path / "sbx_b"),
            llm_gateway=ScriptedLlmGateway([]),
        )
        tc_b = TestClient(create_app(node_b))
        try:
            r_imp = tc_b.post(
                "/api/v1/companies/import",
                content=snapshot_bytes,
                headers=_signed_headers(
                    priv_key=op_kp.private_key_b64u,
                    pub_key=op_kp.public_key_b64u,
                    scope="host",
                    method="POST",
                    path_and_query="/api/v1/companies/import",
                    body=snapshot_bytes,
                    clock=clock,
                    nonce="nb1",
                ),
            )
            assert r_imp.status_code == 201, r_imp.text
            receipt = r_imp.json()
            assert receipt["paused"] is True
            assert receipt["old_node_public_key_ed25519"] == old_node_pub
            assert receipt["new_node_public_key_ed25519"] != old_node_pub
            _assert_pending_inputs(node_b)

            # Secrets on Node B MUST be `awaiting_rebind`!
            r_secs_b = tc_b.get(
                f"/api/v1/companies/{cid}/secrets",
                headers=_signed_headers(
                    priv_key=op_kp.private_key_b64u,
                    pub_key=op_kp.public_key_b64u,
                    scope=cid,
                    method="GET",
                    path_and_query=f"/api/v1/companies/{cid}/secrets",
                    body=b"",
                    clock=clock,
                    nonce="nb2",
                ),
            )
            assert r_secs_b.status_code == 200
            assert r_secs_b.json()["items"][0]["status"] == "awaiting_rebind"

            # `--execution-suspended` rejects /resume with 503 execution_suspended!
            res_body = json.dumps({"reason": "Try resume"}).encode("utf-8")
            r_res_b = tc_b.post(
                f"/api/v1/companies/{cid}/resume",
                content=res_body,
                headers=_signed_headers(
                    priv_key=op_kp.private_key_b64u,
                    pub_key=op_kp.public_key_b64u,
                    scope=cid,
                    method="POST",
                    path_and_query=f"/api/v1/companies/{cid}/resume",
                    body=res_body,
                    clock=clock,
                    nonce="nb3",
                    extra={"Content-Type": "application/json"},
                ),
            )
            assert r_res_b.status_code == 503
            assert r_res_b.json()["error"]["code"] == "execution_suspended"
        finally:
            for m in list(node_b.list_mounted_companies()):
                m.db.close()

        # 10. SignedApiClient talks seamlessly to `/api/v1` (with live clock parity test)
        live_node = SourdoughNode(
            RuntimeConfig(
                data_dir=tmp_path / "node_cli",
                host="127.0.0.1",
                allow_local_dev_stepup=True,
                host_operator_public_keys=(op_kp.public_key_b64u,),
            ),
            sandbox_provider=InProcessSandboxProvider(tmp_path / "sbx_cli"),
            llm_gateway=ScriptedLlmGateway([]),
        )
        tc_cli = TestClient(create_app(live_node))
        cli_client = SignedApiClient(
            base_url="http://testserver",
            identity=CliIdentity(
                op_kp.private_key_b64u,
                op_kp.public_key_b64u,
                stepup_kp.private_key_b64u,
                stepup_kp.public_key_b64u,
            ),
            transport=_AsgiTransportBridge(tc_cli),
        )
        try:
            st, co_res = cli_client.request_json(
                "POST",
                "/api/v1/companies",
                scope="host",
                json_body={
                    "slug": "cli-co",
                    "name": "CLI Co",
                    "step_up_credential_kind": "local_dev_key",
                    "step_up_public_key_cose": stepup_kp.public_key_b64u,
                },
            )
            assert st == 201
            comp_dict = co_res["company"]
            assert isinstance(comp_dict, dict)
            cli_cid = str(comp_dict["company_id"])
            st_a, _ = cli_client.request_json(
                "POST",
                f"/api/v1/companies/{cli_cid}/agents",
                scope=cli_cid,
                json_body={"slug": "solo", "name": "Solo", "model_preference": "gpt-6-luna"},
                step_up_company_id=cli_cid,
            )
            assert st_a == 201
            st_b, brief = cli_client.request_json(
                "GET", f"/api/v1/companies/{cli_cid}/briefing", scope=cli_cid
            )
            assert st_b == 200
            assert brief["presence"] == "quiet"
        finally:
            cli_client.close()
            for m in list(live_node.list_mounted_companies()):
                m.db.close()

        # 11. IsolatedBrowserDriver unconditionally denies browser_evaluate & browser_run_code
        browser_drv = IsolatedBrowserDriver(config=cfg)
        with pytest.raises(AuthorizationError):
            browser_drv.assert_tool_allowed("browser_evaluate")
        with pytest.raises(AuthorizationError):
            browser_drv.assert_tool_allowed("browser_run_code")
    finally:
        for m in list(node.list_mounted_companies()):
            m.db.close()


def test_cli_open_keeps_bootstrap_token_out_of_argv_and_stdout(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `sourdough open` delivers bootstrap tokens via a 0600 launcher, not argv/stdout."""
    import re
    import stat
    import webbrowser

    from sourdough.cli import main as cli_main
    from sourdough.foundation.clock import SystemClock, format_utc
    from sourdough.platform.sovereignty import HostOperatorStore

    opened_uris: list[str] = []

    def _fake_open(uri: str) -> bool:
        opened_uris.append(uri)
        return True

    monkeypatch.setattr(webbrowser, "open", _fake_open)
    monkeypatch.chdir(tmp_path)

    rc = cli_main(["--data-dir", "./rel-state", "open", "--url", "http://127.0.0.1:4310"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "bootstrap-token=" not in out
    assert len(opened_uris) == 1
    assert opened_uris[0].startswith("file://")
    assert "bootstrap-token=" not in opened_uris[0]

    state_dir = tmp_path / "rel-state"
    launch_dir = state_dir / "launch"
    assert stat.S_IMODE(launch_dir.stat().st_mode) == 0o700
    launch_files = list(launch_dir.glob("open-*.html"))
    assert len(launch_files) == 1
    lf = launch_files[0]
    assert stat.S_IMODE(lf.stat().st_mode) == 0o600
    html_text = lf.read_text(encoding="utf-8")
    match = re.search(r"http://127\.0\.0\.1:4310/#bootstrap-token=([A-Za-z0-9_-]+)", html_text)
    assert match is not None
    token = match.group(1)
    assert token not in out
    assert token not in opened_uris[0]

    # Verify the minted token is genuinely stored (hashed) and single-use consumable!
    store = HostOperatorStore(state_dir)
    now_iso = format_utc(SystemClock().now_utc())
    assert store.consume_bootstrap_token(sha256_hex(token), now_iso=now_iso) is True
    assert store.consume_bootstrap_token(sha256_hex(token), now_iso=now_iso) is False


def test_cli_pair_keeps_invite_tokens_out_of_argv_and_enforces_0600_files(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `sourdough pair` rejects raw argv tokens and requires stdin or a 0600 file."""
    import io
    import sys

    from sourdough.cli import _build_parser, _read_private_secret

    parser = _build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["pair", "--accept-token", "raw-secret-in-argv"])

    loose_file = tmp_path / "loose.tok"
    loose_file.write_text("tok_loose\n", encoding="utf-8")
    loose_file.chmod(0o644)
    with pytest.raises(SystemExit, match="0600"):
        _read_private_secret(
            file_arg=str(loose_file), from_stdin=False, label="Pairing invite token"
        )

    strict_file = tmp_path / "strict.tok"
    strict_file.write_text("tok_strict_0600\n", encoding="utf-8")
    strict_file.chmod(0o600)
    assert (
        _read_private_secret(
            file_arg=str(strict_file), from_stdin=False, label="Pairing invite token"
        )
        == "tok_strict_0600"
    )

    monkeypatch.setattr(sys, "stdin", io.StringIO("tok_from_stdin\n"))
    assert (
        _read_private_secret(file_arg=None, from_stdin=True, label="Pairing invite token")
        == "tok_from_stdin"
    )


def test_cli_company_move_resumes_clean_target_and_blocks_pending_handoff(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `company move` resumes clean targets and keeps secret-bearing targets paused."""
    import argparse

    from sourdough.cli import _cmd_company_move, load_cli_profile

    op_kp = generate_ed25519_keypair()
    stepup_kp = generate_ed25519_keypair()
    ident = CliIdentity(
        op_kp.private_key_b64u,
        op_kp.public_key_b64u,
        stepup_kp.private_key_b64u,
        stepup_kp.public_key_b64u,
    )

    def _make_node(name: str) -> tuple[SourdoughNode, SignedApiClient]:
        nd = SourdoughNode(
            RuntimeConfig(
                data_dir=tmp_path / name,
                host="127.0.0.1",
                allow_local_dev_stepup=True,
                host_operator_public_keys=(op_kp.public_key_b64u,),
            ),
            sandbox_provider=InProcessSandboxProvider(tmp_path / f"sbx_{name}"),
            llm_gateway=ScriptedLlmGateway([]),
        )
        tc = TestClient(create_app(nd))
        cl = SignedApiClient(
            base_url=f"http://127.0.0.1:431{0 if name == 'src' else 1}",
            identity=ident,
            transport=_AsgiTransportBridge(tc),
        )
        return nd, cl

    src_node, src_client = _make_node("src")
    dst_node, dst_client = _make_node("dst")
    dst2_node, dst2_client = _make_node("dst2")
    try:
        # 1. Clean company (no secrets/webhooks) -> move resumes target & leaves source paused!
        st, co = src_client.request_json(
            "POST",
            "/api/v1/companies",
            scope="host",
            json_body={
                "slug": "clean-move",
                "name": "Clean Move Co",
                "step_up_credential_kind": "local_dev_key",
                "step_up_public_key_cose": stepup_kp.public_key_b64u,
            },
        )
        assert st == 201
        comp = co["company"]
        assert isinstance(comp, dict)
        clean_cid = str(comp["company_id"])

        prof_dir = tmp_path / "cli_prof"
        ns = argparse.Namespace(to=dst_client.base_url, json=True)
        rc = _cmd_company_move(ns, clean_cid, src_client, prof_dir, target_client=dst_client)
        assert rc == 0
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["status"] == "completed"
        assert receipt["target_paused"] is False
        assert load_cli_profile(prof_dir)["url"] == dst_client.base_url

        st_s, src_state = src_client.request_json(
            "GET", f"/api/v1/companies/{clean_cid}", scope=clean_cid
        )
        st_d, dst_state = dst_client.request_json(
            "GET", f"/api/v1/companies/{clean_cid}", scope=clean_cid
        )
        assert st_s == 200
        assert src_state["paused"] is True
        assert st_d == 200
        assert dst_state["paused"] is False

        # 2. Company with channel connector + secret -> stays paused with awaiting_target_handoff!
        st2, co2 = src_client.request_json(
            "POST",
            "/api/v1/companies",
            scope="host",
            json_body={
                "slug": "secret-move",
                "name": "Secret Move Co",
                "step_up_credential_kind": "local_dev_key",
                "step_up_public_key_cose": stepup_kp.public_key_b64u,
            },
        )
        assert st2 == 201
        comp2 = co2["company"]
        assert isinstance(comp2, dict)
        sec_cid = str(comp2["company_id"])
        st_c, c_data = src_client.request_json(
            "POST",
            f"/api/v1/companies/{sec_cid}/connectors",
            scope=sec_cid,
            json_body={"slug": "alerts", "kind": "channel", "config": {}},
            step_up_company_id=sec_cid,
        )
        assert st_c == 201
        st_sec, _ = src_client.request_json(
            "POST",
            f"/api/v1/companies/{sec_cid}/secrets",
            scope=sec_cid,
            json_body={
                "name": "HOOK_SECRET",
                "value": "whsec_move_test_123456",
                "connector_id": str(c_data["connector_id"]),
            },
            step_up_company_id=sec_cid,
        )
        assert st_sec == 201

        ns2 = argparse.Namespace(to=dst2_client.base_url, json=True)
        rc2 = _cmd_company_move(ns2, sec_cid, src_client, prof_dir, target_client=dst2_client)
        assert rc2 == 2
        handoff = json.loads(capsys.readouterr().out)
        assert handoff["status"] == "awaiting_target_handoff"
        assert handoff["target_paused"] is True
        assert len(handoff["awaiting_rebind_secret_ids"]) == 1
        assert len(handoff["webhook_urls_to_update"]) == 1
        st_d2, dst2_state = dst2_client.request_json(
            "GET", f"/api/v1/companies/{sec_cid}", scope=sec_cid
        )
        assert st_d2 == 200
        assert dst2_state["paused"] is True

        # 3. Truncated pagination fails closed (502) instead of silently resuming target!
        from sourdough.cli import _fetch_all_items

        page_num = 0

        def _always_more(_req: httpx.Request) -> httpx.Response:
            nonlocal page_num
            page_num += 1
            return httpx.Response(
                200, json={"items": [], "has_more": True, "next_cursor": f"c_{page_num}"}
            )

        trunc_client = SignedApiClient(
            base_url="http://127.0.0.1:4319",
            identity=ident,
            transport=httpx.MockTransport(_always_more),
        )
        try:
            t_code, _t_items = _fetch_all_items(
                trunc_client, "/api/v1/companies/cmp_1/secrets", scope="cmp_1", max_pages=2
            )
            assert t_code == 502
        finally:
            trunc_client.close()
    finally:
        for cl in (src_client, dst_client, dst2_client):
            cl.close()
        for nd in (src_node, dst_node, dst2_node):
            for m in list(nd.list_mounted_companies()):
                m.db.close()
