"""Unit tests for L6 RelayLifecycleManager (empty-host bootstrap + company relay promotion)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sourdough.composition.relay_manager import (
    RelayLifecycleManager,
    dispatch_bootstrap_tunnel_request,
    is_authenticated_bootstrap_exchange,
    is_device_authenticated_company_exchange,
    validate_bootstrap_tunnel_endpoint,
)
from sourdough.foundation.clock import FixedClock
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.types import CompanyPolicy, sha256_hex
from sourdough.platform.db.runtime import CompanyDatabase
from sourdough.platform.sovereignty import insert_company_bootstrap
from sourdough.security.crypto import Ed25519Keypair, generate_ed25519_keypair, sign_ed25519

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from starlette.types import Message, Receive, Scope, Send

    from sourdough.adapters.transport_relay import RelayLink
    from sourdough.api.context import MountedCompany


class _FakeRelayLink:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self.closed = False

    async def send_text(self, message: str) -> None:
        payload = json.loads(message)
        if isinstance(payload, dict):
            self.sent.append(payload)
            if payload.get("type") == "register":
                await self._queue.put(json.dumps({"type": "registered"}))

    async def recv_text(self) -> str:
        item = await self._queue.get()
        if item is None:
            raise EOFError("closed")
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            await self._queue.put(None)

    def emit_hello(self, nonce: str = "nonce_boot_123") -> None:
        self._queue.put_nowait(json.dumps({"type": "hello", "relay_nonce": nonce}))


def test_bootstrap_and_company_tunnel_scope_and_promotion_predicates() -> None:
    """Verify strict path allowlists and signed-2xx session promotion guards."""
    cid = "cmp_01900000000070008000000000000001"
    assert validate_bootstrap_tunnel_endpoint("GET", "/healthz") == "/healthz"
    assert validate_bootstrap_tunnel_endpoint("POST", "/api/v1/companies") == "/api/v1/companies"
    assert (
        validate_bootstrap_tunnel_endpoint("POST", "/api/v1/companies/import")
        == "/api/v1/companies/import"
    )
    assert validate_bootstrap_tunnel_endpoint("GET", "/api/v1/companies") is None
    assert validate_bootstrap_tunnel_endpoint("POST", "/api/v1/companies?x=1") is None
    assert validate_bootstrap_tunnel_endpoint("GET", f"/api/v1/companies/{cid}/briefing") is None

    signed_headers = {
        "X-Sourdough-Key-Fingerprint": "a" * 64,
        "X-Sourdough-Timestamp": "1780000000",
        "X-Sourdough-Nonce": "n1",
        "X-Sourdough-Signature": "sig",
    }
    ok_resp = json.dumps({"status_code": 200, "headers": {}, "body_b64": ""}).encode("utf-8")
    unauth_resp = json.dumps({"status_code": 401, "headers": {}, "body_b64": ""}).encode("utf-8")

    # /healthz NEVER promotes either company or bootstrap sessions!
    health_req = json.dumps(
        {"method": "GET", "path": "/healthz", "headers": signed_headers}
    ).encode("utf-8")
    assert is_device_authenticated_company_exchange(cid, health_req, ok_resp) is False
    assert is_authenticated_bootstrap_exchange(health_req, ok_resp) is False

    # Unauthenticated endpoints (/pair, /recover, /webhook), even percent-encoded, never promote!
    for path in (
        f"/api/v1/companies/{cid}/pair",
        f"/api/v1/companies/{cid}/%70air",
        f"/api/v1/companies/{cid}/recover",
        f"/api/v1/companies/{cid}/connectors/gh/webhook",
        f"/api/v1/companies/{cid}/connectors/gh/%77ebhook",
    ):
        req = json.dumps({"method": "POST", "path": path, "headers": signed_headers}).encode(
            "utf-8"
        )
        assert is_device_authenticated_company_exchange(cid, req, ok_resp) is False

    # Signed company route promotes on 2xx only (not 401 or missing headers)!
    brief_req = json.dumps(
        {"method": "GET", "path": f"/api/v1/companies/{cid}/briefing", "headers": signed_headers}
    ).encode("utf-8")
    assert is_device_authenticated_company_exchange(cid, brief_req, ok_resp) is True
    assert is_device_authenticated_company_exchange(cid, brief_req, unauth_resp) is False

    # Signed bootstrap POST /api/v1/companies promotes on 201 only!
    create_req = json.dumps(
        {"method": "POST", "path": "/api/v1/companies", "headers": signed_headers}
    ).encode("utf-8")
    created_resp = json.dumps({"status_code": 201, "headers": {}, "body_b64": ""}).encode("utf-8")
    assert is_authenticated_bootstrap_exchange(create_req, created_resp) is True
    assert is_authenticated_bootstrap_exchange(create_req, unauth_resp) is False


def test_empty_host_bootstrap_relay_attaches_and_detaches_on_mount(tmp_path: Path) -> None:
    """Verify empty host attaches bootstrap relay via host_bootstrap.key and detaches on mount."""
    cfg = RuntimeConfig(
        data_dir=tmp_path,
        host="127.0.0.1",
        single_company=True,
        host_bootstrap_relay_url="wss://relay.example.com/ws",
    )
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    mounted: dict[str, MountedCompany] = {}
    stop_ev = asyncio.Event()
    links: list[_FakeRelayLink] = []

    async def _dial(url: str, headers: Mapping[str, str]) -> RelayLink:
        _ = (url, headers)
        link = _FakeRelayLink()
        link.emit_hello()
        links.append(link)
        return link

    async def _dummy_asgi(scope: Scope, receive: Receive, send: Send) -> None:
        _ = (scope, receive)
        msg_start: Message = {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json")],
        }
        msg_body: Message = {"type": "http.response.body", "body": b'{"status":"ok"}'}
        await send(msg_start)
        await send(msg_body)

    async def _run() -> None:
        mgr = RelayLifecycleManager(
            data_dir=tmp_path,
            config=cfg,
            clock=clock,
            dialer=_dial,
            mounted=mounted,
            asgi_app_getter=lambda: _dummy_asgi,
            stop_event=stop_ev,
        )
        # Reconcile on empty host -> attaches bootstrap relay using persisted host_bootstrap.key
        mgr.reconcile()
        for _ in range(50):
            if mgr.bootstrap_transport is not None:
                break
            await asyncio.sleep(0.01)
        assert mgr.bootstrap_transport is not None
        assert (tmp_path / "host_bootstrap.key").is_file()
        assert len(links) == 1

        # Bootstrap tunnel allows GET /healthz and blocks non-bootstrap routes with 403!
        ok_frame = await dispatch_bootstrap_tunnel_request(
            asgi_app=_dummy_asgi,
            max_response_bytes=cfg.max_response_bytes,
            has_mounted_companies=lambda: bool(mounted),
            request_bytes=json.dumps({"method": "GET", "path": "/healthz"}).encode("utf-8"),
            handshake_hash="h" * 64,
        )
        assert json.loads(ok_frame.decode("utf-8"))["status_code"] == 200

        blocked_frame = await dispatch_bootstrap_tunnel_request(
            asgi_app=_dummy_asgi,
            max_response_bytes=cfg.max_response_bytes,
            has_mounted_companies=lambda: bool(mounted),
            request_bytes=json.dumps({"method": "GET", "path": "/api/v1/companies"}).encode(
                "utf-8"
            ),
            handshake_hash="h" * 64,
        )
        assert json.loads(blocked_frame.decode("utf-8"))["status_code"] == 403

        # Once a company is mounted, bootstrap POST is rejected 409 and reconcile detaches it!
        kp = generate_ed25519_keypair()
        assert isinstance(kp, Ed25519Keypair)
        assert sign_ed25519(kp.private_key_b64u, b"ping")
        co_dir = tmp_path / "companies" / "cmp_1"
        co_dir.mkdir(parents=True)
        db = CompanyDatabase(co_dir)
        with db.write_tx() as tx:
            insert_company_bootstrap(
                tx,
                company_id="cmp_1",
                slug="co1",
                name="Co 1",
                policy=CompanyPolicy(),
                node_public_key_ed25519=kp.public_key_b64u,
                owner_recovery_key_sha256=sha256_hex(kp.public_key_b64u),
                owner_display_name="Founder",
                owner_device_name="CLI",
                owner_device_kind="cli",
                owner_public_key_ed25519=kp.public_key_b64u,
                relay_url=None,
                clock=clock,
            )

        class _StubMounted:
            def __init__(self, cdb: CompanyDatabase) -> None:
                self.db = cdb

        mounted["cmp_1"] = _StubMounted(db)  # type: ignore[assignment]
        conflict_frame = await dispatch_bootstrap_tunnel_request(
            asgi_app=_dummy_asgi,
            max_response_bytes=cfg.max_response_bytes,
            has_mounted_companies=lambda: bool(mounted),
            request_bytes=json.dumps({"method": "POST", "path": "/api/v1/companies"}).encode(
                "utf-8"
            ),
            handshake_hash="h" * 64,
        )
        assert json.loads(conflict_frame.decode("utf-8"))["status_code"] == 409

        mgr.reconcile()
        for _ in range(50):
            if mgr._bootstrap_transport is None:
                break
            await asyncio.sleep(0.01)
        assert mgr._bootstrap_transport is None
        assert links[0].closed is True

        await mgr.shutdown(drain_seconds=1.0)
        db.close()

    asyncio.run(_run())


def test_purge_shutdown_and_self_reconfigure_do_not_leak_or_deadlock(tmp_path: Path) -> None:
    """Verify detach-then-shutdown closes transports and in-tunnel relay swap never deadlocks."""
    cfg = RuntimeConfig(data_dir=tmp_path, host="127.0.0.1")
    clock = FixedClock(datetime(2026, 6, 1, 10, 0, tzinfo=UTC))
    kp = generate_ed25519_keypair()
    links: list[_FakeRelayLink] = []

    class _FakeSupervisor:
        def __init__(self) -> None:
            self.transport: object = None

        def set_transport(self, transport: object) -> None:
            self.transport = transport

    class _FakeMounted:
        def __init__(self, priv: str, pub: str) -> None:
            self.node_private_key_ed25519 = priv
            self.node_public_key_ed25519 = pub
            self.supervisor = _FakeSupervisor()

    mounted: dict[str, MountedCompany] = {
        "cmp_1": _FakeMounted(kp.private_key_b64u, kp.public_key_b64u),  # type: ignore[dict-item]
    }
    stop_ev = asyncio.Event()

    async def _dial(url: str, headers: Mapping[str, str]) -> RelayLink:
        _ = (url, headers)
        link = _FakeRelayLink()
        link.emit_hello()
        links.append(link)
        return link

    mgr_holder: list[RelayLifecycleManager] = []

    async def _reconfig_asgi(scope: Scope, receive: Receive, send: Send) -> None:
        _ = (scope, receive)
        # Reconfigure the company relay from INSIDE the active relay's own request handler!
        await mgr_holder[0].configure_company_relay("cmp_1", "wss://relay-new.example.com/ws")
        msg_start: Message = {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json")],
        }
        msg_body: Message = {"type": "http.response.body", "body": b'{"ok":true}'}
        await send(msg_start)
        await send(msg_body)

    async def _run() -> None:
        mgr = RelayLifecycleManager(
            data_dir=tmp_path,
            config=cfg,
            clock=clock,
            dialer=_dial,
            mounted=mounted,
            asgi_app_getter=lambda: _reconfig_asgi,
            stop_event=stop_ev,
        )
        mgr_holder.append(mgr)
        await mgr.configure_company_relay("cmp_1", "wss://relay-old.example.com/ws")
        old_transport = mgr.active_company_transports["cmp_1"]
        assert len(links) == 1

        # Invoke old_transport's tunnel handler directly (simulating PUT /relay over the relay)
        req_bytes = json.dumps(
            {"method": "PUT", "path": "/api/v1/companies/cmp_1/relay", "headers": {}}
        ).encode("utf-8")
        resp_bytes = await asyncio.wait_for(
            old_transport._tunnel_handler(req_bytes, "h" * 64),
            timeout=1.5,
        )
        assert json.loads(resp_bytes.decode("utf-8"))["status_code"] == 200
        assert mgr.active_company_transports["cmp_1"] is not old_transport
        assert len(links) == 2

        # Purge followed immediately by shutdown must still stop the detached replacement transport!
        mgr.detach_company_for_purge("cmp_1")
        await mgr.shutdown(drain_seconds=1.0)
        assert links[0].closed is True
        assert links[1].closed is True

    asyncio.run(_run())
