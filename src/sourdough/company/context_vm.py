"""Work-scoped session virtualization, taint isolation & context-pressure rollover (ADR-35, 37)."""

from __future__ import annotations

import json
import re
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass

from sourdough.foundation.config import ExecutionProfileConfig
from sourdough.foundation.contracts.execution import (
    SessionRecord,
    SessionStore,
    ShiftExecutionResult,
)
from sourdough.foundation.contracts.state_models import InboxItemRecord

_SCOPE_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]")
_ABNORMAL_STATUSES = frozenset({"failed", "timed_out", "interrupted"})
_MAX_HANDOFF_SUMMARY_CHARS = 500


def work_scope_name(work_id: str) -> str:
    """Derive canonical work-scoped acpx session name `work-<short_work_id>`."""
    cleaned = _SCOPE_SANITIZE_RE.sub("", work_id.strip())
    short = cleaned[:24] or "item"
    return f"work-{short}"


def _extract_batch_work_ids(batch: Sequence[InboxItemRecord]) -> tuple[str, ...]:
    found: list[str] = []
    for item in batch:
        try:
            raw = json.loads(item.event_payload_json)
        except json.JSONDecodeError:
            continue
        if not isinstance(raw, dict):
            continue
        inner = raw.get("payload")
        payload = inner if isinstance(inner, dict) else raw
        wid = payload.get("work_id") or raw.get("work_id")
        if not isinstance(wid, str) or not wid.strip():
            data = payload.get("data")
            if isinstance(data, dict):
                wid = data.get("work_id")
        if isinstance(wid, str) and wid.strip():
            clean = wid.strip()
            if clean not in found:
                found.append(clean)
    return tuple(found)


def extract_primary_work_id(
    batch: Sequence[InboxItemRecord], *, is_consolidation: bool = False
) -> str | None:
    """Return the single primary work_id for shift attribution when batch targets one Work."""
    if is_consolidation:
        return None
    work_ids = _extract_batch_work_ids(batch)
    return work_ids[0] if len(work_ids) == 1 else None


def resolve_session_scope(
    batch: Sequence[InboxItemRecord], *, is_consolidation: bool = False
) -> str:
    """Resolve deterministic acpx session scope from claimed inbox batch (ADR-37.1)."""
    if is_consolidation:
        return "consolidation"
    primary = extract_primary_work_id(batch, is_consolidation=False)
    if primary is not None:
        return work_scope_name(primary)
    return "ops"


def build_rollover_handoff_md(
    *,
    session_scope: str,
    prior_shift_id: str,
    peak_context_tokens: int,
    threshold_tokens: int,
    prior_summary: str,
    agent_dir: str,
) -> str:
    """Build bounded Session Rollover Handoff block injected into /tmp/shift_prompt.md."""
    trimmed = prior_summary.strip()[:_MAX_HANDOFF_SUMMARY_CHARS] or "(no text summary recorded)"
    clean_dir = agent_dir.strip("/")
    return (
        "## Session Rollover Handoff\n"
        f"- Scope `{session_scope}` rolled over cleanly after shift `{prior_shift_id}` "
        f"reached peak context `{peak_context_tokens:,}` tokens "
        f"(rollover threshold `{threshold_tokens:,}`).\n"
        f"- Prior shift summary: {trimmed}\n"
        f"- Review `/repo/{clean_dir}/MEMORY.md` and `/repo/{clean_dir}/memory/YYYY-MM-DD.md` "
        "for detailed durable notes before continuing."
    )


@dataclass(frozen=True, slots=True)
class SessionDecision:
    """Per-shift session scope, reset flag, and optional rollover handoff markdown."""

    session_scope: str
    reset_session: bool
    rollover_handoff_md: str = ""
    reset_reason: str = ""
    is_fresh_scope: bool = False


_MAX_TRACKED_SCOPES = 2048


def _lru_put[K, V](mapping: OrderedDict[K, V], key: K, value: V, *, limit: int) -> None:
    if key in mapping:
        mapping.move_to_end(key)
    mapping[key] = value
    while len(mapping) > limit:
        mapping.popitem(last=False)


class SessionLifecycleTracker:
    """Tracks tainted scopes, context-pressure rollovers, and closed work scopes."""

    def __init__(
        self,
        *,
        sessions: SessionStore | None = None,
        max_tracked_scopes: int = _MAX_TRACKED_SCOPES,
    ) -> None:
        self._sessions = sessions
        self._max_scopes = max(1, max_tracked_scopes)
        self._lock = threading.Lock()
        self._tainted: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._rollover_pending: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._closed_work_scopes: OrderedDict[str, None] = OrderedDict()
        self._hydrated: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._seen_scopes: OrderedDict[tuple[str, str], None] = OrderedDict()

    def _apply_hydrated_records(
        self,
        key: tuple[str, str],
        recent: Sequence[SessionRecord],
        *,
        profile: ExecutionProfileConfig,
        agent_dir: str,
    ) -> None:
        """Apply JSONL records read outside the lock to recover taint/rollover state."""
        if key in self._hydrated:
            return
        _lru_put(self._hydrated, key, None, limit=self._max_scopes)
        scope = key[1]
        for rec in reversed(recent):
            if rec.kind != "shift_end":
                continue
            receipt = rec.data.get("receipt")
            rec_scope = (
                receipt.get("session_scope")
                if isinstance(receipt, dict)
                else rec.data.get("session_scope")
            )
            if rec_scope != scope:
                continue
            _lru_put(self._seen_scopes, key, None, limit=self._max_scopes)
            status = str(rec.data.get("status") or "")
            if status in _ABNORMAL_STATUSES or rec.data.get("session_tainted") is True:
                _lru_put(self._tainted, key, None, limit=self._max_scopes)
                return
            if isinstance(receipt, dict) and profile.session_rollover_ratio > 0:
                peak_raw = receipt.get("peak_context_tokens", 0)
                peak = int(peak_raw) if isinstance(peak_raw, int) else 0
                threshold = int(profile.context_window_tokens * profile.session_rollover_ratio)
                if peak > threshold:
                    _lru_put(
                        self._rollover_pending,
                        key,
                        build_rollover_handoff_md(
                            session_scope=scope,
                            prior_shift_id=rec.shift_id,
                            peak_context_tokens=peak,
                            threshold_tokens=threshold,
                            prior_summary=str(receipt.get("outcome_summary") or ""),
                            agent_dir=agent_dir,
                        ),
                        limit=self._max_scopes,
                    )
            return

    def decide(
        self,
        agent_id: str,
        batch: Sequence[InboxItemRecord],
        *,
        is_consolidation: bool,
        profile: ExecutionProfileConfig,
        agent_dir: str,
    ) -> SessionDecision:
        """Determine session_scope, reset_session, and optional rollover handoff."""
        scope = resolve_session_scope(batch, is_consolidation=is_consolidation)
        if is_consolidation:
            return SessionDecision(
                session_scope=scope, reset_session=True, reset_reason="consolidation"
            )
        key = (agent_id, scope)
        with self._lock:
            needs_hydrate = self._sessions is not None and key not in self._hydrated
        recent: Sequence[SessionRecord] = ()
        if needs_hydrate and self._sessions is not None:
            recent = self._sessions.read_recent(agent_id, limit=25)
        with self._lock:
            if needs_hydrate:
                self._apply_hydrated_records(key, recent, profile=profile, agent_dir=agent_dir)
            if key in self._tainted:
                self._tainted.pop(key, None)
                self._rollover_pending.pop(key, None)
                return SessionDecision(
                    session_scope=scope,
                    reset_session=True,
                    reset_reason="tainted",
                    is_fresh_scope=True,
                )
            if scope in self._closed_work_scopes:
                self._closed_work_scopes.pop(scope, None)
                self._rollover_pending.pop(key, None)
                return SessionDecision(
                    session_scope=scope,
                    reset_session=True,
                    reset_reason="work_closed",
                    is_fresh_scope=True,
                )
            handoff = self._rollover_pending.pop(key, "")
            if handoff:
                return SessionDecision(
                    session_scope=scope,
                    reset_session=True,
                    rollover_handoff_md=handoff,
                    reset_reason="context_rollover",
                    is_fresh_scope=True,
                )
            fresh = key not in self._seen_scopes
        return SessionDecision(session_scope=scope, reset_session=False, is_fresh_scope=fresh)

    def record_outcome(
        self,
        *,
        agent_id: str,
        session_scope: str,
        result: ShiftExecutionResult,
        profile: ExecutionProfileConfig,
        agent_dir: str,
    ) -> None:
        """Update taint or rollover state after a shift finishes (ADR-35.2, ADR-37.2)."""
        key = (agent_id, session_scope)
        with self._lock:
            _lru_put(self._hydrated, key, None, limit=self._max_scopes)
            _lru_put(self._seen_scopes, key, None, limit=self._max_scopes)
            if result.status in _ABNORMAL_STATUSES:
                _lru_put(self._tainted, key, None, limit=self._max_scopes)
                self._rollover_pending.pop(key, None)
                return
            if result.status != "succeeded" or profile.session_rollover_ratio <= 0:
                return
            peak = result.receipt.peak_context_tokens if result.receipt is not None else 0
            threshold = int(profile.context_window_tokens * profile.session_rollover_ratio)
            if peak > threshold:
                summary = (
                    result.receipt.outcome_summary if result.receipt is not None else result.summary
                )
                _lru_put(
                    self._rollover_pending,
                    key,
                    build_rollover_handoff_md(
                        session_scope=session_scope,
                        prior_shift_id=result.shift_id,
                        peak_context_tokens=peak,
                        threshold_tokens=threshold,
                        prior_summary=summary,
                        agent_dir=agent_dir,
                    ),
                    limit=self._max_scopes,
                )

    def mark_work_closed(self, work_id: str) -> None:
        """Mark a terminal work item's session scope for fresh reset on any future touch."""
        if not work_id.strip():
            return
        with self._lock:
            _lru_put(
                self._closed_work_scopes, work_scope_name(work_id), None, limit=self._max_scopes
            )
