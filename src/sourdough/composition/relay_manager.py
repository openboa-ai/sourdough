"""L6 Relay Lifecycle Manager: per-company and empty-host bootstrap `E2eeRelayTransport`s."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import threading
import urllib.parse
from collections import deque
from typing import TYPE_CHECKING

import httpx

from sourdough.adapters.transport_relay import E2eeRelayTransport, RelayDialer
from sourdough.composition.dispatch import (
    decode_relay_tunnel_body,
    dispatch_tunnel_request,
    execute_bounded_tunnel_asgi,
    tunnel_error_frame,
    validate_relay_tunnel_path,
)
from sourdough.foundation.errors import SourdoughError
from sourdough.foundation.types import sha256_hex
from sourdough.platform.sovereignty import get_company
from sourdough.security.crypto import (
    Ed25519Keypair,
    ed25519_public_from_private,
    generate_ed25519_keypair,
)

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Callable, Coroutine, Mapping

    from starlette.types import ASGIApp

    from sourdough.api.context import MountedCompany
    from sourdough.foundation.clock import Clock
    from sourdough.foundation.config import RuntimeConfig

_LOGGER = logging.getLogger(__name__)
_CURRENT_RELAY_TRANSPORT: contextvars.ContextVar[E2eeRelayTransport | None] = (
    contextvars.ContextVar("sourdough_current_relay_transport", default=None)
)

_REQUIRED_DEVICE_AUTH_HEADERS = frozenset(
    {
        "x-sourdough-key-fingerprint",
        "x-sourdough-timestamp",
        "x-sourdough-nonce",
        "x-sourdough-signature",
    }
)
_BOOTSTRAP_ALLOWED_ENDPOINTS = frozenset(
    {
        ("GET", "/healthz"),
        ("POST", "/api/v1/companies"),
        ("POST", "/api/v1/companies/import"),
    }
)


def write_key_file_0600(path: pathlib.Path, content: str) -> None:
    """Atomically write an Ed25519 private key file with strict `0600` permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}.{threading.get_ident()}")
    raw = content.encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        try:
            fh = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
        path.chmod(0o600)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load_or_create_ed25519_key(key_path: pathlib.Path) -> Ed25519Keypair:
    """Load or create an Ed25519 keypair stored at `key_path` (mode `0600`)."""
    if key_path.is_file():
        priv = key_path.read_text(encoding="utf-8").strip()
        return Ed25519Keypair(
            private_key_b64u=priv, public_key_b64u=ed25519_public_from_private(priv)
        )
    kp = generate_ed25519_keypair()
    write_key_file_0600(key_path, f"{kp.private_key_b64u}\n")
    return kp


def _has_required_auth_headers(req: Mapping[str, object]) -> bool:
    raw_hdrs = req.get("headers")
    if not isinstance(raw_hdrs, dict):
        return False
    present = {
        k.lower()
        for k, v in raw_hdrs.items()
        if isinstance(k, str) and isinstance(v, str) and v.strip()
    }
    return _REQUIRED_DEVICE_AUTH_HEADERS.issubset(present)


def _is_2xx_response(resp: Mapping[str, object]) -> bool:
    status = resp.get("status_code")
    return isinstance(status, int) and not isinstance(status, bool) and 200 <= status < 300


def is_device_authenticated_company_exchange(
    company_id: str,
    request_bytes: bytes,
    response_bytes: bytes,
) -> bool:
    """Return True only when a signed company-scoped API call succeeded (`2xx`)."""
    try:
        req = json.loads(request_bytes.decode("utf-8"))
        resp = json.loads(response_bytes.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return False
    if not isinstance(req, dict) or not isinstance(resp, dict) or not _is_2xx_response(resp):
        return False
    bound_path = validate_relay_tunnel_path(company_id, str(req.get("path") or ""))
    if bound_path is None:
        return False
    decoded_path = urllib.parse.unquote(urllib.parse.urlsplit(bound_path).path)
    parts = [seg for seg in decoded_path.split("/") if seg]
    if (
        parts[:4] != ["api", "v1", "companies", company_id]
        or (len(parts) == 5 and parts[4] in {"pair", "recover"})
        or (len(parts) == 7 and parts[4] == "connectors" and parts[6] == "webhook")
    ):
        return False
    return _has_required_auth_headers(req)


def validate_bootstrap_tunnel_endpoint(method: str, raw_path: str) -> str | None:
    """Restrict empty-host bootstrap relay strictly to health & host company provisioning."""
    if not raw_path.startswith("/") or raw_path.startswith("//"):
        return None
    if any(ch in raw_path for ch in ("\x00", "\r", "\n")):
        return None
    parsed = urllib.parse.urlsplit(raw_path)
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
        return None
    low = parsed.path.lower()
    if any(tok in low for tok in ("\\", "%2f", "%5c", "%2e", "%00", "%0a", "%0d")):
        return None
    if "//" in parsed.path or any(seg in {".", ".."} for seg in parsed.path.split("/")):
        return None
    decoded = urllib.parse.unquote(parsed.path)
    if (method.upper(), decoded) not in _BOOTSTRAP_ALLOWED_ENDPOINTS:
        return None
    return decoded


def is_authenticated_bootstrap_exchange(request_bytes: bytes, response_bytes: bytes) -> bool:
    """Return True only when a signed host-operator bootstrap mutation succeeded (`2xx`)."""
    try:
        req = json.loads(request_bytes.decode("utf-8"))
        resp = json.loads(response_bytes.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return False
    if not isinstance(req, dict) or not isinstance(resp, dict) or not _is_2xx_response(resp):
        return False
    method = str(req.get("method") or "GET").upper()
    bound = validate_bootstrap_tunnel_endpoint(method, str(req.get("path") or ""))
    if bound not in {"/api/v1/companies", "/api/v1/companies/import"}:
        return False
    return _has_required_auth_headers(req)


async def dispatch_bootstrap_tunnel_request(
    *,
    asgi_app: ASGIApp | None,
    max_response_bytes: int,
    has_mounted_companies: Callable[[], bool],
    request_bytes: bytes,
    handshake_hash: str,
) -> bytes:
    """Dispatch an empty-host bootstrap Noise_NK frame strictly to provisioning routes."""
    if asgi_app is None:
        return tunnel_error_frame(
            status_code=503,
            code="asgi_app_not_bound",
            message="ASGI application is not bound for bootstrap tunnel.",
        )
    try:
        env = json.loads(request_bytes.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return tunnel_error_frame(
            status_code=400, code="invalid_tunnel_json", message="Invalid bootstrap tunnel JSON."
        )
    if not isinstance(env, dict):
        return tunnel_error_frame(
            status_code=400,
            code="invalid_tunnel_envelope",
            message="Bootstrap tunnel envelope must be a JSON object.",
        )
    method = str(env.get("method") or "GET").upper()
    raw_path = str(env.get("path") or "/healthz")
    bound_path = validate_bootstrap_tunnel_endpoint(method, raw_path)
    if bound_path is None:
        return tunnel_error_frame(
            status_code=403,
            code="relay_bootstrap_scope_violation",
            message=f"Bootstrap relay cannot route {method} {raw_path!r}.",
        )
    if bound_path != "/healthz" and has_mounted_companies():
        return tunnel_error_frame(
            status_code=409,
            code="host_already_provisioned",
            message="Bootstrap relay is inactive once a company is mounted on this host.",
        )
    raw_hdrs = env.get("headers")
    hdrs: dict[str, str] = (
        {
            str(k): str(v)
            for k, v in raw_hdrs.items()
            if str(k).lower() not in {"host", "x-forwarded-for", "x-forwarded-proto"}
        }
        if isinstance(raw_hdrs, dict)
        else {}
    )
    hdrs["X-Sourdough-Tunnel-Handshake"] = handshake_hash
    body, err_frame = decode_relay_tunnel_body(env)
    if err_frame is not None or body is None:
        return err_frame or tunnel_error_frame(
            status_code=400, code="invalid_tunnel_body", message="Invalid bootstrap tunnel body."
        )
    return await execute_bounded_tunnel_asgi(
        asgi_app=asgi_app,
        max_response_bytes=max_response_bytes,
        method=method,
        bound_path=bound_path,
        headers=hdrs,
        body=body,
    )


class RelayLifecycleManager:
    """Serialized, generation-fenced manager for company and empty-host bootstrap relays."""

    def __init__(
        self,
        *,
        data_dir: pathlib.Path,
        config: RuntimeConfig,
        clock: Clock,
        dialer: RelayDialer,
        mounted: Mapping[str, MountedCompany],
        asgi_app_getter: Callable[[], ASGIApp | None],
        stop_event: asyncio.Event,
    ) -> None:
        """Initialize relay manager bound to a `SourdoughNode`'s mounted company registry."""
        self._data_dir = data_dir
        self._config = config
        self._clock = clock
        self._dialer = dialer
        self._mounted = mounted
        self._asgi_app_getter = asgi_app_getter
        self._stop_event = stop_event
        self._relay_urls: dict[str, str | None] = {}
        self._relay_transports: dict[str, E2eeRelayTransport] = {}
        self._relay_locks: dict[str, asyncio.Lock] = {}
        self._relay_gen: dict[str, int] = {}
        self._relay_attaching: set[str] = set()
        self._bootstrap_lock = asyncio.Lock()
        self._bootstrap_transport: E2eeRelayTransport | None = None
        self._bootstrap_attaching = False
        self._bootstrap_detaching = False
        self._attach_tasks: set[asyncio.Task[None]] = set()
        self._teardown_tasks: set[asyncio.Task[None]] = set()
        self._retiring_transports: set[E2eeRelayTransport] = set()

    @property
    def active_company_transports(self) -> Mapping[str, E2eeRelayTransport]:
        """Return currently attached company relay transports (read-only view)."""
        return self._relay_transports

    @property
    def bootstrap_transport(self) -> E2eeRelayTransport | None:
        """Return active empty-host bootstrap relay transport, if attached."""
        return self._bootstrap_transport

    def _track_attach_task(self, coro: Coroutine[object, object, None]) -> None:
        task: asyncio.Task[None] = asyncio.create_task(coro)
        self._attach_tasks.add(task)
        task.add_done_callback(self._attach_tasks.discard)

    def _track_teardown_task(self, coro: Coroutine[object, object, None]) -> None:
        task: asyncio.Task[None] = asyncio.create_task(coro)
        self._teardown_tasks.add(task)
        task.add_done_callback(self._teardown_tasks.discard)

    async def _stop_retiring_transport(
        self, transport: E2eeRelayTransport, drain_seconds: float
    ) -> None:
        try:
            await transport.stop(drain_seconds=drain_seconds)
        except (SourdoughError, httpx.HTTPError, OSError, RuntimeError) as exc:
            _LOGGER.warning("Relay transport teardown failed: %s", exc)
        finally:
            self._retiring_transports.discard(transport)

    def _schedule_transport_stop(
        self, transport: E2eeRelayTransport, *, drain_seconds: float
    ) -> None:
        self._retiring_transports.add(transport)
        with contextlib.suppress(RuntimeError):
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._stop_retiring_transport(transport, drain_seconds))
            self._teardown_tasks.add(task)
            task.add_done_callback(self._teardown_tasks.discard)

    def _build_company_transport(
        self, company_id: str, mounted: MountedCompany, relay_url: str
    ) -> E2eeRelayTransport:
        promoted_frames: deque[tuple[int, str]] = deque(maxlen=64)
        transport_holder: list[E2eeRelayTransport] = []

        async def _tunnel_handler(request_bytes: bytes, handshake_hash: str) -> bytes:
            current = transport_holder[0] if transport_holder else None
            token = _CURRENT_RELAY_TRANSPORT.set(current)
            try:
                resp = await dispatch_tunnel_request(
                    asgi_app=self._asgi_app_getter(),
                    max_response_bytes=self._config.max_response_bytes,
                    company_id=company_id,
                    request_bytes=request_bytes,
                    handshake_hash=handshake_hash,
                )
            finally:
                _CURRENT_RELAY_TRANSPORT.reset(token)
            if is_device_authenticated_company_exchange(company_id, request_bytes, resp):
                promoted_frames.append((id(resp), sha256_hex(resp)))
            return resp

        def _session_auth_predicate(resp: bytes) -> bool:
            marker = (id(resp), sha256_hex(resp))
            if marker not in promoted_frames:
                return False
            promoted_frames.remove(marker)
            return True

        transport = E2eeRelayTransport(
            relay_url=relay_url,
            node_keypair=Ed25519Keypair(
                private_key_b64u=mounted.node_private_key_ed25519,
                public_key_b64u=mounted.node_public_key_ed25519,
            ),
            clock=self._clock,
            dialer=self._dialer,
            tunnel_handler=_tunnel_handler,
            session_auth_predicate=_session_auth_predicate,
        )
        transport_holder.append(transport)
        return transport

    def _build_bootstrap_transport(self, relay_url: str) -> E2eeRelayTransport:
        bootstrap_kp = load_or_create_ed25519_key(self._data_dir / "host_bootstrap.key")
        promoted_frames: deque[tuple[int, str]] = deque(maxlen=64)

        async def _tunnel_handler(request_bytes: bytes, handshake_hash: str) -> bytes:
            resp = await dispatch_bootstrap_tunnel_request(
                asgi_app=self._asgi_app_getter(),
                max_response_bytes=self._config.max_response_bytes,
                has_mounted_companies=lambda: bool(self._mounted),
                request_bytes=request_bytes,
                handshake_hash=handshake_hash,
            )
            if is_authenticated_bootstrap_exchange(request_bytes, resp):
                promoted_frames.append((id(resp), sha256_hex(resp)))
            return resp

        def _session_auth_predicate(resp: bytes) -> bool:
            marker = (id(resp), sha256_hex(resp))
            if marker not in promoted_frames:
                return False
            promoted_frames.remove(marker)
            return True

        return E2eeRelayTransport(
            relay_url=relay_url,
            node_keypair=bootstrap_kp,
            clock=self._clock,
            dialer=self._dialer,
            tunnel_handler=_tunnel_handler,
            session_auth_predicate=_session_auth_predicate,
        )

    async def _apply_company_relay_under_lock(
        self, *, company_id: str, relay_url: str | None, expected_gen: int
    ) -> None:
        if self._relay_gen.get(company_id, 0) != expected_gen or self._stop_event.is_set():
            return
        mounted = self._mounted.get(company_id)
        existing = self._relay_transports.pop(company_id, None)
        deferred_source_stop: E2eeRelayTransport | None = None
        if existing is not None:
            self._retiring_transports.add(existing)
            if _CURRENT_RELAY_TRANSPORT.get() is existing:
                deferred_source_stop = existing
            else:
                await self._stop_retiring_transport(existing, drain_seconds=2.0)
        try:
            if mounted is not None:
                mounted.supervisor.set_transport(None)
            if self._relay_gen.get(company_id, 0) != expected_gen or self._stop_event.is_set():
                return
            if relay_url is None:
                self._relay_urls.pop(company_id, None)
                return
            self._relay_urls[company_id] = relay_url
            if mounted is None:
                return
            await self._start_and_install_company_relay(
                company_id=company_id,
                mounted=mounted,
                relay_url=relay_url,
                expected_gen=expected_gen,
            )
        finally:
            if deferred_source_stop is not None:
                self._schedule_transport_stop(deferred_source_stop, drain_seconds=2.0)

    async def _start_and_install_company_relay(
        self,
        *,
        company_id: str,
        mounted: MountedCompany,
        relay_url: str,
        expected_gen: int,
    ) -> None:
        transport = self._build_company_transport(company_id, mounted, relay_url)
        await transport.start()
        if (
            self._relay_gen.get(company_id, 0) != expected_gen
            or self._stop_event.is_set()
            or self._mounted.get(company_id) is not mounted
            or self._relay_urls.get(company_id) != relay_url
        ):
            self._retiring_transports.add(transport)
            await self._stop_retiring_transport(transport, drain_seconds=1.0)
            return
        self._relay_transports[company_id] = transport
        mounted.supervisor.set_transport(transport)

    async def configure_company_relay(self, company_id: str, relay_url: str | None) -> None:
        """Serialize & generation-fence live outbound `E2eeRelayTransport` attach/detach."""
        gen = self._relay_gen.get(company_id, 0) + 1
        self._relay_gen[company_id] = gen
        lock = self._relay_locks.setdefault(company_id, asyncio.Lock())
        async with lock:
            await self._apply_company_relay_under_lock(
                company_id=company_id,
                relay_url=relay_url,
                expected_gen=gen,
            )

    def detach_company_for_purge(self, company_id: str) -> None:
        """Fence pending attaches and schedule async teardown for a deleted company."""
        self._relay_gen[company_id] = self._relay_gen.get(company_id, 0) + 1
        self._relay_urls.pop(company_id, None)
        self._relay_attaching.discard(company_id)
        active = self._relay_transports.pop(company_id, None)
        if active is not None:
            self._schedule_transport_stop(active, drain_seconds=1.0)

    async def _attach_reconciled_company_relay(self, company_id: str, expected_gen: int) -> None:
        try:
            lock = self._relay_locks.setdefault(company_id, asyncio.Lock())
            async with lock:
                if (
                    self._relay_gen.get(company_id, 0) != expected_gen
                    or company_id in self._relay_transports
                ):
                    return
                mounted = self._mounted.get(company_id)
                if mounted is None:
                    return
                with mounted.db.read_conn() as ro:
                    relay_url = get_company(ro).relay_url
                if not relay_url:
                    return
                await self._apply_company_relay_under_lock(
                    company_id=company_id,
                    relay_url=relay_url,
                    expected_gen=expected_gen,
                )
        except (SourdoughError, httpx.HTTPError, OSError, RuntimeError) as exc:
            _LOGGER.warning("Initial relay attach failed for %s: %s", company_id, exc)
        finally:
            self._relay_attaching.discard(company_id)

    async def _attach_bootstrap_relay(self, relay_url: str) -> None:
        try:
            async with self._bootstrap_lock:
                if (
                    self._stop_event.is_set()
                    or self._mounted
                    or self._bootstrap_transport is not None
                ):
                    return
                transport = self._build_bootstrap_transport(relay_url)
                await transport.start()
                if self._stop_event.is_set() or self._mounted:
                    self._retiring_transports.add(transport)
                    await self._stop_retiring_transport(transport, drain_seconds=1.0)
                    return
                self._bootstrap_transport = transport
        except (SourdoughError, httpx.HTTPError, OSError, RuntimeError) as exc:
            _LOGGER.warning("Bootstrap relay attach failed for %s: %s", relay_url, exc)
        finally:
            self._bootstrap_attaching = False

    async def _detach_bootstrap_relay(self) -> None:
        try:
            async with self._bootstrap_lock:
                existing = self._bootstrap_transport
                self._bootstrap_transport = None
                if existing is not None:
                    self._retiring_transports.add(existing)
                    await self._stop_retiring_transport(existing, drain_seconds=2.0)
        finally:
            self._bootstrap_detaching = False

    def reconcile(self) -> None:
        """Reconcile empty-host bootstrap relay and per-company outbound relay transports."""
        if not self._mounted:
            bootstrap_url = self._config.host_bootstrap_relay_url
            if (
                bootstrap_url
                and self._bootstrap_transport is None
                and not self._bootstrap_attaching
                and not self._stop_event.is_set()
            ):
                self._bootstrap_attaching = True
                self._track_attach_task(self._attach_bootstrap_relay(bootstrap_url))
            return

        if self._bootstrap_transport is not None and not self._bootstrap_detaching:
            self._bootstrap_detaching = True
            self._track_teardown_task(self._detach_bootstrap_relay())

        for cid, mounted in list(self._mounted.items()):
            if cid in self._relay_transports or cid in self._relay_attaching:
                continue
            expected_gen = self._relay_gen.get(cid, 0)
            with mounted.db.read_conn() as ro:
                relay_url = get_company(ro).relay_url
            if relay_url:
                self._relay_attaching.add(cid)
                self._track_attach_task(self._attach_reconciled_company_relay(cid, expected_gen))

    async def shutdown(self, *, drain_seconds: float) -> None:
        """Stop bootstrap & company relay transports and let pending teardowns finish cleanly."""
        self._stop_event.set()
        step_timeout = min(drain_seconds, 2.0)
        for pending in list(self._attach_tasks):
            pending.cancel()
        if self._attach_tasks:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(
                    asyncio.gather(*list(self._attach_tasks), return_exceptions=True),
                    timeout=step_timeout,
                )
            self._attach_tasks.clear()
        if self._bootstrap_transport is not None:
            existing_boot = self._bootstrap_transport
            self._bootstrap_transport = None
            await existing_boot.stop(drain_seconds=step_timeout)
        for transport in list(self._relay_transports.values()):
            await transport.stop(drain_seconds=step_timeout)
        self._relay_transports.clear()
        self._relay_urls.clear()
        if self._teardown_tasks:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(
                    asyncio.gather(*list(self._teardown_tasks), return_exceptions=True),
                    timeout=step_timeout,
                )
        for retiring in list(self._retiring_transports):
            await self._stop_retiring_transport(retiring, drain_seconds=step_timeout)
        self._teardown_tasks.clear()
        self._retiring_transports.clear()
