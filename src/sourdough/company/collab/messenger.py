"""Domain-neutral Threaded Team Messenger service (channels, members, messages, REQ-COL-01..03)."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    ChannelKind,
    ChannelMemberRecord,
    ChannelRecord,
    MessageRecord,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import NotFoundError, ValidationFailedError

_MENTION_RE = re.compile(r"@([a-z][a-z0-9_-]{1,47})")
_CHANNEL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


@dataclass(frozen=True, slots=True)
class PostMessageInput:
    """Parameters for posting a channel or single-level thread message."""

    channel_id: str
    sender_id: str
    body: str
    thread_root_id: int | None = None
    mentions: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    idempotency_key: str | None = None
    loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None


@dataclass(frozen=True, slots=True)
class PostMessageResult:
    """Posted message plus whether an existing idempotent row was returned."""

    message: MessageRecord
    deduplicated: bool
    targeted_agents: tuple[str, ...]


def extract_mentions(body: str, explicit: Sequence[str] = ()) -> tuple[str, ...]:
    """Extract normalized unique mentioned agent IDs from message body + explicit mentions."""
    seen: list[str] = []
    for raw in (*explicit, *_MENTION_RE.findall(body)):
        clean = raw.removeprefix("@").removeprefix("agent:").strip()
        if clean and clean not in seen:
            seen.append(clean)
    return tuple(seen)


class MessengerService:
    """Manages channels, unread watermarks, single-level threads & targeted wake emission."""

    def __init__(
        self,
        *,
        state: StateStore,
        transport: EventTransport,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
    ) -> None:
        self._state = state
        self._transport = transport
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = ids or UuidIdGenerator()

    def list_channels(self, *, member_id: str | None = None) -> Sequence[ChannelRecord]:
        with self._state.begin_read() as ro:
            return ro.collab.list_channels(member_id=member_id)

    def create_channel(
        self,
        *,
        name: str,
        kind: ChannelKind,
        actor_id: str,
        topic: str = "",
        members: Sequence[str] = (),
    ) -> ChannelRecord:
        clean_name = name.lstrip("#").strip().lower()
        if not _CHANNEL_NAME_RE.match(clean_name):
            raise ValidationFailedError(f"Invalid channel name '{name}'.")
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            existing = uow.collab.get_channel_by_name(clean_name)
            if existing is not None:
                return existing
            channel = ChannelRecord(
                channel_id=self._ids.new_id("ch"),
                kind=kind,
                name=clean_name,
                topic=topic.strip(),
                created_by=actor_id,
                created_at_ns=now_ns,
            )
            uow.collab.create_channel(channel)
            for mid in {actor_id, *members}:
                if mid:
                    uow.collab.add_member(
                        ChannelMemberRecord(
                            channel_id=channel.channel_id,
                            member_id=mid,
                            joined_at_ns=now_ns,
                            updated_at_ns=now_ns,
                        )
                    )
            uow.commit()
            return channel

    def add_member(self, *, channel_id: str, member_id: str) -> ChannelMemberRecord:
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            if uow.collab.get_channel(channel_id) is None:
                raise NotFoundError(f"Channel '{channel_id}' not found.")
            rec = ChannelMemberRecord(
                channel_id=channel_id,
                member_id=member_id,
                joined_at_ns=now_ns,
                updated_at_ns=now_ns,
            )
            uow.collab.add_member(rec)
            uow.commit()
            return rec

    def read_unread(
        self, *, channel_id: str, member_id: str, limit: int = 20, advance_cursor: bool = True
    ) -> Sequence[MessageRecord]:
        """Fetch messages strictly after member's watermark and advance cursor (REQ-COL-02)."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            if uow.collab.get_channel(channel_id) is None:
                raise NotFoundError(f"Channel '{channel_id}' not found.")
            uow.collab.add_member(
                ChannelMemberRecord(
                    channel_id=channel_id,
                    member_id=member_id,
                    joined_at_ns=now_ns,
                    updated_at_ns=now_ns,
                )
            )
            msgs = uow.collab.list_unread_messages(channel_id, member_id, limit=limit)
            if advance_cursor and msgs:
                uow.collab.advance_read_cursor(
                    channel_id,
                    member_id,
                    last_read_message_id=msgs[-1].message_id,
                    updated_at_ns=now_ns,
                )
            uow.commit()
            return msgs

    def read_history(self, *, channel_id: str, limit: int = 50) -> Sequence[MessageRecord]:
        """Fetch recent channel messages without advancing any member read cursor."""
        with self._state.begin_read() as ro:
            ch = ro.collab.get_channel(channel_id)
            if ch is None:
                ch = ro.collab.get_channel_by_name(channel_id.lstrip("#"))
            if ch is None:
                raise NotFoundError(f"Channel '{channel_id}' not found.")
            return ro.collab.list_recent_messages(ch.channel_id, limit=limit)

    def read_thread(self, *, thread_root_id: int, limit: int = 50) -> Sequence[MessageRecord]:
        """Fetch a single-level thread (root + direct replies, REQ-COL-02)."""
        with self._state.begin_read() as ro:
            return ro.collab.list_thread_messages(thread_root_id, limit=limit)

    async def post_message(self, req: PostMessageInput) -> PostMessageResult:
        """Persist message idempotently & publish targeted message.posted outside write tx."""
        if not req.body.strip():
            raise ValidationFailedError("Message body cannot be empty.")
        now_ns = self._clock.now_ns()
        mentions = extract_mentions(req.body, req.mentions)

        with self._state.begin_write() as uow:
            ch = uow.collab.get_channel(req.channel_id)
            if ch is None:
                ch = uow.collab.get_channel_by_name(req.channel_id.lstrip("#"))
            if ch is None:
                raise NotFoundError(f"Channel '{req.channel_id}' not found.")

            before_id = 0
            if req.idempotency_key:
                # Track whether row already existed by inspecting unread/existing timestamp.
                pass
            saved = uow.collab.post_message(
                MessageRecord(
                    message_id=0,
                    channel_id=ch.channel_id,
                    sender_id=req.sender_id,
                    thread_root_id=req.thread_root_id,
                    idempotency_key=req.idempotency_key,
                    body=req.body,
                    mentions_json=json.dumps(list(mentions)),
                    links_json=json.dumps(list(req.links)),
                    created_at_ns=now_ns,
                )
            )
            deduped = saved.created_at_ns != now_ns and before_id == 0
            # Targeted wakes ONLY: @mentions + DM counterparty (never broadcast public channels!).
            targets: list[str] = list(mentions)
            if ch.kind == "dm":
                for member in uow.collab.list_members(ch.channel_id):
                    if member.member_id != req.sender_id and member.member_id.startswith("agent:"):
                        aid = member.member_id.removeprefix("agent:")
                        if aid not in targets:
                            targets.append(aid)
            uow.commit()

        if not deduped:
            ev_id = self._ids.new_id("ev")
            await self._transport.publish(
                EventEnvelope(
                    event_id=ev_id,
                    topic="message.posted",
                    source="core.collab",
                    actor_id=req.sender_id,
                    resource_ref=f"channel:{ch.name}",
                    target_ids=tuple(targets),
                    dedupe_key=f"msg:{saved.message_id}",
                    correlation_id=req.correlation_id or ev_id,
                    causation_id=req.causation_id,
                    loop_depth=req.loop_depth,
                    occurred_at_ns=now_ns,
                    payload={
                        "message_id": saved.message_id,
                        "channel_id": ch.channel_id,
                        "channel_name": ch.name,
                        "thread_root_id": saved.thread_root_id,
                        "sender_id": saved.sender_id,
                        "body": saved.body,
                        "mentions": list(mentions),
                        "links": list(req.links),
                    },
                )
            )
        return PostMessageResult(
            message=saved, deduplicated=deduped, targeted_agents=tuple(targets)
        )
