"""Bounded State-Carrying Wake Context, Actionable Radar & Memory Hydration."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TypedDict, Unpack

from sourdough.company.mission_budgets import (
    evaluate_effective_mission_budget_in_uow,
    format_budget_pressure_md,
)
from sourdough.company.scorecard import compute_scorecard, format_scorecard_pulse
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    InboxItemRecord,
    WorkEntryRecord,
    WorkItemRecord,
)
from sourdough.foundation.contracts.types import Clock
from sourdough.foundation.coverage import BoundedList
from sourdough.foundation.errors import NotFoundError, SourdoughError
from sourdough.foundation.inbox_payload import extract_inbox_work_id
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    dump_json,
    parse_json_list,
    parse_json_object,
    parse_json_value,
)
from sourdough.foundation.protected_paths import is_oracle_path
from sourdough.foundation.scrubbing import scrub_text
from sourdough.foundation.work_branches import extract_work_branches

MAX_WAKE_CONTEXT_BYTES = 12 * 1024
_MAX_DESC_CHARS = 1500
_MAX_ENTRY_CHARS = 350
_MAX_RADAR_BYTES = 1024
_MAX_PULSE_BYTES = 2048
_MAX_MEMORY_HYDRATE_BYTES = 4096
_MAX_PROGRESS_HYDRATE_BYTES = 1024
_REPO_READ_ERRORS = (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError)


class BuildWakeContextOptions(TypedDict, total=False):
    """Optional repository, rollover, and employee context inputs for build_wake_context_md."""

    repo: RepoStore | None
    default_branch: str
    rollover_handoff_md: str
    options: WakeContextOptions | None


@dataclass(frozen=True, slots=True)
class WakeContextOptions:
    """Optional employee-scoped enrichment controls for Wake Context assembly."""

    agent_id: str = ""
    agent_dir: str = ""
    hydrate_memory: bool = False
    include_org_radar: bool = False
    include_institutional_pulse: bool = False
    clock: Clock | None = None
    budget_notices: tuple[JsonMapping, ...] = ()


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
            if cur_file is not None and not is_oracle_path(cur_file):
                stats.append(f"  - `{cur_file}` (+{added} / -{removed})")
            parts = line.split(" b/", 1)
            cur_file = parts[1].strip() if len(parts) == 2 else line
            added, removed = 0, 0
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    if cur_file is not None and not is_oracle_path(cur_file):
        stats.append(f"  - `{cur_file}` (+{added} / -{removed})")
    bounded = BoundedList.from_sequence(stats, limit=20)
    lines = list(bounded.items)
    if bounded.omitted_count > 0:
        lines.append(f"  - ... (+{bounded.omitted_count} omitted)")
    return "\n".join(lines)


def _format_entries(entries: Sequence[WorkEntryRecord], *, limit: int) -> list[str]:
    bounded = BoundedList.from_sequence(entries, limit=limit, take_tail=True)
    out: list[str] = []
    if bounded.omitted_count > 0:
        out.append(f"  - ... (+{bounded.omitted_count} omitted)")
    for e in bounded.items:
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
    bounded = BoundedList.from_sequence(extract_work_branches(links_json), limit=2)
    for branch in bounded.items:
        try:
            stat = _summarize_diffstat(repo.diff(default_branch, branch))
        except _REPO_READ_ERRORS:
            continue
        if stat:
            lines.append(f"- branch `{branch}` diffstat (`{default_branch}..{branch}`):")
            lines.append(stat)
    if bounded.omitted_count > 0:
        lines.append(f"- additional branches: (+{bounded.omitted_count} omitted)")
    return lines


def _render_relations(ro: UnitOfWork, work_id: str) -> list[str]:
    outgoing, incoming = ro.collab.list_relations(work_id)
    lines: list[str] = []
    blockers = BoundedList.from_sequence(
        [r.source_work_id for r in incoming if r.relation_kind == "blocks"], limit=8
    )
    dependents = BoundedList.from_sequence(
        [r.target_work_id for r in outgoing if r.relation_kind == "blocks"], limit=8
    )
    follows_up = BoundedList.from_sequence(
        [r.target_work_id for r in outgoing if r.relation_kind == "follows_up"], limit=3
    )
    if blockers.items:
        lines.append(f"- blocked_by: `{', '.join(blockers.items)}`{blockers.omitted_suffix()}")
    if dependents.items:
        lines.append(f"- blocks: `{', '.join(dependents.items)}`{dependents.omitted_suffix()}")
    for prior_id in follows_up.items:
        prior = ro.collab.get_work_item(prior_id)
        if prior is not None and prior.outcome_summary:
            lines.append(
                f"- follows_up `{prior.work_id}` ({prior.outcome_status}): "
                f"{prior.outcome_summary[:200]}"
            )
        else:
            lines.append(f"- follows_up: `{prior_id}`")
    if follows_up.omitted_count > 0:
        lines.append(f"- follows_up: (+{follows_up.omitted_count} omitted)")
    return lines


def _render_children_summary(ro: UnitOfWork, work_id: str) -> list[str]:
    children = ro.collab.list_children(work_id)
    if not children:
        return []
    done = sum(1 for c in children if c.status == "done")
    lines = [f"- children: `{done}/{len(children)}` done"]
    pending = BoundedList.from_sequence(
        [c for c in children if c.status not in ("done", "cancelled")], limit=6
    )
    for c in pending.items:
        owner = c.assignee_id or "unassigned"
        lines.append(f"  - `[{c.status} v{c.version}]` `{c.work_id}` ({owner}): {c.title[:80]}")
    if pending.omitted_count > 0:
        lines.append(f"  - ... (+{pending.omitted_count} omitted)")
    return lines


def _render_open_elicitations(ro: UnitOfWork, work_id: str) -> list[str]:
    open_els = ro.collab.list_open_elicitations(work_id=work_id)
    if not open_els:
        return []
    bounded = BoundedList.from_sequence(open_els, limit=3)
    lines = ["- OPEN ELICITATIONS (reply via work.comment with reply_to_entry_id):"]
    for el in bounded.items:
        meta = parse_json_object(el.meta_json)
        tgt = meta.get("target_id", "-")
        lines.append(
            f"  - `[#{el.entry_id} from {el.author_id} -> {tgt}]` "
            f"{el.body.strip().replace(chr(10), ' ')[:_MAX_ENTRY_CHARS]}"
        )
    if bounded.omitted_count > 0:
        lines.append(f"  - ... (+{bounded.omitted_count} omitted)")
    return lines


def _render_work_section_db(ro: UnitOfWork, work_id: str) -> tuple[list[str], str] | None:
    item = ro.collab.get_work_item(work_id)
    if item is None:
        return None
    links = parse_json_list(item.links_json)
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
        b_links = BoundedList.from_sequence([str(x) for x in links], limit=8)
        lines.append(f"- links: `{', '.join(b_links.items)}`{b_links.omitted_suffix()}")
    lines.extend(_render_children_summary(ro, work_id))
    lines.extend(_render_relations(ro, work_id))
    if item.description.strip():
        lines.append(f"- description: {item.description.strip()[:_MAX_DESC_CHARS]}")
    lines.extend(_render_open_elicitations(ro, work_id))
    entries = ro.collab.list_recent_work_entries(work_id, limit=50)
    if entries:
        lines.append("- recent work entries (latest 8):")
        lines.extend(_format_entries(entries, limit=8))
    return lines, item.links_json


def _fmt_radar_items(items: Sequence[WorkItemRecord], *, limit: int) -> str:
    bounded = BoundedList.from_sequence(items, limit=limit)
    joined = "; ".join(
        f"`{w.work_id}` [v{w.version} {w.status} p{w.priority}] {w.title[:48]}"
        for w in bounded.items
    )
    return f"{joined}{bounded.omitted_suffix()}"


def _render_actionable_radar(
    ro: UnitOfWork,
    *,
    agent_id: str,
    exclude_ids: set[str],
    include_org_radar: bool,
) -> str:
    """Build compact <= 1 KiB Company Actionable Radar injected on every wake."""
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
    except _REPO_READ_ERRORS:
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
    except _REPO_READ_ERRORS:
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text or text in {"{}", "[]", "null"}:
        return ""
    try:
        parsed = parse_json_value(text)
    except ValueError:
        formatted = text
    else:
        if not parsed:
            return ""
        formatted = dump_json(parsed, sort_keys=True, ensure_ascii=False, indent=2)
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
    marker = "\n\n_(Wake context capped at 12 KiB)_"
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
        b_done = BoundedList.from_sequence(recent_done, limit=3)
        out_str = "; ".join(
            f"`{w.work_id}` ({w.outcome_status}): {(w.outcome_summary or w.title)[:90]}"
            for w in b_done.items
        )
        lines.append(f"- recent company outcomes: {out_str}{b_done.omitted_suffix()}")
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
) -> tuple[list[tuple[list[str], str]], int, str, list[JsonObject]]:
    bounded = BoundedList.from_sequence(work_ids, limit=5)
    work_snapshots: list[tuple[list[str], str]] = []
    mission_notices: list[JsonObject] = []
    seen_cap_ids: set[str] = set()
    with state.begin_read() as ro:
        for wid in bounded.items:
            snap = _render_work_section_db(ro, wid)
            if snap is not None:
                work_snapshots.append(snap)
            bsnap = evaluate_effective_mission_budget_in_uow(ro, wid)
            if (
                bsnap is not None
                and (bsnap.soft_wrap_up or bsnap.exhausted)
                and bsnap.work_id not in seen_cap_ids
            ):
                seen_cap_ids.add(bsnap.work_id)
                mission_notices.append(bsnap.to_notice())
        radar = _render_actionable_radar(
            ro,
            agent_id=opts.agent_id,
            exclude_ids=set(bounded.items),
            include_org_radar=opts.include_org_radar,
        )
    return work_snapshots, bounded.omitted_count, radar, mission_notices


def _render_work_snapshots_section(
    work_snapshots: Sequence[tuple[list[str], str]],
    omitted_works: int,
    repo: RepoStore | None,
    *,
    default_branch: str,
) -> str:
    if not work_snapshots:
        return ""
    snapshot_parts: list[str] = ["## Wake Context Snapshot"]
    for lines, links_json in work_snapshots:
        lines.extend(_render_branch_diffs(repo, links_json, default_branch=default_branch))
        snapshot_parts.append("\n".join(lines))
    if omitted_works > 0:
        snapshot_parts.append(f"- additional work items: (+{omitted_works} omitted)")
    return "\n\n".join(snapshot_parts)


def build_wake_context_md(
    state: StateStore,
    batch: Sequence[InboxItemRecord],
    **kw: Unpack[BuildWakeContextOptions],
) -> str:
    """Assemble bounded (<= 12 KiB), scrubbed State-Carrying Wake Context for claimed triggers."""
    repo = kw.get("repo")
    default_branch = kw.get("default_branch", "main")
    rollover_handoff_md = kw.get("rollover_handoff_md", "")
    opts = kw.get("options") or WakeContextOptions()
    sections: list[str] = []
    if rollover_handoff_md.strip():
        sections.append(rollover_handoff_md.strip())

    work_snapshots, omitted_works, radar, mission_notices = _collect_work_and_radar(
        state, _extract_batch_work_ids(batch), opts
    )
    pressure_md = format_budget_pressure_md([*mission_notices, *opts.budget_notices])
    if pressure_md:
        sections.append(pressure_md)
    snap_sec = _render_work_snapshots_section(
        work_snapshots, omitted_works, repo, default_branch=default_branch
    )
    if snap_sec:
        sections.append(snap_sec)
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
