"""Bounded State-Carrying Wake Context snapshot builder (<= 12 KiB, ADR-38, ADR-41..43)."""

from __future__ import annotations

import json
from collections.abc import Sequence

from sourdough.company.collab.work_events import extract_work_branches
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import InboxItemRecord, WorkEntryRecord
from sourdough.foundation.scrubbing import scrub_text

MAX_WAKE_CONTEXT_BYTES = 12 * 1024
_MAX_DESC_CHARS = 500
_MAX_ENTRY_CHARS = 350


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


def _format_entries(entries: Sequence[WorkEntryRecord], *, limit: int) -> list[str]:
    out: list[str] = []
    for e in list(entries)[-limit:]:
        preview = e.body.strip().replace("\n", " ")[:_MAX_ENTRY_CHARS]
        reply_tag = f" -> #{e.reply_to_entry_id}" if e.reply_to_entry_id is not None else ""
        out.append(f"  - `[#{e.entry_id} {e.kind}{reply_tag} · {e.author_id}]` {preview}")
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


def _render_relations(ro: UnitOfWork, work_id: str) -> list[str]:
    outgoing, incoming = ro.collab.list_relations(work_id)
    lines: list[str] = []
    blockers = [r.source_work_id for r in incoming if r.relation_kind == "blocks"]
    dependents = [r.target_work_id for r in outgoing if r.relation_kind == "blocks"]
    follows_up = [r.target_work_id for r in outgoing if r.relation_kind == "follows_up"]
    if blockers:
        lines.append(f"- blocked_by: `{', '.join(blockers[:8])}`")
    if dependents:
        lines.append(f"- blocks: `{', '.join(dependents[:8])}`")
    for prior_id in follows_up[:3]:
        prior = ro.collab.get_work_item(prior_id)
        if prior is not None and prior.outcome_summary:
            lines.append(
                f"- follows_up `{prior.work_id}` ({prior.outcome_status}): "
                f"{prior.outcome_summary[:200]}"
            )
        else:
            lines.append(f"- follows_up: `{prior_id}`")
    return lines


def _render_open_elicitations(ro: UnitOfWork, work_id: str) -> list[str]:
    open_els = ro.collab.list_open_elicitations(work_id=work_id)
    if not open_els:
        return []
    lines = ["- OPEN ELICITATIONS (reply via work.comment with reply_to_entry_id):"]
    for el in open_els[:3]:
        meta = json.loads(el.meta_json or "{}")
        tgt = meta.get("target_id", "-") if isinstance(meta, dict) else "-"
        lines.append(
            f"  - `[#{el.entry_id} from {el.author_id} -> {tgt}]` "
            f"{el.body.strip().replace(chr(10), ' ')[:_MAX_ENTRY_CHARS]}"
        )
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
    links = json.loads(item.links_json or "[]")
    lines = [
        f"### {item.kind.title()} `{item.work_id}` — {item.title}",
        (
            f"- status=`{item.status}` | version=`{item.version}` | priority=`{item.priority}` "
            f"| assignee=`{item.assignee_id or '-'}` | reviewer=`{item.reviewer_id or '-'}` "
            f"| health=`{item.health or '-'}` | outcome=`{item.outcome_status}`"
        ),
    ]
    if item.parent_id:
        parent = ro.collab.get_work_item(item.parent_id)
        if parent is not None:
            lines.append(f"- parent `{parent.work_id}` ({parent.kind}): {parent.title}")
    if item.expected_outcome.strip():
        lines.append(f"- expected_outcome: {item.expected_outcome.strip()[:300]}")
    if item.outcome_summary.strip():
        lines.append(f"- outcome_summary: {item.outcome_summary.strip()[:300]}")
    if links:
        lines.append(f"- links: `{', '.join(str(x) for x in links[:8])}`")
    lines.extend(_render_relations(ro, work_id))
    if item.description.strip():
        lines.append(f"- description: {item.description.strip()[:_MAX_DESC_CHARS]}")
    lines.extend(_render_open_elicitations(ro, work_id))
    entries = ro.collab.list_work_entries(work_id, limit=25)
    if entries:
        lines.append("- recent work entries:")
        lines.extend(_format_entries(entries, limit=5))
    lines.extend(_render_branch_diffs(repo, item.links_json, default_branch=default_branch))
    return "\n".join(lines)


def _extract_batch_work_ids(batch: Sequence[InboxItemRecord]) -> list[str]:
    work_ids: list[str] = []
    for item in batch:
        payload = _unwrap_event_payload(item.event_payload_json)
        wid = payload.get("work_id")
        if not isinstance(wid, str) or not wid.strip():
            data = payload.get("data")
            if isinstance(data, dict):
                wid = data.get("work_id")
        if isinstance(wid, str) and wid.strip() and wid.strip() not in work_ids:
            work_ids.append(wid.strip())
    return work_ids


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

    work_ids = _extract_batch_work_ids(batch)
    if work_ids:
        snapshot_parts: list[str] = ["## Wake Context Snapshot"]
        with state.begin_read() as ro:
            for wid in work_ids[:5]:
                sec = _render_work_section(ro, wid, repo=repo, default_branch=default_branch)
                if sec:
                    snapshot_parts.append(sec)
        if len(snapshot_parts) > 1:
            sections.append("\n\n".join(snapshot_parts))

    if not sections:
        return ""
    return _truncate_utf8(scrub_text("\n\n".join(sections)), MAX_WAKE_CONTEXT_BYTES)
