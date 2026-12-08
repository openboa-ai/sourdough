"""Bounded State-Carrying Wake Context, Actionable Radar & Memory Hydration (ADR-38, 49)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sourdough.company.scorecard import compute_scorecard, format_scorecard_pulse
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    InboxItemRecord,
    WorkEntryRecord,
    WorkItemRecord,
)
from sourdough.foundation.contracts.types import Clock
from sourdough.foundation.errors import NotFoundError
from sourdough.foundation.inbox_payload import extract_inbox_work_id
from sourdough.foundation.scrubbing import scrub_text
from sourdough.foundation.work_branches import extract_work_branches

MAX_WAKE_CONTEXT_BYTES = 12 * 1024
_MAX_DESC_CHARS = 1500
_MAX_ENTRY_CHARS = 350
_MAX_RADAR_BYTES = 1024
_MAX_PULSE_BYTES = 2048
_MAX_MEMORY_HYDRATE_BYTES = 4096
_MAX_PROGRESS_HYDRATE_BYTES = 1024


@dataclass(frozen=True, slots=True)
class WakeContextOptions:
    """Optional employee-scoped enrichment controls for Wake Context assembly (ADR-49)."""

    agent_id: str = ""
    agent_dir: str = ""
    hydrate_memory: bool = False
    include_org_radar: bool = False
    include_institutional_pulse: bool = False
    clock: Clock | None = None


def _fmt_ns_utc(ts_ns: int | None) -> str:
    if ts_ns is None or ts_ns <= 0:
        return ""
    return datetime.fromtimestamp(ts_ns / 1_000_000_000, tz=UTC).strftime("%Y-%m-%d %H:%MZ")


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


def _render_children_summary(ro: UnitOfWork, work_id: str) -> list[str]:
    children = ro.collab.list_children(work_id)
    if not children:
        return []
    done = sum(1 for c in children if c.status == "done")
    lines = [f"- children: `{done}/{len(children)}` done"]
    pending = [c for c in children if c.status not in ("done", "cancelled")]
    for c in pending[:6]:
        owner = c.assignee_id or "unassigned"
        lines.append(f"  - `[{c.status} v{c.version}]` `{c.work_id}` ({owner}): {c.title[:80]}")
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


def _render_work_section_db(ro: UnitOfWork, work_id: str) -> tuple[list[str], str] | None:
    item = ro.collab.get_work_item(work_id)
    if item is None:
        return None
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
    due_str = _fmt_ns_utc(item.due_at_ns)
    review_str = _fmt_ns_utc(item.outcome_review_at_ns)
    if due_str or review_str:
        dates = [
            p
            for p in (
                f"due={due_str}" if due_str else "",
                f"outcome_review={review_str}" if review_str else "",
            )
            if p
        ]
        lines.append(f"- schedule: {' | '.join(dates)}")
    if item.expected_outcome.strip():
        lines.append(f"- expected_outcome: {item.expected_outcome.strip()[:300]}")
    if item.outcome_summary.strip():
        lines.append(f"- outcome_summary: {item.outcome_summary.strip()[:300]}")
    if links:
        lines.append(f"- links: `{', '.join(str(x) for x in links[:8])}`")
    lines.extend(_render_children_summary(ro, work_id))
    lines.extend(_render_relations(ro, work_id))
    if item.description.strip():
        lines.append(f"- description: {item.description.strip()[:_MAX_DESC_CHARS]}")
    lines.extend(_render_open_elicitations(ro, work_id))
    entries = ro.collab.list_recent_work_entries(work_id, limit=8)
    if entries:
        lines.append("- recent work entries (latest 8):")
        lines.extend(_format_entries(entries, limit=8))
    return lines, item.links_json


def _fmt_radar_items(items: Sequence[WorkItemRecord], *, limit: int) -> str:
    return "; ".join(
        f"`{w.work_id}` [v{w.version} {w.status} p{w.priority}] {w.title[:48]}"
        for w in items[:limit]
    )


def _render_actionable_radar(
    ro: UnitOfWork,
    *,
    agent_id: str,
    exclude_ids: set[str],
    include_org_radar: bool,
) -> str:
    """Build compact <= 1 KiB Company Actionable Radar injected on every wake (ADR-49)."""
    if not agent_id:
        return ""
    lines: list[str] = []
    mine = [
        w
        for w in (
            *ro.collab.list_work_items(assignee_id=agent_id, status="in_progress", limit=10),
            *ro.collab.list_work_items(assignee_id=agent_id, status="open", limit=10),
        )
        if w.work_id not in exclude_ids
    ]
    if mine:
        lines.append(f"- my_actionable ({len(mine)}): {_fmt_radar_items(mine, limit=3)}")

    reviewer_ids = {agent_id, f"agent:{agent_id}"}
    reviews = [
        w
        for w in ro.collab.list_work_items(status="in_review", limit=25)
        if w.reviewer_id in reviewer_ids and w.work_id not in exclude_ids
    ]
    if reviews:
        lines.append(f"- awaiting_my_review ({len(reviews)}): {_fmt_radar_items(reviews, limit=3)}")

    if include_org_radar:
        triage = [
            w
            for w in ro.collab.list_work_items(status="triage", limit=15)
            if w.work_id not in exclude_ids
        ]
        if triage:
            lines.append(f"- triage ({len(triage)}): {_fmt_radar_items(triage, limit=3)}")
        unassigned = [
            w
            for w in ro.collab.list_work_items(status="open", limit=25)
            if w.assignee_id is None and w.work_id not in exclude_ids
        ]
        if unassigned:
            lines.append(
                f"- unassigned_open ({len(unassigned)}): {_fmt_radar_items(unassigned, limit=3)}"
            )
        pending_out = [
            w
            for w in ro.collab.list_work_items(outcome_status="pending", limit=10)
            if w.status == "done" and w.work_id not in exclude_ids
        ]
        if pending_out:
            lines.append(
                f"- pending_outcomes ({len(pending_out)}): {_fmt_radar_items(pending_out, limit=2)}"
            )

    body = "\n".join(lines) if lines else "- No additional open, review, or triage items pending."
    return _truncate_utf8(f"## Company Actionable Radar\n{body}", _MAX_RADAR_BYTES)


def _render_memory_snapshot(repo: RepoStore | None, *, agent_dir: str, default_branch: str) -> str:
    """Hydrate up to <= 4 KiB of /repo/agents/<id>/MEMORY.md on cold/fresh sessions."""
    if repo is None or not agent_dir.strip():
        return ""
    mem_path = f"{agent_dir.strip('/')}/MEMORY.md"
    try:
        raw = repo.read_file(mem_path, ref=default_branch)
    except Exception:
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    return _truncate_utf8(
        f"## Personal Memory Snapshot (`{mem_path}`)\n{text}", _MAX_MEMORY_HYDRATE_BYTES
    )


def _render_progress_snapshot(
    repo: RepoStore | None, *, agent_dir: str, default_branch: str
) -> str:
    """Hydrate up to <= 1 KiB of /repo/agents/<id>/state/progress.json when non-empty."""
    if repo is None or not agent_dir.strip():
        return ""
    prog_path = f"{agent_dir.strip('/')}/state/progress.json"
    try:
        raw = repo.read_file(prog_path, ref=default_branch)
    except Exception:
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text or text in {"{}", "[]", "null"}:
        return ""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        formatted = text
    else:
        if not parsed:
            return ""
        formatted = json.dumps(parsed, sort_keys=True, ensure_ascii=False, indent=2)
    return _truncate_utf8(
        f"## Desk Progress Snapshot (`{prog_path}`)\n```json\n{formatted}\n```",
        _MAX_PROGRESS_HYDRATE_BYTES,
    )


def build_cold_start_hydration_md(
    repo: RepoStore | None, *, agent_dir: str, default_branch: str = "main"
) -> str:
    """Assemble scrubbed MEMORY.md (<= 4 KiB) + state/progress.json (<= 1 KiB) for cold starts."""
    parts = [
        part
        for part in (
            _render_memory_snapshot(repo, agent_dir=agent_dir, default_branch=default_branch),
            _render_progress_snapshot(repo, agent_dir=agent_dir, default_branch=default_branch),
        )
        if part
    ]
    if not parts:
        return ""
    return scrub_text("\n\n".join(parts))


def _extract_batch_work_ids(batch: Sequence[InboxItemRecord]) -> list[str]:
    work_ids: list[str] = []
    for item in batch:
        wid = extract_inbox_work_id(item.event_payload_json)
        if wid and wid not in work_ids:
            work_ids.append(wid)
    return work_ids


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    marker = "\n\n_(Wake context capped at 12 KiB, ADR-38)_"
    keep = max(0, max_bytes - len(marker.encode("utf-8")))
    return encoded[:keep].decode("utf-8", errors="ignore") + marker


def _render_institutional_pulse(
    state: StateStore,
    repo: RepoStore | None,
    *,
    agent_id: str,
    default_branch: str,
    clock: Clock | None,
) -> str:
    """Render bounded (<= 2 KiB) Institutional Pulse strictly on ops/consolidation scopes."""
    if not agent_id:
        return ""
    lines: list[str] = ["## Institutional Pulse"]
    card = compute_scorecard(state, agent_id=agent_id, window_days=7, clock=clock)
    row = card["by_agent"][0] if card["by_agent"] else card["company_totals"]
    lines.append(format_scorecard_pulse(row, window_days=7))
    with state.begin_read() as ro:
        recent_done = [
            w
            for w in ro.collab.list_work_items(status="done", limit=50)
            if w.outcome_status in {"exceeded", "met", "missed", "mixed"}
        ]
    recent_done.sort(key=lambda w: w.updated_at_ns, reverse=True)
    if recent_done:
        out_str = "; ".join(
            f"`{w.work_id}` ({w.outcome_status}): {(w.outcome_summary or w.title)[:90]}"
            for w in recent_done[:3]
        )
        lines.append(f"- recent company outcomes: {out_str}")
    if repo is not None:
        try:
            charter = repo.read_file("CHARTER.md", ref=default_branch).decode(
                "utf-8", errors="replace"
            )
            excerpt = " ".join(ln.strip() for ln in charter.splitlines()[:8] if ln.strip())[:380]
            if excerpt:
                lines.append(f"- charter summary (`/repo/CHARTER.md`): {excerpt}")
        except NotFoundError, OSError:
            excerpt = ""
        try:
            repo.read_file("company/CONTEXT.md", ref=default_branch)
            lines.append("- shared context pointer: `/repo/company/CONTEXT.md`")
        except NotFoundError, OSError:
            pass
    return _truncate_utf8("\n".join(lines), _MAX_PULSE_BYTES)


def _collect_work_and_radar(
    state: StateStore, work_ids: Sequence[str], opts: WakeContextOptions
) -> tuple[list[tuple[list[str], str]], str]:
    work_snapshots: list[tuple[list[str], str]] = []
    with state.begin_read() as ro:
        for wid in work_ids[:5]:
            snap = _render_work_section_db(ro, wid)
            if snap is not None:
                work_snapshots.append(snap)
        radar = _render_actionable_radar(
            ro,
            agent_id=opts.agent_id,
            exclude_ids=set(work_ids[:5]),
            include_org_radar=opts.include_org_radar,
        )
    return work_snapshots, radar


def build_wake_context_md(
    state: StateStore,
    batch: Sequence[InboxItemRecord],
    *,
    repo: RepoStore | None = None,
    default_branch: str = "main",
    rollover_handoff_md: str = "",
    options: WakeContextOptions | None = None,
) -> str:
    """Assemble bounded (<= 12 KiB), scrubbed State-Carrying Wake Context for claimed triggers."""
    opts = options or WakeContextOptions()
    sections: list[str] = []
    if rollover_handoff_md.strip():
        sections.append(rollover_handoff_md.strip())

    work_snapshots, radar = _collect_work_and_radar(state, _extract_batch_work_ids(batch), opts)
    # Render Git branch diffs strictly outside SQLite begin_read() (REQ-REF-10).
    if work_snapshots:
        snapshot_parts: list[str] = ["## Wake Context Snapshot"]
        for lines, links_json in work_snapshots:
            lines.extend(_render_branch_diffs(repo, links_json, default_branch=default_branch))
            snapshot_parts.append("\n".join(lines))
        sections.append("\n\n".join(snapshot_parts))
    if radar:
        sections.append(radar)
    if opts.include_institutional_pulse and opts.agent_id:
        pulse = _render_institutional_pulse(
            state, repo, agent_id=opts.agent_id, default_branch=default_branch, clock=opts.clock
        )
        if pulse:
            sections.append(pulse)
    if opts.hydrate_memory and opts.agent_dir:
        hydration = build_cold_start_hydration_md(
            repo, agent_dir=opts.agent_dir, default_branch=default_branch
        )
        if hydration:
            sections.append(hydration)
    return (
        _truncate_utf8(scrub_text("\n\n".join(sections)), MAX_WAKE_CONTEXT_BYTES)
        if sections
        else ""
    )
