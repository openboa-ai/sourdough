"""In-memory Blind Relay fake implementing the open E2EE relay protocol for `$0` tests."""

from __future__ import annotations

import asyncio
import base64
import json
import urllib.parse
from typing import TYPE_CHECKING

from sourdough.adapters.transport_relay import (
    MAX_RELAY_WIRE_FRAME_BYTES,
    noise_data_aad,
)
from sourdough.foundation.types import sha256_hex
from sourdough.security.crypto import (
    NoiseNkInitiator,
    NoiseTransportSession,
    b64u_decode,
    canonical_relay_register_payload,
    random_token_b64u,
    verify_ed25519,
    verify_node_x25519_cert,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.adapters.transport_relay import RelayLink


class _QueueRelayLink:
    def __init__(
        self,
        relay: InMemoryBlindRelay,
        *,
        url: str,
        headers: Mapping[str, str],
    ) -> None:
        self._relay = relay
        self._url = url
        self.headers = dict(headers)
        self._incoming: asyncio.Queue[str] = asyncio.Queue()
        self._closed = False
        self._nonce = random_token_b64u(16)
        self._node_id: str | None = None
        self._incoming.put_nowait(json.dumps({"type": "hello", "relay_nonce": self._nonce}))

    def _handle_noise_data_frame(self, frame: Mapping[str, object]) -> None:
        req_id = str(frame["request_id"])
        raw_ct = base64.b64decode(str(frame["ciphertext_b64"]))
        if "chunk_total" in frame:
            idx, total = int(str(frame["chunk_index"])), int(str(frame["chunk_total"]))
            bucket = self._relay._pending_chunks.setdefault(req_id, [])
            bucket.append((idx, total, raw_ct))
            if len(bucket) < total:
                return
            self._relay._pending_chunks.pop(req_id, None)
            fut = self._relay._pending_data.pop(req_id, None)
            if fut is not None and not fut.done():
                fut.set_result(tuple(bucket))
            return
        fut = self._relay._pending_data.pop(req_id, None)
        if fut is not None and not fut.done():
            fut.set_result(((None, None, raw_ct),))

    def _handle_noise_error_frame(self, frame: Mapping[str, object]) -> None:
        req_id = frame.get("request_id")
        if isinstance(req_id, str):
            fut = self._relay._pending_data.pop(req_id, None)
            self._relay._pending_chunks.pop(req_id, None)
            if fut is not None and not fut.done():
                fut.set_exception(RuntimeError(f"noise_error:{frame.get('code')}"))

    async def send_text(self, message: str) -> None:
        if len(message.encode("utf-8")) > MAX_RELAY_WIRE_FRAME_BYTES:
            raise ConnectionError("Relay rejected outbound frame exceeding 256 KiB wire limit")
        self._relay.observed_wire_frames.append(message)
        frame = json.loads(message)
        ftype = frame.get("type")
        if ftype == "register":
            self._handle_register(frame)
        elif ftype == "push_wake":
            self._relay.push_wakes.append(frame)
        elif ftype == "noise_handshake_2":
            fut = self._relay._pending_handshakes.pop(str(frame["client_id"]), None)
            if fut is not None and not fut.done():
                fut.set_result(base64.b64decode(str(frame["msg2_b64"])))
        elif ftype == "noise_error":
            self._handle_noise_error_frame(frame)
        elif ftype == "noise_data":
            self._handle_noise_data_frame(frame)
        elif ftype == "webhook_response":
            wh_fut = self._relay._pending_webhooks.pop(str(frame["request_id"]), None)
            if wh_fut is not None and not wh_fut.done():
                wh_fut.set_result(frame)

    def _handle_register(self, frame: Mapping[str, object]) -> None:
        node_pub = str(frame["node_public_key_ed25519"])
        node_id = str(frame["node_id"])
        x25519_b64u = str(frame["x25519_public_b64u"])
        cert_sig = str(frame["x25519_cert_sig"])
        ts_ms = int(str(frame["timestamp_ms"]))
        sig = str(frame["signature_ed25519"])
        relay_host = (urllib.parse.urlsplit(self._url).hostname or "").lower()
        payload = canonical_relay_register_payload(
            relay_host=relay_host,
            node_id=node_id,
            relay_nonce=self._nonce,
            timestamp_ms=ts_ms,
        )
        ok = (
            sha256_hex(node_pub) == node_id
            and verify_ed25519(node_pub, payload, sig)
            and verify_node_x25519_cert(
                node_ed25519_public_b64u=node_pub,
                node_x25519_public_bytes=b64u_decode(x25519_b64u),
                cert_signature_b64u=cert_sig,
            )
        )
        if not ok:
            self._incoming.put_nowait(json.dumps({"type": "error", "reason": "bad_registration"}))
            return
        self._node_id = node_id
        self._relay._nodes[node_id] = (self, node_pub, b64u_decode(x25519_b64u), cert_sig)
        self._incoming.put_nowait(json.dumps({"type": "registered", "node_id": node_id}))

    async def recv_text(self) -> str:
        if self._closed:
            raise EOFError("Relay link closed")
        msg = await self._incoming.get()
        if msg == "__CLOSE__":
            self._closed = True
            raise EOFError("Relay link closed")
        return msg

    def deliver(self, frame: Mapping[str, object]) -> None:
        raw = json.dumps(dict(frame), sort_keys=True)
        self._relay.observed_wire_frames.append(raw)
        self._incoming.put_nowait(raw)

    def force_drop(self) -> None:
        """Simulate abrupt network disconnect from the Blind Relay side."""
        self._closed = True
        if self._node_id is not None:
            self._relay._nodes.pop(self._node_id, None)
        self._incoming.put_nowait("__CLOSE__")

    async def close(self) -> None:
        self._closed = True
        if self._node_id is not None:
            self._relay._nodes.pop(self._node_id, None)


class InMemoryBlindRelay:
    """Stateless zero-knowledge Blind Relay test fixture capturing every wire frame."""

    def __init__(self) -> None:
        """Initialize in-memory relay routing table and wire-frame audit log."""
        self.observed_wire_frames: list[str] = []
        self.push_wakes: list[dict[str, object]] = []
        self.dial_headers: list[dict[str, str]] = []
        self._nodes: dict[str, tuple[_QueueRelayLink, str, bytes, str]] = {}
        self._pending_handshakes: dict[str, asyncio.Future[bytes]] = {}
        self._pending_data: dict[
            str, asyncio.Future[tuple[tuple[int | None, int | None, bytes], ...]]
        ] = {}
        self._pending_chunks: dict[str, list[tuple[int | None, int | None, bytes]]] = {}
        self._pending_webhooks: dict[str, asyncio.Future[dict[str, object]]] = {}

    async def dial(self, url: str, headers: Mapping[str, str]) -> RelayLink:
        """Dialer callback passed into `E2eeRelayTransport`."""
        self.dial_headers.append(dict(headers))
        return _QueueRelayLink(self, url=url, headers=headers)

    async def connect_client(
        self,
        *,
        node_id: str,
        pinned_node_ed25519_pub: str,
        client_id: str = "cli_1",
        psk: bytes | None = None,
        psk_id: str | None = None,
        extra_handshake_fields: Mapping[str, object] | None = None,
    ) -> NoiseTransportSession:
        """Establish pinned Noise_NK / Noise_NKpsk2 session from a remote client."""
        link, _pub, x25519_pub, cert_sig = self._nodes[node_id]
        if not verify_node_x25519_cert(
            node_ed25519_public_b64u=pinned_node_ed25519_pub,
            node_x25519_public_bytes=x25519_pub,
            cert_signature_b64u=cert_sig,
        ):
            raise PermissionError("MITM detected: node X25519 cert failed Ed25519 pin check!")

        initiator = NoiseNkInitiator(responder_static_pub=x25519_pub, psk=psk)
        msg1 = initiator.write_message_1(b"")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bytes] = loop.create_future()
        self._pending_handshakes[client_id] = fut
        frame: dict[str, object] = {
            "type": "noise_handshake_1",
            "client_id": client_id,
            "msg1_b64": base64.b64encode(msg1).decode("ascii"),
            "psk_id": psk_id,
        }
        if extra_handshake_fields:
            frame.update(extra_handshake_fields)
        link.deliver(frame)
        msg2 = await asyncio.wait_for(fut, timeout=2.0)
        _, session = initiator.read_message_2(msg2)
        return session

    async def send_encrypted_request(
        self,
        *,
        node_id: str,
        client_id: str,
        session: NoiseTransportSession,
        plaintext: bytes,
        request_id: str | None = None,
    ) -> bytes:
        """Send E2EE request ciphertext through relay and decrypt authenticated response."""
        link = self._nodes[node_id][0]
        req_id = request_id if request_id is not None else random_token_b64u(8)
        ct = session.encrypt_frame(plaintext, aad=noise_data_aad(client_id, req_id))
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[tuple[int | None, int | None, bytes], ...]] = loop.create_future()
        self._pending_data[req_id] = fut
        link.deliver(
            {
                "type": "noise_data",
                "client_id": client_id,
                "request_id": req_id,
                "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
            },
        )
        chunks = await asyncio.wait_for(fut, timeout=2.0)
        parts: list[bytes] = []
        for expected_idx, (idx, total, chunk_ct) in enumerate(chunks):
            if idx is not None and (idx != expected_idx or total != len(chunks)):
                raise RuntimeError("Corrupted chunk ordering on relay response")
            aad = (
                noise_data_aad(client_id, req_id)
                if idx is None
                else noise_data_aad(
                    client_id, req_id, chunk_index=expected_idx, chunk_total=len(chunks)
                )
            )
            parts.append(session.decrypt_frame(chunk_ct, aad=aad))
        return b"".join(parts)

    def drop_node_link(self, node_id: str) -> None:
        """Simulate an abrupt Blind Relay link drop for `node_id` to test reconnect cleanup."""
        entry = self._nodes.get(node_id)
        if entry is not None:
            entry[0].force_drop()

    async def forward_chunked_webhook(
        self,
        *,
        node_id: str,
        webhook_route_id: str,
        headers: Mapping[str, str],
        chunks: list[bytes],
        request_id: str | None = None,
    ) -> dict[str, object]:
        """Forward a chunked `POST` webhook frame sequence to the Sovereign Node."""
        link = self._nodes[node_id][0]
        req_id = request_id if request_id is not None else random_token_b64u(8)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, object]] = loop.create_future()
        self._pending_webhooks[req_id] = fut
        link.deliver(
            {
                "type": "webhook_ingress_start",
                "request_id": req_id,
                "webhook_route_id": webhook_route_id,
                "headers": dict(headers),
            },
        )
        for chunk in chunks:
            link.deliver(
                {
                    "type": "webhook_ingress_chunk",
                    "request_id": req_id,
                    "chunk_b64": base64.b64encode(chunk).decode("ascii"),
                },
            )
        link.deliver({"type": "webhook_ingress_end", "request_id": req_id})
        return await asyncio.wait_for(fut, timeout=2.0)
