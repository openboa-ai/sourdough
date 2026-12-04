"""Bounded-context SQLAlchemy Core CollabStore (channels, members, messages, work DAG)."""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from sourdough.foundation.contracts.state_models import (
    ChannelMemberRecord,
    ChannelRecord,
    MessageRecord,
    WorkDependencyRecord,
    WorkItemRecord,
    WorkStatus,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.foundation.storage.schema import (
    channel_members_table,
    channels_table,
    messages_table,
    work_dependencies_table,
    work_items_table,
)


def _row_to_channel(row: RowMapping) -> ChannelRecord:
    return ChannelRecord(
        channel_id=row["channel_id"],
        kind=row["kind"],
        name=row["name"],
        topic=row["topic"],
        created_by=row["created_by"],
        created_at_ns=int(row["created_at_ns"]),
        archived_at_ns=int(row["archived_at_ns"]) if row["archived_at_ns"] is not None else None,
    )


def _row_to_member(row: RowMapping) -> ChannelMemberRecord:
    return ChannelMemberRecord(
        channel_id=row["channel_id"],
        member_id=row["member_id"],
        last_read_message_id=(
            int(row["last_read_message_id"]) if row["last_read_message_id"] is not None else None
        ),
        joined_at_ns=int(row["joined_at_ns"]),
        updated_at_ns=int(row["updated_at_ns"]),
    )


def _row_to_message(row: RowMapping) -> MessageRecord:
    return MessageRecord(
        message_id=int(row["message_id"]),
        channel_id=row["channel_id"],
        sender_id=row["sender_id"],
        thread_root_id=int(row["thread_root_id"]) if row["thread_root_id"] is not None else None,
        idempotency_key=row["idempotency_key"],
        body=row["body"],
        mentions_json=row["mentions_json"],
        links_json=row["links_json"],
        created_at_ns=int(row["created_at_ns"]),
        edited_at_ns=int(row["edited_at_ns"]) if row["edited_at_ns"] is not None else None,
    )


def _row_to_work(row: RowMapping) -> WorkItemRecord:
    return WorkItemRecord(
        work_id=row["work_id"],
        parent_id=row["parent_id"],
        idempotency_key=row["idempotency_key"],
        title=row["title"],
        description=row["description"],
        priority=int(row["priority"]),
        status=row["status"],
        assignee_id=row["assignee_id"],
        reviewer_id=row["reviewer_id"],
        created_by=row["created_by"],
        links_json=row["links_json"],
        thread_root_id=int(row["thread_root_id"]) if row["thread_root_id"] is not None else None,
        version=int(row["version"]),
        due_at_ns=int(row["due_at_ns"]) if row["due_at_ns"] is not None else None,
        created_at_ns=int(row["created_at_ns"]),
        updated_at_ns=int(row["updated_at_ns"]),
    )


class SqlCollabStore:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def create_channel(self, channel: ChannelRecord) -> None:
        self._conn.execute(
            sa.insert(channels_table).values(
                channel_id=channel.channel_id,
                kind=channel.kind,
                name=channel.name,
                topic=channel.topic,
                created_by=channel.created_by,
                created_at_ns=channel.created_at_ns,
                archived_at_ns=channel.archived_at_ns,
            )
        )

    def get_channel(self, channel_id: str) -> ChannelRecord | None:
        row = (
            self._conn.execute(
                sa.select(channels_table).where(channels_table.c.channel_id == channel_id)
            )
            .mappings()
            .first()
        )
        return _row_to_channel(row) if row is not None else None

    def get_channel_by_name(self, name: str) -> ChannelRecord | None:
        row = (
            self._conn.execute(sa.select(channels_table).where(channels_table.c.name == name))
            .mappings()
            .first()
        )
        return _row_to_channel(row) if row is not None else None

    def list_channels(self, *, member_id: str | None = None) -> Sequence[ChannelRecord]:
        if member_id is None:
            stmt = sa.select(channels_table).order_by(channels_table.c.name.asc())
        else:
            stmt = (
                sa.select(channels_table)
                .join(
                    channel_members_table,
                    channels_table.c.channel_id == channel_members_table.c.channel_id,
                )
                .where(channel_members_table.c.member_id == member_id)
                .order_by(channels_table.c.name.asc())
            )
        return [_row_to_channel(r) for r in self._conn.execute(stmt).mappings()]

    def add_member(self, member: ChannelMemberRecord) -> None:
        exists = self._conn.execute(
            sa.select(channel_members_table.c.member_id).where(
                channel_members_table.c.channel_id == member.channel_id,
                channel_members_table.c.member_id == member.member_id,
            )
        ).scalar_one_or_none()
        if exists is not None:
            return
        self._conn.execute(
            sa.insert(channel_members_table).values(
                channel_id=member.channel_id,
                member_id=member.member_id,
                last_read_message_id=member.last_read_message_id,
                joined_at_ns=member.joined_at_ns,
                updated_at_ns=member.updated_at_ns,
            )
        )

    def list_members(self, channel_id: str) -> Sequence[ChannelMemberRecord]:
        stmt = sa.select(channel_members_table).where(
            channel_members_table.c.channel_id == channel_id
        )
        return [_row_to_member(r) for r in self._conn.execute(stmt).mappings()]

    def advance_read_cursor(
        self, channel_id: str, member_id: str, *, last_read_message_id: int, updated_at_ns: int
    ) -> None:
        self._conn.execute(
            sa.update(channel_members_table)
            .where(
                channel_members_table.c.channel_id == channel_id,
                channel_members_table.c.member_id == member_id,
                sa.or_(
                    channel_members_table.c.last_read_message_id.is_(None),
                    channel_members_table.c.last_read_message_id < last_read_message_id,
                ),
            )
            .values(last_read_message_id=last_read_message_id, updated_at_ns=updated_at_ns)
        )

    def post_message(self, message: MessageRecord) -> MessageRecord:
        if message.idempotency_key is not None:
            existing = (
                self._conn.execute(
                    sa.select(messages_table).where(
                        messages_table.c.idempotency_key == message.idempotency_key
                    )
                )
                .mappings()
                .first()
            )
            if existing is not None:
                return _row_to_message(existing)

        if message.thread_root_id is not None:
            root = (
                self._conn.execute(
                    sa.select(messages_table.c.thread_root_id).where(
                        messages_table.c.message_id == message.thread_root_id
                    )
                )
                .mappings()
                .first()
            )
            if root is None:
                raise NotFoundError(f"Thread root message {message.thread_root_id} not found.")
            if root["thread_root_id"] is not None:
                raise ValidationFailedError(
                    "Nested sub-threads are prohibited (REQ-COL-02); reply to the root message."
                )

        res = self._conn.execute(
            sa.insert(messages_table).values(
                channel_id=message.channel_id,
                sender_id=message.sender_id,
                thread_root_id=message.thread_root_id,
                idempotency_key=message.idempotency_key,
                body=message.body,
                mentions_json=message.mentions_json,
                links_json=message.links_json,
                created_at_ns=message.created_at_ns,
                edited_at_ns=message.edited_at_ns,
            )
        )
        pk = res.inserted_primary_key
        if not pk:
            raise PreconditionFailedError("Message insert did not return a primary key.")
        msg_id = int(pk[0])
        inserted = (
            self._conn.execute(
                sa.select(messages_table).where(messages_table.c.message_id == msg_id)
            )
            .mappings()
            .one()
        )
        return _row_to_message(inserted)

    def list_unread_messages(
        self, channel_id: str, member_id: str, *, limit: int = 20
    ) -> Sequence[MessageRecord]:
        cursor = self._conn.execute(
            sa.select(channel_members_table.c.last_read_message_id).where(
                channel_members_table.c.channel_id == channel_id,
                channel_members_table.c.member_id == member_id,
            )
        ).scalar_one_or_none()
        after_id = int(cursor) if cursor is not None else 0
        stmt = (
            sa.select(messages_table)
            .where(
                messages_table.c.channel_id == channel_id,
                messages_table.c.message_id > after_id,
            )
            .order_by(messages_table.c.message_id.asc())
            .limit(max(1, min(limit, 100)))
        )
        return [_row_to_message(r) for r in self._conn.execute(stmt).mappings()]

    def list_recent_messages(self, channel_id: str, *, limit: int = 50) -> Sequence[MessageRecord]:
        stmt = (
            sa.select(messages_table)
            .where(messages_table.c.channel_id == channel_id)
            .order_by(messages_table.c.message_id.desc())
            .limit(max(1, min(limit, 200)))
        )
        rows = list(self._conn.execute(stmt).mappings())
        rows.reverse()
        return [_row_to_message(r) for r in rows]

    def list_thread_messages(
        self, thread_root_id: int, *, limit: int = 50
    ) -> Sequence[MessageRecord]:
        stmt = (
            sa.select(messages_table)
            .where(
                sa.or_(
                    messages_table.c.message_id == thread_root_id,
                    messages_table.c.thread_root_id == thread_root_id,
                )
            )
            .order_by(messages_table.c.message_id.asc())
            .limit(max(1, min(limit, 100)))
        )
        return [_row_to_message(r) for r in self._conn.execute(stmt).mappings()]

    def create_work_item(self, item: WorkItemRecord) -> WorkItemRecord:
        if item.idempotency_key is not None:
            existing = (
                self._conn.execute(
                    sa.select(work_items_table).where(
                        work_items_table.c.idempotency_key == item.idempotency_key
                    )
                )
                .mappings()
                .first()
            )
            if existing is not None:
                return _row_to_work(existing)
        self._conn.execute(
            sa.insert(work_items_table).values(
                work_id=item.work_id,
                parent_id=item.parent_id,
                idempotency_key=item.idempotency_key,
                title=item.title,
                description=item.description,
                priority=item.priority,
                status=item.status,
                assignee_id=item.assignee_id,
                reviewer_id=item.reviewer_id,
                created_by=item.created_by,
                links_json=item.links_json,
                thread_root_id=item.thread_root_id,
                version=item.version,
                due_at_ns=item.due_at_ns,
                created_at_ns=item.created_at_ns,
                updated_at_ns=item.updated_at_ns,
            )
        )
        return item

    def get_work_item(self, work_id: str) -> WorkItemRecord | None:
        row = (
            self._conn.execute(
                sa.select(work_items_table).where(work_items_table.c.work_id == work_id)
            )
            .mappings()
            .first()
        )
        return _row_to_work(row) if row is not None else None

    def list_work_items(
        self, *, status: WorkStatus | None = None, assignee_id: str | None = None, limit: int = 20
    ) -> Sequence[WorkItemRecord]:
        stmt = sa.select(work_items_table).order_by(
            work_items_table.c.priority.asc(), work_items_table.c.created_at_ns.asc()
        )
        if status is not None:
            stmt = stmt.where(work_items_table.c.status == status)
        if assignee_id is not None:
            stmt = stmt.where(work_items_table.c.assignee_id == assignee_id)
        stmt = stmt.limit(max(1, min(limit, 5000)))
        return [_row_to_work(r) for r in self._conn.execute(stmt).mappings()]

    def list_children(self, parent_id: str) -> Sequence[WorkItemRecord]:
        stmt = (
            sa.select(work_items_table)
            .where(work_items_table.c.parent_id == parent_id)
            .order_by(work_items_table.c.created_at_ns.asc())
        )
        return [_row_to_work(r) for r in self._conn.execute(stmt).mappings()]

    def find_work_items_by_branch(self, branch: str) -> Sequence[WorkItemRecord]:
        clean = branch.strip().removeprefix("branch:")
        if not clean:
            return ()
        parts = clean.split("/", 2)
        short_alias = f"work/{parts[2]}" if len(parts) == 3 and parts[0] == "work" else None
        agent_seg = parts[1] if short_alias is not None else None
        link_filter = (
            sa.or_(
                work_items_table.c.links_json.contains(clean),
                work_items_table.c.links_json.contains(short_alias),
            )
            if short_alias is not None
            else work_items_table.c.links_json.contains(clean)
        )
        stmt = (
            sa.select(work_items_table)
            .where(work_items_table.c.status != "cancelled", link_filter)
            .order_by(work_items_table.c.created_at_ns.asc())
        )
        matched: list[WorkItemRecord] = []
        for row in self._conn.execute(stmt).mappings():
            rec = _row_to_work(row)
            try:
                links = json.loads(rec.links_json or "[]")
            except json.JSONDecodeError:
                continue
            if not isinstance(links, list):
                continue
            normalized = {
                str(entry).strip().removeprefix("branch:")
                for entry in links
                if isinstance(entry, str)
            }
            assignee_clean = (rec.assignee_id or "").removeprefix("agent:")
            if clean in normalized or (
                short_alias is not None
                and assignee_clean == agent_seg
                and short_alias in normalized
            ):
                matched.append(rec)
        return matched

    def update_work_item_cas(
        self, item: WorkItemRecord, *, expected_version: int
    ) -> WorkItemRecord:
        new_version = expected_version + 1
        res = self._conn.execute(
            sa.update(work_items_table)
            .where(
                work_items_table.c.work_id == item.work_id,
                work_items_table.c.version == expected_version,
            )
            .values(
                title=item.title,
                description=item.description,
                priority=item.priority,
                status=item.status,
                assignee_id=item.assignee_id,
                reviewer_id=item.reviewer_id,
                links_json=item.links_json,
                thread_root_id=item.thread_root_id,
                due_at_ns=item.due_at_ns,
                version=new_version,
                updated_at_ns=item.updated_at_ns,
            )
        )
        if res.rowcount == 0:
            current = self.get_work_item(item.work_id)
            if current is None:
                raise NotFoundError(f"Work item '{item.work_id}' not found.")
            raise VersionConflictError(
                f"Work item '{item.work_id}' version conflict "
                f"(expected {expected_version}, current {current.version}).",
                hint=f"Call work.get for '{item.work_id}' to fetch the latest version.",
            )
        updated = self.get_work_item(item.work_id)
        if updated is None:
            raise NotFoundError(f"Work item '{item.work_id}' not found.")
        return updated

    def add_dependency(self, edge: WorkDependencyRecord) -> None:
        if edge.work_id == edge.blocked_by_work_id:
            raise PreconditionFailedError("A work item cannot depend on itself.")
        # Reject cycles fail-closed: verify work_id is not reachable from blocked_by_work_id.
        frontier = [edge.blocked_by_work_id]
        visited: set[str] = set()
        while frontier:
            node = frontier.pop()
            if node == edge.work_id:
                raise PreconditionFailedError(
                    f"Dependency cycle detected involving '{edge.work_id}' and "
                    f"'{edge.blocked_by_work_id}'."
                )
            if node in visited:
                continue
            visited.add(node)
            frontier.extend(self.list_blockers(node))
        self._conn.execute(
            sa.insert(work_dependencies_table).values(
                work_id=edge.work_id,
                blocked_by_work_id=edge.blocked_by_work_id,
            )
        )

    def list_blockers(self, work_id: str) -> Sequence[str]:
        rows = self._conn.execute(
            sa.select(work_dependencies_table.c.blocked_by_work_id).where(
                work_dependencies_table.c.work_id == work_id
            )
        ).scalars()
        return list(rows)

    def list_dependents(self, blocked_by_work_id: str) -> Sequence[str]:
        rows = self._conn.execute(
            sa.select(work_dependencies_table.c.work_id).where(
                work_dependencies_table.c.blocked_by_work_id == blocked_by_work_id
            )
        ).scalars()
        return list(rows)
