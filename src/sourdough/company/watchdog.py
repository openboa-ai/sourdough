"""Gray-Failure Health Watchdog: $0 periodic silent-failure detector."""

from __future__ import annotations

import json
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.company.governance import resolve_executive_from_provider
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    InboxItemRecord,
    OperationalSignalRecord,
    ShiftRecord,
    SignalSeverity,
    WorkEntryRecord,
    WorkItemRecord,
)
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    is_board_principal,
    normalize_agent_id,
)
from sourdough.foundation.telemetry import get_logger
from sourdough.foundation.work_branches import work_branch_aliases

_log = get_logger("sourdough.watchdog")
_MAX_EMITTED_KEYS = 2048
_DANGER_ALERT_KINDS = frozenset({"dead_letter_inbox", "consecutive_shift_failures"})


@dataclass(frozen=True, slots=True)
class WatchdogConfig:
    """Bounded operational thresholds for read-only gray-failure health checks ($0 LLM)."""

    interval_seconds: float = 60.0
    consecutive_failure_threshold: int = 3
    unmerged_done_grace_seconds: float = 300.0
    stalled_work_seconds: float = 3600.0
    config_provider: Callable[[], RuntimeConfig] | None = None


@dataclass(frozen=True, slots=True)
class HealthAlert:
    """Single detected operational gray failure ready for deduplicated event emission."""

    kind: str
    dedupe_key: str
    resource_ref: str
    summary: str
    details: Mapping[str, Any]


def _detect_dead_letters(dead_letters: list[InboxItemRecord]) -> list[HealthAlert]:
    alerts: list[HealthAlert] = []
    for item in dead_letters[:20]:
        alerts.append(
            HealthAlert(
                kind="dead_letter_inbox",
                dedupe_key=f"health:dead_letter:{item.item_id}",
                resource_ref=f"agent:{item.agent_id}",
                summary=(
                    f"Inbox item '{item.item_id}' ({item.topic}) for '{item.agent_id}' "
                    f"reached dead_letter after {item.attempt_count} attempts."
                ),
                details={
                    "item_id": item.item_id,
                    "agent_id": item.agent_id,
                    "topic": item.topic,
                    "attempt_count": item.attempt_count,
                    "last_error": item.last_error or "",
                },
            )
        )
    return alerts


def _detect_consecutive_failures(
    active_agents: list[AgentRecord],
    shifts: list[ShiftRecord],
    *,
    threshold: int,
) -> list[HealthAlert]:
    by_agent: dict[str, list[ShiftRecord]] = {}
    for sh in shifts:
        by_agent.setdefault(sh.agent_id, []).append(sh)

    alerts: list[HealthAlert] = []
    for ag in active_agents:
        settled = [
            s for s in by_agent.get(ag.agent_id, []) if s.status not in {"running", "interrupted"}
        ]
        settled.sort(key=lambda s: s.started_at_ns, reverse=True)
        if len(settled) < threshold:
            continue
        window = settled[:threshold]
        if all(s.status != "succeeded" for s in window):
            latest = window[0]
            alerts.append(
                HealthAlert(
                    kind="consecutive_shift_failures",
                    dedupe_key=f"health:consec_fail:{ag.agent_id}:{latest.shift_id}",
                    resource_ref=f"agent:{ag.agent_id}",
                    summary=(
                        f"Employee '{ag.agent_id}' suffered {threshold} consecutive "
                        f"non-succeeded shifts (latest: {latest.status}/{latest.error_code})."
                    ),
                    details={
                        "agent_id": ag.agent_id,
                        "consecutive_failures": threshold,
                        "latest_shift_id": latest.shift_id,
                        "latest_status": latest.status,
                        "latest_error_code": latest.error_code or "",
                    },
                )
            )
    return alerts


def _detect_unmerged_done_work(
    work_items: list[WorkItemRecord],
    repo: RepoStore | None,
    *,
    now_ns: int,
    grace_ns: int,
) -> list[HealthAlert]:
    if repo is None:
        return []
    try:
        unmerged_names = {b.name for b in repo.list_branches(prefix="work/") if not b.merged}
    except Exception as exc:
        _log.warning("watchdog_list_branches_failed", error=str(exc))
        return []
    if not unmerged_names:
        return []

    alerts: list[HealthAlert] = []
    for item in work_items:
        if item.status != "done" or (now_ns - item.updated_at_ns) < grace_ns:
            continue
        for branch in work_branch_aliases(item.links_json, item.assignee_id):
            if branch in unmerged_names:
                alerts.append(
                    HealthAlert(
                        kind="unmerged_done_branch",
                        dedupe_key=f"health:unmerged_done:{item.work_id}:{branch}",
                        resource_ref=f"work:{item.work_id}",
                        summary=(
                            f"Work item '{item.work_id}' is marked 'done' but linked branch "
                            f"'{branch}' remains unmerged."
                        ),
                        details={
                            "work_id": item.work_id,
                            "branch": branch,
                            "assignee_id": item.assignee_id or "",
                        },
                    )
                )
    return alerts


def _work_ids_awaiting_board_elicitation(open_elicitations: Sequence[WorkEntryRecord]) -> set[str]:
    found: set[str] = set()
    for el in open_elicitations:
        try:
            meta = json.loads(el.meta_json or "{}")
        except json.JSONDecodeError:
            meta = {}
        raw_target = str(meta.get("target_id") or "") if isinstance(meta, dict) else ""
        if is_board_principal(raw_target):
            found.add(el.work_id)
    return found


def _is_waiting_on_board_children(
    item: WorkItemRecord,
    children_by_parent: Mapping[str, list[WorkItemRecord]],
    board_elicit_work_ids: set[str],
) -> bool:
    """Return True when all incomplete children of an in_progress parent await Board action."""
    children = children_by_parent.get(item.work_id, [])
    incomplete = [c for c in children if c.status not in {"done", "cancelled"}]
    if not incomplete:
        return False
    for child in incomplete:
        awaiting_review = child.status == "in_review" and is_board_principal(child.reviewer_id)
        awaiting_input = child.status == "needs_input" and child.work_id in board_elicit_work_ids
        if not (awaiting_review or awaiting_input):
            return False
    return True


def _last_shift_timestamps(shifts: Sequence[ShiftRecord]) -> tuple[dict[str, int], dict[str, int]]:
    by_work: dict[str, int] = {}
    by_agent: dict[str, int] = {}
    for sh in shifts:
        ts = sh.finished_at_ns or sh.started_at_ns
        if sh.work_id and ts > by_work.get(sh.work_id, 0):
            by_work[sh.work_id] = ts
        if ts > by_agent.get(sh.agent_id, 0):
            by_agent[sh.agent_id] = ts
    return by_work, by_agent


def _detect_stalled_work(
    work_items: list[WorkItemRecord],
    shifts: list[ShiftRecord],
    *,
    open_elicitations: Sequence[WorkEntryRecord] = (),
    now_ns: int,
    stall_ns: int,
) -> list[HealthAlert]:
    last_shift_by_work, last_shift_by_agent = _last_shift_timestamps(shifts)
    children_by_parent: dict[str, list[WorkItemRecord]] = {}
    for w in work_items:
        if w.parent_id:
            children_by_parent.setdefault(w.parent_id, []).append(w)
    board_elicit_ids = _work_ids_awaiting_board_elicitation(open_elicitations)

    alerts: list[HealthAlert] = []
    for item in work_items:
        if (
            item.status != "in_progress"
            or (now_ns - item.updated_at_ns) < stall_ns
            or _is_waiting_on_board_children(item, children_by_parent, board_elicit_ids)
        ):
            continue
        last_activity = last_shift_by_work.get(item.work_id, 0) or (
            last_shift_by_agent.get(item.assignee_id, 0) if item.assignee_id else 0
        )
        if last_activity >= item.updated_at_ns and (now_ns - last_activity) < stall_ns:
            continue
        alerts.append(
            HealthAlert(
                kind="stalled_in_progress_work",
                dedupe_key=f"health:stalled_work:{item.work_id}:v{item.version}",
                resource_ref=f"work:{item.work_id}",
                summary=(
                    f"Work item '{item.work_id}' ('{item.title}') has been in_progress "
                    "without shift activity past the stall threshold."
                ),
                details={
                    "work_id": item.work_id,
                    "title": item.title,
                    "assignee_id": item.assignee_id or "",
                    "version": item.version,
                },
            )
        )
    return alerts


def _detect_elicitation_anomalies(
    work_items: list[WorkItemRecord],
    open_elicitations: Sequence[WorkEntryRecord],
    active_ids: set[str],
    *,
    now_ns: int,
    stall_ns: int,
) -> list[HealthAlert]:
    by_work = {w.work_id: w for w in work_items}
    alerts: list[HealthAlert] = []
    for el in open_elicitations:
        work = by_work.get(el.work_id)
        if work is None or work.status != "needs_input":
            continue
        try:
            meta = json.loads(el.meta_json or "{}")
        except json.JSONDecodeError:
            meta = {}
        raw_target = str(meta.get("target_id") or "") if isinstance(meta, dict) else ""
        if not raw_target or is_board_principal(raw_target):
            continue
        clean_target = normalize_agent_id(raw_target)
        if clean_target not in active_ids:
            alerts.append(
                HealthAlert(
                    kind="orphaned_elicitation",
                    dedupe_key=f"health:orphan_elicit:{el.entry_id}:{clean_target}",
                    resource_ref=f"work:{work.work_id}",
                    summary=(
                        f"Work item '{work.work_id}' awaits elicitation #{el.entry_id} "
                        f"from inactive employee '{clean_target}'."
                    ),
                    details={
                        "work_id": work.work_id,
                        "entry_id": el.entry_id,
                        "target_id": clean_target,
                    },
                )
            )
        elif (now_ns - el.created_at_ns) >= stall_ns:
            alerts.append(
                HealthAlert(
                    kind="stalled_needs_input_work",
                    dedupe_key=f"health:stalled_elicit:{el.entry_id}",
                    resource_ref=f"work:{work.work_id}",
                    summary=(
                        f"Work item '{work.work_id}' has been awaiting elicitation #{el.entry_id} "
                        f"from '{clean_target}' past the stall threshold."
                    ),
                    details={
                        "work_id": work.work_id,
                        "entry_id": el.entry_id,
                        "target_id": clean_target,
                    },
                )
            )
    return alerts


class HealthWatchdog:
    """Periodic read-only gray-failure detector emitting deduplicated company.health_alert."""

    def __init__(
        self,
        *,
        state: StateStore,
        transport: EventTransport,
        repo: RepoStore | None = None,
        config: WatchdogConfig | None = None,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
    ) -> None:
        self._state = state
        self._transport = transport
        self._repo = repo
        self._cfg = config or WatchdogConfig()
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = ids or UuidIdGenerator()
        self._last_check_ns: int | None = None
        self._emitted_keys: OrderedDict[str, None] = OrderedDict()
        self._last_alerts: tuple[HealthAlert, ...] = ()

    def active_alerts(self) -> tuple[HealthAlert, ...]:
        """Return alerts observed on the latest health scan for :8080 Board overview."""
        return self._last_alerts

    def _record_emitted(self, key: str) -> None:
        self._emitted_keys[key] = None
        self._emitted_keys.move_to_end(key)
        while len(self._emitted_keys) > _MAX_EMITTED_KEYS:
            self._emitted_keys.popitem(last=False)

    def _persist_alerts_as_signals(self, alerts: Sequence[HealthAlert], *, now_ns: int) -> None:
        if not alerts:
            return
        try:
            with self._state.begin_write() as uow:
                for alert in alerts:
                    severity: SignalSeverity = (
                        "danger" if alert.kind in _DANGER_ALERT_KINDS else "warning"
                    )
                    details = {"kind": alert.kind, **dict(alert.details)}
                    uow.signals.upsert_active(
                        OperationalSignalRecord(
                            signal_id=self._ids.new_id("sig"),
                            category="alert",
                            severity=severity,
                            dedupe_key=alert.dedupe_key,
                            resource_ref=alert.resource_ref,
                            status="open",
                            summary=alert.summary,
                            details_json=json.dumps(details, sort_keys=True, ensure_ascii=False),
                            detected_at_ns=now_ns,
                            updated_at_ns=now_ns,
                        )
                    )
                uow.commit()
        except Exception as exc:
            _log.warning("watchdog_signal_persist_failed", error=str(exc))

    async def check_if_due(self, *, force: bool = False) -> list[HealthAlert]:
        """Run bounded read-only health scan when interval has elapsed; emit new alerts."""
        now_ns = self._clock.now_ns()
        interval_ns = int(self._cfg.interval_seconds * 1_000_000_000)
        if (
            not force
            and self._last_check_ns is not None
            and (now_ns - self._last_check_ns) < interval_ns
        ):
            return []
        self._last_check_ns = now_ns

        with self._state.begin_read() as ro:
            active_agents = list(ro.agents.list(status="active"))
            dead_letters = list(ro.scheduler.list_inbox_items(state="dead_letter", limit=50))
            shifts = list(ro.scheduler.list_shifts(limit=300))
            work_items = list(ro.collab.list_work_items(limit=500))
            open_elicitations = list(ro.collab.list_open_elicitations())

        active_ids = {a.agent_id for a in active_agents}
        stall_ns = int(self._cfg.stalled_work_seconds * 1_000_000_000)
        alerts: list[HealthAlert] = [
            *_detect_dead_letters(dead_letters),
            *_detect_consecutive_failures(
                active_agents, shifts, threshold=self._cfg.consecutive_failure_threshold
            ),
            *_detect_unmerged_done_work(
                work_items,
                self._repo,
                now_ns=now_ns,
                grace_ns=int(self._cfg.unmerged_done_grace_seconds * 1_000_000_000),
            ),
            *_detect_stalled_work(
                work_items,
                shifts,
                open_elicitations=open_elicitations,
                now_ns=now_ns,
                stall_ns=stall_ns,
            ),
            *_detect_elicitation_anomalies(
                work_items, open_elicitations, active_ids, now_ns=now_ns, stall_ns=stall_ns
            ),
        ]
        self._last_alerts = tuple(alerts)
        self._persist_alerts_as_signals(alerts, now_ns=now_ns)

        exec_id = resolve_executive_from_provider(self._cfg.config_provider)
        targets: tuple[str, ...] = (exec_id,) if exec_id in active_ids else ()
        newly_emitted: list[HealthAlert] = []
        for alert in alerts:
            if alert.dedupe_key in self._emitted_keys:
                continue
            ev_id = self._ids.new_id("ev")
            try:
                await self._transport.publish(
                    EventEnvelope(
                        event_id=ev_id,
                        topic="company.health_alert",
                        source="core.watchdog",
                        actor_id="system",
                        resource_ref=alert.resource_ref,
                        target_ids=targets,
                        dedupe_key=alert.dedupe_key,
                        correlation_id=ev_id,
                        loop_depth=0,
                        occurred_at_ns=now_ns,
                        payload={
                            "kind": alert.kind,
                            "summary": alert.summary,
                            **dict(alert.details),
                        },
                    )
                )
            except Exception as exc:
                _log.warning(
                    "watchdog_alert_publish_failed",
                    dedupe_key=alert.dedupe_key,
                    error=str(exc),
                )
                continue
            self._record_emitted(alert.dedupe_key)
            newly_emitted.append(alert)
        return newly_emitted
