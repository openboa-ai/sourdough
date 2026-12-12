"""Contract tests for `RemoteTransport` (`E2eeRelayTransport`)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
from datetime import UTC, datetime

import pytest

from sourdough.adapters.transport_relay import (
    MAX_NOISE_RESPONSE_BYTES,
    MAX_RELAY_WIRE_FRAME_BYTES,
    MAX_WEBHOOK_CHUNK_BYTES,
    MAX_WEBHOOK_ID_CHARS,
    E2eeRelayTransport,
    build_oauth_ws_subprotocols,
    noise_data_aad,
)
from sourdough.foundation.clock import FixedClock
from sourdough.foundation.errors import AuthenticationError
from sourdough.foundation.ports import PushWakeSignal, WebhookIngressFrame, WebhookResponseFrame
from sourdough.security.crypto import (
    NoiseNkInitiator,
    NoiseNkResponder,
    generate_ed25519_keypair,
)
from tests.fakes.relay import InMemoryBlindRelay


def test_e2ee_relay_transport_noise_nk_zero_knowledge_mitm_and_chunked_webhook() -> None:
    """Relay sees zero plaintext over Noise_NK/NKpsk2, enforces Ed25519 pin, and chunks webhooks."""

    async def _run() -> None:
        clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
        node_kp = generate_ed25519_keypair()
        wrong_kp = generate_ed25519_keypair()
        relay = InMemoryBlindRelay()
        observed_hashes: list[str] = []
        observed_webhooks: list[WebhookIngressFrame] = []

        async def _tunnel_handler(plaintext: bytes, handshake_hash: str) -> bytes:
            observed_hashes.append(handshake_hash)
            return b"ACK:" + plaintext

        async def _webhook_handler(frame: WebhookIngressFrame) -> WebhookResponseFrame:
            observed_webhooks.append(frame)
            return WebhookResponseFrame(frame.request_id, 202, {"x-ok": "1"}, b"accepted")

        async def _upgrade_auth(node_id: str) -> str:
            return f"Bearer admission-{node_id[:8]}"

        invite_psk = b"super-secret-pair-invite-token-32bytes"
        transport = E2eeRelayTransport(
            relay_url="wss://relay.example.org/ws",
            node_keypair=node_kp,
            clock=clock,
            dialer=relay.dial,
            tunnel_handler=_tunnel_handler,
            webhook_handler=_webhook_handler,
            upgrade_auth_header_provider=_upgrade_auth,
            psk_lookup=lambda pid: invite_psk if pid == "inv_1" else None,
        )
        await transport.start()
        try:
            assert transport.is_connected is True
            assert relay.dial_headers[0]["Authorization"].startswith("Bearer admission-")
            assert build_oauth_ws_subprotocols("tok123") == [
                "sourdough-relay-v1",
                "relay-auth.tok123",
            ]

            # Wrong pinned Ed25519 key detects MITM immediately!
            with pytest.raises(PermissionError):
                await relay.connect_client(
                    node_id=transport.node_id,
                    pinned_node_ed25519_pub=wrong_kp.public_key_b64u,
                    client_id="mitm_client",
                )

            # Pinned Noise_NKpsk2 session succeeds and hides plaintext from relay wire log!
            secret_msg = b"TOP-SECRET-COMPANY-CHARTER-PLAINTEXT"
            client_session = await relay.connect_client(
                node_id=transport.node_id,
                pinned_node_ed25519_pub=node_kp.public_key_b64u,
                client_id="founder_browser",
                psk=invite_psk,
                psk_id="inv_1",
            )
            resp = await relay.send_encrypted_request(
                node_id=transport.node_id,
                client_id="founder_browser",
                session=client_session,
                plaintext=secret_msg,
            )
            assert resp == b"ACK:" + secret_msg
            assert observed_hashes == [client_session.handshake_hash_hex]
            wire_dump = "\n".join(relay.observed_wire_frames)
            assert "TOP-SECRET-COMPANY-CHARTER-PLAINTEXT" not in wire_dump

            # Content-free PushWakeSignal arrives over authenticated link.
            assert await transport.emit_push_wake(
                PushWakeSignal(transport.node_id, "waiting_on_you", "ev_99"),
            )
            assert relay.push_wakes[0]["urgency"] == "waiting_on_you"

            # Chunked POST webhook strips X-Sourdough-* headers and reassembles cleanly.
            wh_resp = await relay.forward_chunked_webhook(
                node_id=transport.node_id,
                webhook_route_id="route_slack_1",
                headers={"X-Signature": "abc", "X-Sourdough-Signature": "spoofed"},
                chunks=[b'{"hello":', b'"world"}'],
            )
            assert wh_resp["status_code"] == 202
            assert observed_webhooks[0].body == b'{"hello":"world"}'
            assert "X-Sourdough-Signature" not in observed_webhooks[0].headers

            # Max-sized webhook chunk + max-length request_id stays strictly <= 256 KiB wire limit!
            max_req_id = "r" * MAX_WEBHOOK_ID_CHARS
            max_ok = await relay.forward_chunked_webhook(
                node_id=transport.node_id,
                webhook_route_id="route_slack_1",
                headers={},
                chunks=[b"a" * MAX_WEBHOOK_CHUNK_BYTES],
                request_id=max_req_id,
            )
            assert max_ok["status_code"] == 202
            assert all(
                len(f.encode("utf-8")) <= MAX_RELAY_WIRE_FRAME_BYTES
                for f in relay.observed_wire_frames
            )

            # Oversize chunk (> MAX_WEBHOOK_CHUNK_BYTES, still < 256 KiB wire) rejected with 413!
            oversize = await relay.forward_chunked_webhook(
                node_id=transport.node_id,
                webhook_route_id="route_slack_1",
                headers={},
                chunks=[b"x" * (MAX_WEBHOOK_CHUNK_BYTES + 1024)],
            )
            assert oversize["status_code"] == 413
        finally:
            await transport.stop()

    asyncio.run(_run())


def test_relay_concurrent_multiplex_graceful_drain_reconnect_and_buffer_cap() -> None:
    """Verify non-blocking multiplexing, graceful stop drain, reconnect cleanup, & exact cap."""

    async def _run() -> None:
        clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
        node_kp = generate_ed25519_keypair()
        relay = InMemoryBlindRelay()
        slow_started = asyncio.Event()
        release_slow = asyncio.Event()

        async def _tunnel_handler(plaintext: bytes, _hh: str) -> bytes:
            if plaintext == b"SLOW":
                slow_started.set()
                await release_slow.wait()
                return b"SLOW_DONE"
            return b"FAST:" + plaintext

        async def _webhook_handler(frame: WebhookIngressFrame) -> WebhookResponseFrame:
            return WebhookResponseFrame(frame.request_id, 200, {}, b"ok")

        transport = E2eeRelayTransport(
            relay_url="wss://relay.example.org/ws",
            node_keypair=node_kp,
            clock=clock,
            dialer=relay.dial,
            tunnel_handler=_tunnel_handler,
            webhook_handler=_webhook_handler,
            max_sessions=2,
            max_total_webhook_bytes=64 * 1024,
            reconnect_initial_delay_seconds=0.02,
        )
        await transport.start()
        try:
            # 1. Configured 64 KiB aggregate webhook budget is honored (not raised to 180 KiB!).
            over_cap = await relay.forward_chunked_webhook(
                node_id=transport.node_id,
                webhook_route_id="route_cap",
                headers={},
                chunks=[b"z" * (70 * 1024)],
            )
            assert over_cap["status_code"] == 413

            # 2. Slow client A does NOT block client B's handshake or response.
            ses_a = await relay.connect_client(
                node_id=transport.node_id,
                pinned_node_ed25519_pub=node_kp.public_key_b64u,
                client_id="client_a",
            )
            slow_fut = asyncio.create_task(
                relay.send_encrypted_request(
                    node_id=transport.node_id,
                    client_id="client_a",
                    session=ses_a,
                    plaintext=b"SLOW",
                )
            )
            await asyncio.wait_for(slow_started.wait(), timeout=2.0)

            ses_b = await relay.connect_client(
                node_id=transport.node_id,
                pinned_node_ed25519_pub=node_kp.public_key_b64u,
                client_id="client_b",
            )
            fast_resp = await relay.send_encrypted_request(
                node_id=transport.node_id,
                client_id="client_b",
                session=ses_b,
                plaintext=b"PING",
            )
            assert fast_resp == b"FAST:PING"

            # Release slow request and verify completion.
            release_slow.set()
            assert await slow_fut == b"SLOW_DONE"

            # 3. Link drop clears link-scoped sessions so fresh clients can connect immediately!
            relay.drop_node_link(transport.node_id)
            for _ in range(50):
                if transport.is_connected and transport.node_id in relay._nodes:
                    break
                await asyncio.sleep(0.02)
            assert transport.is_connected
            ses_c = await relay.connect_client(
                node_id=transport.node_id,
                pinned_node_ed25519_pub=node_kp.public_key_b64u,
                client_id="client_c_after_reconnect",
            )
            assert (
                await relay.send_encrypted_request(
                    node_id=transport.node_id,
                    client_id="client_c_after_reconnect",
                    session=ses_c,
                    plaintext=b"AFTER",
                )
                == b"FAST:AFTER"
            )

            # 4. Graceful stop() drains an in-flight response before closing the link!
            slow_started.clear()
            release_slow.clear()
            drain_req = asyncio.create_task(
                relay.send_encrypted_request(
                    node_id=transport.node_id,
                    client_id="client_c_after_reconnect",
                    session=ses_c,
                    plaintext=b"SLOW",
                )
            )
            await asyncio.wait_for(slow_started.wait(), timeout=2.0)
            stop_task = asyncio.create_task(transport.stop(drain_seconds=5.0))
            await asyncio.sleep(0.05)
            release_slow.set()
            assert await drain_req == b"SLOW_DONE"
            await stop_task
        finally:
            await transport.stop(drain_seconds=1.0)

    asyncio.run(_run())


class _ReplacementLinkStub:
    def __init__(
        self,
        *,
        transport: E2eeRelayTransport,
        replacement: _ReplacementLinkStub | None = None,
    ) -> None:
        self._transport = transport
        self._replacement = replacement
        self.closed = False

    async def send_text(self, message: str) -> None:
        _ = message
        if self._replacement is not None:
            self._transport._link = self._replacement
            raise OSError("stale link broken")

    async def recv_text(self) -> str:
        raise EOFError

    async def close(self) -> None:
        self.closed = True


def test_relay_admission_bounds_and_value_error_resilience() -> None:
    """Verify queued webhook bytes stay budgeted, admission caps apply, and int-DoS drops."""

    async def _run() -> None:
        clock = FixedClock(datetime(2026, 6, 1, 12, 0, tzinfo=UTC))
        node_kp = generate_ed25519_keypair()
        relay = InMemoryBlindRelay()
        hook_started = asyncio.Event()
        release_hook = asyncio.Event()

        async def _tunnel(plain: bytes, _hh: str) -> bytes:
            return b"OK:" + plain

        async def _webhook(frame: WebhookIngressFrame) -> WebhookResponseFrame:
            hook_started.set()
            await release_hook.wait()
            return WebhookResponseFrame(frame.request_id, 200, {}, b"ok")

        transport = E2eeRelayTransport(
            relay_url="wss://relay.sourdough.test/v1/node",
            node_keypair=node_kp,
            clock=clock,
            dialer=relay.dial,
            tunnel_handler=_tunnel,
            webhook_handler=_webhook,
            max_total_webhook_bytes=4096,
            max_in_flight_requests=1,
            max_pending_webhooks=4,
        )
        await transport.start()
        try:
            await transport._dispatch_raw_frame('{"n":' + ("9" * 5000) + "}")
            assert transport.is_connected

            hook_task = asyncio.create_task(
                relay.forward_chunked_webhook(
                    node_id=transport.node_id,
                    webhook_route_id="route_budget",
                    headers={},
                    chunks=[b"a" * 3000],
                )
            )
            await asyncio.wait_for(hook_started.wait(), timeout=2.0)
            rejected_bytes = await relay.forward_chunked_webhook(
                node_id=transport.node_id,
                webhook_route_id="route_budget",
                headers={},
                chunks=[b"b" * 2000],
            )
            assert rejected_bytes["status_code"] == 413
            rejected_tasks = await relay.forward_chunked_webhook(
                node_id=transport.node_id,
                webhook_route_id="route_budget",
                headers={},
                chunks=[b"c" * 100],
            )
            assert rejected_tasks["status_code"] == 429
            release_hook.set()
            ok_resp = await asyncio.wait_for(hook_task, timeout=2.0)
            assert ok_resp["status_code"] == 200
            assert transport._in_flight_webhook_bytes == 0
            assert transport._in_flight_webhook_count == 0
        finally:
            await transport.stop(drain_seconds=0.2)

    asyncio.run(_run())


def test_relay_send_failure_link_isolation_and_drain_cancel_propagation() -> None:
    """Verify stale send failures spare replacement links and drain timeout cancels queued work."""

    async def _run() -> None:
        clock = FixedClock(datetime(2026, 6, 1, 12, 0, tzinfo=UTC))
        node_kp = generate_ed25519_keypair()
        relay = InMemoryBlindRelay()
        second_noise_ran = False
        first_noise_started = asyncio.Event()
        release_first_noise = asyncio.Event()

        async def _tunnel(plain: bytes, _hh: str) -> bytes:
            nonlocal second_noise_ran
            if plain == b"BLOCK_1":
                first_noise_started.set()
                await release_first_noise.wait()
                return b"DONE_1"
            second_noise_ran = True
            await asyncio.sleep(5.0)
            return b"SHOULD_NOT_RUN"

        transport = E2eeRelayTransport(
            relay_url="wss://relay.sourdough.test/v1/node",
            node_keypair=node_kp,
            clock=clock,
            dialer=relay.dial,
            tunnel_handler=_tunnel,
            max_in_flight_requests=4,
        )
        await transport.start()
        try:
            new_link = _ReplacementLinkStub(transport=transport)
            old_link = _ReplacementLinkStub(transport=transport, replacement=new_link)
            saved_link = transport._link
            transport._link = old_link
            try:
                with contextlib.suppress(ConnectionError):
                    await transport._send_json_bounded({"type": "ping"})
                assert old_link.closed is True
                assert new_link.closed is False
                assert transport._link is new_link
            finally:
                transport._link = saved_link

            ses = await relay.connect_client(
                node_id=transport.node_id,
                pinned_node_ed25519_pub=node_kp.public_key_b64u,
                client_id="client_drain_cancel",
            )
            req1 = asyncio.create_task(
                relay.send_encrypted_request(
                    node_id=transport.node_id,
                    client_id="client_drain_cancel",
                    session=ses,
                    plaintext=b"BLOCK_1",
                )
            )
            await asyncio.wait_for(first_noise_started.wait(), timeout=2.0)
            req2 = asyncio.create_task(
                relay.send_encrypted_request(
                    node_id=transport.node_id,
                    client_id="client_drain_cancel",
                    session=ses,
                    plaintext=b"SECOND_AFTER_TIMEOUT",
                )
            )
            await asyncio.sleep(0.03)
            await asyncio.wait_for(transport.stop(drain_seconds=0.05), timeout=1.0)
            assert second_noise_ran is False
            req1.cancel()
            req2.cancel()
            await asyncio.gather(req1, req2, return_exceptions=True)
        finally:
            await transport.stop(drain_seconds=0.2)

    asyncio.run(_run())


def test_relay_origin_link_binding_handshake_isolation_and_nested_json_guard() -> None:
    """Verify reconnect response isolation, PSK quota/capacity isolation, & nested JSON drop."""

    async def _run() -> None:
        clock = FixedClock(datetime(2026, 6, 1, 12, 0, tzinfo=UTC))
        node_kp = generate_ed25519_keypair()
        relay = InMemoryBlindRelay()
        invite_psk = b"reserved-psk-32-bytes-for-admin!"
        handler_started = asyncio.Event()
        release_handler = asyncio.Event()

        async def _tunnel(plain: bytes, _hh: str) -> bytes:
            if plain == b"STALE":
                handler_started.set()
                await release_handler.wait()
                return b"STALE_REPLY"
            return b"OK:" + plain

        transport = E2eeRelayTransport(
            relay_url="wss://relay.sourdough.test/v1/node",
            node_keypair=node_kp,
            clock=clock,
            dialer=relay.dial,
            tunnel_handler=_tunnel,
            psk_lookup=lambda pid: invite_psk if pid == "admin_psk" else None,
            session_auth_predicate=lambda resp: resp.startswith(b"OK:FOUNDER"),
            max_sessions=4,
            max_handshakes_per_minute=16,
            provisional_session_ttl_seconds=1.0,
            reconnect_initial_delay_seconds=0.02,
        )
        await transport.start()
        try:
            # 1. 50,000-deep nested array in `type` rejected before json.loads without stall!
            nested = '{"type":' + ("[" * 50_000) + ("]" * 50_000) + "}"
            await transport._dispatch_raw_frame(nested)
            assert transport.is_connected

            # 2. Unauth squatters fill provisional pool, yet paired Noise_NK founder still connects
            #    via recycled provisional slot, promotes after device proof, and resists eviction!
            for idx in range(20):
                await transport._dispatch_raw_frame(
                    f'{{"type":"noise_handshake_1","client_id":"bad_{idx}","msg1_b64":"!!!"}}'
                )
            for idx in range(2):
                await relay.connect_client(
                    node_id=transport.node_id,
                    pinned_node_ed25519_pub=node_kp.public_key_b64u,
                    client_id=f"unauth_{idx}",
                )
            founder_ses = await relay.connect_client(
                node_id=transport.node_id,
                pinned_node_ed25519_pub=node_kp.public_key_b64u,
                client_id="founder_nk",
            )
            assert (
                await relay.send_encrypted_request(
                    node_id=transport.node_id,
                    client_id="founder_nk",
                    session=founder_ses,
                    plaintext=b"FOUNDER_PROOF",
                )
                == b"OK:FOUNDER_PROOF"
            )
            assert transport._sessions["founder_nk"].authenticated is True

            # Unauth squatters cannot keep provisional slots alive past absolute provisional TTL!
            transport._sessions["unauth_1"].created_mono -= 30.0
            await transport._dispatch_raw_frame('{"type":"noop"}')
            assert "unauth_1" not in transport._sessions
            assert "founder_nk" in transport._sessions

            # PSK clients stay provisional until first decrypted Noise_NKpsk2 frame proves PSK!
            wrong_psk_init = NoiseNkInitiator(
                responder_static_pub=transport.x25519_keypair.public_bytes,
                psk=b"\x00" * 32,
            )
            fake_psk_ses_msg1 = base64.b64encode(wrong_psk_init.write_message_1(b"")).decode(
                "ascii"
            )
            await transport._dispatch_raw_frame(
                json.dumps(
                    {
                        "type": "noise_handshake_1",
                        "client_id": "forged_psk_id",
                        "psk_id": "admin_psk",
                        "msg1_b64": fake_psk_ses_msg1,
                    }
                )
            )
            assert transport._sessions["forged_psk_id"].authenticated is False
            admin_ses = await relay.connect_client(
                node_id=transport.node_id,
                pinned_node_ed25519_pub=node_kp.public_key_b64u,
                client_id="admin_client",
                psk=invite_psk,
                psk_id="admin_psk",
            )
            assert transport._sessions["admin_client"].authenticated is False
            assert (
                await relay.send_encrypted_request(
                    node_id=transport.node_id,
                    client_id="admin_client",
                    session=admin_ses,
                    plaintext=b"ADMIN",
                )
                == b"OK:ADMIN"
            )
            assert transport._sessions["admin_client"].authenticated is True
            for idx in range(2):
                extra_ses = await relay.connect_client(
                    node_id=transport.node_id,
                    pinned_node_ed25519_pub=node_kp.public_key_b64u,
                    client_id=f"auth_extra_{idx}",
                    psk=invite_psk,
                    psk_id="admin_psk",
                )
                assert transport._sessions[f"auth_extra_{idx}"].authenticated is False
                assert (
                    await relay.send_encrypted_request(
                        node_id=transport.node_id,
                        client_id=f"auth_extra_{idx}",
                        session=extra_ses,
                        plaintext=b"PING",
                    )
                    == b"OK:PING"
                )
                assert transport._sessions[f"auth_extra_{idx}"].authenticated is True
            # When all 4 slots are authenticated, unauth client gets session_capacity_exceeded!
            with pytest.raises(TimeoutError):
                await relay.connect_client(
                    node_id=transport.node_id,
                    pinned_node_ed25519_pub=node_kp.public_key_b64u,
                    client_id="unauth_when_all_auth",
                )
            assert any("session_capacity_exceeded" in f for f in relay.observed_wire_frames)

            # 3. Stale response from pre-reconnect handler is NOT sent over replacement link!
            stale_req = asyncio.create_task(
                relay.send_encrypted_request(
                    node_id=transport.node_id,
                    client_id="admin_client",
                    session=admin_ses,
                    plaintext=b"STALE",
                )
            )
            await asyncio.wait_for(handler_started.wait(), timeout=2.0)
            relay.drop_node_link(transport.node_id)
            for _ in range(50):
                if transport.is_connected and transport.node_id in relay._nodes:
                    break
                await asyncio.sleep(0.02)
            assert transport.is_connected
            frames_before = len(relay.observed_wire_frames)
            release_handler.set()
            await asyncio.sleep(0.05)
            assert len(relay.observed_wire_frames) == frames_before
            stale_req.cancel()
            await asyncio.gather(stale_req, return_exceptions=True)
        finally:
            await transport.stop(drain_seconds=0.2)

    asyncio.run(_run())


def test_relay_aad_binding_chunked_responses_active_eviction_and_pre_crypto_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify AAD request_id binding, <=256 KiB chunked replies, active TTL, & pre-crypto cap."""

    async def _run() -> None:
        clock = FixedClock(datetime(2026, 6, 1, 12, 0, tzinfo=UTC))
        node_kp = generate_ed25519_keypair()
        relay = InMemoryBlindRelay()
        invite_psk = b"pre-crypto-psk-32-bytes-isolated"
        slow_started = asyncio.Event()
        release_slow = asyncio.Event()

        async def _tunnel(plain: bytes, _hh: str) -> bytes:
            if plain == b"BIG_OK":
                return b"B" * (220 * 1024)
            if plain == b"TOO_BIG":
                return b"X" * (MAX_NOISE_RESPONSE_BYTES + 1)
            if plain == b"LONG_RUNNING":
                slow_started.set()
                await release_slow.wait()
                return b"LONG_DONE"
            return b"ECHO:" + plain

        transport = E2eeRelayTransport(
            relay_url="wss://relay.sourdough.test/v1/node",
            node_keypair=node_kp,
            clock=clock,
            dialer=relay.dial,
            tunnel_handler=_tunnel,
            psk_lookup=lambda pid: invite_psk if pid == "admin_psk" else None,
            principal_authenticator=lambda f: (
                "verified_admin" if f.get("relay_auth_proof") == "sig_ok" else None
            ),
            max_sessions=6,
            max_handshakes_per_minute=4,
            session_idle_ttl_seconds=1.0,
        )
        await transport.start()
        try:
            # 1. Pre-crypto unauth budget blocks rotating client_id/relay_principal/psk_id!
            read_calls = 0
            orig_read_msg1 = NoiseNkResponder.read_message_1

            def _counting_read_msg1(self: NoiseNkResponder, message: bytes) -> bytes:
                nonlocal read_calls
                read_calls += 1
                return orig_read_msg1(self, message)

            monkeypatch.setattr(NoiseNkResponder, "read_message_1", _counting_read_msg1)
            fake_msg1_b64 = base64.b64encode(b"\x01" * 48).decode("ascii")
            for idx in range(10):
                await transport._dispatch_raw_frame(
                    json.dumps(
                        {
                            "type": "noise_handshake_1",
                            "client_id": f"rot_cli_{idx}",
                            "relay_principal": f"spoofed_principal_{idx}",
                            "psk_id": "admin_psk",
                            "msg1_b64": fake_msg1_b64,
                        }
                    )
                )
            assert read_calls == 2
            assert any("handshake_rate_limited" in f for f in relay.observed_wire_frames)

            # Cryptographically verified principal connects via isolated auth pre-crypto bucket!
            ses = await relay.connect_client(
                node_id=transport.node_id,
                pinned_node_ed25519_pub=node_kp.public_key_b64u,
                client_id="auth_cli",
                psk=invite_psk,
                psk_id="admin_psk",
                extra_handshake_fields={"relay_auth_proof": "sig_ok"},
            )

            # 2. Oversized 220 KiB response is authenticated-chunked within 256 KiB wire limit!
            big_resp = await relay.send_encrypted_request(
                node_id=transport.node_id,
                client_id="auth_cli",
                session=ses,
                plaintext=b"BIG_OK",
            )
            assert big_resp == b"B" * (220 * 1024)
            assert all(
                len(f.encode("utf-8")) <= MAX_RELAY_WIRE_FRAME_BYTES
                for f in relay.observed_wire_frames
            )

            # Oversized response (>4 MiB) returns structured error without breaking session!
            with pytest.raises(RuntimeError, match="response_too_large"):
                await relay.send_encrypted_request(
                    node_id=transport.node_id,
                    client_id="auth_cli",
                    session=ses,
                    plaintext=b"TOO_BIG",
                )
            assert (
                await relay.send_encrypted_request(
                    node_id=transport.node_id,
                    client_id="auth_cli",
                    session=ses,
                    plaintext=b"STILL_ALIVE",
                )
                == b"ECHO:STILL_ALIVE"
            )

            # 3. Active Noise request is excluded from idle-session eviction and refreshes TTL!
            slow_task = asyncio.create_task(
                relay.send_encrypted_request(
                    node_id=transport.node_id,
                    client_id="auth_cli",
                    session=ses,
                    plaintext=b"LONG_RUNNING",
                )
            )
            await asyncio.wait_for(slow_started.wait(), timeout=2.0)
            tracked = transport._sessions["auth_cli"]
            tracked.last_activity_mono -= 600.0
            await transport._dispatch_raw_frame('{"type":"noop"}')
            assert "auth_cli" in transport._sessions
            release_slow.set()
            assert await asyncio.wait_for(slow_task, timeout=2.0) == b"LONG_DONE"
            assert tracked.in_flight_count == 0
            assert "auth_cli" in transport._sessions

            # 4. Tampering request_id fails AAD authentication in BOTH directions!
            tamper_ct = ses.encrypt_frame(b"PAY", aad=noise_data_aad("auth_cli", "req_real"))
            link = relay._nodes[transport.node_id][0]
            link.deliver(
                {
                    "type": "noise_data",
                    "client_id": "auth_cli",
                    "request_id": "req_swapped",
                    "ciphertext_b64": base64.b64encode(tamper_ct).decode("ascii"),
                }
            )
            await asyncio.sleep(0.05)
            assert "auth_cli" not in transport._sessions
            assert any("invalid_noise_frame" in f for f in relay.observed_wire_frames)

            # Also verify client-side decryption rejects response delivered under wrong request_id!
            ses2 = await relay.connect_client(
                node_id=transport.node_id,
                pinned_node_ed25519_pub=node_kp.public_key_b64u,
                client_id="auth_cli_2",
                psk=invite_psk,
                psk_id="admin_psk",
                extra_handshake_fields={"relay_auth_proof": "sig_ok"},
            )
            server_ct = transport._sessions["auth_cli_2"].session.encrypt_frame(
                b"SECRET", aad=noise_data_aad("auth_cli_2", "req_a")
            )
            with pytest.raises(AuthenticationError):
                ses2.decrypt_frame(server_ct, aad=noise_data_aad("auth_cli_2", "req_b"))
        finally:
            await transport.stop(drain_seconds=0.2)

    asyncio.run(_run())
