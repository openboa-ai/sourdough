"""SSRF-pinned HTTP/HTTPS `WebEgressProxy` for isolated agent computers with `0ms` kill."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import re
import secrets
import threading
import urllib.parse
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final

from sourdough.domain.errors import ExternalGatewayError, ForbiddenError, ValidationError
from sourdough.domain.policy import is_web_domain_allowed
from sourdough.platform.egress.ssrf import SsrfPolicy, resolve_and_pin_ips, unwrap_ip
from sourdough.platform.egress.tls_sni import MAX_TLS_CLIENT_HELLO_BYTES, inspect_tls_client_hello

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

_MAX_HEADER_BYTES: Final[int] = 16 * 1024
_HEADER_READ_TIMEOUT_SECONDS: Final[float] = 10.0
_CONNECT_TIMEOUT_SECONDS: Final[float] = 15.0
_DEFAULT_IDLE_TIMEOUT_SECONDS: Final[float] = 120.0
_DEFAULT_MAX_TUNNELS_PER_RUN: Final[int] = 64
_MAX_DIAL_IPS: Final[int] = 8
_PROXY_USERNAME: Final[str] = "sd"
_HEADER_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")
_HOP_BY_HOP_HEADERS: Final[frozenset[str]] = frozenset(
    {
        "host",
        "proxy-authorization",
        "proxy-authenticate",
        "proxy-connection",
        "connection",
        "keep-alive",
        "te",
        "trailers",
        "upgrade",
    }
)


@dataclass(frozen=True, slots=True)
class RegisteredWebProxyGrant:
    """Ephemeral per-`Run` web proxy grant enforcing domain allowlist and `0ms` revocation."""

    token: str
    run_id: str
    agent_id: str
    allowed_domains: tuple[str, ...]


@dataclass(eq=False, slots=True)
class _LiveConn:
    task: asyncio.Task[object] | None
    client_tr: asyncio.WriteTransport
    up_tr: asyncio.WriteTransport | None = None


@dataclass(frozen=True, slots=True)
class _ParsedReq:
    method: str
    target: str
    version: str
    proxy_auth: str | None
    fwd_headers: tuple[str, ...]
    remainder: bytes


def _bracket_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _parse_proxy_basic_token(raw_header: str | None) -> str | None:
    if not raw_header:
        return None
    parts = raw_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
    except ValueError, UnicodeDecodeError:
        return None
    user, sep, token = decoded.partition(":")
    return token if sep and user == _PROXY_USERNAME and token else None


def _parse_port(raw_port: str) -> int | None:
    if not (raw_port and raw_port.isascii() and raw_port.isdigit()):
        return None
    port = int(raw_port)
    return port if 1 <= port <= 65535 else None


def _parse_connect_authority(target: str) -> tuple[str, int] | None:
    if not target or any(
        ch in target or ch.isspace() for ch in target if ch in "/@%" or ch.isspace()
    ):
        return None
    if target.startswith("["):
        end = target.find("]")
        if end < 0 or end + 2 > len(target) or target[end + 1] != ":":
            return None
        try:
            addr = ipaddress.IPv6Address(target[1:end])
        except ValueError:
            return None
        if addr.scope_id is not None:
            return None
        host, raw_port = str(addr), target[end + 2 :]
    else:
        if target.count(":") != 1:
            return None
        raw_host, raw_port = target.rsplit(":", 1)
        if ".." in raw_host or raw_host.startswith("."):
            return None
        host = raw_host.lower().removesuffix(".")
    port = _parse_port(raw_port)
    return (host, port) if host and port is not None else None


def _parse_forward_http_target(target: str) -> tuple[str, int, str] | None:
    try:
        parsed = urllib.parse.urlsplit(target)
        port = 80 if parsed.port is None else parsed.port
    except ValueError:
        return None
    raw_host = parsed.hostname
    if (
        parsed.scheme.lower() != "http"
        or not raw_host
        or any(tok in raw_host for tok in ("%", ".."))
        or raw_host.startswith(".")
        or parsed.username is not None
        or parsed.password is not None
        or not (1 <= port <= 65535)
    ):
        return None
    host = raw_host.lower().removesuffix(".")
    if not host:
        return None
    return host, port, (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")


def _extract_headers(lines: Sequence[str]) -> tuple[str | None, tuple[str, ...]] | None:
    proxy_auth: str | None = None
    raw_pairs: list[tuple[str, str]] = []
    extra_hop: set[str] = set()
    for hline in lines:
        if ":" not in hline or any(ch in hline for ch in ("\r", "\n", "\x00")):
            return None
        hname, hval = hline.split(":", 1)
        if not _HEADER_TOKEN_RE.fullmatch(hname):
            return None
        low = hname.lower()
        if low == "proxy-authorization":
            proxy_auth = hval.strip()
        elif low == "connection":
            extra_hop.update(tok.strip().lower() for tok in hval.split(",") if tok.strip())
        else:
            raw_pairs.append((low, hline))
    fwd = tuple(
        hl for low, hl in raw_pairs if low not in _HOP_BY_HOP_HEADERS and low not in extra_hop
    )
    return proxy_auth, fwd


def _parse_request_head(raw: bytes) -> _ParsedReq | None:
    if b"\r\n\r\n" not in raw:
        return None
    head_bytes, remainder = raw.split(b"\r\n\r\n", 1)
    lines = head_bytes.decode("latin-1").split("\r\n")
    if not lines or any(ch in lines[0] for ch in ("\r", "\n", "\x00")):
        return None
    req_parts = lines[0].split(" ")
    if len(req_parts) != 3 or req_parts[2] not in {"HTTP/1.0", "HTTP/1.1"}:
        return None
    method, target, version = req_parts
    if not (method.isascii() and method.isalpha()):
        return None
    extracted = _extract_headers(lines[1:])
    if extracted is None:
        return None
    return _ParsedReq(method, target, version, extracted[0], extracted[1], remainder)


def _is_port_permitted_for_ips(
    port: int, *, is_connect: bool, pinned_ips: Sequence[str], policy: SsrfPolicy
) -> bool:
    if policy.is_production:
        return port == 443 if is_connect else False
    unwrapped = [unwrap_ip(ip) for ip in pinned_ips]
    if policy.allow_dev_loopback and all(a.is_loopback for a in unwrapped):
        return 1 <= port <= 65535
    if policy.allow_private_hosts and all(a.is_private and not a.is_loopback for a in unwrapped):
        return 1 <= port <= 65535
    return port == 443 if is_connect else port == 80


async def _read_http_head(reader: asyncio.StreamReader) -> bytes | None:
    buf = bytearray()
    async with asyncio.timeout(_HEADER_READ_TIMEOUT_SECONDS):
        while len(buf) < _MAX_HEADER_BYTES:
            chunk = await reader.read(min(4096, _MAX_HEADER_BYTES - len(buf)))
            if not chunk:
                return None
            buf.extend(chunk)
            if b"\r\n\r\n" in buf:
                return bytes(buf)
    return None


def _http_error_bytes(code: int, reason: str, *, extra_header: str = "") -> bytes:
    extra = f"{extra_header}\r\n" if extra_header else ""
    body = f"{code} {reason}\n".encode("ascii")
    return (
        f"HTTP/1.1 {code} {reason}\r\n{extra}Content-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode("ascii") + body


_PROXY_AUTH_REQUIRED_BYTES: Final[bytes] = _http_error_bytes(
    407,
    "Proxy Authentication Required",
    extra_header='Proxy-Authenticate: Basic realm="sourdough-web-proxy"',
)


async def _close_writer_bounded(writer: asyncio.StreamWriter, *, timeout: float = 2.0) -> None:
    """Close stream cleanly within `timeout`, aborting transport if graceful flush stalls."""
    closed = False
    with contextlib.suppress(OSError, RuntimeError):
        writer.close()
    try:
        with contextlib.suppress(OSError, RuntimeError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), timeout=timeout)
            closed = True
    finally:
        if not closed:
            with contextlib.suppress(OSError, RuntimeError):
                writer.transport.abort()


def _parse_host_ip(host: str) -> tuple[str | None, bool]:
    try:
        addr = unwrap_ip(host)
    except ValueError:
        return None, False
    return str(addr), addr.is_unspecified


class WebEgressProxy:
    """Async HTTP/HTTPS `CONNECT` proxy pinning DNS via `ssrf.py` with `0ms` tunnel abort."""

    def __init__(
        self,
        *,
        ssrf_policy: SsrfPolicy,
        max_tunnels_per_run: int = _DEFAULT_MAX_TUNNELS_PER_RUN,
        idle_timeout_seconds: float = _DEFAULT_IDLE_TIMEOUT_SECONDS,
        connect_timeout_seconds: float = _CONNECT_TIMEOUT_SECONDS,
    ) -> None:
        """Initialize proxy with SSRF policy, active grant registry, and tunnel table."""
        self._ssrf_policy = ssrf_policy
        self._max_tunnels_per_run = max(1, max_tunnels_per_run)
        self._idle_timeout = max(0.1, idle_timeout_seconds)
        self._connect_timeout = max(0.05, connect_timeout_seconds)
        self._lock = threading.RLock()
        self._grants_by_token: dict[str, RegisteredWebProxyGrant] = {}
        self._token_by_run: dict[str, str] = {}
        self._slots_by_run: dict[str, set[_LiveConn]] = {}
        self._blocked_ports: frozenset[int] = frozenset()
        self._blocked_ips: frozenset[str] = frozenset()
        self._configured_internal_hosts: tuple[str, ...] = ()
        self._block_all_local_ips = False
        self._server: asyncio.AbstractServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bound_host: str | None = None
        self._bound_port: int | None = None

    @property
    def base_url(self) -> str | None:
        """Return `http://<host>:<port>` while listening, else `None`."""
        if self._bound_host is None or self._bound_port is None:
            return None
        return f"http://{_bracket_host(self._bound_host)}:{self._bound_port}"

    @property
    def bound_port(self) -> int | None:
        """Return bound TCP port while listening, else `None`."""
        return self._bound_port

    def set_blocked_loopback_ports(
        self, ports: Iterable[int], *, internal_hosts: Iterable[str] = ()
    ) -> None:
        """Forbid proxying back to internal listeners (Control Plane, Worker Plane, Proxy)."""
        with self._lock:
            self._configured_internal_hosts = tuple(internal_hosts)
            port_set = {p for p in ports if p > 0}
            if self._bound_port is not None:
                port_set.add(self._bound_port)
            hosts = [
                *self._configured_internal_hosts,
                *((self._bound_host,) if self._bound_host else ()),
            ]
            ips: set[str] = set()
            wildcard_local = False
            for host in hosts:
                ip_str, is_unspec = _parse_host_ip(host)
                wildcard_local = wildcard_local or is_unspec
                if ip_str is not None and not is_unspec:
                    ips.add(ip_str)
            self._blocked_ports = frozenset(port_set)
            self._blocked_ips = frozenset(ips)
            self._block_all_local_ips = wildcard_local

    def _abort_conns(self, conns: Sequence[_LiveConn]) -> None:
        if not conns:
            return

        def _do_abort() -> None:
            for conn in conns:
                if conn.task is not None and not conn.task.done():
                    conn.task.cancel()
                for tr in (conn.client_tr, conn.up_tr):
                    if tr is not None:
                        with contextlib.suppress(OSError, RuntimeError):
                            tr.abort()

        loop = self._loop
        if loop is None or loop.is_closed():
            _do_abort()
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _do_abort()
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_do_abort)

    def register_run(self, grant: RegisteredWebProxyGrant) -> None:
        """Register or replace one active `Run`'s ephemeral web proxy grant."""
        with self._lock:
            old_tok = self._token_by_run.pop(grant.run_id, None)
            if old_tok is not None:
                self._grants_by_token.pop(old_tok, None)
            self._grants_by_token[grant.token] = grant
            self._token_by_run[grant.run_id] = grant.token

    def revoke_run(self, run_id: str) -> None:
        """Revoke one run's proxy token and immediately abort all its live tunnels (`0ms`)."""
        with self._lock:
            tok = self._token_by_run.pop(run_id, None)
            if tok is not None:
                self._grants_by_token.pop(tok, None)
            conns = tuple(self._slots_by_run.pop(run_id, ()))
        self._abort_conns(conns)

    def sync_agent_policy(
        self,
        agent_id: str,
        *,
        active: bool,
        allowed_domains: tuple[str, ...],
    ) -> int:
        """Immediately revoke or narrow all active proxy grants and tunnels for `agent_id`."""
        to_abort: list[_LiveConn] = []
        affected = 0
        with self._lock:
            for grant in [g for g in self._grants_by_token.values() if g.agent_id == agent_id]:
                affected += 1
                to_abort.extend(self._slots_by_run.pop(grant.run_id, ()))
                if not active or not allowed_domains:
                    self._token_by_run.pop(grant.run_id, None)
                    self._grants_by_token.pop(grant.token, None)
                else:
                    self._grants_by_token[grant.token] = replace(
                        grant, allowed_domains=allowed_domains
                    )
        self._abort_conns(to_abort)
        return affected

    def revoke_all(self) -> int:
        """Revoke every active run grant and abort every live tunnel in `0ms` (`Company Pause`)."""
        with self._lock:
            count = len(self._grants_by_token)
            self._grants_by_token.clear()
            self._token_by_run.clear()
            conns = [c for group in self._slots_by_run.values() for c in group]
            self._slots_by_run.clear()
        self._abort_conns(conns)
        return count

    def _authenticate_and_reserve(
        self, raw_token: str | None, client_tr: asyncio.WriteTransport
    ) -> tuple[RegisteredWebProxyGrant | None, _LiveConn | None, bool]:
        if not raw_token:
            return None, None, False
        cur_task = asyncio.current_task()
        with self._lock:
            grant = next(
                (
                    g
                    for tok, g in self._grants_by_token.items()
                    if secrets.compare_digest(tok, raw_token)
                ),
                None,
            )
            if grant is None:
                return None, None, False
            group = self._slots_by_run.setdefault(grant.run_id, set())
            if len(group) >= self._max_tunnels_per_run:
                return grant, None, True
            conn = _LiveConn(task=cur_task, client_tr=client_tr)
            group.add(conn)
            return grant, conn, False

    def _attach_upstream(self, run_id: str, conn: _LiveConn, up_tr: asyncio.WriteTransport) -> bool:
        with self._lock:
            group = self._slots_by_run.get(run_id)
            if run_id not in self._token_by_run or group is None or conn not in group:
                return False
            conn.up_tr = up_tr
            return True

    def _release_slot(self, run_id: str, conn: _LiveConn) -> None:
        with self._lock:
            if (group := self._slots_by_run.get(run_id)) is not None:
                group.discard(conn)
                if not group:
                    self._slots_by_run.pop(run_id, None)

    async def start(self, *, host: str = "127.0.0.1", port: int = 0) -> tuple[str, int]:
        """Bind and start the async TCP proxy listener, returning `(host, bound_port)`."""
        if self._server is not None and self._bound_host and self._bound_port is not None:
            return self._bound_host, self._bound_port
        self._loop = asyncio.get_running_loop()
        server = await asyncio.start_server(self._handle_client, host=host, port=port)
        if not server.sockets:
            server.close()
            await server.wait_closed()
            raise OSError("WebEgressProxy failed to bind TCP socket.")
        self._server = server
        self._bound_host = host
        self._bound_port = int(server.sockets[0].getsockname()[1])
        self.set_blocked_loopback_ports(
            self._blocked_ports, internal_hosts=self._configured_internal_hosts
        )
        return host, self._bound_port

    async def stop(self) -> None:
        """Abort all active tunnels and close the listening socket cleanly."""
        self.revoke_all()
        if self._server is not None:
            self._server.close()
            abort_clients = getattr(self._server, "abort_clients", None)
            if callable(abort_clients):
                abort_clients()
            await self._server.wait_closed()
            self._server = None
        self._bound_host = None
        self._bound_port = None
        self._loop = None

    async def _send_and_close(self, writer: asyncio.StreamWriter, payload: bytes) -> None:
        with contextlib.suppress(OSError, RuntimeError, TimeoutError):
            writer.write(payload)
            await asyncio.wait_for(writer.drain(), timeout=2.0)
        await _close_writer_bounded(writer, timeout=2.0)

    async def _drain_until_idle(
        self, dst: asyncio.StreamWriter, last_activity: list[float], step: float
    ) -> bool:
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(dst.drain())
        try:
            while not task.done():
                rem = self._idle_timeout - (loop.time() - last_activity[0])
                if rem <= 0:
                    return True
                await asyncio.wait({task}, timeout=min(rem, step))
            await task
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, OSError, RuntimeError):
                    await task
        return False

    async def _pipe(
        self, src: asyncio.StreamReader, dst: asyncio.StreamWriter, last_activity: list[float]
    ) -> bool:
        """Pump bytes until EOF or shared idle timeout; return True iff idle timeout expired."""
        loop = asyncio.get_running_loop()
        step = max(0.05, min(1.0, self._idle_timeout / 4.0))
        try:
            while (remaining := self._idle_timeout - (loop.time() - last_activity[0])) > 0:
                try:
                    data = await asyncio.wait_for(src.read(32_768), timeout=min(remaining, step))
                except TimeoutError:
                    continue
                if not data:
                    return False
                last_activity[0] = loop.time()
                dst.write(data)
                if await self._drain_until_idle(dst, last_activity, step):
                    return True
                last_activity[0] = loop.time()
        except OSError, RuntimeError, asyncio.CancelledError:
            return False
        else:
            return True
        finally:
            with contextlib.suppress(OSError, RuntimeError):
                if dst.can_write_eof():
                    dst.write_eof()

    async def _finish_bridge(
        self,
        *,
        c2u: asyncio.Task[bool],
        u2c: asyncio.Task[bool],
        done: set[asyncio.Task[bool]],
        single_response: bool,
    ) -> None:
        if any(not t.cancelled() and t.result() for t in done):
            for t in (c2u, u2c):
                if not t.done():
                    t.cancel()
        elif u2c in done and not c2u.done():
            if single_response:
                c2u.cancel()
            else:
                try:
                    await asyncio.wait_for(asyncio.shield(c2u), timeout=1.0)
                except TimeoutError:
                    c2u.cancel()
        elif c2u in done and not u2c.done():
            await u2c

    async def _bridge(
        self,
        client_r: asyncio.StreamReader,
        client_w: asyncio.StreamWriter,
        up_r: asyncio.StreamReader,
        up_w: asyncio.StreamWriter,
        *,
        single_response: bool = False,
    ) -> None:
        last_activity = [asyncio.get_running_loop().time()]
        c2u = asyncio.create_task(self._pipe(client_r, up_w, last_activity))
        u2c = asyncio.create_task(self._pipe(up_r, client_w, last_activity))
        try:
            done, _ = await asyncio.wait({c2u, u2c}, return_when=asyncio.FIRST_COMPLETED)
            await self._finish_bridge(c2u=c2u, u2c=u2c, done=done, single_response=single_response)
            await asyncio.gather(c2u, u2c, return_exceptions=True)
        finally:
            for t in (c2u, u2c):
                if not t.done():
                    t.cancel()
            await asyncio.gather(c2u, u2c, return_exceptions=True)
            close_timeout = min(2.0, self._idle_timeout)
            for w in (up_w, client_w):
                await _close_writer_bounded(w, timeout=close_timeout)

    def _hits_blocked_internal(self, pinned_ips: Sequence[str], port: int) -> bool:
        with self._lock:
            blocked_ports, blocked_ips, block_local = (
                self._blocked_ports,
                self._blocked_ips,
                self._block_all_local_ips,
            )
        if port not in blocked_ports:
            return False
        return any(
            (addr := unwrap_ip(ip)).is_loopback
            or str(addr) in blocked_ips
            or (block_local and addr.is_private)
            for ip in pinned_ips
        )

    async def _dial_candidates(
        self, pinned_ips: Sequence[str], port: int, deadline: float
    ) -> tuple[tuple[asyncio.StreamReader, asyncio.StreamWriter] | None, tuple[int, str] | None]:
        loop = asyncio.get_running_loop()
        candidates = pinned_ips[:_MAX_DIAL_IPS]
        had_timeout = False
        for idx, ip in enumerate(candidates):
            if (left := deadline - loop.time()) <= 0:
                return None, (504, "Gateway Timeout")
            try:
                per_ip = left / (len(candidates) - idx)
                conn = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=per_ip)
            except TimeoutError:
                had_timeout = True
            except OSError:
                continue
            else:
                return conn, None
        return None, (504, "Gateway Timeout") if had_timeout else (502, "Upstream Connect Failed")

    async def _resolve_and_dial(
        self, *, host: str, port: int, is_connect: bool
    ) -> tuple[tuple[asyncio.StreamReader, asyncio.StreamWriter] | None, tuple[int, str] | None]:
        """Resolve pinned DNS, check port/internal rules, and dial under one setup deadline."""
        deadline = asyncio.get_running_loop().time() + self._connect_timeout
        try:
            async with asyncio.timeout_at(deadline):
                pinned_ips = await asyncio.to_thread(
                    resolve_and_pin_ips, host, policy=self._ssrf_policy
                )
                if not _is_port_permitted_for_ips(
                    port, is_connect=is_connect, pinned_ips=pinned_ips, policy=self._ssrf_policy
                ):
                    return None, (403, "Port Not Allowed")
                if self._hits_blocked_internal(pinned_ips, port):
                    return None, (403, "Internal Port Blocked")
                return await self._dial_candidates(pinned_ips, port, deadline)
        except ForbiddenError, ValidationError:
            return None, (403, "SSRF Blocked")
        except ExternalGatewayError:
            return None, (502, "DNS Resolution Failed")
        except TimeoutError:
            return None, (504, "Gateway Timeout")

    async def _connect_pinned(
        self,
        *,
        host: str,
        port: int,
        is_connect: bool,
        grant: RegisteredWebProxyGrant,
        conn: _LiveConn,
        client_w: asyncio.StreamWriter,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        if not is_web_domain_allowed(host, grant.allowed_domains):
            await self._send_and_close(client_w, _http_error_bytes(403, "Domain Not Allowed"))
            return None
        upstream, err = await self._resolve_and_dial(host=host, port=port, is_connect=is_connect)
        if upstream is None:
            code, reason = err or (502, "Upstream Connect Failed")
            await self._send_and_close(client_w, _http_error_bytes(code, reason))
            return None
        up_r, up_w = upstream
        if not self._attach_upstream(grant.run_id, conn, up_w.transport):
            await _close_writer_bounded(up_w, timeout=min(2.0, self._idle_timeout))
            await self._send_and_close(client_w, _http_error_bytes(407, "Grant Revoked"))
            return None
        return up_r, up_w

    async def _read_verified_client_hello(
        self, reader: asyncio.StreamReader, *, initial: bytes, expected_host: str
    ) -> bytes | None:
        buf = bytearray(initial)
        while True:
            prog = inspect_tls_client_hello(bytes(buf))
            if prog.status == "valid":
                return bytes(buf) if prog.sni == expected_host else None
            if prog.status == "invalid" or len(buf) >= MAX_TLS_CLIENT_HELLO_BYTES:
                return None
            chunk = await reader.read(min(4096, MAX_TLS_CLIENT_HELLO_BYTES - len(buf)))
            if not chunk:
                return None
            buf.extend(chunk)

    async def _handshake_connect(
        self,
        host: str,
        initial: bytes,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        up_w: asyncio.StreamWriter,
    ) -> bool:
        try:
            async with asyncio.timeout(self._connect_timeout):
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                raw_hello = await self._read_verified_client_hello(
                    reader, initial=initial, expected_host=host
                )
                if raw_hello is None:
                    return False
                up_w.write(raw_hello)
                await up_w.drain()
        except OSError, RuntimeError, TimeoutError:
            return False
        return True

    async def _handshake_http(
        self, req: _ParsedReq, host: str, port: int, origin_path: str, up_w: asyncio.StreamWriter
    ) -> bool:
        bhost = _bracket_host(host)
        host_hdr = bhost if port == 80 else f"{bhost}:{port}"
        hdrs = (f"Host: {host_hdr}", *req.fwd_headers, "Connection: close")
        head = f"{req.method} {origin_path} {req.version}\r\n" + "\r\n".join(hdrs) + "\r\n\r\n"
        try:
            async with asyncio.timeout(self._connect_timeout):
                up_w.write(head.encode("latin-1") + req.remainder)
                await up_w.drain()
        except OSError, RuntimeError, TimeoutError:
            return False
        return True

    async def _forward_request(
        self,
        req: _ParsedReq,
        grant: RegisteredWebProxyGrant,
        conn: _LiveConn,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        is_connect = req.method.upper() == "CONNECT"
        if is_connect:
            parsed_conn = _parse_connect_authority(req.target)
            if parsed_conn is None:
                await self._send_and_close(writer, _http_error_bytes(400, "Invalid CONNECT"))
                return
            host, port, origin_path = parsed_conn[0], parsed_conn[1], ""
        else:
            parsed_http = _parse_forward_http_target(req.target)
            if parsed_http is None:
                await self._send_and_close(writer, _http_error_bytes(400, "Invalid Proxy URL"))
                return
            host, port, origin_path = parsed_http
        upstream = await self._connect_pinned(
            host=host, port=port, is_connect=is_connect, grant=grant, conn=conn, client_w=writer
        )
        if upstream is None:
            return
        up_r, up_w = upstream
        bridged = False
        try:
            ok = (
                await self._handshake_connect(host, req.remainder, reader, writer, up_w)
                if is_connect
                else await self._handshake_http(req, host, port, origin_path, up_w)
            )
            if ok:
                bridged = True
                await self._bridge(reader, writer, up_r, up_w, single_response=not is_connect)
        finally:
            if not bridged:
                close_timeout = min(2.0, self._idle_timeout)
                await _close_writer_bounded(up_w, timeout=close_timeout)
                await _close_writer_bounded(writer, timeout=close_timeout)

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        reserved: tuple[str, _LiveConn] | None = None
        try:
            try:
                raw = await _read_http_head(reader)
            except TimeoutError, OSError:
                await self._send_and_close(writer, _http_error_bytes(408, "Request Timeout"))
                return
            req = _parse_request_head(raw) if raw is not None else None
            if req is None:
                await self._send_and_close(writer, _http_error_bytes(400, "Bad Request"))
                return
            grant, conn, limited = self._authenticate_and_reserve(
                _parse_proxy_basic_token(req.proxy_auth), writer.transport
            )
            if grant is None:
                await self._send_and_close(writer, _PROXY_AUTH_REQUIRED_BYTES)
                return
            if limited or conn is None:
                await self._send_and_close(writer, _http_error_bytes(429, "Too Many Tunnels"))
                return
            reserved = (grant.run_id, conn)
            await self._forward_request(req, grant, conn, reader, writer)
        finally:
            if reserved is not None:
                self._release_slot(reserved[0], reserved[1])
            if not writer.is_closing():
                await _close_writer_bounded(writer, timeout=min(2.0, self._idle_timeout))
