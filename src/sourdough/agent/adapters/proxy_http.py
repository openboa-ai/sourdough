"""Remote API provider adapter speaking strictly to the Zone 2 Company LLM Inference Proxy.

Supports prompt-cache prefix/suffix splitting, Stage 1 tool offloading (>8 KiB),
Stage 2 Pre-Compaction Memory Flush + atomic user-cycle compaction, and canonical
delta message emission for JSONL sessions. Zero raw vendor keys enter Zone 1.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from hashlib import sha256
from time import time_ns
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
from ..compaction import (
    DEFAULT_CONTEXT_BUDGET_TOKENS,
    PRE_COMPACTION_FLUSH_PROMPT,
    estimate_context_tokens,
    extract_active_task_refs,
    extract_open_receipts,
    find_user_cycle_cut,
    offload_tool_output,
    should_trigger_compaction,
    summarize_turns_deterministic,
)
from ..sessions import (
    is_summary_checkpoint_message,
    make_summary_checkpoint_message,
    strip_internal_message_fields,
)
from .protocol import AdapterTurnOutput, estimate_model_cost_minor

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_MAX_TURNS = 24
_FLUSH_ALLOWED_TOOLS = frozenset({"desk.write", "desk.read", "desk.list"})
_FLUSH_MAX_TOOL_CALLS = 2


def _validate_loopback_proxy_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_HOSTS:
        raise DomainRefused(
            "Company LLM Inference Proxy URL must target loopback http://127.0.0.1 or localhost"
        )
    return url.rstrip("/")


def _compute_prefix_hash(stable_prefix: str, tools: list[dict[str, Any]]) -> str:
    canonical_tools = json.dumps(tools, sort_keys=True, separators=(",", ":"))
    return sha256(f"{stable_prefix}\n{canonical_tools}".encode("utf-8")).hexdigest()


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
        context_budget_tokens: int = DEFAULT_CONTEXT_BUDGET_TOKENS,
    ) -> None:
        self._proxy_base_url = (
            _validate_loopback_proxy_url(proxy_base_url)
            if proxy_base_url is not None
            else None
        )
        self._proxy_auth_token = (proxy_auth_token or "").strip() or None
        self._timeout_seconds = timeout_seconds
        self._max_turns = max(1, min(32, max_turns))
        self._context_budget_tokens = max(1_000, int(context_budget_tokens))

    def set_proxy_base_url(
        self, proxy_base_url: str, *, auth_token: str | None = None
    ) -> None:
        self._proxy_base_url = _validate_loopback_proxy_url(proxy_base_url)
        if auth_token is not None:
            self._proxy_auth_token = auth_token.strip() or None

    def _build_tools(self, capabilities: CapabilityCatalog) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        for cap in sorted(capabilities.authorized, key=lambda c: c.action):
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

    def _build_inference_payload(
        self,
        *,
        item: InboxItem,
        binding: RuntimeBinding,
        stable_prefix: str,
        stable_prefix_sha256: str,
        dynamic_suffix: str,
        dynamic_messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        wire_messages: list[dict[str, Any]] = []
        if dynamic_suffix:
            wire_messages.append({"role": "system", "content": dynamic_suffix})
        for m in dynamic_messages:
            wire_messages.append(strip_internal_message_fields(m))
        return {
            "company_id": item.company_id,
            "agent_id": item.agent_id,
            "run_id": item.run_id,
            "fencing_token": item.fencing_token,
            "provider": binding.provider,
            "model": binding.model,
            "stable_prefix": stable_prefix,
            "stable_prefix_sha256": stable_prefix_sha256,
            "cache_scope_key": (
                f"sd:{item.company_id}:{item.agent_id}:{stable_prefix_sha256[:16]}"
            ),
            "messages": wire_messages,
            "tools": tools,
        }

    def _run_pre_compaction_flush(
        self,
        *,
        item: InboxItem,
        gateway: GatewayClient,
        binding: RuntimeBinding,
        stable_prefix: str,
        stable_prefix_sha256: str,
        dynamic_suffix: str,
        dynamic_messages: list[dict[str, Any]],
        all_tools: list[dict[str, Any]],
        cancel_event: threading.Event,
    ) -> tuple[int, int, int, int]:
        """Step 2A: execute 1 bounded flush turn with ONLY desk.{write,read,list} tools (max 2 calls)."""
        flush_tools = [t for t in all_tools if t.get("name") in _FLUSH_ALLOWED_TOOLS]
        if not any(t.get("name") == "desk.write" for t in flush_tools):
            return 0, 0, 0, 0
        if cancel_event.is_set():
            return 0, 0, 0, 0

        flush_messages = [
            *dynamic_messages,
            {"role": "user", "content": PRE_COMPACTION_FLUSH_PROMPT},
        ]
        try:
            reply = self._post_inference(
                self._build_inference_payload(
                    item=item,
                    binding=binding,
                    stable_prefix=stable_prefix,
                    stable_prefix_sha256=stable_prefix_sha256,
                    dynamic_suffix=dynamic_suffix,
                    dynamic_messages=flush_messages,
                    tools=flush_tools,
                )
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 423:
                return 0, 0, 0, -423
            return 0, 0, 0, 0
        except Exception:  # noqa: BLE001
            return 0, 0, 0, 0

        usage = reply.get("usage") if isinstance(reply.get("usage"), dict) else {}
        in_tok = int(usage.get("input_tokens") or 0)
        cached_tok = int(usage.get("cached_input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        calls_made = 0
        raw_calls = reply.get("tool_calls")
        if isinstance(raw_calls, list):
            for tc in raw_calls[:_FLUSH_MAX_TOOL_CALLS]:
                if cancel_event.is_set() or not isinstance(tc, dict):
                    break
                action = str(tc.get("name") or "")
                if action not in _FLUSH_ALLOWED_TOOLS:
                    continue
                args = tc.get("arguments")
                if not isinstance(args, dict):
                    args = {}
                call_id = str(tc.get("id") or f"flush-{uuid4().hex[:10]}")
                resp = gateway.call(action, args, call_id=call_id)
                calls_made += 1
                if not resp.ok and resp.code in ("paused", "run_fenced"):
                    return in_tok, cached_tok, out_tok, -423
        return in_tok, cached_tok, out_tok, calls_made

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
        prior_messages: tuple[dict[str, Any], ...] = (),
        stable_prefix: str = "",
        dynamic_suffix: str = "",
        stable_prefix_sha256: str = "",
        resumed_uncompacted_turns: int = 0,
        latest_persisted_seq: int = 0,
    ) -> AdapterTurnOutput:
        _ = latest_persisted_seq
        tools = self._build_tools(capabilities)
        effective_stable_prefix = stable_prefix if stable_prefix else system_prompt
        effective_prefix_hash = (
            stable_prefix_sha256
            if stable_prefix_sha256
            else _compute_prefix_hash(effective_stable_prefix, tools)
        )

        # Dynamic messages exclude stable_prefix (transmitted separately for prompt-cache breakpoints).
        dynamic_messages: list[dict[str, Any]] = [dict(m) for m in prior_messages]
        dynamic_messages.append(
            {
                "role": "user",
                "content": user_prompt,
                "_sourdough_current_shift": True,
            }
        )

        total_in = 0
        total_cached = 0
        total_out = 0
        tool_calls_made = 0
        final_text = ""
        compacted_this_turn = False
        compaction_events: list[dict[str, Any]] = []

        def _delta_messages() -> tuple[dict[str, Any], ...]:
            return tuple(
                strip_internal_message_fields(m)
                for m in dynamic_messages
                if m.get("_sourdough_current_shift") is True
                and not is_summary_checkpoint_message(m)
            )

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
                    messages=_delta_messages(),
                    compaction_events=tuple(compaction_events),
                )

            # Stage 2 Compaction check before each inference request (at most once per shift).
            cut_idx, non_summary_before = find_user_cycle_cut(
                dynamic_messages, keep_recent_cycles=2
            )
            est_tokens = estimate_context_tokens(
                dynamic_messages,
                tools,
                stable_prefix=effective_stable_prefix,
            )
            if should_trigger_compaction(
                estimated_tokens=est_tokens,
                context_budget_tokens=self._context_budget_tokens,
                resumed_uncompacted_turns=resumed_uncompacted_turns,
                compacted_this_turn=compacted_this_turn,
                non_summary_before_boundary=non_summary_before,
            ):
                f_in, f_cached, f_out, f_calls = self._run_pre_compaction_flush(
                    item=item,
                    gateway=gateway,
                    binding=binding,
                    stable_prefix=effective_stable_prefix,
                    stable_prefix_sha256=effective_prefix_hash,
                    dynamic_suffix=dynamic_suffix,
                    dynamic_messages=dynamic_messages,
                    all_tools=tools,
                    cancel_event=cancel_event,
                )
                total_in += f_in
                total_cached += f_cached
                total_out += f_out
                if f_calls == -423:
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
                        messages=_delta_messages(),
                        compaction_events=tuple(compaction_events),
                    )
                tool_calls_made += f_calls

                older_slice = dynamic_messages[:cut_idx]
                retained_slice = dynamic_messages[cut_idx:]
                open_receipts = extract_open_receipts(dynamic_messages)
                active_tasks = extract_active_task_refs(dynamic_messages)
                prev_compacted_through = max(
                    (
                        int(m["_sourdough_compacted_through_seq"])
                        for m in older_slice
                        if isinstance(m.get("_sourdough_compacted_through_seq"), int)
                    ),
                    default=0,
                )
                compacted_through = max(
                    prev_compacted_through,
                    max(
                        (
                            int(m["_sourdough_persisted_seq"])
                            for m in older_slice
                            if isinstance(m.get("_sourdough_persisted_seq"), int)
                        ),
                        default=0,
                    ),
                )
                summary_md = summarize_turns_deterministic(
                    older_slice,
                    open_receipts=open_receipts,
                    active_tasks=active_tasks,
                )
                checkpoint_msg = make_summary_checkpoint_message(
                    summary_md, compacted_through_seq=compacted_through
                )
                dynamic_messages = [checkpoint_msg, *retained_slice]
                tokens_after = estimate_context_tokens(
                    dynamic_messages,
                    tools,
                    stable_prefix=effective_stable_prefix,
                )
                compaction_events.append(
                    {
                        "timestamp_ns": time_ns(),
                        "compacted_through_seq": compacted_through,
                        "summary_markdown": summary_md,
                        "open_receipts_snapshot": open_receipts,
                        "active_tasks_refs": active_tasks,
                        "tokens_before": est_tokens,
                        "tokens_after": tokens_after,
                    }
                )
                compacted_this_turn = True

            try:
                reply = self._post_inference(
                    self._build_inference_payload(
                        item=item,
                        binding=binding,
                        stable_prefix=effective_stable_prefix,
                        stable_prefix_sha256=effective_prefix_hash,
                        dynamic_suffix=dynamic_suffix,
                        dynamic_messages=dynamic_messages,
                        tools=tools,
                    )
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
                        messages=_delta_messages(),
                        compaction_events=tuple(compaction_events),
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
                    messages=_delta_messages(),
                    compaction_events=tuple(compaction_events),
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
                    messages=_delta_messages(),
                    compaction_events=tuple(compaction_events),
                )
            except (json.JSONDecodeError, ValueError):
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
                    error_code="invalid_proxy_response",
                    tool_calls_made=tool_calls_made,
                    messages=_delta_messages(),
                    compaction_events=tuple(compaction_events),
                )

            usage = reply.get("usage")
            if isinstance(usage, dict):
                total_in += int(usage.get("input_tokens") or 0)
                total_cached += int(usage.get("cached_input_tokens") or 0)
                total_out += int(usage.get("output_tokens") or 0)

            final_text = str(reply.get("content") or "")
            raw_calls = reply.get("tool_calls")
            if not isinstance(raw_calls, list) or not raw_calls:
                dynamic_messages.append(
                    {
                        "role": "assistant",
                        "content": final_text,
                        "_sourdough_current_shift": True,
                    }
                )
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
                    messages=_delta_messages(),
                    compaction_events=tuple(compaction_events),
                )

            dynamic_messages.append(
                {
                    "role": "assistant",
                    "content": final_text,
                    "tool_calls": raw_calls,
                    "_sourdough_current_shift": True,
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
                        messages=_delta_messages(),
                        compaction_events=tuple(compaction_events),
                    )
                if not isinstance(tc, dict):
                    continue
                action = str(tc.get("name") or "")
                args = tc.get("arguments")
                if not isinstance(args, dict):
                    args = {}
                call_id = str(tc.get("id") or f"proxy-{uuid4().hex[:12]}")
                tool_calls_made += 1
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
                        messages=_delta_messages(),
                        compaction_events=tuple(compaction_events),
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
                        messages=_delta_messages(),
                        compaction_events=tuple(compaction_events),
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
                raw_tool_json = json.dumps(tool_result, sort_keys=True)
                # Stage 1 Compaction: offload tool outputs > 8 KiB to .harness/logs/.
                tool_content = offload_tool_output(
                    desk.desk_root, item.run_id, call_id, raw_tool_json
                )
                dynamic_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": action,
                        "content": tool_content,
                        "_sourdough_current_shift": True,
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
            error_code="max_turns_reached",
            tool_calls_made=tool_calls_made,
            messages=_delta_messages(),
            compaction_events=tuple(compaction_events),
        )


__all__ = ["CompanyProxyAdapter"]
