"""Boundary-parsed ShiftReceipt builder & ACP NDJSON parser (ADR-36, REQ-SYS-04)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.foundation.contracts.execution import (
    ShiftActionSummary,
    ShiftActionTrace,
    ShiftExecutionInput,
    ShiftReceipt,
)
from sourdough.foundation.contracts.proxy import UsageRecordInput
from sourdough.foundation.contracts.state_models import ShiftStatus
from sourdough.foundation.scrubbing import scrub_text, scrub_value

MAX_SUMMARY_CHARS = 800
MAX_STORED_ACTIONS = 128


@dataclass(frozen=True, slots=True)
class ParsedAgentOutput:
    """Structured summary extracted once at boundary from raw ACP NDJSON output."""

    assistant_text: str
    error_message: str | None = None
    saw_system_error: bool = False


@dataclass(frozen=True, slots=True)
class ReceiptBuildInput:
    """Grouped boundary inputs for assembling one ShiftReceipt."""

    status: ShiftStatus
    error_code: str | None
    git_status: str
    parsed_output: ParsedAgentOutput
    actions: Sequence[ShiftActionTrace] | ShiftActionSummary = ()
    usage: Sequence[UsageRecordInput] = ()
    changed_files: Sequence[str] = ()
    branches_pushed: Sequence[str] = ()
    repo_changed: bool = False


def _extract_content_text(content: Any) -> str:
    if isinstance(content, dict) and content.get("type") == "text":
        txt = content.get("text")
        return txt if isinstance(txt, str) else ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "".join(parts)
    return ""


def _extract_acp_text(obj: dict[str, Any]) -> tuple[str, bool]:
    """Return `(assistant_text_chunk, is_turn_boundary)` excluding thoughts, tools & errors."""
    if obj.get("type") == "systemError" or obj.get("error") is not None:
        return "", False
    params = obj.get("params")
    if isinstance(params, dict):
        update = params.get("update")
        if isinstance(update, dict):
            update_kind = update.get("sessionUpdate")
            if isinstance(update_kind, str) and update_kind != "agent_message_chunk":
                return "", update_kind in {"tool_call", "tool_call_update"}
            return _extract_content_text(update.get("content")), False
    text_val = obj.get("text") or obj.get("message")
    return (text_val if isinstance(text_val, str) else ""), False


def _extract_acp_error(obj: dict[str, Any]) -> tuple[bool, str | None]:
    is_sys_err = obj.get("type") == "systemError"
    err_obj = obj.get("error")
    if err_obj is not None:
        if isinstance(err_obj, dict) and isinstance(err_obj.get("message"), str):
            return True, err_obj["message"]
        return True, str(err_obj)
    if not is_sys_err:
        return False, None
    msg = obj.get("message")
    return True, msg if isinstance(msg, str) else "systemError"


def _iter_json_dicts(raw_out: str) -> tuple[bool, list[dict[str, Any]]]:
    parsed: list[dict[str, Any]] = []
    for line in raw_out.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            parsed.append(obj)
    return bool(parsed), parsed


def parse_acp_ndjson(stdout: bytes, stderr: bytes = b"") -> ParsedAgentOutput:
    """Parse ACP NDJSON chunks once at boundary into scrubbed human-readable summary."""
    raw_out = stdout.decode("utf-8", errors="replace")
    parsed_any, objects = _iter_json_dicts(raw_out)
    chunks: list[str] = []
    error_msg: str | None = None
    saw_sys_err = False
    need_sep = False

    for obj in objects:
        is_sys, maybe_err = _extract_acp_error(obj)
        saw_sys_err = saw_sys_err or is_sys
        if maybe_err is not None:
            error_msg = maybe_err
        txt, is_boundary = _extract_acp_text(obj)
        if is_boundary and chunks:
            need_sep = True
        if txt:
            if need_sep and chunks and not chunks[-1].endswith("\n") and not txt.startswith("\n"):
                chunks.append("\n")
            need_sep = False
            chunks.append(txt)

    if not parsed_any and raw_out.strip():
        chunks.append(raw_out.strip())

    raw_err = stderr.decode("utf-8", errors="replace").strip()
    if error_msg is None and raw_err:
        error_msg = raw_err[:300]

    combined = "".join(chunks).strip()
    if len(combined) > MAX_SUMMARY_CHARS:
        combined = combined[-MAX_SUMMARY_CHARS:]
    return ParsedAgentOutput(
        assistant_text=scrub_text(combined),
        error_message=scrub_text(error_msg) if error_msg else None,
        saw_system_error=saw_sys_err,
    )


def _resolve_action_stats(
    actions: Sequence[ShiftActionTrace] | ShiftActionSummary,
) -> tuple[tuple[ShiftActionTrace, ...], int, int, int, int]:
    if isinstance(actions, ShiftActionSummary):
        stored = tuple(actions.traces[:MAX_STORED_ACTIONS])
        extra_omitted = max(0, len(actions.traces) - len(stored))
        return (
            stored,
            actions.total_actions,
            actions.mutating_actions,
            actions.denied_actions,
            actions.omitted_actions + extra_omitted,
        )
    all_traces = tuple(actions)
    stored = all_traces[:MAX_STORED_ACTIONS]
    mutating = sum(1 for a in all_traces if a.mutating and a.outcome == "allowed")
    denied = sum(1 for a in all_traces if a.outcome == "denied")
    omitted = len(all_traces) - len(stored)
    return stored, len(all_traces), mutating, denied, omitted


def build_shift_receipt(shift: ShiftExecutionInput, details: ReceiptBuildInput) -> ShiftReceipt:
    """Assemble one authoritative ShiftReceipt and compute exact no_op semantics."""
    action_tuple, total_actions, mutating_count, denied_actions, omitted_actions = (
        _resolve_action_stats(details.actions)
    )
    pushed = tuple(dict.fromkeys(b for b in details.branches_pushed if b))
    no_op = (
        details.status == "succeeded"
        and details.git_status == "clean"
        and not details.repo_changed
        and mutating_count == 0
        and len(pushed) == 0
    )
    summary = (
        details.parsed_output.assistant_text
        or details.parsed_output.error_message
        or details.git_status
    )
    if len(summary) > MAX_SUMMARY_CHARS:
        summary = summary[:MAX_SUMMARY_CHARS]
    return ShiftReceipt(
        shift_id=shift.shift_id,
        agent_id=shift.agent_id,
        shift_kind=shift.shift_kind,
        session_scope=shift.session_scope,
        status=details.status,
        no_op=no_op,
        error_code=details.error_code,
        mutating_action_count=mutating_count,
        total_actions=total_actions,
        denied_actions=denied_actions,
        omitted_actions=omitted_actions,
        actions=action_tuple,
        llm_requests=sum(u.request_count for u in details.usage),
        input_tokens=sum(u.input_tokens for u in details.usage),
        cached_tokens=sum(u.cached_tokens for u in details.usage),
        peak_context_tokens=max((u.peak_context_tokens for u in details.usage), default=0),
        output_tokens=sum(u.output_tokens for u in details.usage),
        reasoning_tokens=sum(u.reasoning_tokens for u in details.usage),
        changed_files=tuple(details.changed_files),
        branches_pushed=pushed,
        outcome_summary=scrub_text(summary),
    )


def serialize_receipt(receipt: ShiftReceipt) -> dict[str, Any]:
    """Serialize a ShiftReceipt into a scrubbed JSON-safe dict for AgentStateDir JSONL."""
    payload: dict[str, Any] = {
        "shift_id": receipt.shift_id,
        "agent_id": receipt.agent_id,
        "shift_kind": receipt.shift_kind,
        "session_scope": receipt.session_scope,
        "status": receipt.status,
        "no_op": receipt.no_op,
        "error_code": receipt.error_code,
        "mutating_action_count": receipt.mutating_action_count,
        "total_actions": receipt.total_actions,
        "denied_actions": receipt.denied_actions,
        "omitted_actions": receipt.omitted_actions,
        "actions": [
            {
                "action": a.action,
                "mutating": a.mutating,
                "outcome": a.outcome,
                "error_code": a.error_code,
                "resource": a.resource,
            }
            for a in receipt.actions
        ],
        "llm_requests": receipt.llm_requests,
        "input_tokens": receipt.input_tokens,
        "cached_tokens": receipt.cached_tokens,
        "peak_context_tokens": receipt.peak_context_tokens,
        "output_tokens": receipt.output_tokens,
        "reasoning_tokens": receipt.reasoning_tokens,
        "changed_files": list(receipt.changed_files),
        "branches_pushed": list(receipt.branches_pushed),
        "outcome_summary": receipt.outcome_summary,
    }
    scrubbed = scrub_value(payload)
    return scrubbed if isinstance(scrubbed, dict) else payload
