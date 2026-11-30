"""Zone 2 Company LLM Inference Proxy (127.0.0.1 loopback).

Enforces Company Pause before every remote model call and injects Host CompanyVault
API keys solely inside Zone 2 so zero raw vendor keys ever enter the Agent Zone.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ..errors import AuthorizationRefused, DomainRefused
from .vault import CompanyVault

ProviderForwarder = Callable[[dict[str, Any], str], dict[str, Any]]

_PROVIDER_VAULT_REFS: dict[str, tuple[str, ...]] = {
    "openai": ("keychain:openai_api_key", "envref:OPENAI_API_KEY"),
    "anthropic": ("keychain:anthropic_api_key", "envref:ANTHROPIC_API_KEY"),
    "gemini": ("keychain:gemini_api_key", "envref:GEMINI_API_KEY"),
}


class _LoopbackProxyServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _default_openai_forward(payload: dict[str, Any], api_key: str) -> dict[str, Any]:
    body = json.dumps(
        {
            "model": payload["model"],
            "messages": payload["messages"],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("input_schema", {"type": "object"}),
                    },
                }
                for t in payload.get("tools", [])
            ]
            or None,
        },
        separators=(",", ":"),
    ).encode("utf-8")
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
        raw_args = fn.get("arguments") or "{}"
        try:
            parsed_args = (
                json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            )
        except json.JSONDecodeError:
            parsed_args = {}
        tool_calls.append(
            {
                "id": tc.get("id", ""),
                "name": fn.get("name", ""),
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


def _default_anthropic_forward(payload: dict[str, Any], api_key: str) -> dict[str, Any]:
    system_parts = [
        m["content"] for m in payload.get("messages", []) if m.get("role") == "system"
    ]
    non_system = [
        {"role": m["role"], "content": str(m.get("content") or "")}
        for m in payload.get("messages", [])
        if m.get("role") in ("user", "assistant")
    ]
    body = json.dumps(
        {
            "model": payload["model"],
            "max_tokens": 2048,
            "system": "\n\n".join(system_parts),
            "messages": non_system,
        },
        separators=(",", ":"),
    ).encode("utf-8")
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
    text = "\n".join(
        str(b.get("text") or "") for b in blocks if b.get("type") == "text"
    )
    usage = raw.get("usage") or {}
    return {
        "content": text,
        "tool_calls": [],
        "usage": {
            "input_tokens": int(usage.get("input_tokens") or 0),
            "cached_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
        },
    }


class CompanyLLMProxy:
    """Zone 2 loopback HTTP server mediating remote API LLM inference through CompanyVault."""

    def __init__(
        self,
        *,
        vault: CompanyVault,
        is_paused_fn: Callable[[str], bool],
        host: str = "127.0.0.1",
        port: int = 0,
        forwarders: dict[str, ProviderForwarder] | None = None,
    ) -> None:
        if host not in ("127.0.0.1", "localhost"):
            raise DomainRefused("CompanyLLMProxy must bind strictly to loopback")
        self._vault = vault
        self._is_paused_fn = is_paused_fn
        self._host = host
        self._port = port
        self._forwarders: dict[str, ProviderForwarder] = {
            "openai": _default_openai_forward,
            "anthropic": _default_anthropic_forward,
        }
        if forwarders:
            self._forwarders.update(forwarders)
        self._server: _LoopbackProxyServer | None = None
        self._thread: threading.Thread | None = None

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
                if not company_id:
                    self._send_json(400, {"error": "company_id_required"})
                    return
                if proxy._is_paused_fn(company_id):
                    self._send_json(423, {"error": "company_paused"})
                    return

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


__all__ = ["CompanyLLMProxy", "ProviderForwarder"]
