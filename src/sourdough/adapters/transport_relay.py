"""Outbound-only E2EE Blind Relay `RemoteTransport` adapter (`Noise_NK` / `Noise_NKpsk2`)."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import re
import time
import urllib.parse
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from sourdough.foundation.errors import ServiceUnavailableError, SourdoughError, ValidationError
from sourdough.foundation.ports import (
    PushWakeSignal,
    UpgradeAuthHeaderProvider,
    WebhookIngressFrame,
    WebhookIngressHandler,
    WebhookResponseFrame,
)
from sourdough.foundation.types import sha256_hex
from sourdough.security import crypto as _crypto

if TYPE_CHECKING:
    from sourdough.foundation.clock import Clock
    from sourdough.security.crypto import Ed25519Keypair, NoiseTransportSession, X25519Keypair

MAX_RELAY_WIRE_FRAME_BYTES, MAX_NOISE_DATA_CHUNK_BYTES = 256 * 1024, 180 * 1024
MAX_NOISE_RESPONSE_BYTES, MIN_NOISE_HANDSHAKE_MSG_BYTES = 4 * 1024 * 1024, 48
MAX_WEBHOOK_CHUNK_BYTES, MAX_WEBHOOK_CHUNKS = 180 * 1024, 64
MAX_WEBHOOK_BODY_BYTES, MAX_WEBHOOK_RESPONSE_BYTES = 1024 * 1024, 64 * 1024
MAX_NOISE_HANDSHAKE_MSG_BYTES = 65_535
MAX_NOISE_HANDSHAKE_B64_CHARS = ((MAX_NOISE_HANDSHAKE_MSG_BYTES + 2) // 3) * 4
DEFAULT_MAX_PENDING_WEBHOOKS, DEFAULT_WEBHOOK_IDLE_TTL_SECONDS = 64, 30.0
DEFAULT_MAX_TOTAL_WEBHOOK_BYTES = 8 * 1024 * 1024
MAX_WEBHOOK_ID_CHARS, MAX_WEBHOOK_HEADERS, MAX_WEBHOOK_HEADERS_BYTES = 128, 64, 16 * 1024
DEFAULT_MAX_RELAY_SESSIONS, DEFAULT_SESSION_IDLE_TTL_SECONDS = 64, 300.0
DEFAULT_PROVISIONAL_SESSION_TTL_SECONDS, DEFAULT_MAX_HANDSHAKES_PER_MINUTE = 10.0, 60
DEFAULT_RELAY_REGISTRATION_TIMEOUT_SECONDS = 10.0
DEFAULT_RELAY_SEND_TIMEOUT_SECONDS, DEFAULT_RELAY_CLOSE_TIMEOUT_SECONDS = 10.0, 5.0
DEFAULT_MAX_IN_FLIGHT_REQUESTS, MAX_CLIENT_ID_CHARS = 32, 128
MAX_RELAY_JSON_DEPTH, MAX_RELAY_JSON_CONTAINERS, MAX_TRACKED_HANDSHAKE_PRINCIPALS = 8, 128, 256


_FRAME_DROP_ERRORS = (
    SourdoughError,
    ValueError,
    TypeError,
    KeyError,
    binascii.Error,
    RuntimeError,
    ConnectionError,
)
_JSON_STRUCT_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|[][{}]')


def _json_within_depth_limit(
    raw: str,
    *,
    max_depth: int = MAX_RELAY_JSON_DEPTH,
    max_containers: int = MAX_RELAY_JSON_CONTAINERS,
) -> bool:
    if raw.count("{") + raw.count("[") <= max_depth:
        return True
    depth = containers = 0
    for match in _JSON_STRUCT_TOKEN_RE.finditer(raw):
        tok = match.group(0)
        if tok in ("{", "["):
            depth += 1
            containers += 1
            if depth > max_depth or containers > max_containers:
                return False
        elif tok in ("}", "]"):
            depth -= 1
            if depth < 0:
                return False
    return True


def _parse_register_json(raw: str, label: str) -> Mapping[str, object]:
    if not _json_within_depth_limit(raw):
        raise ValidationError("relay_register_failed", f"Relay {label} frame exceeded depth cap.")
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ValidationError("relay_register_failed", f"Relay {label} is not valid JSON.") from exc
    if not isinstance(parsed, Mapping):
        raise ValidationError("relay_register_failed", f"Relay {label} must be a JSON object.")
    return parsed


@dataclass(slots=True)
class _TrackedNoiseSession:
    session: NoiseTransportSession
    last_activity_mono: float
    last_task: asyncio.Task[None] | None = None
    authenticated: bool = False
    in_flight_count: int = 0
    created_mono: float = 0.0


def noise_data_aad(
    client_id: str,
    request_id: str,
    *,
    chunk_index: int | None = None,
    chunk_total: int | None = None,
) -> bytes:
    """Build canonical AEAD associated data binding Noise ciphertext to client/request/chunk."""
    fields: list[object] = ["sourdough-noise-data-v1", client_id, request_id]
    if chunk_index is not None:
        fields.extend((chunk_index, chunk_total))
    return json.dumps(fields, separators=(",", ":")).encode("utf-8")


type TunnelRequestHandler = Callable[[bytes, str], Awaitable[bytes]]


class RelayLink(Protocol):
    """Minimal async JSON/text WebSocket link abstraction (live `websockets` or in-memory fake)."""

    async def send_text(self, message: str) -> None:
        """Send one framed text message to the Blind Relay."""

    async def recv_text(self) -> str:
        """Receive next framed text message from the Blind Relay."""

    async def close(self) -> None:
        """Close the WebSocket link cleanly."""


type RelayDialer = Callable[[str, Mapping[str, str]], Awaitable[RelayLink]]


@dataclass(slots=True)
class _WebhookBuffer:
    request_id: str
    webhook_route_id: str
    headers: dict[str, str]
    chunks: list[bytes]
    total_bytes: int = 0
    header_bytes: int = 0
    last_activity_mono: float = 0.0


def build_oauth_ws_subprotocols(bearer_token: str | None) -> list[str]:
    """Format vendor-neutral OAuth 2.0 WebSocket subprotocols (never `?query` tokens)."""
    protocols = ["sourdough-relay-v1"]
    if bearer_token:
        protocols.append(f"relay-auth.{bearer_token}")
    return protocols


class E2eeRelayTransport:
    """Outbound-only Blind Relay client implementing `RemoteTransport` + `Noise_NK` multiplexing."""

    def __init__(
        self,
        *,
        relay_url: str,
        node_keypair: Ed25519Keypair,
        clock: Clock,
        dialer: RelayDialer,
        tunnel_handler: TunnelRequestHandler,
        webhook_handler: WebhookIngressHandler | None = None,
        upgrade_auth_header_provider: UpgradeAuthHeaderProvider | None = None,
        psk_lookup: Callable[[str], bytes | None] | None = None,
        principal_authenticator: Callable[[Mapping[str, object]], str | None] | None = None,
        session_auth_predicate: Callable[[bytes], bool] | None = None,
        x25519_keypair: X25519Keypair | None = None,
        max_sessions: int = DEFAULT_MAX_RELAY_SESSIONS,
        session_idle_ttl_seconds: float = DEFAULT_SESSION_IDLE_TTL_SECONDS,
        provisional_session_ttl_seconds: float = DEFAULT_PROVISIONAL_SESSION_TTL_SECONDS,
        max_handshakes_per_minute: int = DEFAULT_MAX_HANDSHAKES_PER_MINUTE,
        max_pending_webhooks: int = DEFAULT_MAX_PENDING_WEBHOOKS,
        webhook_idle_ttl_seconds: float = DEFAULT_WEBHOOK_IDLE_TTL_SECONDS,
        max_total_webhook_bytes: int = DEFAULT_MAX_TOTAL_WEBHOOK_BYTES,
        registration_timeout_seconds: float = DEFAULT_RELAY_REGISTRATION_TIMEOUT_SECONDS,
        send_timeout_seconds: float = DEFAULT_RELAY_SEND_TIMEOUT_SECONDS,
        close_timeout_seconds: float = DEFAULT_RELAY_CLOSE_TIMEOUT_SECONDS,
        max_in_flight_requests: int = DEFAULT_MAX_IN_FLIGHT_REQUESTS,
        reconnect_initial_delay_seconds: float = 0.25,
    ) -> None:
        """Initialize outbound E2EE relay transport pinned to `node_keypair`."""
        if max_total_webhook_bytes < 1:
            raise ValidationError(
                "invalid_webhook_buffer_limit", "max_total_webhook_bytes must be positive."
            )
        self.relay_url, self.node_keypair = relay_url, node_keypair
        self.node_id = sha256_hex(node_keypair.public_key_b64u)
        self.x25519_keypair = x25519_keypair or _crypto.generate_x25519_keypair()
        self.x25519_cert_sig = _crypto.sign_node_x25519_cert(
            node_ed25519_private_b64u=node_keypair.private_key_b64u,
            node_x25519_public_bytes=self.x25519_keypair.public_bytes,
        )
        self._clock, self._dialer = clock, dialer
        self._tunnel_handler, self._webhook_handler = tunnel_handler, webhook_handler
        self._upgrade_auth, self._psk_lookup = upgrade_auth_header_provider, psk_lookup
        self._principal_authenticator = principal_authenticator
        self._session_auth_predicate = session_auth_predicate
        self._max_sessions = max(1, max_sessions)
        self._reserved_auth_sessions = self._max_sessions // 2 if self._max_sessions >= 4 else 0
        self._session_idle_ttl = max(1.0, session_idle_ttl_seconds)
        self._provisional_ttl = max(0.5, provisional_session_ttl_seconds)
        self._max_handshakes_per_minute = max(1, max_handshakes_per_minute)
        half_hs = max(1, self._max_handshakes_per_minute // 2)
        self._max_unauth_handshakes_per_minute = (
            half_hs if self._max_handshakes_per_minute >= 4 else self._max_handshakes_per_minute
        )
        self._max_principal_handshakes_per_minute = max(4, self._max_handshakes_per_minute // 4)
        self._max_pending_webhooks = max(1, max_pending_webhooks)
        self._webhook_idle_ttl = max(0.5, webhook_idle_ttl_seconds)
        self._max_total_webhook_bytes = max_total_webhook_bytes
        self._registration_timeout = max(0.05, registration_timeout_seconds)
        self._send_timeout = max(0.05, send_timeout_seconds)
        self._close_timeout = max(0.05, close_timeout_seconds)
        self._reconnect_initial_delay = max(0.01, reconnect_initial_delay_seconds)
        self._max_in_flight = max(1, max_in_flight_requests)
        self._dispatch_sem, self._send_lock = asyncio.Semaphore(self._max_in_flight), asyncio.Lock()
        self._auth_handshake_timestamps: deque[float] = deque()
        self._unauth_handshake_timestamps: deque[float] = deque()
        self._principal_handshakes: OrderedDict[str, deque[float]] = OrderedDict()
        self._link: RelayLink | None = None
        self._running = self._accepting = self._connected = False
        self._sessions: dict[str, _TrackedNoiseSession] = {}
        self._webhook_buffers: dict[str, _WebhookBuffer] = {}
        self._in_flight_webhook_bytes = self._in_flight_webhook_count = 0
        self._in_flight_tasks: set[asyncio.Task[None]] = set()
        self._reader_task: asyncio.Task[None] | None = None

    @property
    def is_connected(self) -> bool:
        """Return True when registered and actively pumping frames on the Blind Relay."""
        return self._connected and self._reader_task is not None and not self._reader_task.done()

    async def _register_once(self) -> None:
        headers: dict[str, str] = {}
        if self._upgrade_auth is not None:
            auth_val = await self._upgrade_auth(self.node_id)
            if auth_val:
                headers["Authorization"] = auth_val
        self._link = link = await self._dialer(self.relay_url, headers)
        hello = _parse_register_json(await link.recv_text(), "hello")
        raw_nonce = hello.get("relay_nonce")
        if not isinstance(raw_nonce, str) or not raw_nonce.strip():
            raise ValidationError("relay_register_failed", "Relay hello frame missing relay_nonce.")
        relay_host = (urllib.parse.urlsplit(self.relay_url).hostname or "").lower()
        ts_ms = int(self._clock.now_utc().timestamp() * 1000)
        sig_payload = _crypto.canonical_relay_register_payload(
            relay_host=relay_host, node_id=self.node_id, relay_nonce=raw_nonce, timestamp_ms=ts_ms
        )
        reg_frame = {
            "type": "register",
            "node_id": self.node_id,
            "node_public_key_ed25519": self.node_keypair.public_key_b64u,
            "x25519_public_b64u": self.x25519_keypair.public_b64u,
            "x25519_cert_sig": self.x25519_cert_sig,
            "relay_nonce": raw_nonce,
            "timestamp_ms": ts_ms,
            "signature_ed25519": _crypto.sign_ed25519(
                self.node_keypair.private_key_b64u, sig_payload
            ),
        }
        await link.send_text(json.dumps(reg_frame, sort_keys=True))
        ack = _parse_register_json(await link.recv_text(), "ack")
        if ack.get("type") != "registered":
            raise ValidationError("relay_register_failed", f"Relay rejected registration: {ack}")

    async def start(self) -> None:
        """Dial Blind Relay outbound, complete `sourdough-relay-register-v1`, and pump frames."""
        try:
            async with asyncio.timeout(self._registration_timeout):
                await self._register_once()
        except BaseException as exc:
            await self._close_link_bounded(self._link)
            self._link = None
            if isinstance(exc, TimeoutError):
                msg = f"Blind Relay registration timed out after {self._registration_timeout}s."
                raise ServiceUnavailableError("relay_register_timeout", msg) from exc
            raise
        self._running = self._accepting = self._connected = True
        self._reader_task = asyncio.create_task(self._pump_loop())

    async def _close_link_bounded(self, link: RelayLink | None) -> None:
        if link is None:
            return
        with contextlib.suppress(OSError, RuntimeError, TimeoutError):
            async with asyncio.timeout(self._close_timeout):
                await link.close()

    async def _send_json_bounded(
        self, payload: Mapping[str, object], *, expected_link: RelayLink | None = None
    ) -> None:
        link = expected_link if expected_link is not None else self._link
        if link is None or self._link is not link:
            raise ConnectionError("Relay link is not active.")
        encoded = json.dumps(dict(payload), sort_keys=True)
        if len(encoded.encode("utf-8")) > MAX_RELAY_WIRE_FRAME_BYTES:
            raise ValidationError("relay_frame_too_large", "Outbound relay frame exceeded 256 KiB.")
        async with self._send_lock:
            if self._link is not link:
                raise ConnectionError("Relay link changed before send.")
            try:
                async with asyncio.timeout(self._send_timeout):
                    await link.send_text(encoded)
            except (TimeoutError, ConnectionError, OSError) as exc:
                await self._close_active_link(expected_link=link)
                raise ConnectionError(f"Relay send failed or timed out: {exc}") from exc

    async def stop(self, *, drain_seconds: float = 30.0) -> None:
        """Stop accepting new work, drain in-flight responses within `drain_seconds`, then close."""
        self._running = self._accepting = self._connected = False
        deadline = time.monotonic() + max(0.05, drain_seconds)
        try:
            if self._reader_task is not None:
                self._reader_task.cancel()
                errs = (asyncio.CancelledError, TimeoutError, OSError, RuntimeError, ValueError)
                with contextlib.suppress(*errs):
                    await asyncio.wait_for(
                        self._reader_task, timeout=max(0.05, min(1.0, deadline - time.monotonic()))
                    )
                self._reader_task = None
            if self._in_flight_tasks:
                rem = max(0.01, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*list(self._in_flight_tasks), return_exceptions=True),
                        timeout=rem,
                    )
                except TimeoutError:
                    for task in list(self._in_flight_tasks):
                        task.cancel()
                    with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                        await asyncio.wait_for(
                            asyncio.gather(*list(self._in_flight_tasks), return_exceptions=True),
                            timeout=1.0,
                        )
        finally:
            await self._close_active_link()

    async def emit_push_wake(self, signal: PushWakeSignal) -> bool:
        """Emit content-free `Waiting on you` wake signal over authenticated relay link."""
        if not self.is_connected or self._link is None:
            return False
        frame: dict[str, object] = {
            "type": "push_wake",
            "node_id": signal.node_id,
            "urgency": signal.urgency,
            "event_id": signal.event_id,
        }
        if signal.encrypted_preview_b64 is not None:
            frame["encrypted_preview_b64"] = signal.encrypted_preview_b64
        try:
            await self._send_json_bounded(frame)
        except ConnectionError:
            return False
        return True

    async def _close_active_link(self, *, expected_link: RelayLink | None = None) -> None:
        if expected_link is not None and self._link is not expected_link:
            await self._close_link_bounded(expected_link)
            return
        link, self._link, self._connected = self._link, None, False
        self._sessions.clear()
        self._webhook_buffers.clear()
        await self._close_link_bounded(link)

    async def _reconnect_link_once(self) -> bool:
        try:
            async with asyncio.timeout(self._registration_timeout):
                await self._register_once()
        except asyncio.CancelledError:
            raise
        except (SourdoughError, EOFError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
            logging.getLogger(__name__).warning("Blind Relay reconnect failed: %s", exc)
            await self._close_active_link()
            return False
        self._connected = True
        return True

    def _track_in_flight(self, task: asyncio.Task[None]) -> None:
        self._in_flight_tasks.add(task)
        task.add_done_callback(self._in_flight_tasks.discard)

    async def _dispatch_raw_frame(self, raw: str) -> None:
        if not self._accepting:
            return
        if len(raw.encode("utf-8")) > MAX_RELAY_WIRE_FRAME_BYTES or not _json_within_depth_limit(
            raw
        ):
            logging.getLogger(__name__).warning("Dropped oversized or overly nested relay frame.")
            return
        try:
            parsed = json.loads(raw)
        except ValueError, TypeError:
            return
        if not isinstance(parsed, Mapping):
            return
        try:
            await self._handle_frame(parsed)
        except asyncio.CancelledError:
            raise
        except _FRAME_DROP_ERRORS:
            logging.getLogger(__name__).warning("Dropped malformed relay frame", exc_info=True)

    async def _pump_loop(self) -> None:
        backoff = self._reconnect_initial_delay
        try:
            while self._running:
                if self._link is None or not self._connected:
                    if await self._reconnect_link_once():
                        backoff = self._reconnect_initial_delay
                    else:
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2.0, 15.0)
                        continue
                link = self._link
                if link is None:
                    continue
                try:
                    raw = await link.recv_text()
                    await self._dispatch_raw_frame(raw)
                except asyncio.CancelledError:
                    raise
                except EOFError, ConnectionError, OSError, RuntimeError:
                    await self._close_active_link(expected_link=link)
                    continue
        finally:
            self._connected = False

    async def _handle_frame(self, frame: Mapping[str, object]) -> None:
        self._evict_idle_state()
        raw_type = frame.get("type")
        if not isinstance(raw_type, str) or len(raw_type) > 64:
            return
        if raw_type == "noise_handshake_1":
            await self._handle_noise_handshake(frame)
        elif raw_type == "noise_data":
            await self._handle_noise_data(frame)
        elif raw_type == "noise_close":
            raw_cid = frame.get("client_id")
            if isinstance(raw_cid, str) and len(raw_cid) <= MAX_CLIENT_ID_CHARS:
                self._sessions.pop(raw_cid, None)
        elif raw_type in {"webhook_ingress_start", "webhook_ingress_chunk", "webhook_ingress_end"}:
            await self._handle_webhook_frame(raw_type, frame)

    def promote_session(self, client_id: str) -> bool:
        """Promote a provisional Noise_NK session to authenticated after device Ed25519 proof."""
        tracked = self._sessions.get(client_id)
        if tracked is None:
            return False
        tracked.authenticated = True
        tracked.last_activity_mono = time.monotonic()
        return True

    def _evict_idle_state(self) -> None:
        now = time.monotonic()
        for cid, v in list(self._sessions.items()):
            ttl = self._session_idle_ttl if v.authenticated else self._provisional_ttl
            ref = v.last_activity_mono if v.authenticated else v.created_mono
            if v.in_flight_count == 0 and (now - ref) >= ttl:
                self._sessions.pop(cid, None)
        for rid, b in list(self._webhook_buffers.items()):
            if (now - b.last_activity_mono) >= self._webhook_idle_ttl:
                self._webhook_buffers.pop(rid, None)

    def _total_pending_webhook_bytes(self) -> int:
        return (
            sum(b.total_bytes + b.header_bytes for b in self._webhook_buffers.values())
            + self._in_flight_webhook_bytes
        )

    def _allow_rate_bucket(self, bucket: deque[float], cap: int, now_mono: float) -> bool:
        cutoff = now_mono - 60.0
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= cap:
            return False
        bucket.append(now_mono)
        return True

    def _allow_authenticated_principal_handshake(self, principal: str, now_mono: float) -> bool:
        bucket = self._principal_handshakes.get(principal)
        if bucket is None:
            if len(self._principal_handshakes) >= MAX_TRACKED_HANDSHAKE_PRINCIPALS:
                self._principal_handshakes.popitem(last=False)
            bucket = self._principal_handshakes[principal] = deque()
        else:
            self._principal_handshakes.move_to_end(principal)
        return self._allow_rate_bucket(bucket, self._max_principal_handshakes_per_minute, now_mono)

    def _allow_pre_crypto_handshake(
        self, *, authenticated: bool, verified_principal: str | None
    ) -> bool:
        now = time.monotonic()
        if verified_principal is not None and not self._allow_authenticated_principal_handshake(
            verified_principal, now
        ):
            return False
        bucket, cap = (
            (self._auth_handshake_timestamps, self._max_handshakes_per_minute)
            if authenticated
            else (self._unauth_handshake_timestamps, self._max_unauth_handshakes_per_minute)
        )
        return self._allow_rate_bucket(bucket, cap, now)

    def _oldest_idle_provisional_id(self) -> str | None:
        idle = [
            (v.created_mono, k)
            for k, v in self._sessions.items()
            if not v.authenticated and v.in_flight_count == 0
        ]
        return min(idle)[1] if idle else None

    def _has_session_capacity(
        self, *, client_id: str, authenticated: bool, evict: bool = False
    ) -> bool:
        if client_id in self._sessions:
            return True
        prov_cap = max(1, self._max_sessions - self._reserved_auth_sessions)
        prov_count = sum(not e.authenticated for e in self._sessions.values())
        if len(self._sessions) < self._max_sessions and (authenticated or prov_count < prov_cap):
            return True
        victim = self._oldest_idle_provisional_id()
        if victim is None:
            return False
        if evict:
            self._sessions.pop(victim, None)
        return True

    async def _send_noise_error(
        self,
        client_id: str,
        code: str,
        *,
        expected_link: RelayLink | None = None,
        request_id: str | None = None,
    ) -> None:
        if self._link is None:
            return
        frame: dict[str, object] = {
            "type": "noise_error",
            "client_id": client_id[:MAX_CLIENT_ID_CHARS],
            "code": code,
        }
        if request_id is not None:
            frame["request_id"] = request_id[:MAX_WEBHOOK_ID_CHARS]
        with contextlib.suppress(ConnectionError):
            await self._send_json_bounded(frame, expected_link=expected_link)

    def _parse_handshake_inputs(
        self, frame: Mapping[str, object]
    ) -> tuple[bytes, bytes | None, str | None] | None:
        raw_msg1, psk_id = frame.get("msg1_b64"), frame.get("psk_id")
        if not isinstance(raw_msg1, str) or not (
            0 < len(raw_msg1) <= MAX_NOISE_HANDSHAKE_B64_CHARS
        ):
            return None
        try:
            msg1 = base64.b64decode(raw_msg1, validate=True)
        except ValueError, binascii.Error:
            return None
        if not (MIN_NOISE_HANDSHAKE_MSG_BYTES <= len(msg1) <= MAX_NOISE_HANDSHAKE_MSG_BYTES):
            return None
        if psk_id is not None and (
            not isinstance(psk_id, str) or len(psk_id) > MAX_WEBHOOK_ID_CHARS
        ):
            return None
        psk = (
            self._psk_lookup(psk_id)
            if (self._psk_lookup and isinstance(psk_id, str) and psk_id)
            else None
        )
        return msg1, psk, (psk_id if psk is not None and isinstance(psk_id, str) else None)

    async def _handle_noise_handshake(self, frame: Mapping[str, object]) -> None:
        origin_link = self._link
        if origin_link is None:
            return
        raw_cid = frame.get("client_id")
        if not isinstance(raw_cid, str) or not (0 < len(raw_cid) <= MAX_CLIENT_ID_CHARS):
            await self._send_noise_error("", "invalid_client_id", expected_link=origin_link)
            return
        parsed = self._parse_handshake_inputs(frame)
        if parsed is None:
            await self._send_noise_error(raw_cid, "invalid_handshake", expected_link=origin_link)
            return
        msg1, psk, verified_psk_id = parsed
        authenticated = psk is not None
        if not self._has_session_capacity(client_id=raw_cid, authenticated=authenticated):
            await self._send_noise_error(
                raw_cid, "session_capacity_exceeded", expected_link=origin_link
            )
            return
        auth_p = self._principal_authenticator(frame) if self._principal_authenticator else None
        principal = (
            auth_p
            if isinstance(auth_p, str) and 0 < len(auth_p) <= MAX_CLIENT_ID_CHARS
            else (f"psk:{verified_psk_id}" if verified_psk_id is not None else None)
        )
        if not self._allow_pre_crypto_handshake(
            authenticated=authenticated, verified_principal=principal
        ):
            await self._send_noise_error(
                raw_cid, "handshake_rate_limited", expected_link=origin_link
            )
            return
        try:
            responder = _crypto.NoiseNkResponder(static_keypair=self.x25519_keypair, psk=psk)
            _ = responder.read_message_1(msg1)
            msg2, session = responder.write_message_2(b"")
        except ValueError, binascii.Error, SourdoughError:
            await self._send_noise_error(raw_cid, "invalid_handshake", expected_link=origin_link)
            return
        if self._link is not origin_link:
            return
        if not self._has_session_capacity(
            client_id=raw_cid, authenticated=authenticated, evict=True
        ):
            await self._send_noise_error(
                raw_cid, "session_capacity_exceeded", expected_link=origin_link
            )
            return
        now_m = time.monotonic()
        self._sessions[raw_cid] = _TrackedNoiseSession(
            session, now_m, None, authenticated, 0, now_m
        )
        await self._send_json_bounded(
            {
                "type": "noise_handshake_2",
                "client_id": raw_cid,
                "msg2_b64": base64.b64encode(msg2).decode("ascii"),
            },
            expected_link=origin_link,
        )

    async def _await_prev_noise_task(self, prev_task: asyncio.Task[None] | None) -> None:
        if prev_task is None or prev_task.done():
            return
        try:
            await asyncio.shield(prev_task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
        except SourdoughError, RuntimeError, OSError:
            pass

    def _is_active_session(
        self, origin_link: RelayLink, client_id: str, tracked: _TrackedNoiseSession
    ) -> bool:
        return self._link is origin_link and self._sessions.get(client_id) is tracked

    async def _send_noise_response_bounded(
        self,
        origin_link: RelayLink,
        client_id: str,
        req_id: str,
        session: NoiseTransportSession,
        response_plain: bytes,
    ) -> None:
        if len(response_plain) > MAX_NOISE_RESPONSE_BYTES:
            await self._send_noise_error(
                client_id, "response_too_large", expected_link=origin_link, request_id=req_id
            )
            return
        chunks = [
            response_plain[i : i + MAX_NOISE_DATA_CHUNK_BYTES]
            for i in range(0, max(1, len(response_plain)), MAX_NOISE_DATA_CHUNK_BYTES)
        ]
        total = len(chunks)
        for idx, chunk in enumerate(chunks):
            aad = (
                noise_data_aad(client_id, req_id, chunk_index=idx, chunk_total=total)
                if total > 1
                else noise_data_aad(client_id, req_id)
            )
            ct_b64 = base64.b64encode(session.encrypt_frame(chunk, aad=aad)).decode("ascii")
            frame: dict[str, object] = {
                "type": "noise_data",
                "client_id": client_id,
                "request_id": req_id,
                "ciphertext_b64": ct_b64,
            }
            if total > 1:
                frame["chunk_index"], frame["chunk_total"] = idx, total
            await self._send_json_bounded(frame, expected_link=origin_link)

    async def _run_noise_data_task(
        self,
        prev_task: asyncio.Task[None] | None,
        origin_link: RelayLink,
        client_id: str,
        req_id: str,
        tracked: _TrackedNoiseSession,
        raw_ct: str,
    ) -> None:
        try:
            await self._await_prev_noise_task(prev_task)
            if not self._is_active_session(origin_link, client_id, tracked):
                return
            async with self._dispatch_sem:
                if not self._is_active_session(origin_link, client_id, tracked):
                    return
                tracked.last_activity_mono = time.monotonic()
                session = tracked.session
                try:
                    raw_bytes = base64.b64decode(raw_ct, validate=True)
                    plaintext = session.decrypt_frame(
                        raw_bytes, aad=noise_data_aad(client_id, req_id)
                    )
                except ValueError, binascii.Error, SourdoughError:
                    if self._sessions.get(client_id) is tracked:
                        self._sessions.pop(client_id, None)
                    await self._send_noise_error(
                        client_id, "invalid_noise_frame", expected_link=origin_link
                    )
                    return
                try:
                    resp = await self._tunnel_handler(plaintext, session.handshake_hash_hex)
                    if not self._is_active_session(origin_link, client_id, tracked):
                        return
                    if (
                        not tracked.authenticated
                        and self._session_auth_predicate is not None
                        and self._session_auth_predicate(resp)
                    ):
                        tracked.authenticated = True
                    await self._send_noise_response_bounded(
                        origin_link, client_id, req_id, session, resp
                    )
                except asyncio.CancelledError:
                    raise
                except SourdoughError, ConnectionError, OSError, RuntimeError, ValueError:
                    logging.getLogger(__name__).warning(
                        "Relay tunnel handler failed for client '%s'", client_id, exc_info=True
                    )
        finally:
            tracked.in_flight_count = max(0, tracked.in_flight_count - 1)
            tracked.last_activity_mono = time.monotonic()

    async def _handle_noise_data(self, frame: Mapping[str, object]) -> None:
        origin_link = self._link
        raw_cid, raw_req_id = frame.get("client_id"), frame.get("request_id")
        if (
            origin_link is None
            or not isinstance(raw_cid, str)
            or not (0 < len(raw_cid) <= MAX_CLIENT_ID_CHARS)
            or not isinstance(raw_req_id, str)
            or len(raw_req_id) > MAX_WEBHOOK_ID_CHARS
        ):
            return
        tracked = self._sessions.get(raw_cid)
        if tracked is None:
            return
        raw_ct = frame.get("ciphertext_b64")
        if not isinstance(raw_ct, str) or not raw_ct:
            self._sessions.pop(raw_cid, None)
            await self._send_noise_error(raw_cid, "invalid_noise_frame", expected_link=origin_link)
            return
        if len(self._in_flight_tasks) >= self._max_in_flight:
            self._sessions.pop(raw_cid, None)
            await self._send_noise_error(raw_cid, "relay_overloaded", expected_link=origin_link)
            return
        tracked.in_flight_count += 1
        tracked.last_activity_mono = time.monotonic()
        task = asyncio.create_task(
            self._run_noise_data_task(
                tracked.last_task, origin_link, raw_cid, raw_req_id, tracked, raw_ct
            )
        )
        tracked.last_task = task
        self._track_in_flight(task)

    def _parse_bounded_webhook_headers(
        self, raw_headers: object
    ) -> tuple[dict[str, str], int] | None:
        if not isinstance(raw_headers, Mapping):
            return {}, 0
        if len(raw_headers) > MAX_WEBHOOK_HEADERS:
            return None
        safe_headers: dict[str, str] = {}
        total_hdr_bytes = 0
        for raw_k, raw_v in raw_headers.items():
            if not isinstance(raw_k, str) or not isinstance(raw_v, str):
                return None
            if any(ch in raw_k or ch in raw_v for ch in ("\r", "\n", "\x00")):
                return None
            trimmed_k = raw_k.strip()
            if not trimmed_k or trimmed_k.lower().startswith("x-sourdough-"):
                continue
            total_hdr_bytes += len(trimmed_k.encode("utf-8")) + len(raw_v.encode("utf-8"))
            if total_hdr_bytes > MAX_WEBHOOK_HEADERS_BYTES:
                return None
            safe_headers[trimmed_k] = raw_v
        return safe_headers, total_hdr_bytes

    async def _send_wh_err(
        self, req_id: str, status: int, body: bytes, origin_link: RelayLink
    ) -> None:
        await self._send_webhook_response(
            WebhookResponseFrame(req_id, status, {}, body), expected_link=origin_link
        )

    async def _handle_webhook_start(
        self, req_id: str, frame: Mapping[str, object], origin_link: RelayLink
    ) -> None:
        raw_route = frame.get("webhook_route_id")
        if not isinstance(raw_route, str) or not (0 < len(raw_route) <= MAX_WEBHOOK_ID_CHARS):
            await self._send_wh_err(req_id, 400, b"invalid webhook_route_id", origin_link)
            return
        total_pending = len(self._webhook_buffers) + self._in_flight_webhook_count
        if req_id not in self._webhook_buffers and total_pending >= self._max_pending_webhooks:
            await self._send_wh_err(req_id, 429, b"too many pending webhooks", origin_link)
            return
        parsed_headers = self._parse_bounded_webhook_headers(frame.get("headers", {}))
        if parsed_headers is None:
            await self._send_wh_err(req_id, 431, b"webhook headers too large", origin_link)
            return
        safe_headers, hdr_bytes = parsed_headers
        existing = self._webhook_buffers.get(req_id)
        existing_bytes = (existing.total_bytes + existing.header_bytes) if existing else 0
        if (
            self._total_pending_webhook_bytes() - existing_bytes + hdr_bytes
            > self._max_total_webhook_bytes
        ):
            await self._send_wh_err(req_id, 429, b"webhook buffer capacity exceeded", origin_link)
            return
        self._webhook_buffers[req_id] = _WebhookBuffer(
            req_id, raw_route, safe_headers, [], 0, hdr_bytes, time.monotonic()
        )

    async def _handle_webhook_chunk(
        self, req_id: str, buf: _WebhookBuffer, frame: Mapping[str, object], origin_link: RelayLink
    ) -> None:
        raw_chunk, chunk = frame.get("chunk_b64"), None
        if isinstance(raw_chunk, str):
            with contextlib.suppress(ValueError, binascii.Error):
                chunk = base64.b64decode(raw_chunk, validate=True)
        if chunk is None:
            self._webhook_buffers.pop(req_id, None)
            await self._send_wh_err(req_id, 400, b"invalid base64 chunk", origin_link)
            return
        if not chunk:
            return
        if (
            len(buf.chunks) >= MAX_WEBHOOK_CHUNKS
            or len(chunk) > MAX_WEBHOOK_CHUNK_BYTES
            or buf.total_bytes + len(chunk) > MAX_WEBHOOK_BODY_BYTES
            or self._total_pending_webhook_bytes() + len(chunk) > self._max_total_webhook_bytes
        ):
            self._webhook_buffers.pop(req_id, None)
            await self._send_wh_err(req_id, 413, b"payload too large", origin_link)
            return
        buf.chunks.append(chunk)
        buf.total_bytes += len(chunk)
        buf.last_activity_mono = time.monotonic()

    async def _handle_webhook_frame(self, ftype: str, frame: Mapping[str, object]) -> None:
        origin_link, raw_req_id = self._link, frame.get("request_id")
        if (
            origin_link is None
            or not isinstance(raw_req_id, str)
            or not (0 < len(raw_req_id) <= MAX_WEBHOOK_ID_CHARS)
        ):
            return
        if ftype == "webhook_ingress_start":
            await self._handle_webhook_start(raw_req_id, frame, origin_link)
        elif (buf := self._webhook_buffers.get(raw_req_id)) is None:
            return
        elif ftype == "webhook_ingress_chunk":
            await self._handle_webhook_chunk(raw_req_id, buf, frame, origin_link)
        elif ftype == "webhook_ingress_end":
            self._webhook_buffers.pop(raw_req_id, None)
            if self._webhook_handler is None:
                await self._send_wh_err(raw_req_id, 404, b"", origin_link)
                return
            if len(self._in_flight_tasks) >= self._max_in_flight:
                await self._send_wh_err(
                    raw_req_id, 429, b"too many in-flight requests", origin_link
                )
                return
            entry_bytes = buf.total_bytes + buf.header_bytes
            full = WebhookIngressFrame(
                raw_req_id, buf.webhook_route_id, buf.headers, b"".join(buf.chunks)
            )
            self._in_flight_webhook_bytes += entry_bytes
            self._in_flight_webhook_count += 1
            task = asyncio.create_task(self._run_webhook_task(raw_req_id, full, origin_link))

            def _release(_t: asyncio.Task[None], reserved: int = entry_bytes) -> None:
                self._in_flight_webhook_bytes = max(0, self._in_flight_webhook_bytes - reserved)
                self._in_flight_webhook_count = max(0, self._in_flight_webhook_count - 1)

            task.add_done_callback(_release)
            self._track_in_flight(task)

    async def _run_webhook_task(
        self, req_id: str, full_frame: WebhookIngressFrame, origin_link: RelayLink
    ) -> None:
        if self._webhook_handler is None or self._link is not origin_link:
            return
        async with self._dispatch_sem:
            if self._link is not origin_link:
                return
            try:
                resp = await self._webhook_handler(full_frame)
                if self._link is not origin_link:
                    return
                if len(resp.body) > MAX_WEBHOOK_RESPONSE_BYTES:
                    await self._send_wh_err(req_id, 502, b"webhook response too large", origin_link)
                    return
                await self._send_webhook_response(resp, expected_link=origin_link)
            except asyncio.CancelledError:
                raise
            except SourdoughError, ConnectionError, OSError, RuntimeError, ValueError:
                logging.getLogger(__name__).warning(
                    "Relay webhook handler failed for request '%s'", req_id, exc_info=True
                )

    async def _send_webhook_response(
        self, resp: WebhookResponseFrame, *, expected_link: RelayLink | None = None
    ) -> None:
        if self._link is None:
            return
        body_b64 = base64.b64encode(resp.body[:MAX_WEBHOOK_RESPONSE_BYTES]).decode("ascii")
        frame: dict[str, object] = {
            "type": "webhook_response",
            "request_id": resp.request_id,
            "status_code": resp.status_code,
            "headers": dict(resp.headers),
            "body_b64": body_b64,
        }
        with contextlib.suppress(ConnectionError):
            await self._send_json_bounded(frame, expected_link=expected_link)


class _WebsocketsRelayLink:
    """Thin `RelayLink` wrapper translating `WebSocketException` cleanly to `ConnectionError`."""

    def __init__(self, conn: object) -> None:
        self._conn = conn

    async def _call(self, attr: str, *args: object) -> object:
        fn = getattr(self._conn, attr, None)
        if not callable(fn):
            raise ConnectionError(f"Relay connection missing {attr} method.")
        res = fn(*args)
        return await res if (asyncio.isfuture(res) or asyncio.iscoroutine(res)) else res

    async def send_text(self, message: str) -> None:
        from websockets.exceptions import WebSocketException

        try:
            await self._call("send", message)
        except WebSocketException as exc:
            raise ConnectionError(f"Relay WebSocket send closed: {exc}") from exc

    async def recv_text(self) -> str:
        from websockets.exceptions import WebSocketException

        try:
            raw = await self._call("recv")
            return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        except (WebSocketException, UnicodeDecodeError) as exc:
            raise ConnectionError(f"Relay WebSocket recv failed: {exc}") from exc

    async def close(self) -> None:
        from websockets.exceptions import WebSocketException

        with contextlib.suppress(WebSocketException, OSError, ConnectionError):
            await self._call("close")


async def websockets_relay_dialer(relay_url: str, headers: Mapping[str, str]) -> RelayLink:
    """Dial a live outbound WebSocket link to a Blind Relay (`sourdough-relay-v1`)."""
    import websockets
    from websockets.exceptions import WebSocketException

    clean = relay_url.strip()
    ws_url = (
        ("wss://" + clean[8:])
        if clean.startswith("https://")
        else (("ws://" + clean[7:]) if clean.startswith("http://") else clean)
    )
    try:
        conn = await websockets.connect(
            ws_url,
            additional_headers=dict(headers),
            subprotocols=[websockets.Subprotocol("sourdough-relay-v1")],
        )
    except (WebSocketException, ValueError) as exc:
        raise ConnectionError(f"Relay WebSocket dial failed for '{ws_url}': {exc}") from exc
    return _WebsocketsRelayLink(conn)
