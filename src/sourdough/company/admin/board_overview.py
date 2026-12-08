"""Cohesive Board oversight read model & durable board_state acknowledgement (REQ-REF-15)."""

from __future__ import annotations

import json
import pathlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.handlers.common import paginate_items
from sourdough.company.pause import OperationalPauseService
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.admin import (
    BoardAckDto,
    BoardDigestDto,
    BoardOverviewDto,
    BriefingListDto,
    DigestHighlightDto,
    RepoBranchDto,
    RepoBranchesDto,
)
from sourdough.foundation.contracts.repos import RepoBranch, RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import BoardAckRecord, WorkItemRecord
from sourdough.foundation.contracts.types import Clock, SystemClock, is_board_principal
from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.admin.overview")
_DAY_NS = 24 * 60 * 60 * 1_000_000_000


def import_legacy_board_ack(
    state: StateStore,
    data_dir: pathlib.Path,
    *,
    clock: Clock | None = None,
) -> BoardAckRecord | None:
    """One-time idempotent import of legacy <data_dir>/state/board_ack.json into board_state."""
    ack_path = data_dir / "state" / "board_ack.json"
    if not ack_path.is_file():
        return None
    try:
        raw = json.loads(ack_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _log.warning("legacy_board_ack_read_failed", path=str(ack_path), error=str(exc))
        return None
    if not isinstance(raw, dict):
        return None
    ack_ns = raw.get("ack_at_ns")
    if not isinstance(ack_ns, int) or isinstance(ack_ns, bool) or ack_ns < 0:
        return None
    actor_raw = raw.get("actor_id")
    ack_by = (
        actor_raw.strip() if isinstance(actor_raw, str) and actor_raw.strip() else "board:owner"
    )
    now_ns = (clock or SystemClock()).now_ns()
    candidate = BoardAckRecord(
        scope="board",
        ack_at_ns=ack_ns,
        ack_by=ack_by,
        updated_at_ns=now_ns,
    )
    with state.begin_write() as uow:
        existing = uow.board.get_board_ack("board")
        if existing is not None:
            return existing
        uow.board.insert_board_ack_if_absent(candidate)
        saved = uow.board.get_board_ack("board")
        uow.commit()
    return saved


def is_board_escalated_work(item: WorkItemRecord, known_agent_ids: set[str]) -> bool:
    """Strict REQ-UI-02 filter separating Board escalations from peer agent reviews."""
    if item.status != "in_review":
        return False
    rev = (item.reviewer_id or "").strip()
    if not rev or is_board_principal(rev):
        return True
    return not (rev.startswith("agent:") or rev in known_agent_ids)


@dataclass(frozen=True, slots=True)
class BoardOverviewDeps:
    state: StateStore
    repo: RepoStore
    config_mgr: ConfigManager
    pause: OperationalPauseService
    audit: AuditService | None = None
    alerts_provider: Callable[[], Sequence[Mapping[str, Any]]] | None = None
    budget_status_provider: Callable[[], Mapping[str, Any] | None] | None = None
    clock: Clock | None = None


class BoardOverviewReadModel:
    """Read-model projections for :8080 overview, digest, briefings, branches & durable ack."""

    def __init__(self, deps: BoardOverviewDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()

    def _safe_branches(self, *, prefix: str = "") -> list[RepoBranch]:
        try:
            return list(self._deps.repo.list_branches(prefix=prefix))
        except Exception as exc:
            _log.warning("board_overview_list_branches_failed", prefix=prefix, error=str(exc))
            return []

    async def get_overview(self) -> BoardOverviewDto:
        cfg = self._deps.config_mgr.current_config()
        with self._deps.state.begin_read() as ro:
            agents = ro.agents.list()
            work_items = ro.collab.list_work_items(limit=5000)
            board_elicitations = list(
                {
                    e.entry_id: e
                    for aid in (cfg.company.admin_ids or ("board:owner",))
                    for e in ro.collab.list_open_elicitations(target_id=aid)
                }.values()
            )
            shifts = ro.scheduler.list_shifts(limit=500)
            dead_letters = ro.scheduler.list_inbox_items(state="dead_letter", limit=500)
            unknown_outbox = ro.connectors.list_outbox(states=("outcome_unknown",), limit=500)
            timers = ro.scheduler.list_timers(status="active", limit=500)
            denied_audits = ro.audit.list_entries(outcome="denied", limit=50)
            ack_rec = ro.board.get_board_ack()
        known_ids = {a.agent_id for a in agents}
        active_agents = [a for a in agents if a.status == "active"]
        branches = self._safe_branches()
        esc_branches = [b for b in branches if b.kind in {"consolidation", "conflict"}]
        board_work = [w for w in work_items if is_board_escalated_work(w, known_ids)]
        triage_work = [w for w in work_items if w.status == "triage"]
        pending_outcomes = [w for w in work_items if w.outcome_status == "pending"]
        blocked_work = [w for w in work_items if w.status == "blocked"]
        active_shifts = [s for s in shifts if s.status == "running"]
        failed_shifts = [s for s in shifts[:50] if s.status in {"failed", "timed_out"}]
        active_alerts: tuple[Mapping[str, Any], ...] = ()
        if self._deps.alerts_provider is not None:
            try:
                active_alerts = tuple(self._deps.alerts_provider())
            except Exception as exc:
                _log.warning("board_overview_alerts_failed", error=str(exc))
        budget_status: Mapping[str, Any] | None = None
        if self._deps.budget_status_provider is not None:
            try:
                budget_status = self._deps.budget_status_provider()
            except Exception as exc:
                _log.warning("board_overview_budget_status_failed", error=str(exc))
        return BoardOverviewDto(
            instance_id=cfg.instance_id,
            company_name=cfg.company.name,
            agent_count=len(active_agents),
            retired_agent_count=len(agents) - len(active_agents),
            active_pauses=tuple(sorted(self._deps.pause.list_active().keys())),
            active_shifts=len(active_shifts),
            board_decision_count=(
                len(board_work) + len(board_elicitations) + len(esc_branches) + len(unknown_outbox)
            ),
            board_elicitation_count=len(board_elicitations),
            triage_count=len(triage_work),
            pending_outcomes_count=len(pending_outcomes),
            exception_count=(
                len(blocked_work) + len(failed_shifts) + len(dead_letters) + len(denied_audits)
            ),
            outcome_unknown_count=len(unknown_outbox),
            dead_letter_count=len(dead_letters),
            pending_branch_count=len(branches),
            next_scheduled_wake_ns=min((t.due_at_ns for t in timers), default=None),
            board_ack_at_ns=ack_rec.ack_at_ns if ack_rec is not None else None,
            active_alerts=active_alerts,
            budget_status=budget_status,
        )

    async def get_digest(self, *, since_ns: int | None = None) -> BoardDigestDto:
        now_ns = self._clock.now_ns()
        with self._deps.state.begin_read() as ro:
            ack_rec = ro.board.get_board_ack()
            agents = ro.agents.list()
            work_items = ro.collab.list_work_items(limit=5000)
            shifts = ro.scheduler.list_shifts(limit=500)
            dead_letters = ro.scheduler.list_inbox_items(state="dead_letter", limit=200)
            unknown_outbox = ro.connectors.list_outbox(states=("outcome_unknown",), limit=200)
            usage = ro.ledger.list_usage(limit=2000)
            timers = ro.scheduler.list_timers(status="active", limit=200)
            denied_audits = ro.audit.list_entries(outcome="denied", limit=50)
        ack_ns = ack_rec.ack_at_ns if ack_rec is not None else None
        ack_actor = ack_rec.ack_by if ack_rec is not None else None
        effective_since = (
            since_ns
            if since_ns is not None
            else (ack_ns if ack_ns is not None else max(0, now_ns - _DAY_NS))
        )
        known_ids = {a.agent_id for a in agents}
        recent_shifts = [
            s for s in shifts if (s.finished_at_ns or s.started_at_ns) > effective_since
        ]
        completed_shifts = [s for s in recent_shifts if s.status == "succeeded"]
        failed_shifts = [s for s in recent_shifts if s.status in {"failed", "timed_out"}]
        completed_work = [
            w for w in work_items if w.status == "done" and w.updated_at_ns > effective_since
        ]
        pending_decisions = [w for w in work_items if is_board_escalated_work(w, known_ids)]
        blocked_work = [w for w in work_items if w.status == "blocked"]
        recent_denied = [a for a in denied_audits if a.occurred_at_ns > effective_since]
        recent_usage = [u for u in usage if u.recorded_at_ns > effective_since]
        try:
            commits = [c for c in self._deps.repo.log(limit=50) if c.timestamp_ns > effective_since]
        except Exception as exc:
            _log.warning("board_digest_repo_log_failed", error=str(exc))
            commits = []
        highlights: list[DigestHighlightDto] = (
            [
                DigestHighlightDto("decision", w.title, f"work:{w.work_id}", w.updated_at_ns)
                for w in pending_decisions[:3]
            ]
            + [
                DigestHighlightDto(
                    "exception",
                    f"{s.agent_id} shift failed ({s.error_code or s.status})",
                    f"shift:{s.shift_id}",
                    s.finished_at_ns or s.started_at_ns,
                )
                for s in failed_shifts[:2]
            ]
            + [
                DigestHighlightDto("outcome", w.title, f"work:{w.work_id}", w.updated_at_ns)
                for w in completed_work[:3]
            ]
        )
        return BoardDigestDto(
            since_ns=effective_since,
            ack_at_ns=ack_ns,
            ack_actor_id=ack_actor,
            now_ns=now_ns,
            shifts_completed=len(completed_shifts),
            shifts_failed=len(failed_shifts),
            work_completed=len(completed_work),
            decisions_pending=len(pending_decisions) + len(unknown_outbox),
            exceptions_count=(
                len(blocked_work) + len(failed_shifts) + len(dead_letters) + len(recent_denied)
            ),
            commits_count=len(commits),
            api_cost_delta_minor=sum(
                u.cost_minor or 0 for u in recent_usage if u.billing_mode == "api_usage"
            ),
            tokens_delta=sum(u.input_tokens + u.output_tokens for u in recent_usage),
            last_run_at_ns=max((s.finished_at_ns or s.started_at_ns for s in shifts), default=None),
            next_wake_at_ns=min((t.due_at_ns for t in timers), default=None),
            highlights=tuple(highlights[:8]),
        )

    async def ack_board_visit(
        self, *, ack_at_ns: int | None = None, actor_id: str = "board:owner"
    ) -> BoardAckDto:
        now_ns = self._clock.now_ns()
        ts = now_ns if ack_at_ns is None else ack_at_ns
        if ts < 0:
            raise ValidationFailedError("ack_at_ns must be non-negative.")
        with self._deps.state.begin_write() as uow:
            uow.board.upsert_board_ack(
                BoardAckRecord(scope="board", ack_at_ns=ts, ack_by=actor_id, updated_at_ns=now_ns)
            )
            if self._deps.audit is not None:
                self._deps.audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="board.ack",
                        resource="board:digest",
                        outcome="allowed",
                        reason_code="explicit_ack",
                        metadata={"ack_at_ns": ts},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        return BoardAckDto(ack_at_ns=ts, actor_id=actor_id)

    async def list_repo_branches(self, *, prefix: str = "") -> RepoBranchesDto:
        return RepoBranchesDto(
            prefix=prefix,
            branches=tuple(
                RepoBranchDto(
                    name=b.name,
                    sha=b.sha,
                    timestamp_ns=b.timestamp_ns,
                    subject=b.subject,
                    kind=b.kind,
                    merged=b.merged,
                )
                for b in self._safe_branches(prefix=prefix)
            ),
        )

    async def list_briefings(
        self, *, cursor: str | None = None, limit: int = 20, since_ns: int | None = None
    ) -> BriefingListDto:
        """Server-side paginated Executive Briefings projected strictly from work_entries."""
        with self._deps.state.begin_read() as ro:
            raw_entries = list(
                ro.collab.list_entries_by_kinds(
                    ("status_update", "outcome", "escalation"), since_ns=since_ns, limit=500
                )
            )
            roots = [e for e in raw_entries if e.reply_to_entry_id is None]
            work_cache: dict[str, WorkItemRecord | None] = {}
            filtered: list[tuple[Any, WorkItemRecord, dict[str, Any]]] = []
            for entry in roots:
                if entry.work_id not in work_cache:
                    work_cache[entry.work_id] = ro.collab.get_work_item(entry.work_id)
                work = work_cache[entry.work_id]
                if work is None:
                    continue
                try:
                    meta = json.loads(entry.meta_json or "{}")
                except json.JSONDecodeError:
                    meta = {}
                meta_dict = meta if isinstance(meta, dict) else {}
                audience = meta_dict.get("audience") or (
                    "board" if work.kind == "initiative" else "internal"
                )
                if entry.kind == "status_update" and audience != "board":
                    continue
                filtered.append((entry, work, meta_dict))
            replies_all = ro.collab.list_entry_replies([e.entry_id for e, _, _ in filtered])
            by_root: dict[int, list[Any]] = {}
            for rep in replies_all:
                if rep.reply_to_entry_id is not None:
                    by_root.setdefault(rep.reply_to_entry_id, []).append(rep)
            items = _format_briefing_items(filtered, by_root)
        items.sort(key=lambda x: int(x["created_at_ns"]), reverse=True)
        page, nxt = paginate_items(items, cursor=cursor, limit=max(1, min(limit, 100)))
        return BriefingListDto(briefings=tuple(page), next_cursor=nxt)


def _format_briefing_items(
    filtered: list[tuple[Any, WorkItemRecord, dict[str, Any]]],
    by_root: dict[int, list[Any]],
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for entry, work, meta_dict in filtered:
        replies = sorted(by_root.get(entry.entry_id, []), key=lambda r: r.created_at_ns)
        items.append(
            {
                "entry_id": entry.entry_id,
                "work_id": work.work_id,
                "work_title": work.title,
                "work_kind": work.kind,
                "work_status": work.status,
                "health": meta_dict.get("health") or work.health,
                "outcome_status": work.outcome_status,
                "entry_kind": entry.kind,
                "author_id": entry.author_id,
                "body": entry.body,
                "links": json.loads(entry.links_json or "[]"),
                "meta": meta_dict,
                "created_at_ns": entry.created_at_ns,
                "reply_count": len(replies),
                "replies": [
                    {
                        "entry_id": r.entry_id,
                        "author_id": r.author_id,
                        "body": r.body,
                        "created_at_ns": r.created_at_ns,
                    }
                    for r in replies
                ],
            }
        )
    return items
