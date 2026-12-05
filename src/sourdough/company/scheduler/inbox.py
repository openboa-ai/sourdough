"""InboxCoordinator managing single-active-shift leases, fencing checks & expiry reclaim."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sourdough.foundation.contracts.state import InboxSettlementUpdate, StateStore
from sourdough.foundation.contracts.state_models import InboxItemRecord, ShiftRecord, ShiftStatus
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import ShiftFencedError


@dataclass(frozen=True, slots=True)
class ClaimedShiftBatch:
    """Result of atomically claiming up to max_batch_size queued inbox items for one Shift."""

    shift_id: str
    agent_id: str
    fencing_token: int
    items: tuple[InboxItemRecord, ...]


@dataclass(frozen=True, slots=True)
class ShiftSettlementRequest:
    """Fenced terminal settlement parameters for one shift."""

    agent_id: str
    shift_id: str
    fencing_token: int
    shift_status: ShiftStatus
    final_inbox_state: Literal["done", "queued", "dead_letter"]
    finished_at_ns: int
    next_attempt_at_ns: int | None = None
    sandbox_id: str | None = None
    repo_before_sha: str | None = None
    repo_after_sha: str | None = None
    error_code: str | None = None
    max_attempts: int | None = None


class InboxCoordinator:
    """Coordinates linearizable inbox claiming, monotonic fencing & crash lease reclamation."""

    def __init__(self, state: StateStore, *, clock: Clock | None = None) -> None:
        self._state = state
        self._clock: Clock = clock or SystemClock()

    def claim(
        self,
        agent_id: str,
        *,
        shift_id: str,
        lease_duration_ns: int,
        max_batch_size: int = 16,
        execution_profile_snapshot_json: str = "{}",
    ) -> ClaimedShiftBatch | None:
        """Atomically claim queued inbox items under one running lease and monotonic fencing."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            fencing, batch = uow.scheduler.claim_next_batch(
                agent_id,
                shift_id=shift_id,
                now_ns=now_ns,
                lease_expires_at_ns=now_ns + lease_duration_ns,
                max_batch_size=max_batch_size,
            )
            if not batch:
                return None
            uow.scheduler.insert_shift(
                ShiftRecord(
                    shift_id=shift_id,
                    agent_id=agent_id,
                    fencing_token=fencing,
                    execution_profile_snapshot_json=execution_profile_snapshot_json,
                    status="running",
                    started_at_ns=now_ns,
                )
            )
            uow.commit()
            return ClaimedShiftBatch(
                shift_id=shift_id,
                agent_id=agent_id,
                fencing_token=fencing,
                items=tuple(batch),
            )

    def assert_current_fencing(self, agent_id: str, fencing_token: int) -> None:
        """Fail closed (409 ShiftFencedError) if a stale pre-reclaim worker attempts writes."""
        with self._state.begin_read() as ro:
            agent = ro.agents.get(agent_id)
        if agent is None or agent.fencing_token != fencing_token:
            raise ShiftFencedError(
                f"Stale fencing_token={fencing_token} for agent '{agent_id}'.",
                hint="Shift lease was superseded; aborting stale operation.",
            )

    def try_settle(self, req: ShiftSettlementRequest) -> tuple[bool, int]:
        """Atomically settle one shift strictly if its fencing_token still matches live state."""
        with self._state.begin_write() as uow:
            agent = uow.agents.get(req.agent_id)
            if agent is None or agent.fencing_token != req.fencing_token:
                return False, 0
            finished = uow.scheduler.finish_shift(
                req.shift_id,
                status=req.shift_status,
                finished_at_ns=req.finished_at_ns,
                repo_after_sha=req.repo_after_sha,
                error_code=req.error_code,
                fencing_token=req.fencing_token,
            )
            if not finished:
                return False, 0
            uow.scheduler.set_shift_metadata(
                req.shift_id,
                sandbox_id=req.sandbox_id,
                repo_before_sha=req.repo_before_sha,
            )
            settled = uow.scheduler.settle_inbox_shift_fenced(
                InboxSettlementUpdate(
                    shift_id=req.shift_id,
                    final_state=req.final_inbox_state,
                    updated_at_ns=req.finished_at_ns,
                    next_attempt_at_ns=req.next_attempt_at_ns,
                    last_error=req.error_code,
                    fencing_token=req.fencing_token,
                    max_attempts=req.max_attempts,
                )
            )
            uow.commit()
            return True, settled

    def settle(
        self,
        *,
        agent_id: str,
        shift_id: str,
        fencing_token: int,
        shift_status: ShiftStatus,
        final_inbox_state: Literal["done", "queued", "dead_letter"],
    ) -> int:
        """Settle a shift strictly if its fencing_token still matches; raise ShiftFencedError."""
        now_ns = self._clock.now_ns()
        ok, settled = self.try_settle(
            ShiftSettlementRequest(
                agent_id=agent_id,
                shift_id=shift_id,
                fencing_token=fencing_token,
                shift_status=shift_status,
                final_inbox_state=final_inbox_state,
                finished_at_ns=now_ns,
                next_attempt_at_ns=now_ns,
            )
        )
        if not ok:
            raise ShiftFencedError(
                f"Stale fencing_token={fencing_token} cannot settle shift '{shift_id}'.",
                hint="Shift lease was superseded; stale settlement rejected.",
            )
        return settled

    def reclaim_expired(
        self,
        *,
        reclaim_all_running: bool = False,
        max_attempts: int = 5,
        limit: int = 64,
    ) -> list[tuple[str, str]]:
        """Reclaim expired (or all startup) running shift leases; return (shift_id, agent_id)."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            shift_ids = list(
                uow.scheduler.reclaim_expired_shifts(
                    now_ns=now_ns,
                    reclaim_all_running=reclaim_all_running,
                    max_attempts=max_attempts,
                    limit=limit,
                )
            )
            pairs: list[tuple[str, str]] = []
            for sid in shift_ids:
                shift = uow.scheduler.get_shift(sid)
                pairs.append((sid, shift.agent_id if shift is not None else ""))
            uow.commit()
            return pairs
