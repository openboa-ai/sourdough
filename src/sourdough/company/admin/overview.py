"""Board oversight read models, durable acknowledgement & AdminEventHub live SSE fanout."""

from __future__ import annotations

import asyncio
import itertools
import pathlib
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import TypedDict, Unpack

from sourdough.company.governance import AuditEventInput, AuditService, OperationalPauseService
from sourdough.company.handlers.common import paginate_items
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
from sourdough.foundation.contracts.events import ConsumerHandle, EventEnvelope, EventTransport
from sourdough.foundation.contracts.proxy import AdminSseEvent
from sourdough.foundation.contracts.repos import RepoBranch, RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    BoardAckRecord,
    WorkEntryRecord,
    WorkItemRecord,
)
from sourdough.foundation.contracts.types import Clock, SystemClock, is_board_principal
from sourdough.foundation.errors import (
    PreconditionFailedError,
    SourdoughError,
    ValidationFailedError,
)
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    parse_json_list,
    parse_json_object,
)
from sourdough.foundation.scrubbing import scrub_value
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.admin.overview")
_DAY_NS = 24 * 60 * 60 * 1_000_000_000
_OVERVIEW_READ_ERRORS = (
    SourdoughError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
    LookupError,
)

DEFAULT_RING_SIZE = 500
DEFAULT_SUBSCRIBER_QUEUE_SIZE = 128
DEFAULT_MAX_SUBSCRIBERS = 64


class AdminEventHubOptions(TypedDict, total=False):
    """Optional consumer, ring-buffer, subscriber-cap, and clock settings for AdminEventHub."""

    consumer_name: str
    ring_size: int
    subscriber_queue_size: int
    max_subscribers: int
    clock: Clock | None


class BriefingReplyRow(TypedDict):
    """Serialized reply attached to an Executive Briefing entry."""

    entry_id: int
    author_id: str
    body: str
    created_at_ns: int


class BriefingItemRow(TypedDict):
    """Serialized Executive Briefing projection row."""

    entry_id: int
    work_id: str
    work_title: str
    work_kind: str
    work_status: str
    health: object
    outcome_status: str
    entry_kind: str
    author_id: str
    body: str
    links: list[object]
    meta: JsonObject
    created_at_ns: int
    reply_count: int
    replies: list[BriefingReplyRow]


@dataclass(frozen=True, slots=True)
class ShiftProgressUpdate:
    """Typed ephemeral live progress frame emitted during an active shift."""

    shift_id: str
    agent_id: str
    action: str
    outcome: str = "allowed"
    resource: str = ""
    turn: int | None = None
    delta_tokens: int | None = None
    model: str | None = None


def _envelope_to_sse(env: EventEnvelope) -> AdminSseEvent:
    return AdminSseEvent(
        event_id=env.event_id,
        event_type=env.topic,
        data=scrub_value(
            {
                "event_id": env.event_id,
                "topic": env.topic,
                "source": env.source,
                "actor_id": env.actor_id,
                "resource_ref": env.resource_ref,
                "occurred_at_ns": env.occurred_at_ns,
                "payload": dict(env.payload),
            }
        ),
    )


class AdminEventHub:
    """Single-consumer Port 5 SSE hub with bounded 500-event replay ring & non-blocking drop."""

    def __init__(
        self,
        transport: EventTransport,
        **opts: Unpack[AdminEventHubOptions],
    ) -> None:
        consumer_name = opts.get("consumer_name", "admin_sse_hub")
        ring_size = opts.get("ring_size", DEFAULT_RING_SIZE)
        subscriber_queue_size = opts.get("subscriber_queue_size", DEFAULT_SUBSCRIBER_QUEUE_SIZE)
        max_subscribers = opts.get("max_subscribers", DEFAULT_MAX_SUBSCRIBERS)
        clock = opts.get("clock")
        self._transport = transport
        self._consumer_name = consumer_name
        self._ring: deque[AdminSseEvent] = deque(maxlen=max(1, ring_size))
        self._queue_size = max(1, subscriber_queue_size)
        self._max_subscribers = max(1, max_subscribers)
        self._clock: Clock = clock or SystemClock()
        self._subscribers: set[asyncio.Queue[AdminSseEvent | None]] = set()
        self._handle: ConsumerHandle | None = None
        self._start_lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._progress_seq = itertools.count(1)
        self._closed = False

    async def start(self) -> None:
        """Idempotently start the single Port 5 pull_consume loop (topic_filter='>')."""
        async with self._start_lock:
            self._loop = asyncio.get_running_loop()
            if self._handle is not None or self._closed:
                return
            self._handle = await self._transport.pull_consume(
                consumer_name=self._consumer_name,
                topic_filter=">",
                batch_size=32,
                handler=self._handle_batch,
            )

    async def stop(self) -> None:
        """Stop the underlying EventTransport consumer and wake all active subscribers."""
        async with self._start_lock:
            self._closed = True
            handle = self._handle
            self._handle = None
        if handle is not None:
            await handle.stop()
        for queue in list(self._subscribers):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(None)

    async def _handle_batch(self, envelopes: Sequence[EventEnvelope]) -> None:
        for env in envelopes:
            self.publish_local(_envelope_to_sse(env))

    def publish_local(self, event: AdminSseEvent) -> None:
        """Append scrubbed event to ring buffer and fan out non-blockingly to subscribers."""
        self._ring.append(event)
        for queue in list(self._subscribers):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(event)

    def publish_shift_progress(self, update: ShiftProgressUpdate) -> AdminSseEvent:
        """Emit an ephemeral, scrubbed shift.progress SSE frame without bloating durable storage."""
        seq = next(self._progress_seq)
        event_id = f"progress:{update.shift_id}:{seq}"
        norm_agent = update.agent_id.removeprefix("agent:")
        actor_id = f"agent:{norm_agent}"
        payload: dict[str, object] = {
            "shift_id": update.shift_id,
            "agent_id": norm_agent,
            "action": update.action,
            "outcome": update.outcome,
        }
        if update.resource:
            payload["resource"] = update.resource
        if update.turn is not None:
            payload["turn"] = update.turn
        if update.delta_tokens is not None:
            payload["delta_tokens"] = update.delta_tokens
        if update.model:
            payload["model"] = update.model

        event = AdminSseEvent(
            event_id=event_id,
            event_type="shift.progress",
            data=scrub_value(
                {
                    "event_id": event_id,
                    "topic": "shift.progress",
                    "source": "control_plane",
                    "actor_id": actor_id,
                    "resource_ref": update.resource or update.shift_id,
                    "occurred_at_ns": self._clock.now_ns(),
                    "payload": payload,
                }
            ),
        )
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not loop:
                loop.call_soon_threadsafe(self.publish_local, event)
                return event
        self.publish_local(event)
        return event

    def replay_with_gap(self, last_event_id: str | None) -> tuple[list[AdminSseEvent], bool]:
        """Return (replayed_events, has_gap) when last_event_id was evicted or server restarted."""
        if not last_event_id:
            return [], False
        snapshot = list(self._ring)
        for idx, ev in enumerate(snapshot):
            if ev.event_id == last_event_id:
                return snapshot[idx + 1 :], False
        return [], True

    def subscribe(self, *, last_event_id: str | None = None) -> _ReservedEventStream:
        """Reserve a subscriber slot eagerly and stream replayed + live AdminSseEvents."""
        if len(self._subscribers) >= self._max_subscribers:
            raise PreconditionFailedError(
                f"Maximum concurrent SSE subscribers ({self._max_subscribers}) reached.",
                hint="Close idle event stream connections before opening a new one.",
            )
        queue: asyncio.Queue[AdminSseEvent | None] = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.add(queue)

        async def _iter() -> AsyncIterator[AdminSseEvent]:
            replayed_ids: set[str] = set()
            await self.start()
            replayed, has_gap = self.replay_with_gap(last_event_id)
            if has_gap:
                yield AdminSseEvent(
                    event_id="replay-gap",
                    event_type="sse.replay_gap",
                    data={
                        "topic": "sse.replay_gap",
                        "last_event_id": last_event_id,
                        "reason": "ring_evicted_or_restarted",
                    },
                )
            for ev in replayed:
                replayed_ids.add(ev.event_id)
                yield ev
            while not self._closed:
                nxt = await queue.get()
                if nxt is None:
                    break
                if nxt.event_id in replayed_ids:
                    continue
                yield nxt

        return _ReservedEventStream(_iter(), release=lambda: self._subscribers.discard(queue))


class _ReservedEventStream(AsyncIterator[AdminSseEvent]):
    """Async iterator wrapper guaranteeing subscriber slot release even if never started."""

    def __init__(self, inner: AsyncIterator[AdminSseEvent], *, release: Callable[[], None]) -> None:
        self._inner = inner
        self._release = release
        self._released = False

    def _finish(self) -> None:
        if not self._released:
            self._released = True
            self._release()

    def __aiter__(self) -> AsyncIterator[AdminSseEvent]:
        return self

    async def __anext__(self) -> AdminSseEvent:
        try:
            return await self._inner.__anext__()
        except StopAsyncIteration:
            self._finish()
            raise
        except BaseException:
            self._finish()
            raise

    async def aclose(self) -> None:
        try:
            aclose = getattr(self._inner, "aclose", None)
            if callable(aclose):
                await aclose()
        finally:
            self._finish()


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
        raw = parse_json_object(ack_path.read_text(encoding="utf-8"), strict=True)
    except (OSError, ValueError) as exc:
        _log.warning("legacy_board_ack_read_failed", path=str(ack_path), error=str(exc))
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
    """Strict filter separating Board escalations from peer agent reviews."""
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
    alerts_provider: Callable[[], Sequence[JsonMapping]] | None = None
    budget_status_provider: Callable[[], JsonMapping | None] | None = None
    clock: Clock | None = None


class BoardOverviewReadModel:
    """Read-model projections for :8080 overview, digest, briefings, branches & durable ack."""

    def __init__(self, deps: BoardOverviewDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()

    def _safe_branches(self, *, prefix: str = "") -> list[RepoBranch]:
        try:
            return list(self._deps.repo.list_branches(prefix=prefix))
        except _OVERVIEW_READ_ERRORS as exc:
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
        active_alerts: tuple[JsonMapping, ...] = ()
        if self._deps.alerts_provider is not None:
            try:
                active_alerts = tuple(self._deps.alerts_provider())
            except _OVERVIEW_READ_ERRORS as exc:
                _log.warning("board_overview_alerts_failed", error=str(exc))
        budget_status: JsonMapping | None = None
        if self._deps.budget_status_provider is not None:
            try:
                budget_status = self._deps.budget_status_provider()
            except _OVERVIEW_READ_ERRORS as exc:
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
        except _OVERVIEW_READ_ERRORS as exc:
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
            filtered: list[tuple[WorkEntryRecord, WorkItemRecord, JsonObject]] = []
            for entry in roots:
                if entry.work_id not in work_cache:
                    work_cache[entry.work_id] = ro.collab.get_work_item(entry.work_id)
                work = work_cache[entry.work_id]
                if work is None:
                    continue
                meta_dict = parse_json_object(entry.meta_json)
                audience = meta_dict.get("audience") or (
                    "board" if work.kind == "initiative" else "internal"
                )
                if entry.kind == "status_update" and audience != "board":
                    continue
                filtered.append((entry, work, meta_dict))
            replies_all = ro.collab.list_entry_replies([e.entry_id for e, _, _ in filtered])
            by_root: dict[int, list[WorkEntryRecord]] = {}
            for rep in replies_all:
                if rep.reply_to_entry_id is not None:
                    by_root.setdefault(rep.reply_to_entry_id, []).append(rep)
            items = _format_briefing_items(filtered, by_root)
        items.sort(key=lambda x: x["created_at_ns"], reverse=True)
        page, nxt = paginate_items(items, cursor=cursor, limit=max(1, min(limit, 100)))
        return BriefingListDto(briefings=tuple(page), next_cursor=nxt)


def _format_briefing_items(
    filtered: list[tuple[WorkEntryRecord, WorkItemRecord, JsonObject]],
    by_root: dict[int, list[WorkEntryRecord]],
) -> list[BriefingItemRow]:
    items: list[BriefingItemRow] = []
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
                "links": parse_json_list(entry.links_json),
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


__all__ = [
    "DEFAULT_MAX_SUBSCRIBERS",
    "DEFAULT_RING_SIZE",
    "DEFAULT_SUBSCRIBER_QUEUE_SIZE",
    "AdminEventHub",
    "BoardOverviewDeps",
    "BoardOverviewReadModel",
    "ShiftProgressUpdate",
    "import_legacy_board_ack",
    "is_board_escalated_work",
]
