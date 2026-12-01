"""Canonical append-only JSONL session store and deterministic Resume vs Fresh routing (Zone 1).

Canonical sessions live in:
    <desk_root>/.harness/sessions/<safe_thread_key>.jsonl (0o600, O_NOFOLLOW, fsync)

Zero SQLite, CompanyVault, or Zone 2 imports.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import time_ns
from typing import Any, Literal
from uuid import uuid4

from ..errors import DomainRefused
from ..foundation import desk_fs
from ..foundation.contracts import CapabilityCatalog, InboxItem, RuntimeBinding
from ..foundation.logging_utils import get_logger, log_scrubbed
from ..foundation.patterns import session_batch_thread_key

_LOGGER = get_logger("agent.sessions")

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

SESSION_MAX_AGE_NS = 7 * 86_400 * 1_000_000_000
SESSION_MAX_TURNS = 100
SESSION_RECORD_MAX_BYTES = desk_fs.SESSION_RECORD_MAX_BYTES
SESSION_FILE_MAX_BYTES = desk_fs.SESSION_FILE_MAX_BYTES
SESSION_TOTAL_ACTIVE_MAX_BYTES = desk_fs.SESSION_TOTAL_ACTIVE_MAX_BYTES
SESSION_TOTAL_ARCHIVE_MAX_BYTES = desk_fs.SESSION_TOTAL_ARCHIVE_MAX_BYTES
SUMMARY_CHECKPOINT_MARKER = "<!-- sourdough:compaction_summary -->"
MEMORY_REFERENCE_MARKER = "<!-- sourdough:memory_index_reference -->"
_SESSION_RECORD_TRUNC_SUFFIX = "...[truncated for session record limit]"
_ROLLOVER_FOOTER_GRACE_BYTES = 4_096


def compute_capability_snapshot(
    capabilities: CapabilityCatalog,
) -> tuple[str, list[str], dict[str, list[str]]]:
    """Compute canonical (capability_digest, authorized_actions, authorized_resources)."""
    actions_set: set[str] = set()
    resources: dict[str, set[str]] = {}
    for cap in capabilities.authorized:
        actions_set.add(cap.action)
        pats = cap.resource_patterns if cap.resource_patterns else ("*",)
        bucket = resources.setdefault(cap.action, set())
        for p in pats:
            clean = str(p).strip()
            if clean:
                bucket.add(clean)
    authorized_actions = sorted(actions_set)
    authorized_resources = {
        act: sorted(resources.get(act) or {"*"}) for act in authorized_actions
    }
    digest = sha256(
        json.dumps(
            {
                "actions": authorized_actions,
                "resources": authorized_resources,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return digest, authorized_actions, authorized_resources


def binding_to_dict(binding: RuntimeBinding) -> dict[str, str]:
    return {
        "provider": binding.provider,
        "model": binding.model,
        "adapter": binding.adapter,
    }


def make_summary_checkpoint_message(
    summary_markdown: str,
    *,
    compacted_through_seq: int = 0,
    open_receipts: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build the synthetic user checkpoint message representing a compaction summary."""
    msg: dict[str, Any] = {
        "role": "user",
        "content": f"{SUMMARY_CHECKPOINT_MARKER}\n{summary_markdown}",
        "_sourdough_compaction_summary": True,
        "_sourdough_compacted_through_seq": max(0, int(compacted_through_seq)),
    }
    if open_receipts:
        msg["_sourdough_open_receipts"] = [
            dict(r) for r in open_receipts if isinstance(r, Mapping)
        ]
    return msg


def is_summary_checkpoint_message(msg: Mapping[str, Any]) -> bool:
    if msg.get("_sourdough_compaction_summary") is True:
        return True
    content = msg.get("content")
    return isinstance(content, str) and content.startswith(SUMMARY_CHECKPOINT_MARKER)


def make_memory_reference_message(memory_context: str) -> dict[str, Any]:
    """Wrap lower-trust agent-writable MEMORY.md reference data in a user-role message (never system)."""
    return {
        "role": "user",
        "content": f"{MEMORY_REFERENCE_MARKER}\n{memory_context.strip()}",
        "_sourdough_memory_reference": True,
    }


def is_memory_reference_message(msg: Mapping[str, Any]) -> bool:
    if msg.get("_sourdough_memory_reference") is True:
        return True
    content = msg.get("content")
    return isinstance(content, str) and content.startswith(MEMORY_REFERENCE_MARKER)


def strip_internal_message_fields(msg: Mapping[str, Any]) -> dict[str, Any]:
    """Remove internal session-tracking keys before persistence or wire transmission."""
    return {k: v for k, v in msg.items() if not str(k).startswith("_sourdough_")}


@dataclass(frozen=True)
class LoadedSession:
    header: dict[str, Any]
    turns: tuple[dict[str, Any], ...]
    compactions: tuple[dict[str, Any], ...]
    prior_messages: tuple[dict[str, Any], ...]
    max_seq: int
    latest_turn_seq: int
    last_activity_ns: int
    latest_capability_digest: str
    latest_authorized_actions: tuple[str, ...]
    latest_authorized_resources: Mapping[str, tuple[str, ...]]
    uncompacted_turns: int
    truncated_corrupt_tail: bool
    compacted_through_seq: int = 0


@dataclass(frozen=True)
class SessionRouteDecision:
    mode: Literal["resume", "fresh"]
    thread_key: str
    session_path: Path
    resumable_topic: bool
    rollover_reason: str | None
    prior_messages: tuple[dict[str, Any], ...]
    next_seq: int
    latest_persisted_seq: int
    uncompacted_turns: int
    existed: bool
    compacted_through_seq: int = 0


def _extract_receipt_trailer_from_tool_content(content: str) -> str | None:
    """Extract a compact durable receipt trailer from a non-offloaded JSON tool message, if it contains data.approval."""
    if not content:
        return None
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    data = parsed.get("data")
    if not isinstance(data, Mapping) or not isinstance(data.get("approval"), Mapping):
        return None
    apr = data["approval"]
    aid = str(apr.get("approval_id") or "").strip()
    if not aid:
        return None
    status = str(apr.get("status") or "open")
    if status != "open":
        payload = json.dumps(
            {"approval_id": aid}, sort_keys=True, ensure_ascii=False
        ).replace("-->", "--\\u003e")
        return f"<!-- sourdough:closed_receipt {payload} -->"
    pl = apr.get("payload") if isinstance(apr.get("payload"), Mapping) else {}
    raw_entry: dict[str, Any] = {"approval_id": aid}
    if pl.get("deferred_action"):
        raw_entry["deferred_action"] = pl["deferred_action"]
    if pl.get("deferred_args") is not None:
        raw_entry["deferred_args"] = pl["deferred_args"]
    if pl.get("action_pattern"):
        raw_entry["action_pattern"] = pl["action_pattern"]
    compact = _compact_receipt_entry(raw_entry, arg_char_limit=128)
    payload = json.dumps(compact, sort_keys=True, ensure_ascii=False).replace(
        "-->", "--\\u003e"
    )
    if len(payload.encode("utf-8")) > 512:
        compact = _compact_receipt_entry(raw_entry, arg_char_limit=None)
        payload = json.dumps(compact, sort_keys=True, ensure_ascii=False).replace(
            "-->", "--\\u003e"
        )
    return f"<!-- sourdough:open_receipt {payload} -->"


def _collect_trailers_from_messages(messages: Sequence[Mapping[str, Any]]) -> list[str]:
    trailers: list[str] = []
    for m in messages:
        content = str(m.get("content") or "")
        for line in content.splitlines():
            s = line.strip()
            if s.startswith("<!-- sourdough:") and s.endswith("-->"):
                trailers.append(s)
        if m.get("role") == "tool":
            extracted = _extract_receipt_trailer_from_tool_content(content)
            if extracted:
                trailers.append(extracted)
    return list(dict.fromkeys(trailers))


def _truncate_text_preserving_trailers(
    text: str,
    max_chars: int,
    *,
    extra_trailers: Sequence[str] = (),
) -> str:
    if len(text) <= max_chars:
        return text
    trailers = [
        line.strip()
        for line in text.splitlines()
        if line.strip().startswith("<!-- sourdough:") and line.strip().endswith("-->")
    ]
    for tr in extra_trailers:
        if tr and tr not in trailers:
            trailers.append(tr)
    suffix = "\n" + _SESSION_RECORD_TRUNC_SUFFIX
    if trailers:
        suffix += "\n" + "\n".join(trailers)
    head_budget = max(0, max_chars - len(suffix))
    return text[:head_budget] + suffix


def _partition_atomic_message_groups(
    messages: Sequence[Mapping[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Group messages into protocol-valid atomic units so assistant(tool_calls) and tool results never split."""
    groups: list[list[dict[str, Any]]] = []
    idx = 0
    total = len(messages)
    while idx < total:
        msg = dict(messages[idx])
        role = str(msg.get("role") or "")
        tcs = msg.get("tool_calls")
        if role == "assistant" and isinstance(tcs, list) and tcs:
            group = [msg]
            idx += 1
            while idx < total and str(messages[idx].get("role") or "") == "tool":
                group.append(dict(messages[idx]))
                idx += 1
            groups.append(group)
        elif role == "tool":
            # Drop orphaned leading tool result without a preceding assistant tool_call.
            idx += 1
        else:
            groups.append([msg])
            idx += 1
    return groups


def _compact_receipt_entry(
    entry: Mapping[str, Any], *, arg_char_limit: int | None
) -> dict[str, Any]:
    """Return a bounded copy of a pending approval receipt preserving approval_id and recovery metadata."""
    out: dict[str, Any] = {"approval_id": str(entry.get("approval_id") or "")[:128]}
    if entry.get("deferred_action"):
        out["deferred_action"] = str(entry["deferred_action"])[:128]
    if entry.get("action_pattern"):
        out["action_pattern"] = str(entry["action_pattern"])[:128]
    if arg_char_limit is None:
        if entry.get("deferred_args") is not None:
            out["deferred_args"] = {
                "_truncated": True,
                "recovery_action": "approval.list",
            }
            out["recovery_action"] = "approval.list"
        return out
    d_args = entry.get("deferred_args")
    if isinstance(d_args, Mapping):
        compact_args: dict[str, Any] = {}
        truncated_any = False
        for k, v in d_args.items():
            if isinstance(v, str) and len(v) > arg_char_limit:
                compact_args[str(k)] = v[:arg_char_limit] + "...[truncated]"
                truncated_any = True
            else:
                compact_args[str(k)] = v
        out["deferred_args"] = compact_args
        if truncated_any:
            out["_deferred_args_truncated"] = True
            out["recovery_action"] = "approval.list"
    elif d_args is not None:
        raw_arg = str(d_args)
        if len(raw_arg) > arg_char_limit:
            out["deferred_args"] = raw_arg[:arg_char_limit] + "...[truncated]"
            out["_deferred_args_truncated"] = True
            out["recovery_action"] = "approval.list"
        else:
            out["deferred_args"] = d_args
    return out


def _collapse_group_to_summary_msg(
    group: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Collapse an oversized assistant(tool_calls)+tool group into one protocol-valid assistant summary."""
    trailers: list[str] = []
    tool_names: list[str] = []
    for m in group:
        tcs = m.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                if isinstance(tc, Mapping) and tc.get("name"):
                    tool_names.append(str(tc["name"]))
        content = str(m.get("content") or "")
        for line in content.splitlines():
            s = line.strip()
            if s.startswith("<!-- sourdough:") and s.endswith("-->"):
                trailers.append(s)
    label = f"Called {', '.join(tool_names[:12])}" if tool_names else "Tool cycle"
    if len(tool_names) > 12:
        label += f" (+{len(tool_names) - 12} more)"
    body = f"{label} {_SESSION_RECORD_TRUNC_SUFFIX}"
    if trailers:
        body += "\n" + "\n".join(dict.fromkeys(trailers))
    return {"role": "assistant", "content": body}


def _bound_record_bytes(
    entry: Mapping[str, Any], *, max_bytes: int = SESSION_RECORD_MAX_BYTES
) -> bytes:
    """Serialize a JSONL record bounded strictly to <= max_bytes while preserving tool-call pairing and all pending approvals."""
    raw = (
        json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode("utf-8")
    if len(raw) <= max_bytes:
        return raw

    bounded: dict[str, Any] = dict(entry)

    # Pre-extract durable receipt trailers from non-offloaded JSON tool results BEFORE any truncation
    # so shrinking tool JSON can never drop pending/closed approval metadata.
    orig_msgs = entry.get("messages")
    tool_trailers_by_idx: dict[int, tuple[str, ...]] = {}
    if isinstance(orig_msgs, list):
        for idx, m in enumerate(orig_msgs):
            if isinstance(m, Mapping) and m.get("role") == "tool":
                tr = _extract_receipt_trailer_from_tool_content(
                    str(m.get("content") or "")
                )
                if tr:
                    tool_trailers_by_idx[idx] = (tr,)

    # Pass 1: shrink free-text payloads and tool_call argument blobs WITHOUT dropping any tool_call IDs
    # or dropping any pending approval receipts.
    for char_limit in (32_768, 8_192, 2_048, 512, 128):
        if isinstance(bounded.get("final_text"), str):
            bounded["final_text"] = _truncate_text_preserving_trailers(
                bounded["final_text"], char_limit
            )
        if isinstance(bounded.get("summary_markdown"), str):
            bounded["summary_markdown"] = _truncate_text_preserving_trailers(
                bounded["summary_markdown"], char_limit
            )
        msgs = bounded.get("messages")
        if isinstance(msgs, list):
            new_msgs: list[dict[str, Any]] = []
            for idx, m in enumerate(msgs):
                if not isinstance(m, Mapping):
                    continue
                m_copy = dict(m)
                if isinstance(m_copy.get("content"), str):
                    m_copy["content"] = _truncate_text_preserving_trailers(
                        m_copy["content"],
                        char_limit,
                        extra_trailers=tool_trailers_by_idx.get(idx, ()),
                    )
                tcs = m_copy.get("tool_calls")
                if isinstance(tcs, list):
                    # Preserve EVERY tool_call entry so tool_call_id pairing with role="tool" stays valid.
                    trimmed_tcs: list[dict[str, Any]] = []
                    for tc in tcs:
                        if isinstance(tc, Mapping):
                            tc_copy: dict[str, Any] = {
                                "id": str(tc.get("id") or ""),
                                "name": str(tc.get("name") or ""),
                            }
                            args_str = json.dumps(
                                tc.get("arguments"), sort_keys=True, ensure_ascii=False
                            )
                            if len(args_str) <= min(char_limit, 1024):
                                tc_copy["arguments"] = tc.get("arguments")
                            else:
                                tc_copy["arguments"] = {"_truncated": True}
                            trimmed_tcs.append(tc_copy)
                    m_copy["tool_calls"] = trimmed_tcs
                new_msgs.append(m_copy)
            bounded["messages"] = new_msgs
        raw = (
            json.dumps(
                bounded, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            + "\n"
        ).encode("utf-8")
        if len(raw) <= max_bytes:
            return raw

    # Pass 2: compact deferred_args inside open_receipts_snapshot while preserving EVERY pending approval_id
    # and pointing explicitly to approval.list for authoritative recovery (never dropping entries).
    raw_receipts = bounded.get("open_receipts_snapshot")
    if isinstance(raw_receipts, list) and raw_receipts:
        for arg_limit in (256, 64, None):
            bounded["open_receipts_snapshot"] = [
                _compact_receipt_entry(r, arg_char_limit=arg_limit)
                for r in raw_receipts
                if isinstance(r, Mapping) and str(r.get("approval_id") or "").strip()
            ]
            raw = (
                json.dumps(
                    bounded, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                )
                + "\n"
            ).encode("utf-8")
            if len(raw) <= max_bytes:
                return raw

    # Pass 3: drop/collapse whole atomic interaction groups so assistant(tool_calls) and tool results NEVER split,
    # while carrying forward every receipt trailer from dropped or collapsed groups.
    if isinstance(bounded.get("messages"), list):
        groups = _partition_atomic_message_groups(bounded["messages"])
        dropped_trailers: list[str] = []
        # Drop oldest whole groups until the record fits.
        while len(groups) > 1:
            dropped = groups.pop(0)
            for tr in _collect_trailers_from_messages(dropped):
                if tr not in dropped_trailers:
                    dropped_trailers.append(tr)
            prefix_msgs: list[dict[str, Any]] = (
                [
                    {
                        "role": "assistant",
                        "content": _SESSION_RECORD_TRUNC_SUFFIX
                        + "\n"
                        + "\n".join(dropped_trailers),
                    }
                ]
                if dropped_trailers
                else []
            )
            bounded["messages"] = [*prefix_msgs, *(m for grp in groups for m in grp)]
            raw = (
                json.dumps(
                    bounded, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                )
                + "\n"
            ).encode("utf-8")
            if len(raw) <= max_bytes:
                return raw
        # If the single remaining group itself exceeds max_bytes, collapse the entire group cleanly.
        if groups:
            collapsed = _collapse_group_to_summary_msg(groups[-1])
            if dropped_trailers:
                existing_lines = set(str(collapsed["content"]).splitlines())
                extra = [t for t in dropped_trailers if t not in existing_lines]
                if extra:
                    collapsed["content"] = (
                        str(collapsed["content"]) + "\n" + "\n".join(extra)
                    )
            bounded["messages"] = [collapsed]
            raw = (
                json.dumps(
                    bounded, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                )
                + "\n"
            ).encode("utf-8")
            if len(raw) <= max_bytes:
                return raw
        fallback_content = _SESSION_RECORD_TRUNC_SUFFIX
        if dropped_trailers:
            fallback_content += "\n" + "\n".join(dropped_trailers)
        bounded["messages"] = [{"role": "assistant", "content": fallback_content}]
        raw = (
            json.dumps(
                bounded, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            + "\n"
        ).encode("utf-8")
        if len(raw) <= max_bytes:
            return raw

    raise DomainRefused(
        f"Session JSONL record exceeds {max_bytes}-byte limit ({len(raw)} bytes)"
    )


def _append_jsonl_nolock(
    session_path: Path,
    entry: Mapping[str, Any],
    *,
    max_record_bytes: int = SESSION_RECORD_MAX_BYTES,
    max_file_bytes: int = SESSION_FILE_MAX_BYTES,
    allow_rollover_grace: bool = False,
) -> int:
    if session_path.is_symlink():
        raise DomainRefused(
            f"Refused to append to symlink session: {session_path.name}"
        )
    existing_size = 0
    try:
        linfo = os.lstat(session_path)
    except FileNotFoundError:
        linfo = None
    if linfo is not None:
        if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
            raise DomainRefused(
                f"Session path must be a regular file: {session_path.name}"
            )
        if linfo.st_nlink > 1:
            raise DomainRefused(
                f"Session file cannot be hard-linked: {session_path.name}"
            )
        existing_size = int(linfo.st_size)

    encoded = _bound_record_bytes(entry, max_bytes=max_record_bytes)
    cap_limit = max_file_bytes + (
        _ROLLOVER_FOOTER_GRACE_BYTES if allow_rollover_grace else 0
    )
    if existing_size + len(encoded) > cap_limit:
        raise DomainRefused(
            f"Session file {session_path.name} would exceed {max_file_bytes}-byte cap"
        )
    fd = os.open(
        session_path,
        os.O_CREAT | os.O_WRONLY | os.O_APPEND | _O_NOFOLLOW,
        0o600,
    )
    try:
        finfo = os.fstat(fd)
        if not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink > 1:
            raise DomainRefused(f"Invalid session file descriptor: {session_path.name}")
        view = memoryview(encoded)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("Short write to session JSONL")
            written += n
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(session_path, 0o600)
    return len(encoded)


def append_jsonl_entry(
    desk_root: Path, session_path: Path, entry: Mapping[str, Any]
) -> None:
    """Atomically append and fsync a single bounded JSONL record (0o600, O_NOFOLLOW)."""
    with desk_fs.desk_lock(desk_root):
        desk_fs.ensure_private_dir(session_path.parent, root_boundary=desk_root)
        encoded_len = _append_jsonl_nolock(session_path, entry)
        desk_fs.enforce_session_storage_quotas_nolock(
            desk_root.absolute(),
            keep_active_path=session_path,
            reserve_active_bytes=0,
        )
        _ = encoded_len


def load_session(desk_root: Path, session_path: Path) -> LoadedSession | None:
    """Load canonical JSONL session with crash-safe trailing corrupt-line truncation."""
    with desk_fs.desk_lock(desk_root):
        try:
            linfo = os.lstat(session_path)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
            raise DomainRefused(
                f"Session file must be regular non-symlink: {session_path.name}"
            )
        if linfo.st_nlink > 1:
            raise DomainRefused(
                f"Session file cannot be hard-linked: {session_path.name}"
            )

        max_read_bytes = SESSION_FILE_MAX_BYTES + _ROLLOVER_FOOTER_GRACE_BYTES
        if linfo.st_size > max_read_bytes:
            log_scrubbed(
                _LOGGER,
                logging.WARNING,
                "session_jsonl_oversized_rejected",
                session_file=session_path.name,
                file_bytes=int(linfo.st_size),
                max_bytes=max_read_bytes,
            )
            return None

        fd = os.open(session_path, os.O_RDWR | _O_NOFOLLOW)
        truncated_tail = False
        records: list[dict[str, Any]] = []
        try:
            finfo = os.fstat(fd)
            if not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink > 1:
                raise DomainRefused(f"Invalid session descriptor: {session_path.name}")
            if finfo.st_size > max_read_bytes:
                return None
            chunks: list[bytes] = []
            bytes_read = 0
            while bytes_read <= max_read_bytes:
                chunk = os.read(fd, 65_536)
                if not chunk:
                    break
                bytes_read += len(chunk)
                if bytes_read > max_read_bytes:
                    return None
                chunks.append(chunk)
            raw = b"".join(chunks)

            valid_end_offset = 0
            pos = 0
            total = len(raw)
            while pos < total:
                nl = raw.find(b"\n", pos)
                if nl == -1:
                    # Unterminated trailing line from mid-write crash.
                    truncated_tail = True
                    break
                line_bytes = raw[pos:nl]
                next_pos = nl + 1
                stripped = line_bytes.strip()
                if not stripped:
                    valid_end_offset = next_pos
                    pos = next_pos
                    continue
                try:
                    decoded = json.loads(stripped.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    truncated_tail = True
                    break
                if not isinstance(decoded, dict):
                    truncated_tail = True
                    break
                records.append(decoded)
                valid_end_offset = next_pos
                pos = next_pos

            if truncated_tail and valid_end_offset < total:
                os.ftruncate(fd, valid_end_offset)
                os.fsync(fd)
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "session_jsonl_corrupt_tail_truncated",
                    session_file=session_path.name,
                    kept_bytes=valid_end_offset,
                    dropped_bytes=total - valid_end_offset,
                )
        finally:
            os.close(fd)

    if not records:
        return None

    header = next((r for r in records if r.get("type") == "session_header"), None)
    if header is None:
        return None
    turns = [r for r in records if r.get("type") == "turn"]
    compactions = [r for r in records if r.get("type") == "compaction"]

    turns.sort(key=lambda r: int(r.get("seq") or 0))
    compactions.sort(key=lambda r: int(r.get("seq") or 0))

    max_seq = 0
    for rec in (*turns, *compactions):
        max_seq = max(max_seq, int(rec.get("seq") or 0))
    latest_turn_seq = int(turns[-1].get("seq") or 0) if turns else 0

    latest_cap_source = turns[-1] if turns else header
    latest_digest = str(latest_cap_source.get("capability_digest") or "")
    raw_actions = latest_cap_source.get("authorized_actions") or ()
    latest_actions = tuple(sorted(str(a) for a in raw_actions if str(a)))
    raw_res = latest_cap_source.get("authorized_resources") or {}
    latest_resources: dict[str, tuple[str, ...]] = {}
    if isinstance(raw_res, Mapping):
        for act, pats in raw_res.items():
            if isinstance(pats, Sequence) and not isinstance(pats, (str, bytes)):
                latest_resources[str(act)] = tuple(
                    sorted(str(p) for p in pats if str(p))
                )
    for act in latest_actions:
        latest_resources.setdefault(act, ("*",))

    last_activity_ns = int(
        (turns[-1].get("timestamp_ns") if turns else header.get("created_at_ns")) or 0
    )

    prior_messages: list[dict[str, Any]] = []
    compacted_through = 0
    if compactions:
        latest_comp = compactions[-1]
        compacted_through = max(
            (int(c.get("compacted_through_seq") or 0) for c in compactions), default=0
        )
        summary_md = str(latest_comp.get("summary_markdown") or "").strip()
        raw_open_receipts = latest_comp.get("open_receipts_snapshot")
        preserved_receipts = (
            [dict(r) for r in raw_open_receipts if isinstance(r, Mapping)]
            if isinstance(raw_open_receipts, list)
            else []
        )
        if summary_md:
            prior_messages.append(
                make_summary_checkpoint_message(
                    summary_md,
                    compacted_through_seq=compacted_through,
                    open_receipts=preserved_receipts,
                )
            )

    uncompacted_turns = 0
    for t in turns:
        t_seq = int(t.get("seq") or 0)
        if t_seq <= compacted_through:
            continue
        uncompacted_turns += 1
        raw_msgs = t.get("messages")
        if isinstance(raw_msgs, list):
            for m in raw_msgs:
                if isinstance(m, Mapping):
                    copied = dict(m)
                    copied["_sourdough_persisted_seq"] = t_seq
                    prior_messages.append(copied)

    return LoadedSession(
        header=header,
        turns=tuple(turns),
        compactions=tuple(compactions),
        prior_messages=tuple(prior_messages),
        max_seq=max_seq,
        latest_turn_seq=latest_turn_seq,
        last_activity_ns=last_activity_ns,
        latest_capability_digest=latest_digest,
        latest_authorized_actions=latest_actions,
        latest_authorized_resources=latest_resources,
        uncompacted_turns=uncompacted_turns,
        truncated_corrupt_tail=truncated_tail,
        compacted_through_seq=compacted_through,
    )


def _archive_session_nolock(
    desk_root: Path,
    session_path: Path,
    *,
    thread_key: str,
    reason: str,
    prev_digest: str,
    new_digest: str,
    now_ns: int,
) -> Path:
    """Append a rollover entry (if file fits) and move session file into .archive/ within archive byte cap."""
    try:
        _append_jsonl_nolock(
            session_path,
            {
                "v": 1,
                "type": "rollover",
                "timestamp_ns": int(now_ns),
                "reason": reason,
                "previous_capability_digest": prev_digest,
                "new_capability_digest": new_digest,
            },
            allow_rollover_grace=True,
        )
    except DomainRefused:
        pass
    archive_dir = desk_fs.ensure_private_dir(
        session_path.parent / ".archive", root_boundary=desk_root
    )
    archive_path = archive_dir / f"{thread_key}_{int(now_ns)}.jsonl"
    if archive_path.exists():
        archive_path = (
            archive_dir / f"{thread_key}_{int(now_ns)}_{uuid4().hex[:6]}.jsonl"
        )
    os.replace(session_path, archive_path)
    os.chmod(archive_path, 0o600)
    desk_fs.enforce_session_storage_quotas_nolock(
        desk_root.absolute(), keep_archive_path=archive_path
    )
    return archive_path


def archive_session(
    desk_root: Path,
    session_path: Path,
    *,
    thread_key: str,
    reason: str,
    prev_digest: str,
    new_digest: str,
    now_ns: int,
) -> Path:
    """Append a rollover entry and atomically move the session file into .harness/sessions/.archive/."""
    with desk_fs.desk_lock(desk_root):
        return _archive_session_nolock(
            desk_root,
            session_path,
            thread_key=thread_key,
            reason=reason,
            prev_digest=prev_digest,
            new_digest=new_digest,
            now_ns=now_ns,
        )


def _check_rollover_reason(
    loaded: LoadedSession,
    *,
    curr_actions: set[str],
    curr_resources: Mapping[str, Sequence[str]],
    current_binding: Mapping[str, str],
    now_ns: int,
) -> str | None:
    prev_actions = set(loaded.latest_authorized_actions)
    if prev_actions - curr_actions:
        return "capability_revoked"
    for act in prev_actions:
        prev_pats = loaded.latest_authorized_resources.get(act, ("*",))
        curr_pats = curr_resources.get(act, ())
        for prev_p in prev_pats:
            if not any(
                desk_fs.pattern_subsumes(curr_p, prev_p) for curr_p in curr_pats
            ):
                return "capability_narrowed"
    header_binding = loaded.header.get("binding")
    if not isinstance(header_binding, Mapping) or dict(header_binding) != dict(
        current_binding
    ):
        return "binding_changed"
    if (
        loaded.last_activity_ns > 0
        and (now_ns - loaded.last_activity_ns) > SESSION_MAX_AGE_NS
    ):
        return "ttl_expired"
    if len(loaded.turns) >= SESSION_MAX_TURNS:
        return "max_turns_exceeded"
    return None


def resolve_session_route(
    item: InboxItem,
    capabilities: CapabilityCatalog,
    binding: RuntimeBinding,
    stable_prefix_sha256: str,
    desk_root: Path,
    *,
    now_ns: int | None = None,
) -> SessionRouteDecision:
    """Deterministically route an InboxItem to Resume or Fresh Shift with 4 revocation/expiry gates."""
    _ = stable_prefix_sha256
    ts = now_ns if now_ns is not None else time_ns()
    sessions_dir = desk_fs.ensure_private_dir(
        desk_root / ".harness" / "sessions", root_boundary=desk_root
    )
    thread_key = desk_fs.derive_thread_key(
        topic=item.topic,
        resource_ref=item.resource_ref,
        payload=item.payload,
        run_id=item.run_id,
    )
    resumable_topic = (
        session_batch_thread_key(
            topic=item.topic,
            resource_ref=item.resource_ref,
            payload=item.payload,
        )
        is not None
    )
    session_path = sessions_dir / f"{thread_key}.jsonl"

    if not resumable_topic or not session_path.exists():
        return SessionRouteDecision(
            mode="fresh",
            thread_key=thread_key,
            session_path=session_path,
            resumable_topic=resumable_topic,
            rollover_reason=None,
            prior_messages=(),
            next_seq=1,
            latest_persisted_seq=0,
            uncompacted_turns=0,
            existed=False,
        )

    loaded = load_session(desk_root, session_path)
    if loaded is None:
        if session_path.exists() and not session_path.is_symlink():
            archive_dir = desk_fs.ensure_private_dir(
                sessions_dir / ".archive", root_boundary=desk_root
            )
            archive_target = archive_dir / f"{thread_key}_corrupt_{ts}.jsonl"
            with desk_fs.desk_lock(desk_root):
                if session_path.exists() and not session_path.is_symlink():
                    try:
                        sz = int(os.lstat(session_path).st_size)
                    except OSError:
                        sz = 0
                    if sz > SESSION_TOTAL_ARCHIVE_MAX_BYTES:
                        session_path.unlink()
                    else:
                        os.replace(session_path, archive_target)
                        desk_fs.enforce_session_storage_quotas_nolock(
                            desk_root.absolute(), keep_archive_path=archive_target
                        )
            log_scrubbed(
                _LOGGER,
                logging.WARNING,
                "corrupt_session_archived",
                thread_key=thread_key,
                archive_file=archive_target.name,
            )
        return SessionRouteDecision(
            mode="fresh",
            thread_key=thread_key,
            session_path=session_path,
            resumable_topic=resumable_topic,
            rollover_reason="corrupt_session_archived",
            prior_messages=(),
            next_seq=1,
            latest_persisted_seq=0,
            uncompacted_turns=0,
            existed=False,
        )

    curr_digest, curr_actions_list, curr_resources = compute_capability_snapshot(
        capabilities
    )
    rollover_reason = _check_rollover_reason(
        loaded,
        curr_actions=set(curr_actions_list),
        curr_resources=curr_resources,
        current_binding=binding_to_dict(binding),
        now_ns=ts,
    )
    if rollover_reason is not None:
        archive_session(
            desk_root,
            session_path,
            thread_key=thread_key,
            reason=rollover_reason,
            prev_digest=loaded.latest_capability_digest,
            new_digest=curr_digest,
            now_ns=ts,
        )
        return SessionRouteDecision(
            mode="fresh",
            thread_key=thread_key,
            session_path=session_path,
            resumable_topic=resumable_topic,
            rollover_reason=rollover_reason,
            prior_messages=(),
            next_seq=1,
            latest_persisted_seq=0,
            uncompacted_turns=0,
            existed=False,
        )

    return SessionRouteDecision(
        mode="resume",
        thread_key=thread_key,
        session_path=session_path,
        resumable_topic=resumable_topic,
        rollover_reason=None,
        prior_messages=loaded.prior_messages,
        next_seq=loaded.max_seq + 1,
        latest_persisted_seq=loaded.latest_turn_seq,
        uncompacted_turns=loaded.uncompacted_turns,
        existed=True,
    )


def record_session_turn(
    *,
    desk_root: Path,
    route: SessionRouteDecision,
    item: InboxItem,
    capabilities: CapabilityCatalog,
    binding: RuntimeBinding,
    stable_prefix_sha256: str,
    user_prompt: str,
    final_text: str,
    messages: Sequence[Mapping[str, Any]],
    compaction_events: Sequence[Mapping[str, Any]],
    input_tokens: int,
    cached_input_tokens: int,
    output_tokens: int,
    cost_minor: int,
    now_ns: int | None = None,
) -> None:
    """Append session_header (if fresh), any compaction records, and the shift turn entry atomically."""
    ts = now_ns if now_ns is not None else time_ns()
    cap_digest, auth_actions, auth_resources = compute_capability_snapshot(capabilities)

    with desk_fs.desk_lock(desk_root):
        desk_fs.ensure_private_dir(route.session_path.parent, root_boundary=desk_root)
        clean_messages = [
            strip_internal_message_fields(m)
            for m in messages
            if isinstance(m, Mapping)
            and not is_summary_checkpoint_message(m)
            and not is_memory_reference_message(m)
            and m.get("role") != "system"
        ]
        if not clean_messages:
            clean_messages = [
                {"role": "user", "content": user_prompt},
                {"role": "assistant", "content": final_text},
            ]

        header_record = {
            "v": 1,
            "type": "session_header",
            "session_id": f"ses-{uuid4().hex[:12]}",
            "thread_key": route.thread_key,
            "company_id": item.company_id,
            "agent_id": item.agent_id,
            "created_at_ns": ts,
            "capability_digest": cap_digest,
            "authorized_actions": auth_actions,
            "authorized_resources": auth_resources,
            "binding": binding_to_dict(binding),
            "stable_prefix_sha256": stable_prefix_sha256,
        }
        seq = route.next_seq
        comp_records: list[dict[str, Any]] = []
        for comp in compaction_events:
            comp_records.append(
                {
                    "v": 1,
                    "type": "compaction",
                    "seq": seq,
                    "timestamp_ns": int(comp.get("timestamp_ns") or ts),
                    "compacted_through_seq": int(
                        comp.get("compacted_through_seq") or 0
                    ),
                    "summary_markdown": str(comp.get("summary_markdown") or ""),
                    "open_receipts_snapshot": list(
                        comp.get("open_receipts_snapshot") or ()
                    ),
                    "active_tasks_refs": list(comp.get("active_tasks_refs") or ()),
                    "tokens_before": int(comp.get("tokens_before") or 0),
                    "tokens_after": int(comp.get("tokens_after") or 0),
                }
            )
            seq += 1

        turn_record = {
            "v": 1,
            "type": "turn",
            "seq": seq,
            "run_id": item.run_id,
            "event_id": item.event_id,
            "correlation_id": item.correlation_id,
            "topic": item.topic,
            "timestamp_ns": ts,
            "messages": clean_messages,
            "final_text": final_text,
            "usage": {
                "input_tokens": int(input_tokens),
                "cached_input_tokens": int(cached_input_tokens),
                "output_tokens": int(output_tokens),
            },
            "cost_minor": int(cost_minor),
            "capability_digest": cap_digest,
            "authorized_actions": auth_actions,
            "authorized_resources": auth_resources,
            "stable_prefix_sha256": stable_prefix_sha256,
        }

        incoming_bytes = sum(
            len(_bound_record_bytes(r)) for r in (*comp_records, turn_record)
        )
        file_exists = (
            route.session_path.exists() and not route.session_path.is_symlink()
        )
        existing_size = int(os.lstat(route.session_path).st_size) if file_exists else 0
        needs_header = not route.existed or not file_exists

        # Roll over cleanly when appending would exceed SESSION_FILE_MAX_BYTES (2 MiB).
        if (
            not needs_header
            and (existing_size + incoming_bytes) > SESSION_FILE_MAX_BYTES
        ):
            _archive_session_nolock(
                desk_root,
                route.session_path,
                thread_key=route.thread_key,
                reason="max_bytes_exceeded",
                prev_digest=cap_digest,
                new_digest=cap_digest,
                now_ns=ts,
            )
            needs_header = True
            existing_size = 0
            # Re-sequence freshly rolled-over file starting at seq=1.
            new_seq = 1
            for comp_rec in comp_records:
                comp_rec["seq"] = new_seq
                comp_rec["compacted_through_seq"] = 0
                new_seq += 1
            turn_record["seq"] = new_seq

        reserve = incoming_bytes + (
            len(_bound_record_bytes(header_record)) if needs_header else 0
        )
        desk_fs.enforce_session_storage_quotas_nolock(
            desk_root.absolute(),
            keep_active_path=route.session_path,
            reserve_active_bytes=reserve,
        )

        if needs_header:
            _append_jsonl_nolock(route.session_path, header_record)
        for comp_rec in comp_records:
            _append_jsonl_nolock(route.session_path, comp_rec)
        _append_jsonl_nolock(route.session_path, turn_record)


__all__ = [
    "LoadedSession",
    "MEMORY_REFERENCE_MARKER",
    "SESSION_FILE_MAX_BYTES",
    "SESSION_MAX_AGE_NS",
    "SESSION_MAX_TURNS",
    "SESSION_RECORD_MAX_BYTES",
    "SESSION_TOTAL_ACTIVE_MAX_BYTES",
    "SESSION_TOTAL_ARCHIVE_MAX_BYTES",
    "SUMMARY_CHECKPOINT_MARKER",
    "SessionRouteDecision",
    "append_jsonl_entry",
    "archive_session",
    "binding_to_dict",
    "compute_capability_snapshot",
    "is_memory_reference_message",
    "is_summary_checkpoint_message",
    "load_session",
    "make_memory_reference_message",
    "make_summary_checkpoint_message",
    "record_session_turn",
    "resolve_session_route",
    "strip_internal_message_fields",
]
