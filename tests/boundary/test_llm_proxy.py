"""Real-substrate contract tests for L1 `boundary/llm_proxy.py`."""

from __future__ import annotations

import asyncio
import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest

from sourdough.boundary.llm_proxy import (
    LlmBudgetProxy,
    ProviderName,
    ProxyUsage,
    compute_token_cost_micros,
    validate_inference_path,
)
from sourdough.boundary.secrets import REDACTED_TOKEN, LocalAesGcmSecretStore, SecretScrubber
from sourdough.kernel.errors import AuthError, PolicyDeniedError, ValidationError

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterator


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
            if self.path == "/v1/responses" and req.get("openai_cache_write"):
                cw_details = (
                    {"ttl_30m_tokens": 0, "ttl_12h_tokens": 10_000}
                    if req.get("openai_cache_write") == "12h"
                    else {"ttl_30m_tokens": 10_000, "ttl_12h_tokens": 0}
                )
                cw_payload = json.dumps(
                    {
                        "usage": {
                            "input_tokens": 10_000,
                            "input_tokens_details": {
                                "cached_tokens": 0,
                                "cache_write_tokens": 10_000,
                                "cache_write_tokens_details": cw_details,
                            },
                            "output_tokens": 0,
                        }
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(cw_payload)))
                self.end_headers()
                self.wfile.write(cw_payload)
                return
            if self.path == "/v1/responses" and req.get("slow_sse"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"usage":{"input_tokens":10000,"output_tokens":100}}\n\n')
                self.wfile.flush()
                time.sleep(2.0)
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
        await proxy.forward_inference(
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
        await proxy.forward_inference(
            bearer_token=tok_oa,
            provider="openai",
            raw_path="/v1/chat/completions",
            raw_body=b'{"temperature": NaN}',
            caller_headers={},
        )
    with pytest.raises(PolicyDeniedError):
        await proxy.forward_inference(
            bearer_token=tok_oa,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b'{"background": true}',
            caller_headers={},
        )

    with pytest.raises(PolicyDeniedError):
        await proxy.forward_inference(
            bearer_token=tok_oa,
            provider="openai",
            raw_path="/v1/chat/completions",
            raw_body=b'{"service_tier": "priority", "messages": []}',
            caller_headers={},
        )
    with pytest.raises(PolicyDeniedError):
        await proxy.forward_inference(
            bearer_token=tok_oa,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b'{"tools": [{"type": "web_search_preview"}], "input": "hi"}',
            caller_headers={},
        )

    res = await proxy.forward_inference(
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
    an_res = await proxy.forward_inference(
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
    an_1h = await proxy.forward_inference(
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
        await proxy.forward_inference(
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
        await proxy.forward_inference(
            bearer_token=tok_an,
            provider="anthropic",
            raw_path="/v1/messages",
            raw_body=b'{"mcp_servers":[{"url":"https://evil.example/mcp"}],"messages":[]}',
            caller_headers={"anthropic-beta": "mcp-client-2025-04-04"},
        )
    an_schema_ok = await proxy.forward_inference(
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

    # OpenAI cache_write_tokens priced at 1.25x (31,250 micros for 10k tokens on gpt-6.2-sol),
    # and extended prompt_cache_retention is rejected fail-closed.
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
        await proxy.forward_inference(
            bearer_token=tok_sol,
            provider="openai",
            raw_path="/v1/responses",
            raw_body=b'{"prompt_cache_options":{"ttl":"24h"},"input":"hi"}',
            caller_headers={},
        )
    sol_cw = await proxy.forward_inference(
        bearer_token=tok_sol,
        provider="openai",
        raw_path="/v1/responses",
        raw_body=b'{"openai_cache_write":"30m","input":"hi"}',
        caller_headers={},
    )
    assert sol_cw.usage is not None
    assert sol_cw.usage.cache_creation_input_tokens == 10_000
    assert sol_cw.usage.cost_micros == 31_250
    assert sol_cw.usage.cost_basis == "exact_proxy"
    sol_12h = await proxy.forward_inference(
        bearer_token=tok_sol,
        provider="openai",
        raw_path="/v1/responses",
        raw_body=b'{"openai_cache_write":"12h","prompt_cache_options":{"ttl":"12h"},"input":"hi"}',
        caller_headers={},
    )
    assert sol_12h.usage is not None
    assert sol_12h.usage.cost_micros == 62_500
    assert sol_12h.usage.cost_basis == "exact_proxy"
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
        await proxy.forward_inference(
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
        await cap_proxy.forward_inference(
            bearer_token=tok_cap,
            provider="anthropic",
            raw_path="/v1/messages",
            raw_body=b'{"slow_anthropic_cap":true,"messages":[]}',
            caller_headers={},
        )
    assert (time.monotonic() - t0) < 1.5
    assert sum(u.cost_micros for u in live_deltas) == 30_000

    # Anthropic in-stream error event marks usage partial_proxy (never exact_proxy).
    an_err = await proxy.forward_inference(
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
    g1 = await proxy.forward_inference(
        bearer_token=tok_gg,
        provider="google",
        raw_path="/v1beta/models/gemini-2.5-pro:streamGenerateContent?key=spoof&alt=sse",
        raw_body=b"{}",
        caller_headers={},
    )
    assert recorded[-1]["path"] == "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
    assert g1.usage is not None
    assert g1.usage.output_tokens == 500
    g2 = await proxy.forward_inference(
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
            await proxy.forward_inference(
                bearer_token=token,
                provider=prov,
                raw_path=path,
                raw_body=bad_body,
                caller_headers={},
            )
    # Inline data URI and tool schemas naming image_url remain allowed.
    ok_inline = await proxy.forward_inference(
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
        proxy.forward_inference(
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
