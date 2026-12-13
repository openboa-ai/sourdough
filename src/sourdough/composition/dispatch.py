"""L6 External Connector Dispatch Hub and Bounded E2EE Relay ASGI Tunnel Bridge."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import urllib.parse
from typing import TYPE_CHECKING

from external.drivers.channel import ChannelConnectorDriver
from external.drivers.git_https import GitHttpsDriver
from external.drivers.http_connector import HttpConnectorDriver
from external.drivers.mcp import IsolatedBrowserDriver, McpConnectorDriver

from sourdough.adapters.transport_relay import MAX_NOISE_RESPONSE_BYTES
from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ids import generate_uuidv7_str
from sourdough.foundation.ports import LlmGateway, LlmMessage, LlmRequest, ToolContext
from sourdough.foundation.types import (
    AgentPolicy,
    JsonObject,
    JsonValue,
    LlmAdapterKind,
    is_cli_adapter_kind,
)
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.session_budget import reserve_operating_budget, settle_operating_spend
from sourdough.security.gateway import (
    ConnectorRecord,
    bind_http_connector_operation,
    extract_mcp_tool_payload,
    get_connector_by_slug,
    is_browser_mcp_connector,
    resolve_canonical_http_connector_target,
    resolve_connector_destination_url,
)
from sourdough.security.policy import effective_allowed_hosts

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from external.drivers.mcp import BrowserEgressPolicy, BrowserEgressVerifier
    from starlette.types import ASGIApp

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import LlmTargetResolver
    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.platform.db.runtime import CompanyDatabase
    from sourdough.security.secrets import SecretService

_RELAY_ENVELOPE_OVERHEAD_BYTES = 64 * 1024
_MAX_RELAY_TUNNEL_BODY_BYTES = (
    (MAX_NOISE_RESPONSE_BYTES - _RELAY_ENVELOPE_OVERHEAD_BYTES) // 4
) * 3
_RELAY_TUNNEL_TIMEOUT_SECONDS = 30.0
_MAX_CONNECTOR_SECRETS = 50


class _TunnelAbortError(Exception):
    """Internal short-circuit aborting unbounded or streaming ASGI responses immediately."""


class _BoundedTunnelResponseCollector:
    """ASGI `send` collector enforcing zero-buffer SSE rejection and strict response byte caps."""

    def __init__(self, *, max_bytes: int, disconnect_ev: asyncio.Event) -> None:
        self._max_bytes = max_bytes
        self._disconnect_ev = disconnect_ev
        self.status_code = 500
        self.headers: dict[str, str] = {}
        self.chunks: list[bytes] = []
        self.total_bytes = 0
        self.abort_frame: bytes | None = None

    def _abort(self, *, status_code: int, code: str, message: str) -> None:
        self.abort_frame = tunnel_error_frame(status_code=status_code, code=code, message=message)
        self._disconnect_ev.set()
        raise _TunnelAbortError

    def _handle_start(self, message: Mapping[str, object]) -> None:
        raw_status = message.get("status")
        self.status_code = int(raw_status) if isinstance(raw_status, int) else 500
        hdr_pairs = message.get("headers")
        if isinstance(hdr_pairs, (list, tuple)):
            for pair in hdr_pairs:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    self.headers[bytes(pair[0]).decode("latin-1").lower()] = bytes(pair[1]).decode(
                        "latin-1"
                    )
        if "text/event-stream" in self.headers.get("content-type", "").lower():
            self._abort(
                status_code=501,
                code="relay_streaming_response_unsupported",
                message="Streaming SSE responses are not supported over relay frames.",
            )
        cl_raw = self.headers.get("content-length", "")
        if cl_raw.isdigit() and int(cl_raw) > self._max_bytes:
            self._abort(
                status_code=413,
                code="relay_response_too_large",
                message=f"Tunneled response exceeds {self._max_bytes} bytes.",
            )

    async def send(self, message: Mapping[str, object]) -> None:
        msg_type = message.get("type")
        if msg_type == "http.response.start":
            self._handle_start(message)
            return
        if msg_type != "http.response.body":
            return
        raw_chunk = message.get("body")
        chunk = bytes(raw_chunk) if isinstance(raw_chunk, (bytes, bytearray)) else b""
        self.total_bytes += len(chunk)
        if self.total_bytes > self._max_bytes:
            self._abort(
                status_code=413,
                code="relay_response_too_large",
                message=f"Tunneled response exceeds {self._max_bytes} bytes.",
            )
        if chunk:
            self.chunks.append(chunk)


def tunnel_error_frame(*, status_code: int, code: str, message: str) -> bytes:
    """Build JSON HTTP-over-tunnel error envelope."""
    err_body = json.dumps({"error": {"code": code, "message": message}}, sort_keys=True).encode(
        "utf-8"
    )
    return json.dumps(
        {
            "status_code": status_code,
            "headers": {"content-type": "application/json"},
            "body_b64": base64.b64encode(err_body).decode("ascii"),
        },
        sort_keys=True,
    ).encode("utf-8")


def is_relay_streaming_route(company_id: str, bound_path: str) -> bool:
    """Return True for streaming/archive routes unsupported over request-response relay frames."""
    path_only = urllib.parse.urlsplit(bound_path).path.rstrip("/")
    prefix = f"/api/v1/companies/{company_id}"
    return path_only in {f"{prefix}/events", f"{prefix}/export"}


def decode_relay_tunnel_body(env: Mapping[str, object]) -> tuple[bytes | None, bytes | None]:
    """Decode bounded base64 request payload from an E2EE tunnel envelope."""
    body_b64 = env.get("body_b64")
    if not isinstance(body_b64, str) or not body_b64:
        return b"", None
    max_b64_chars = ((_MAX_RELAY_TUNNEL_BODY_BYTES + 2) // 3) * 4 + 8
    if len(body_b64) > max_b64_chars:
        return None, tunnel_error_frame(
            status_code=413,
            code="relay_request_too_large",
            message="Tunneled request body exceeds maximum frame size.",
        )
    try:
        decoded = base64.b64decode(body_b64, validate=True)
    except binascii.Error, ValueError:
        return None, tunnel_error_frame(
            status_code=400,
            code="invalid_tunnel_body",
            message="Tunneled body_b64 must be valid base64.",
        )
    if len(decoded) > _MAX_RELAY_TUNNEL_BODY_BYTES:
        return None, tunnel_error_frame(
            status_code=413,
            code="relay_request_too_large",
            message="Tunneled request body exceeds maximum frame size.",
        )
    return decoded, None


def validate_relay_tunnel_path(company_id: str, raw_path: str) -> str | None:
    """Bind relay tunnel request path strictly to `company_id` (blocking cross-company routes)."""
    if not raw_path.startswith("/") or raw_path.startswith("//"):
        return None
    if any(ch in raw_path for ch in ("\x00", "\r", "\n")):
        return None
    parsed = urllib.parse.urlsplit(raw_path)
    if parsed.scheme or parsed.netloc or parsed.fragment:
        return None
    path_only = parsed.path
    low_path = path_only.lower()
    if any(tok in low_path for tok in ("\\", "%2f", "%5c", "%2e", "%00", "%0a", "%0d")):
        return None
    if "//" in path_only or any(seg in {".", ".."} for seg in path_only.split("/")):
        return None
    decoded_path = urllib.parse.unquote(path_only)
    if any(ch in decoded_path for ch in ("\x00", "\r", "\n", "\\")):
        return None
    company_prefix = f"/api/v1/companies/{company_id}"
    if (
        decoded_path != "/healthz"
        and decoded_path != company_prefix
        and not decoded_path.startswith(f"{company_prefix}/")
    ):
        return None
    return f"{path_only}?{parsed.query}" if parsed.query else path_only


async def execute_bounded_tunnel_asgi(
    *,
    asgi_app: ASGIApp,
    max_response_bytes: int,
    method: str,
    bound_path: str,
    headers: dict[str, str],
    body: bytes,
) -> bytes:
    """Execute one tunneled HTTP request against `asgi_app` under strict byte & timeout caps."""
    max_resp_bytes = min(max_response_bytes, _MAX_RELAY_TUNNEL_BODY_BYTES)
    parsed = urllib.parse.urlsplit(bound_path)
    raw_headers: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1")]
    raw_headers.extend(
        (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()
    )
    scope: dict[str, object] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": urllib.parse.unquote(parsed.path),
        "raw_path": parsed.path.encode("ascii"),
        "query_string": parsed.query.encode("ascii"),
        "root_path": "",
        "headers": raw_headers,
        "client": ("0.0.0.0", 0),
        "server": ("127.0.0.1", 443),
    }
    body_sent = False
    disconnect_ev = asyncio.Event()
    collector = _BoundedTunnelResponseCollector(
        max_bytes=max_resp_bytes,
        disconnect_ev=disconnect_ev,
    )

    async def _receive() -> dict[str, object]:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect_ev.wait()
        return {"type": "http.disconnect"}

    try:
        async with asyncio.timeout(_RELAY_TUNNEL_TIMEOUT_SECONDS):
            await asgi_app(scope, _receive, collector.send)
    except TimeoutError:
        disconnect_ev.set()
        return tunnel_error_frame(
            status_code=504,
            code="relay_tunnel_timeout",
            message="Tunneled ASGI request timed out.",
        )
    except BaseException:
        disconnect_ev.set()
        if collector.abort_frame is not None:
            return collector.abort_frame
        raise
    finally:
        disconnect_ev.set()

    payload = b"".join(collector.chunks)
    frame = json.dumps(
        {
            "status_code": collector.status_code,
            "headers": collector.headers,
            "body_b64": base64.b64encode(payload).decode("ascii"),
        },
        sort_keys=True,
    ).encode("utf-8")
    if len(frame) > MAX_NOISE_RESPONSE_BYTES:
        return tunnel_error_frame(
            status_code=413,
            code="relay_response_too_large",
            message=f"Tunneled response envelope exceeds {MAX_NOISE_RESPONSE_BYTES} bytes.",
        )
    return frame


async def dispatch_tunnel_request(
    *,
    asgi_app: ASGIApp | None,
    max_response_bytes: int,
    company_id: str,
    request_bytes: bytes,
    handshake_hash: str,
) -> bytes:
    """Dispatch a decrypted Noise_NK JSON HTTP-over-tunnel envelope through the ASGI app."""
    if asgi_app is None:
        return json.dumps(
            {"status_code": 503, "error": "asgi_app_not_bound", "company_id": company_id},
            sort_keys=True,
        ).encode("utf-8")
    try:
        env = json.loads(request_bytes.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return json.dumps({"status_code": 400, "error": "invalid_tunnel_json"}).encode("utf-8")
    if not isinstance(env, dict):
        return json.dumps({"status_code": 400, "error": "invalid_tunnel_envelope"}).encode("utf-8")
    method = str(env.get("method") or "GET").upper()
    raw_path = str(env.get("path") or "/healthz")
    bound_path = validate_relay_tunnel_path(company_id, raw_path)
    if bound_path is None:
        return tunnel_error_frame(
            status_code=403,
            code="relay_company_scope_violation",
            message=f"Relay tunnel for company '{company_id}' cannot route to {raw_path!r}.",
        )
    if is_relay_streaming_route(company_id, bound_path):
        return tunnel_error_frame(
            status_code=501,
            code="relay_streaming_route_unsupported",
            message="Streaming or bulk export routes are unsupported over relay frames.",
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
            status_code=400,
            code="invalid_tunnel_body",
            message="Invalid tunneled request body.",
        )
    return await execute_bounded_tunnel_asgi(
        asgi_app=asgi_app,
        max_response_bytes=max_response_bytes,
        method=method,
        bound_path=bound_path,
        headers=hdrs,
        body=body,
    )


def _is_ambiguous_jsonrpc_error(protocol_error: Mapping[str, object]) -> bool:
    code = protocol_error.get("code")
    if isinstance(code, int) and not isinstance(code, bool):
        return code == -32603 or (-32099 <= code <= -32000)
    return False


def _format_mcp_dispatch_outcome(
    *,
    tool_name: str,
    content: Mapping[str, object],
    is_error: bool,
    protocol_error: Mapping[str, object] | None,
    scrubber: SecretScrubber,
) -> JsonObject:
    out: dict[str, JsonValue] = {
        "tool": tool_name,
        "content": scrubber.scrub_text(json.dumps(dict(content), sort_keys=True)),
        "is_error": is_error,
    }
    if protocol_error is not None:
        out["status"] = "unknown" if _is_ambiguous_jsonrpc_error(protocol_error) else "failed"
        out["protocol_error"] = scrubber.scrub_text(
            json.dumps(dict(protocol_error), sort_keys=True)
        )
    return out


def _resolve_connector_secrets(
    *,
    db: CompanyDatabase,
    secret_service: SecretService,
    scrubber: SecretScrubber,
    connector_id: str,
) -> dict[str, str]:
    with db.read_conn() as ro:
        rows = ro.fetch_bounded(
            "SELECT secret_id, name FROM secrets "
            "WHERE connector_id = ? AND status = 'active' AND revoked_at IS NULL "
            "ORDER BY created_at DESC;",
            (connector_id,),
            max_rows=_MAX_CONNECTOR_SECRETS,
        ).items
    resolved: dict[str, str] = {}
    for row in rows:
        sid = str(row["secret_id"])
        name = str(row["name"])
        val = secret_service.resolve_active_plaintext(sid)
        scrubber.register(val)
        resolved[name] = val
    return resolved


def _build_secret_headers(
    config: dict[str, object],
    secrets_map: dict[str, str],
) -> dict[str, str]:
    if not secrets_map:
        return {}
    primary = next(iter(secrets_map.values()))
    hdr_name = str(config.get("auth_header") or "Authorization")
    scheme = str(config.get("auth_scheme") or "Bearer").strip()
    if hdr_name.lower() == "authorization" and scheme:
        return {hdr_name: f"{scheme} {primary}"}
    return {hdr_name: primary}


def _resolve_connector_http_url(config: dict[str, object], arguments: JsonObject) -> str:
    full_url, _, _ = resolve_canonical_http_connector_target(config, arguments)
    return full_url


def _resolve_connector_git_url(config: dict[str, object], arguments: JsonObject) -> str:
    base_raw = str(config.get("endpoint") or "").strip()
    if not base_raw:
        raise ValidationError(
            "connector_missing_endpoint", "Git connector requires a configured endpoint."
        )
    arg_remote = arguments.get("remote_url")
    if (
        isinstance(arg_remote, str)
        and arg_remote.strip()
        and arg_remote.strip().rstrip("/") != base_raw.rstrip("/")
    ):
        raise AuthorizationError(
            "connector_endpoint_mismatch",
            "LLM remote_url cannot override the Git connector's configured endpoint.",
        )
    return base_raw


def _find_active_web_search_connector(db: CompanyDatabase) -> ConnectorRecord | None:
    with db.read_conn() as ro:
        row = ro.fetchone(
            "SELECT slug FROM connectors "
            "WHERE status = 'active' AND kind IN ('http', 'mcp') "
            "AND (slug IN ('web-search', 'web_search', 'search') "
            "OR json_extract(config_json, '$.capability') = 'web_search') "
            "ORDER BY slug ASC LIMIT 1;"
        )
        if row is None:
            return None
        return get_connector_by_slug(ro, str(row["slug"]))


def _resolve_web_search_model_and_policy(
    *,
    db: CompanyDatabase,
    ctx: ToolContext,
    llm_target_resolver: LlmTargetResolver | None,
) -> tuple[str, AgentPolicy]:
    with db.read_conn() as ro:
        agt_row = ro.fetchone(
            "SELECT COALESCE(s.model_override, a.model_preference) AS effective_model, "
            "a.policy_json "
            "FROM agents a "
            "LEFT JOIN sessions s ON s.session_id = ? "
            "WHERE a.agent_id = ?;",
            (ctx.session_id, ctx.agent_id),
        )
    preferred_model = (
        str(agt_row["effective_model"])
        if agt_row is not None and agt_row["effective_model"] is not None
        else "gpt-4o-mini"
    )
    agent_policy = (
        AgentPolicy.model_validate_json(str(agt_row["policy_json"]))
        if agt_row is not None
        else AgentPolicy()
    )
    if llm_target_resolver is not None:
        try:
            resolved_target = llm_target_resolver(preferred_model)
        except ValidationError as exc:
            raise ServiceUnavailableError(
                "web_search_not_configured",
                f"Cannot resolve LLM transport for web_search: {exc.message}",
                remediation="Register an active web_search connector or fix host LLM bindings.",
            ) from exc
        if is_cli_adapter_kind(resolved_target.adapter_kind):
            raise ServiceUnavailableError(
                "web_search_not_configured",
                "Local CLI LLM adapters require an active search connector for web_search "
                "and never fall back to ambient host API keys.",
                remediation="Register an active web_search connector (MCP or HTTP).",
            )
    return preferred_model, agent_policy


def _pick_native_search_provider(
    *,
    preferred_model: str,
    llm_key_resolver: Callable[[str], str | None],
) -> tuple[LlmAdapterKind, str, str] | None:
    lower = preferred_model.lower()
    candidates: list[tuple[LlmAdapterKind, str]] = []
    if "claude" in lower:
        candidates.append(("anthropic-native", preferred_model))
    elif lower.startswith(("gpt-", "o1", "o3", "o4")):
        candidates.append(("openai-native", preferred_model))
    for fallback in (
        ("openai-native", "gpt-4o-mini"),
        ("anthropic-native", "claude-sonnet-4"),
    ):
        if all(existing[0] != fallback[0] for existing in candidates):
            candidates.append(fallback)
    for adapter, model in candidates:
        key = llm_key_resolver(adapter)
        if key:
            return adapter, model, key
    return None


class ExternalDispatchHub:
    """Stateless-per-company outbound connector & web-search driver dispatcher."""

    def __init__(
        self,
        *,
        config: RuntimeConfig,
        clock: Clock,
        llm: LlmGateway,
        llm_base_url_resolver: Callable[[str], str | None],
        browser_driver: IsolatedBrowserDriver | None = None,
        verified_browser_egress_policies: Mapping[str, BrowserEgressPolicy] = {},
        browser_egress_verifier: BrowserEgressVerifier | None = None,
    ) -> None:
        """Initialize SSRF-pinned external connector drivers and per-session search locks."""
        self._config = config
        self._clock = clock
        self._llm = llm
        self._llm_base_url_resolver = llm_base_url_resolver
        self._mcp_driver = McpConnectorDriver(config=config)
        self._browser_driver = browser_driver or IsolatedBrowserDriver(
            config=config,
            verified_egress_policies=verified_browser_egress_policies,
            egress_verifier=browser_egress_verifier,
        )
        self._http_driver = HttpConnectorDriver(config=config)
        self._git_https_driver = GitHttpsDriver(config=config)
        self._channel_driver = ChannelConnectorDriver(config=config)
        self._session_search_locks: dict[str, asyncio.Lock] = {}

    def _lock_for_session_search(self, session_id: str) -> asyncio.Lock:
        lock = self._session_search_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_search_locks[session_id] = lock
        return lock

    async def _dispatch_search_connector(
        self,
        *,
        db: CompanyDatabase,
        secret_service: SecretService,
        scrubber: SecretScrubber,
        conn: ConnectorRecord,
        query: str,
    ) -> JsonObject:
        bound_secrets = _resolve_connector_secrets(
            db=db,
            secret_service=secret_service,
            scrubber=scrubber,
            connector_id=conn.connector_id,
        )
        secret_headers = _build_secret_headers(conn.config, bound_secrets)
        if conn.kind == "mcp":
            res_mcp = await self._mcp_driver.invoke_tool(
                connector=conn,
                tool_name=str(conn.config.get("tool_name") or "web_search"),
                arguments={"query": query},
                secret_headers=secret_headers,
            )
            return {
                "query": query,
                "connector": conn.slug,
                "tool": res_mcp.tool_name,
                "content": scrubber.scrub_text(json.dumps(res_mcp.content))[:8192],
                "is_error": res_mcp.is_error,
            }
        method = str(conn.config.get("method") or "GET").upper()
        base_url = _resolve_connector_http_url(conn.config, {})
        query_param = str(conn.config.get("query_param") or ("q" if method == "GET" else "query"))
        if method == "GET":
            parts = urllib.parse.urlsplit(base_url)
            qpairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            qpairs.append((query_param, query))
            target_url = urllib.parse.urlunsplit(
                (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(qpairs), "")
            )
            http_res = await self._http_driver.request(
                method="GET", url=target_url, secret_headers=secret_headers
            )
        else:
            http_res = await self._http_driver.request(
                method=method,
                url=base_url,
                secret_headers=secret_headers,
                json_body={query_param: query},
            )
        text = scrubber.scrub_text(http_res.body_bytes.decode("utf-8", errors="replace"))[:8192]
        return {
            "status_code": http_res.status_code,
            "content_type": http_res.content_type,
            "query": query,
            "connector": conn.slug,
            "text": text,
        }

    async def _dispatch_web_search(
        self,
        *,
        db: CompanyDatabase,
        secret_service: SecretService,
        scrubber: SecretScrubber,
        llm_key_resolver: Callable[[str], str | None],
        llm_target_resolver: LlmTargetResolver | None = None,
        ctx: ToolContext,
        arguments: JsonObject,
    ) -> JsonObject:
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ValidationError(
                "web_search_query_required", "web_search requires a non-empty query."
            )
        search_conn = _find_active_web_search_connector(db)
        if search_conn is not None:
            return await self._dispatch_search_connector(
                db=db,
                secret_service=secret_service,
                scrubber=scrubber,
                conn=search_conn,
                query=query,
            )
        preferred_model, agent_policy = _resolve_web_search_model_and_policy(
            db=db,
            ctx=ctx,
            llm_target_resolver=llm_target_resolver,
        )
        picked = _pick_native_search_provider(
            preferred_model=preferred_model,
            llm_key_resolver=llm_key_resolver,
        )
        if picked is None:
            raise ServiceUnavailableError(
                "web_search_not_configured",
                "No active web_search connector or native-search LLM API key is configured.",
                remediation="Register an active search connector or configure an LLM API key.",
            )
        adapter_kind, search_model, api_key = picked
        search_req = LlmRequest(
            model=search_model,
            messages=(
                LlmMessage(
                    role="system",
                    content="Perform a bounded web search and return concise findings with URLs.",
                ),
                LlmMessage(role="user", content=query),
            ),
            tools=(),
            max_output_tokens=1024,
            adapter_kind=adapter_kind,
            api_key=api_key,
            base_url=self._llm_base_url_resolver(adapter_kind),
            enable_native_web_search=True,
            max_native_search_calls=3,
        )
        call_max = self._llm.estimate_max_cost_micros(search_req)
        call_id = f"srch_{generate_uuidv7_str()}"
        async with self._lock_for_session_search(ctx.session_id):
            if ctx.cancel_token is not None and ctx.cancel_token.is_cancelled:
                raise ConflictError("web_search_cancelled", "Native web_search was cancelled.")
            with db.write_tx() as tx:
                comp = get_company(tx)
                resv = reserve_operating_budget(
                    tx,
                    session_id=ctx.session_id,
                    task_id=ctx.task_id,
                    agent_id=ctx.agent_id,
                    call_id=call_id,
                    call_max_micros=call_max,
                    min_viable_micros=call_max,
                    company_policy=comp.policy,
                    agent_policy=agent_policy,
                    default_session_cost_cap=self._config.max_session_cost_micros,
                    trace_id=ctx.trace_id,
                    clock=self._clock,
                )
                if resv.kind != "reserved":
                    raise ConflictError(
                        "web_search_budget_exhausted",
                        f"Operating budget denied native web_search ({resv.kind}).",
                    )
                window_date = resv.window_date or format_utc(self._clock.now_utc())[:10]
            settled_cost = call_max
            try:
                llm_resp = await self._llm.complete(search_req, cancel_token=ctx.cancel_token)
                settled_cost = llm_resp.cost_micros
            except ValidationError, AuthorizationError:
                settled_cost = 0
                raise
            finally:
                with db.write_tx() as tx:
                    settle_operating_spend(
                        tx,
                        session_id=ctx.session_id,
                        agent_id=ctx.agent_id,
                        call_id=call_id,
                        exact_cost_micros=settled_cost,
                        window_date=window_date,
                        trace_id=ctx.trace_id,
                        clock=self._clock,
                    )
        if llm_resp.aborted or (ctx.cancel_token is not None and ctx.cancel_token.is_cancelled):
            raise ConflictError("web_search_cancelled", "Native web_search was cancelled.")
        return {
            "query": query,
            "provider": adapter_kind,
            "model": search_model,
            "text": scrubber.scrub_text(llm_resp.text)[:8192],
        }

    async def _dispatch_connector_by_kind(
        self,
        *,
        conn: ConnectorRecord,
        ctx: ToolContext,
        tool_name: str,
        arguments: JsonObject,
        bound_secrets: dict[str, str],
        secret_headers: dict[str, str],
        scrubber: SecretScrubber,
        allowed_hosts: frozenset[str] = frozenset(),
    ) -> JsonObject:
        if conn.kind == "mcp":
            mcp_payload = extract_mcp_tool_payload(arguments)
            mcp_tool_name = str(arguments.get("action_name") or tool_name)
            if is_browser_mcp_connector(conn):
                res_mcp = await self._browser_driver.invoke_tool(
                    connector=conn,
                    tool_name=mcp_tool_name,
                    arguments=mcp_payload,
                    isolation_scope=ctx.isolation_scope,
                    allowed_hosts=allowed_hosts,
                )
            else:
                res_mcp = await self._mcp_driver.invoke_tool(
                    connector=conn,
                    tool_name=mcp_tool_name,
                    arguments=mcp_payload,
                    secret_headers=secret_headers,
                )
            return _format_mcp_dispatch_outcome(
                tool_name=res_mcp.tool_name,
                content=res_mcp.content,
                is_error=res_mcp.is_error,
                protocol_error=res_mcp.protocol_error,
                scrubber=scrubber,
            )
        if conn.kind == "http":
            op_name = str(arguments.get("action_name") or tool_name)
            bound_op = bind_http_connector_operation(
                connector=conn, action_name=op_name, arguments=arguments
            )
            url = bound_op.canonical_url or _resolve_connector_http_url(conn.config, arguments)
            raw_body = arguments.get("body")
            json_body: JsonObject | None = (
                raw_body if (bound_op.allow_body and isinstance(raw_body, dict)) else None
            )
            http_res = await self._http_driver.request(
                method=bound_op.method,
                url=url,
                secret_headers=secret_headers,
                json_body=json_body,
            )
            text = scrubber.scrub_text(http_res.body_bytes.decode("utf-8", errors="replace"))[:8192]
            return {
                "status_code": http_res.status_code,
                "content_type": http_res.content_type,
                "text": text,
            }
        if conn.kind == "git":
            remote_url = _resolve_connector_git_url(conn.config, arguments)
            token = next(iter(bound_secrets.values()), None)
            refs = await self._git_https_driver.discover_refs(
                remote_url=remote_url,
                username=str(conn.config.get("username") or "x-access-token"),
                token=token,
            )
            return {"remote_url": refs.remote_url, "refs": json.dumps(refs.refs, sort_keys=True)}
        if conn.kind == "channel":
            webhook_url = resolve_connector_destination_url(conn.kind, conn.config) or ""
            event_kind = str(arguments.get("event_kind") or "waiting_on_you")
            bearer = next(iter(bound_secrets.values()), None)
            raw_events = conn.config.get("outbound_events")
            outbound_events: tuple[str, ...] | None = None
            if raw_events is not None:
                if not isinstance(raw_events, list) or not all(
                    isinstance(item, str) for item in raw_events
                ):
                    raise ValidationError(
                        "invalid_channel_outbound_events",
                        "Channel connector outbound_events must be a list of strings.",
                    )
                outbound_events = tuple(raw_events)
            status_code = await self._channel_driver.send_notification(
                webhook_url=webhook_url,
                event_kind=event_kind,
                payload=arguments,
                bearer_token=bearer,
                outbound_events=outbound_events,
            )
            return {"status_code": status_code, "event_kind": event_kind}
        raise ValidationError(
            "unsupported_connector_kind",
            f"Unsupported connector kind '{conn.kind}' for '{conn.slug}'.",
        )

    async def dispatch_external_driver(
        self,
        *,
        db: CompanyDatabase,
        secret_service: SecretService,
        scrubber: SecretScrubber,
        llm_key_resolver: Callable[[str], str | None],
        llm_target_resolver: LlmTargetResolver | None = None,
        ctx: ToolContext,
        tool_name: str,
        conn_slug: str,
        arguments: JsonObject,
    ) -> JsonObject:
        """Route an approved external tool call through SSRF-pinned drivers & secret injection."""
        if tool_name == "web_fetch":
            url = str(arguments.get("url") or "")
            res = await self._http_driver.request(method="GET", url=url, secret_headers={})
            text = scrubber.scrub_text(res.body_bytes.decode("utf-8", errors="replace"))[:8192]
            return {"status_code": res.status_code, "content_type": res.content_type, "text": text}
        if tool_name == "web_search":
            return await self._dispatch_web_search(
                db=db,
                secret_service=secret_service,
                scrubber=scrubber,
                llm_key_resolver=llm_key_resolver,
                llm_target_resolver=llm_target_resolver,
                ctx=ctx,
                arguments=arguments,
            )
        if not conn_slug:
            raise ValidationError(
                "connector_slug_required",
                f"External tool '{tool_name}' requires a registered connector_slug.",
            )
        expected_conn_id = arguments.get("__authorized_connector_id")
        expected_conn_version = arguments.get("__authorized_connector_version")
        clean_arguments: JsonObject = {
            k: v for k, v in arguments.items() if not k.startswith("__authorized_connector_")
        }
        with db.read_conn() as ro:
            conn = get_connector_by_slug(ro, conn_slug)
            comp = get_company(ro)
            agt_row = ro.fetchone(
                "SELECT policy_json FROM agents WHERE agent_id = ?;",
                (ctx.agent_id,),
            )
        if conn is None:
            raise ValidationError("connector_not_found", f"Connector '{conn_slug}' not found.")
        if conn.status != "active":
            raise AuthorizationError(
                "connector_disabled",
                f"Connector '{conn.slug}' is '{conn.status}' and cannot dispatch external calls.",
            )
        if (expected_conn_id is not None and conn.connector_id != expected_conn_id) or (
            expected_conn_version is not None and conn.version != expected_conn_version
        ):
            raise ConflictError(
                "connector_config_changed",
                f"Connector '{conn.slug}' configuration changed since policy authorization.",
            )
        agent_policy = (
            AgentPolicy.model_validate_json(str(agt_row["policy_json"]))
            if agt_row is not None
            else AgentPolicy()
        )
        allowed_hosts = effective_allowed_hosts(comp.policy, agent_policy)
        bound_secrets = _resolve_connector_secrets(
            db=db,
            secret_service=secret_service,
            scrubber=scrubber,
            connector_id=conn.connector_id,
        )
        secret_headers = _build_secret_headers(conn.config, bound_secrets)
        return await self._dispatch_connector_by_kind(
            conn=conn,
            ctx=ctx,
            tool_name=tool_name,
            arguments=clean_arguments,
            bound_secrets=bound_secrets,
            secret_headers=secret_headers,
            scrubber=scrubber,
            allowed_hosts=allowed_hosts,
        )
