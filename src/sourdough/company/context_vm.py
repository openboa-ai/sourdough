"""Work-scoped session virtualization, durable per-agent scope state & context rollover."""

from __future__ import annotations

import json
import os
import pathlib
import re
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.foundation.config import ExecutionProfileConfig
from sourdough.foundation.contracts.execution import (
    SessionRecord,
    SessionStore,
    ShiftExecutionResult,
)
from sourdough.foundation.contracts.state_models import InboxItemRecord
from sourdough.foundation.inbox_payload import extract_inbox_work_id
from sourdough.foundation.lru import BoundedLru
from sourdough.foundation.telemetry import get_logger

_SCOPE_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_-]")
_ABNORMAL_STATUSES = frozenset({"failed", "timed_out", "interrupted"})
_MAX_HANDOFF_SUMMARY_CHARS = 500
_MAX_TRACKED_SCOPES = 2048
_log = get_logger("sourdough.context_vm")


def work_scope_name(work_id: str) -> str:
    """Derive canonical work-scoped acpx session name `work-<short_work_id>`."""
    cleaned = _SCOPE_SANITIZE_RE.sub("", work_id.strip())
    short = cleaned[:24] or "item"
    return f"work-{short}"


def _extract_batch_work_ids(batch: Sequence[InboxItemRecord]) -> tuple[str, ...]:
    found: list[str] = []
    for item in batch:
        wid = extract_inbox_work_id(item.event_payload_json)
        if wid and wid not in found:
            found.append(wid)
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
    """Resolve deterministic acpx session scope from claimed inbox batch."""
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
        f"- Review `/repo/{clean_dir}/MEMORY.md` and "
        f"`/repo/{clean_dir}/memory/daily/YYYY-MM-DD.md` "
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


def _scope_state_path(data_dir: pathlib.Path, agent_id: str) -> pathlib.Path:
    safe_id = _SCOPE_SANITIZE_RE.sub("", agent_id.strip()) or "agent"
    return data_dir / "state" / "agents" / safe_id / "scope_state.json"


def _read_scope_state_file(path: pathlib.Path) -> dict[str, dict[str, Any]] | None:
    if not path.is_file():
        return None
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _log.warning("scope_state_read_failed", path=str(path), error=str(exc))
        return None
    if not isinstance(raw, dict):
        return None
    scopes = raw.get("scopes")
    if not isinstance(scopes, dict):
        return None
    return {str(k): v for k, v in scopes.items() if isinstance(v, dict)}


def _write_scope_state_file(path: pathlib.Path, scopes: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".scope_state-", suffix=".tmp")
    tmp_path = pathlib.Path(tmp_name)
    fd_owned = True
    try:
        os.fchmod(fd, 0o600)
        fd_owned = False
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "scopes": scopes}, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if fd_owned:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise


_MAX_TRACKED_AGENTS = 256


@dataclass(slots=True)
class _ScopeEntry:
    seen: bool = False
    tainted: bool = False
    rollover_handoff_md: str = ""
    last_reset_at_ns: int = 0
    hydrated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "seen": self.seen,
            "tainted": self.tainted,
            "rollover_handoff_md": self.rollover_handoff_md,
            "last_reset_at_ns": self.last_reset_at_ns,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> _ScopeEntry:
        handoff = raw.get("rollover_handoff_md")
        raw_reset = raw.get("last_reset_at_ns", 0)
        reset_ns = (
            raw_reset
            if isinstance(raw_reset, int) and not isinstance(raw_reset, bool) and raw_reset > 0
            else 0
        )
        return cls(
            seen=bool(raw.get("seen")),
            tainted=bool(raw.get("tainted")),
            rollover_handoff_md=handoff if isinstance(handoff, str) else "",
            last_reset_at_ns=reset_ns,
            hydrated=True,
        )


class _AgentScopeState:
    __slots__ = ("_max_scopes", "file_backed", "had_eviction", "jsonl_migrated", "scopes")

    def __init__(self, max_scopes: int) -> None:
        self._max_scopes = max(1, max_scopes)
        self.scopes: BoundedLru[str, _ScopeEntry] = BoundedLru(self._max_scopes)
        self.file_backed = False
        self.jsonl_migrated = False
        self.had_eviction = False

    def put_scope(self, scope: str, entry: _ScopeEntry) -> None:
        if scope not in self.scopes and len(self.scopes) >= self._max_scopes:
            self.had_eviction = True
        self.scopes.put(scope, entry)


class SessionLifecycleTracker:
    """Tracks durable per-agent tainted scopes, rollovers & work-closure resets."""

    def __init__(
        self,
        *,
        sessions: SessionStore | None = None,
        data_dir: pathlib.Path | None = None,
        max_tracked_scopes: int = _MAX_TRACKED_SCOPES,
    ) -> None:
        self._sessions = sessions
        self._data_dir = data_dir
        self._max_scopes = max(1, max_tracked_scopes)
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._agents: BoundedLru[str, _AgentScopeState] = BoundedLru(_MAX_TRACKED_AGENTS)
        self._closed_work_scopes: BoundedLru[str, None] = BoundedLru(self._max_scopes)

    def _ensure_agent_loaded(self, agent_id: str, *, scope: str | None = None) -> _AgentScopeState:
        """Load per-agent durable scope state, reloading evicted scopes from disk on demand."""
        with self._lock:
            existing = self._agents.get(agent_id)
            if existing is not None and (
                self._data_dir is None
                or scope is None
                or not existing.file_backed
                or not existing.had_eviction
                or scope in existing.scopes
            ):
                return existing
            if self._data_dir is None:
                fresh = _AgentScopeState(self._max_scopes)
                self._agents.put(agent_id, fresh)
                return fresh

        path = _scope_state_path(self._data_dir, agent_id)
        with self._io_lock:
            loaded = _read_scope_state_file(path)

        with self._lock:
            agent = self._agents.get(agent_id)
            if agent is None:
                agent = _AgentScopeState(self._max_scopes)
                if loaded is not None:
                    agent.file_backed = True
                    for s_name, raw_entry in loaded.items():
                        if s_name != scope:
                            agent.put_scope(s_name, _ScopeEntry.from_dict(raw_entry))
                    if scope is not None and scope in loaded:
                        agent.put_scope(scope, _ScopeEntry.from_dict(loaded[scope]))
                self._agents.put(agent_id, agent)
            elif (
                scope is not None
                and scope not in agent.scopes
                and loaded is not None
                and scope in loaded
            ):
                agent.put_scope(scope, _ScopeEntry.from_dict(loaded[scope]))
            return agent

    def _persist_agent(self, agent_id: str) -> None:
        if self._data_dir is None:
            return
        path = _scope_state_path(self._data_dir, agent_id)
        with self._io_lock:
            with self._lock:
                agent = self._agents.get(agent_id)
                if agent is None:
                    return
                ram_scopes = {s: e.to_dict() for s, e in agent.scopes.items()}
                need_merge = agent.had_eviction
                agent.file_backed = True
            if need_merge:
                on_disk = _read_scope_state_file(path) or {}
                scopes_to_write = {**on_disk, **ram_scopes}
            else:
                scopes_to_write = ram_scopes
            try:
                _write_scope_state_file(path, scopes_to_write)
            except OSError as exc:
                _log.warning("scope_state_write_failed", agent_id=agent_id, error=str(exc))

    def _hydrate_all_legacy_scopes_locked(
        self,
        agent: _AgentScopeState,
        recent: Sequence[SessionRecord],
        *,
        profile: ExecutionProfileConfig,
        agent_dir: str,
    ) -> None:
        """Hydrate all legacy JSONL scopes before scope_state.json becomes authoritative."""
        if agent.jsonl_migrated or agent.file_backed:
            return
        agent.jsonl_migrated = True
        seen_in_scan: set[str] = set()
        for rec in reversed(recent):
            if rec.kind != "shift_end":
                continue
            receipt = rec.data.get("receipt")
            rec_scope = (
                receipt.get("session_scope")
                if isinstance(receipt, dict)
                else rec.data.get("session_scope")
            )
            if not isinstance(rec_scope, str) or not rec_scope or rec_scope in seen_in_scan:
                continue
            seen_in_scan.add(rec_scope)
            if rec_scope in agent.scopes:
                continue
            entry = _ScopeEntry(seen=True, hydrated=True)
            status = str(rec.data.get("status") or "")
            if status in _ABNORMAL_STATUSES or rec.data.get("session_tainted") is True:
                entry.tainted = True
            elif isinstance(receipt, dict) and profile.session_rollover_ratio > 0:
                peak_raw = receipt.get("peak_context_tokens", 0)
                peak = int(peak_raw) if isinstance(peak_raw, int) else 0
                threshold = int(profile.context_window_tokens * profile.session_rollover_ratio)
                if peak > threshold:
                    entry.rollover_handoff_md = build_rollover_handoff_md(
                        session_scope=rec_scope,
                        prior_shift_id=rec.shift_id,
                        peak_context_tokens=peak,
                        threshold_tokens=threshold,
                        prior_summary=str(receipt.get("outcome_summary") or ""),
                        agent_dir=agent_dir,
                    )
            agent.put_scope(rec_scope, entry)

    def _ensure_legacy_jsonl_hydrated(
        self,
        agent_id: str,
        agent: _AgentScopeState,
        *,
        profile: ExecutionProfileConfig,
        agent_dir: str,
    ) -> None:
        """Migrate all legacy JSONL scopes once when scope_state.json does not exist yet."""
        if self._sessions is None:
            return
        with self._lock:
            if agent.file_backed or agent.jsonl_migrated:
                return
        recent = self._sessions.read_recent(agent_id, limit=25)
        with self._lock:
            self._hydrate_all_legacy_scopes_locked(
                agent, recent, profile=profile, agent_dir=agent_dir
            )

    def _evaluate_locked(
        self,
        agent: _AgentScopeState,
        scope: str,
        *,
        work_completed_at_ns: int | None,
    ) -> tuple[SessionDecision, bool]:
        entry = agent.scopes.get(scope)
        last_reset = entry.last_reset_at_ns if entry is not None else 0
        if entry is not None and entry.tainted:
            entry.tainted = False
            entry.rollover_handoff_md = ""
            if work_completed_at_ns is not None and work_completed_at_ns > last_reset:
                entry.last_reset_at_ns = work_completed_at_ns
            return SessionDecision(scope, True, "", "tainted", True), True
        closed_by_ts = work_completed_at_ns is not None and work_completed_at_ns > last_reset
        closed_by_ram = scope in self._closed_work_scopes
        if closed_by_ts or closed_by_ram:
            self._closed_work_scopes.pop(scope, None)
            if entry is None:
                entry = _ScopeEntry(hydrated=True)
                agent.put_scope(scope, entry)
            if work_completed_at_ns is not None:
                entry.last_reset_at_ns = max(last_reset, work_completed_at_ns)
            entry.rollover_handoff_md = ""
            return SessionDecision(scope, True, "", "work_closed", True), True
        if entry is not None and entry.rollover_handoff_md:
            handoff = entry.rollover_handoff_md
            entry.rollover_handoff_md = ""
            return SessionDecision(scope, True, handoff, "context_rollover", True), True
        fresh = entry is None or not entry.seen
        return SessionDecision(scope, False, "", "", fresh), False

    def decide(
        self,
        agent_id: str,
        batch: Sequence[InboxItemRecord],
        *,
        is_consolidation: bool,
        profile: ExecutionProfileConfig,
        agent_dir: str,
        work_completed_at_ns: int | None = None,
    ) -> SessionDecision:
        """Determine session_scope, reset_session, and optional rollover handoff."""
        scope = resolve_session_scope(batch, is_consolidation=is_consolidation)
        if is_consolidation:
            return SessionDecision(
                session_scope=scope, reset_session=True, reset_reason="consolidation"
            )
        agent = self._ensure_agent_loaded(agent_id, scope=scope)
        self._ensure_legacy_jsonl_hydrated(agent_id, agent, profile=profile, agent_dir=agent_dir)
        with self._lock:
            decision, dirty = self._evaluate_locked(
                agent, scope, work_completed_at_ns=work_completed_at_ns
            )
        if dirty:
            self._persist_agent(agent_id)
        return decision

    def record_outcome(
        self,
        *,
        agent_id: str,
        session_scope: str,
        result: ShiftExecutionResult,
        profile: ExecutionProfileConfig,
        agent_dir: str,
    ) -> None:
        """Update and persist taint or rollover state after a shift finishes."""
        agent = self._ensure_agent_loaded(agent_id, scope=session_scope)
        self._ensure_legacy_jsonl_hydrated(agent_id, agent, profile=profile, agent_dir=agent_dir)
        with self._lock:
            entry = agent.scopes.get(session_scope)
            if entry is None:
                entry = _ScopeEntry()
                agent.put_scope(session_scope, entry)
            entry.hydrated = True
            entry.seen = True
            if result.status in _ABNORMAL_STATUSES:
                entry.tainted = True
                entry.rollover_handoff_md = ""
            elif result.status == "succeeded" and profile.session_rollover_ratio > 0:
                peak = result.receipt.peak_context_tokens if result.receipt is not None else 0
                threshold = int(profile.context_window_tokens * profile.session_rollover_ratio)
                if peak > threshold:
                    summary = (
                        result.receipt.outcome_summary
                        if result.receipt is not None
                        else result.summary
                    )
                    entry.rollover_handoff_md = build_rollover_handoff_md(
                        session_scope=session_scope,
                        prior_shift_id=result.shift_id,
                        peak_context_tokens=peak,
                        threshold_tokens=threshold,
                        prior_summary=summary,
                        agent_dir=agent_dir,
                    )
        self._persist_agent(agent_id)

    def mark_work_closed(self, work_id: str) -> None:
        """Mark a terminal work item's session scope for fresh reset on any future touch."""
        if not work_id.strip():
            return
        with self._lock:
            self._closed_work_scopes.put(work_scope_name(work_id), None)
