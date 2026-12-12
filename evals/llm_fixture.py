"""Loopback `$0` OpenAI-compatible HTTP fixture server for black-box Loop-1 evals."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass(frozen=True, slots=True)
class RecordedLlmCall:
    """Captured wire-level LLM HTTP request observed by the loopback fixture."""

    path: str
    model: str
    messages: tuple[dict[str, str], ...]
    tool_names: tuple[str, ...]
    raw_body: dict[str, object]


@dataclass(frozen=True, slots=True)
class ScriptedToolCall:
    """One deterministic tool invocation returned by the loopback fixture."""

    call_id: str
    name: str
    arguments: dict[str, object]


@dataclass(frozen=True, slots=True)
class ScriptedReply:
    """Deterministic LLM response returned by a scenario handler."""

    text: str = ""
    tool_calls: tuple[ScriptedToolCall, ...] = ()
    input_tokens: int = 120
    output_tokens: int = 45


type ReplyHandler = Callable[[RecordedLlmCall, int], ScriptedReply]


def _extract_messages(raw: dict[str, object]) -> tuple[dict[str, str], ...]:
    items = raw.get("input") if isinstance(raw.get("input"), list) else raw.get("messages")
    if not isinstance(items, list):
        return ()
    extracted: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type", ""))
        if item_type == "function_call_output":
            extracted.append(
                {
                    "role": "tool",
                    "content": str(item.get("output", "")),
                }
            )
        elif item_type == "function_call":
            extracted.append(
                {
                    "role": "assistant",
                    "content": str(item.get("arguments", "")),
                }
            )
        else:
            extracted.append(
                {
                    "role": str(item.get("role", "")),
                    "content": str(item.get("content") or ""),
                }
            )
    return tuple(extracted)


def _extract_tool_names(raw: dict[str, object]) -> tuple[str, ...]:
    tools = raw.get("tools")
    names: list[str] = []
    if isinstance(tools, list):
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            if isinstance(tool.get("name"), str):
                names.append(str(tool["name"]))
            elif isinstance(tool.get("function"), dict):
                fn = tool["function"]
                if isinstance(fn.get("name"), str):
                    names.append(str(fn["name"]))
    return tuple(names)


def _format_responses_payload(reply: ScriptedReply) -> dict[str, object]:
    output: list[dict[str, object]] = []
    if reply.text:
        output.append(
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": reply.text}],
            }
        )
    output.extend(
        {
            "type": "function_call",
            "call_id": tc.call_id,
            "name": tc.name,
            "arguments": json.dumps(tc.arguments, sort_keys=True),
        }
        for tc in reply.tool_calls
    )
    return {
        "id": "resp_eval_fixture",
        "output_text": reply.text,
        "output": output,
        "usage": {
            "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens,
        },
    }


def _format_chat_payload(reply: ScriptedReply) -> dict[str, object]:
    tool_calls = [
        {
            "id": tc.call_id,
            "type": "function",
            "function": {
                "name": tc.name,
                "arguments": json.dumps(tc.arguments, sort_keys=True),
            },
        }
        for tc in reply.tool_calls
    ]
    return {
        "id": "chatcmpl_eval_fixture",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": reply.text,
                    "tool_calls": tool_calls,
                },
            }
        ],
        "usage": {
            "prompt_tokens": reply.input_tokens,
            "completion_tokens": reply.output_tokens,
        },
    }


@dataclass
class LoopbackLlmFixture:
    """In-process threaded loopback HTTP server speaking OpenAI wire protocols at `$0`."""

    handler: ReplyHandler
    calls: list[RecordedLlmCall] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _server: ThreadingHTTPServer | None = None
    _thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        """Return `http://127.0.0.1:<port>/v1` for `OPENAI_BASE_URL`."""
        if self._server is None:
            raise RuntimeError("LoopbackLlmFixture has not been started.")
        host, port = self._server.server_address[:2]
        host_str = host.decode("ascii") if isinstance(host, bytes) else str(host)
        return f"http://{host_str}:{port}/v1"

    def start(self) -> None:
        """Bind ephemeral loopback port and start serving in a daemon thread."""
        fixture = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw_bytes = self.rfile.read(length) if length > 0 else b"{}"
                raw_obj = json.loads(raw_bytes.decode("utf-8"))
                body = raw_obj if isinstance(raw_obj, dict) else {}
                rec = RecordedLlmCall(
                    path=self.path,
                    model=str(body.get("model", "")),
                    messages=_extract_messages(body),
                    tool_names=_extract_tool_names(body),
                    raw_body=body,
                )
                with fixture._lock:
                    turn_index = len(fixture.calls)
                    fixture.calls.append(rec)
                reply = fixture.handler(rec, turn_index)
                payload = (
                    _format_responses_payload(reply)
                    if self.path.endswith("/responses")
                    else _format_chat_payload(reply)
                )
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Shut down loopback HTTP fixture cleanly."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
