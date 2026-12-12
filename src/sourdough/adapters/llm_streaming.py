"""Provider-native Server-Sent Events (SSE) incremental streaming accumulators."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sourdough.foundation.errors import PayloadTooLargeError, ServiceUnavailableError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    import httpx

    from sourdough.foundation.ports import StreamDeltaCallback
    from sourdough.foundation.types import CancellationToken


@dataclass(slots=True)
class PartialStreamUsage:
    """Mutable live usage accumulator preserved even if cancellation interrupts SSE mid-stream."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    native_search_calls: int = 0

    def has_usage(self) -> bool:
        """Return True once authoritative billed tokens or native searches were observed."""
        return self.input_tokens > 0 or self.output_tokens > 0 or self.native_search_calls > 0


def _nonneg_int(val: object) -> int:
    return max(0, val) if isinstance(val, int) and not isinstance(val, bool) else 0


def _sync_openai_usage(
    partial: PartialStreamUsage | None,
    usage: dict[str, object],
    search_calls: int = 0,
) -> None:
    if partial is None:
        return
    in_tok = _nonneg_int(usage.get("input_tokens") or usage.get("prompt_tokens"))
    out_tok = _nonneg_int(usage.get("output_tokens") or usage.get("completion_tokens"))
    in_details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
    cached = _nonneg_int(in_details.get("cached_tokens")) if isinstance(in_details, dict) else 0
    partial.input_tokens = max(partial.input_tokens, in_tok)
    partial.output_tokens = max(partial.output_tokens, out_tok)
    partial.cached_input_tokens = max(partial.cached_input_tokens, cached)
    partial.native_search_calls = max(partial.native_search_calls, search_calls)


def _sync_anthropic_usage(
    partial: PartialStreamUsage | None,
    usage: dict[str, object],
    search_blocks: int = 0,
) -> None:
    if partial is None:
        return
    uncached = _nonneg_int(usage.get("input_tokens"))
    cached = _nonneg_int(usage.get("cache_read_input_tokens"))
    cache_create = _nonneg_int(usage.get("cache_creation_input_tokens"))
    out_tok = _nonneg_int(usage.get("output_tokens"))
    srv = usage.get("server_tool_use")
    srv_searches = _nonneg_int(srv.get("web_search_requests")) if isinstance(srv, dict) else 0
    partial.input_tokens = max(partial.input_tokens, uncached + cached + cache_create)
    partial.cached_input_tokens = max(partial.cached_input_tokens, cached)
    partial.cache_creation_input_tokens = max(partial.cache_creation_input_tokens, cache_create)
    partial.output_tokens = max(partial.output_tokens, out_tok)
    partial.native_search_calls = max(partial.native_search_calls, srv_searches, search_blocks)


def _sync_google_usage(
    partial: PartialStreamUsage | None,
    meta: dict[str, object],
    search_calls: int,
) -> None:
    if partial is None:
        return
    in_tok = _nonneg_int(meta.get("promptTokenCount"))
    cached = _nonneg_int(meta.get("cachedContentTokenCount"))
    out_tok = _nonneg_int(meta.get("candidatesTokenCount")) + _nonneg_int(
        meta.get("thoughtsTokenCount")
    )
    partial.input_tokens = max(partial.input_tokens, in_tok)
    partial.cached_input_tokens = max(partial.cached_input_tokens, cached)
    partial.output_tokens = max(partial.output_tokens, out_tok)
    partial.native_search_calls = max(partial.native_search_calls, search_calls)


class StreamCancelledError(Exception):
    """Raised when cancellation interrupts an active SSE response stream."""


def _parse_sse_data_buffer(data_lines: list[str], error_prefix: str) -> dict[str, object] | None:
    if not data_lines:
        return None
    raw = "\n".join(data_lines).strip()
    data_lines.clear()
    if not raw or raw == "[DONE]":
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ServiceUnavailableError(
            "llm_invalid_json", f"{error_prefix} emitted malformed SSE JSON."
        ) from exc
    if not isinstance(parsed, dict):
        raise ServiceUnavailableError(
            "llm_invalid_json", f"{error_prefix} emitted non-object SSE JSON."
        )
    return parsed


def _decode_sse_line(raw_line: bytes, error_prefix: str) -> str:
    try:
        return raw_line.rstrip(b"\r").decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ServiceUnavailableError(
            "llm_invalid_json", f"{error_prefix} emitted non-UTF-8 SSE stream."
        ) from exc


def _drain_sse_lines(
    line_buf: bytearray,
    data_lines: list[str],
    error_prefix: str,
) -> Iterator[dict[str, object]]:
    while (nl := line_buf.find(b"\n")) >= 0:
        line = _decode_sse_line(bytes(line_buf[:nl]), error_prefix)
        del line_buf[: nl + 1]
        if not line:
            ev = _parse_sse_data_buffer(data_lines, error_prefix)
            if ev is not None:
                yield ev
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))


async def _iter_sse_json_events(
    resp: httpx.Response,
    *,
    max_bytes: int,
    error_prefix: str,
    cancel_token: CancellationToken | None,
) -> AsyncIterator[dict[str, object]]:
    total_bytes = 0
    line_buf = bytearray()
    data_lines: list[str] = []
    async for chunk in resp.aiter_bytes():
        if cancel_token is not None and cancel_token.is_cancelled:
            raise StreamCancelledError
        remaining = max_bytes - total_bytes
        if len(chunk) > remaining:
            if remaining > 0:
                line_buf.extend(chunk[:remaining])
                for ev in _drain_sse_lines(line_buf, data_lines, error_prefix):
                    yield ev
            raise PayloadTooLargeError(
                "llm_response_too_large",
                f"{error_prefix} response exceeds {max_bytes} bytes.",
            )
        total_bytes += len(chunk)
        line_buf.extend(chunk)
        for ev in _drain_sse_lines(line_buf, data_lines, error_prefix):
            yield ev
    if line_buf:
        tail = _decode_sse_line(bytes(line_buf), error_prefix)
        if tail.startswith("data:"):
            data_lines.append(tail[5:].lstrip(" "))
    final_ev = _parse_sse_data_buffer(data_lines, error_prefix)
    if final_ev is not None:
        yield final_ev


async def _emit_delta(
    delta: str,
    *,
    on_delta: StreamDeltaCallback | None,
    cancel_token: CancellationToken | None,
) -> None:
    if not delta or on_delta is None:
        return
    if cancel_token is not None and cancel_token.is_cancelled:
        raise StreamCancelledError
    await on_delta(delta)


async def consume_provider_sse_stream(
    resp: httpx.Response,
    *,
    adapter_kind: str,
    max_bytes: int,
    error_prefix: str,
    cancel_token: CancellationToken | None,
    on_delta: StreamDeltaCallback | None,
    partial_usage: PartialStreamUsage | None = None,
) -> dict[str, object]:
    """Consume provider SSE incrementally, forwarding deltas live and returning canonical JSON."""
    if adapter_kind == "openai-native":
        return await _consume_openai_responses_sse(
            resp,
            max_bytes=max_bytes,
            error_prefix=error_prefix,
            cancel_token=cancel_token,
            on_delta=on_delta,
            partial_usage=partial_usage,
        )
    if adapter_kind == "anthropic-native":
        return await _consume_anthropic_sse(
            resp,
            max_bytes=max_bytes,
            error_prefix=error_prefix,
            cancel_token=cancel_token,
            on_delta=on_delta,
            partial_usage=partial_usage,
        )
    if adapter_kind == "google-native":
        return await _consume_google_sse(
            resp,
            max_bytes=max_bytes,
            error_prefix=error_prefix,
            cancel_token=cancel_token,
            on_delta=on_delta,
            partial_usage=partial_usage,
        )
    return await _consume_openai_chat_sse(
        resp,
        max_bytes=max_bytes,
        error_prefix=error_prefix,
        cancel_token=cancel_token,
        on_delta=on_delta,
        partial_usage=partial_usage,
    )


def _count_responses_search_items(raw_output: object) -> int:
    if not isinstance(raw_output, list):
        return 0
    return sum(
        1 for it in raw_output if isinstance(it, dict) and it.get("type") == "web_search_call"
    )


def _extract_responses_abort_details(
    ev: dict[str, object],
    seen_search_calls: int,
) -> tuple[dict[str, object], int]:
    inner = ev.get("response")
    if not isinstance(inner, dict):
        return {}, seen_search_calls
    raw_u = inner.get("usage")
    usage = dict(raw_u) if isinstance(raw_u, dict) else {}
    return usage, max(seen_search_calls, _count_responses_search_items(inner.get("output")))


async def _consume_openai_responses_sse(
    resp: httpx.Response,
    *,
    max_bytes: int,
    error_prefix: str,
    cancel_token: CancellationToken | None,
    on_delta: StreamDeltaCallback | None,
    partial_usage: PartialStreamUsage | None = None,
) -> dict[str, object]:
    completed: dict[str, object] | None = None
    aborted_usage: dict[str, object] | None = None
    seen_search_calls = 0
    async for ev in _iter_sse_json_events(
        resp, max_bytes=max_bytes, error_prefix=error_prefix, cancel_token=cancel_token
    ):
        ev_type = ev.get("type")
        if ev_type in {"response.output_text.delta", "response.refusal.delta"} and isinstance(
            ev.get("delta"), str
        ):
            await _emit_delta(str(ev["delta"]), on_delta=on_delta, cancel_token=cancel_token)
        elif ev_type == "response.output_item.done":
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") == "web_search_call":
                seen_search_calls += 1
                _sync_openai_usage(partial_usage, {}, seen_search_calls)
        elif ev_type == "response.completed":
            inner_done = ev.get("response")
            if isinstance(inner_done, dict):
                completed = dict(inner_done)
                usage, seen_search_calls = _extract_responses_abort_details(ev, seen_search_calls)
                _sync_openai_usage(partial_usage, usage, seen_search_calls)
        elif ev_type in {"error", "response.failed", "response.incomplete"}:
            aborted_usage, seen_search_calls = _extract_responses_abort_details(
                ev, seen_search_calls
            )
            _sync_openai_usage(partial_usage, aborted_usage, seen_search_calls)
            break
    if aborted_usage is not None or completed is None:
        return {
            "output": [],
            "usage": aborted_usage if aborted_usage is not None else {},
            "_observed_search_calls": seen_search_calls,
            "_stream_aborted": True,
        }
    completed["_observed_search_calls"] = seen_search_calls
    return completed


def _accumulate_chat_tool_deltas(
    tool_acc: dict[int, dict[str, str]],
    raw_tcs: object,
) -> None:
    if not isinstance(raw_tcs, list):
        return
    for tc in raw_tcs:
        if not isinstance(tc, dict):
            continue
        raw_idx = tc.get("index")
        idx = raw_idx if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else 0
        slot = tool_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
        tc_id = tc.get("id")
        if isinstance(tc_id, str) and tc_id:
            slot["id"] = tc_id
        fn = tc.get("function")
        if isinstance(fn, dict):
            fn_name = fn.get("name")
            if isinstance(fn_name, str) and fn_name:
                slot["name"] += fn_name
            fn_args = fn.get("arguments")
            if isinstance(fn_args, str):
                slot["arguments"] += fn_args


def _extract_chat_delta_chunks(
    delta: dict[str, object],
    text_parts: list[str],
    refusal_parts: list[str],
    tool_acc: dict[int, dict[str, str]],
) -> list[str]:
    chunks: list[str] = []
    content = delta.get("content")
    if isinstance(content, str) and content:
        text_parts.append(content)
        chunks.append(content)
    refusal = delta.get("refusal")
    if isinstance(refusal, str) and refusal:
        refusal_parts.append(refusal)
        chunks.append(refusal)
    _accumulate_chat_tool_deltas(tool_acc, delta.get("tool_calls"))
    return chunks


def _finalize_chat_sse_payload(
    text_parts: list[str],
    refusal_parts: list[str],
    tool_acc: dict[int, dict[str, str]],
    usage: dict[str, object],
    finish_reason: str | None = None,
) -> dict[str, object]:
    tool_calls = [
        {
            "id": slot["id"],
            "type": "function",
            "function": {"name": slot["name"], "arguments": slot["arguments"]},
        }
        for _, slot in sorted(tool_acc.items())
    ]
    msg: dict[str, object] = {"role": "assistant", "content": "".join(text_parts)}
    if refusal_parts:
        msg["refusal"] = "".join(refusal_parts)
    if tool_calls:
        msg["tool_calls"] = tool_calls
    choice: dict[str, object] = {"message": msg}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    return {"choices": [choice], "usage": usage}


async def _consume_openai_chat_sse(
    resp: httpx.Response,
    *,
    max_bytes: int,
    error_prefix: str,
    cancel_token: CancellationToken | None,
    on_delta: StreamDeltaCallback | None,
    partial_usage: PartialStreamUsage | None = None,
) -> dict[str, object]:
    text_parts: list[str] = []
    refusal_parts: list[str] = []
    tool_acc: dict[int, dict[str, str]] = {}
    usage: dict[str, object] = {}
    finish_reason: str | None = None
    saw_finish = False
    saw_error = False
    async for ev in _iter_sse_json_events(
        resp, max_bytes=max_bytes, error_prefix=error_prefix, cancel_token=cancel_token
    ):
        raw_usage = ev.get("usage")
        if isinstance(raw_usage, dict):
            usage = dict(raw_usage)
            _sync_openai_usage(partial_usage, usage)
        if ev.get("error") is not None:
            saw_error = True
            break
        choices = ev.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            continue
        raw_finish = choices[0].get("finish_reason")
        if raw_finish is not None:
            saw_finish = True
            if isinstance(raw_finish, str):
                finish_reason = raw_finish
        delta = choices[0].get("delta")
        if isinstance(delta, dict):
            for chunk in _extract_chat_delta_chunks(delta, text_parts, refusal_parts, tool_acc):
                await _emit_delta(chunk, on_delta=on_delta, cancel_token=cancel_token)
    if saw_error or not saw_finish:
        return {"choices": [], "usage": usage, "_stream_aborted": True}
    return _finalize_chat_sse_payload(
        text_parts, refusal_parts, tool_acc, usage, finish_reason=finish_reason
    )


def _safe_block_index(ev: dict[str, object]) -> int:
    raw = ev.get("index")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0


def _apply_anthropic_delta(
    idx: int,
    delta: dict[str, object],
    blocks: dict[int, dict[str, object]],
    tool_json_buf: dict[int, list[str]],
) -> str:
    blk = blocks.setdefault(idx, {"type": "text", "text": ""})
    dtype = delta.get("type")
    if dtype == "text_delta" and isinstance(delta.get("text"), str):
        chunk = str(delta["text"])
        blk["text"] = f"{blk.get('text') or ''}{chunk}"
        return chunk
    if dtype == "input_json_delta" and isinstance(delta.get("partial_json"), str):
        tool_json_buf.setdefault(idx, []).append(str(delta["partial_json"]))
    return ""


def _apply_anthropic_usage_and_stop(
    ev: dict[str, object],
    usage: dict[str, object],
) -> str | None:
    ev_type = ev.get("type")
    if ev_type == "message_start":
        msg = ev.get("message")
        if isinstance(msg, dict):
            if isinstance(msg.get("usage"), dict):
                usage.update(msg["usage"])
            raw_sr = msg.get("stop_reason")
            return raw_sr if isinstance(raw_sr, str) else None
    elif ev_type == "message_delta":
        raw_usage = ev.get("usage")
        if isinstance(raw_usage, dict):
            usage.update(raw_usage)
        delta = ev.get("delta")
        if isinstance(delta, dict) and isinstance(delta.get("stop_reason"), str):
            return str(delta["stop_reason"])
    return None


def _apply_anthropic_event(
    ev: dict[str, object],
    blocks: dict[int, dict[str, object]],
    tool_json_buf: dict[int, list[str]],
    usage: dict[str, object],
) -> tuple[str, str | None]:
    ev_type = ev.get("type")
    if ev_type in {"message_start", "message_delta"}:
        return "", _apply_anthropic_usage_and_stop(ev, usage)
    if ev_type == "content_block_start":
        cblk = ev.get("content_block")
        if isinstance(cblk, dict):
            blocks[_safe_block_index(ev)] = dict(cblk)
    elif ev_type == "content_block_delta":
        delta = ev.get("delta")
        if isinstance(delta, dict):
            return _apply_anthropic_delta(_safe_block_index(ev), delta, blocks, tool_json_buf), None
    return "", None


async def _consume_anthropic_sse(
    resp: httpx.Response,
    *,
    max_bytes: int,
    error_prefix: str,
    cancel_token: CancellationToken | None,
    on_delta: StreamDeltaCallback | None,
    partial_usage: PartialStreamUsage | None = None,
) -> dict[str, object]:
    blocks: dict[int, dict[str, object]] = {}
    tool_json_buf: dict[int, list[str]] = {}
    usage: dict[str, object] = {}
    stop_reason: str | None = None
    saw_message_stop = False
    saw_error = False
    async for ev in _iter_sse_json_events(
        resp, max_bytes=max_bytes, error_prefix=error_prefix, cancel_token=cancel_token
    ):
        ev_type = ev.get("type")
        if ev_type == "error":
            saw_error = True
            break
        if ev_type == "message_stop":
            saw_message_stop = True
            continue
        chunk, ev_stop_reason = _apply_anthropic_event(ev, blocks, tool_json_buf, usage)
        if ev_stop_reason is not None:
            stop_reason = ev_stop_reason
        search_blocks = sum(
            1
            for blk in blocks.values()
            if blk.get("type") == "server_tool_use" and blk.get("name") == "web_search"
        )
        _sync_anthropic_usage(partial_usage, usage, search_blocks)
        if chunk:
            await _emit_delta(chunk, on_delta=on_delta, cancel_token=cancel_token)
    search_blocks = sum(
        1
        for blk in blocks.values()
        if blk.get("type") == "server_tool_use" and blk.get("name") == "web_search"
    )
    if saw_error or not saw_message_stop:
        return {
            "content": [],
            "usage": usage,
            "_observed_search_calls": search_blocks,
            "_stream_aborted": True,
        }
    ordered: list[dict[str, object]] = []
    for idx, blk in sorted(blocks.items()):
        if idx in tool_json_buf:
            blk["input"] = "".join(tool_json_buf[idx])
        ordered.append(blk)
    out: dict[str, object] = {
        "content": ordered,
        "usage": usage,
        "_observed_search_calls": search_blocks,
    }
    if stop_reason is not None:
        out["stop_reason"] = stop_reason
    return out


def _collect_google_candidate(
    ev: dict[str, object],
    parts: list[dict[str, object]],
    queries: list[object],
) -> tuple[list[str], bool, str | None]:
    cands = ev.get("candidates")
    if not isinstance(cands, list) or not cands or not isinstance(cands[0], dict):
        return [], False, None
    cand0 = cands[0]
    raw_reason = cand0.get("finishReason")
    finished = raw_reason is not None
    finish_reason = raw_reason if isinstance(raw_reason, str) else None
    gm = cand0.get("groundingMetadata")
    if isinstance(gm, dict) and isinstance(gm.get("webSearchQueries"), list):
        queries.extend(gm["webSearchQueries"])
    deltas: list[str] = []
    content = cand0.get("content")
    if isinstance(content, dict) and isinstance(content.get("parts"), list):
        for part in content["parts"]:
            if not isinstance(part, dict):
                continue
            parts.append(part)
            text = part.get("text")
            if isinstance(text, str) and text and not part.get("thought"):
                deltas.append(text)
    return deltas, finished, finish_reason


async def _consume_google_sse(
    resp: httpx.Response,
    *,
    max_bytes: int,
    error_prefix: str,
    cancel_token: CancellationToken | None,
    on_delta: StreamDeltaCallback | None,
    partial_usage: PartialStreamUsage | None = None,
) -> dict[str, object]:
    parts: list[dict[str, object]] = []
    queries: list[object] = []
    usage_meta: dict[str, object] = {}
    finish_reason: str | None = None
    saw_finish = False
    saw_error = False
    async for ev in _iter_sse_json_events(
        resp, max_bytes=max_bytes, error_prefix=error_prefix, cancel_token=cancel_token
    ):
        raw_meta = ev.get("usageMetadata")
        if isinstance(raw_meta, dict):
            usage_meta = dict(raw_meta)
        if ev.get("error") is not None:
            _sync_google_usage(partial_usage, usage_meta, len(queries))
            saw_error = True
            break
        deltas, finished, ev_finish_reason = _collect_google_candidate(ev, parts, queries)
        _sync_google_usage(partial_usage, usage_meta, len(queries))
        if finished:
            saw_finish = True
        if ev_finish_reason is not None:
            finish_reason = ev_finish_reason
        for chunk in deltas:
            await _emit_delta(chunk, on_delta=on_delta, cancel_token=cancel_token)
    if saw_error or not saw_finish:
        return {
            "candidates": [],
            "usageMetadata": usage_meta,
            "_observed_search_calls": len(queries),
            "_stream_aborted": True,
        }
    cand_out: dict[str, object] = {"content": {"parts": parts}}
    if finish_reason is not None:
        cand_out["finishReason"] = finish_reason
    if queries:
        cand_out["groundingMetadata"] = {"webSearchQueries": queries}
    return {"candidates": [cand_out], "usageMetadata": usage_meta}
