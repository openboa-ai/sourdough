"""L4 `CompanyLifecycleSink` implementation delegating strictly to owning company modules."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sourdough.company.findings import record_finding
from sourdough.company.tasks import cancel_p3_task_in_tx, mark_task_waiting_human_in_tx
from sourdough.company.triggers import record_trigger_failure_and_maybe_trip

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.foundation.clock import Clock
    from sourdough.platform.db.runtime import SqlWriteHandle


class SqlCompanyLifecycleSink:
    """Concrete L4 sink injected into L3 `SessionRunner` so runtime never writes company tables."""

    def mark_task_waiting_human(
        self,
        tx: SqlWriteHandle,
        *,
        task_id: str,
        clock: Clock,
    ) -> None:
        """Park `task_id` in `waiting_human` via `company.tasks`."""
        mark_task_waiting_human_in_tx(tx, task_id=task_id, clock=clock)

    def cancel_p3_task(
        self,
        tx: SqlWriteHandle,
        *,
        task_id: str,
        clock: Clock,
    ) -> None:
        """Auto-cancel a failed P3 task via `company.tasks`."""
        cancel_p3_task_in_tx(tx, task_id=task_id, clock=clock)

    def record_trigger_failure_and_maybe_trip(
        self,
        tx: SqlWriteHandle,
        *,
        trigger_id: str,
        clock: Clock,
    ) -> None:
        """Increment trigger failure count and trip circuit breaker via `company.triggers`."""
        record_trigger_failure_and_maybe_trip(tx, trigger_id=trigger_id, clock=clock)

    def record_open_anomaly_finding(
        self,
        tx: SqlWriteHandle,
        *,
        dedupe_key: str,
        title: str,
        summary: str,
        evidence_refs: Sequence[str],
        clock: Clock,
    ) -> None:
        """Persist a deduplicated open anomaly finding via `company.findings`."""
        record_finding(
            tx,
            kind="anomaly",
            dedupe_key=dedupe_key,
            title=title,
            summary=summary,
            evidence_refs=evidence_refs,
            clock=clock,
        )
