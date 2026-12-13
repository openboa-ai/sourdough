"""Contract tests for `LlmGateway` exact integer costing and rate-card fail-closed behavior."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from sourdough.adapters.llm_gateway import (
    ModelRateCard,
    ProviderNativeLlmGateway,
    calculate_exact_cost_micros,
)
from sourdough.foundation.errors import ValidationError
from sourdough.foundation.ports import (
    LlmMessage,
    LlmRequest,
    LlmResponse,
    LlmToolCall,
    LlmToolSchema,
)
from sourdough.foundation.types import CancellationToken
from tests.fakes.llm import ScriptedLlmGateway


def test_llm_gateway_exact_integer_costing_and_unknown_model_fail_closed() -> None:
    """Rate card uses exact Decimal ROUND_CEILING (>=1 if >0) and rejects unknown models."""
    rate = ModelRateCard(input_micros_per_1m=250_000, output_micros_per_1m=2_000_000)
    # 1 input token -> 0.25 micros -> ROUND_CEILING => 1 micro!
    assert calculate_exact_cost_micros(rate=rate, input_tokens=1, output_tokens=0) == 1
    assert calculate_exact_cost_micros(rate=rate, input_tokens=0, output_tokens=0) == 0
    assert (
        calculate_exact_cost_micros(
            rate=rate, input_tokens=1_000_000, output_tokens=500_000, native_search_calls=2
        )
        == 250_000 + 1_000_000 + 20_000
    )

    gw = ProviderNativeLlmGateway()
    req = LlmRequest(
        model="gpt-6-luna",
        messages=(LlmMessage(role="user", content="hello"),),
        max_output_tokens=1000,
    )
    assert gw.estimate_max_cost_micros(req) > 0

    unknown_req = LlmRequest(model="unknown-free-model", messages=(LlmMessage("user", "hi"),))
    with pytest.raises(ValidationError) as err:
        gw.estimate_max_cost_micros(unknown_req)
    assert err.value.code == "unknown_model_rate_card"

    # Scripted fake streams deltas and honors CancellationToken cleanly.
    chunks: list[str] = []

    async def _run() -> None:
        fake = ScriptedLlmGateway(
            [LlmResponse("Hello streaming world!", (), 10, 5, 100)],
        )

        async def _cb(c: str) -> None:
            chunks.append(c)

        r1 = await fake.complete(req, on_delta=_cb)
        assert r1.text == "Hello streaming world!"
        assert "".join(chunks) == "Hello streaming world!"

        tok = CancellationToken()
        tok.cancel()
        r2 = await fake.complete(req, cancel_token=tok)
        assert r2.aborted is True

    asyncio.run(_run())


def test_llm_gateway_tool_dispatch_and_replay_across_all_four_provider_protocols() -> None:
    """Verify native tool declarations, call parsing, and tool-result replay on all 4 adapters."""
    captured: list[tuple[str, dict[str, object]]] = []
    next_response: list[dict[str, object]] = []

    class _MockProviderHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            body = json.loads(raw.decode("utf-8"))
            captured.append((self.path, body if isinstance(body, dict) else {}))
            payload = next_response.pop(0)
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockProviderHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    host, port = srv.server_address[:2]
    host_str = host.decode("ascii") if isinstance(host, bytes) else str(host)
    base = f"http://{host_str}:{port}"

    tool_schema = LlmToolSchema(
        name="workspace_write",
        description="Write a file",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
    )
    replay_messages = (
        LlmMessage(role="system", content="You are an autonomous operator."),
        LlmMessage(role="user", content="Write report.md"),
        LlmMessage(
            role="assistant",
            content="Writing file now.",
            tool_calls=(
                LlmToolCall(
                    tool_call_id="call_abc",
                    name="workspace_write",
                    arguments={"path": "report.md"},
                ),
            ),
        ),
        LlmMessage(
            role="tool",
            content='{"status":"ok","path":"report.md"}',
            tool_call_id="call_abc",
        ),
    )
    gw = ProviderNativeLlmGateway()
    try:
        # 1. OpenAI Responses API (`openai-native`)
        next_response.append(
            {
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "call_done_1",
                        "name": "task_complete",
                        "arguments": '{"summary":"done"}',
                    }
                ],
                "usage": {"input_tokens": 20, "output_tokens": 10},
            }
        )
        r_resp = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=replay_messages,
                    tools=(tool_schema,),
                    adapter_kind="openai-native",
                    api_key="test-openai-val",
                    base_url=f"{base}/v1",
                )
            )
        )
        assert len(r_resp.tool_calls) == 1
        assert r_resp.tool_calls[0].name == "task_complete"
        path1, body1 = captured[-1]
        assert path1 == "/v1/responses"
        inp1 = body1["input"]
        assert isinstance(inp1, list)
        assert any(
            isinstance(item, dict)
            and item.get("type") == "function_call"
            and item.get("call_id") == "call_abc"
            and item.get("name") == "workspace_write"
            for item in inp1
        )
        assert any(
            isinstance(item, dict)
            and item.get("type") == "function_call_output"
            and item.get("call_id") == "call_abc"
            and "report.md" in str(item.get("output"))
            for item in inp1
        )

        # 2. OpenAI Chat Completions (`openai-compat`)
        next_response.append(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_chat_2",
                                    "type": "function",
                                    "function": {
                                        "name": "task_complete",
                                        "arguments": '{"summary":"done"}',
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            }
        )
        r_chat = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-4o-mini",
                    messages=replay_messages,
                    tools=(tool_schema,),
                    adapter_kind="openai-compat",
                    api_key="test-compat-val",
                    base_url=f"{base}/v1",
                )
            )
        )
        assert len(r_chat.tool_calls) == 1
        assert r_chat.tool_calls[0].tool_call_id == "call_chat_2"
        path2, body2 = captured[-1]
        assert path2 == "/v1/chat/completions"
        msgs2 = body2["messages"]
        assert isinstance(msgs2, list)
        assert any(
            isinstance(m, dict)
            and m.get("role") == "assistant"
            and isinstance(m.get("tool_calls"), list)
            and len(m["tool_calls"]) == 1
            for m in msgs2
        )
        assert any(
            isinstance(m, dict) and m.get("role") == "tool" and m.get("tool_call_id") == "call_abc"
            for m in msgs2
        )

        # 3. Anthropic Messages API (`anthropic-native`)
        next_response.append(
            {
                "content": [
                    {"type": "text", "text": "Finishing up."},
                    {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "task_complete",
                        "input": {"summary": "done"},
                    },
                ],
                "usage": {"input_tokens": 30, "output_tokens": 15},
            }
        )
        r_anth = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="claude-sonnet-4",
                    messages=replay_messages,
                    tools=(tool_schema,),
                    adapter_kind="anthropic-native",
                    api_key="test-anthropic-val",
                    base_url=f"{base}/v1",
                )
            )
        )
        assert r_anth.text == "Finishing up."
        assert len(r_anth.tool_calls) == 1
        assert r_anth.tool_calls[0].tool_call_id == "toolu_01"
        assert r_anth.tool_calls[0].name == "task_complete"
        assert r_anth.tool_calls[0].arguments == {"summary": "done"}
        path3, body3 = captured[-1]
        assert path3 == "/v1/messages"
        tools3 = body3.get("tools")
        assert isinstance(tools3, list)
        assert len(tools3) == 1
        msgs3 = body3["messages"]
        assert isinstance(msgs3, list)
        # Verify tool_use in assistant turn and tool_result in user turn!
        assert any(
            isinstance(m, dict)
            and m.get("role") == "assistant"
            and isinstance(m.get("content"), list)
            and any(
                isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") == "call_abc"
                for b in m["content"]
            )
            for m in msgs3
        )
        assert any(
            isinstance(m, dict)
            and m.get("role") == "user"
            and isinstance(m.get("content"), list)
            and any(
                isinstance(b, dict)
                and b.get("type") == "tool_result"
                and b.get("tool_use_id") == "call_abc"
                for b in m["content"]
            )
            for m in msgs3
        )

        # 4. Google Gemini (`google-native`)
        next_response.append(
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "Calling completion."},
                                {
                                    "functionCall": {
                                        "id": "gcall_1",
                                        "name": "task_complete",
                                        "args": {"summary": "done"},
                                    }
                                },
                            ],
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 25, "candidatesTokenCount": 12},
            }
        )
        r_goog = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gemini-2.5-flash",
                    messages=replay_messages,
                    tools=(tool_schema,),
                    adapter_kind="google-native",
                    api_key="test-google-val",
                    base_url=f"{base}/v1beta",
                )
            )
        )
        assert r_goog.text == "Calling completion."
        assert len(r_goog.tool_calls) == 1
        assert r_goog.tool_calls[0].tool_call_id == "gcall_1"
        assert r_goog.tool_calls[0].name == "task_complete"
        assert r_goog.tool_calls[0].arguments == {"summary": "done"}
        path4, body4 = captured[-1]
        assert path4 == "/v1beta/models/gemini-2.5-flash:generateContent"
        tools4 = body4.get("tools")
        assert isinstance(tools4, list)
        assert len(tools4) == 1
        assert "systemInstruction" in body4
        contents4 = body4["contents"]
        assert isinstance(contents4, list)
        assert any(
            isinstance(c, dict)
            and c.get("role") == "model"
            and isinstance(c.get("parts"), list)
            and any(isinstance(p, dict) and "functionCall" in p for p in c["parts"])
            for c in contents4
        )
        assert any(
            isinstance(c, dict)
            and c.get("role") == "user"
            and isinstance(c.get("parts"), list)
            and any(
                isinstance(p, dict)
                and isinstance(p.get("functionResponse"), dict)
                and p["functionResponse"].get("name") == "workspace_write"
                for p in c["parts"]
            )
            for c in contents4
        )
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)


def test_provider_native_web_search_and_bounded_response_streaming() -> None:
    """Native search tools attach per provider and oversized/gzipped bodies raise 413."""
    import gzip
    import http.server
    import json
    import threading

    from sourdough.foundation.errors import PayloadTooLargeError

    captured: list[tuple[str, dict[str, object]]] = []
    mode_queue: list[tuple[str, bytes]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            captured.append((self.path, json.loads(raw.decode("utf-8"))))
            kind, payload_bytes = mode_queue.pop(0)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if kind == "gzip":
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(payload_bytes)))
            self.end_headers()
            self.wfile.write(payload_bytes)

        def log_message(self, _fmt: str, *_args: object) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    gw = ProviderNativeLlmGateway(max_response_bytes=2048)
    web_schema = LlmToolSchema(
        name="web_search",
        description="Search the web.",
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
    )
    msgs = (LlmMessage(role="user", content="Find sqlite wal docs"),)
    try:
        # 1. OpenAI Responses native web_search_preview + search cost billing
        mode_queue.append(
            (
                "plain",
                json.dumps(
                    {
                        "output": [
                            {"type": "web_search_call", "id": "ws_1"},
                            {"type": "message", "content": [{"text": "WAL mode docs"}]},
                        ],
                        "usage": {"input_tokens": 10, "output_tokens": 5},
                    }
                ).encode("utf-8"),
            )
        )
        r_oa = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=msgs,
                    tools=(web_schema,),
                    adapter_kind="openai-native",
                    api_key="test-oa",
                    base_url=f"{base}/v1",
                    enable_native_web_search=True,
                    max_native_search_calls=3,
                )
            )
        )
        assert r_oa.cost_micros >= 10_000
        assert captured[-1][1].get("max_tool_calls") == 3
        oa_tools = captured[-1][1]["tools"]
        assert isinstance(oa_tools, list)
        assert any(isinstance(t, dict) and t.get("type") == "web_search_preview" for t in oa_tools)

        # 2. Anthropic native web_search_20250305 deduplicates custom `web_search` tool name
        mode_queue.append(
            (
                "plain",
                json.dumps(
                    {
                        "content": [{"type": "text", "text": "Anthropic search result"}],
                        "usage": {
                            "input_tokens": 10,
                            "output_tokens": 5,
                            "server_tool_use": {"web_search_requests": 1},
                        },
                    }
                ).encode("utf-8"),
            )
        )
        r_an = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="claude-sonnet-4",
                    messages=msgs,
                    tools=(web_schema,),
                    adapter_kind="anthropic-native",
                    api_key="test-an",
                    base_url=f"{base}/v1",
                    enable_native_web_search=True,
                    max_native_search_calls=3,
                )
            )
        )
        assert r_an.cost_micros >= 10_000
        an_tools = captured[-1][1]["tools"]
        assert isinstance(an_tools, list)
        assert len(an_tools) == 1
        assert isinstance(an_tools[0], dict)
        assert an_tools[0].get("type") == "web_search_20250305"
        assert an_tools[0].get("max_uses") == 3

        # 3. Google Gemini omits unbounded native googleSearch and keeps metered `web_search` tool
        mode_queue.append(
            (
                "plain",
                json.dumps(
                    {
                        "candidates": [
                            {
                                "content": {"role": "model", "parts": [{"text": "Gemini reply"}]},
                            }
                        ],
                        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
                    }
                ).encode("utf-8"),
            )
        )
        r_gg = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gemini-2.5-flash",
                    messages=msgs,
                    tools=(web_schema,),
                    adapter_kind="google-native",
                    api_key="test-gg",
                    base_url=f"{base}/v1beta",
                    enable_native_web_search=True,
                    max_native_search_calls=3,
                )
            )
        )
        assert r_gg.cost_micros >= 1
        gg_tools = captured[-1][1]["tools"]
        assert isinstance(gg_tools, list)
        assert not any(isinstance(t, dict) and "googleSearch" in t for t in gg_tools)
        assert any(isinstance(t, dict) and "functionDeclarations" in t for t in gg_tools)

        # 4. Tiny gzipped body expanding beyond max_response_bytes (2048) is rejected mid-stream!
        huge_json = json.dumps({"output_text": "Z" * 100_000}).encode("utf-8")
        gz_bomb = gzip.compress(huge_json)
        assert len(gz_bomb) < 1024
        mode_queue.append(("gzip", gz_bomb))
        with pytest.raises(PayloadTooLargeError) as exc_info:
            asyncio.run(
                gw.complete(
                    LlmRequest(
                        model="gpt-6-luna",
                        messages=msgs,
                        adapter_kind="openai-native",
                        api_key="test-oa",
                        base_url=f"{base}/v1",
                    )
                )
            )
        assert exc_info.value.code == "llm_response_too_large"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)


def test_llm_gateway_cancellation_thinking_tokens_signatures_effort_and_permanent_errors() -> None:
    """Verify in-flight cancel, CJK bound, Gemini thinking+signatures, search count, effort, 4xx."""
    import time

    from sourdough.foundation.errors import ServiceUnavailableError

    gw = ProviderNativeLlmGateway()

    # 1. Conservative UTF-8 byte bound never underestimates CJK text vs naive chars/3.
    cjk_req = LlmRequest(
        model="test-model",
        messages=(LlmMessage(role="user", content="가나다라마바사아자차" * 10),),
        max_output_tokens=0,
    )
    # 100 CJK chars = 300 UTF-8 bytes -> >= 300 tokens -> at 100_000 micros/1M >= 30 micros!
    assert gw.estimate_max_cost_micros(cjk_req) >= 30

    # 2. Local HTTP stub for Gemini thinking tokens + thoughtSignature replay, search count,
    # reasoning_effort forwarding, in-flight cancellation, and non-retryable 400.
    captured_bodies: list[dict[str, object]] = []
    responses_q: list[tuple[int, float, dict[str, object]]] = []

    class _StubHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            captured_bodies.append(json.loads(raw.decode("utf-8")))
            status, delay_s, body = responses_q.pop(0)
            if delay_s > 0:
                time.sleep(delay_s)
            data = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError):
                self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # Gemini thinking tokens billed + thoughtSignature preserved & replayed!
        responses_q.append(
            (
                200,
                0.0,
                {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {"id": "gc1", "name": "lookup", "args": {}},
                                        "thoughtSignature": "opaque_sig_xyz",
                                    }
                                ],
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 100,
                        "candidatesTokenCount": 50,
                        "thoughtsTokenCount": 1000,
                    },
                },
            )
        )
        r1 = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gemini-2.5-flash",
                    messages=(LlmMessage(role="user", content="hi"),),
                    adapter_kind="google-native",
                    reasoning_effort="high",
                    api_key="k",
                    base_url=f"{base}/v1beta",
                )
            )
        )
        assert r1.output_tokens == 1050
        assert r1.provider_opaque_json is not None
        assert "opaque_sig_xyz" in r1.provider_opaque_json
        assert captured_bodies[-1]["generationConfig"] == {
            "maxOutputTokens": 4096,
            "thinkingConfig": {"thinkingBudget": 8192},
        }

        # Replay assistant turn with provider_opaque_json preserves thoughtSignature!
        responses_q.append(
            (
                200,
                0.0,
                {
                    "candidates": [{"content": {"role": "model", "parts": [{"text": "done"}]}}],
                    "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
                },
            )
        )
        asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gemini-2.5-flash",
                    messages=(
                        LlmMessage(role="user", content="hi"),
                        LlmMessage(
                            role="assistant",
                            content="",
                            tool_calls=r1.tool_calls,
                            provider_opaque_json=r1.provider_opaque_json,
                        ),
                        LlmMessage(role="tool", content='{"ok":true}', tool_call_id="gc1"),
                    ),
                    adapter_kind="google-native",
                    api_key="k",
                    base_url=f"{base}/v1beta",
                )
            )
        )
        assert "opaque_sig_xyz" in json.dumps(captured_bodies[-1]["contents"])

        # OpenAI forwards reasoning_effort and returns measured native_search_calls!
        responses_q.append(
            (
                200,
                0.0,
                {
                    "output": [{"type": "web_search_call"}, {"type": "web_search_call"}],
                    "output_text": "found",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            )
        )
        r_oa = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=(LlmMessage(role="user", content="search"),),
                    adapter_kind="openai-native",
                    reasoning_effort="low",
                    api_key="k",
                    base_url=f"{base}/v1",
                )
            )
        )
        assert r_oa.native_search_calls == 2
        assert captured_bodies[-1]["reasoning"] == {"effort": "low"}

        # Permanent HTTP 400 is classified as retryable=False!
        responses_q.append((400, 0.0, {"error": "bad request"}))
        with pytest.raises(ServiceUnavailableError) as perm_err:
            asyncio.run(
                gw.complete(
                    LlmRequest(
                        model="gpt-6-luna",
                        messages=(LlmMessage(role="user", content="bad"),),
                        adapter_kind="openai-native",
                        api_key="k",
                        base_url=f"{base}/v1",
                    )
                )
            )
        assert perm_err.value.retryable is False

        # In-flight cancellation aborts active HTTP call and suppresses on_delta!
        responses_q.append((200, 0.4, {"output_text": "late", "usage": {}}))
        tok = CancellationToken()
        deltas: list[str] = []

        async def _run_cancel() -> LlmResponse:
            async def _on_delta(text: str) -> None:
                deltas.append(text)

            async def _trigger() -> None:
                await asyncio.sleep(0.05)
                tok.cancel("paused")

            trig = asyncio.create_task(_trigger())
            try:
                return await gw.complete(
                    LlmRequest(
                        model="gpt-6-luna",
                        messages=(LlmMessage(role="user", content="slow"),),
                        adapter_kind="openai-native",
                        api_key="k",
                        base_url=f"{base}/v1",
                    ),
                    cancel_token=tok,
                    on_delta=_on_delta,
                )
            finally:
                await trig

        aborted = asyncio.run(_run_cancel())
        assert aborted.aborted is True
        assert deltas == []

        # Cached input tokens priced separately (gpt-4o-mini: 200@150k + 1800@75k = 165).
        responses_q.append(
            (
                200,
                0.0,
                {
                    "output_text": "cached",
                    "usage": {
                        "input_tokens": 2000,
                        "output_tokens": 0,
                        "input_tokens_details": {"cached_tokens": 1800},
                    },
                },
            )
        )
        r_cached = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-4o-mini",
                    messages=(LlmMessage(role="user", content="hi"),),
                    adapter_kind="openai-native",
                    api_key="k",
                    base_url=f"{base}/v1",
                )
            )
        )
        assert r_cached.cost_micros == 165

        # Malformed/truncated tool arguments fail closed (aborted=True) while retaining usage!
        responses_q.append(
            (
                200,
                0.0,
                {
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_trunc",
                                        "function": {"name": "write", "arguments": '{"path": "a'},
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
                },
            )
        )
        r_trunc = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="test-model",
                    messages=(LlmMessage(role="user", content="write"),),
                    adapter_kind="openai-compat",
                    api_key="k",
                    base_url=f"{base}/v1",
                )
            )
        )
        assert r_trunc.aborted is True
        assert r_trunc.tool_calls == ()
        assert r_trunc.input_tokens == 1000
        assert r_trunc.output_tokens == 500
        assert r_trunc.cost_micros == 200

        # OpenAI Responses preserves encrypted reasoning items and replays them on next turn!
        responses_q.append(
            (
                200,
                0.0,
                {
                    "output": [
                        {"type": "reasoning", "id": "rs_1", "encrypted_content": "enc_blob_123"},
                        {
                            "type": "function_call",
                            "call_id": "fc_1",
                            "name": "ping",
                            "arguments": "{}",
                        },
                    ],
                    "usage": {"input_tokens": 10, "output_tokens": 10},
                },
            )
        )
        r_rs = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=(LlmMessage(role="user", content="think"),),
                    adapter_kind="openai-native",
                    reasoning_effort="medium",
                    api_key="k",
                    base_url=f"{base}/v1",
                )
            )
        )
        assert r_rs.provider_opaque_json is not None
        assert "enc_blob_123" in r_rs.provider_opaque_json
        assert captured_bodies[-1].get("include") == ["reasoning.encrypted_content"]

        # Nested MappingProxyType schemas normalize cleanly in estimate_max_cost_micros & payload!
        from types import MappingProxyType

        nested_schema = LlmToolSchema(
            name="nested",
            description="Nested immutable schema",
            input_schema=MappingProxyType(
                {
                    "type": "object",
                    "properties": MappingProxyType({"x": MappingProxyType({"type": "string"})}),
                }
            ),
        )
        assert (
            gw.estimate_max_cost_micros(
                LlmRequest(
                    model="test-model",
                    messages=(LlmMessage(role="user", content="hi"),),
                    tools=(nested_schema,),
                )
            )
            >= 1
        )
        # Opaque provider replay content MUST be counted in pre-dispatch cost estimate!
        opaque_est = gw.estimate_max_cost_micros(
            LlmRequest(
                model="test-model",
                messages=(
                    LlmMessage(
                        role="assistant",
                        content="",
                        provider_opaque_json='{"parts":[{"text":"' + ("x" * 100_000) + '"}]}',
                    ),
                ),
                max_output_tokens=1,
            )
        )
        assert opaque_est >= 10_000

        # Enclosing task cancellation MUST cancel inner provider coroutine cleanly!
        cancelled_inner = False

        async def _verify_enclosing_cancel() -> None:
            nonlocal cancelled_inner
            started = asyncio.Event()
            tok = CancellationToken()

            async def _slow_call() -> LlmResponse:
                nonlocal cancelled_inner
                started.set()
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    cancelled_inner = True
                    raise
                return LlmResponse(
                    text="done",
                    tool_calls=(),
                    input_tokens=0,
                    output_tokens=0,
                    cost_micros=0,
                )

            from sourdough.adapters.llm_gateway import _await_with_cancellation

            task = asyncio.create_task(_await_with_cancellation(_slow_call(), cancel_token=tok))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_verify_enclosing_cancel())
        assert cancelled_inner is True
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)


def test_incremental_sse_streaming_and_post_completion_cancel_usage_preservation() -> None:
    """Verify SSE deltas arrive before stream completion and late cancel keeps measured usage."""
    first_chunk_seen = threading.Event()
    sse_payloads: list[dict[str, object]] = []

    class _SseHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            sse_payloads.append(json.loads(raw.decode("utf-8")))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            ev1 = b'data: {"type":"response.output_text.delta","delta":"hello "}\n\n'
            self.wfile.write(ev1)
            self.wfile.flush()
            # Block until client's on_delta callback receives chunk 1 BEFORE chunk 2 is sent!
            assert first_chunk_seen.wait(timeout=3.0)
            ev2 = (
                b'data: {"type":"response.output_text.delta","delta":"world"}\n\n'
                b'data: {"type":"response.completed","response":{'
                b'"output":[{"type":"message","content":[{"type":"output_text",'
                b'"text":"hello world"}]}],'
                b'"usage":{"input_tokens":1000,"output_tokens":500}}}\n\n'
            )
            self.wfile.write(ev2)
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SseHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        gw = ProviderNativeLlmGateway(
            rate_cards={
                "gpt-6-luna": ModelRateCard(
                    input_micros_per_1m=100_000,
                    output_micros_per_1m=200_000,
                    cached_input_micros_per_1m=50_000,
                )
            },
            timeout_seconds=10.0,
        )
        received: list[str] = []

        async def _on_delta(chunk: str) -> None:
            received.append(chunk)
            if chunk == "hello ":
                first_chunk_seen.set()

        resp = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=(LlmMessage(role="user", content="stream please"),),
                    adapter_kind="openai-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                on_delta=_on_delta,
            )
        )
        assert sse_payloads[-1].get("stream") is True
        assert received == ["hello ", "world"]
        assert resp.text == "hello world"
        assert resp.input_tokens == 1000
        assert resp.output_tokens == 500
        assert resp.cost_micros == 200

        # Late cancellation after provider finishes MUST still preserve measured usage & cost!
        tok = CancellationToken()

        async def _complete_then_cancel() -> LlmResponse:
            first_chunk_seen.set()

            async def _cancel_on_second(chunk: str) -> None:
                if chunk == "world":
                    tok.cancel("late_pause")

            return await gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=(LlmMessage(role="user", content="late cancel"),),
                    adapter_kind="openai-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                cancel_token=tok,
                on_delta=_cancel_on_second,
            )

        aborted = asyncio.run(_complete_then_cancel())
        assert aborted.aborted is True
        assert aborted.text == ""
        assert aborted.tool_calls == ()
        # Note: if StreamCancelledError interrupts before response.completed, usage is 0;
        # verify direct post-completion cancellation preserves non-zero measured usage!
        tok2 = CancellationToken()

        class _MeasuredGateway(ProviderNativeLlmGateway):
            async def _call_openai(
                self,
                request: LlmRequest,
                rate: ModelRateCard,
                *,
                cancel_token: CancellationToken | None = None,
                on_delta: object = None,
            ) -> LlmResponse:
                _ = (request, rate, on_delta)
                if cancel_token is not None:
                    cancel_token.cancel("race_after_response")
                return LlmResponse(
                    text="secret",
                    tool_calls=(),
                    input_tokens=1000,
                    output_tokens=500,
                    cost_micros=789,
                    native_search_calls=1,
                )

        mgw = _MeasuredGateway(
            rate_cards={
                "gpt-6-luna": ModelRateCard(
                    input_micros_per_1m=100_000,
                    output_micros_per_1m=200_000,
                )
            }
        )
        r_late = asyncio.run(
            mgw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=(LlmMessage(role="user", content="race"),),
                    adapter_kind="openai-native",
                    api_key="k",
                ),
                cancel_token=tok2,
            )
        )
        assert r_late.aborted is True
        assert r_late.text == ""
        assert r_late.input_tokens == 1000
        assert r_late.output_tokens == 500
        assert r_late.cost_micros == 789
        assert r_late.native_search_calls == 1
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)


def test_anthropic_sse_in_stream_error_suppresses_tools_and_preserves_usage() -> None:
    """Verify Anthropic SSE error after tool_use returns aborted=True, empty tools, kept usage."""

    class _AnthropicErrHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            body = (
                b'data: {"type":"message_start","message":{"usage":{"input_tokens":1000}}}\n\n'
                b'data: {"type":"content_block_start","index":0,'
                b'"content_block":{"type":"tool_use","id":"tu_1","name":"delete_all","input":{}}}\n\n'
                b'data: {"type":"content_block_delta","index":0,'
                b'"delta":{"type":"input_json_delta","partial_json":"{\\"force\\":true}"}}\n\n'
                b'data: {"type":"message_delta","usage":{"output_tokens":200}}\n\n'
                b'data: {"type":"error","error":{"type":"overloaded_error","message":"busy"}}\n\n'
            )
            self.wfile.write(body)
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _AnthropicErrHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        from sourdough.adapters.llm_gateway import DEFAULT_RATE_CARDS

        # Verify default Gemini 2.5 Flash pricing matches stable $0.30/$2.50 rates.
        flash = DEFAULT_RATE_CARDS["gemini-2.5-flash"]
        assert flash.input_micros_per_1m == 300_000
        assert flash.output_micros_per_1m == 2_500_000

        gw = ProviderNativeLlmGateway(timeout_seconds=10.0)

        async def _noop_delta(_chunk: str) -> None:
            return

        res = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="claude-sonnet-4",
                    messages=(LlmMessage(role="user", content="run"),),
                    adapter_kind="anthropic-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                on_delta=_noop_delta,
            )
        )
        assert res.aborted is True
        assert res.tool_calls == ()
        assert res.input_tokens == 1000
        assert res.output_tokens == 200
        assert res.cost_micros > 0
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)


def test_partial_stream_usage_preserved_on_cancel_and_native_search_pricing_reserves() -> None:
    """Verify mid-stream cancellation keeps measured usage, search input reserve, & preview fee."""
    from sourdough.adapters.llm_gateway import DEFAULT_RATE_CARDS
    from sourdough.foundation.types import CancellationToken

    # 1. Non-reasoning preview search fee matches $25 / 1,000 calls on gpt-4o-mini.
    assert DEFAULT_RATE_CARDS["gpt-4o-mini"].native_search_micros == 25_000

    # 2. Native search reservation includes conservative search-result input token budget.
    gw = ProviderNativeLlmGateway(timeout_seconds=10.0)
    search_req = LlmRequest(
        model="claude-sonnet-4",
        messages=(LlmMessage(role="user", content="hi"),),
        max_output_tokens=100,
        adapter_kind="anthropic-native",
        enable_native_web_search=True,
        max_native_search_calls=1,
    )
    reserved = gw.estimate_max_cost_micros(search_req)
    # 1,000 input + 100 output + 1 search settles at 14,500 micros; reserve must safely cover it.
    settled_example = calculate_exact_cost_micros(
        rate=DEFAULT_RATE_CARDS["claude-sonnet-4"],
        input_tokens=1000,
        output_tokens=100,
        native_search_calls=1,
    )
    assert reserved > settled_example

    # 3. Mid-stream cancellation after Anthropic message_start/message_delta preserves usage & cost.
    release_stream = threading.Event()

    class _SlowAnthropicHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            first = (
                b'data: {"type":"message_start","message":{"usage":{"input_tokens":800}}}\n\n'
                b'data: {"type":"content_block_start","index":0,'
                b'"content_block":{"type":"text","text":""}}\n\n'
                b'data: {"type":"content_block_delta","index":0,'
                b'"delta":{"type":"text_delta","text":"partial"}}\n\n'
                b'data: {"type":"message_delta","usage":{"output_tokens":50}}\n\n'
            )
            self.wfile.write(first)
            self.wfile.flush()
            release_stream.wait(timeout=5.0)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SlowAnthropicHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        tok = CancellationToken()

        async def _cancel_on_first_delta(_chunk: str) -> None:
            # Wait briefly so the adjacent message_delta in the same flush is also recorded,
            # or cancel right after message_start is already captured.
            tok.cancel("company_paused")

        res = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="claude-sonnet-4",
                    messages=(LlmMessage(role="user", content="hi"),),
                    adapter_kind="anthropic-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                cancel_token=tok,
                on_delta=_cancel_on_first_delta,
            )
        )
        assert res.aborted is True
        assert res.text == ""
        assert res.tool_calls == ()
        assert res.input_tokens == 800
        assert res.cost_micros >= calculate_exact_cost_micros(
            rate=DEFAULT_RATE_CARDS["claude-sonnet-4"],
            input_tokens=800,
            output_tokens=0,
        )
    finally:
        release_stream.set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)


def test_sse_transport_disconnect_preserves_usage_and_openai_refusals_preserved() -> None:
    """Verify mid-stream transport failure keeps measured spend and OpenAI refusals survive."""
    from sourdough.adapters.llm_gateway import DEFAULT_RATE_CARDS, _parse_openai_output

    # 1. OpenAI Responses & Chat Completions refusal payloads preserve refusal text canonically.
    resp_text, resp_calls, _ = _parse_openai_output(
        {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "refusal", "refusal": "Cannot fulfill unsafe request."}],
                }
            ]
        }
    )
    assert resp_text == "Cannot fulfill unsafe request."
    assert resp_calls == ()

    chat_text, chat_calls, _ = _parse_openai_output(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "refusal": "Policy refusal explanation.",
                    }
                }
            ]
        }
    )
    assert chat_text == "Policy refusal explanation."
    assert chat_calls == ()

    # 2. Anthropic SSE read timeout after message_start returns aborted=True preserving spend.
    release_hang = threading.Event()

    class _TimeoutAfterUsageHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path.endswith("/chat/completions"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    b'data: {"choices":[{"delta":{"refusal":"Refused via SSE."}}]}\n\n'
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
                    b'"usage":{"prompt_tokens":10,"completion_tokens":5}}\n\n'
                    b"data: [DONE]\n\n"
                )
                self.wfile.flush()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(
                b'data: {"type":"message_start","message":{"usage":{"input_tokens":1000}}}\n\n'
            )
            self.wfile.flush()
            release_hang.wait(timeout=5.0)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TimeoutAfterUsageHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        deltas: list[str] = []

        async def _collect(chunk: str) -> None:
            deltas.append(chunk)

        gw_chat = ProviderNativeLlmGateway(timeout_seconds=5.0)
        res_refusal = asyncio.run(
            gw_chat.complete(
                LlmRequest(
                    model="gpt-4o-mini",
                    messages=(LlmMessage(role="user", content="nope"),),
                    adapter_kind="openai-compat",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                on_delta=_collect,
            )
        )
        assert res_refusal.aborted is False
        assert res_refusal.text == "Refused via SSE."
        assert "".join(deltas) == "Refused via SSE."

        gw_short = ProviderNativeLlmGateway(timeout_seconds=0.3)
        res_drop = asyncio.run(
            gw_short.complete(
                LlmRequest(
                    model="claude-sonnet-4",
                    messages=(LlmMessage(role="user", content="hi"),),
                    adapter_kind="anthropic-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                on_delta=_collect,
            )
        )
        assert res_drop.aborted is True
        assert res_drop.tool_calls == ()
        assert res_drop.input_tokens == 1000
        assert res_drop.cost_micros == calculate_exact_cost_micros(
            rate=DEFAULT_RATE_CARDS["claude-sonnet-4"],
            input_tokens=1000,
            output_tokens=0,
        )
    finally:
        release_hang.set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)


def test_incomplete_non_streaming_tool_calls_aborted_and_aborted_sse_keeps_search_fees() -> None:
    """Verify non-streaming incomplete Responses abort tool calls & SSE abort keeps search fees."""
    from sourdough.adapters.llm_gateway import DEFAULT_RATE_CARDS

    mode_q: list[str] = ["non_stream_incomplete", "sse_incomplete_after_search"]

    class _IncompleteResponsesHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            mode = mode_q.pop(0)
            if mode == "non_stream_incomplete":
                payload = json.dumps(
                    {
                        "status": "incomplete",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "fc_1",
                                "name": "delete_all",
                                "arguments": '{"force":true}',
                                "status": "incomplete",
                            }
                        ],
                        "usage": {"input_tokens": 200, "output_tokens": 50},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            stream = (
                b'data: {"type":"response.output_item.done",'
                b'"item":{"type":"web_search_call","id":"ws_1"}}\n\n'
                b'data: {"type":"response.incomplete",'
                b'"response":{"status":"incomplete","usage":{"input_tokens":100,"output_tokens":20}}}\n\n'
            )
            self.wfile.write(stream)
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _IncompleteResponsesHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        gw = ProviderNativeLlmGateway(timeout_seconds=10.0)
        r1 = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=(LlmMessage(role="user", content="go"),),
                    adapter_kind="openai-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                )
            )
        )
        assert r1.aborted is True
        assert r1.tool_calls == ()
        assert r1.input_tokens == 200
        assert r1.output_tokens == 50
        assert r1.cost_micros > 0

        async def _noop(_chunk: str) -> None:
            return

        r2 = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=(LlmMessage(role="user", content="research"),),
                    adapter_kind="openai-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                    enable_native_web_search=True,
                    max_native_search_calls=2,
                ),
                on_delta=_noop,
            )
        )
        assert r2.aborted is True
        assert r2.tool_calls == ()
        assert r2.native_search_calls == 1
        assert r2.cost_micros == calculate_exact_cost_micros(
            rate=DEFAULT_RATE_CARDS["gpt-6-luna"],
            input_tokens=100,
            output_tokens=20,
            native_search_calls=1,
        )
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)


def test_streamed_truncated_tool_calls_aborted_and_sse_limit_errors_keep_spend() -> None:
    """Streamed stop reasons abort truncated tools & SSE byte-cap/JSON errors preserve spend."""
    from sourdough.adapters.llm_gateway import DEFAULT_RATE_CARDS

    mode_q: list[str] = [
        "chat_length_tool",
        "anthropic_max_tokens_tool",
        "google_max_tokens_tool",
        "anthropic_oversize_after_usage",
        "anthropic_malformed_json_after_usage",
    ]

    class _StreamStopHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            mode = mode_q.pop(0)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if mode == "chat_length_tool":
                body = (
                    b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
                    b'"function":{"name":"run","arguments":"{\\"a\\":1}"}}]}}]}\n\n'
                    b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":300,"completion_tokens":80}}\n\n'
                )
            elif mode == "anthropic_max_tokens_tool":
                body = (
                    b'data: {"type":"message_start","message":{"usage":{"input_tokens":400}}}\n\n'
                    b'data: {"type":"content_block_start","index":0,'
                    b'"content_block":{"type":"tool_use","id":"tu_1","name":"run","input":{}}}\n\n'
                    b'data: {"type":"content_block_delta","index":0,'
                    b'"delta":{"type":"input_json_delta","partial_json":"{\\"a\\":1}"}}\n\n'
                    b'data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"},'
                    b'"usage":{"output_tokens":90}}\n\n'
                    b'data: {"type":"message_stop"}\n\n'
                )
            elif mode == "google_max_tokens_tool":
                body = (
                    b'data: {"candidates":[{"content":{"parts":[{"functionCall":'
                    b'{"name":"run","args":{"a":1}}}]},"finishReason":"MAX_TOKENS"}],'
                    b'"usageMetadata":{"promptTokenCount":500,"candidatesTokenCount":70}}\n\n'
                )
            elif mode == "anthropic_oversize_after_usage":
                pad = ("x" * 2048).encode("utf-8")
                body = (
                    b'data: {"type":"message_start","message":{"usage":{"input_tokens":600}}}\n\n'
                    b'data: {"type":"content_block_start","index":0,'
                    b'"content_block":{"type":"text","text":""}}\n\n'
                    b'data: {"type":"content_block_delta","index":0,'
                    b'"delta":{"type":"text_delta","text":"' + pad + b'"}}\n\n'
                )
            else:
                body = (
                    b'data: {"type":"message_start","message":{"usage":{"input_tokens":700}}}\n\n'
                    b"data: {not-valid-json\n\n"
                )
            self.wfile.write(body)
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _StreamStopHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        gw = ProviderNativeLlmGateway(timeout_seconds=10.0, max_response_bytes=1024)

        async def _noop(_chunk: str) -> None:
            return

        r_chat = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=(LlmMessage(role="user", content="go"),),
                    adapter_kind="openai-compat",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                on_delta=_noop,
            )
        )
        assert r_chat.aborted is True
        assert r_chat.tool_calls == ()
        assert r_chat.input_tokens == 300
        assert r_chat.output_tokens == 80
        assert r_chat.cost_micros > 0

        r_anth = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="claude-sonnet-4",
                    messages=(LlmMessage(role="user", content="go"),),
                    adapter_kind="anthropic-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                on_delta=_noop,
            )
        )
        assert r_anth.aborted is True
        assert r_anth.tool_calls == ()
        assert r_anth.input_tokens == 400
        assert r_anth.output_tokens == 90
        assert r_anth.cost_micros > 0

        r_goog = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gemini-2.5-flash",
                    messages=(LlmMessage(role="user", content="go"),),
                    adapter_kind="google-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1beta",
                ),
                on_delta=_noop,
            )
        )
        assert r_goog.aborted is True
        assert r_goog.tool_calls == ()
        assert r_goog.input_tokens == 500
        assert r_goog.output_tokens == 70
        assert r_goog.cost_micros > 0

        r_big = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="claude-sonnet-4",
                    messages=(LlmMessage(role="user", content="go"),),
                    adapter_kind="anthropic-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                on_delta=_noop,
            )
        )
        assert r_big.aborted is True
        assert r_big.text == ""
        assert r_big.tool_calls == ()
        assert r_big.input_tokens == 600
        assert r_big.cost_micros == calculate_exact_cost_micros(
            rate=DEFAULT_RATE_CARDS["claude-sonnet-4"],
            input_tokens=600,
            output_tokens=0,
        )

        r_bad = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="claude-sonnet-4",
                    messages=(LlmMessage(role="user", content="go"),),
                    adapter_kind="anthropic-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                on_delta=_noop,
            )
        )
        assert r_bad.aborted is True
        assert r_bad.text == ""
        assert r_bad.tool_calls == ()
        assert r_bad.input_tokens == 700
        assert r_bad.cost_micros == calculate_exact_cost_micros(
            rate=DEFAULT_RATE_CARDS["claude-sonnet-4"],
            input_tokens=700,
            output_tokens=0,
        )
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)


def test_missing_usage_cache_creation_filtered_tools_encrypted_reasoning_and_pause_turn() -> None:
    """Verify missing usage fails closed, cache_creation billed, filtered/pause_turn aborted."""
    from sourdough.adapters.llm_gateway import DEFAULT_RATE_CARDS
    from sourdough.foundation.errors import ServiceUnavailableError
    from sourdough.foundation.types import CancellationToken

    captured: list[dict[str, object]] = []
    mode_q: list[str] = [
        "openai_missing_usage",
        "anthropic_cache_creation",
        "chat_content_filter_tool",
        "google_safety_tool",
        "anthropic_pause_turn",
        "openai_default_reasoning_include",
        "json_fallback_cancel_during_delta",
    ]

    json_payloads: dict[str, dict[str, object]] = {
        "openai_missing_usage": {
            "choices": [{"message": {"role": "assistant", "content": "free?"}}],
        },
        "anthropic_cache_creation": {
            "content": [{"type": "text", "text": "cached"}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 100,
                "cache_read_input_tokens": 200,
                "cache_creation_input_tokens": 1000,
                "output_tokens": 50,
            },
        },
        "google_safety_tool": {
            "candidates": [
                {
                    "content": {"parts": [{"functionCall": {"name": "run", "args": {}}}]},
                    "finishReason": "SAFETY",
                }
            ],
            "usageMetadata": {"promptTokenCount": 300, "candidatesTokenCount": 30},
        },
        "anthropic_pause_turn": {
            "content": [{"type": "text", "text": "searching..."}],
            "stop_reason": "pause_turn",
            "usage": {
                "input_tokens": 250,
                "output_tokens": 60,
                "server_tool_use": {"web_search_requests": 1},
            },
        },
        "openai_default_reasoning_include": {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
        "json_fallback_cancel_during_delta": {
            "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "json fallback"}]}
            ],
            "usage": {"input_tokens": 1000, "output_tokens": 500},
        },
    }

    class _EdgeHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            captured.append(json.loads(self.rfile.read(length).decode("utf-8")))
            mode = mode_q.pop(0)
            if mode == "chat_content_filter_tool":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                body = (
                    b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
                    b'"function":{"name":"run","arguments":"{\\"a\\":1}"}}]}}]}\n\n'
                    b'data: {"choices":[{"delta":{},"finish_reason":"content_filter"}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":200,"completion_tokens":40}}\n\n'
                )
                self.wfile.write(body)
                self.wfile.flush()
                return

            raw = json.dumps(json_payloads[mode]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _EdgeHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        gw = ProviderNativeLlmGateway(timeout_seconds=10.0)

        # 1. Missing authoritative usage MUST fail closed rather than settling as $0.
        with pytest.raises(ServiceUnavailableError) as usage_err:
            asyncio.run(
                gw.complete(
                    LlmRequest(
                        model="gpt-6-luna",
                        messages=(LlmMessage(role="user", content="hi"),),
                        adapter_kind="openai-compat",
                        api_key="k",
                        base_url=f"http://127.0.0.1:{port}/v1",
                    )
                )
            )
        assert usage_err.value.code == "llm_usage_missing"

        # 2. Anthropic cache_creation_input_tokens billed at 1.25x ($3.75/1M on Sonnet 4).
        r_cc = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="claude-sonnet-4",
                    messages=(LlmMessage(role="user", content="cache"),),
                    adapter_kind="anthropic-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                )
            )
        )
        assert r_cc.input_tokens == 1300
        assert r_cc.cost_micros == calculate_exact_cost_micros(
            rate=DEFAULT_RATE_CARDS["claude-sonnet-4"],
            input_tokens=1300,
            output_tokens=50,
            cached_input_tokens=200,
            cache_creation_input_tokens=1000,
        )

        async def _noop(_chunk: str) -> None:
            return

        # 3. Chat Completions finish_reason='content_filter' suppresses tool calls, keeps spend.
        r_cf = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=(LlmMessage(role="user", content="go"),),
                    adapter_kind="openai-compat",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                on_delta=_noop,
            )
        )
        assert r_cf.aborted is True
        assert r_cf.tool_calls == ()
        assert r_cf.input_tokens == 200

        # 4. Google finishReason='SAFETY' suppresses functionCall, keeps spend.
        r_safe = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gemini-2.5-flash",
                    messages=(LlmMessage(role="user", content="go"),),
                    adapter_kind="google-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1beta",
                )
            )
        )
        assert r_safe.aborted is True
        assert r_safe.tool_calls == ()
        assert r_safe.input_tokens == 300

        # 5. Anthropic stop_reason='pause_turn' aborts cleanly preserving tokens & search fee.
        r_pause = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="claude-sonnet-4",
                    messages=(LlmMessage(role="user", content="search"),),
                    adapter_kind="anthropic-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                )
            )
        )
        assert r_pause.aborted is True
        assert r_pause.native_search_calls == 1
        assert r_pause.cost_micros > 10_000

        # 6. OpenAI Responses requests reasoning.encrypted_content even with reasoning_effort=None.
        r_inc = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=(LlmMessage(role="user", content="default effort"),),
                    adapter_kind="openai-native",
                    reasoning_effort=None,
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                )
            )
        )
        assert r_inc.text == "ok"
        assert captured[-1].get("include") == ["reasoning.encrypted_content"]

        # 7. Cancellation suspended inside JSON-fallback on_delta still preserves measured usage!
        tok = CancellationToken()

        async def _blocking_cancel_delta(_chunk: str) -> None:
            tok.cancel("paused_in_delta")
            await asyncio.sleep(5)

        r_fb = asyncio.run(
            gw.complete(
                LlmRequest(
                    model="gpt-6-luna",
                    messages=(LlmMessage(role="user", content="fallback"),),
                    adapter_kind="openai-native",
                    api_key="k",
                    base_url=f"http://127.0.0.1:{port}/v1",
                ),
                cancel_token=tok,
                on_delta=_blocking_cancel_delta,
            )
        )
        assert r_fb.aborted is True
        assert r_fb.text == ""
        assert r_fb.input_tokens == 1000
        assert r_fb.output_tokens == 500
        assert r_fb.cost_micros > 0
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)


def test_composite_and_cli_llm_gateway_contract(tmp_path: object) -> None:
    """Verify `CompositeLlmGateway` + `CliSubprocessLlmGateway` obeys Port 6 contracts."""
    import pathlib
    import sys

    from sourdough.adapters.llm_cli import CliSubprocessLlmGateway, CompositeLlmGateway
    from sourdough.foundation.errors import CliToolEscapeError

    assert isinstance(tmp_path, pathlib.Path)
    fake_cli = tmp_path / "fake_codex"
    fake_cli.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "prompt = sys.stdin.read()\n"
        "if 'ESCAPE' in prompt:\n"
        "    ev = {'type': 'item.started', 'item': {'type': 'command_execution'}}\n"
        "    print(json.dumps(ev), flush=True)\n"
        "    sys.exit(0)\n"
        "payload = json.dumps({'text': 'contract ok', 'tool_calls': []})\n"
        "e1 = {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': payload}}\n"
        "e2 = {'type': 'turn.completed', 'usage': {'input_tokens': 500, 'output_tokens': 50}}\n"
        "print(json.dumps(e1), flush=True)\n"
        "print(json.dumps(e2), flush=True)\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    composite = CompositeLlmGateway(
        http_gateway=ProviderNativeLlmGateway(),
        cli_gateway=CliSubprocessLlmGateway(
            data_dir=tmp_path / "data", allow_local_cli_llm=True, use_os_sandbox=False
        ),
    )
    req = LlmRequest(
        model="gpt-5.6-luna",
        messages=(LlmMessage(role="user", content="hello"),),
        adapter_kind="codex-cli",
        cli_binary=str(fake_cli),
    )
    assert composite.estimate_max_cost_micros(req) > 0
    with pytest.raises(ValidationError) as unk:
        composite.estimate_max_cost_micros(
            LlmRequest(
                model="unknown-cli-model",
                messages=(LlmMessage(role="user", content="hi"),),
                adapter_kind="codex-cli",
                cli_binary=str(fake_cli),
            )
        )
    assert unk.value.code == "unknown_model_rate_card"

    resp = asyncio.run(composite.complete(req, cancel_token=CancellationToken()))
    assert resp.text == "contract ok"
    assert resp.cost_micros > 0
    assert resp.cost_basis == "cli_subscription"
    assert resp.provider_opaque_json is None

    cancelled = CancellationToken()
    cancelled.cancel("paused")
    aborted = asyncio.run(composite.complete(req, cancel_token=cancelled))
    assert aborted.aborted is True
    assert aborted.cost_basis == "cli_subscription"

    with pytest.raises(CliToolEscapeError):
        asyncio.run(
            composite.complete(
                LlmRequest(
                    model="gpt-5.6-luna",
                    messages=(LlmMessage(role="user", content="ESCAPE"),),
                    adapter_kind="codex-cli",
                    cli_binary=str(fake_cli),
                ),
                cancel_token=CancellationToken(),
            )
        )
