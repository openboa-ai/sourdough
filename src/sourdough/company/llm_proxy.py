"""Zone 2 Company LLM Inference Proxy (127.0.0.1 loopback).

Enforces Company Pause before every remote model call and injects Host CompanyVault
API keys solely inside Zone 2 so zero raw vendor keys ever enter the Agent Zone.
"""

from __future__ import annotations

import hmac
import json
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import uuid4

from ..errors import AuthorizationRefused, DomainRefused
from .vault import CompanyVault

ProviderForwarder = Callable[[dict[str, Any], str], dict[str, Any]]
RunVerifier = Callable[[str, str, str, int], bool]

_PROVIDER_VAULT_REFS: dict[str, tuple[str, ...]] = {
    "openai": ("keychain:openai_api_key", "envref:OPENAI_API_KEY"),
    "anthropic": ("keychain:anthropic_api_key", "envref:ANTHROPIC_API_KEY"),
    "gemini": ("keychain:gemini_api_key", "envref:GEMINI_API_KEY"),
}


class _LoopbackProxyServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _wire_tool_maps(
    tools: list[dict[str, Any]],
) -> tuple[dict[str, str], dict[str, str]]:
    """Map dotted Gateway action names to provider-safe wire identifiers and back."""
    orig_to_wire: dict[str, str] = {}
    wire_to_orig: dict[str, str] = {}
    for tool in tools:
        orig = str(tool.get("name") or "").strip()
        if not orig:
            continue
        wire = orig.replace(".", "__")
        orig_to_wire[orig] = wire
        wire_to_orig[wire] = orig
    return orig_to_wire, wire_to_orig


def _to_wire_name(name: str, orig_to_wire: dict[str, str]) -> str:
    return orig_to_wire.get(name, name.replace(".", "__"))


def _parse_json_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
            if isinstance(decoded, dict):
                return decoded
        except json.JSONDecodeError:
            pass
    return {}


def _serialize_openai_messages(
    messages: list[dict[str, Any]],
    orig_to_wire: dict[str, str],
) -> list[dict[str, Any]]:
    """Convert normalized shift message history into OpenAI Chat Completions wire format."""
    wire_messages: list[dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role") or "")
        if role == "assistant" and msg.get("tool_calls"):
            wire_calls: list[dict[str, Any]] = []
            for idx, tc in enumerate(msg.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                tc_id = str(tc.get("id") or f"call_{idx}")
                if tc.get("type") == "function" and isinstance(
                    tc.get("function"), dict
                ):
                    fn = tc["function"]
                    fn_name = _to_wire_name(str(fn.get("name") or ""), orig_to_wire)
                    raw_args = fn.get("arguments")
                    args_str = (
                        raw_args
                        if isinstance(raw_args, str)
                        else json.dumps(raw_args or {}, sort_keys=True)
                    )
                else:
                    fn_name = _to_wire_name(str(tc.get("name") or ""), orig_to_wire)
                    raw_args = tc.get("arguments")
                    args_str = (
                        raw_args
                        if isinstance(raw_args, str)
                        else json.dumps(
                            raw_args if raw_args is not None else {}, sort_keys=True
                        )
                    )
                wire_calls.append(
                    {
                        "id": tc_id,
                        "type": "function",
                        "function": {"name": fn_name, "arguments": args_str},
                    }
                )
            content = msg.get("content")
            wire_messages.append(
                {
                    "role": "assistant",
                    "content": content if content else None,
                    "tool_calls": wire_calls,
                }
            )
        elif role == "tool":
            wire_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(msg.get("tool_call_id") or ""),
                    "content": str(msg.get("content") or ""),
                }
            )
        else:
            wire_messages.append(
                {
                    "role": role,
                    "content": str(msg.get("content") or ""),
                }
            )
    return wire_messages


def _default_openai_forward(payload: dict[str, Any], api_key: str) -> dict[str, Any]:
    raw_tools = list(payload.get("tools") or [])
    orig_to_wire, wire_to_orig = _wire_tool_maps(raw_tools)
    wire_messages = _serialize_openai_messages(
        list(payload.get("messages") or []), orig_to_wire
    )
    req_body: dict[str, Any] = {
        "model": payload["model"],
        "messages": wire_messages,
    }
    if raw_tools:
        req_body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": _to_wire_name(str(t["name"]), orig_to_wire),
                    "description": t.get("description", ""),
                    "parameters": t.get("input_schema", {"type": "object"}),
                },
            }
            for t in raw_tools
        ]
    body = json.dumps(req_body, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60.0) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    choice = (raw.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    raw_calls = msg.get("tool_calls") or []
    tool_calls = []
    for tc in raw_calls:
        fn = tc.get("function") or {}
        wire_name = str(fn.get("name") or "")
        parsed_args = _parse_json_object(fn.get("arguments"))
        tool_calls.append(
            {
                "id": str(tc.get("id") or ""),
                "name": wire_to_orig.get(wire_name, wire_name),
                "arguments": parsed_args,
            }
        )
    usage = raw.get("usage") or {}
    prompt_details = usage.get("prompt_tokens_details") or {}
    return {
        "content": msg.get("content") or "",
        "tool_calls": tool_calls,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "cached_input_tokens": int(prompt_details.get("cached_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }


def _serialize_anthropic_messages(
    messages: list[dict[str, Any]],
    orig_to_wire: dict[str, str],
) -> tuple[str, list[dict[str, Any]]]:
    """Convert normalized shift message history into Anthropic Messages wire format."""
    system_parts: list[str] = []
    wire_messages: list[dict[str, Any]] = []
    pending_tool_results: list[dict[str, Any]] = []

    def _flush_tool_results() -> None:
        if pending_tool_results:
            wire_messages.append(
                {"role": "user", "content": list(pending_tool_results)}
            )
            pending_tool_results.clear()

    for msg in messages:
        role = str(msg.get("role") or "")
        if role == "system":
            text = str(msg.get("content") or "")
            if text:
                system_parts.append(text)
            continue
        if role == "tool":
            pending_tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": str(msg.get("tool_call_id") or ""),
                    "content": str(msg.get("content") or ""),
                }
            )
            continue
        _flush_tool_results()
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            text = str(msg.get("content") or "")
            if text:
                blocks.append({"type": "text", "text": text})
            for idx, tc in enumerate(msg.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                raw_name = str(tc.get("name") or "")
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tc.get("id") or f"toolu_{idx}"),
                        "name": _to_wire_name(raw_name, orig_to_wire),
                        "input": _parse_json_object(tc.get("arguments")),
                    }
                )
            if blocks:
                wire_messages.append({"role": "assistant", "content": blocks})
            else:
                wire_messages.append({"role": "assistant", "content": ""})
        elif role == "user":
            wire_messages.append(
                {"role": "user", "content": str(msg.get("content") or "")}
            )

    _flush_tool_results()
    return "\n\n".join(system_parts), wire_messages


def _default_anthropic_forward(payload: dict[str, Any], api_key: str) -> dict[str, Any]:
    raw_tools = list(payload.get("tools") or [])
    orig_to_wire, wire_to_orig = _wire_tool_maps(raw_tools)
    system_prompt, wire_messages = _serialize_anthropic_messages(
        list(payload.get("messages") or []), orig_to_wire
    )
    req_body: dict[str, Any] = {
        "model": payload["model"],
        "max_tokens": 2048,
        "system": system_prompt,
        "messages": wire_messages,
    }
    if raw_tools:
        req_body["tools"] = [
            {
                "name": _to_wire_name(str(t["name"]), orig_to_wire),
                "description": t.get("description", ""),
                "input_schema": t.get("input_schema", {"type": "object"}),
            }
            for t in raw_tools
        ]
    body = json.dumps(req_body, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60.0) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    blocks = raw.get("content") or []
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text_parts.append(str(block.get("text") or ""))
        elif btype == "tool_use":
            wire_name = str(block.get("name") or "")
            tool_calls.append(
                {
                    "id": str(block.get("id") or f"toolu_{uuid4().hex[:10]}"),
                    "name": wire_to_orig.get(wire_name, wire_name),
                    "arguments": _parse_json_object(block.get("input")),
                }
            )
    usage = raw.get("usage") or {}
    return {
        "content": "\n".join(text_parts),
        "tool_calls": tool_calls,
        "usage": {
            "input_tokens": int(usage.get("input_tokens") or 0),
            "cached_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
        },
    }


def _serialize_gemini_contents(
    messages: list[dict[str, Any]],
    orig_to_wire: dict[str, str],
) -> tuple[str, list[dict[str, Any]]]:
    """Convert normalized shift message history into Gemini generateContent wire format."""
    system_parts: list[str] = []
    contents: list[dict[str, Any]] = []
    pending_tool_parts: list[dict[str, Any]] = []

    def _flush_tool_parts() -> None:
        if pending_tool_parts:
            contents.append({"role": "user", "parts": list(pending_tool_parts)})
            pending_tool_parts.clear()

    for msg in messages:
        role = str(msg.get("role") or "")
        if role == "system":
            text = str(msg.get("content") or "")
            if text:
                system_parts.append(text)
            continue
        if role == "tool":
            wire_name = _to_wire_name(str(msg.get("name") or "tool"), orig_to_wire)
            raw_content = msg.get("content")
            parsed_resp = _parse_json_object(raw_content)
            response_obj = (
                parsed_resp if parsed_resp else {"content": str(raw_content or "")}
            )
            pending_tool_parts.append(
                {
                    "functionResponse": {
                        "name": wire_name,
                        "response": response_obj,
                    }
                }
            )
            continue
        _flush_tool_parts()
        if role == "assistant":
            parts: list[dict[str, Any]] = []
            text = str(msg.get("content") or "")
            if text:
                parts.append({"text": text})
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                wire_name = _to_wire_name(str(tc.get("name") or ""), orig_to_wire)
                parts.append(
                    {
                        "functionCall": {
                            "name": wire_name,
                            "args": _parse_json_object(tc.get("arguments")),
                        }
                    }
                )
            if parts:
                contents.append({"role": "model", "parts": parts})
        elif role == "user":
            contents.append(
                {"role": "user", "parts": [{"text": str(msg.get("content") or "")}]}
            )

    _flush_tool_parts()
    return "\n\n".join(system_parts), contents


def _default_gemini_forward(payload: dict[str, Any], api_key: str) -> dict[str, Any]:
    raw_tools = list(payload.get("tools") or [])
    orig_to_wire, wire_to_orig = _wire_tool_maps(raw_tools)
    system_prompt, contents = _serialize_gemini_contents(
        list(payload.get("messages") or []), orig_to_wire
    )
    req_body: dict[str, Any] = {"contents": contents}
    if system_prompt:
        req_body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
    if raw_tools:
        req_body["tools"] = [
            {
                "functionDeclarations": [
                    {
                        "name": _to_wire_name(str(t["name"]), orig_to_wire),
                        "description": t.get("description", ""),
                        "parameters": t.get("input_schema", {"type": "object"}),
                    }
                    for t in raw_tools
                ]
            }
        ]
    model = urllib.parse.quote(str(payload["model"]), safe="")
    body = json.dumps(req_body, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=body,
        headers={
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60.0) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    candidates = raw.get("candidates") or [{}]
    content_obj = (candidates[0] if isinstance(candidates[0], dict) else {}).get(
        "content"
    ) or {}
    parts = content_obj.get("parts") or []
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for idx, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str):
            text_parts.append(part["text"])
        fc = part.get("functionCall")
        if isinstance(fc, dict):
            wire_name = str(fc.get("name") or "")
            tool_calls.append(
                {
                    "id": f"gemini_{idx}_{uuid4().hex[:8]}",
                    "name": wire_to_orig.get(wire_name, wire_name),
                    "arguments": _parse_json_object(fc.get("args")),
                }
            )
    usage = raw.get("usageMetadata") or {}
    return {
        "content": "\n".join(text_parts),
        "tool_calls": tool_calls,
        "usage": {
            "input_tokens": int(usage.get("promptTokenCount") or 0),
            "cached_input_tokens": int(usage.get("cachedContentTokenCount") or 0),
            "output_tokens": int(usage.get("candidatesTokenCount") or 0),
        },
    }


class CompanyLLMProxy:
    """Zone 2 loopback HTTP server mediating remote API LLM inference through CompanyVault."""

    def __init__(
        self,
        *,
        vault: CompanyVault,
        is_paused_fn: Callable[[str], bool],
        verify_run_fn: RunVerifier | None = None,
        auth_token: str | None = None,
        max_requests_per_run: int = 64,
        host: str = "127.0.0.1",
        port: int = 0,
        forwarders: dict[str, ProviderForwarder] | None = None,
    ) -> None:
        if host not in ("127.0.0.1", "localhost"):
            raise DomainRefused("CompanyLLMProxy must bind strictly to loopback")
        self._vault = vault
        self._is_paused_fn = is_paused_fn
        self._verify_run_fn = verify_run_fn
        self._auth_token = (auth_token or secrets.token_urlsafe(32)).strip()
        if not self._auth_token:
            raise DomainRefused("CompanyLLMProxy auth_token must be non-empty")
        self._max_requests_per_run = max(1, int(max_requests_per_run))
        self._run_counts: dict[tuple[str, str], int] = defaultdict(int)
        self._count_lock = threading.Lock()
        self._host = host
        self._port = port
        self._forwarders: dict[str, ProviderForwarder] = {
            "openai": _default_openai_forward,
            "anthropic": _default_anthropic_forward,
            "gemini": _default_gemini_forward,
        }
        if forwarders:
            self._forwarders.update(forwarders)
        self._server: _LoopbackProxyServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def auth_token(self) -> str:
        return self._auth_token

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise DomainRefused("CompanyLLMProxy is not running")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def _resolve_provider_key(self, provider: str) -> str:
        refs = _PROVIDER_VAULT_REFS.get(provider.lower(), ())
        for ref in refs:
            try:
                return self._vault.resolve_secret(ref).reveal_once()
            except (AuthorizationRefused, DomainRefused):
                continue
        raise AuthorizationRefused(
            f"No API key configured in CompanyVault for provider '{provider}'"
        )

    def start(self) -> str:
        proxy = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                _ = (format, args)

            def do_POST(self) -> None:  # noqa: N802
                if self.path != "/v1/inference":
                    self._send_json(404, {"error": "not_found"})
                    return
                auth_header = str(self.headers.get("Authorization") or "")
                prefix = "Bearer "
                if not auth_header.startswith(prefix) or not hmac.compare_digest(
                    auth_header[len(prefix) :], proxy._auth_token
                ):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                    if length <= 0 or length > 2 * 1024 * 1024:
                        self._send_json(400, {"error": "invalid_content_length"})
                        return
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                except (ValueError, json.JSONDecodeError):
                    self._send_json(400, {"error": "invalid_json"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"error": "payload_must_be_object"})
                    return
                company_id = str(payload.get("company_id") or "").strip()
                agent_id = str(payload.get("agent_id") or "").strip()
                run_id = str(payload.get("run_id") or "").strip()
                raw_fence = payload.get("fencing_token")
                if (
                    not company_id
                    or not agent_id
                    or not run_id
                    or type(raw_fence) is not int
                    or raw_fence < 1
                ):
                    self._send_json(
                        400,
                        {
                            "error": "company_id, agent_id, run_id, and positive integer fencing_token are required"
                        },
                    )
                    return
                if proxy._is_paused_fn(company_id):
                    self._send_json(423, {"error": "company_paused"})
                    return
                if proxy._verify_run_fn is not None:
                    try:
                        verified = bool(
                            proxy._verify_run_fn(
                                company_id, agent_id, run_id, raw_fence
                            )
                        )
                    except Exception:  # noqa: BLE001
                        verified = False
                    if not verified:
                        self._send_json(403, {"error": "run_fenced"})
                        return
                with proxy._count_lock:
                    key = (company_id, run_id)
                    if proxy._run_counts[key] >= proxy._max_requests_per_run:
                        self._send_json(429, {"error": "rate_limited"})
                        return
                    proxy._run_counts[key] += 1

                provider = str(payload.get("provider") or "").strip().lower()
                forwarder = proxy._forwarders.get(provider)
                if forwarder is None:
                    self._send_json(400, {"error": f"unsupported_provider:{provider}"})
                    return
                try:
                    api_key = proxy._resolve_provider_key(provider)
                except AuthorizationRefused as exc:
                    self._send_json(403, {"error": str(exc)})
                    return
                try:
                    result = forwarder(payload, api_key)
                except urllib.error.HTTPError as exc:
                    self._send_json(
                        exc.code if 400 <= exc.code < 600 else 502,
                        {"error": f"upstream_http_{exc.code}"},
                    )
                    return
                except Exception as exc:  # noqa: BLE001
                    self._send_json(
                        502,
                        {"error": proxy._vault.scrub_text(str(exc))[:200]},
                    )
                    return
                self._send_json(200, result)

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                encoded = json.dumps(
                    body, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = _LoopbackProxyServer((self._host, self._port), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="sourdough-llm-proxy",
            daemon=True,
        )
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


__all__ = [
    "CompanyLLMProxy",
    "ProviderForwarder",
    "_default_anthropic_forward",
    "_default_gemini_forward",
    "_default_openai_forward",
]
