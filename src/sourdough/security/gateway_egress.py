"""Pure L2 Egress: SSRF pinning, workspace-blind projection, OpenAPI binding, traffic guards."""

from __future__ import annotations

import concurrent.futures
import ipaddress
import math
import posixpath
import socket
import threading
import unicodedata
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation, localcontext
from typing import TYPE_CHECKING, Literal, TypeGuard

from sourdough.foundation.clock import Clock, SystemClock
from sourdough.foundation.errors import (
    AuthorizationError,
    BadRequestError,
    RateLimitError,
    ServiceUnavailableError,
    ValidationError,
)

if TYPE_CHECKING:
    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import (
        ActionRisk,
        ConnectorKind,
        ConnectorStatus,
        JsonObject,
        JsonValue,
    )

type DnsResolver = Callable[[str, int], list[str]]

_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
_NAT64_NET = ipaddress.IPv6Network("64:ff9b::/96")
_DISALLOWED_URL_SCHEMES = frozenset({"file", "chrome", "devtools", "javascript", "data", "ftp"})


# ---------------------------------------------------------------------------
# 1. Fail-Closed SSRF URL Parsing & Resolve-Then-Pin Public IP Validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ConnectorRecord:
    """Registered external `Connector` row from SQLite `connectors`."""

    connector_id: str
    slug: str
    kind: ConnectorKind
    config: dict[str, object]
    status: ConnectorStatus
    version: int
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class PinnedEndpoint:
    """Validated URL pinned to a resolved globally-routable IP (or dev loopback)."""

    url: str
    scheme: str
    host: str
    port: int
    pinned_ip: str


def is_globally_routable_ip(ip_str: str) -> bool:
    """Return True strictly for public globally-routable IPv4/IPv6 addresses."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return is_globally_routable_ip(str(addr.ipv4_mapped))
        if addr in _NAT64_NET:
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
        and not addr.is_unspecified,
    )


_DEFAULT_DNS_TIMEOUT_SECONDS = 5.0
_DNS_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="sourdough-dns",
)
_HTTP_WIRE_PATH_SAFE = "/:@!$&'()*+,;=-._~"


def _default_dns_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        raw_ip = str(info[4][0])
        if raw_ip not in ips:
            ips.append(raw_ip)
    return ips


def _is_raw_ip_literal(host: str) -> bool:
    clean = host.strip("[]")
    try:
        ipaddress.ip_address(clean)
    except ValueError:
        return False
    return True


def _resolve_public_ip(
    host: str,
    port: int,
    resolver: DnsResolver,
    *,
    timeout_seconds: float,
) -> str:
    if timeout_seconds <= 0:
        raise ValidationError("invalid_dns_timeout", "DNS timeout must be > 0 seconds.")
    future = _DNS_EXECUTOR.submit(resolver, host, port)
    try:
        resolved_ips = future.result(timeout=timeout_seconds)
    except concurrent.futures.TimeoutError as exc:
        future.cancel()
        raise ServiceUnavailableError(
            "dns_resolution_timeout",
            f"DNS lookup timed out for {host} after {timeout_seconds:.2f}s.",
        ) from exc
    except OSError as exc:
        raise ServiceUnavailableError(
            "dns_resolution_failed", f"DNS lookup failed for {host}."
        ) from exc
    if not resolved_ips:
        raise ServiceUnavailableError(
            "dns_resolution_empty", f"No IP addresses resolved for {host}."
        )
    for ip_str in resolved_ips:
        if not is_globally_routable_ip(ip_str):
            raise AuthorizationError(
                "ssrf_private_ip_denied",
                f"Resolved address '{ip_str}' for '{host}' is not globally routable.",
            )
    return resolved_ips[0]


def validate_outbound_url_syntax(
    url: str,
    *,
    config: RuntimeConfig,
    allow_loopback_http: bool = False,
    reject_ip_literals: bool = True,
) -> tuple[str, str, int, bool]:
    """Validate URL scheme/userinfo/host/IP-literal rules without performing DNS lookups."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme in _DISALLOWED_URL_SCHEMES or scheme not in {"https", "http"}:
        raise AuthorizationError("ssrf_scheme_denied", f"Outbound scheme '{scheme}' is forbidden.")
    if parsed.username is not None or parsed.password is not None:
        raise AuthorizationError("ssrf_userinfo_denied", "URL userinfo credentials are forbidden.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise BadRequestError("invalid_url", "Outbound URL must include a hostname.")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise BadRequestError("invalid_url", "Outbound URL has an invalid port.") from exc

    is_dev_loopback = (
        allow_loopback_http
        and config.allow_plain_http_loopback_connectors
        and config.env != "production"
        and config.is_loopback_bind
        and host in {"127.0.0.1", "localhost", "::1"}
    )
    if scheme == "http" and not is_dev_loopback:
        raise AuthorizationError(
            "https_required",
            "Plain HTTP outbound requests are forbidden outside loopback dev flag.",
        )
    if not is_dev_loopback and (host == "localhost" or host.endswith(".localhost")):
        raise AuthorizationError(
            "ssrf_private_ip_denied",
            f"Loopback hostname '{host}' is not globally routable.",
        )
    if reject_ip_literals and not is_dev_loopback and _is_raw_ip_literal(host):
        raise AuthorizationError("ssrf_ip_literal_denied", "Raw IP literals are forbidden.")
    return scheme, host, port, is_dev_loopback


def validate_and_resolve_outbound_url(
    url: str,
    *,
    config: RuntimeConfig,
    allow_loopback_http: bool = False,
    reject_ip_literals: bool = True,
    resolver: DnsResolver = _default_dns_resolver,
    dns_timeout_seconds: float = _DEFAULT_DNS_TIMEOUT_SECONDS,
) -> PinnedEndpoint:
    """Validate URL, resolve DNS once with explicit timeout, and reject non-public IPs."""
    scheme, host, port, is_dev_loopback = validate_outbound_url_syntax(
        url,
        config=config,
        allow_loopback_http=allow_loopback_http,
        reject_ip_literals=reject_ip_literals,
    )
    if is_dev_loopback:
        pinned_loopback = "::1" if host == "::1" else "127.0.0.1"
        return PinnedEndpoint(
            url=url,
            scheme=scheme,
            host=host,
            port=port,
            pinned_ip=pinned_loopback,
        )
    pinned_ip = _resolve_public_ip(host, port, resolver, timeout_seconds=dns_timeout_seconds)
    return PinnedEndpoint(url=url, scheme=scheme, host=host, port=port, pinned_ip=pinned_ip)


# ---------------------------------------------------------------------------
# 2. Deterministic Non-Instructional Projection (`workspace_blind` -> Parent)
# ---------------------------------------------------------------------------


_STRIPPED_UNICODE_CATEGORIES: frozenset[str] = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})
_ALLOWED_ROOT_SCHEMA_KEYS: frozenset[str] = frozenset(
    {"type", "properties", "required", "additionalProperties", "description", "title"}
)


def _strip_invisible_and_control(text: str) -> str:
    return "".join(
        ch
        for ch in text
        if ch in "\n\t" or unicodedata.category(ch) not in _STRIPPED_UNICODE_CATEGORIES
    )


def project_workspace_blind_output(
    raw_output: object,
    *,
    output_schema: JsonObject | None = None,
    max_citations: int = 20,
    max_snippet_chars: int = 512,
    scrubber: SecretScrubber | None = None,
) -> JsonObject:
    """Deterministically project `workspace_blind` output into typed schema or bounded citations."""
    if output_schema is not None:
        return _project_typed_schema(raw_output, output_schema, scrubber=scrubber)
    return _project_citation_tuples(
        raw_output,
        max_citations=max_citations,
        max_snippet_chars=max_snippet_chars,
        scrubber=scrubber,
    )


def _validate_root_output_schema(
    raw_output: object,
    schema: JsonObject,
) -> tuple[Mapping[str, object], Mapping[str, object]]:
    _reject_unsupported_constraints("$root", schema, _ALLOWED_ROOT_SCHEMA_KEYS)
    root_type = schema.get("type")
    if root_type is not None and root_type != "object":
        raise ValidationError("invalid_output_schema", "output_schema root type must be 'object'.")
    addl = schema.get("additionalProperties")
    if addl is not None and not isinstance(addl, bool):
        raise ValidationError(
            "projection_unsupported_constraint",
            "output_schema additionalProperties only supports boolean values.",
        )
    if not isinstance(raw_output, Mapping):
        raise ValidationError(
            "projection_schema_mismatch",
            "workspace_blind typed output must be a JSON object matching output_schema.",
        )
    props = schema.get("properties")
    if not isinstance(props, Mapping):
        raise ValidationError("invalid_output_schema", "output_schema requires a 'properties' map.")
    if addl is False:
        extra_keys = sorted(str(k) for k in raw_output if k not in props)
        if extra_keys:
            raise ValidationError(
                "projection_extra_fields",
                f"Unexpected fields not allowed by output_schema: {extra_keys}",
            )
    return raw_output, props


def _project_typed_schema(
    raw_output: object,
    schema: JsonObject,
    *,
    scrubber: SecretScrubber | None,
) -> JsonObject:
    raw_map, props = _validate_root_output_schema(raw_output, schema)
    required = schema.get("required")
    req_set: set[str] = set()
    if required is not None:
        if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
            raise ValidationError(
                "projection_invalid_schema",
                "output_schema 'required' must be a list of strings.",
            )
        req_set = set(required)
    validated_props: dict[str, Mapping[str, object]] = {}
    for field_name, field_spec in props.items():
        if not isinstance(field_name, str) or not isinstance(field_spec, Mapping):
            raise ValidationError(
                "projection_invalid_schema",
                f"Schema property '{field_name}' must be a mapping.",
            )
        validated_props[field_name] = field_spec
    unprojected_required = sorted(req_set - set(validated_props.keys()))
    if unprojected_required:
        raise ValidationError(
            "projection_unsupported_schema",
            f"Required field(s) missing from projected schema properties: {unprojected_required}",
        )
    for req_name in sorted(req_set):
        if req_name not in raw_map:
            raise ValidationError(
                "projection_missing_field",
                f"Missing required projected field '{req_name}'.",
            )
    projected: dict[str, JsonValue] = {}
    for field_name, field_spec in validated_props.items():
        if field_name not in raw_map:
            continue
        projected[field_name] = _validate_projected_field(
            field_name,
            raw_map[field_name],
            field_spec,
            scrubber=scrubber,
        )
    return projected


_SCHEMA_META_KEYS: frozenset[str] = frozenset(
    {"type", "nullable", "description", "title", "default"}
)
_ALLOWED_STRING_KEYS: frozenset[str] = _SCHEMA_META_KEYS | {"maxLength", "enum"}
_ALLOWED_NUMERIC_KEYS: frozenset[str] = _SCHEMA_META_KEYS | {"minimum", "maximum", "enum"}
_ALLOWED_BOOL_KEYS: frozenset[str] = _SCHEMA_META_KEYS | {"enum"}


def _reject_unsupported_constraints(
    name: str, spec: Mapping[str, object], allowed: frozenset[str]
) -> None:
    unsupported = sorted(set(spec.keys()) - allowed)
    if unsupported:
        raise ValidationError(
            "projection_unsupported_constraint",
            f"Unsupported schema constraint(s) on field '{name}': {unsupported}",
        )


def _project_string_field(
    name: str,
    val: object,
    spec: Mapping[str, object],
    *,
    scrubber: SecretScrubber | None,
) -> str:
    _reject_unsupported_constraints(name, spec, _ALLOWED_STRING_KEYS)
    if not isinstance(val, str):
        raise ValidationError("projection_type_error", f"Field '{name}' must be string.")
    raw_max = spec.get("maxLength")
    max_len = raw_max if isinstance(raw_max, int) and not isinstance(raw_max, bool) else 512
    cleaned = _strip_invisible_and_control(val)
    if scrubber is not None:
        cleaned = scrubber.scrub_text(cleaned)
    cleaned = cleaned[:max_len]
    enum_vals = spec.get("enum")
    if isinstance(enum_vals, list) and cleaned not in enum_vals:
        raise ValidationError("projection_enum_error", f"Field '{name}' not in allowed enum.")
    return cleaned


def _project_numeric_field(
    name: str,
    val: object,
    spec: Mapping[str, object],
    *,
    is_integer: bool,
) -> int | float:
    _reject_unsupported_constraints(name, spec, _ALLOWED_NUMERIC_KEYS)
    num: int | float
    if is_integer:
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValidationError("projection_type_error", f"Field '{name}' must be integer.")
        num = val
    else:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValidationError("projection_type_error", f"Field '{name}' must be number.")
        num = val
    if isinstance(num, float) and not math.isfinite(num):
        raise ValidationError("projection_range_error", f"Field '{name}' must be finite.")
    min_val = spec.get("minimum")
    if isinstance(min_val, (int, float)) and not isinstance(min_val, bool) and num < min_val:
        raise ValidationError("projection_range_error", f"Field '{name}' below minimum {min_val}.")
    max_val = spec.get("maximum")
    if isinstance(max_val, (int, float)) and not isinstance(max_val, bool) and num > max_val:
        raise ValidationError("projection_range_error", f"Field '{name}' above maximum {max_val}.")
    enum_vals = spec.get("enum")
    if isinstance(enum_vals, list) and not any(
        not isinstance(e, bool) and isinstance(e, (int, float)) and num == e for e in enum_vals
    ):
        raise ValidationError("projection_enum_error", f"Field '{name}' not in allowed enum.")
    return num


def _field_allows_null(spec: Mapping[str, object]) -> bool:
    if spec.get("nullable") is True:
        return True
    ftype = spec.get("type")
    if ftype == "null":
        return True
    return isinstance(ftype, list) and "null" in ftype


def _resolve_non_null_field_type(raw_type: object) -> str:
    if isinstance(raw_type, str):
        return raw_type
    if isinstance(raw_type, list) and raw_type and all(isinstance(t, str) for t in raw_type):
        non_null = [str(t) for t in raw_type if t != "null"]
        if not non_null:
            return "null"
        if len(non_null) == 1:
            return non_null[0]
    raise ValidationError(
        "projection_unsupported_type", f"Unsupported projected field type: {raw_type!r}"
    )


def _allowed_keys_for_type(ftype: str) -> frozenset[str]:
    if ftype == "string":
        return _ALLOWED_STRING_KEYS
    if ftype in {"integer", "number"}:
        return _ALLOWED_NUMERIC_KEYS
    if ftype in {"boolean", "null"}:
        return _ALLOWED_BOOL_KEYS
    raise ValidationError(
        "projection_unsupported_type", f"Unsupported projected field type: {ftype!r}"
    )


def _validate_projected_field(
    name: str,
    val: object,
    spec: Mapping[str, object],
    *,
    scrubber: SecretScrubber | None,
) -> JsonValue:
    ftype = _resolve_non_null_field_type(spec.get("type"))
    _reject_unsupported_constraints(name, spec, _allowed_keys_for_type(ftype))
    if val is None:
        if not _field_allows_null(spec):
            raise ValidationError("projection_null_not_allowed", f"Field '{name}' cannot be null.")
        enum_vals = spec.get("enum")
        if isinstance(enum_vals, list) and None not in enum_vals:
            raise ValidationError("projection_enum_error", f"Field '{name}' null not in enum.")
        return None
    if ftype == "string":
        return _project_string_field(name, val, spec, scrubber=scrubber)
    if ftype == "integer":
        return _project_numeric_field(name, val, spec, is_integer=True)
    if ftype == "number":
        return _project_numeric_field(name, val, spec, is_integer=False)
    if ftype == "boolean":
        if not isinstance(val, bool):
            raise ValidationError("projection_type_error", f"Field '{name}' must be boolean.")
        enum_vals = spec.get("enum")
        if isinstance(enum_vals, list) and not any(
            isinstance(e, bool) and e is val for e in enum_vals
        ):
            raise ValidationError("projection_enum_error", f"Field '{name}' not in allowed enum.")
        return val
    raise ValidationError(
        "projection_unsupported_type", f"Unsupported projected field type: {ftype!r}"
    )


def _project_citation_tuples(
    raw_output: object,
    *,
    max_citations: int,
    max_snippet_chars: int,
    scrubber: SecretScrubber | None,
) -> JsonObject:
    items_raw: Sequence[object] = ()
    if isinstance(raw_output, Mapping) and isinstance(raw_output.get("citations"), list):
        items_raw = raw_output["citations"]
    elif isinstance(raw_output, list):
        items_raw = raw_output
    citations: list[dict[str, str]] = []
    for item in items_raw[:max_citations]:
        if not isinstance(item, Mapping):
            continue
        title = _strip_invisible_and_control(str(item.get("title", "")))
        url = _strip_invisible_and_control(str(item.get("url", "")))
        snippet = _strip_invisible_and_control(str(item.get("snippet", "")))
        if scrubber is not None:
            title = scrubber.scrub_text(title)
            url = scrubber.scrub_text(url)
            snippet = scrubber.scrub_text(snippet)
        title = title[:200]
        url = url[:1024]
        snippet = snippet[:max_snippet_chars]
        if url:
            citations.append({"title": title, "url": url, "snippet": snippet})
    out_list: list[JsonValue] = [dict(c) for c in citations]
    return {"citations": out_list}


class OutboundTrafficGuard:
    """In-memory per-connector circuit breaker and per-agent rate quota guard."""

    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        cooldown_seconds: float = 30.0,
        clock: Clock | None = None,
    ) -> None:
        """Initialize breaker thresholds and sliding-window rate buckets."""
        self._lock = threading.Lock()
        self._clock: Clock = clock or SystemClock()
        self._failure_threshold = failure_threshold
        self._cooldown_seconds = cooldown_seconds
        self._failures: dict[str, int] = {}
        self._open_until: dict[str, float] = {}
        self._half_open_probe_until: dict[str, float] = {}
        self._agent_calls: dict[tuple[str, str], list[float]] = {}

    def check_circuit(self, connector_id: str) -> None:
        """Fail fast (`503`) while open or while a half-open recovery probe is already in flight."""
        with self._lock:
            until = self._open_until.get(connector_id)
            if until is None:
                return
            now = self._clock.monotonic()
            if now < until:
                raise ServiceUnavailableError(
                    "connector_circuit_open",
                    f"Connector '{connector_id}' circuit breaker is temporarily open.",
                )
            probe_until = self._half_open_probe_until.get(connector_id, 0.0)
            if now < probe_until:
                raise ServiceUnavailableError(
                    "connector_circuit_half_open_busy",
                    f"Connector '{connector_id}' recovery probe is already in flight.",
                )
            self._half_open_probe_until[connector_id] = now + self._cooldown_seconds

    def record_success(self, connector_id: str) -> None:
        """Reset consecutive transport failure count and close circuit on successful call."""
        with self._lock:
            self._failures.pop(connector_id, None)
            self._open_until.pop(connector_id, None)
            self._half_open_probe_until.pop(connector_id, None)

    def record_transport_failure(self, connector_id: str) -> int:
        """Increment consecutive transport/`5xx` failures and trip or re-open breaker."""
        with self._lock:
            now = self._clock.monotonic()
            was_half_open = connector_id in self._open_until
            self._half_open_probe_until.pop(connector_id, None)
            count = self._failures.get(connector_id, 0) + 1
            self._failures[connector_id] = count
            if was_half_open or count >= self._failure_threshold:
                self._open_until[connector_id] = now + self._cooldown_seconds
            return count

    def check_agent_rate_limit(
        self,
        *,
        agent_id: str,
        connector_key: str,
        max_per_minute: int | None,
    ) -> None:
        """Enforce optional per-agent connector rate quota without tripping global circuit."""
        if max_per_minute is None or max_per_minute <= 0:
            return
        now = self._clock.monotonic()
        cutoff = now - 60.0
        bucket_key = (agent_id, connector_key)
        with self._lock:
            ts_list = [t for t in self._agent_calls.get(bucket_key, []) if t > cutoff]
            if len(ts_list) >= max_per_minute:
                self._agent_calls[bucket_key] = ts_list
                raise RateLimitError(
                    "agent_connector_rate_limited",
                    f"Agent '{agent_id}' exceeded {max_per_minute}/min quota on '{connector_key}'.",
                )
            ts_list.append(now)
            self._agent_calls[bucket_key] = ts_list


def classify_external_driver_outcome(
    result: Mapping[str, object],
) -> Literal["confirmed", "failed", "unknown"]:
    """Classify an external driver response before settling external_actions / financial spend.

    - HTTP 2xx -> `confirmed`
    - HTTP 408 / 429 / >= 500 or unexpected non-2xx/4xx -> `unknown` (requires reconciliation)
    - Deterministic HTTP 4xx rejection (e.g. 400, 401, 403, 404, 409, 422) -> `failed`
    - Explicit `is_error=True` or `status='failed'` -> `failed`; `status='unknown'` -> `unknown`
    """
    raw_code = result.get("status_code")
    if isinstance(raw_code, int) and not isinstance(raw_code, bool):
        if 200 <= raw_code < 300:
            return "confirmed"
        if raw_code in {408, 429} or raw_code >= 500 or raw_code < 200 or raw_code < 400:
            return "unknown"
        return "failed"
    raw_status = result.get("status")
    if raw_status == "unknown":
        return "unknown"
    if result.get("is_error") is True or raw_status == "failed":
        return "failed"
    return "confirmed"


_FINANCIAL_UNIT_MULTIPLIERS: dict[str, int] = {
    "micros": 1,
    "cents": 10_000,
    "usd": 1_000_000,
}


def _resolve_dot_path(mapping: Mapping[str, object], dot_path: str) -> object | None:
    cur: object = mapping
    for part in dot_path.split("."):
        if not part or not isinstance(cur, Mapping) or part not in cur:
            return None
        cur = cur[part]
    return cur


_MAX_FINANCIAL_MICROS = 10**18
_MAX_FINANCIAL_EXPONENT = 18


def _parse_positive_micros(raw_val: object, *, multiplier: int) -> int | None:
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float, str)):
        return None
    raw_str = str(raw_val).strip()
    if not raw_str or len(raw_str) > 64:
        return None
    try:
        dec = Decimal(raw_str)
    except InvalidOperation:
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    if abs(dec.adjusted()) > _MAX_FINANCIAL_EXPONENT:
        return None
    with localcontext() as ctx:
        ctx.prec = 96
        scaled = dec * Decimal(multiplier)
        if scaled.adjusted() > _MAX_FINANCIAL_EXPONENT or scaled > _MAX_FINANCIAL_MICROS:
            return None
        return max(1, int(scaled.to_integral_value(rounding=ROUND_CEILING)))


_CONNECTOR_ROUTING_KEYS: frozenset[str] = frozenset(
    {"connector_slug", "action_name", "method", "path", "amount_micros", "event_kind"}
)


def extract_mcp_tool_payload(arguments: Mapping[str, object]) -> JsonObject:
    """Extract the actual MCP tool arguments payload, stripping connector routing envelope keys."""
    nested_args = arguments.get("arguments")
    if isinstance(nested_args, Mapping):
        return {str(k): v for k, v in nested_args.items() if _is_json_value(v)}
    nested_body = arguments.get("body")
    if isinstance(nested_body, Mapping):
        return {str(k): v for k, v in nested_body.items() if _is_json_value(v)}
    return {
        str(k): v
        for k, v in arguments.items()
        if k not in _CONNECTOR_ROUTING_KEYS and _is_json_value(v)
    }


def _is_json_value(val: object) -> TypeGuard[JsonValue]:
    if val is None or isinstance(val, (str, int, float, bool)):
        return True
    if isinstance(val, list):
        return all(_is_json_value(item) for item in val)
    if isinstance(val, Mapping):
        return all(isinstance(k, str) and _is_json_value(v) for k, v in val.items())
    return False


def _financial_payload_source(
    connector: ConnectorRecord,
    arguments: Mapping[str, object],
) -> Mapping[str, object] | None:
    if connector.kind == "http":
        src: object = arguments.get("body")
    elif connector.kind == "mcp":
        src = extract_mcp_tool_payload(arguments)
    else:
        src = arguments
    return src if isinstance(src, Mapping) else None


def _resolve_financial_unit_multiplier(
    config: Mapping[str, object],
    field_path: str,
) -> int | None:
    unit_raw = config.get("amount_unit")
    if isinstance(unit_raw, str) and unit_raw.strip():
        unit = unit_raw.strip().lower()
    elif field_path.endswith("_micros"):
        unit = "micros"
    elif field_path.endswith("_cents"):
        unit = "cents"
    else:
        return None
    return _FINANCIAL_UNIT_MULTIPLIERS.get(unit)


def derive_financial_amount_micros(
    *,
    connector: ConnectorRecord | None,
    arguments: Mapping[str, object],
) -> int | None:
    """Derive exact financial spend from the actual dispatched payload via server-owned schema."""
    if connector is None:
        return None
    field_raw = connector.config.get("amount_field")
    if not isinstance(field_raw, str) or not field_raw.strip():
        return None
    field_path = field_raw.strip()
    multiplier = _resolve_financial_unit_multiplier(connector.config, field_path)
    payload_src = _financial_payload_source(connector, arguments)
    if multiplier is None or payload_src is None:
        return None
    derived = _parse_positive_micros(
        _resolve_dot_path(payload_src, field_path), multiplier=multiplier
    )
    if derived is None:
        return None
    declared = arguments.get("amount_micros")
    if declared is not None and (
        not isinstance(declared, int) or isinstance(declared, bool) or declared != derived
    ):
        return None
    return derived


_SAFE_HTTP_READ_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})
_VALID_ACTION_RISKS: frozenset[str] = frozenset(
    {"read", "internal_write", "external_write", "financial"}
)


@dataclass(frozen=True, slots=True)
class BoundHttpOperation:
    """Server-bound HTTP operation contract coupling risk directly to dispatched request."""

    method: str
    risk: ActionRisk
    unclassified: bool
    allow_body: bool
    path_prefix: str | None = None
    canonical_path: str | None = None
    canonical_url: str | None = None


def canonicalize_http_connector_path(raw_path: str) -> str:
    """Percent-decode and RFC-normalize an HTTP path once, rejecting traversal & encoded seps."""
    if not raw_path.startswith("/") or raw_path.startswith("//"):
        raise AuthorizationError(
            "http_path_invalid",
            f"HTTP connector path must start with '/': {raw_path!r}",
        )
    if any(ch in raw_path for ch in ("\\", "\x00", "\r", "\n")):
        raise AuthorizationError("http_path_invalid", "HTTP path contains forbidden characters.")
    low = raw_path.lower()
    if any(tok in low for tok in ("%2f", "%5c", "%2e")):
        raise AuthorizationError(
            "http_path_invalid",
            "Encoded path separators or dot segments are forbidden in connector paths.",
        )
    try:
        decoded = urllib.parse.unquote(raw_path, encoding="utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "http_path_invalid_utf8",
            "HTTP connector path contains invalid UTF-8 percent-encoded octets.",
        ) from exc
    if any(ch in decoded for ch in ("\\", "\x00", "\r", "\n")) or "//" in decoded:
        raise AuthorizationError(
            "http_path_invalid",
            "Decoded HTTP path contains forbidden sequences.",
        )
    if any(seg in {".", ".."} for seg in decoded.split("/")):
        raise AuthorizationError("http_path_invalid", "Dot segments are forbidden in paths.")
    has_trailing_slash = decoded.endswith("/") and decoded != "/"
    normalized = posixpath.normpath(decoded)
    if not normalized.startswith("/"):
        normalized = f"/{normalized}"
    if has_trailing_slash and not normalized.endswith("/"):
        normalized = f"{normalized}/"
    return normalized


def _parse_action_risk_label(raw: object) -> ActionRisk | None:
    if raw == "read":
        return "read"
    if raw == "internal_write":
        return "internal_write"
    if raw == "external_write":
        return "external_write"
    if raw == "financial":
        return "financial"
    return None


def _join_http_base_and_suffix(canon_base: str, canon_suffix: str) -> str:
    base_root = canon_base.rstrip("/")
    if base_root and (canon_suffix == base_root or canon_suffix.startswith(f"{base_root}/")):
        return canon_suffix
    if not base_root:
        return canon_suffix
    if canon_suffix == "/":
        return f"{base_root}/"
    return f"{base_root}{canon_suffix}"


def _reject_raw_url_control_chars(raw: str) -> None:
    if any(ch in raw for ch in ("\r", "\n", "\t", "\x00")):
        raise AuthorizationError(
            "http_path_invalid",
            "HTTP destination contains forbidden control characters.",
        )


def resolve_canonical_http_connector_target(
    config: Mapping[str, object],
    arguments: Mapping[str, object],
) -> tuple[str, str, str]:
    """Resolve one canonical `(full_url, full_path, canon_base)` used for both policy & dispatch."""
    raw_url = arguments.get("url")
    raw_path = arguments.get("path")
    has_url = isinstance(raw_url, str) and bool(raw_url.strip())
    has_path = isinstance(raw_path, str) and bool(raw_path.strip())
    if has_url and has_path:
        raise AuthorizationError(
            "http_destination_ambiguous",
            "HTTP connector calls cannot specify both 'path' and 'url'.",
        )
    raw_endpoint = str(config.get("endpoint") or "")
    _reject_raw_url_control_chars(raw_endpoint)
    base_raw = raw_endpoint.strip()
    if not base_raw:
        raise ValidationError(
            "connector_missing_endpoint",
            "HTTP connector requires a configured endpoint.",
        )
    base = urllib.parse.urlsplit(base_raw)
    base_scheme = base.scheme.lower()
    base_host = (base.hostname or "").lower()
    base_port = base.port or (443 if base_scheme == "https" else 80)
    base_path_prefix = base.path.rstrip("/")
    canon_base = canonicalize_http_connector_path(base_path_prefix) if base_path_prefix else ""

    if has_url and isinstance(raw_url, str):
        _reject_raw_url_control_chars(raw_url)
        cand = urllib.parse.urlsplit(raw_url.strip())
        cand_port = cand.port or (443 if cand.scheme.lower() == "https" else 80)
        full_path = canonicalize_http_connector_path(cand.path or "/")
        same_origin = (
            cand.username is None
            and cand.password is None
            and cand.scheme.lower() == base_scheme
            and (cand.hostname or "").lower() == base_host
            and cand_port == base_port
        )
        path_ok = (
            not canon_base or full_path == canon_base or full_path.startswith(f"{canon_base}/")
        )
        if not (same_origin and path_ok):
            raise AuthorizationError(
                "connector_endpoint_mismatch",
                "External call URL cannot escape the connector's configured endpoint.",
            )
        wire_path = urllib.parse.quote(full_path, safe=_HTTP_WIRE_PATH_SAFE)
        full_url = urllib.parse.urlunsplit((base_scheme, base.netloc, wire_path, cand.query, ""))
        return full_url, full_path, canon_base

    if has_path and isinstance(raw_path, str):
        _reject_raw_url_control_chars(raw_path)
        suffix = raw_path.strip()
        suf_parts = urllib.parse.urlsplit(suffix)
        if (
            suf_parts.scheme
            or suf_parts.netloc
            or suf_parts.username is not None
            or suf_parts.password is not None
            or not suf_parts.path.startswith("/")
        ):
            raise AuthorizationError(
                "connector_path_invalid",
                "Connector path suffix must be a clean relative '/...' path.",
            )
        canon_suffix = canonicalize_http_connector_path(suf_parts.path)
        full_path = _join_http_base_and_suffix(canon_base, canon_suffix)
        wire_path = urllib.parse.quote(full_path, safe=_HTTP_WIRE_PATH_SAFE)
        full_url = urllib.parse.urlunsplit(
            (base_scheme, base.netloc, wire_path, suf_parts.query, "")
        )
        return full_url, full_path, canon_base

    default_path = canon_base or "/"
    return base_raw, default_path, canon_base


def _resolve_and_validate_http_path(
    *,
    connector: ConnectorRecord,
    arguments: Mapping[str, object],
    path_prefix: str | None,
) -> tuple[str | None, str | None]:
    raw_url = arguments.get("url")
    raw_path = arguments.get("path")
    has_url = isinstance(raw_url, str) and bool(raw_url.strip())
    has_path = isinstance(raw_path, str) and bool(raw_path.strip())
    if has_url and has_path:
        raise AuthorizationError(
            "http_destination_ambiguous",
            "HTTP connector calls cannot specify both 'path' and 'url'.",
        )

    base_ep = str(connector.config.get("endpoint") or "").strip()
    canonical_url: str | None = None
    candidate: str | None = None
    canon_base = ""
    if base_ep:
        canonical_url, candidate, canon_base = resolve_canonical_http_connector_target(
            connector.config,
            arguments,
        )
    elif has_path and isinstance(raw_path, str):
        _reject_raw_url_control_chars(raw_path)
        candidate = canonicalize_http_connector_path(urllib.parse.urlsplit(raw_path.strip()).path)
    elif has_url and isinstance(raw_url, str):
        _reject_raw_url_control_chars(raw_url)
        candidate = canonicalize_http_connector_path(
            urllib.parse.urlsplit(raw_url.strip()).path or "/"
        )
    else:
        candidate = "/" if path_prefix is not None else None

    if path_prefix is not None:
        pref = path_prefix.strip()
        if pref:
            if not pref.startswith("/"):
                pref = f"/{pref}"
            pref_clean = _join_http_base_and_suffix(
                canon_base,
                canonicalize_http_connector_path(pref),
            )
            pref_root = pref_clean.rstrip("/") or "/"
            check_cand = candidate or "/"
            if pref_root != "/" and not (
                check_cand == pref_root or check_cand.startswith(f"{pref_root}/")
            ):
                raise AuthorizationError(
                    "http_path_mismatch",
                    f"HTTP path '{check_cand}' escapes bound operation prefix '{pref_clean}'.",
                )
    rel_path: str | None = candidate
    base_root = canon_base.rstrip("/")
    if (
        candidate is not None
        and base_root
        and (candidate == base_root or candidate.startswith(f"{base_root}/"))
    ):
        rel_path = candidate[len(base_root) :] or "/"
    return rel_path, canonical_url


def bind_http_connector_operation(
    *,
    connector: ConnectorRecord,
    action_name: str,
    arguments: Mapping[str, object],
) -> BoundHttpOperation:
    """Bind HTTP connector policy risk strictly to the actual dispatched method, path, and body."""
    raw_ops = connector.config.get("operations")
    op_spec = raw_ops.get(action_name) if isinstance(raw_ops, Mapping) else None
    arg_method_raw = arguments.get("method")
    arg_method = (
        arg_method_raw.strip().upper()
        if isinstance(arg_method_raw, str) and arg_method_raw.strip()
        else None
    )

    pinned_method_raw: object = None
    risk: ActionRisk | None = None
    unclassified = False
    path_prefix: str | None = None
    allow_body: bool | None = None

    if isinstance(op_spec, Mapping):
        pinned_method_raw = op_spec.get("method") or connector.config.get("method")
        risk = _parse_action_risk_label(op_spec.get("risk"))
        raw_pref = op_spec.get("path_prefix")
        if isinstance(raw_pref, str) and raw_pref.strip():
            path_prefix = raw_pref.strip()
        if isinstance(op_spec.get("allow_body"), bool):
            allow_body = bool(op_spec["allow_body"])
    else:
        pinned_method_raw = connector.config.get("method")
        raw_risks = connector.config.get("action_risks")
        if isinstance(raw_risks, Mapping):
            risk = _parse_action_risk_label(raw_risks.get(action_name))

    pinned_method = (
        pinned_method_raw.strip().upper()
        if isinstance(pinned_method_raw, str) and pinned_method_raw.strip()
        else None
    )
    if pinned_method is not None and arg_method is not None and arg_method != pinned_method:
        raise AuthorizationError(
            "http_method_mismatch",
            f"Action '{action_name}' requires HTTP method '{pinned_method}', not '{arg_method}'.",
        )
    method = pinned_method or arg_method or "POST"
    if risk is None:
        risk = "external_write"
        unclassified = True

    has_body = arguments.get("body") is not None
    eff_allow_body = (
        allow_body if allow_body is not None else (method not in _SAFE_HTTP_READ_METHODS)
    )
    if risk == "read" and (method not in _SAFE_HTTP_READ_METHODS or has_body):
        raise AuthorizationError(
            "http_method_risk_mismatch",
            f"HTTP action '{action_name}' classified as 'read' only allows bodyless GET/HEAD.",
        )
    if not eff_allow_body and has_body:
        raise AuthorizationError(
            "http_body_forbidden",
            f"HTTP action '{action_name}' ({method}) does not permit a request body.",
        )
    canonical_path, canonical_url = _resolve_and_validate_http_path(
        connector=connector,
        arguments=arguments,
        path_prefix=path_prefix,
    )
    return BoundHttpOperation(
        method=method,
        risk=risk,
        unclassified=unclassified,
        allow_body=eff_allow_body,
        path_prefix=path_prefix,
        canonical_path=canonical_path,
        canonical_url=canonical_url,
    )


def resolve_connector_action_name(
    call_name: str,
    arguments: Mapping[str, object],
) -> str:
    """Resolve server-owned action identity from `action_name`, falling back to `call_name`."""
    raw = arguments.get("action_name")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return call_name


def resolve_connector_destination_url(
    kind: ConnectorKind,
    config: Mapping[str, object],
) -> str | None:
    """Resolve the canonical effective outbound destination URL for a connector."""
    raw = (
        (config.get("webhook_url") or config.get("endpoint"))
        if kind == "channel"
        else config.get("endpoint")
    )
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _normalize_destination_url(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    val = raw.strip()
    parts = urllib.parse.urlsplit(val)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not scheme or not host:
        return val
    default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    try:
        port = parts.port
    except ValueError:
        return val
    netloc = f"{host}:{port}" if port is not None and port != default_port else host
    return urllib.parse.urlunsplit((scheme, netloc, parts.path, parts.query, ""))


def connector_destination_fingerprint(
    kind: ConnectorKind,
    config: Mapping[str, object],
) -> tuple[str | None, str | None, str | None]:
    """Return canonical `(effective_dest, endpoint, webhook_url)` tuple for secret-rebind guards."""
    eff = _normalize_destination_url(resolve_connector_destination_url(kind, config))
    return (
        eff,
        _normalize_destination_url(config.get("endpoint")),
        _normalize_destination_url(config.get("webhook_url")),
    )
