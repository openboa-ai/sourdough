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
from ..foundation.patterns import extract_approval_origin_thread_key

_LOGGER = get_logger("agent.sessions")

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

SESSION_MAX_AGE_NS = 7 * 86_400 * 1_000_000_000
SESSION_MAX_TURNS = 100
SUMMARY_CHECKPOINT_MARKER = "<!-- sourdough:compaction_summary -->"
MEMORY_REFERENCE_MARKER = "<!-- sourdough:memory_index_reference -->"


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


def _append_jsonl_nolock(session_path: Path, entry: Mapping[str, Any]) -> None:
    if session_path.is_symlink():
        raise DomainRefused(
            f"Refused to append to symlink session: {session_path.name}"
        )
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

    encoded = (
        json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode("utf-8")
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


def append_jsonl_entry(
    desk_root: Path, session_path: Path, entry: Mapping[str, Any]
) -> None:
    """Atomically append and fsync a single JSONL record (0o600, O_NOFOLLOW)."""
    with desk_fs.desk_lock(desk_root):
        desk_fs.ensure_private_dir(session_path.parent, root_boundary=desk_root)
        _append_jsonl_nolock(session_path, entry)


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

        fd = os.open(session_path, os.O_RDWR | _O_NOFOLLOW)
        truncated_tail = False
        records: list[dict[str, Any]] = []
        try:
            finfo = os.fstat(fd)
            if not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink > 1:
                raise DomainRefused(f"Invalid session descriptor: {session_path.name}")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 65_536)
                if not chunk:
                    break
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
        )
        archive_dir = desk_fs.ensure_private_dir(
            session_path.parent / ".archive", root_boundary=desk_root
        )
        archive_path = archive_dir / f"{thread_key}_{int(now_ns)}.jsonl"
        os.replace(session_path, archive_path)
        os.chmod(archive_path, 0o600)
        return archive_path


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
    has_approval_origin = (
        item.topic == "approval:decided"
        and extract_approval_origin_thread_key(item.payload) is not None
    )
    resumable_topic = (
        item.topic == "message:posted" and item.resource_ref.startswith("channel:")
    ) or has_approval_origin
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
                    os.replace(session_path, archive_target)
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
        if not route.existed or not route.session_path.exists():
            _append_jsonl_nolock(
                route.session_path,
                {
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
                },
            )

        seq = route.next_seq
        for comp in compaction_events:
            comp_record = {
                "v": 1,
                "type": "compaction",
                "seq": seq,
                "timestamp_ns": int(comp.get("timestamp_ns") or ts),
                "compacted_through_seq": int(comp.get("compacted_through_seq") or 0),
                "summary_markdown": str(comp.get("summary_markdown") or ""),
                "open_receipts_snapshot": list(
                    comp.get("open_receipts_snapshot") or ()
                ),
                "active_tasks_refs": list(comp.get("active_tasks_refs") or ()),
                "tokens_before": int(comp.get("tokens_before") or 0),
                "tokens_after": int(comp.get("tokens_after") or 0),
            }
            _append_jsonl_nolock(route.session_path, comp_record)
            seq += 1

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
        _append_jsonl_nolock(route.session_path, turn_record)


__all__ = [
    "LoadedSession",
    "MEMORY_REFERENCE_MARKER",
    "SESSION_MAX_AGE_NS",
    "SESSION_MAX_TURNS",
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
