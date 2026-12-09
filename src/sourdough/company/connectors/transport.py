"""Pooled SSRF-pinning httpcore transport and per-connector runtime resilience controls."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import ipaddress
import socket
import ssl
import threading
from collections import deque
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from typing import Literal, Protocol, TypedDict, Unpack

import httpcore
import httpx

from sourdough.foundation.contracts.connector import HttpClient, HttpRequestOptions, HttpResponse
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import (
    CircuitBreakerOpenError,
    ExternalTransportError,
    PolicyDeniedError,
    RateLimitedError,
    ValidationFailedError,
)

DnsResolver = Callable[[str, int], Sequence[str]]
CircuitState = Literal["closed", "open", "half_open"]

_BLOCKED_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

_HTTPCORE_EXC_MAP: tuple[tuple[type[Exception], type[httpx.HTTPError]], ...] = (
    (httpcore.ConnectTimeout, httpx.ConnectTimeout),
    (httpcore.ReadTimeout, httpx.ReadTimeout),
    (httpcore.WriteTimeout, httpx.WriteTimeout),
    (httpcore.PoolTimeout, httpx.PoolTimeout),
    (httpcore.TimeoutException, httpx.TimeoutException),
    (httpcore.ConnectError, httpx.ConnectError),
    (httpcore.ReadError, httpx.ReadError),
    (httpcore.WriteError, httpx.WriteError),
    (httpcore.NetworkError, httpx.NetworkError),
    (httpcore.ProxyError, httpx.ProxyError),
    (httpcore.UnsupportedProtocol, httpx.UnsupportedProtocol),
    (httpcore.LocalProtocolError, httpx.LocalProtocolError),
    (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
    (httpcore.ProtocolError, httpx.ProtocolError),
)


def default_dns_resolve(host: str, port: int) -> list[str]:
    """Resolve TCP stream addresses for host:port without duplicates."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for _fam, _typ, _proto, _canon, sockaddr in infos:
        ip = str(sockaddr[0])
        if ip not in ips:
            ips.append(ip)
    return ips


def _is_blocked_addr(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None and _is_blocked_addr(addr.ipv4_mapped):
            return True
        if addr.sixtofour is not None and _is_blocked_addr(addr.sixtofour):
            return True
        if addr.teredo is not None and (
            _is_blocked_addr(addr.teredo[0]) or _is_blocked_addr(addr.teredo[1])
        ):
            return True
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return True
    return any(addr in net for net in _BLOCKED_NETS)


def is_blocked_ip(ip_str: str) -> bool:
    """Return True if ip_str (or mapped IPv4) belongs to private, loopback, or metadata ranges."""
    clean = ip_str.split("%", 1)[0]
    return _is_blocked_addr(ipaddress.ip_address(clean))


def check_host_allowlist(host: str, allowed_hosts: tuple[str, ...]) -> None:
    """Fail closed if allowed_hosts is configured and host does not match any pattern."""
    clean = host.strip().lower()
    if not clean:
        raise ValidationFailedError("Connector URL missing hostname.")
    if allowed_hosts and not any(fnmatch.fnmatchcase(clean, pat.lower()) for pat in allowed_hosts):
        raise PolicyDeniedError(
            f"Host '{clean}' is not in connector allowed_hosts ({list(allowed_hosts)})."
        )


def resolve_and_validate_ips(
    host: str,
    port: int,
    *,
    allowed_hosts: tuple[str, ...],
    allow_private_ips: bool,
    resolver: DnsResolver = default_dns_resolve,
) -> str:
    """Resolve DNS ONCE, verify EVERY resolved IP against SSRF blocklist, return pinned IP."""
    clean_host = host.strip().lower()
    check_host_allowlist(clean_host, allowed_hosts)
    try:
        resolved_ips = list(resolver(clean_host, port))
    except OSError as exc:
        raise ExternalTransportError(
            f"DNS resolution failed for host '{clean_host}': {exc}"
        ) from exc
    if not resolved_ips:
        raise PolicyDeniedError(f"DNS resolution returned no addresses for '{clean_host}'.")
    if not allow_private_ips:
        for ip in resolved_ips:
            if is_blocked_ip(ip):
                raise PolicyDeniedError(
                    f"SSRF blocked resolved non-public IP '{ip}' for host '{clean_host}'."
                )
    return resolved_ips[0]


@contextlib.contextmanager
def _map_httpcore_errors() -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        for src_cls, dst_cls in _HTTPCORE_EXC_MAP:
            if isinstance(exc, src_cls):
                raise dst_cls(str(exc)) from exc
        raise


class _AsyncPoolResponseStream(httpx.AsyncByteStream):
    """Stream adapter returning pooled connections to httpcore on close."""

    def __init__(self, stream: AsyncIterable[bytes]) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        with _map_httpcore_errors():
            async for chunk in self._stream:
                yield chunk

    async def aclose(self) -> None:
        close_fn = getattr(self._stream, "aclose", None)
        if callable(close_fn):
            await close_fn()


class SsrfPinningNetworkBackend(httpcore.AsyncNetworkBackend):
    """httpcore backend resolving DNS once, checking SSRF blocklist, and pinning TCP IP."""

    def __init__(
        self,
        *,
        allowed_hosts: tuple[str, ...] = (),
        allow_private_ips: bool = False,
        resolver: DnsResolver = default_dns_resolve,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._allowed_hosts = allowed_hosts
        self._allow_private_ips = allow_private_ips
        self._resolver = resolver
        self._inner: httpcore.AsyncNetworkBackend = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        pinned_ip = await asyncio.to_thread(
            resolve_and_validate_ips,
            host,
            port,
            allowed_hosts=self._allowed_hosts,
            allow_private_ips=self._allow_private_ips,
            resolver=self._resolver,
        )
        return await self._inner.connect_tcp(
            host=pinned_ip,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del path, timeout, socket_options
        raise PolicyDeniedError("Unix domain sockets are forbidden for external connectors.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class SsrfPooledTransportOptions(TypedDict, total=False):
    """Configuration options for SsrfPooledTransport connection pooling and SSRF pinning."""

    allowed_hosts: tuple[str, ...]
    allow_private_ips: bool
    resolver: DnsResolver
    ssl_context: ssl.SSLContext | None
    max_connections: int
    max_keepalive_connections: int
    keepalive_expiry: float
    network_backend: httpcore.AsyncNetworkBackend | None


class SsrfPooledTransport(httpx.AsyncBaseTransport):
    """Pooled httpx transport preserving DNS pinning, TLS SNI/X.509 verification & Keep-Alive."""

    def __init__(self, **opts: Unpack[SsrfPooledTransportOptions]) -> None:
        allowed_hosts = opts.get("allowed_hosts", ())
        allow_private_ips = opts.get("allow_private_ips", False)
        resolver = opts.get("resolver", default_dns_resolve)
        ssl_context = opts.get("ssl_context")
        max_connections = opts.get("max_connections", 20)
        max_keepalive_connections = opts.get("max_keepalive_connections", 10)
        keepalive_expiry = opts.get("keepalive_expiry", 30.0)
        network_backend = opts.get("network_backend")
        self._backend = network_backend or SsrfPinningNetworkBackend(
            allowed_hosts=allowed_hosts,
            allow_private_ips=allow_private_ips,
            resolver=resolver,
        )
        self._ssl_context = ssl_context or httpcore.default_ssl_context()
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=self._ssl_context,
            network_backend=self._backend,
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            keepalive_expiry=keepalive_expiry,
        )

    @property
    def pool(self) -> httpcore.AsyncConnectionPool:
        return self._pool

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not isinstance(request.stream, httpx.AsyncByteStream):
            raise TypeError("Expected httpx.AsyncByteStream for async request stream.")
        core_req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with _map_httpcore_errors():
            core_resp = await self._pool.handle_async_request(core_req)
        if not isinstance(core_resp.stream, AsyncIterable):
            raise TypeError("Expected AsyncIterable for httpcore async response stream.")
        return httpx.Response(
            status_code=core_resp.status,
            headers=core_resp.headers,
            stream=_AsyncPoolResponseStream(core_resp.stream),
            extensions=core_resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


class SlidingWindowRateLimiter:
    """Per-connector 60s sliding-window rate limiter driven strictly by injected Clock."""

    def __init__(self, *, max_rpm: int, clock: Clock | None = None) -> None:
        self._max_rpm = max(1, max_rpm)
        self._clock: Clock = clock or SystemClock()
        self._window_ns = 60 * 1_000_000_000
        self._lock = threading.Lock()
        self._timestamps: deque[int] = deque()

    def check_and_record(self, connector_name: str) -> None:
        now_ns = self._clock.now_ns()
        cutoff = now_ns - self._window_ns
        with self._lock:
            while self._timestamps and self._timestamps[0] <= cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) >= self._max_rpm:
                raise RateLimitedError(
                    f"Connector '{connector_name}' exceeded rate_limit_rpm "
                    f"({self._max_rpm} requests/min)."
                )
            self._timestamps.append(now_ns)


class ConnectorCircuitBreaker:
    """3-state per-connector circuit breaker (closed -> open -> half_open) using Clock."""

    def __init__(
        self,
        *,
        connector_name: str,
        failure_threshold: int = 5,
        recovery_seconds: int = 30,
        clock: Clock | None = None,
    ) -> None:
        self._name = connector_name
        self._threshold = max(1, failure_threshold)
        self._recovery_ns = max(1, recovery_seconds) * 1_000_000_000
        self._clock: Clock = clock or SystemClock()
        self._lock = threading.Lock()
        self._state: CircuitState = "closed"
        self._consecutive_failures = 0
        self._opened_at_ns = 0
        self._half_open_in_flight = False

    @property
    def state(self) -> CircuitState:
        with self._lock:
            return self._state

    def before_call(self) -> bool:
        """Check circuit admission; returns True if this call is the single half_open probe."""
        now_ns = self._clock.now_ns()
        with self._lock:
            if self._state == "closed":
                return False
            if self._state == "open":
                if (now_ns - self._opened_at_ns) >= self._recovery_ns:
                    self._state = "half_open"
                    self._half_open_in_flight = True
                    return True
                raise CircuitBreakerOpenError(
                    f"Connector '{self._name}' circuit breaker is open; failing fast."
                )
            if self._half_open_in_flight:
                raise CircuitBreakerOpenError(
                    f"Connector '{self._name}' circuit breaker probe already in flight."
                )
            self._half_open_in_flight = True
            return True

    def record_success(self) -> None:
        with self._lock:
            self._state = "closed"
            self._consecutive_failures = 0
            self._half_open_in_flight = False

    def record_failure(self) -> None:
        now_ns = self._clock.now_ns()
        with self._lock:
            if self._state == "half_open":
                self._state = "open"
                self._opened_at_ns = now_ns
                self._half_open_in_flight = False
                return
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._threshold:
                self._state = "open"
                self._opened_at_ns = now_ns

    def release_probe_without_result(self) -> None:
        with self._lock:
            self._half_open_in_flight = False


class ResilienceGuardOptions(TypedDict, total=False):
    """Optional concurrency, rate-limit, circuit-breaker, and clock tuning."""

    max_concurrency: int
    rate_limit_rpm: int
    failure_threshold: int
    recovery_seconds: int
    clock: Clock | None


class ConnectorResilienceGuard:
    """Bundles per-connector concurrency cap, RPM rate limit, and 3-state circuit breaker."""

    def __init__(
        self,
        *,
        connector_name: str,
        **opts: Unpack[ResilienceGuardOptions],
    ) -> None:
        max_concurrency = opts.get("max_concurrency", 8)
        rate_limit_rpm = opts.get("rate_limit_rpm", 120)
        failure_threshold = opts.get("failure_threshold", 5)
        recovery_seconds = opts.get("recovery_seconds", 30)
        clock = opts.get("clock")
        self._name = connector_name
        self._max_concurrency = max(1, max_concurrency)
        self._rate_limiter = SlidingWindowRateLimiter(max_rpm=rate_limit_rpm, clock=clock)
        self._breaker = ConnectorCircuitBreaker(
            connector_name=connector_name,
            failure_threshold=failure_threshold,
            recovery_seconds=recovery_seconds,
            clock=clock,
        )
        self._sem_loop: asyncio.AbstractEventLoop | None = None
        self._semaphore: asyncio.Semaphore | None = None

    @property
    def circuit_breaker(self) -> ConnectorCircuitBreaker:
        return self._breaker

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._sem_loop is not loop:
            self._sem_loop = loop
            self._semaphore = asyncio.Semaphore(self._max_concurrency)
        return self._semaphore

    async def execute(self, call: Callable[[], Awaitable[HttpResponse]]) -> HttpResponse:
        sem = self._get_semaphore()
        async with sem:
            is_probe = self._breaker.before_call()
            try:
                self._rate_limiter.check_and_record(self._name)
            except BaseException:
                if is_probe:
                    self._breaker.release_probe_without_result()
                raise
            try:
                resp = await call()
            except TimeoutError, ExternalTransportError:
                self._breaker.record_failure()
                raise
            except BaseException:
                if is_probe:
                    self._breaker.release_probe_without_result()
                raise
            if resp.status_code >= 500:
                self._breaker.record_failure()
            else:
                self._breaker.record_success()
            return resp


class _StreamableHttpClient(HttpClient, Protocol):
    def stream_sse(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 60.0,
        on_connected: Callable[[], None] | None = None,
    ) -> AsyncIterator[tuple[str | None, str, str]]: ...

    async def aclose(self) -> None: ...


class ResilientHttpClient[TClient: _StreamableHttpClient = _StreamableHttpClient]:
    """HttpClient decorator applying per-connector concurrency, RPM rate limit & breaker."""

    def __init__(self, inner: TClient, guard: ConnectorResilienceGuard) -> None:
        self._inner: TClient = inner
        self._guard = guard

    @property
    def inner(self) -> TClient:
        return self._inner

    @property
    def guard(self) -> ConnectorResilienceGuard:
        return self._guard

    async def request(
        self,
        method: str,
        url: str,
        **opts: Unpack[HttpRequestOptions],
    ) -> HttpResponse:
        return await self._guard.execute(lambda: self._inner.request(method, url, **opts))

    def stream_sse(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 60.0,
        on_connected: Callable[[], None] | None = None,
    ) -> AsyncIterator[tuple[str | None, str, str]]:
        return self._inner.stream_sse(
            url, headers=headers, timeout_seconds=timeout_seconds, on_connected=on_connected
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


__all__ = [
    "CircuitState",
    "ConnectorCircuitBreaker",
    "ConnectorResilienceGuard",
    "DnsResolver",
    "ResilienceGuardOptions",
    "ResilientHttpClient",
    "SlidingWindowRateLimiter",
    "SsrfPinningNetworkBackend",
    "SsrfPooledTransport",
    "SsrfPooledTransportOptions",
    "check_host_allowlist",
    "default_dns_resolve",
    "is_blocked_ip",
    "resolve_and_validate_ips",
]
