"""Work-scoped session virtualization, durable per-agent scope state & context rollover."""

from __future__ import annotations

import json
import os
import pathlib
import re
import tempfile
import threading
from collections.abc import Sequence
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
        self._tainted: BoundedLru[tuple[str, str], None] = BoundedLru(self._max_scopes)
        self._rollover_pending: BoundedLru[tuple[str, str], str] = BoundedLru(self._max_scopes)
        self._closed_work_scopes: BoundedLru[str, None] = BoundedLru(self._max_scopes)
        self._hydrated: BoundedLru[tuple[str, str], None] = BoundedLru(self._max_scopes)
        self._seen_scopes: BoundedLru[tuple[str, str], None] = BoundedLru(self._max_scopes)
        self._last_reset_at_ns: BoundedLru[tuple[str, str], int] = BoundedLru(self._max_scopes)
        self._loaded_agents: set[str] = set()
        self._file_backed_agents: set[str] = set()
        self._jsonl_migrated_agents: set[str] = set()

    def _ensure_agent_file_loaded(self, agent_id: str) -> bool:
        """Load `<data_dir>/state/agents/<id>/scope_state.json` once outside self._lock."""
        if self._data_dir is None:
            return False
        with self._lock:
            if agent_id in self._loaded_agents:
                return agent_id in self._file_backed_agents
        path = _scope_state_path(self._data_dir, agent_id)
        with self._io_lock:
            loaded = _read_scope_state_file(path)
        with self._lock:
            if agent_id in self._loaded_agents:
                return agent_id in self._file_backed_agents
            self._loaded_agents.add(agent_id)
            if loaded is None:
                return False
            self._file_backed_agents.add(agent_id)
            for scope, entry in loaded.items():
                key = (agent_id, scope)
                self._hydrated.put(key, None)
                if entry.get("seen"):
                    self._seen_scopes.put(key, None)
                if entry.get("tainted"):
                    self._tainted.put(key, None)
                handoff = entry.get("rollover_handoff_md")
                if isinstance(handoff, str) and handoff:
                    self._rollover_pending.put(key, handoff)
                raw_reset = entry.get("last_reset_at_ns", 0)
                if isinstance(raw_reset, int) and not isinstance(raw_reset, bool) and raw_reset > 0:
                    self._last_reset_at_ns.put(key, raw_reset)
            return True

    def _snapshot_agent_scopes_locked(self, agent_id: str) -> dict[str, dict[str, Any]]:
        ordered_scopes: list[str] = []
        seen_set: set[str] = set()
        for store in (
            self._seen_scopes,
            self._tainted,
            self._rollover_pending,
            self._last_reset_at_ns,
        ):
            for k in store:
                if k[0] == agent_id and k[1] not in seen_set:
                    seen_set.add(k[1])
                    ordered_scopes.append(k[1])
        if len(ordered_scopes) > self._max_scopes:
            ordered_scopes = ordered_scopes[-self._max_scopes :]
        out: dict[str, dict[str, Any]] = {}
        for scope in ordered_scopes:
            key = (agent_id, scope)
            out[scope] = {
                "seen": key in self._seen_scopes,
                "tainted": key in self._tainted,
                "rollover_handoff_md": self._rollover_pending.get(key) or "",
                "last_reset_at_ns": self._last_reset_at_ns.get(key) or 0,
            }
        return out

    def _persist_agent(self, agent_id: str) -> None:
        if self._data_dir is None:
            return
        path = _scope_state_path(self._data_dir, agent_id)
        with self._io_lock:
            with self._lock:
                scopes = self._snapshot_agent_scopes_locked(agent_id)
                self._loaded_agents.add(agent_id)
                self._file_backed_agents.add(agent_id)
            try:
                _write_scope_state_file(path, scopes)
            except OSError as exc:
                _log.warning("scope_state_write_failed", agent_id=agent_id, error=str(exc))

    def _hydrate_all_legacy_scopes_locked(
        self,
        agent_id: str,
        recent: Sequence[SessionRecord],
        *,
        profile: ExecutionProfileConfig,
        agent_dir: str,
    ) -> None:
        """Hydrate all legacy JSONL scopes before scope_state.json becomes authoritative."""
        if agent_id in self._jsonl_migrated_agents or agent_id in self._file_backed_agents:
            return
        self._jsonl_migrated_agents.add(agent_id)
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
            s_key = (agent_id, rec_scope)
            if s_key in self._hydrated:
                continue
            self._hydrated.put(s_key, None)
            self._seen_scopes.put(s_key, None)
            status = str(rec.data.get("status") or "")
            if status in _ABNORMAL_STATUSES or rec.data.get("session_tainted") is True:
                self._tainted.put(s_key, None)
                continue
            if isinstance(receipt, dict) and profile.session_rollover_ratio > 0:
                peak_raw = receipt.get("peak_context_tokens", 0)
                peak = int(peak_raw) if isinstance(peak_raw, int) else 0
                threshold = int(profile.context_window_tokens * profile.session_rollover_ratio)
                if peak > threshold:
                    self._rollover_pending.put(
                        s_key,
                        build_rollover_handoff_md(
                            session_scope=rec_scope,
                            prior_shift_id=rec.shift_id,
                            peak_context_tokens=peak,
                            threshold_tokens=threshold,
                            prior_summary=str(receipt.get("outcome_summary") or ""),
                            agent_dir=agent_dir,
                        ),
                    )

    def _ensure_legacy_jsonl_hydrated(
        self,
        agent_id: str,
        *,
        file_loaded: bool,
        profile: ExecutionProfileConfig,
        agent_dir: str,
    ) -> None:
        """Migrate all legacy JSONL scopes once when scope_state.json does not exist yet."""
        if file_loaded or self._sessions is None:
            return
        with self._lock:
            if agent_id in self._jsonl_migrated_agents or agent_id in self._file_backed_agents:
                return
        recent = self._sessions.read_recent(agent_id, limit=25)
        with self._lock:
            self._hydrate_all_legacy_scopes_locked(
                agent_id, recent, profile=profile, agent_dir=agent_dir
            )

    def _evaluate_locked(
        self,
        key: tuple[str, str],
        *,
        work_completed_at_ns: int | None,
    ) -> tuple[SessionDecision, bool]:
        scope = key[1]
        last_reset = self._last_reset_at_ns.get(key) or 0
        if key in self._tainted:
            self._tainted.pop(key, None)
            self._rollover_pending.pop(key, None)
            if work_completed_at_ns is not None and work_completed_at_ns > last_reset:
                self._last_reset_at_ns.put(key, work_completed_at_ns)
            return SessionDecision(scope, True, "", "tainted", True), True
        closed_by_ts = work_completed_at_ns is not None and work_completed_at_ns > last_reset
        closed_by_ram = scope in self._closed_work_scopes
        if closed_by_ts or closed_by_ram:
            self._closed_work_scopes.pop(scope, None)
            if work_completed_at_ns is not None:
                self._last_reset_at_ns.put(key, max(last_reset, work_completed_at_ns))
            self._rollover_pending.pop(key, None)
            return SessionDecision(scope, True, "", "work_closed", True), True
        handoff = self._rollover_pending.pop(key, None) or ""
        if handoff:
            return SessionDecision(scope, True, handoff, "context_rollover", True), True
        fresh = key not in self._seen_scopes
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
        file_loaded = self._ensure_agent_file_loaded(agent_id)
        self._ensure_legacy_jsonl_hydrated(
            agent_id, file_loaded=file_loaded, profile=profile, agent_dir=agent_dir
        )
        key = (agent_id, scope)
        with self._lock:
            self._hydrated.put(key, None)
            decision, dirty = self._evaluate_locked(key, work_completed_at_ns=work_completed_at_ns)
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
        file_loaded = self._ensure_agent_file_loaded(agent_id)
        self._ensure_legacy_jsonl_hydrated(
            agent_id, file_loaded=file_loaded, profile=profile, agent_dir=agent_dir
        )
        key = (agent_id, session_scope)
        with self._lock:
            self._hydrated.put(key, None)
            self._seen_scopes.put(key, None)
            if result.status in _ABNORMAL_STATUSES:
                self._tainted.put(key, None)
                self._rollover_pending.pop(key, None)
            elif result.status == "succeeded" and profile.session_rollover_ratio > 0:
                peak = result.receipt.peak_context_tokens if result.receipt is not None else 0
                threshold = int(profile.context_window_tokens * profile.session_rollover_ratio)
                if peak > threshold:
                    summary = (
                        result.receipt.outcome_summary
                        if result.receipt is not None
                        else result.summary
                    )
                    self._rollover_pending.put(
                        key,
                        build_rollover_handoff_md(
                            session_scope=session_scope,
                            prior_shift_id=result.shift_id,
                            peak_context_tokens=peak,
                            threshold_tokens=threshold,
                            prior_summary=summary,
                            agent_dir=agent_dir,
                        ),
                    )
        self._persist_agent(agent_id)

    def mark_work_closed(self, work_id: str) -> None:
        """Mark a terminal work item's session scope for fresh reset on any future touch."""
        if not work_id.strip():
            return
        with self._lock:
            self._closed_work_scopes.put(work_scope_name(work_id), None)
