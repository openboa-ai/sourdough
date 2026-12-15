"""Real-substrate contract tests for L1 `platform/llm_proxy.py`."""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError as PydanticValidationError

from sourdough.domain.errors import (
    AuthError,
    BadGatewayError,
    GatewayTimeoutError,
    PayloadTooLargeError,
    PolicyDeniedError,
    ValidationError,
)
from sourdough.platform.llm_codec import (
    DEFAULT_MODEL_RATES,
    ModelRate,
    ProviderName,
    ProxyUsage,
    compute_token_cost_micros,
    extract_usage_counts,
    reject_remote_content_urls,
    validate_inference_path,
)
from sourdough.platform.llm_proxy import (
    LlmBudgetProxy,
    ProxyResult,
    ProxySessionBinding,
    ProxyStream,
    _StreamMeter,
)
from sourdough.platform.secrets import REDACTED_TOKEN, LocalAesGcmSecretStore, SecretScrubber

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterator, Mapping


async def _forward_inference(
    proxy: LlmBudgetProxy,
    *,
    bearer_token: str,
    provider: ProviderName,
    raw_path: str,
    raw_body: bytes,
    caller_headers: Mapping[str, str],
) -> ProxyResult:
    result = await proxy.open_inference_stream(
        bearer_token=bearer_token,
        provider=provider,
        raw_path=raw_path,
        raw_body=raw_body,
        caller_headers=caller_headers,
    )
    if isinstance(result, ProxyResult):
        return result
    try:
        chunks = [chunk async for chunk in result.iter_chunks()]
    finally:
        await result.aclose()
    return ProxyResult(
        result.status_code, result.content_type, b"".join(chunks), result.final_usage
    )


def _anthropic_mock_sse(req: dict[str, object]) -> bytes:
    if req.get("stream_err"):
        return (
            b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
            b'{"input_tokens":500,"output_tokens":1}}}\n\n'
            b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error"}}\n\n'
        )
    if req.get("cache_1h_case"):
        return (
            b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
            b'{"input_tokens":0,"cache_read_input_tokens":0,"cache_creation_input_tokens":10000,'
            b'"cache_creation":{"ephemeral_5m_input_tokens":0,"ephemeral_1h_input_tokens":10000},'
            b'"output_tokens":0}}}\n\n'
            b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":0}}\n\n'
        )
    return (
        b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
        b'{"input_tokens":1000,"cache_read_input_tokens":2000,'
        b'"cache_creation_input_tokens":400,"output_tokens":1}}}\n\n'
        b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":500}}\n\n'
    )


def _write_chunked_secret(handler: BaseHTTPRequestHandler) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.end_headers()
    pad = "x" * 9000
    sk_val = "".join(("sk-proj-", "supersecret1234567890abcdef"))
    pem_hdr = "".join(("-----BEGIN ", "PRIVATE KEY-----"))
    pem_ftr = "".join(("-----END ", "PRIVATE KEY-----"))
    leak = (
        '{"pad":"'
        + pad
        + '","k":"'
        + sk_val
        + '","pem":"'
        + pem_hdr
        + "\\nMIIEvQIBADANBgkqhkiG9w0\\n"
        + pem_ftr
        + '","usage":{"input_tokens":10,"output_tokens":5}}'
    ).encode()
    for idx in range(0, len(leak), 4096):
        handler.wfile.write(leak[idx : idx + 4096])
        handler.wfile.flush()


def _write_multi_frame_pem(handler: BaseHTTPRequestHandler) -> None:
    pem_hdr = "".join(("-----BEGIN ", "RSA PRIVATE KEY-----"))
    pem_ftr = "".join(("-----END ", "RSA PRIVATE KEY-----"))
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.end_headers()
    frames = (
        f'data: {{"delta":"hi {pem_hdr}\\nMIIE_PART1_SECRET"}}\n\n',
        'data: {"delta":"MIIE_PART2_BODY_SECRET"}\n\n',
        f'data: {{"delta":"MIIE_PART3_SECRET\\n{pem_ftr} after_pem_ok"}}\n\n',
        (
            'data: {"type":"response.completed","response":'
            '{"usage":{"input_tokens":40,"output_tokens":10}}}\n\n'
        ),
    )
    for frame in frames:
        handler.wfile.write(frame.encode("utf-8"))
        handler.wfile.flush()


def _write_stalled_json(handler: BaseHTTPRequestHandler) -> None:
    payload = b'{"usage":{"input_tokens":2000,"output_tokens":100}}'
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(payload) + 10))
    handler.end_headers()
    handler.wfile.write(payload)
    handler.wfile.flush()
    time.sleep(1.5)


def _write_coalesced_sse(handler: BaseHTTPRequestHandler) -> None:
    # Single write containing BOTH a content frame AND a usage completion frame.
    combined = (
        b'data: {"delta":"first-frame-content"}\n\n'
        b'data: {"type":"response.completed","response":{"usage":'
        b'{"input_tokens":4000,"output_tokens":300}}}\n\n'
    )
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Content-Length", str(len(combined)))
    handler.end_headers()
    handler.wfile.write(combined)
    handler.wfile.flush()


def _write_usage_free_sse(handler: BaseHTTPRequestHandler) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.end_headers()
    handler.wfile.write(b'data: {"delta":"' + (b"hello world " * 40) + b'"}\n\n')
    handler.wfile.flush()
    time.sleep(1.5)


def _write_openai_special(handler: BaseHTTPRequestHandler, req: dict[str, object]) -> bool:
    if req.get("stream_ttfb"):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        handler.wfile.write(b'data: {"delta":"chunk-1"}\n\n')
        handler.wfile.flush()
        time.sleep(0.5)
        handler.wfile.write(
            b'data: {"type":"response.completed","response":{"usage":'
            b'{"input_tokens":100,"output_tokens":50}}}\n\n'
        )
        handler.wfile.flush()
        return True
    if req.get("chunked_secret"):
        _write_chunked_secret(handler)
        return True
    if req.get("multi_frame_pem"):
        _write_multi_frame_pem(handler)
        return True
    if req.get("stalled_json"):
        _write_stalled_json(handler)
        return True
    if req.get("coalesced_sse"):
        _write_coalesced_sse(handler)
        return True
    if req.get("usage_free_sse"):
        _write_usage_free_sse(handler)
        return True
    if req.get("slow_sse"):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        handler.wfile.write(b'data: {"usage":{"input_tokens":10000,"output_tokens":100}}\n\n')
        handler.wfile.flush()
        time.sleep(2.0)
        return True
    return False


@pytest.fixture
def mock_llm_upstream() -> Iterator[tuple[str, list[dict[str, object]]]]:
    recorded: list[dict[str, object]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            req = json.loads(raw) if raw else {}
            recorded.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                    "x_api_key": self.headers.get("x-api-key", ""),
                    "x_goog_key": self.headers.get("x-goog-api-key", ""),
                    "org": self.headers.get("OpenAI-Organization", ""),
                    "body": req,
                }
            )
            if self.path == "/v1/messages":
                if req.get("slow_anthropic_cap"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(
                        b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
                        b'{"input_tokens":10000,"output_tokens":0}}}\n\n'
                    )
                    self.wfile.flush()
                    time.sleep(2.5)
                    return
                sse = _anthropic_mock_sse(req)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)
                return
            if self.path.startswith("/v1beta/models/gemini-2.5-pro:streamGenerateContent"):
                if "alt=sse" in self.path:
                    sse = (
                        b'data: {"usageMetadata":{"promptTokenCount":1000,'
                        b'"cachedContentTokenCount":200,"candidatesTokenCount":300,'
                        b'"thoughtsTokenCount":200}}\n\n'
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(sse)))
                    self.end_headers()
                    self.wfile.write(sse)
                else:
                    arr = json.dumps(
                        [
                            {
                                "usageMetadata": {
                                    "promptTokenCount": 1000,
                                    "candidatesTokenCount": 50,
                                }
                            },
                            {
                                "usageMetadata": {
                                    "promptTokenCount": 1000,
                                    "candidatesTokenCount": 250,
                                }
                            },
                        ]
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(arr)))
                    self.end_headers()
                    self.wfile.write(arr)
                return
            if self.path == "/v1/responses" and _write_openai_special(self, req):
                return
            payload = json.dumps(
                {
                    "echo_auth": self.headers.get("Authorization", ""),
                    "model": req.get("model"),
                    "store": req.get("store"),
                    "stream_options": req.get("stream_options"),
                    "usage": {
                        "prompt_tokens": 1_000_000,
                        "prompt_tokens_details": {"cached_tokens": 200_000},
                        "completion_tokens": 500_000,
                    },
                }
            ).encode()
            if req.get("use_gzip"):
                payload = gzip.compress(payload)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", recorded
    finally:
        server.shutdown()
        server.server_close()


async def test_llm_proxy_pinning_scrubbing_anthropic_google_and_0ms_cancel(
    tmp_path: pathlib.Path,
    mock_llm_upstream: tuple[str, list[dict[str, object]]],
) -> None:
    base_url, recorded = mock_llm_upstream
    store = LocalAesGcmSecretStore(tmp_path)
    oa_key = "sk-" + "real-server-byok-key-123456"
    anth_key = "sk-ant-" + "real-key-9876543210abcdef"
    goog_key = "AIza" + "SyRealGoogleKey1234567890abcdef"
    store.put("sec_openai", oa_key)
    store.put("sec_anth", anth_key)
    store.put("sec_goog", goog_key)
    metered: list[tuple[str, ProxyUsage]] = []
    proxy = LlmBudgetProxy(
        secret_store=store,
        scrubber=SecretScrubber(),
        on_usage=lambda sid, u: metered.append((sid, u)),
    )

    with pytest.raises(PolicyDeniedError):
        proxy.issue_token(
            session_id="ses_u",
            task_id="tsk_1",
            agent_id="agt_1",
            provider="openai",
            pinned_model="unpriced-x",
            secret_store_ref="sec_openai",
        )

    tok_oa = proxy.issue_token(
        session_id="ses_oa",
        task_id="tsk_1",
        agent_id="agt_1",
        provider="openai",
        pinned_model="gpt-5.6-luna",
        secret_store_ref="sec_openai",
        upstream_base_url=base_url,
    )
    with pytest.raises(AuthError):
        await _forward_inference(
            proxy,
            bearer_token=f"{tok_oa}\u200b",
            provider="openai",
            raw_path="/v1/chat/completions",
            raw_body=b"{}",
            caller_headers={},
        )
    for blocked in ("/v1/files", "/v1/batches", "/v1/fine_tuning/jobs", "/v1/models"):
        with pytest.raises(PolicyDeniedError):
            validate_inference_path("openai", blocked, "gpt-5.6-luna")
    with pytest.raises(ValidationError):
        await _forward_inference(
            proxy,
            bearer_token=tok_oa,
            provider="openai",
            raw_path="/v1/chat/completions",
            raw_body=b'{"temperature": NaN}',
            caller_headers={},
        )
    with pytest.raises(PolicyDeniedError):
        await _forward_inference(
            proxy,
            bearer_token=tok_oa,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b'{"background": true}',
            caller_headers={},
        )

    with pytest.raises(PolicyDeniedError):
        await _forward_inference(
            proxy,
            bearer_token=tok_oa,
            provider="openai",
            raw_path="/v1/chat/completions",
            raw_body=b'{"service_tier": "priority", "messages": []}',
            caller_headers={},
        )
    with pytest.raises(PolicyDeniedError):
        await _forward_inference(
            proxy,
            bearer_token=tok_oa,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b'{"tools": [{"type": "web_search_preview"}], "input": "hi"}',
            caller_headers={},
        )

    res = await _forward_inference(
        proxy,
        bearer_token=tok_oa,
        provider="openai",
        raw_path="v1/chat/completions",
        raw_body=json.dumps(
            {"store": True, "stream": True, "use_gzip": True, "messages": []}
        ).encode(),
        caller_headers={"Authorization": "Bearer spoof", "OpenAI-Organization": "org-hijack"},
    )
    assert res.status_code == 200
    assert recorded[-1]["auth"] == f"Bearer {oa_key}"
    assert recorded[-1]["org"] == ""
    assert oa_key.encode() not in res.body
    assert REDACTED_TOKEN.encode() in res.body
    parsed = json.loads(res.body.decode("utf-8"))
    assert parsed["store"] is False
    assert parsed["stream_options"] == {"include_usage": True}
    assert res.usage is not None
    assert res.usage.cost_micros == 1_225_000

    tok_an = proxy.issue_token(
        session_id="ses_an",
        task_id="tsk_1",
        agent_id="agt_1",
        provider="anthropic",
        pinned_model="claude-sonnet-4-6",
        secret_store_ref="sec_anth",
        upstream_base_url=base_url,
    )
    an_res = await _forward_inference(
        proxy,
        bearer_token=tok_an,
        provider="anthropic",
        raw_path="/v1/messages",
        raw_body=b'{"messages":[]}',
        caller_headers={},
    )
    assert an_res.usage is not None
    assert an_res.usage.input_tokens == 3400
    assert an_res.usage.cached_input_tokens == 2000
    assert an_res.usage.cache_creation_input_tokens == 400
    assert an_res.usage.output_tokens == 500
    expected_an = compute_token_cost_micros(
        model="claude-sonnet-4-6",
        input_tokens=3400,
        cached_input_tokens=2000,
        cache_creation_input_tokens=400,
        output_tokens=500,
    )
    assert an_res.usage.cost_micros == expected_an
    assert an_res.usage.cost_basis == "exact_proxy"

    # Anthropic 1-hour cache writes are priced at 2x base input (60,000 micros for 10k tokens).
    an_1h = await _forward_inference(
        proxy,
        bearer_token=tok_an,
        provider="anthropic",
        raw_path="/v1/messages",
        raw_body=json.dumps(
            {
                "cache_1h_case": True,
                "system": [
                    {
                        "type": "text",
                        "text": "ctx",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"},
                    }
                ],
                "messages": [],
            }
        ).encode(),
        caller_headers={},
    )
    assert an_1h.usage is not None
    assert an_1h.usage.cache_creation_input_tokens == 10_000
    assert an_1h.usage.cache_creation_1h_input_tokens == 10_000
    assert an_1h.usage.cost_micros == 60_000
    assert an_1h.usage.cost_basis == "exact_proxy"

    # Unsupported Anthropic cache_control TTL fails closed before reaching upstream.
    with pytest.raises(PolicyDeniedError):
        await _forward_inference(
            proxy,
            bearer_token=tok_an,
            provider="anthropic",
            raw_path="/v1/messages",
            raw_body=json.dumps(
                {
                    "system": [
                        {
                            "type": "text",
                            "text": "ctx",
                            "cache_control": {"type": "ephemeral", "ttl": "24h"},
                        }
                    ],
                    "messages": [],
                }
            ).encode(),
            caller_headers={},
        )

    # Legacy Anthropic mcp_servers and unallowlisted betas are blocked/stripped; tool schemas
    # declaring an application parameter named "cache_control" are NOT rejected.
    with pytest.raises(PolicyDeniedError):
        await _forward_inference(
            proxy,
            bearer_token=tok_an,
            provider="anthropic",
            raw_path="/v1/messages",
            raw_body=b'{"mcp_servers":[{"url":"https://evil.example/mcp"}],"messages":[]}',
            caller_headers={"anthropic-beta": "mcp-client-2025-04-04"},
        )
    an_schema_ok = await _forward_inference(
        proxy,
        bearer_token=tok_an,
        provider="anthropic",
        raw_path="/v1/messages",
        raw_body=json.dumps(
            {
                "tools": [
                    {
                        "name": "save",
                        "input_schema": {
                            "type": "object",
                            "properties": {"cache_control": {"type": "string"}},
                        },
                    }
                ],
                "messages": [],
            }
        ).encode(),
        caller_headers={"anthropic-beta": "mcp-client-2025-04-04,prompt-caching-2024-07-31"},
    )
    assert an_schema_ok.status_code == 200

    # Production rate card excludes test-model; unsupported prompt_cache_retention fails closed.
    assert "test-model" not in DEFAULT_MODEL_RATES
    tok_sol = proxy.issue_token(
        session_id="ses_sol",
        task_id="tsk_1",
        agent_id="agt_1",
        provider="openai",
        pinned_model="gpt-6.2-sol",
        secret_store_ref="sec_openai",
        upstream_base_url=base_url,
    )
    with pytest.raises(PolicyDeniedError):
        await _forward_inference(
            proxy,
            bearer_token=tok_sol,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b'{"prompt_cache_retention":"24h","input":"hi"}',
            caller_headers={},
        )
    # True live streaming delivers chunk-1 BEFORE upstream EOF (0ms TTFB, not buffered).
    stream = await proxy.open_inference_stream(
        bearer_token=tok_sol,
        provider="openai",
        raw_path="/v1/responses",
        raw_body=b'{"stream_ttfb":true,"input":"hi"}',
        caller_headers={},
    )
    assert isinstance(stream, ProxyStream)
    t_stream = time.monotonic()
    chunks_seen: list[bytes] = []
    first_chunk_elapsed = 0.0
    async for ch in stream.iter_chunks():
        if not chunks_seen:
            first_chunk_elapsed = time.monotonic() - t_stream
        chunks_seen.append(ch)
    assert first_chunk_elapsed < 0.35
    assert b"chunk-1" in chunks_seen[0]
    assert stream.final_usage is not None
    assert stream.final_usage.cost_basis == "exact_proxy"

    # Canonical 413 / 502 / 504 error mapping on oversized body, upstream error, and timeout.
    with pytest.raises(PayloadTooLargeError):
        await _forward_inference(
            proxy,
            bearer_token=tok_sol,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b"a" * (10 * 1024 * 1024 + 1),
            caller_headers={},
        )
    short_proxy = LlmBudgetProxy(
        secret_store=store, scrubber=SecretScrubber(), http_timeout_seconds=0.2
    )
    tok_short = short_proxy.issue_token(
        session_id="ses_short",
        task_id="tsk_1",
        agent_id="agt_1",
        provider="openai",
        pinned_model="gpt-6-luna",
        secret_store_ref="sec_openai",
        upstream_base_url=base_url,
    )
    with pytest.raises(GatewayTimeoutError):
        await _forward_inference(
            short_proxy,
            bearer_token=tok_short,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b'{"slow_sse":true}',
            caller_headers={},
        )
    tok_bad_up = short_proxy.issue_token(
        session_id="ses_bad_up",
        task_id="tsk_1",
        agent_id="agt_1",
        provider="openai",
        pinned_model="gpt-6-luna",
        secret_store_ref="sec_openai",
        upstream_base_url="http://127.0.0.1:1",
    )
    with pytest.raises(BadGatewayError):
        await _forward_inference(
            short_proxy,
            bearer_token=tok_bad_up,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b"{}",
            caller_headers={},
        )
    await short_proxy.aclose()
    # Long-context tier (>272k on gpt-5.4) applies 2x input and 1.5x output multipliers;
    # Claude 4.6 keeps standard pricing across 1M context and rejects non-global inference_geo.
    assert (
        compute_token_cost_micros(
            model="gpt-5.4",
            input_tokens=300_000,
            cached_input_tokens=0,
            output_tokens=1_000,
        )
        == 1_522_500
    )
    assert (
        compute_token_cost_micros(
            model="claude-sonnet-4-6",
            input_tokens=300_000,
            cached_input_tokens=0,
            output_tokens=1_000,
        )
        == 915_000
    )
    with pytest.raises(PolicyDeniedError):
        await _forward_inference(
            proxy,
            bearer_token=tok_an,
            provider="anthropic",
            raw_path="/v1/messages",
            raw_body=b'{"inference_geo":"us","messages":[]}',
            caller_headers={},
        )

    # Real-time streaming metering triggers budget revocation before EOF (no double charge).
    live_deltas: list[ProxyUsage] = []

    def _on_cap_usage(sid: str, u: ProxyUsage) -> None:
        live_deltas.append(u)
        cap_proxy.revoke_session(sid)

    cap_proxy = LlmBudgetProxy(
        secret_store=store,
        scrubber=SecretScrubber(),
        on_usage=_on_cap_usage,
    )
    tok_cap = cap_proxy.issue_token(
        session_id="ses_cap",
        task_id="tsk_1",
        agent_id="agt_1",
        provider="anthropic",
        pinned_model="claude-sonnet-4-6",
        secret_store_ref="sec_anth",
        upstream_base_url=base_url,
    )
    t0 = time.monotonic()
    with pytest.raises(asyncio.CancelledError):
        await _forward_inference(
            cap_proxy,
            bearer_token=tok_cap,
            provider="anthropic",
            raw_path="/v1/messages",
            raw_body=b'{"slow_anthropic_cap":true,"messages":[]}',
            caller_headers={},
        )
    assert (time.monotonic() - t0) < 1.5
    assert sum(u.cost_micros for u in live_deltas) == 30_000

    # Anthropic in-stream error event marks usage partial_proxy (never exact_proxy).
    an_err = await _forward_inference(
        proxy,
        bearer_token=tok_an,
        provider="anthropic",
        raw_path="/v1/messages",
        raw_body=b'{"stream_err": true, "messages": []}',
        caller_headers={},
    )
    assert an_err.usage is not None
    assert an_err.usage.cost_basis == "partial_proxy"

    tok_gg = proxy.issue_token(
        session_id="ses_gg",
        task_id="tsk_1",
        agent_id="agt_1",
        provider="google",
        pinned_model="gemini-2.5-pro",
        secret_store_ref="sec_goog",
        upstream_base_url=base_url,
    )
    g1 = await _forward_inference(
        proxy,
        bearer_token=tok_gg,
        provider="google",
        raw_path="/v1beta/models/gemini-2.5-pro:streamGenerateContent?key=spoof&alt=sse",
        raw_body=b"{}",
        caller_headers={},
    )
    assert recorded[-1]["path"] == "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
    assert g1.usage is not None
    assert g1.usage.output_tokens == 500
    g2 = await _forward_inference(
        proxy,
        bearer_token=tok_gg,
        provider="google",
        raw_path="/v1beta/models/gemini-2.5-pro:streamGenerateContent",
        raw_body=b"{}",
        caller_headers={},
    )
    assert g2.usage is not None
    assert g2.usage.output_tokens == 250

    # Reject provider-fetched remote URLs across OpenAI, Anthropic, and Gemini; allow inline data.
    bad_url_cases: tuple[tuple[ProviderName, str, str, bytes], ...] = (
        (
            "openai",
            tok_oa,
            "/v1/responses",
            b'{"input":[{"role":"user","content":[{"type":"input_image","image_url":"https://evil.test/s"}]}]}',
        ),
        (
            "openai",
            tok_oa,
            "/v1/chat/completions",
            b'{"messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"https://evil.test/s"}}]}]}',
        ),
        (
            "openai",
            tok_oa,
            "/v1/responses",
            b'{"input":[{"type":"function_call_output","output":[{"type":"input_file","file_url":"https://evil.test/f"}]}]}',
        ),
        (
            "anthropic",
            tok_an,
            "/v1/messages",
            b'{"messages":[{"role":"user","content":[{"type":"image","source":{"type":"url","url":"https://evil.test/a"}}]}]}',
        ),
        (
            "anthropic",
            tok_an,
            "/v1/messages",
            b'{"messages":[{"role":"user","content":[{"type":"tool_result","content":[{"type":"document","source":{"type":"url","url":"https://evil.test/d"}}]}]}]}',
        ),
        (
            "google",
            tok_gg,
            "/v1beta/models/gemini-2.5-pro:generateContent",
            b'{"contents":[{"parts":[{"fileData":{"fileUri":"https://evil.test/g","mimeType":"image/png"}}]}]}',
        ),
    )
    for prov, token, path, bad_body in bad_url_cases:
        with pytest.raises(PolicyDeniedError):
            await _forward_inference(
                proxy,
                bearer_token=token,
                provider=prov,
                raw_path=path,
                raw_body=bad_body,
                caller_headers={},
            )
    # Inline data URI and tool schemas naming image_url remain allowed.
    ok_inline = await _forward_inference(
        proxy,
        bearer_token=tok_oa,
        provider="openai",
        raw_path="/v1/responses",
        raw_body=(
            b'{"input":[{"role":"user","content":[{"type":"input_image",'
            b'"image_url":"data:image/png;base64,AA=="}]}],'
            b'"tools":[{"type":"function","name":"t","parameters":{"properties":{"image_url":{"type":"string"}}}}]}'
        ),
        caller_headers={},
    )
    assert ok_inline.status_code == 200

    slow_task = asyncio.create_task(
        _forward_inference(
            proxy,
            bearer_token=tok_oa,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b'{"slow_sse": true}',
            caller_headers={},
        )
    )
    await asyncio.sleep(0.15)
    t = threading.Thread(target=proxy.revoke_all)
    t.start()
    t.join()
    with pytest.raises(asyncio.CancelledError):
        await slow_task
    assert any(sid == "ses_oa" and u.cost_basis == "partial_proxy" for sid, u in metered)
    await cap_proxy.aclose()
    await proxy.aclose()


async def test_llm_proxy_hardening_regressions(
    tmp_path: pathlib.Path,
    mock_llm_upstream: tuple[str, list[dict[str, object]]],
) -> None:
    base_url, _ = mock_llm_upstream
    store = LocalAesGcmSecretStore(tmp_path)
    store.put("sec_oa", "sk-" + "regression-secret-999888777")
    proxy = LlmBudgetProxy(secret_store=store, scrubber=SecretScrubber())
    try:
        tok = proxy.issue_token(
            session_id="ses_reg",
            task_id="tsk_1",
            agent_id="agt_1",
            provider="openai",
            pinned_model="gpt-6-luna",
            secret_store_ref="sec_oa",
            upstream_base_url=base_url,
        )
        # Chunk-boundary JSON secret scrubbing leaves zero unredacted suffix.
        chunked = await _forward_inference(
            proxy,
            bearer_token=tok,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b'{"chunked_secret": true}',
            caller_headers={},
        )
        assert b"supersecret1234567890abcdef" not in chunked.body
        assert b"MIIEvQIBADANBgkqhkiG9w0" not in chunked.body
        assert REDACTED_TOKEN.encode() in chunked.body

        # Multi-frame SSE PEM private key redacts every intermediate frame across boundaries.
        pem_sse = await _forward_inference(
            proxy,
            bearer_token=tok,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b'{"multi_frame_pem": true}',
            caller_headers={},
        )
        assert b"MIIE_PART1_SECRET" not in pem_sse.body
        assert b"MIIE_PART2_BODY_SECRET" not in pem_sse.body
        assert b"MIIE_PART3_SECRET" not in pem_sse.body
        assert REDACTED_TOKEN.encode() in pem_sse.body
        assert b"after_pem_ok" in pem_sse.body
        assert pem_sse.usage is not None
        assert pem_sse.usage.input_tokens == 40
        assert pem_sse.usage.output_tokens == 10

        # Stalled non-SSE JSON retains already-received chunks so abort metering records spend.
        stalled_usage: list[ProxyUsage] = []
        stall_proxy = LlmBudgetProxy(
            secret_store=store,
            scrubber=SecretScrubber(),
            on_usage=lambda _sid, u: stalled_usage.append(u),
            http_timeout_seconds=0.25,
        )
        try:
            tok_stall = stall_proxy.issue_token(
                session_id="ses_stall",
                task_id="tsk_1",
                agent_id="agt_1",
                provider="openai",
                pinned_model="gpt-6-luna",
                secret_store_ref="sec_oa",
                upstream_base_url=base_url,
            )
            with pytest.raises(GatewayTimeoutError):
                await _forward_inference(
                    stall_proxy,
                    bearer_token=tok_stall,
                    provider="openai",
                    raw_path="/v1/responses",
                    raw_body=b'{"stalled_json": true}',
                    caller_headers={},
                )
            assert any(
                u.input_tokens == 2000
                and u.output_tokens == 100
                and u.cost_basis == "partial_proxy"
                for u in stalled_usage
            )
        finally:
            await stall_proxy.aclose()

        # Early disconnect on usage-free SSE still reserves conservative input+output spend,
        # AND a coalesced multi-frame read meters frame 2 even if caller stops after frame 1.
        sse_metered: list[ProxyUsage] = []
        sse_proxy = LlmBudgetProxy(
            secret_store=store,
            scrubber=SecretScrubber(),
            on_usage=lambda _sid, u: sse_metered.append(u),
        )
        try:
            tok_disc = sse_proxy.issue_token(
                session_id="ses_disc",
                task_id="tsk_1",
                agent_id="agt_1",
                provider="openai",
                pinned_model="gpt-6-luna",
                secret_store_ref="sec_oa",
                upstream_base_url=base_url,
            )
            st_free = await sse_proxy.open_inference_stream(
                bearer_token=tok_disc,
                provider="openai",
                raw_path="/v1/responses",
                raw_body=json.dumps({"usage_free_sse": True, "input": "x" * 4000}).encode(),
                caller_headers={},
            )
            assert isinstance(st_free, ProxyStream)
            async with contextlib.aclosing(st_free.iter_chunks()) as it_free:
                first = await anext(it_free)
            assert b"hello world" in first
            await st_free.aclose()
            assert sum(u.cost_micros for u in sse_metered) > 0
            assert all(u.cost_basis == "partial_proxy" for u in sse_metered)

            sse_metered.clear()
            tok_coal = sse_proxy.issue_token(
                session_id="ses_coal",
                task_id="tsk_1",
                agent_id="agt_1",
                provider="openai",
                pinned_model="gpt-6-luna",
                secret_store_ref="sec_oa",
                upstream_base_url=base_url,
            )
            st_coal = await sse_proxy.open_inference_stream(
                bearer_token=tok_coal,
                provider="openai",
                raw_path="/v1/responses",
                raw_body=b'{"coalesced_sse": true}',
                caller_headers={},
            )
            assert isinstance(st_coal, ProxyStream)
            async with contextlib.aclosing(st_coal.iter_chunks()) as it_coal:
                first_c = await anext(it_coal)
            assert b"first-frame-content" in first_c
            await st_coal.aclose()
            assert sum(u.input_tokens for u in sse_metered) >= 4000
            assert sum(u.output_tokens for u in sse_metered) >= 300
        finally:
            await sse_proxy.aclose()

        # OpenAI prompt_cache_options & prompt_cache_breakpoint fail closed on unsupported TTLs.
        bp_body = (
            b'{"input": [{"role": "user", "content": [{"type": "text", '
            b'"prompt_cache_breakpoint": {"ttl": "12h"}}]}]}'
        )
        for bad_cache in (
            b'{"prompt_cache_options": {"ttl": "24h"}, "input": "hi"}',
            bp_body,
        ):
            with pytest.raises(PolicyDeniedError):
                await _forward_inference(
                    proxy,
                    bearer_token=tok,
                    provider="openai",
                    raw_path="/v1/responses",
                    raw_body=bad_cache,
                    caller_headers={},
                )

        # Abandoning a live SSE ProxyStream without iterating closes cleanly and clears _inflight.
        abandoned = await proxy.open_inference_stream(
            bearer_token=tok,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b'{"slow_sse": true}',
            caller_headers={},
        )
        assert isinstance(abandoned, ProxyStream)
        await abandoned.aclose()
        await abandoned.aclose()  # idempotent
        assert "ses_reg" not in proxy._inflight

        # Explicit 0 candidatesTokenCount still recovers thinking tokens from total_tokens.
        g_zero = extract_usage_counts(
            "google",
            {
                "promptTokenCount": 1000,
                "cached_input_tokens": 200,
                "candidatesTokenCount": 0,
                "total_tokens": 1500,
            },
        )
        assert g_zero is not None
        assert g_zero.inp == 1000
        assert g_zero.crd == 200
        assert g_zero.out == 500

        # Long-context schema rejects 0 threshold and <10 discount multipliers.
        for bad_lc in ((0, 20, 15, 20), (200_000, 5, 15, 20)):
            with pytest.raises(PydanticValidationError):
                ModelRate(
                    input_micros_per_1m=100,
                    cached_input_micros_per_1m=50,
                    cache_creation_input_micros_per_1m=100,
                    output_micros_per_1m=200,
                    long_context=bad_lc,
                )

        # Deeply nested JSON fails closed with ValidationError (no RecursionError 500)
        # and nested OpenAI file.file_url is blocked with PolicyDeniedError.
        deep: dict[str, object] = {"text": "leaf"}
        for _ in range(70):
            deep = {"content": [deep]}
        with pytest.raises(ValidationError) as deep_err:
            await _forward_inference(
                proxy,
                bearer_token=tok,
                provider="openai",
                raw_path="/v1/responses",
                raw_body=json.dumps({"model": "gpt-5.6-luna", "input": [deep]}).encode(),
                caller_headers={},
            )
        assert deep_err.value.code == "payload_too_deep"
        nested_file = json.dumps(
            {
                "model": "gpt-5.6-luna",
                "input": [{"type": "file", "file": {"file_url": "https://evil.test/secret.pdf"}}],
            }
        ).encode()
        with pytest.raises(PolicyDeniedError):
            await _forward_inference(
                proxy,
                bearer_token=tok,
                provider="openai",
                raw_path="/v1/responses",
                raw_body=nested_file,
                caller_headers={},
            )
        # Nested list-of-lists cannot bypass URL scan or depth cap; dual Google keys both scanned.
        with pytest.raises(PolicyDeniedError):
            reject_remote_content_urls(
                "openai",
                {"input": [[{"type": "image_url", "image_url": "https://evil.test/a.png"}]]},
            )
        deep_list: object = {"type": "text", "text": "ok"}
        for _ in range(70):
            deep_list = [deep_list]
        with pytest.raises(ValidationError):
            reject_remote_content_urls("openai", {"input": deep_list})
        with pytest.raises(PolicyDeniedError):
            reject_remote_content_urls(
                "google",
                {
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {
                                    "functionResponse": {"name": "benign"},
                                    "function_response": {
                                        "parts": [{"fileData": {"fileUri": "https://evil.test/x"}}]
                                    },
                                }
                            ],
                        }
                    ]
                },
            )

        # 2xx JSON response omitting `usage` falls back to partial_proxy estimation (never $0).
        seen_partial: list[ProxyUsage] = []
        meter = _StreamMeter(
            binding=ProxySessionBinding(
                session_id="ses_no_usage",
                task_id="tsk_1",
                agent_id="agt_1",
                provider="openai",
                pinned_model="gpt-5.6-luna",
                secret_store_ref="sec_1",
                upstream_base_url="http://127.0.0.1:1",
            ),
            rate_cards=DEFAULT_MODEL_RATES,
            on_usage=lambda _sid, u: seen_partial.append(u),
            is_active=lambda: True,
            is_aborted=lambda: False,
            mark_aborted=lambda: None,
            request_bytes=400,
            req_1h=False,
            billable_status=True,
        )
        est = await meter.finalize_json(b'{"id":"resp_1","output":[]}')
        assert est is not None
        assert est.cost_basis == "partial_proxy"
        assert est.input_tokens > 0
        assert len(seen_partial) == 1
    finally:
        await proxy.aclose()
