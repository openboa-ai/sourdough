"""SSRF DNS-pinned server-side OutboundGateway for HTTP and MCP connectors."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import fnmatch
import ipaddress
import json
import posixpath
import re
import socket
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

import httpx

from sourdough.kernel.errors import ForbiddenError, PolicyDeniedError, ValidationError
from sourdough.kernel.policy import normalize_http_path

if TYPE_CHECKING:
    from sourdough.boundary.secrets import SecretScrubber

type DnsResolver = Callable[[str, int], list[str]]
DispatchOutcome = Literal["succeeded", "failed", "unknown"]

_CGNAT_NET: Final[ipaddress.IPv4Network] = ipaddress.IPv4Network("100.64.0.0/10")
_NAT64_NETS: Final[tuple[ipaddress.IPv6Network, ...]] = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)
_HEADER_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")
_FORBIDDEN_PCT_TOKENS: Final[tuple[str, ...]] = (
    "%2f",
    "%5c",
    "%2e",
    "%25",
    "%3f",
    "%23",
    "%00",
    "%0d",
    "%0a",
)
_WIRE_PATH_SAFE: Final[str] = "/:@!$&'()*+,;=-._~"
_FRAMING_HEADERS: Final[frozenset[str]] = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "te",
        "upgrade",
        "trailer",
        "proxy-connection",
        "keep-alive",
        "expect",
        "accept-encoding",
    }
)
_STRIPPED_CALLER_HEADERS: Final[frozenset[str]] = _FRAMING_HEADERS | frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "x-api-key",
        "x-http-method-override",
        "x-method-override",
        "x-http-method",
        "x-original-url",
        "x-rewrite-url",
        "x-forwarded-host",
        "x-forwarded-prefix",
        "forwarded",
    }
)
_DEFAULT_DNS_TIMEOUT_SECONDS: Final[float] = 5.0
_DEFAULT_HTTP_TIMEOUT_SECONDS: Final[float] = 30.0
_DEFAULT_MAX_RESPONSE_BYTES: Final[int] = 256 * 1024


@dataclass(frozen=True, slots=True)
class PinnedTarget:
    """Validated outbound target pinned to a single resolved IP address."""

    scheme: str
    host: str
    port: int
    pinned_ip: str
    path: str
    query: str

    @property
    def host_header(self) -> str:
        """Return canonical ASCII HTTP `Host` header value (bracketing IPv6 literals)."""
        host_fmt = f"[{self.host}]" if ":" in self.host else self.host
        default_port = 443 if self.scheme == "https" else 80
        return host_fmt if self.port == default_port else f"{host_fmt}:{self.port}"

    @property
    def connect_url(self) -> str:
        """Return pinned-IP connection URL with wire-safe percent-encoded path."""
        ip_host = f"[{self.pinned_ip}]" if ":" in self.pinned_ip else self.pinned_ip
        safe_path = urllib.parse.quote(self.path, safe=_WIRE_PATH_SAFE)
        suffix = f"?{self.query}" if self.query else ""
        return f"{self.scheme}://{ip_host}:{self.port}{safe_path}{suffix}"


@dataclass(frozen=True, slots=True)
class OutboundResponse:
    """Scrubbed, size-bounded result of one mediated outbound connector call."""

    outcome: DispatchOutcome
    status_code: int | None
    body_text: str
    truncated: bool = False
    error_code: str | None = None


def _has_ascii_ctl(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _canonical_ascii_host(raw_host: str) -> str:
    clean = raw_host.strip().lower().rstrip(".")
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    if not clean or _has_ascii_ctl(clean) or any(ch.isspace() for ch in clean):
        raise ValidationError("invalid_url", f"Invalid hostname: {raw_host!r}")
    if _is_ip_literal(clean):
        return clean
    try:
        ascii_host = clean.encode("idna").decode("ascii").rstrip(".")
    except UnicodeError as exc:
        raise ValidationError("invalid_url", f"Invalid IDN hostname: {raw_host!r}") from exc
    if not ascii_host or ".." in ascii_host or any(len(lbl) > 63 for lbl in ascii_host.split(".")):
        raise ValidationError("invalid_url", f"Malformed hostname: {raw_host!r}")
    return ascii_host


def is_globally_routable_ip(ip_str: str) -> bool:
    """Return True strictly for public globally-routable IPv4/IPv6 addresses (zero zone IDs)."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.scope_id is not None or addr.is_site_local:
            return False
        if addr.ipv4_mapped is not None:
            return is_globally_routable_ip(str(addr.ipv4_mapped))
        if addr.sixtofour is not None or addr.teredo is not None:
            return False
        if any(addr in net for net in _NAT64_NETS):
            return False
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return False
    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _normalize_pinned_ip(ip_str: str) -> str:
    addr = ipaddress.ip_address(ip_str)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def _default_dns_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        raw = str(info[4][0])
        if raw not in ips:
            ips.append(raw)
    return ips


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _reject_encoded_path_smuggling(raw_path: str) -> None:
    if _has_ascii_ctl(raw_path) or "#" in raw_path:
        raise ValidationError("invalid_http_path", "HTTP path contains forbidden CTL or '#'.")
    low = raw_path.lower()
    if any(tok in low for tok in _FORBIDDEN_PCT_TOKENS):
        raise ValidationError("invalid_http_path", "Encoded path separator/delimiter rejected.")


def _normalize_allow_glob(pattern: str) -> str:
    pat = pattern.strip()
    if not pat.startswith("/") or _has_ascii_ctl(pat) or "\\" in pat or "/../" in f"{pat}/":
        raise ValidationError("invalid_http_path", f"Invalid allowlisted path glob: {pattern!r}")
    collapsed = posixpath.normpath(pat)
    while collapsed.startswith("//"):
        collapsed = collapsed[1:]
    base = "/" if collapsed in {"", "/"} else collapsed.rstrip("/")
    return f"{base}/" if (pat.endswith("/") and base != "/") else base


def _parse_base_url_parts(base_url: str) -> tuple[str, str, int, str]:
    if _has_ascii_ctl(base_url):
        raise ValidationError("invalid_url", "Connector base_url contains control characters.")
    parsed = urllib.parse.urlsplit(base_url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in {"https", "http"}:
        raise ForbiddenError("ssrf_scheme_denied", f"Outbound scheme '{scheme}' is forbidden.")
    if parsed.username is not None or parsed.password is not None:
        raise ForbiddenError("ssrf_userinfo_denied", "URL userinfo credentials are forbidden.")
    if parsed.query or parsed.fragment or not parsed.hostname:
        raise ValidationError("invalid_url", "Connector base_url must have host without query.")
    host = _canonical_ascii_host(parsed.hostname)
    try:
        raw_port = parsed.port
    except ValueError as exc:
        raise ValidationError("invalid_url", "Connector base_url has invalid port.") from exc
    if raw_port is not None and not (1 <= raw_port <= 65535):
        raise ValidationError("invalid_url", f"Connector base_url port out of range: {raw_port}.")
    port = raw_port if raw_port is not None else (443 if scheme == "https" else 80)
    return scheme, host, port, parsed.path


def _validate_base_url(
    base_url: str,
    *,
    allowed_hosts: Sequence[str],
    is_production: bool,
    allow_dev_loopback: bool,
) -> tuple[str, str, int, str, bool]:
    scheme, host, port, raw_path = _parse_base_url_parts(base_url)
    allowed_set = {_canonical_ascii_host(h) for h in allowed_hosts if h.strip()}
    if host not in allowed_set:
        raise PolicyDeniedError("host_not_allowlisted", f"Host '{host}' is not allowlisted.")
    is_dev_loopback = (
        allow_dev_loopback and not is_production and host in {"127.0.0.1", "localhost", "::1"}
    )
    if scheme == "http" and not is_dev_loopback:
        raise ForbiddenError("https_required", "Plain HTTP requires non-production loopback flag.")
    if not is_dev_loopback and (host == "localhost" or host.endswith(".localhost")):
        raise ForbiddenError("ssrf_private_ip_denied", f"Loopback host '{host}' denied.")
    if not is_dev_loopback and _is_ip_literal(host):
        raise ForbiddenError("ssrf_ip_literal_denied", "Raw IP literals are forbidden.")
    if raw_path in {"", "/"}:
        base_path = ""
    else:
        _reject_encoded_path_smuggling(raw_path)
        base_path = normalize_http_path(raw_path)
    return scheme, host, port, base_path, is_dev_loopback


def _check_method_and_path(
    *,
    method: str,
    req_path: str,
    allowed_methods: Sequence[str],
    allowed_paths: Sequence[str],
) -> tuple[str, str, str]:
    upper_method = method.strip().upper()
    if upper_method not in {m.strip().upper() for m in allowed_methods}:
        raise PolicyDeniedError("method_not_allowlisted", f"Method '{upper_method}' denied.")
    if _has_ascii_ctl(req_path) or "#" in req_path or any(ch.isspace() for ch in req_path):
        raise ValidationError("invalid_http_path", "Request path contains forbidden chars.")
    raw_part, _, query = req_path.partition("?")
    _reject_encoded_path_smuggling(raw_part)
    norm_path = normalize_http_path(raw_part)
    if not any(
        fnmatch.fnmatchcase(norm_path, _normalize_allow_glob(p)) for p in allowed_paths if p.strip()
    ):
        raise PolicyDeniedError("path_not_allowlisted", f"Path '{norm_path}' denied.")
    return upper_method, norm_path, query


def _validate_header_kv(name: str, value: str) -> tuple[str, str]:
    clean_k = name.strip()
    if not clean_k or _HEADER_NAME_RE.fullmatch(clean_k) is None:
        raise ValidationError("invalid_header", f"Invalid header name: {name!r}")
    if _has_ascii_ctl(value) or not value.isascii():
        raise ValidationError("invalid_header", f"Header '{clean_k}' value must be safe ASCII.")
    return clean_k, value


def _set_header_ci(headers: dict[str, str], name: str, value: str) -> None:
    target_low = name.lower()
    for existing in [k for k in headers if k.lower() == target_low]:
        del headers[existing]
    headers[name] = value


def _build_outbound_headers(
    *,
    caller_headers: Mapping[str, str] | None,
    host_header: str,
    secret_value: str | None,
    auth_injection: Mapping[str, object] | None,
    scrubber: SecretScrubber,
) -> dict[str, str]:
    headers: dict[str, str] = {"Host": host_header, "Accept-Encoding": "identity"}
    if caller_headers:
        for k, v in caller_headers.items():
            clean_k, clean_v = _validate_header_kv(k, v)
            if clean_k.lower() not in _STRIPPED_CALLER_HEADERS:
                _set_header_ci(headers, clean_k, clean_v)
    if secret_value is not None and auth_injection:
        _inject_auth_header(headers, secret_value, auth_injection, scrubber=scrubber)
    return headers


def _inject_auth_header(
    headers: dict[str, str],
    secret_value: str,
    auth_injection: Mapping[str, object],
    *,
    scrubber: SecretScrubber,
) -> None:
    kind = auth_injection.get("kind", "bearer")
    if not isinstance(kind, str):
        raise ValidationError("invalid_auth_injection", "Auth injection kind must be a string.")
    kind_low = kind.lower()
    if kind_low == "bearer":
        _, val = _validate_header_kv("Authorization", f"Bearer {secret_value}")
        _set_header_ci(headers, "Authorization", val)
    elif kind_low == "header":
        hname = auth_injection.get("name")
        prefix = auth_injection.get("prefix", "")
        if not isinstance(hname, str) or not isinstance(prefix, str):
            raise ValidationError("invalid_auth_injection", "Header name/prefix must be strings.")
        clean_k, val = _validate_header_kv(hname, f"{prefix}{secret_value}")
        if clean_k.lower() in _FRAMING_HEADERS:
            raise ValidationError("invalid_auth_injection", f"Forbidden auth header: {clean_k!r}")
        if prefix:
            scrubber.register(val)
        _set_header_ci(headers, clean_k, val)
    elif kind_low == "basic":
        user = auth_injection.get("username", "")
        if not isinstance(user, str) or ":" in user or _has_ascii_ctl(user):
            raise ValidationError("invalid_auth_injection", "Invalid Basic auth username.")
        token = base64.b64encode(f"{user}:{secret_value}".encode()).decode("ascii")
        scrubber.register(token)
        _set_header_ci(headers, "Authorization", f"Basic {token}")
    else:
        raise ValidationError("invalid_auth_injection", f"Unsupported auth kind: {kind!r}")


def _encode_request_body(body: object | None, headers: dict[str, str]) -> bytes | None:
    if body is None:
        return None
    if isinstance(body, (dict, list)):
        if not any(k.lower() == "content-type" for k in headers):
            _set_header_ci(headers, "Content-Type", "application/json")
        try:
            return json.dumps(body, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValidationError("invalid_body", "JSON body contains invalid values.") from exc
    if isinstance(body, str):
        return body.encode("utf-8")
    raise ValidationError("invalid_body", "Outbound body must be JSON object/list/str.")


def _classify_http_status(status_code: int) -> DispatchOutcome:
    if 200 <= status_code < 300:
        return "succeeded"
    if status_code in {408, 429} or status_code >= 500 or status_code < 400:
        return "unknown"
    return "failed"


def _parse_mcp_envelope(body_text: str, expected_id: int) -> dict[str, object] | None:
    stripped = body_text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict) and parsed.get("id") == expected_id:
            return parsed
    except json.JSONDecodeError, RecursionError:
        pass
    for block in stripped.replace("\r\n", "\n").split("\n\n"):
        data_lines = [ln[5:].lstrip() for ln in block.split("\n") if ln.startswith("data:")]
        if not data_lines:
            continue
        try:
            evt = json.loads("\n".join(data_lines))
        except json.JSONDecodeError, RecursionError:
            continue
        if isinstance(evt, dict) and evt.get("id") == expected_id:
            return evt
    return None


def _extract_mcp_init_protocol_version(body_text: str, expected_id: int) -> str | None:
    env = _parse_mcp_envelope(body_text, expected_id)
    result = env.get("result") if env is not None else None
    if not isinstance(result, dict):
        return None
    raw_ver = result.get("protocolVersion")
    if not isinstance(raw_ver, str):
        return None
    ver = raw_ver.strip()
    if not ver or len(ver) > 64 or _has_ascii_ctl(ver):
        return None
    return ver


def _classify_mcp_call_response(resp: OutboundResponse, expected_id: int) -> OutboundResponse:
    if resp.outcome != "succeeded":
        return resp
    if resp.truncated:
        return OutboundResponse(
            outcome="unknown",
            status_code=resp.status_code,
            body_text=resp.body_text,
            truncated=True,
            error_code="mcp_truncated_envelope",
        )
    env = _parse_mcp_envelope(resp.body_text, expected_id)
    if env is None or env.get("jsonrpc") != "2.0":
        return OutboundResponse(
            outcome="unknown",
            status_code=resp.status_code,
            body_text=resp.body_text,
            error_code="mcp_malformed_envelope",
        )
    if "error" in env and env["error"] is not None:
        return OutboundResponse(
            outcome="failed",
            status_code=resp.status_code,
            body_text=resp.body_text,
            error_code="mcp_rpc_error",
        )
    result = env.get("result")
    if not isinstance(result, dict):
        return OutboundResponse(
            outcome="unknown",
            status_code=resp.status_code,
            body_text=resp.body_text,
            error_code="mcp_malformed_envelope",
        )
    if result.get("isError") is True:
        return OutboundResponse(
            outcome="failed",
            status_code=resp.status_code,
            body_text=resp.body_text,
            error_code="mcp_tool_error",
        )
    return resp


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


_SCRUB_OVERLAP_BYTES: Final[int] = 4096


class OutboundGateway:
    """Single server-side zero-secret chokepoint for SSRF-pinned connector egress."""

    def __init__(
        self,
        *,
        scrubber: SecretScrubber,
        is_production: bool = False,
        allow_dev_loopback: bool = False,
        resolver: DnsResolver = _default_dns_resolver,
        dns_timeout_seconds: float = _DEFAULT_DNS_TIMEOUT_SECONDS,
        http_timeout_seconds: float = _DEFAULT_HTTP_TIMEOUT_SECONDS,
        max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        """Initialize gateway with strict SSRF policy, scrubber, and explicit bounds."""
        if dns_timeout_seconds <= 0 or http_timeout_seconds <= 0 or max_response_bytes < 0:
            raise ValidationError("invalid_gateway_bounds", "Gateway timeouts/bounds invalid.")
        self._scrubber = scrubber
        self._is_production = is_production
        self._allow_dev_loopback = allow_dev_loopback
        self._resolver = resolver
        self._dns_timeout_seconds = dns_timeout_seconds
        self._http_timeout_seconds = http_timeout_seconds
        self._max_response_bytes = max_response_bytes
        self._dns_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="sourdough-dns"
        )

    def close(self) -> None:
        """Shut down the dedicated DNS executor cleanly."""
        self._dns_pool.shutdown(wait=False, cancel_futures=True)

    async def resolve_and_pin(
        self,
        *,
        base_url: str,
        req_path: str,
        allowed_hosts: Sequence[str],
        allowed_methods: Sequence[str],
        allowed_paths: Sequence[str],
        method: str,
    ) -> tuple[str, PinnedTarget]:
        """Validate allowlists, resolve DNS once with timeout, and pin a public IP."""
        scheme, host, port, base_path, is_dev_loopback = _validate_base_url(
            base_url,
            allowed_hosts=allowed_hosts,
            is_production=self._is_production,
            allow_dev_loopback=self._allow_dev_loopback,
        )
        upper_method, norm_path, query = _check_method_and_path(
            method=method,
            req_path=req_path,
            allowed_methods=allowed_methods,
            allowed_paths=allowed_paths,
        )
        if base_path and norm_path == "/":
            full_path = base_path
        elif base_path:
            full_path = f"{base_path.rstrip('/')}{norm_path}"
        else:
            full_path = norm_path
        pinned_ip = (
            ("::1" if host == "::1" else "127.0.0.1")
            if is_dev_loopback
            else await self._resolve_public_ip(host, port)
        )
        return upper_method, PinnedTarget(
            scheme=scheme, host=host, port=port, pinned_ip=pinned_ip, path=full_path, query=query
        )

    async def _resolve_public_ip(self, host: str, port: int) -> str:
        loop = asyncio.get_running_loop()
        try:
            ips = await asyncio.wait_for(
                loop.run_in_executor(self._dns_pool, self._resolver, host, port),
                timeout=self._dns_timeout_seconds,
            )
        except TimeoutError as exc:
            raise ForbiddenError("dns_timeout", f"DNS lookup timed out for {host}.") from exc
        except (OSError, UnicodeError) as exc:
            raise ForbiddenError("dns_failed", f"DNS lookup failed for {host}.") from exc
        if not ips:
            raise ForbiddenError("dns_empty", f"No IP addresses resolved for {host}.")
        for ip_str in ips:
            if not is_globally_routable_ip(ip_str):
                raise ForbiddenError(
                    "ssrf_private_ip_denied",
                    f"Resolved address '{ip_str}' for '{host}' is not globally routable.",
                )
        return _normalize_pinned_ip(ips[0])

    async def _stream_raw_bounded(
        self, resp: httpx.Response, *, stop_on_mcp_id: int | None = None
    ) -> tuple[str, bool, str | None]:
        enc = resp.headers.get("content-encoding", "").strip().lower()
        if enc and enc != "identity":
            return "", False, "upstream_unsupported_encoding"
        is_sse = stop_on_mcp_id is not None and resp.headers.get(
            "content-type", ""
        ).lower().startswith("text/event-stream")
        read_cap = self._max_response_bytes + _SCRUB_OVERLAP_BYTES
        chunks: list[bytes] = []
        total = 0
        exceeded_read_cap = False
        async for chunk in resp.aiter_raw():
            if not chunk:
                continue
            rem = read_cap - total
            if rem <= 0:
                exceeded_read_cap = True
                break
            if len(chunk) > rem:
                chunks.append(chunk[:rem])
                total += rem
                exceeded_read_cap = True
                break
            chunks.append(chunk)
            total += len(chunk)
            if is_sse and stop_on_mcp_id is not None:
                so_far = b"".join(chunks).decode("utf-8", errors="replace")
                if _parse_mcp_envelope(so_far, stop_on_mcp_id) is not None:
                    break
        raw = b"".join(chunks).decode("utf-8", errors="replace")
        scrubbed = self._scrubber.scrub_text(raw)
        truncated = (
            exceeded_read_cap
            or total > self._max_response_bytes
            or len(scrubbed.encode("utf-8")) > self._max_response_bytes
        )
        if truncated:
            scrubbed = _truncate_utf8_bytes(scrubbed, self._max_response_bytes)
        return scrubbed, truncated, None

    async def _dispatch_http_raw(
        self,
        *,
        base_url: str,
        method: str,
        path: str,
        allowed_hosts: Sequence[str],
        allowed_methods: Sequence[str],
        allowed_paths: Sequence[str],
        body: object | None = None,
        caller_headers: Mapping[str, str] | None = None,
        secret_value: str | None = None,
        auth_injection: Mapping[str, object] | None = None,
        stop_on_mcp_id: int | None = None,
        pinned_target: PinnedTarget | None = None,
    ) -> tuple[OutboundResponse, dict[str, str]]:
        if pinned_target is not None:
            upper_method = method.strip().upper()
            if upper_method not in {m.strip().upper() for m in allowed_methods}:
                raise PolicyDeniedError("method_not_allowlisted", f"Method '{method}' denied.")
            target = pinned_target
        else:
            upper_method, target = await self.resolve_and_pin(
                base_url=base_url,
                req_path=path,
                allowed_hosts=allowed_hosts,
                allowed_methods=allowed_methods,
                allowed_paths=allowed_paths,
                method=method,
            )
        if secret_value is not None:
            self._scrubber.register(secret_value)
        headers = _build_outbound_headers(
            caller_headers=caller_headers,
            host_header=target.host_header,
            secret_value=secret_value,
            auth_injection=auth_injection,
            scrubber=self._scrubber,
        )
        content_bytes = _encode_request_body(body, headers)
        ext = {"sni_hostname": target.host} if target.scheme == "https" else {}
        try:
            async with (
                asyncio.timeout(self._http_timeout_seconds),
                httpx.AsyncClient(
                    follow_redirects=False,
                    trust_env=False,
                    timeout=httpx.Timeout(self._http_timeout_seconds),
                ) as client,
                client.stream(
                    upper_method,
                    target.connect_url,
                    headers=headers,
                    content=content_bytes,
                    extensions=ext,
                ) as resp,
            ):
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                body_text, truncated, enc_err = await self._stream_raw_bounded(
                    resp, stop_on_mcp_id=stop_on_mcp_id
                )
                if enc_err is not None:
                    return (
                        OutboundResponse(
                            outcome="unknown",
                            status_code=resp.status_code,
                            body_text="",
                            error_code=enc_err,
                        ),
                        resp_headers,
                    )
                return (
                    OutboundResponse(
                        outcome=_classify_http_status(resp.status_code),
                        status_code=resp.status_code,
                        body_text=body_text,
                        truncated=truncated,
                    ),
                    resp_headers,
                )
        except httpx.InvalidURL as exc:
            raise ValidationError("invalid_url", "Invalid outbound URL.") from exc
        except httpx.TimeoutException, TimeoutError:
            return (
                OutboundResponse(
                    outcome="unknown", status_code=None, body_text="", error_code="upstream_timeout"
                ),
                {},
            )
        except httpx.HTTPError, httpx.StreamError:
            return (
                OutboundResponse(
                    outcome="unknown",
                    status_code=None,
                    body_text="",
                    error_code="upstream_transport",
                ),
                {},
            )

    async def dispatch_http(
        self,
        *,
        base_url: str,
        method: str,
        path: str,
        allowed_hosts: Sequence[str],
        allowed_methods: Sequence[str],
        allowed_paths: Sequence[str],
        body: object | None = None,
        caller_headers: Mapping[str, str] | None = None,
        secret_value: str | None = None,
        auth_injection: Mapping[str, object] | None = None,
    ) -> OutboundResponse:
        """Execute one SSRF-pinned HTTP call (`follow_redirects=False`) under a hard deadline."""
        resp, _ = await self._dispatch_http_raw(
            base_url=base_url,
            method=method,
            path=path,
            allowed_hosts=allowed_hosts,
            allowed_methods=allowed_methods,
            allowed_paths=allowed_paths,
            body=body,
            caller_headers=caller_headers,
            secret_value=secret_value,
            auth_injection=auth_injection,
        )
        return resp

    async def dispatch_mcp_tool(
        self,
        *,
        base_url: str,
        tool_name: str,
        arguments: Mapping[str, object],
        allowed_hosts: Sequence[str],
        allowed_tools: Sequence[str],
        secret_value: str | None = None,
        auth_injection: Mapping[str, object] | None = None,
    ) -> OutboundResponse:
        """Initialize Streamable HTTP MCP session, then invoke one allowlisted tool."""
        if tool_name not in {t.strip() for t in allowed_tools if t.strip()}:
            raise PolicyDeniedError("mcp_tool_not_allowlisted", f"MCP tool '{tool_name}' denied.")
        _, pinned_target = await self.resolve_and_pin(
            base_url=base_url,
            req_path="/",
            allowed_hosts=allowed_hosts,
            allowed_methods=("POST",),
            allowed_paths=("/",),
            method="POST",
        )
        base_headers: dict[str, str] = {"Accept": "application/json, text/event-stream"}
        init_resp, init_headers = await self._dispatch_http_raw(
            base_url=base_url,
            method="POST",
            path="/",
            allowed_hosts=allowed_hosts,
            allowed_methods=("POST",),
            allowed_paths=("/",),
            body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "sourdough", "version": "3.0"},
                },
            },
            caller_headers=base_headers,
            secret_value=secret_value,
            auth_injection=auth_injection,
            stop_on_mcp_id=1,
            pinned_target=pinned_target,
        )
        checked_init = _classify_mcp_call_response(init_resp, expected_id=1)
        if checked_init.outcome != "succeeded":
            return checked_init
        proto = _extract_mcp_init_protocol_version(init_resp.body_text, expected_id=1)
        if proto is None:
            return OutboundResponse(
                outcome="unknown",
                status_code=init_resp.status_code,
                body_text=init_resp.body_text,
                error_code="mcp_malformed_envelope",
            )
        session_headers = dict(base_headers)
        session_headers["MCP-Protocol-Version"] = proto
        session_id = init_headers.get("mcp-session-id", "").strip()
        if session_id and not _has_ascii_ctl(session_id):
            session_headers["Mcp-Session-Id"] = session_id
        try:
            notif_resp, _ = await self._dispatch_http_raw(
                base_url=base_url,
                method="POST",
                path="/",
                allowed_hosts=allowed_hosts,
                allowed_methods=("POST",),
                allowed_paths=("/",),
                body={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                caller_headers=session_headers,
                secret_value=secret_value,
                auth_injection=auth_injection,
                pinned_target=pinned_target,
            )
            if notif_resp.outcome != "succeeded":
                return notif_resp
            call_resp, _ = await self._dispatch_http_raw(
                base_url=base_url,
                method="POST",
                path="/",
                allowed_hosts=allowed_hosts,
                allowed_methods=("POST",),
                allowed_paths=("/",),
                body={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": dict(arguments)},
                },
                caller_headers=session_headers,
                secret_value=secret_value,
                auth_injection=auth_injection,
                stop_on_mcp_id=2,
                pinned_target=pinned_target,
            )
            return _classify_mcp_call_response(call_resp, expected_id=2)
        finally:
            if session_id:
                with contextlib.suppress(
                    ForbiddenError, PolicyDeniedError, ValidationError, OSError
                ):
                    await self._dispatch_http_raw(
                        base_url=base_url,
                        method="DELETE",
                        path="/",
                        allowed_hosts=allowed_hosts,
                        allowed_methods=("DELETE",),
                        allowed_paths=("/",),
                        caller_headers=session_headers,
                        secret_value=secret_value,
                        auth_injection=auth_injection,
                        pinned_target=pinned_target,
                    )
