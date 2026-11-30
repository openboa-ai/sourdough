"""Remote API provider adapter speaking strictly to the Zone 2 Company LLM Inference Proxy.

Zero raw vendor API keys or Vault handles ever enter the Agent Zone.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any
from uuid import uuid4

from ...errors import DomainRefused
from ...foundation.contracts import (
    CapabilityCatalog,
    DeskHandle,
    GatewayClient,
    InboxItem,
    RuntimeBinding,
)
from .protocol import AdapterTurnOutput, estimate_model_cost_minor

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_MAX_TURNS = 12


def _validate_loopback_proxy_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_HOSTS:
        raise DomainRefused(
            "Company LLM Inference Proxy URL must target loopback http://127.0.0.1 or localhost"
        )
    return url.rstrip("/")


class CompanyProxyAdapter:
    """Multi-turn tool-calling adapter targeting the loopback Company LLM Inference Proxy."""

    adapter_name = "company_proxy"

    def __init__(
        self,
        *,
        proxy_base_url: str | None = None,
        proxy_auth_token: str | None = None,
        timeout_seconds: float = 60.0,
        max_turns: int = _MAX_TURNS,
    ) -> None:
        self._proxy_base_url = (
            _validate_loopback_proxy_url(proxy_base_url)
            if proxy_base_url is not None
            else None
        )
        self._proxy_auth_token = (proxy_auth_token or "").strip() or None
        self._timeout_seconds = timeout_seconds
        self._max_turns = max(1, min(32, max_turns))

    def set_proxy_base_url(
        self, proxy_base_url: str, *, auth_token: str | None = None
    ) -> None:
        self._proxy_base_url = _validate_loopback_proxy_url(proxy_base_url)
        if auth_token is not None:
            self._proxy_auth_token = auth_token.strip() or None

    def _build_tools(self, capabilities: CapabilityCatalog) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = [
            {
                "name": "desk.read_skill",
                "description": "Read a company workplace skill from skills/<name>/SKILL.md.",
                "input_schema": {
                    "type": "object",
                    "properties": {"skill_name": {"type": "string"}},
                    "required": ["skill_name"],
                },
            }
        ]
        for cap in capabilities.authorized:
            tools.append(
                {
                    "name": cap.action,
                    "description": cap.description,
                    "input_schema": dict(cap.input_schema)
                    if cap.input_schema
                    else {"type": "object"},
                }
            )
        return tools

    def _post_inference(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self._proxy_base_url:
            raise DomainRefused("Company LLM Inference Proxy URL is not configured")
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self._proxy_auth_token:
            headers["Authorization"] = f"Bearer {self._proxy_auth_token}"
        req = urllib.request.Request(
            f"{self._proxy_base_url}/v1/inference",
            data=body,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self._timeout_seconds) as resp:
            raw = resp.read().decode("utf-8")
        decoded = json.loads(raw)
        if not isinstance(decoded, dict):
            raise ValueError("Proxy returned non-object JSON")
        return decoded

    def run_shift(
        self,
        *,
        item: InboxItem,
        gateway: GatewayClient,
        desk: DeskHandle,
        binding: RuntimeBinding,
        system_prompt: str,
        user_prompt: str,
        capabilities: CapabilityCatalog,
        cancel_event: threading.Event,
    ) -> AdapterTurnOutput:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        tools = self._build_tools(capabilities)
        total_in = 0
        total_cached = 0
        total_out = 0
        tool_calls_made = 0
        final_text = ""

        for _turn in range(self._max_turns):
            if cancel_event.is_set():
                return AdapterTurnOutput(
                    status="interrupted",
                    final_text=final_text,
                    input_tokens=total_in,
                    cached_input_tokens=total_cached,
                    output_tokens=total_out,
                    cost_minor=estimate_model_cost_minor(
                        binding.model,
                        input_tokens=total_in,
                        cached_input_tokens=total_cached,
                        output_tokens=total_out,
                    ),
                    error_code="paused",
                    tool_calls_made=tool_calls_made,
                )
            try:
                reply = self._post_inference(
                    {
                        "company_id": item.company_id,
                        "agent_id": item.agent_id,
                        "run_id": item.run_id,
                        "fencing_token": item.fencing_token,
                        "provider": binding.provider,
                        "model": binding.model,
                        "messages": messages,
                        "tools": tools,
                    }
                )
            except urllib.error.HTTPError as exc:
                if exc.code == 423:
                    return AdapterTurnOutput(
                        status="interrupted",
                        input_tokens=total_in,
                        cached_input_tokens=total_cached,
                        output_tokens=total_out,
                        cost_minor=estimate_model_cost_minor(
                            binding.model,
                            input_tokens=total_in,
                            cached_input_tokens=total_cached,
                            output_tokens=total_out,
                        ),
                        error_code="paused",
                        tool_calls_made=tool_calls_made,
                    )
                status = (
                    "transient_error"
                    if exc.code in (408, 429, 500, 502, 503, 504)
                    else "fatal_error"
                )
                return AdapterTurnOutput(
                    status=status,
                    input_tokens=total_in,
                    cached_input_tokens=total_cached,
                    output_tokens=total_out,
                    cost_minor=estimate_model_cost_minor(
                        binding.model,
                        input_tokens=total_in,
                        cached_input_tokens=total_cached,
                        output_tokens=total_out,
                    ),
                    error_code=f"http_{exc.code}",
                    tool_calls_made=tool_calls_made,
                )
            except (urllib.error.URLError, TimeoutError, OSError):
                return AdapterTurnOutput(
                    status="transient_error",
                    input_tokens=total_in,
                    cached_input_tokens=total_cached,
                    output_tokens=total_out,
                    cost_minor=estimate_model_cost_minor(
                        binding.model,
                        input_tokens=total_in,
                        cached_input_tokens=total_cached,
                        output_tokens=total_out,
                    ),
                    error_code="proxy_unreachable",
                    tool_calls_made=tool_calls_made,
                )

            usage = reply.get("usage")
            if isinstance(usage, dict):
                total_in += int(usage.get("input_tokens") or 0)
                total_cached += int(usage.get("cached_input_tokens") or 0)
                total_out += int(usage.get("output_tokens") or 0)

            final_text = str(reply.get("content") or "")
            raw_calls = reply.get("tool_calls")
            if not isinstance(raw_calls, list) or not raw_calls:
                outcome_status = (
                    "waiting" if reply.get("status") == "waiting" else "completed"
                )
                return AdapterTurnOutput(
                    status=outcome_status,
                    final_text=final_text,
                    input_tokens=total_in,
                    cached_input_tokens=total_cached,
                    output_tokens=total_out,
                    cost_minor=estimate_model_cost_minor(
                        binding.model,
                        input_tokens=total_in,
                        cached_input_tokens=total_cached,
                        output_tokens=total_out,
                    ),
                    tool_calls_made=tool_calls_made,
                )

            messages.append(
                {
                    "role": "assistant",
                    "content": final_text,
                    "tool_calls": raw_calls,
                }
            )
            for tc in raw_calls:
                if cancel_event.is_set():
                    return AdapterTurnOutput(
                        status="interrupted",
                        input_tokens=total_in,
                        cached_input_tokens=total_cached,
                        output_tokens=total_out,
                        cost_minor=estimate_model_cost_minor(
                            binding.model,
                            input_tokens=total_in,
                            cached_input_tokens=total_cached,
                            output_tokens=total_out,
                        ),
                        error_code="paused",
                        tool_calls_made=tool_calls_made,
                    )
                if not isinstance(tc, dict):
                    continue
                action = str(tc.get("name") or "")
                args = tc.get("arguments")
                if not isinstance(args, dict):
                    args = {}
                call_id = str(tc.get("id") or f"proxy-{uuid4().hex[:12]}")
                tool_calls_made += 1
                if action == "desk.read_skill":
                    try:
                        skill_text = desk.read_skill(str(args.get("skill_name") or ""))
                        tool_result: dict[str, Any] = {
                            "ok": True,
                            "data": {"content": skill_text},
                        }
                    except DomainRefused as exc:
                        tool_result = {
                            "ok": False,
                            "code": "invalid_args",
                            "error_message": str(exc),
                        }
                else:
                    resp = gateway.call(action, args, call_id=call_id)
                    if resp.code == "paused":
                        return AdapterTurnOutput(
                            status="interrupted",
                            input_tokens=total_in,
                            cached_input_tokens=total_cached,
                            output_tokens=total_out,
                            cost_minor=estimate_model_cost_minor(
                                binding.model,
                                input_tokens=total_in,
                                cached_input_tokens=total_cached,
                                output_tokens=total_out,
                            ),
                            error_code="paused",
                            tool_calls_made=tool_calls_made,
                        )
                    if resp.code == "run_fenced":
                        return AdapterTurnOutput(
                            status="fatal_error",
                            input_tokens=total_in,
                            cached_input_tokens=total_cached,
                            output_tokens=total_out,
                            cost_minor=estimate_model_cost_minor(
                                binding.model,
                                input_tokens=total_in,
                                cached_input_tokens=total_cached,
                                output_tokens=total_out,
                            ),
                            error_code="run_fenced",
                            tool_calls_made=tool_calls_made,
                        )
                    tool_result = {
                        "ok": resp.ok,
                        "code": resp.code,
                        "data": dict(resp.data) if resp.data is not None else None,
                        "missing_action": resp.missing_action,
                        "resource_ref": resp.resource_ref,
                        "requestable": resp.requestable,
                        "error_message": resp.error_message,
                    }
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": action,
                        "content": json.dumps(tool_result, sort_keys=True),
                    }
                )

        return AdapterTurnOutput(
            status="completed",
            final_text=final_text,
            input_tokens=total_in,
            cached_input_tokens=total_cached,
            output_tokens=total_out,
            cost_minor=estimate_model_cost_minor(
                binding.model,
                input_tokens=total_in,
                cached_input_tokens=total_cached,
                output_tokens=total_out,
            ),
            tool_calls_made=tool_calls_made,
        )


__all__ = ["CompanyProxyAdapter"]
