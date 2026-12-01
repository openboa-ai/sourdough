"""Zone 2 Company LLM Inference Proxy (127.0.0.1 loopback).

Enforces Company Pause before every remote model call and injects Host CompanyVault
API keys solely inside Zone 2 so zero raw vendor keys ever enter the Agent Zone.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import uuid4

from ..errors import AuthorizationRefused, DomainRefused
from ..foundation.logging_utils import get_logger, log_scrubbed
from ..foundation.patterns import (
    normalize_adapter_name as _normalize_proxy_adapter,
    normalize_provider_name as _normalize_proxy_provider,
    resolve_dream_model,
)
from .vault import CompanyVault

_LOGGER = get_logger("company.llm_proxy")

ProviderForwarder = Callable[[dict[str, Any], str], dict[str, Any]]
GeminiPassthroughForwarder = Callable[
    [str, str, str, bytes, dict[str, str], str],
    tuple[int, str, bytes],
]
RunVerifier = Callable[[str, str, str, int], bool | Mapping[str, Any] | None]

_GEMINI_PASSTHROUGH_RE = re.compile(
    r"^/v1/gemini/(?P<company_id>[^/]+)/(?P<agent_id>[^/]+)/(?P<run_id>[^/]+)"
    r"/(?P<fencing_token>[1-9][0-9]*)/(?P<api_version>v1(?:beta)?)"
    r"/models/(?P<model>[A-Za-z0-9._-]+):"
    r"(?P<method>generateContent|streamGenerateContent|countTokens)$"
)

_PROVIDER_VAULT_REFS: dict[str, tuple[str, ...]] = {
    "openai": ("keychain:openai_api_key", "envref:OPENAI_API_KEY"),
    "anthropic": ("keychain:anthropic_api_key", "envref:ANTHROPIC_API_KEY"),
    "gemini": ("keychain:gemini_api_key", "envref:GEMINI_API_KEY"),
}

normalize_proxy_provider = _normalize_proxy_provider
normalize_proxy_adapter = _normalize_proxy_adapter


def vault_has_provider_key(vault: CompanyVault, provider: str) -> bool:
    """Return True if CompanyVault has an API key configured for the normalized provider."""
    norm = _normalize_proxy_provider(provider)
    refs = _PROVIDER_VAULT_REFS.get(norm, ())
    has_secret_fn = getattr(vault, "has_secret", None)
    for ref in refs:
        if callable(has_secret_fn):
            try:
                if has_secret_fn(ref):
                    return True
            except Exception:  # noqa: BLE001
                pass
        try:
            vault.resolve_secret(ref).reveal_once()
            return True
        except (AuthorizationRefused, DomainRefused):
            continue
    return False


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
    raw_tools = sorted(
        list(payload.get("tools") or []), key=lambda t: str(t.get("name") or "")
    )
    orig_to_wire, wire_to_orig = _wire_tool_maps(raw_tools)
    wire_messages = _serialize_openai_messages(
        list(payload.get("messages") or []), orig_to_wire
    )
    stable_prefix = str(payload.get("stable_prefix") or "")
    if stable_prefix:
        wire_messages = [{"role": "system", "content": stable_prefix}, *wire_messages]
    req_body: dict[str, Any] = {
        "model": payload["model"],
        "messages": wire_messages,
    }
    cache_scope_key = str(payload.get("cache_scope_key") or "").strip()
    if cache_scope_key:
        req_body["prompt_cache_key"] = cache_scope_key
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


def _anthropic_blocks_from_content(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, list):
        return [dict(b) for b in content if isinstance(b, Mapping)]
    text = str(content or "")
    return [{"type": "text", "text": text}] if text else []


def _serialize_anthropic_messages(
    messages: list[dict[str, Any]],
    orig_to_wire: dict[str, str],
) -> tuple[str, list[dict[str, Any]]]:
    """Convert normalized shift message history into Anthropic Messages wire format."""
    system_parts: list[str] = []
    wire_messages: list[dict[str, Any]] = []
    pending_tool_results: list[dict[str, Any]] = []

    def _append_wire(role: str, content: Any) -> None:
        if wire_messages and wire_messages[-1]["role"] == role:
            merged = _anthropic_blocks_from_content(wire_messages[-1]["content"])
            merged.extend(_anthropic_blocks_from_content(content))
            if merged:
                wire_messages[-1] = {"role": role, "content": merged}
            return
        wire_messages.append({"role": role, "content": content})

    def _flush_tool_results() -> None:
        if pending_tool_results:
            _append_wire("user", list(pending_tool_results))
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
                _append_wire("assistant", blocks)
        elif role == "user":
            _append_wire("user", str(msg.get("content") or ""))

    _flush_tool_results()
    return "\n\n".join(system_parts), wire_messages


def _default_anthropic_forward(payload: dict[str, Any], api_key: str) -> dict[str, Any]:
    raw_tools = sorted(
        list(payload.get("tools") or []), key=lambda t: str(t.get("name") or "")
    )
    orig_to_wire, wire_to_orig = _wire_tool_maps(raw_tools)
    dynamic_system_text, wire_messages = _serialize_anthropic_messages(
        list(payload.get("messages") or []), orig_to_wire
    )
    stable_prefix = str(payload.get("stable_prefix") or "")
    if stable_prefix:
        system_value: Any = [
            {
                "type": "text",
                "text": stable_prefix,
                "cache_control": {"type": "ephemeral"},
            }
        ]
        if dynamic_system_text:
            system_value.append({"type": "text", "text": dynamic_system_text})
    else:
        system_value = dynamic_system_text

    raw_max_tokens = payload.get("max_tokens")
    max_tokens = (
        max(1, min(16_384, int(raw_max_tokens)))
        if isinstance(raw_max_tokens, int) and not isinstance(raw_max_tokens, bool)
        else 4096
    )
    req_body: dict[str, Any] = {
        "model": payload["model"],
        "max_tokens": max_tokens,
        "system": system_value,
        "messages": wire_messages,
    }
    if raw_tools:
        anthropic_tools = [
            {
                "name": _to_wire_name(str(t["name"]), orig_to_wire),
                "description": t.get("description", ""),
                "input_schema": t.get("input_schema", {"type": "object"}),
            }
            for t in raw_tools
        ]
        anthropic_tools[-1]["cache_control"] = {"type": "ephemeral"}
        req_body["tools"] = anthropic_tools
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

    def _append_content(role: str, parts: list[dict[str, Any]]) -> None:
        if not parts:
            return
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
            return
        contents.append({"role": role, "parts": list(parts)})

    def _flush_tool_parts() -> None:
        if pending_tool_parts:
            _append_content("user", list(pending_tool_parts))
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
                fc_part: dict[str, Any] = {
                    "functionCall": {
                        "name": wire_name,
                        "args": _parse_json_object(tc.get("arguments")),
                    }
                }
                thought_sig = tc.get("thought_signature") or tc.get("thoughtSignature")
                if isinstance(thought_sig, str) and thought_sig:
                    fc_part["thoughtSignature"] = thought_sig
                parts.append(fc_part)
            if parts:
                _append_content("model", parts)
        elif role == "user":
            _append_content("user", [{"text": str(msg.get("content") or "")}])

    _flush_tool_parts()
    return "\n\n".join(system_parts), contents


def _default_gemini_forward(payload: dict[str, Any], api_key: str) -> dict[str, Any]:
    raw_tools = sorted(
        list(payload.get("tools") or []), key=lambda t: str(t.get("name") or "")
    )
    orig_to_wire, wire_to_orig = _wire_tool_maps(raw_tools)
    dynamic_system_text, contents = _serialize_gemini_contents(
        list(payload.get("messages") or []), orig_to_wire
    )
    stable_prefix = str(payload.get("stable_prefix") or "")
    if stable_prefix:
        if dynamic_system_text:
            if contents and contents[0]["role"] == "user":
                contents[0] = {
                    "role": "user",
                    "parts": [{"text": dynamic_system_text}, *contents[0]["parts"]],
                }
            else:
                contents = [
                    {"role": "user", "parts": [{"text": dynamic_system_text}]},
                    *contents,
                ]
        req_body: dict[str, Any] = {
            "contents": contents,
            "systemInstruction": {"parts": [{"text": stable_prefix}]},
        }
    else:
        req_body = {"contents": contents}
        if dynamic_system_text:
            req_body["systemInstruction"] = {"parts": [{"text": dynamic_system_text}]}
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
        if isinstance(part.get("text"), str) and not bool(part.get("thought")):
            text_parts.append(part["text"])
        fc = part.get("functionCall")
        if isinstance(fc, dict):
            wire_name = str(fc.get("name") or "")
            call_entry: dict[str, Any] = {
                "id": f"gemini_{idx}_{uuid4().hex[:8]}",
                "name": wire_to_orig.get(wire_name, wire_name),
                "arguments": _parse_json_object(fc.get("args")),
            }
            thought_sig = part.get("thoughtSignature") or part.get("thought_signature")
            if isinstance(thought_sig, str) and thought_sig:
                call_entry["thought_signature"] = thought_sig
            tool_calls.append(call_entry)
    usage = raw.get("usageMetadata") or {}
    candidates_tokens = int(usage.get("candidatesTokenCount") or 0)
    thinking_tokens = int(usage.get("thoughtsTokenCount") or 0)
    return {
        "content": "\n".join(text_parts),
        "tool_calls": tool_calls,
        "usage": {
            "input_tokens": int(usage.get("promptTokenCount") or 0),
            "cached_input_tokens": int(usage.get("cachedContentTokenCount") or 0),
            "output_tokens": candidates_tokens + thinking_tokens,
            "thinking_tokens": thinking_tokens,
        },
    }


def _default_gemini_passthrough_forward(
    api_version: str,
    model: str,
    method: str,
    body_bytes: bytes,
    query_params: dict[str, str],
    api_key: str,
) -> tuple[int, str, bytes]:
    """Forward a validated Gemini CLI request strictly to generativelanguage.googleapis.com."""
    safe_model = urllib.parse.quote(model, safe="")
    url = f"https://generativelanguage.googleapis.com/{api_version}/models/{safe_model}:{method}"
    filtered_qs = {
        k: v for k, v in query_params.items() if k.lower() != "key" and v is not None
    }
    if filtered_qs:
        url = f"{url}?{urllib.parse.urlencode(filtered_qs)}"
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers={
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60.0) as resp:
        ctype = resp.headers.get("Content-Type") or "application/json"
        return (int(resp.status), str(ctype), resp.read())


class CompanyLLMProxy:
    """Zone 2 loopback HTTP server mediating remote API LLM inference through CompanyVault."""

    def __init__(
        self,
        *,
        vault: CompanyVault,
        is_paused_fn: Callable[[str], bool],
        is_agent_paused_fn: Callable[[str, str], bool] | None = None,
        verify_run_fn: RunVerifier | None = None,
        check_budget_fn: Callable[[str, str], str | None] | None = None,
        auth_token: str | None = None,
        max_requests_per_run: int = 64,
        host: str = "127.0.0.1",
        port: int = 0,
        forwarders: dict[str, ProviderForwarder] | None = None,
        gemini_passthrough_forwarder: GeminiPassthroughForwarder | None = None,
    ) -> None:
        if host not in ("127.0.0.1", "localhost"):
            raise DomainRefused("CompanyLLMProxy must bind strictly to loopback")
        self._vault = vault
        self._is_paused_fn = is_paused_fn
        self._is_agent_paused_fn = is_agent_paused_fn
        self._verify_run_fn = verify_run_fn
        self._check_budget_fn = check_budget_fn
        self._auth_token = (auth_token or secrets.token_urlsafe(32)).strip()
        if not self._auth_token:
            raise DomainRefused("CompanyLLMProxy auth_token must be non-empty")
        self._max_requests_per_run = max(1, int(max_requests_per_run))
        self._run_counts: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._max_tracked_runs = 4_096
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
        self._gemini_passthrough_forwarder: GeminiPassthroughForwarder = (
            gemini_passthrough_forwarder or _default_gemini_passthrough_forward
        )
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
        norm = _normalize_proxy_provider(provider)
        refs = _PROVIDER_VAULT_REFS.get(norm, ())
        for ref in refs:
            try:
                return self._vault.resolve_secret(ref).reveal_once()
            except (AuthorizationRefused, DomainRefused):
                continue
        raise AuthorizationRefused(
            f"No API key configured in CompanyVault for provider '{norm}'"
        )

    def has_provider_key(self, provider: str) -> bool:
        """Return True if the proxy's Vault has a configured key for provider."""
        return vault_has_provider_key(self._vault, provider)

    def start(self) -> str:
        proxy = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                _ = (format, args)

            def _read_request_body(
                self, max_bytes: int = 2 * 1024 * 1024
            ) -> bytes | None:
                te = str(self.headers.get("Transfer-Encoding") or "").lower()
                if "chunked" in te:
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        size_line = self.rfile.readline(64)
                        if not size_line:
                            return None
                        try:
                            chunk_size = int(size_line.split(b";", 1)[0].strip(), 16)
                        except ValueError:
                            return None
                        if chunk_size < 0 or total + chunk_size > max_bytes:
                            return None
                        if chunk_size == 0:
                            # Consume trailing CRLF / empty trailer headers.
                            while True:
                                trailer = self.rfile.readline(1024)
                                if not trailer or trailer in (b"\r\n", b"\n"):
                                    break
                            break
                        data = self.rfile.read(chunk_size)
                        if len(data) != chunk_size:
                            return None
                        chunks.append(data)
                        total += chunk_size
                        crlf = self.rfile.read(2)
                        if crlf != b"\r\n":
                            return None
                    return b"".join(chunks)
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    return None
                if length <= 0 or length > max_bytes:
                    return None
                raw = self.rfile.read(length)
                return raw if len(raw) == length else None

            def _enforce_run_guards(
                self,
                company_id: str,
                agent_id: str,
                run_id: str,
                fencing_token: int,
                *,
                requested_provider: str,
                requested_model: str,
                expected_adapter: str,
            ) -> bool:
                if proxy._is_paused_fn(company_id):
                    self._send_json(423, {"error": "company_paused"})
                    return False
                if proxy._is_agent_paused_fn is not None and proxy._is_agent_paused_fn(
                    company_id, agent_id
                ):
                    self._send_json(423, {"error": "agent_paused"})
                    return False
                if proxy._check_budget_fn is not None:
                    try:
                        budget_err = proxy._check_budget_fn(company_id, agent_id)
                    except Exception:  # noqa: BLE001
                        budget_err = "budget_check_failed"
                    if budget_err:
                        self._send_json(402, {"error": str(budget_err)})
                        return False
                if proxy._verify_run_fn is not None:
                    try:
                        verified = proxy._verify_run_fn(
                            company_id, agent_id, run_id, fencing_token
                        )
                    except Exception:  # noqa: BLE001
                        verified = False
                    if not verified:
                        self._send_json(403, {"error": "run_fenced"})
                        return False
                    if isinstance(verified, Mapping):
                        pinned_provider = _normalize_proxy_provider(
                            str(verified.get("provider") or "")
                        )
                        pinned_model = str(verified.get("model") or "").strip()
                        pinned_adapter = _normalize_proxy_adapter(
                            str(verified.get("adapter") or "")
                        )
                        dream_adapter = _normalize_proxy_adapter(
                            str(verified.get("dream_adapter") or "")
                        )
                        dream_model = str(verified.get("dream_model") or "").strip()
                        if not pinned_provider or not pinned_model:
                            self._send_json(403, {"error": "invalid_runtime_binding"})
                            return False
                        expected_norm = _normalize_proxy_adapter(expected_adapter)
                        allowed_adapters = {
                            a for a in (pinned_adapter, dream_adapter) if a
                        }
                        if allowed_adapters and expected_norm not in allowed_adapters:
                            self._send_json(403, {"error": "binding_adapter_mismatch"})
                            return False
                        if pinned_provider != _normalize_proxy_provider(
                            requested_provider
                        ):
                            self._send_json(403, {"error": "binding_provider_mismatch"})
                            return False
                        # During Tier 4 Dreaming, pin strictly to dream_model so flagship spend is impossible.
                        allowed_models = (
                            {dream_model} if dream_model else {pinned_model}
                        )
                        if requested_model.strip() not in allowed_models:
                            self._send_json(403, {"error": "binding_model_mismatch"})
                            return False
                with proxy._count_lock:
                    key = (company_id, run_id)
                    count = proxy._run_counts.get(key, 0)
                    if count >= proxy._max_requests_per_run:
                        self._send_json(429, {"error": "rate_limited"})
                        return False
                    proxy._run_counts[key] = count + 1
                    proxy._run_counts.move_to_end(key)
                    while len(proxy._run_counts) > proxy._max_tracked_runs:
                        proxy._run_counts.popitem(last=False)
                return True

            def _handle_gemini_passthrough(
                self, match: re.Match[str], query_string: str
            ) -> None:
                qs_pairs = urllib.parse.parse_qsl(query_string, keep_blank_values=False)
                query_params = {k: v for k, v in qs_pairs}
                auth_header = str(self.headers.get("Authorization") or "")
                presented_token = str(self.headers.get("x-goog-api-key") or "")
                if not presented_token and auth_header.startswith("Bearer "):
                    presented_token = auth_header[len("Bearer ") :]
                if not presented_token:
                    presented_token = str(query_params.get("key") or "")
                if not presented_token or not hmac.compare_digest(
                    presented_token, proxy._auth_token
                ):
                    self._send_json(401, {"error": "unauthorized"})
                    return

                company_id = urllib.parse.unquote(match.group("company_id")).strip()
                agent_id = urllib.parse.unquote(match.group("agent_id")).strip()
                run_id = urllib.parse.unquote(match.group("run_id")).strip()
                fencing_token = int(match.group("fencing_token"))
                api_version = match.group("api_version")
                model = match.group("model")
                method = match.group("method")
                if not company_id or not agent_id or not run_id:
                    self._send_json(400, {"error": "invalid_run_scope"})
                    return

                raw_body = self._read_request_body()
                if raw_body is None:
                    self._send_json(400, {"error": "invalid_content_length"})
                    return

                if not self._enforce_run_guards(
                    company_id,
                    agent_id,
                    run_id,
                    fencing_token,
                    requested_provider="gemini",
                    requested_model=model,
                    expected_adapter="gemini_cli",
                ):
                    return

                try:
                    api_key = proxy._resolve_provider_key("gemini")
                except AuthorizationRefused as exc:
                    self._send_json(403, {"error": str(exc)})
                    return

                try:
                    status, ctype, resp_bytes = proxy._gemini_passthrough_forwarder(
                        api_version,
                        model,
                        method,
                        raw_body,
                        query_params,
                        api_key,
                    )
                except urllib.error.HTTPError as exc:
                    snippet = ""
                    try:
                        raw_err = exc.read(512)
                        if isinstance(raw_err, (bytes, bytearray)):
                            snippet = raw_err.decode("utf-8", errors="replace")
                    except Exception:  # noqa: BLE001
                        snippet = ""
                    finally:
                        try:
                            exc.close()
                        except Exception:  # noqa: BLE001
                            pass
                    log_scrubbed(
                        _LOGGER,
                        logging.WARNING,
                        "upstream_gemini_passthrough_http_error",
                        company_id=company_id,
                        agent_id=agent_id,
                        model=model,
                        status=exc.code,
                        snippet=proxy._vault.scrub_text(snippet)[:200],
                    )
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

                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(resp_bytes)))
                self.end_headers()
                self.wfile.write(resp_bytes)

            def do_POST(self) -> None:  # noqa: N802
                parsed_url = urllib.parse.urlsplit(self.path)
                gemini_match = _GEMINI_PASSTHROUGH_RE.match(parsed_url.path)
                if gemini_match is not None:
                    self._handle_gemini_passthrough(gemini_match, parsed_url.query)
                    return
                if parsed_url.path != "/v1/inference":
                    self._send_json(404, {"error": "not_found"})
                    return
                auth_header = str(self.headers.get("Authorization") or "")
                prefix = "Bearer "
                if not auth_header.startswith(prefix) or not hmac.compare_digest(
                    auth_header[len(prefix) :], proxy._auth_token
                ):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                raw_body = self._read_request_body()
                if raw_body is None:
                    self._send_json(400, {"error": "invalid_content_length"})
                    return
                try:
                    payload = json.loads(raw_body.decode("utf-8"))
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
                provider = _normalize_proxy_provider(str(payload.get("provider") or ""))
                model = str(payload.get("model") or "").strip()
                if not self._enforce_run_guards(
                    company_id,
                    agent_id,
                    run_id,
                    raw_fence,
                    requested_provider=provider,
                    requested_model=model,
                    expected_adapter="company_proxy",
                ):
                    return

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
                    snippet = ""
                    try:
                        raw_err = exc.read(512)
                        if isinstance(raw_err, (bytes, bytearray)):
                            snippet = raw_err.decode("utf-8", errors="replace")
                    except Exception:  # noqa: BLE001
                        snippet = ""
                    finally:
                        try:
                            exc.close()
                        except Exception:  # noqa: BLE001
                            pass
                    log_scrubbed(
                        _LOGGER,
                        logging.WARNING,
                        "upstream_inference_http_error",
                        company_id=company_id,
                        agent_id=agent_id,
                        provider=provider,
                        model=model,
                        status=exc.code,
                        snippet=proxy._vault.scrub_text(snippet)[:200],
                    )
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
    "GeminiPassthroughForwarder",
    "ProviderForwarder",
    "_default_anthropic_forward",
    "_default_gemini_forward",
    "_default_gemini_passthrough_forward",
    "_default_openai_forward",
    "normalize_proxy_adapter",
    "normalize_proxy_provider",
    "resolve_dream_model",
    "vault_has_provider_key",
]
