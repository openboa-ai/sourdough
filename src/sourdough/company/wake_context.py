"""Bounded State-Carrying Wake Context snapshot builder (<= 12 KiB, ADR-38, REQ-SYS-10)."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

from sourdough.company.collab.work_events import extract_work_branches
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import InboxItemRecord, MessageRecord
from sourdough.foundation.scrubbing import scrub_text

MAX_WAKE_CONTEXT_BYTES = 12 * 1024
_WORK_REF_RE = re.compile(r"\bwork:([a-zA-Z0-9_-]{2,64})\b")
_MAX_DESC_CHARS = 500
_MAX_MSG_CHARS = 350


def _unwrap_event_payload(raw_json: str) -> dict[str, object]:
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    inner = parsed.get("payload")
    return inner if isinstance(inner, dict) else parsed


def _summarize_diffstat(diff_text: str) -> str:
    """Summarize raw unified diff into a compact per-file (+add / -del) diffstat."""
    stats: list[str] = []
    cur_file: str | None = None
    added = 0
    removed = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            if cur_file is not None:
                stats.append(f"  - `{cur_file}` (+{added} / -{removed})")
            parts = line.split(" b/", 1)
            cur_file = parts[1].strip() if len(parts) == 2 else line
            added, removed = 0, 0
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    if cur_file is not None:
        stats.append(f"  - `{cur_file}` (+{added} / -{removed})")
    return "\n".join(stats[:20])


def _format_messages(msgs: Sequence[MessageRecord], *, limit: int) -> list[str]:
    out: list[str] = []
    for m in list(msgs)[-limit:]:
        preview = m.body.strip().replace("\n", " ")[:_MAX_MSG_CHARS]
        out.append(f"  - `[#{m.message_id} {m.sender_id}]` {preview}")
    return out


def _render_branch_diffs(
    repo: RepoStore | None, links_json: str, *, default_branch: str
) -> list[str]:
    if repo is None:
        return []
    lines: list[str] = []
    for branch in extract_work_branches(links_json)[:2]:
        try:
            stat = _summarize_diffstat(repo.diff(default_branch, branch))
        except Exception:
            continue
        if stat:
            lines.append(f"- branch `{branch}` diffstat (`{default_branch}..{branch}`):")
            lines.append(stat)
    return lines


def _render_work_section(
    ro: UnitOfWork,
    work_id: str,
    *,
    repo: RepoStore | None,
    default_branch: str,
) -> str:
    item = ro.collab.get_work_item(work_id)
    if item is None:
        return ""
    blockers = list(ro.collab.list_blockers(work_id))
    dependents = list(ro.collab.list_dependents(work_id))
    links = json.loads(item.links_json or "[]")
    lines = [
        f"### Work `{item.work_id}` — {item.title}",
        (
            f"- status=`{item.status}` | version=`{item.version}` | priority=`{item.priority}` "
            f"| assignee=`{item.assignee_id or '-'}` | reviewer=`{item.reviewer_id or '-'}` "
            f"| parent=`{item.parent_id or '-'}`"
        ),
    ]
    if links:
        lines.append(f"- links: `{', '.join(str(x) for x in links[:8])}`")
    if blockers:
        lines.append(f"- blocked_by: `{', '.join(blockers[:8])}`")
    if dependents:
        lines.append(f"- dependents: `{', '.join(dependents[:8])}`")
    if item.description.strip():
        lines.append(f"- description: {item.description.strip()[:_MAX_DESC_CHARS]}")
    if item.thread_root_id is not None:
        thread = ro.collab.list_thread_messages(item.thread_root_id, limit=20)
        if thread:
            lines.append("- recent thread messages:")
            lines.extend(_format_messages(thread, limit=3))
    lines.extend(_render_branch_diffs(repo, item.links_json, default_branch=default_branch))
    return "\n".join(lines)


def _collect_referenced_work_ids(payload: dict[str, object], target: list[str]) -> None:
    body = str(payload.get("body") or "")
    for wid in _WORK_REF_RE.findall(body):
        if wid not in target:
            target.append(wid)
    raw_links = payload.get("links")
    if not isinstance(raw_links, list):
        return
    for entry in raw_links:
        if isinstance(entry, str) and entry.startswith("work:"):
            wid = entry.removeprefix("work:").strip()
            if wid and wid not in target:
                target.append(wid)


def _render_message_section(
    ro: UnitOfWork, payload: dict[str, object], referenced_work_ids: list[str]
) -> str:
    _collect_referenced_work_ids(payload, referenced_work_ids)
    ch_name = str(payload.get("channel_name") or payload.get("channel_id") or "")
    ch_id = str(payload.get("channel_id") or "")
    root_raw = payload.get("thread_root_id")
    lines = [f"### Channel `#{ch_name}` Message Context"]
    if isinstance(root_raw, int):
        thread = ro.collab.list_thread_messages(root_raw, limit=20)
        if thread:
            lines.append(f"- thread_root_id=`{root_raw}` (root + latest 5):")
            selected = [thread[0], *thread[1:][-5:]] if len(thread) > 1 else list(thread)
            lines.extend(_format_messages(selected, limit=6))
    elif ch_id:
        recent = ro.collab.list_recent_messages(ch_id, limit=5)
        if recent:
            lines.append("- latest channel messages:")
            lines.extend(_format_messages(recent, limit=5))
    return "\n".join(lines)


def _extract_batch_targets(
    batch: Sequence[InboxItemRecord],
) -> tuple[list[str], list[dict[str, object]]]:
    work_ids: list[str] = []
    msg_payloads: list[dict[str, object]] = []
    for item in batch:
        payload = _unwrap_event_payload(item.event_payload_json)
        wid = payload.get("work_id")
        if isinstance(wid, str) and wid.strip() and wid.strip() not in work_ids:
            work_ids.append(wid.strip())
        if item.topic == "message.posted":
            msg_payloads.append(payload)
    return work_ids, msg_payloads


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    marker = "\n\n_(Wake context capped at 12 KiB, ADR-38)_"
    keep = max(0, max_bytes - len(marker.encode("utf-8")))
    return encoded[:keep].decode("utf-8", errors="ignore") + marker


def build_wake_context_md(
    state: StateStore,
    batch: Sequence[InboxItemRecord],
    *,
    repo: RepoStore | None = None,
    default_branch: str = "main",
    rollover_handoff_md: str = "",
) -> str:
    """Assemble bounded (<= 12 KiB), scrubbed State-Carrying Wake Context for claimed triggers."""
    sections: list[str] = []
    if rollover_handoff_md.strip():
        sections.append(rollover_handoff_md.strip())

    work_ids, msg_payloads = _extract_batch_targets(batch)
    if work_ids or msg_payloads:
        snapshot_parts: list[str] = ["## Wake Context Snapshot"]
        with state.begin_read() as ro:
            for mp in msg_payloads[:3]:
                snapshot_parts.append(_render_message_section(ro, mp, work_ids))
            for wid in work_ids[:5]:
                sec = _render_work_section(ro, wid, repo=repo, default_branch=default_branch)
                if sec:
                    snapshot_parts.append(sec)
        if len(snapshot_parts) > 1:
            sections.append("\n\n".join(snapshot_parts))

    if not sections:
        return ""
    return _truncate_utf8(scrub_text("\n\n".join(sections)), MAX_WAKE_CONTEXT_BYTES)
