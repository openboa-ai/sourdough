"""$0 Loopback OpenAI/Anthropic-compatible HTTP LLM fixture server (zero src/ imports)."""

from __future__ import annotations

import http.server
import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class ScriptedToolCall:
    """Single scripted tool call emitted by the loopback LLM fixture."""

    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ScriptedTurn:
    """Single deterministic LLM turn (either tool calls or assistant completion text)."""

    tool_calls: tuple[ScriptedToolCall, ...] = ()
    assistant_text: str = ""
    prompt_tokens: int = 120
    completion_tokens: int = 40


@dataclass(frozen=True, slots=True)
class RecordedLlmRequest:
    """Audit record of one HTTP request received by LoopbackLLMFixtureServer."""

    path: str
    protocol: str
    model: str
    turn_index: int
    headers: dict[str, str]
    messages: list[dict[str, Any]]


def _format_openai_response(turn: ScriptedTurn, *, model: str, turn_idx: int) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": turn.assistant_text or None}
    finish_reason = "stop"
    if turn.tool_calls:
        finish_reason = "tool_calls"
        msg["tool_calls"] = [
            {
                "id": tc.call_id,
                "type": "function",
                "function": {
                    "name": tc.name,
                    "arguments": json.dumps(tc.arguments, sort_keys=True),
                },
            }
            for tc in turn.tool_calls
        ]
    return {
        "id": f"chatcmpl-loopback-{turn_idx}",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}],
        "usage": {
            "prompt_tokens": turn.prompt_tokens,
            "completion_tokens": turn.completion_tokens,
            "total_tokens": turn.prompt_tokens + turn.completion_tokens,
        },
    }


def _format_anthropic_response(turn: ScriptedTurn, *, model: str, turn_idx: int) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = []
    if turn.assistant_text:
        blocks.append({"type": "text", "text": turn.assistant_text})
    for tc in turn.tool_calls:
        blocks.append(
            {
                "type": "tool_use",
                "id": tc.call_id,
                "name": tc.name,
                "input": dict(tc.arguments),
            }
        )
    if not blocks:
        blocks.append({"type": "text", "text": "Done."})
    return {
        "id": f"msg_loopback_{turn_idx}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": "tool_use" if turn.tool_calls else "end_turn",
        "usage": {
            "input_tokens": turn.prompt_tokens,
            "output_tokens": turn.completion_tokens,
        },
    }


class LoopbackLLMFixtureServer:
    """Deterministic 127.0.0.1:0 fixture server supporting OpenAI & Anthropic wire protocols."""

    def __init__(
        self,
        *,
        turns: Sequence[ScriptedTurn] = (),
        responder: Callable[[dict[str, Any], int], ScriptedTurn] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._turns: list[ScriptedTurn] = list(turns)
        self._responder = responder
        self._turn_cursor = 0
        self.requests: list[RecordedLlmRequest] = []
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.cost_usd = 0.0
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("LoopbackLLMFixtureServer has not been started.")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def set_script(
        self,
        *,
        turns: Sequence[ScriptedTurn] = (),
        responder: Callable[[dict[str, Any], int], ScriptedTurn] | None = None,
    ) -> None:
        """Replace scripted turns or dynamic responder and reset the cursor."""
        with self._lock:
            self._turns = list(turns)
            self._responder = responder
            self._turn_cursor = 0

    def _next_turn(
        self, payload: dict[str, Any], *, path: str, headers: dict[str, str]
    ) -> dict[str, Any]:
        protocol = "anthropic" if path.rstrip("/").endswith("/messages") else "openai"
        model = str(payload.get("model") or "loopback-fixture")
        raw_msgs = payload.get("messages")
        messages = (
            [m for m in raw_msgs if isinstance(m, dict)] if isinstance(raw_msgs, list) else []
        )
        with self._lock:
            turn_idx = self._turn_cursor
            self._turn_cursor += 1
            responder = self._responder
            if responder is not None:
                turn = responder(payload, turn_idx)
            elif turn_idx < len(self._turns):
                turn = self._turns[turn_idx]
            else:
                turn = ScriptedTurn(assistant_text="Scripted turns complete.")
            self.requests.append(
                RecordedLlmRequest(
                    path=path,
                    protocol=protocol,
                    model=model,
                    turn_index=turn_idx,
                    headers=headers,
                    messages=messages,
                )
            )
            self.total_prompt_tokens += turn.prompt_tokens
            self.total_completion_tokens += turn.completion_tokens
        if protocol == "anthropic":
            return _format_anthropic_response(turn, model=model, turn_idx=turn_idx)
        return _format_openai_response(turn, model=model, turn_idx=turn_idx)

    def start(self) -> str:
        fixture = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path.rstrip("/") == "/health":
                    self._send_json(200, {"ok": True, "cost_usd": 0.0})
                    return
                self._send_json(404, {"error": f"Unknown GET {self.path}"})

            def do_POST(self) -> None:
                clean = self.path.split("?", 1)[0].rstrip("/")
                if clean not in {"/v1/chat/completions", "/v1/messages"}:
                    self._send_json(404, {"error": f"Unsupported endpoint {clean}"})
                    return
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError as exc:
                    self._send_json(400, {"error": f"Invalid JSON: {exc}"})
                    return
                headers = {k.lower(): v for k, v in self.headers.items()}
                resp = fixture._next_turn(
                    payload if isinstance(payload, dict) else {},
                    path=clean,
                    headers=headers,
                )
                self._send_json(200, resp)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
