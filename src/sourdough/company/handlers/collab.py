"""4 workflow-consolidated collab.* Core actions (list_channels, manage_channel, read, post)."""

from __future__ import annotations

import functools
import json
from collections.abc import Mapping
from typing import Any, Literal

from sourdough.company.collab import MessengerService, PostMessageInput
from sourdough.company.events.causal import is_exogenous_actor, next_causal_fields
from sourdough.company.handlers.common import (
    ActionSpec,
    optional_int,
    optional_str,
    paginate_items,
    require_str,
    str_tuple,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.errors import ValidationFailedError


def _channel_resource(req: ActionCallRequest) -> str:
    ch = req.args.get("channel_id") or req.args.get("name")
    return f"channel:{ch}" if isinstance(ch, str) and ch else "channel:*"


async def _list_channels(
    req: ActionCallRequest, *, messenger: MessengerService
) -> Mapping[str, Any]:
    mine = bool(req.args.get("mine_only", False))
    channels = messenger.list_channels(member_id=req.actor_id if mine else None)
    page, nxt = paginate_items(
        channels,
        cursor=optional_str(req.args, "cursor"),
        limit=optional_int(req.args, "limit"),
    )
    return {
        "channels": [
            {"channel_id": c.channel_id, "name": c.name, "kind": c.kind, "topic": c.topic}
            for c in page
        ],
        "next_cursor": nxt,
    }


async def _manage_channel(
    req: ActionCallRequest, *, messenger: MessengerService
) -> Mapping[str, Any]:
    mode = require_str(req.args, "mode")
    if mode == "create":
        name = require_str(req.args, "name")
        raw_kind = optional_str(req.args, "kind") or "public"
        if raw_kind not in {"public", "private", "dm"}:
            raise ValidationFailedError(f"Invalid channel kind '{raw_kind}'.")
        kind: Literal["public", "private", "dm"] = raw_kind  # type: ignore[assignment]
        if req.dry_run:
            return {"dry_run": True, "mode": "create", "name": name, "kind": kind}
        ch = messenger.create_channel(
            name=name,
            kind=kind,
            actor_id=req.actor_id,
            topic=optional_str(req.args, "topic") or "",
            members=str_tuple(req.args, "members"),
        )
        return {"channel_id": ch.channel_id, "name": ch.name, "kind": ch.kind}
    if mode == "add_member":
        cid = require_str(req.args, "channel_id")
        mid = require_str(req.args, "member_id")
        if req.dry_run:
            return {"dry_run": True, "mode": "add_member", "channel_id": cid, "member_id": mid}
        rec = messenger.add_member(channel_id=cid, member_id=mid)
        return {"channel_id": rec.channel_id, "member_id": rec.member_id}
    raise ValidationFailedError("collab.manage_channel mode must be 'create' or 'add_member'.")


async def _read(req: ActionCallRequest, *, messenger: MessengerService) -> Mapping[str, Any]:
    mode = optional_str(req.args, "mode") or "unread"
    limit = optional_int(req.args, "limit") or 20
    if mode == "unread":
        cid = require_str(req.args, "channel_id")
        msgs = messenger.read_unread(
            channel_id=cid,
            member_id=req.actor_id,
            limit=limit,
            advance_cursor=bool(req.args.get("advance_cursor", True)),
        )
    elif mode == "history":
        cid = require_str(req.args, "channel_id")
        msgs = messenger.read_history(channel_id=cid, limit=limit)
    elif mode == "thread":
        root_id = optional_int(req.args, "thread_root_id")
        if root_id is None:
            raise ValidationFailedError("collab.read mode='thread' requires 'thread_root_id'.")
        msgs = messenger.read_thread(thread_root_id=root_id, limit=limit)
    else:
        raise ValidationFailedError("collab.read mode must be 'unread', 'history', or 'thread'.")
    return {
        "messages": [
            {
                "message_id": m.message_id,
                "channel_id": m.channel_id,
                "sender_id": m.sender_id,
                "thread_root_id": m.thread_root_id,
                "body": m.body,
                "mentions": json.loads(m.mentions_json),
                "links": json.loads(m.links_json),
                "created_at_ns": m.created_at_ns,
            }
            for m in msgs
        ]
    }


async def _post(req: ActionCallRequest, *, messenger: MessengerService) -> Mapping[str, Any]:
    cid = require_str(req.args, "channel_id")
    body = require_str(req.args, "body")
    if req.dry_run:
        return {"dry_run": True, "channel_id": cid, "body_len": len(body)}
    depth, corr, caus = next_causal_fields(
        actor_id=req.actor_id,
        trigger_loop_depth=req.trigger_loop_depth,
        correlation_id=req.correlation_id,
        causation_id=req.causation_id,
    )
    if not is_exogenous_actor(req.actor_id):
        arg_depth = optional_int(req.args, "loop_depth")
        if arg_depth is not None:
            depth = max(depth, arg_depth)
    res = await messenger.post_message(
        PostMessageInput(
            channel_id=cid,
            sender_id=req.actor_id,
            body=body,
            thread_root_id=optional_int(req.args, "thread_root_id"),
            mentions=str_tuple(req.args, "mentions"),
            links=str_tuple(req.args, "links"),
            idempotency_key=req.idempotency_key or optional_str(req.args, "idempotency_key"),
            loop_depth=depth,
            correlation_id=corr,
            causation_id=caus,
        )
    )
    return {
        "message_id": res.message.message_id,
        "channel_id": res.message.channel_id,
        "thread_root_id": res.message.thread_root_id,
        "deduplicated": res.deduplicated,
        "targeted_agents": list(res.targeted_agents),
    }


def build_collab_actions(messenger: MessengerService) -> list[ActionSpec]:
    """Build the 4 canonical collab.* action specs."""
    return [
        ActionSpec(
            descriptor=ActionDescriptor(
                name="collab.list_channels",
                namespace="collab",
                summary="List collaboration channels with opaque cursor pagination.",
                input_schema={"type": "object", "properties": {"mine_only": {"type": "boolean"}}},
            ),
            handler=functools.partial(_list_channels, messenger=messenger),
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="collab.manage_channel",
                namespace="collab",
                summary="Create a channel (public/private/dm) or add a member.",
                input_schema={"type": "object", "required": ["mode"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=functools.partial(_manage_channel, messenger=messenger),
            resource_fn=_channel_resource,
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="collab.read",
                namespace="collab",
                summary="Read unread channel messages (advancing watermark) or a 1-level thread.",
                input_schema={"type": "object", "properties": {"mode": {"type": "string"}}},
            ),
            handler=functools.partial(_read, messenger=messenger),
            resource_fn=_channel_resource,
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="collab.post",
                namespace="collab",
                summary="Post a channel/thread message with idempotency_key & targeted @mentions.",
                input_schema={"type": "object", "required": ["channel_id", "body"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=functools.partial(_post, messenger=messenger),
            resource_fn=_channel_resource,
        ),
    ]
