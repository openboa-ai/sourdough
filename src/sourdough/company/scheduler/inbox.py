"""InboxCoordinator managing single-active-shift leases, fencing checks & expiry reclaim."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import InboxItemRecord, ShiftRecord, ShiftStatus
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import VersionConflictError


@dataclass(frozen=True, slots=True)
class ClaimedShiftBatch:
    """Result of atomically claiming up to max_batch_size queued inbox items for one Shift."""

    shift_id: str
    agent_id: str
    fencing_token: int
    items: tuple[InboxItemRecord, ...]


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
        """Fail closed (409 VersionConflictError) if a stale pre-reclaim worker attempts writes."""
        with self._state.begin_read() as ro:
            agent = ro.agents.get(agent_id)
        if agent is None or agent.fencing_token != fencing_token:
            raise VersionConflictError(
                f"Stale fencing_token={fencing_token} for agent '{agent_id}'.",
                hint="Shift lease was superseded; aborting stale write.",
            )

    def settle(
        self,
        *,
        agent_id: str,
        shift_id: str,
        fencing_token: int,
        shift_status: ShiftStatus,
        final_inbox_state: Literal["done", "queued", "dead_letter"],
        error_code: str | None = None,
    ) -> int:
        """Settle a shift strictly if its fencing_token still matches the live agent row."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            agent = uow.agents.get(agent_id)
            if agent is None or agent.fencing_token != fencing_token:
                raise VersionConflictError(
                    f"Stale fencing_token={fencing_token} cannot settle shift '{shift_id}'."
                )
            uow.scheduler.finish_shift(
                shift_id,
                status=shift_status,
                finished_at_ns=now_ns,
                error_code=error_code,
            )
            settled = uow.scheduler.settle_inbox_shift(
                shift_id,
                final_state=final_inbox_state,
                updated_at_ns=now_ns,
                next_attempt_at_ns=now_ns,
                last_error=error_code,
            )
            uow.commit()
            return settled

    def reclaim_expired(self) -> Sequence[str]:
        """Reclaim expired running shift leases and bump each affected agent's fencing_token."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            reclaimed = uow.scheduler.reclaim_expired_shifts(now_ns=now_ns)
            uow.commit()
            return reclaimed
