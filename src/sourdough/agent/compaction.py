"""Two-stage context compaction: Stage 1 tool offloading + Stage 2 Pre-Compaction Flush & atomic cycle slicing.

Zone 1 (Agent) pure-stdlib module with zero SQLite, CompanyVault, or Zone 2 dependencies.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from ..foundation import desk_fs
from .sessions import is_memory_reference_message, is_summary_checkpoint_message

TOOL_OFFLOAD_THRESHOLD_BYTES = 8_192
TOOL_OFFLOAD_PREVIEW_BYTES = 1_024
DEFAULT_CONTEXT_BUDGET_TOKENS = 128_000
COMPACTION_TRIGGER_RATIO = 0.65
COMPACTION_TURN_THRESHOLD = 40

PRE_COMPACTION_FLUSH_PROMPT = (
    "Context compaction imminent. Persist any durable facts, decisions, or multi-shift "
    "task progress to memory/YYYY-MM-DD.md (with mode='append') or memory/tasks/<slug>.md "
    "via desk.write before older turns are summarized. Reply briefly when done."
)

_SAFE_LOG_COMPONENT_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_TASK_REF_RE = re.compile(r"memory/tasks/[a-z0-9][a-z0-9-]{0,63}\.md")
_POINTER_ID_RE = re.compile(
    r"\b(?:apr|art|ch|ev|inb|msg|ord|run|tmr)-[A-Za-z0-9_-]{3,40}\b"
)
OPEN_RECEIPT_TRAILER_PREFIX = "<!-- sourdough:open_receipt "
CLOSED_RECEIPT_TRAILER_PREFIX = "<!-- sourdough:closed_receipt "
_TRAILER_SUFFIX = " -->"


def _safe_log_id(raw: str, fallback: str) -> str:
    cleaned = _SAFE_LOG_COMPONENT_RE.sub("_", (raw or "").strip()).strip("._-")
    cleaned = cleaned.replace("..", "_")
    if not cleaned:
        cleaned = fallback
    cleaned = cleaned[:64]
    if desk_fs.SAFE_NAME_RE.fullmatch(cleaned) is None:
        return fallback
    return cleaned


def _measure_log_dir(
    run_dir: Path, *, exclude_file: Path | None = None
) -> tuple[int, int]:
    """Return (file_count, total_bytes) for regular non-symlink files inside a run log dir."""
    files = 0
    total = 0
    if not run_dir.exists() or run_dir.is_symlink() or not run_dir.is_dir():
        return 0, 0
    excl = exclude_file.absolute() if exclude_file is not None else None
    try:
        for child in run_dir.iterdir():
            if child.is_symlink() or not child.is_file():
                continue
            if excl is not None and child.absolute() == excl:
                continue
            try:
                total += child.stat().st_size
                files += 1
            except OSError:
                continue
    except OSError:
        return files, total
    return files, total


def _cap_offload_payload(raw_content: str, max_file_bytes: int) -> tuple[str, bytes]:
    raw_bytes = raw_content.encode("utf-8")
    if len(raw_bytes) <= max_file_bytes:
        return raw_content, raw_bytes
    marker = f"\n[OFFLOADED PAYLOAD TRUNCATED AT {max_file_bytes}-BYTE PER-FILE CAP]\n"
    marker_bytes = marker.encode("utf-8")
    keep = max(0, max_file_bytes - len(marker_bytes))
    head = raw_bytes[:keep].decode("utf-8", errors="ignore")
    capped = head + marker
    capped_bytes = capped.encode("utf-8")
    if len(capped_bytes) > max_file_bytes:
        capped = capped_bytes[:max_file_bytes].decode("utf-8", errors="ignore")
        capped_bytes = capped.encode("utf-8")
    return capped, capped_bytes


def offload_tool_output(
    desk_root: Path,
    run_id: str,
    call_id: str,
    raw_content: str,
    *,
    reader_tool: str = "desk.read",
    scope_thread_key: str | None = None,
    max_file_bytes: int = desk_fs.HARNESS_LOG_MAX_FILE_BYTES,
    max_run_bytes: int = desk_fs.HARNESS_LOG_MAX_RUN_BYTES,
    max_run_files: int = desk_fs.HARNESS_LOG_MAX_RUN_FILES,
    max_desk_bytes: int = desk_fs.HARNESS_LOG_MAX_DESK_BYTES,
    max_desk_files: int = desk_fs.HARNESS_LOG_MAX_DESK_FILES,
) -> str:
    """Stage 1: offload >8 KiB tool JSON payloads to .harness/logs/<run_id>/<call_id>.txt (0o600) within strict quotas."""
    raw_bytes = raw_content.encode("utf-8")
    if len(raw_bytes) <= TOOL_OFFLOAD_THRESHOLD_BYTES:
        return raw_content

    preview = raw_bytes[:TOOL_OFFLOAD_PREVIEW_BYTES].decode("utf-8", errors="ignore")
    payload_text, payload_bytes = _cap_offload_payload(
        raw_content, max(TOOL_OFFLOAD_PREVIEW_BYTES, int(max_file_bytes))
    )
    payload_len = len(payload_bytes)

    root = desk_root.absolute()
    safe_run = _safe_log_id(run_id, "run")
    safe_call = _safe_log_id(call_id, "call")
    rel_path = f".harness/logs/{safe_run}/{safe_call}.txt"
    logs_dir = root / ".harness" / "logs"
    run_dir = logs_dir / safe_run
    target = run_dir / f"{safe_call}.txt"

    with desk_fs.desk_lock(root):
        run_files, run_bytes = _measure_log_dir(run_dir, exclude_file=target)
        if (run_files + 1) > max_run_files or (run_bytes + payload_len) > max_run_bytes:
            return (
                f"{preview}\n"
                f"[OFFLOAD SKIPPED: {len(raw_bytes)} bytes not saved — per-run log quota "
                f"({max_run_files} files / {max_run_bytes} bytes) reached; refine tool query "
                f"or inspect earlier logs via {reader_tool}]\n"
            )

        other_runs: list[tuple[int, str, Path, int, int]] = []
        total_files = run_files
        total_bytes = run_bytes
        if logs_dir.exists() and not logs_dir.is_symlink() and logs_dir.is_dir():
            for d in logs_dir.iterdir():
                if (
                    d.is_symlink()
                    or not d.is_dir()
                    or d.name.startswith(".")
                    or d.name == safe_run
                ):
                    continue
                d_files, d_bytes = _measure_log_dir(d)
                try:
                    mtime = int(d.stat().st_mtime_ns)
                except OSError:
                    mtime = 0
                other_runs.append((mtime, d.name, d, d_files, d_bytes))
                total_files += d_files
                total_bytes += d_bytes

        if (total_files + 1) > max_desk_files or (
            total_bytes + payload_len
        ) > max_desk_bytes:
            other_runs.sort(key=lambda entry: (entry[0], entry[1]))
            for _mtime, _name, d_path, d_files, d_bytes in other_runs:
                if (total_files + 1) <= max_desk_files and (
                    total_bytes + payload_len
                ) <= max_desk_bytes:
                    break
                try:
                    shutil.rmtree(d_path, ignore_errors=False)
                    desk_fs.remove_file_scope_prefix(
                        root, f".harness/logs/{d_path.name}/"
                    )
                    total_files -= d_files
                    total_bytes -= d_bytes
                except OSError:
                    continue

        if (total_files + 1) > max_desk_files or (
            total_bytes + payload_len
        ) > max_desk_bytes:
            return (
                f"{preview}\n"
                f"[OFFLOAD SKIPPED: {len(raw_bytes)} bytes not saved — per-desk log quota "
                f"({max_desk_files} files / {max_desk_bytes} bytes) reached; refine tool query]\n"
            )

        if scope_thread_key:
            desk_fs.record_file_scope(root, rel_path, scope_thread_key)
        desk_fs.write_text_atomic(root, target, payload_text)

    return (
        f"{preview}\n"
        f"[OFFLOADED: {len(raw_bytes)} bytes saved to {rel_path}; "
        f'use {reader_tool}(path="{rel_path}", offset_line=1, max_lines=200) '
        f"or offset_char=0, max_chars=4000 for long lines to inspect]\n"
    )


def estimate_context_tokens(
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] = (),
    *,
    stable_prefix: str = "",
) -> int:
    """Deterministic char/4 token estimate covering stable_prefix, dynamic messages, and tool schemas."""
    total_chars = len(stable_prefix)
    for m in messages:
        total_chars += len(json.dumps(m, sort_keys=True, ensure_ascii=False))
    if tools:
        total_chars += len(json.dumps(list(tools), sort_keys=True, ensure_ascii=False))
    return total_chars // 4


def find_user_cycle_cut(
    messages: Sequence[Mapping[str, Any]],
    *,
    keep_recent_cycles: int = 2,
) -> tuple[int, int]:
    """Return (cut_index, non_summary_messages_before_boundary).

    Cuts strictly at a real user message boundary (never splitting assistant(tool_calls) from its
    tool responses) and excludes injected compaction summary checkpoints both from cycle counting
    and from non_summary_messages_before_boundary so consecutive turns never loop on a summary.
    """
    keep = max(1, int(keep_recent_cycles))
    user_cycle_indices = [
        idx
        for idx, msg in enumerate(messages)
        if msg.get("role") == "user"
        and not is_summary_checkpoint_message(msg)
        and not is_memory_reference_message(msg)
    ]
    if len(user_cycle_indices) <= keep:
        return 0, 0
    cut_idx = user_cycle_indices[-keep]
    non_summary_before = sum(
        1
        for msg in messages[:cut_idx]
        if msg.get("role") != "system"
        and not is_summary_checkpoint_message(msg)
        and not is_memory_reference_message(msg)
    )
    if non_summary_before <= 0:
        return 0, 0
    return cut_idx, non_summary_before


def extract_receipt_event_from_tool_result(
    parsed: Mapping[str, Any],
) -> tuple[Literal["open", "closed"], dict[str, Any]] | None:
    """Extract structured open/closed approval receipt metadata from a decoded Gateway tool result."""
    data = parsed.get("data")
    if not isinstance(data, Mapping) or not isinstance(data.get("approval"), Mapping):
        return None
    apr = data["approval"]
    aid = str(apr.get("approval_id") or "").strip()
    if not aid:
        return None
    status = str(apr.get("status") or "open")
    if status != "open":
        return "closed", {"approval_id": aid}
    pl = apr.get("payload") if isinstance(apr.get("payload"), Mapping) else {}
    entry: dict[str, Any] = {"approval_id": aid}
    if pl.get("deferred_action"):
        entry["deferred_action"] = pl["deferred_action"]
    if pl.get("deferred_args") is not None:
        entry["deferred_args"] = pl["deferred_args"]
    if pl.get("action_pattern"):
        entry["action_pattern"] = pl["action_pattern"]
    return "open", entry


def _compact_receipt_for_trailer(
    entry: Mapping[str, Any], *, max_bytes: int = 2048
) -> dict[str, Any]:
    """Return a bounded copy of a receipt entry suitable for durable offloaded tool trailers."""
    copy_entry = dict(entry)
    raw = json.dumps(copy_entry, sort_keys=True, ensure_ascii=False).encode("utf-8")
    if len(raw) <= max_bytes:
        return copy_entry
    d_args = copy_entry.get("deferred_args")
    if isinstance(d_args, Mapping):
        compact_args: dict[str, Any] = {}
        for k, v in d_args.items():
            if isinstance(v, str) and len(v) > 256:
                compact_args[str(k)] = v[:256] + "...[truncated]"
            else:
                compact_args[str(k)] = v
        copy_entry["deferred_args"] = compact_args
        copy_entry["_deferred_args_truncated"] = True
        copy_entry["recovery_action"] = "approval.list"
        raw2 = json.dumps(copy_entry, sort_keys=True, ensure_ascii=False).encode(
            "utf-8"
        )
        if len(raw2) <= max_bytes:
            return copy_entry
    compact_minimal: dict[str, Any] = {
        "approval_id": str(copy_entry.get("approval_id") or "")
    }
    if copy_entry.get("deferred_action"):
        compact_minimal["deferred_action"] = copy_entry["deferred_action"]
    if copy_entry.get("action_pattern"):
        compact_minimal["action_pattern"] = copy_entry["action_pattern"]
    if copy_entry.get("deferred_args") is not None:
        compact_minimal["deferred_args"] = {
            "_truncated": True,
            "recovery_action": "approval.list",
        }
        compact_minimal["recovery_action"] = "approval.list"
    return compact_minimal


def format_receipt_trailer(
    event_kind: Literal["open", "closed"],
    entry: Mapping[str, Any],
    *,
    max_bytes: int = 2048,
) -> str:
    """Serialize compact machine-readable receipt metadata appended after offloaded tool previews."""
    prefix = (
        OPEN_RECEIPT_TRAILER_PREFIX
        if event_kind == "open"
        else CLOSED_RECEIPT_TRAILER_PREFIX
    )
    compact = (
        _compact_receipt_for_trailer(entry, max_bytes=max_bytes)
        if event_kind == "open"
        else {"approval_id": str(entry.get("approval_id") or "")}
    )
    payload_json = json.dumps(compact, sort_keys=True, ensure_ascii=False).replace(
        "-->", "--\\u003e"
    )
    return f"{prefix}{payload_json}{_TRAILER_SUFFIX}\n"


def _parse_receipt_trailers(
    content: str,
    open_by_id: dict[str, dict[str, Any]],
    closed_ids: set[str],
) -> None:
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith(OPEN_RECEIPT_TRAILER_PREFIX) and stripped.endswith(
            _TRAILER_SUFFIX
        ):
            raw = stripped[
                len(OPEN_RECEIPT_TRAILER_PREFIX) : -len(_TRAILER_SUFFIX)
            ].strip()
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, Mapping):
                aid = str(obj.get("approval_id") or "").strip()
                if aid and aid not in open_by_id:
                    open_by_id[aid] = dict(obj)
        elif stripped.startswith(CLOSED_RECEIPT_TRAILER_PREFIX) and stripped.endswith(
            _TRAILER_SUFFIX
        ):
            raw = stripped[
                len(CLOSED_RECEIPT_TRAILER_PREFIX) : -len(_TRAILER_SUFFIX)
            ].strip()
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, Mapping):
                aid = str(obj.get("approval_id") or "").strip()
                if aid:
                    closed_ids.add(aid)


_BUNDLED_APPROVAL_DECIDED_RE = re.compile(
    r"^\d+\.\s+`approval:decided`\s+\([^)]*resource\s+`([^`]*)`[^)]*\)\s+—\s+(\{.*\})\s*$"
)
_RESOURCE_APPROVAL_LINE_RE = re.compile(
    r"^-\s+Resource:\s+`approval:([A-Za-z0-9_-]{3,64})`\s*$"
)


def _approval_id_from_decision_json(raw_json: str) -> str | None:
    """Extract ONLY the top-level decided approval_id from an approval:decided JSON payload."""
    try:
        obj = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, Mapping):
        return None
    ev_payload = obj.get("event_payload")
    if isinstance(ev_payload, Mapping):
        raw_aid = ev_payload.get("approval_id")
        if isinstance(raw_aid, str) and raw_aid.strip():
            return raw_aid.strip()
    raw_top = obj.get("approval_id")
    if isinstance(raw_top, str) and raw_top.strip():
        return raw_top.strip()
    return None


def _extract_decided_approval_ids_from_user_message(content: str) -> list[str]:
    """Extract approval IDs strictly from structured approval:decided event headers/payloads."""
    stripped = (content or "").strip()
    if not stripped:
        return []
    found: list[str] = []

    if stripped.startswith("Inbox Event: `approval:decided`"):
        payload_aid: str | None = None
        resource_aid: str | None = None
        for line in stripped.splitlines():
            s = line.strip()
            if s.startswith("- Payload:"):
                payload_aid = _approval_id_from_decision_json(
                    s[len("- Payload:") :].strip()
                )
            else:
                m_res = _RESOURCE_APPROVAL_LINE_RE.match(s)
                if m_res:
                    resource_aid = m_res.group(1).strip()
        chosen = payload_aid or resource_aid
        if chosen:
            found.append(chosen)
        return found

    if stripped.startswith("Inbox Batch:"):
        for line in stripped.splitlines():
            m = _BUNDLED_APPROVAL_DECIDED_RE.match(line.strip())
            if not m:
                continue
            res_ref, raw_json = m.group(1).strip(), m.group(2).strip()
            aid = _approval_id_from_decision_json(raw_json)
            if not aid and res_ref.startswith("approval:"):
                cand = res_ref[len("approval:") :].strip()
                if cand:
                    aid = cand
            if aid:
                found.append(aid)
        return found

    if stripped.startswith("approval:decided "):
        tail = stripped[len("approval:decided ") :].strip()
        if tail.startswith("{"):
            aid = _approval_id_from_decision_json(tail)
            if aid:
                found.append(aid)

    return found


def extract_open_receipts(
    messages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Extract pending approval receipts (approval_id, deferred_action, deferred_args) from messages.

    Recovers previously compacted open receipts carried on summary checkpoint messages and
    offloaded tool results before applying subsequent tool outputs and ``approval:decided`` resolutions.
    """
    open_by_id: dict[str, dict[str, Any]] = {}
    closed_ids: set[str] = set()

    for msg in messages:
        role = msg.get("role")
        content = str(msg.get("content") or "")
        if is_summary_checkpoint_message(msg):
            carried = msg.get("_sourdough_open_receipts")
            if isinstance(carried, list):
                for raw_entry in carried:
                    if not isinstance(raw_entry, Mapping):
                        continue
                    aid = str(raw_entry.get("approval_id") or "").strip()
                    if aid:
                        open_by_id[aid] = dict(raw_entry)
            for line in content.splitlines():
                stripped = line.strip()
                prefix = "- Open Approval Receipt:"
                if stripped.startswith(prefix):
                    raw_json = stripped[len(prefix) :].strip()
                    try:
                        parsed_rcpt = json.loads(raw_json)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed_rcpt, Mapping):
                        aid = str(parsed_rcpt.get("approval_id") or "").strip()
                        if aid and aid not in open_by_id:
                            open_by_id[aid] = dict(parsed_rcpt)
            continue
        if role == "tool":
            carried_tool = msg.get("_sourdough_open_receipts")
            if isinstance(carried_tool, list):
                for raw_entry in carried_tool:
                    if not isinstance(raw_entry, Mapping):
                        continue
                    aid = str(raw_entry.get("approval_id") or "").strip()
                    if aid:
                        open_by_id[aid] = dict(raw_entry)
            closed_tool = msg.get("_sourdough_closed_receipt_ids")
            if isinstance(closed_tool, list):
                for raw_aid in closed_tool:
                    aid = str(raw_aid or "").strip()
                    if aid:
                        closed_ids.add(aid)
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, Mapping):
                ev = extract_receipt_event_from_tool_result(parsed)
                if ev is not None:
                    ev_kind, ev_payload = ev
                    aid = str(ev_payload.get("approval_id") or "").strip()
                    if aid:
                        if ev_kind == "open":
                            open_by_id[aid] = dict(ev_payload)
                        else:
                            closed_ids.add(aid)
            else:
                _parse_receipt_trailers(content, open_by_id, closed_ids)
        elif role == "assistant" and "<!-- sourdough:" in content:
            _parse_receipt_trailers(content, open_by_id, closed_ids)
        elif role == "user":
            for aid in _extract_decided_approval_ids_from_user_message(content):
                closed_ids.add(aid)

    return [v for k, v in sorted(open_by_id.items()) if k not in closed_ids]


def extract_active_task_refs(messages: Sequence[Mapping[str, Any]]) -> list[str]:
    """Collect unique memory/tasks/<slug>.md pointers referenced in messages."""
    found: set[str] = set()
    for msg in messages:
        text = json.dumps(msg, sort_keys=True, ensure_ascii=False)
        for match in _TASK_REF_RE.findall(text):
            found.add(match)
    return sorted(found)


def summarize_turns_deterministic(
    older_messages: Sequence[Mapping[str, Any]],
    *,
    open_receipts: Sequence[Mapping[str, Any]] = (),
    active_tasks: Sequence[str] = (),
) -> str:
    """Zero-token structured extractive digest preserving actions, ID pointers, and pending work."""
    completed: list[str] = []
    pointers: set[str] = set()
    facts: list[str] = []

    for msg in older_messages:
        role = str(msg.get("role") or "")
        if role == "system":
            continue
        content = str(msg.get("content") or "").strip()
        for ptr in _POINTER_ID_RE.findall(content):
            pointers.add(ptr)
        for tref in _TASK_REF_RE.findall(content):
            pointers.add(tref)

        if is_summary_checkpoint_message(msg):
            # Carry forward a compact slice of prior checkpoint lines.
            for line in content.splitlines():
                s = line.strip()
                if s.startswith("- ") and len(facts) < 12:
                    facts.append(s[2:180])
            continue

        if role == "assistant":
            tcs = msg.get("tool_calls") or []
            if isinstance(tcs, list) and tcs:
                names = [
                    str(tc.get("name") or "") for tc in tcs if isinstance(tc, Mapping)
                ]
                if names:
                    completed.append(f"Called tools: {', '.join(names)}")
            if content:
                snippet = " ".join(content.split())[:180]
                completed.append(f"Assistant: {snippet}")
        elif role == "tool":
            tname = str(msg.get("name") or "tool")
            snippet = " ".join(content.split())[:140]
            completed.append(f"Tool `{tname}` -> {snippet}")
        elif role == "user" and content:
            snippet = " ".join(content.split())[:180]
            facts.append(f"Request: {snippet}")

    lines: list[str] = ["## Completed Actions"]
    if completed:
        for item in completed[-12:]:
            lines.append(f"- {item}")
    else:
        lines.append("- (no prior tool or assistant actions recorded)")

    lines.append("")
    lines.append("## Key Facts & ID Pointers")
    if pointers:
        lines.append(f"- Referenced IDs & Files: {', '.join(sorted(pointers)[:24])}")
    for fact in facts[-8:]:
        lines.append(f"- {fact}")
    if not pointers and not facts:
        lines.append("- (no key pointers extracted)")

    lines.append("")
    lines.append("## Pending Work")
    if open_receipts:
        for rcpt in open_receipts:
            compact_rcpt = _compact_receipt_for_trailer(rcpt, max_bytes=1024)
            lines.append(
                f"- Open Approval Receipt: {json.dumps(compact_rcpt, sort_keys=True)}"
            )
    if active_tasks:
        for tref in active_tasks:
            lines.append(f"- Active Task File: `{tref}`")
    if not open_receipts and not active_tasks:
        lines.append("- Continue with current Inbox shift and active objectives.")

    return "\n".join(lines) + "\n"


def should_trigger_compaction(
    *,
    estimated_tokens: int,
    context_budget_tokens: int,
    resumed_uncompacted_turns: int,
    compacted_this_turn: bool,
    non_summary_before_boundary: int,
) -> bool:
    """Return True strictly when Stage 2 compaction should run without entering a no-op loop."""
    if compacted_this_turn or non_summary_before_boundary <= 0:
        return False
    token_threshold = int(context_budget_tokens * COMPACTION_TRIGGER_RATIO)
    return (
        estimated_tokens >= token_threshold
        or resumed_uncompacted_turns > COMPACTION_TURN_THRESHOLD
    )


__all__ = [
    "CLOSED_RECEIPT_TRAILER_PREFIX",
    "COMPACTION_TRIGGER_RATIO",
    "COMPACTION_TURN_THRESHOLD",
    "DEFAULT_CONTEXT_BUDGET_TOKENS",
    "OPEN_RECEIPT_TRAILER_PREFIX",
    "PRE_COMPACTION_FLUSH_PROMPT",
    "TOOL_OFFLOAD_PREVIEW_BYTES",
    "TOOL_OFFLOAD_THRESHOLD_BYTES",
    "estimate_context_tokens",
    "extract_active_task_refs",
    "extract_open_receipts",
    "extract_receipt_event_from_tool_result",
    "find_user_cycle_cut",
    "format_receipt_trailer",
    "offload_tool_output",
    "should_trigger_compaction",
    "summarize_turns_deterministic",
]
