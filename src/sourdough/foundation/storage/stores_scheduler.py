"""Bounded-context SQLAlchemy Core SchedulerStore (subscriptions, timers, inbox, shifts)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from sourdough.foundation.contracts.state import InboxSettlementUpdate
from sourdough.foundation.contracts.state_models import (
    EventSubscriptionRecord,
    InboxItemRecord,
    InboxState,
    ShiftRecord,
    ShiftStatus,
    TimerRecord,
    TimerStatus,
)
from sourdough.foundation.errors import NotFoundError
from sourdough.foundation.storage.dialect import MAX_STORAGE_ROWS, insert_or_ignore
from sourdough.foundation.storage.schema import (
    agents_table,
    event_subscriptions_table,
    inbox_table,
    shifts_table,
    timers_table,
)
from sourdough.foundation.storage.stores_scheduler_rows import (
    mark_inbox_cancelled,
    query_inbox_items,
    query_shifts,
    reclaim_expired_shift_leases,
    reset_inbox_for_retry,
    row_to_inbox,
    row_to_shift,
    row_to_sub,
    row_to_timer,
    select_partitioned_batch,
    settle_shift_inbox_rows,
)


class SqlSchedulerStore:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def upsert_subscription(self, sub: EventSubscriptionRecord) -> None:
        existing = self._conn.execute(
            sa.select(event_subscriptions_table.c.subscription_id).where(
                event_subscriptions_table.c.agent_id == sub.agent_id,
                event_subscriptions_table.c.label == sub.label,
            )
        ).scalar_one_or_none()
        enabled_val: int | bool = (
            (1 if sub.enabled else 0) if self._conn.dialect.name == "sqlite" else bool(sub.enabled)
        )
        if existing is None:
            self._conn.execute(
                sa.insert(event_subscriptions_table).values(
                    subscription_id=sub.subscription_id,
                    agent_id=sub.agent_id,
                    label=sub.label,
                    topic_pattern=sub.topic_pattern,
                    resource_filter=sub.resource_filter,
                    enabled=enabled_val,
                    assigned_by=sub.assigned_by,
                    created_at_ns=sub.created_at_ns,
                    updated_at_ns=sub.updated_at_ns,
                )
            )
            return
        self._conn.execute(
            sa.update(event_subscriptions_table)
            .where(event_subscriptions_table.c.subscription_id == existing)
            .values(
                topic_pattern=sub.topic_pattern,
                resource_filter=sub.resource_filter,
                enabled=enabled_val,
                assigned_by=sub.assigned_by,
                updated_at_ns=sub.updated_at_ns,
            )
        )

    def delete_subscription(self, agent_id: str, label: str) -> bool:
        res = self._conn.execute(
            sa.delete(event_subscriptions_table).where(
                event_subscriptions_table.c.agent_id == agent_id,
                event_subscriptions_table.c.label == label,
            )
        )
        return res.rowcount > 0

    def list_subscriptions(
        self, *, agent_id: str | None = None, enabled_only: bool = True
    ) -> Sequence[EventSubscriptionRecord]:
        stmt = sa.select(event_subscriptions_table).order_by(
            event_subscriptions_table.c.agent_id.asc(),
            event_subscriptions_table.c.label.asc(),
        )
        if agent_id is not None:
            stmt = stmt.where(event_subscriptions_table.c.agent_id == agent_id)
        if enabled_only:
            true_val: int | bool = 1 if self._conn.dialect.name == "sqlite" else True
            stmt = stmt.where(event_subscriptions_table.c.enabled == true_val)
        stmt = stmt.limit(MAX_STORAGE_ROWS)
        return [row_to_sub(r) for r in self._conn.execute(stmt).mappings()]

    def upsert_timer(self, timer: TimerRecord) -> None:
        existing = self._conn.execute(
            sa.select(timers_table.c.timer_id).where(timers_table.c.timer_id == timer.timer_id)
        ).scalar_one_or_none()
        if existing is None:
            self._conn.execute(
                sa.insert(timers_table).values(
                    timer_id=timer.timer_id,
                    agent_id=timer.agent_id,
                    kind=timer.kind,
                    label=timer.label,
                    due_at_ns=timer.due_at_ns,
                    cron_expr=timer.cron_expr,
                    interval_ns=timer.interval_ns,
                    timezone=timer.timezone,
                    payload_json=timer.payload_json,
                    status=timer.status,
                    fire_count=timer.fire_count,
                    created_by=timer.created_by,
                    created_at_ns=timer.created_at_ns,
                    updated_at_ns=timer.updated_at_ns,
                )
            )
            return
        self._conn.execute(
            sa.update(timers_table)
            .where(timers_table.c.timer_id == timer.timer_id)
            .values(
                label=timer.label,
                due_at_ns=timer.due_at_ns,
                cron_expr=timer.cron_expr,
                interval_ns=timer.interval_ns,
                timezone=timer.timezone,
                payload_json=timer.payload_json,
                status=timer.status,
                updated_at_ns=timer.updated_at_ns,
            )
        )

    def get_timer(self, timer_id: str) -> TimerRecord | None:
        row = (
            self._conn.execute(sa.select(timers_table).where(timers_table.c.timer_id == timer_id))
            .mappings()
            .first()
        )
        return row_to_timer(row) if row is not None else None

    def list_timers(
        self,
        *,
        agent_id: str | None = None,
        status: TimerStatus | None = None,
        limit: int = 500,
    ) -> Sequence[TimerRecord]:
        stmt = sa.select(timers_table).order_by(timers_table.c.due_at_ns.asc())
        if agent_id is not None:
            stmt = stmt.where(timers_table.c.agent_id == agent_id)
        if status is not None:
            stmt = stmt.where(timers_table.c.status == status)
        stmt = stmt.limit(max(1, min(limit, 5000)))
        return [row_to_timer(r) for r in self._conn.execute(stmt).mappings()]

    def list_due_timers(
        self,
        *,
        now_ns: int,
        limit: int = 50,
        exclude_agent_ids: Sequence[str] = (),
    ) -> Sequence[TimerRecord]:
        stmt = (
            sa.select(timers_table)
            .join(agents_table, timers_table.c.agent_id == agents_table.c.agent_id)
            .where(
                timers_table.c.status == "active",
                timers_table.c.due_at_ns <= now_ns,
                agents_table.c.status == "active",
            )
            .order_by(timers_table.c.due_at_ns.asc())
            .limit(max(1, min(limit, 5000)))
        )
        if exclude_agent_ids:
            stmt = stmt.where(timers_table.c.agent_id.notin_(list(exclude_agent_ids)))
        return [row_to_timer(r) for r in self._conn.execute(stmt).mappings()]

    def update_timer_schedule(
        self,
        timer_id: str,
        *,
        due_at_ns: int,
        status: TimerStatus,
        fire_count: int,
        updated_at_ns: int,
    ) -> None:
        self._conn.execute(
            sa.update(timers_table)
            .where(timers_table.c.timer_id == timer_id)
            .values(
                due_at_ns=due_at_ns,
                status=status,
                fire_count=fire_count,
                updated_at_ns=updated_at_ns,
            )
        )

    def enqueue_inbox_idempotent(self, item: InboxItemRecord) -> bool:
        return insert_or_ignore(
            self._conn,
            inbox_table,
            {
                "item_id": item.item_id,
                "agent_id": item.agent_id,
                "event_id": item.event_id,
                "topic": item.topic,
                "event_payload_json": item.event_payload_json,
                "priority": item.priority,
                "state": item.state,
                "attempt_count": item.attempt_count,
                "next_attempt_at_ns": item.next_attempt_at_ns,
                "shift_id": item.shift_id,
                "fencing_token": item.fencing_token,
                "lease_expires_at_ns": item.lease_expires_at_ns,
                "last_error": item.last_error,
                "created_at_ns": item.created_at_ns,
                "updated_at_ns": item.updated_at_ns,
            },
        )

    def claim_next_batch(
        self,
        agent_id: str,
        *,
        shift_id: str,
        now_ns: int,
        lease_expires_at_ns: int,
        max_batch_size: int,
    ) -> tuple[int, Sequence[InboxItemRecord]]:
        active = self._conn.execute(
            sa.select(inbox_table.c.item_id).where(
                inbox_table.c.agent_id == agent_id,
                inbox_table.c.state == "running",
            )
        ).first()
        if active is not None:
            return 0, ()

        candidate_limit = max(max(1, max_batch_size) * 4, 64)
        due_stmt = (
            sa.select(inbox_table)
            .where(
                inbox_table.c.agent_id == agent_id,
                inbox_table.c.state == "queued",
                inbox_table.c.next_attempt_at_ns <= now_ns,
            )
            .order_by(inbox_table.c.priority.asc(), inbox_table.c.created_at_ns.asc())
            .limit(candidate_limit)
        )
        rows = select_partitioned_batch(
            list(self._conn.execute(due_stmt).mappings()), max_batch_size
        )
        if not rows:
            return 0, ()

        res = self._conn.execute(
            sa.update(agents_table)
            .where(agents_table.c.agent_id == agent_id, agents_table.c.status == "active")
            .values(fencing_token=agents_table.c.fencing_token + 1)
        )
        if res.rowcount == 0:
            raise NotFoundError(f"Active agent '{agent_id}' not found for inbox claim.")
        fencing_token = int(
            self._conn.execute(
                sa.select(agents_table.c.fencing_token).where(agents_table.c.agent_id == agent_id)
            ).scalar_one()
        )

        claimed_ids = [r["item_id"] for r in rows]
        actually_claimed: list[str] = []
        for item_id in claimed_ids:
            state = "running" if not actually_claimed else "batched"
            upd = self._conn.execute(
                sa.update(inbox_table)
                .where(inbox_table.c.item_id == item_id, inbox_table.c.state == "queued")
                .values(
                    state=state,
                    shift_id=shift_id,
                    fencing_token=fencing_token,
                    lease_expires_at_ns=lease_expires_at_ns,
                    attempt_count=inbox_table.c.attempt_count + 1,
                    updated_at_ns=now_ns,
                )
            )
            if upd.rowcount > 0:
                actually_claimed.append(item_id)
        if not actually_claimed:
            return 0, ()
        updated_rows = (
            self._conn.execute(
                sa.select(inbox_table)
                .where(
                    inbox_table.c.item_id.in_(actually_claimed),
                    inbox_table.c.shift_id == shift_id,
                )
                .order_by(inbox_table.c.priority.asc(), inbox_table.c.created_at_ns.asc())
                .limit(len(actually_claimed))
            )
            .mappings()
            .all()
        )
        return fencing_token, [row_to_inbox(r) for r in updated_rows]

    def settle_inbox_shift_fenced(self, update: InboxSettlementUpdate) -> int:
        return settle_shift_inbox_rows(self._conn, update)

    def insert_shift(self, shift: ShiftRecord) -> None:
        no_op_val: int | bool = (
            (1 if shift.no_op else 0) if self._conn.dialect.name == "sqlite" else bool(shift.no_op)
        )
        self._conn.execute(
            sa.insert(shifts_table).values(
                shift_id=shift.shift_id,
                agent_id=shift.agent_id,
                fencing_token=shift.fencing_token,
                execution_profile_snapshot_json=shift.execution_profile_snapshot_json,
                sandbox_id=shift.sandbox_id,
                repo_before_sha=shift.repo_before_sha,
                repo_after_sha=shift.repo_after_sha,
                status=shift.status,
                error_code=shift.error_code,
                no_op=no_op_val,
                work_id=shift.work_id,
                session_scope=shift.session_scope,
                started_at_ns=shift.started_at_ns,
                finished_at_ns=shift.finished_at_ns,
            )
        )

    def list_due_agent_ids(
        self, *, now_ns: int, limit: int = 32, coalesce_ns: int = 0
    ) -> Sequence[str]:
        running_subq = sa.select(inbox_table.c.agent_id).where(inbox_table.c.state == "running")
        conditions = [
            agents_table.c.status == "active",
            inbox_table.c.state == "queued",
            inbox_table.c.next_attempt_at_ns <= now_ns,
            inbox_table.c.agent_id.not_in(running_subq),
        ]
        if coalesce_ns > 0:
            cutoff = now_ns - coalesce_ns
            conditions.append(
                sa.or_(
                    inbox_table.c.priority == 0,
                    inbox_table.c.attempt_count > 0,
                    inbox_table.c.created_at_ns <= cutoff,
                )
            )
        stmt = (
            sa.select(inbox_table.c.agent_id)
            .join(agents_table, agents_table.c.agent_id == inbox_table.c.agent_id)
            .where(*conditions)
            .group_by(inbox_table.c.agent_id)
            .order_by(
                sa.func.min(inbox_table.c.priority).asc(),
                sa.func.min(inbox_table.c.created_at_ns).asc(),
            )
            .limit(limit)
        )
        return [str(r[0]) for r in self._conn.execute(stmt).all()]

    def set_shift_metadata(
        self,
        shift_id: str,
        *,
        sandbox_id: str | None = None,
        repo_before_sha: str | None = None,
        no_op: bool | None = None,
    ) -> None:
        values: dict[str, object] = {}
        if sandbox_id is not None:
            values["sandbox_id"] = sandbox_id
        if repo_before_sha is not None:
            values["repo_before_sha"] = repo_before_sha
        if no_op is not None:
            values["no_op"] = (
                (1 if no_op else 0) if self._conn.dialect.name == "sqlite" else bool(no_op)
            )
        if values:
            self._conn.execute(
                sa.update(shifts_table).where(shifts_table.c.shift_id == shift_id).values(**values)
            )

    def finish_shift(
        self,
        shift_id: str,
        *,
        status: ShiftStatus,
        finished_at_ns: int,
        repo_after_sha: str | None = None,
        error_code: str | None = None,
        fencing_token: int | None = None,
    ) -> bool:
        conditions = [shifts_table.c.shift_id == shift_id]
        if fencing_token is not None:
            conditions.extend(
                [
                    shifts_table.c.status == "running",
                    shifts_table.c.fencing_token == fencing_token,
                ]
            )
        res = self._conn.execute(
            sa.update(shifts_table)
            .where(*conditions)
            .values(
                status=status,
                finished_at_ns=finished_at_ns,
                repo_after_sha=repo_after_sha,
                error_code=error_code,
            )
        )
        return int(res.rowcount) > 0

    def get_shift(self, shift_id: str) -> ShiftRecord | None:
        stmt = sa.select(shifts_table).where(shifts_table.c.shift_id == shift_id)
        row = self._conn.execute(stmt).mappings().first()
        return row_to_shift(row) if row is not None else None

    def list_shifts(
        self,
        *,
        agent_id: str | None = None,
        status: ShiftStatus | None = None,
        work_id: str | None = None,
        since_ns: int | None = None,
        until_ns: int | None = None,
        limit: int = 30,
        offset: int = 0,
    ) -> Sequence[ShiftRecord]:
        return query_shifts(
            self._conn,
            agent_id=agent_id,
            status=status,
            work_id=work_id,
            since_ns=since_ns,
            until_ns=until_ns,
            limit=limit,
            offset=offset,
        )

    def get_running_shift(self, agent_id: str) -> ShiftRecord | None:
        stmt = (
            sa.select(shifts_table)
            .where(shifts_table.c.agent_id == agent_id, shifts_table.c.status == "running")
            .order_by(shifts_table.c.started_at_ns.desc())
            .limit(1)
        )
        row = self._conn.execute(stmt).mappings().first()
        return row_to_shift(row) if row is not None else None

    def list_inbox_items(
        self,
        *,
        agent_id: str | None = None,
        state: InboxState | None = None,
        limit: int = 100,
    ) -> Sequence[InboxItemRecord]:
        return query_inbox_items(self._conn, agent_id=agent_id, state=state, limit=limit)

    def retry_inbox_item(self, item_id: str, *, now_ns: int) -> InboxItemRecord | None:
        return reset_inbox_for_retry(self._conn, item_id, now_ns=now_ns)

    def cancel_inbox_item(self, item_id: str, *, now_ns: int) -> InboxItemRecord | None:
        return mark_inbox_cancelled(self._conn, item_id, now_ns=now_ns)

    def reclaim_expired_shifts(
        self,
        *,
        now_ns: int,
        reclaim_all_running: bool = False,
        max_attempts: int = 5,
        limit: int = 64,
    ) -> Sequence[str]:
        return reclaim_expired_shift_leases(
            self._conn,
            now_ns=now_ns,
            reclaim_all_running=reclaim_all_running,
            max_attempts=max_attempts,
            limit=limit,
        )
