"""External Operational Pause (Kill Switch) strictly outside IAM/policy tables."""

from __future__ import annotations

import os
import pathlib
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from sourdough.company.governance.audit import AuditEventInput, AuditService
from sourdough.foundation.contracts.proxy import PauseState
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.json_codec import dump_json, parse_json_value

_VALID_PREFIXES = ("agent:", "connector:")


def validate_pause_scope(scope: str) -> str:
    """Validate kill-switch scope: 'company:all', 'agent:<id>', or 'connector:<name>'."""
    if scope == "company:all":
        return scope
    for prefix in _VALID_PREFIXES:
        if scope.startswith(prefix) and len(scope) > len(prefix):
            return scope
    raise ValidationFailedError(
        f"Invalid pause scope '{scope}'.",
        hint="Use 'company:all', 'agent:<id>', or 'connector:<name>'.",
    )


@dataclass(frozen=True, slots=True)
class PauseHooks:
    """Optional instant revocation & audit hooks injected at the Composition Root."""

    revoke_all_tokens: Callable[[], int] | None = None
    revoke_agent_tokens: Callable[[str], int] | None = None
    audit: AuditService | None = None
    clock: Clock | None = None


class OperationalPauseService:
    """External Kill Switch implementing PauseGuard with atomic persistence & 0ms token revoke."""

    def __init__(
        self,
        *,
        state_path: pathlib.Path | None = None,
        hooks: PauseHooks | None = None,
    ) -> None:
        h = hooks or PauseHooks()
        self._state_path = state_path
        self._revoke_all = h.revoke_all_tokens
        self._revoke_agent = h.revoke_agent_tokens
        self._audit = h.audit
        self._clock: Clock = h.clock or SystemClock()
        self._lock = threading.Lock()
        self._active: dict[str, PauseState] = {}
        self._load()

    def _load(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        raw = parse_json_value(self._state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        for scope, item in raw.items():
            if isinstance(item, dict):
                raw_auto = item.get("auto_resume_at_ns")
                auto_ns = (
                    int(raw_auto)
                    if isinstance(raw_auto, int) and not isinstance(raw_auto, bool)
                    else None
                )
                raw_engaged = item.get("engaged_at_ns", 0)
                engaged_ns = (
                    int(raw_engaged)
                    if isinstance(raw_engaged, (int, str)) and not isinstance(raw_engaged, bool)
                    else 0
                )
                self._active[str(scope)] = PauseState(
                    scope=str(item.get("scope", scope)),
                    reason=str(item.get("reason", "")),
                    engaged_by=str(item.get("engaged_by", "board:owner")),
                    engaged_at_ns=engaged_ns,
                    auto_resume_at_ns=auto_ns,
                )

    def _persist_locked(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self._state_path.with_suffix(".json.tmp")
        payload = {
            scope: {
                "scope": st.scope,
                "reason": st.reason,
                "engaged_by": st.engaged_by,
                "engaged_at_ns": st.engaged_at_ns,
                "auto_resume_at_ns": st.auto_resume_at_ns,
            }
            for scope, st in sorted(self._active.items())
        }
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(dump_json(payload, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(self._state_path)

    def engage(
        self,
        scope: str,
        *,
        reason: str,
        actor_id: str,
        auto_resume_at_ns: int | None = None,
    ) -> tuple[PauseState, int]:
        """Engage pause on scope, persist atomically, revoke affected ShiftTokens, and audit."""
        clean_scope = validate_pause_scope(scope)
        now_ns = self._clock.now_ns()
        state = PauseState(
            scope=clean_scope,
            reason=reason.strip() or "Operator operational pause",
            engaged_by=actor_id,
            engaged_at_ns=now_ns,
            auto_resume_at_ns=auto_resume_at_ns,
        )
        with self._lock:
            self._active[clean_scope] = state
            self._persist_locked()

        revoked = 0
        if clean_scope == "company:all" and self._revoke_all is not None:
            revoked = self._revoke_all()
        elif clean_scope.startswith("agent:") and self._revoke_agent is not None:
            revoked = self._revoke_agent(clean_scope.removeprefix("agent:"))

        if self._audit is not None:
            self._audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action="company.pause",
                    resource=clean_scope,
                    outcome="allowed",
                    reason_code="pause_engaged",
                    metadata={
                        "reason": state.reason,
                        "revoked_tokens": revoked,
                        "auto_resume_at_ns": auto_resume_at_ns,
                    },
                )
            )
        return state, revoked

    def resume(self, scope: str, *, reason: str = "", actor_id: str) -> bool:
        """Clear pause on scope, persist atomically, and write append-only audit entry."""
        clean_scope = validate_pause_scope(scope)
        with self._lock:
            removed = self._active.pop(clean_scope, None) is not None
            self._persist_locked()
        if self._audit is not None:
            self._audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action="company.resume",
                    resource=clean_scope,
                    outcome="allowed",
                    reason_code="pause_resumed" if removed else "pause_already_clear",
                    metadata={"reason": reason},
                )
            )
        return removed

    def resume_expired(self) -> list[str]:
        """Auto-clear pauses whose auto_resume_at_ns <= now_ns at UTC window reset."""
        now_ns = self._clock.now_ns()
        expired: list[str] = []
        with self._lock:
            for scope, st in list(self._active.items()):
                if st.auto_resume_at_ns is not None and st.auto_resume_at_ns <= now_ns:
                    self._active.pop(scope, None)
                    expired.append(scope)
            if expired:
                self._persist_locked()
        if self._audit is not None:
            for scope in expired:
                self._audit.record(
                    AuditEventInput(
                        actor_id="system",
                        action="company.resume",
                        resource=scope,
                        outcome="allowed",
                        reason_code="budget_window_auto_resume",
                        metadata={"reason": "Daily budget window reset at UTC midnight."},
                    )
                )
        return expired

    def _active_if_unexpired(self, scope: str, now_ns: int) -> PauseState | None:
        st = self._active.get(scope)
        if st is None:
            return None
        if st.auto_resume_at_ns is not None and st.auto_resume_at_ns <= now_ns:
            return None
        return st

    def is_paused(
        self,
        *,
        agent_id: str | None = None,
        connector_name: str | None = None,
    ) -> PauseState | None:
        """PauseGuard check: company:all -> agent:<id> -> connector:<name>."""
        now_ns = self._clock.now_ns()
        with self._lock:
            if (st := self._active_if_unexpired("company:all", now_ns)) is not None:
                return st
            if (
                agent_id is not None
                and (st := self._active_if_unexpired(f"agent:{agent_id}", now_ns)) is not None
            ):
                return st
            if (
                connector_name is not None
                and (st := self._active_if_unexpired(f"connector:{connector_name}", now_ns))
                is not None
            ):
                return st
            return None

    def list_active(self) -> Mapping[str, PauseState]:
        now_ns = self._clock.now_ns()
        with self._lock:
            return {
                scope: st
                for scope, st in self._active.items()
                if st.auto_resume_at_ns is None or st.auto_resume_at_ns > now_ns
            }
