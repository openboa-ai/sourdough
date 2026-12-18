"""Shared DNS-pinned SSRF-safe `httpx.AsyncBaseTransport` used by HTTP, MCP, and LLM egress."""

from __future__ import annotations

import ipaddress
import socket
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import httpx

from sourdough.domain.errors import ExternalGatewayError, ForbiddenError, ValidationError

if TYPE_CHECKING:
    from collections.abc import Sequence

_CGNAT_NET: Final[ipaddress.IPv4Network] = ipaddress.IPv4Network("100.64.0.0/10")
_METADATA_V4: Final[ipaddress.IPv4Network] = ipaddress.IPv4Network("169.254.0.0/16")
_METADATA_V6: Final[ipaddress.IPv6Address] = ipaddress.IPv6Address("fd00:ec2::254")


@dataclass(frozen=True, slots=True)
class SsrfPolicy:
    """Host SSRF containment flags (`ENV=production` forces HTTPS and blocks all private IPs)."""

    is_production: bool = True
    allow_dev_loopback: bool = False
    allow_private_hosts: bool = False


def unwrap_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Parse an IP literal and unwrap IPv4-mapped, 6to4, and Teredo IPv6 wrappers."""
    addr = ipaddress.ip_address(raw)
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return addr.ipv4_mapped
        if addr.sixtofour is not None:
            return addr.sixtofour
        if addr.teredo is not None:
            return addr.teredo[1]
    return addr


def is_ip_allowed(raw_ip: str, policy: SsrfPolicy) -> bool:
    """Return True iff `raw_ip` is permitted under `policy` (always blocking metadata/multicast)."""
    raw_addr = ipaddress.ip_address(raw_ip)
    if isinstance(raw_addr, ipaddress.IPv6Address) and (
        raw_addr.teredo is not None or raw_addr.scope_id is not None
    ):
        return False
    addr = unwrap_ip(raw_ip)
    if addr.is_unspecified or addr.is_multicast:
        return False
    if addr.is_loopback:
        return (not policy.is_production) and policy.allow_dev_loopback
    if addr.is_reserved:
        return False
    if isinstance(addr, ipaddress.IPv4Address):
        if addr in _METADATA_V4 or addr in _CGNAT_NET:
            return False
    elif addr == _METADATA_V6 or addr.is_link_local:
        return False
    if addr.is_private:
        return (not policy.is_production) and policy.allow_private_hosts
    return addr.is_global


def resolve_and_pin_ips(hostname: str, *, policy: SsrfPolicy) -> tuple[str, ...]:
    """Resolve `hostname` once on host and fail closed if any resolved IP is disallowed."""
    host = hostname.strip().lower().rstrip(".")
    if not host:
        raise ValidationError("invalid_host", "Target hostname cannot be empty.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not is_ip_allowed(host, policy):
            raise ForbiddenError("ssrf_ip_blocked", f"Target IP {host!r} blocked by SSRF policy.")
        return (host,)
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ExternalGatewayError(
            "dns_resolution_failed", f"DNS lookup failed for {host!r}."
        ) from exc
    resolved_ips = list(dict.fromkeys(str(info[4][0]) for info in infos if info[4]))
    if not resolved_ips:
        raise ExternalGatewayError("dns_empty", f"No IP addresses resolved for {host!r}.")
    for ip_str in resolved_ips:
        if not is_ip_allowed(ip_str, policy):
            raise ForbiddenError(
                "ssrf_ip_blocked",
                f"Resolved IP {ip_str!r} for host {host!r} blocked by SSRF policy.",
            )
    return tuple(resolved_ips)


def resolve_and_pin_host(hostname: str, *, policy: SsrfPolicy) -> str:
    """Resolve `hostname` once on host and return the first SSRF-validated IP."""
    return resolve_and_pin_ips(hostname, policy=policy)[0]


def validate_outbound_url(
    url: str,
    *,
    allowed_hosts: Sequence[str],
    policy: SsrfPolicy,
) -> tuple[str, str, int]:
    """Validate URL scheme, host allowlist, and port; return `(scheme, hostname, port)`."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"https", "http"}:
        raise ForbiddenError("invalid_scheme", f"Scheme {scheme!r} forbidden.")
    if parsed.username or parsed.password:
        raise ForbiddenError("userinfo_forbidden", "URL credentials are forbidden.")
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise ValidationError("invalid_url", f"Missing hostname in URL: {url!r}")
    normalized_allowed = {h.strip().lower().rstrip(".") for h in allowed_hosts if h.strip()}
    if not normalized_allowed or hostname not in normalized_allowed:
        raise ForbiddenError(
            "host_not_allowlisted",
            f"Host {hostname!r} not in connector allowlist.",
        )
    if scheme == "http":
        if policy.is_production:
            raise ForbiddenError("plaintext_http_forbidden", "Plaintext HTTP forbidden in prod.")
        pinned = resolve_and_pin_host(hostname, policy=policy)
        addr = unwrap_ip(pinned)
        if not (addr.is_loopback or addr.is_private):
            raise ForbiddenError(
                "public_plaintext_http_forbidden",
                "Plaintext HTTP is rejected for public hosts.",
            )
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, hostname, port


class PinnedSsrfTransport(httpx.AsyncBaseTransport):
    """`httpx` transport pinning DNS to a validated IP with TLS SNI + `Host` lock."""

    def __init__(
        self,
        *,
        allowed_hosts: Sequence[str],
        policy: SsrfPolicy,
        verify_tls: bool = True,
    ) -> None:
        """Initialize pinned transport wrapping an `httpx.AsyncHTTPTransport`."""
        self._allowed_hosts = tuple(allowed_hosts)
        self._policy = policy
        self._inner = httpx.AsyncHTTPTransport(verify=verify_tls)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Validate URL, resolve & pin IP, lock SNI/Host, and forward without redirects."""
        scheme, hostname, port = validate_outbound_url(
            str(request.url),
            allowed_hosts=self._allowed_hosts,
            policy=self._policy,
        )
        pinned_ip = resolve_and_pin_host(hostname, policy=self._policy)
        default_port = 443 if scheme == "https" else 80
        host_header = f"{hostname}:{port}" if port != default_port else hostname
        pinned_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
        pinned_url = request.url.copy_with(host=pinned_host, port=port)
        headers = request.headers.copy()
        headers["Host"] = host_header
        extensions = dict(request.extensions)
        if scheme == "https":
            extensions["sni_hostname"] = hostname
        pinned_req = httpx.Request(
            method=request.method,
            url=pinned_url,
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        return await self._inner.handle_async_request(pinned_req)

    async def aclose(self) -> None:
        """Close the wrapped HTTP connection pool."""
        await self._inner.aclose()


def build_pinned_async_client(
    *,
    allowed_hosts: Sequence[str],
    policy: SsrfPolicy,
    timeout_seconds: float = 30.0,
    connect_timeout_seconds: float | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    """Create a redirect-disabled SSRF-pinned `httpx.AsyncClient`."""
    transport = PinnedSsrfTransport(allowed_hosts=allowed_hosts, policy=policy)
    base_timeout = (
        min(timeout_seconds, connect_timeout_seconds)
        if connect_timeout_seconds is not None
        else timeout_seconds
    )
    return httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(base_timeout, read=timeout_seconds),
        headers=headers,
    )
