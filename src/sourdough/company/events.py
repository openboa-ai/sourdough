"""Event Bus: append-only Event log + stateless Subscription filters + per-agent Fan-out."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import DomainRefused
from .access import (
    advance_principal_event_seq,
    evaluate_grant,
    find_principal,
    get_principal,
    is_paused,
    match_pattern,
)

MAX_EVENT_LOOP_DEPTH = 6

EnqueueFn = Callable[..., dict[str, Any] | None]


def match_topic_pattern(pattern: str, topic: str) -> bool:
    """Match an exact topic or trailing '*' prefix glob (e.g. 'domain:*')."""
    return match_pattern(pattern, topic)


def latest_event_seq(conn: sqlite3.Connection, company_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM event WHERE company_id = ?",
        (company_id,),
    ).fetchone()
    return int(row["max_seq"]) if row is not None else 0


def publish_event(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    topic: str,
    producer_domain: str,
    actor_id: str | None = None,
    resource_ref: str = "",
    target_ids: Sequence[str] = (),
    source_event_id: str | None = None,
    correlation_id: str | None = None,
    causation_id: str | None = None,
    loop_depth: int = 0,
    payload: Mapping[str, Any] | None = None,
    occurred_at_ns: int | None = None,
) -> dict[str, Any]:
    """Append an immutable Event row (idempotent on (company_id, producer_domain, source_event_id))."""
    clean_topic = (topic or "").strip()
    clean_domain = (producer_domain or "").strip()
    if not clean_topic or not clean_domain:
        raise DomainRefused("Event topic and producer_domain must be non-empty")

    if source_event_id is not None:
        existing = conn.execute(
            """SELECT * FROM event
                WHERE company_id = ? AND producer_domain = ? AND source_event_id = ?""",
            (company_id, clean_domain, source_event_id),
        ).fetchone()
        if existing is not None:
            return _event_row_to_dict(existing, deduplicated=True)

    clean_targets = sorted({str(t).strip() for t in target_ids if str(t).strip()})
    ev_id = f"ev-{uuid4().hex[:12]}"
    ts = occurred_at_ns if occurred_at_ns is not None else time_ns()
    corr = (correlation_id or f"corr-{uuid4().hex[:12]}").strip()
    payload_json = json.dumps(
        dict(payload or {}), sort_keys=True, separators=(",", ":")
    )
    target_ids_json = json.dumps(clean_targets, separators=(",", ":"))

    conn.execute(
        """INSERT INTO event (
               event_id, company_id, topic, producer_domain, actor_id,
               resource_ref, target_ids_json, source_event_id, correlation_id,
               causation_id, loop_depth, payload_json, occurred_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            ev_id,
            company_id,
            clean_topic,
            clean_domain,
            actor_id,
            resource_ref or "",
            target_ids_json,
            source_event_id,
            corr,
            causation_id,
            max(0, int(loop_depth)),
            payload_json,
            ts,
        ),
    )
    row = conn.execute(
        "SELECT * FROM event WHERE company_id = ? AND event_id = ?",
        (company_id, ev_id),
    ).fetchone()
    return _event_row_to_dict(row, deduplicated=False)


def _event_row_to_dict(
    row: sqlite3.Row, *, deduplicated: bool = False
) -> dict[str, Any]:
    out = dict(row)
    out["payload"] = json.loads(out.get("payload_json") or "{}")
    out["target_ids"] = json.loads(out.get("target_ids_json") or "[]")
    out["deduplicated"] = deduplicated
    return out


def list_events_after(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    after_seq: int = 0,
    limit: int = 100,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT * FROM event
            WHERE company_id = ? AND seq > ?
            ORDER BY seq ASC
            LIMIT ?""",
        (company_id, int(after_seq), max(1, min(500, int(limit)))),
    ).fetchall()
    return [_event_row_to_dict(r) for r in rows]


def list_recent_events(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Return the most recent events ordered newest-first (seq DESC)."""
    rows = conn.execute(
        """SELECT * FROM event
            WHERE company_id = ?
            ORDER BY seq DESC
            LIMIT ?""",
        (company_id, max(1, min(500, int(limit)))),
    ).fetchall()
    return [_event_row_to_dict(r) for r in rows]


def upsert_subscription(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str,
    label: str,
    topic_pattern: str,
    created_by: str,
    subscription_id: str | None = None,
    resource_filter: str | None = None,
    enabled: bool = True,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Create or update a stateless broadcast Event filter for an agent's single Inbox."""
    clean_label = (label or "").strip()
    clean_topic = (topic_pattern or "").strip()
    if not clean_label or not clean_topic:
        raise DomainRefused("Subscription label and topic_pattern must be non-empty")
    if clean_topic == "*":
        raise DomainRefused(
            "Wildcard '*' broadcast subscription is forbidden; specify a concrete topic or domain prefix"
        )

    agent = get_principal(conn, company_id, agent_id)
    if agent["kind"] != "agent" or agent["status"] != "active":
        raise DomainRefused(
            f"Subscription target must be an active agent principal: {agent_id}"
        )

    ts = now_ns if now_ns is not None else time_ns()
    clean_res = (resource_filter or "").strip() or None
    existing = None
    if subscription_id is not None:
        existing = conn.execute(
            "SELECT * FROM subscription WHERE company_id = ? AND subscription_id = ?",
            (company_id, subscription_id),
        ).fetchone()
    else:
        existing = conn.execute(
            """SELECT * FROM subscription
                WHERE company_id = ? AND agent_id = ? AND label = ?""",
            (company_id, agent_id, clean_label),
        ).fetchone()

    if existing is not None:
        if str(existing["agent_id"]) != agent_id:
            raise DomainRefused(
                f"Subscription {existing['subscription_id']} belongs to {existing['agent_id']}, not {agent_id}"
            )
        sid = str(existing["subscription_id"])
        conn.execute(
            """UPDATE subscription
                  SET enabled = ?,
                      topic_pattern = ?,
                      resource_filter = ?,
                      label = ?,
                      updated_at_ns = ?
                WHERE company_id = ? AND subscription_id = ?""",
            (
                1 if enabled else 0,
                clean_topic,
                clean_res,
                clean_label,
                ts,
                company_id,
                sid,
            ),
        )
    else:
        sid = (subscription_id or f"sub-{uuid4().hex[:12]}").strip()
        conn.execute(
            """INSERT INTO subscription (
                   subscription_id, company_id, agent_id, label, enabled,
                   topic_pattern, resource_filter, created_by, created_at_ns, updated_at_ns
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                sid,
                company_id,
                agent_id,
                clean_label,
                1 if enabled else 0,
                clean_topic,
                clean_res,
                created_by,
                ts,
                ts,
            ),
        )

    row = conn.execute(
        "SELECT * FROM subscription WHERE company_id = ? AND subscription_id = ?",
        (company_id, sid),
    ).fetchone()
    return dict(row)


def disable_subscription(
    conn: sqlite3.Connection,
    company_id: str,
    subscription_id: str,
    *,
    now_ns: int | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM subscription WHERE company_id = ? AND subscription_id = ?",
        (company_id, subscription_id),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Unknown subscription: {subscription_id}")
    ts = now_ns if now_ns is not None else time_ns()
    conn.execute(
        """UPDATE subscription
              SET enabled = 0, updated_at_ns = ?
            WHERE company_id = ? AND subscription_id = ?""",
        (ts, company_id, subscription_id),
    )
    updated = conn.execute(
        "SELECT * FROM subscription WHERE company_id = ? AND subscription_id = ?",
        (company_id, subscription_id),
    ).fetchone()
    return dict(updated)


def disable_agent_subscriptions(
    conn: sqlite3.Connection,
    company_id: str,
    agent_id: str,
    *,
    now_ns: int | None = None,
) -> int:
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE subscription
              SET enabled = 0, updated_at_ns = ?
            WHERE company_id = ? AND agent_id = ? AND enabled = 1""",
        (ts, company_id, agent_id),
    )
    return int(cur.rowcount)


def list_subscriptions(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str | None = None,
    enabled_only: bool = False,
) -> list[dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: list[Any] = [company_id]
    if agent_id is not None:
        clauses.append("agent_id = ?")
        params.append(agent_id)
    if enabled_only:
        clauses.append("enabled = 1")
    rows = conn.execute(
        f"SELECT * FROM subscription WHERE {' AND '.join(clauses)} ORDER BY created_at_ns ASC, subscription_id ASC",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def _can_receive_channel_broadcast(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str,
    resource_ref: str,
    now_ns: int,
) -> bool:
    """Enforce live channel.read Grant and members-only channel isolation on broadcast message delivery."""
    if not resource_ref.startswith("channel:"):
        return False
    if not evaluate_grant(
        conn, company_id, agent_id, "channel.read", resource_ref, now_ns=now_ns
    ):
        return False
    channel_id = resource_ref.split(":", 1)[1]
    ch = conn.execute(
        "SELECT visibility, members_json FROM channel WHERE company_id = ? AND channel_id = ?",
        (company_id, channel_id),
    ).fetchone()
    if ch is None:
        return False
    if str(ch["visibility"]) == "members":
        members = json.loads(ch["members_json"] or "[]")
        if agent_id not in members:
            return False
    return True


def _can_receive_approval_broadcast(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str,
    resource_ref: str,
    ev_payload: Mapping[str, Any],
) -> bool:
    """Enforce requester/assigned-approver visibility on approval:* broadcast subscriptions."""
    if (
        str(ev_payload.get("requester_id") or "") == agent_id
        or str(ev_payload.get("target_principal_id") or "") == agent_id
    ):
        return True
    approval_id = (
        resource_ref.split(":", 1)[1]
        if resource_ref.startswith("approval:")
        else str(ev_payload.get("approval_id") or "")
    )
    if not approval_id:
        return False
    row = conn.execute(
        """SELECT requester_id, target_principal_id
             FROM approval
            WHERE company_id = ? AND approval_id = ?""",
        (company_id, approval_id),
    ).fetchone()
    if row is None:
        return False
    return (
        str(row["requester_id"] or "") == agent_id
        or str(row["target_principal_id"] or "") == agent_id
    )


def _can_receive_timer_broadcast(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    agent_id: str,
    resource_ref: str,
    ev_payload: Mapping[str, Any],
) -> bool:
    """Enforce owner/company visibility on timer:* broadcast subscriptions."""
    owner_id = str(ev_payload.get("owner_id") or "")
    if not owner_id and resource_ref.startswith("timer:"):
        tid = resource_ref.split(":", 1)[1]
        row = conn.execute(
            "SELECT owner_id FROM timer WHERE company_id = ? AND timer_id = ?",
            (company_id, tid),
        ).fetchone()
        if row is not None:
            owner_id = str(row["owner_id"] or "")
    if not owner_id:
        return False
    return owner_id in (agent_id, company_id)


def _event_priority(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    actor_id: str | None,
    is_directly_addressed: bool,
    topic: str = "",
) -> int:
    """0 = Board directive, 1 = directly addressed, 2 = broadcast, 4 = idle background Dream."""
    if topic == "system:dream_due":
        return 4
    if actor_id:
        actor = find_principal(conn, company_id, actor_id)
        if actor is not None and actor["kind"] == "board":
            return 0
    return 1 if is_directly_addressed else 2


class EventBus:
    """Independent Fan-out Event router: 1 consumer offset per agent -> 1 Inbox per agent.

    Every active agent automatically receives any Event whose target_ids includes agent_id
    (DM, channel @mention, personal Timer, Approval) plus any Event matching one of its
    enabled broadcast Subscription filters.
    """

    def route(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        *,
        enqueue_fn: EnqueueFn,
        now_ns: int | None = None,
    ) -> int:
        if is_paused(conn, company_id, "company:all"):
            return 0
        ts = now_ns if now_ns is not None else time_ns()
        agents = conn.execute(
            """SELECT principal_id, last_event_seq
                 FROM principal
                WHERE company_id = ? AND kind = 'agent' AND status = 'active'
                ORDER BY created_at_ns ASC, principal_id ASC""",
            (company_id,),
        ).fetchall()
        if not agents:
            return 0

        subs_by_agent: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for srow in conn.execute(
            """SELECT agent_id, topic_pattern, resource_filter
                 FROM subscription
                WHERE company_id = ? AND enabled = 1""",
            (company_id,),
        ).fetchall():
            subs_by_agent[str(srow["agent_id"])].append(srow)

        enqueued = 0
        for arow in agents:
            agent_id = str(arow["principal_id"])
            last_seq = int(arow["last_event_seq"])
            events = conn.execute(
                """SELECT * FROM event
                    WHERE company_id = ? AND seq > ?
                    ORDER BY seq ASC
                    LIMIT 250""",
                (company_id, last_seq),
            ).fetchall()
            if not events:
                continue

            agent_subs = subs_by_agent.get(agent_id, [])
            new_last_seq = last_seq
            for ev in events:
                seq = int(ev["seq"])
                new_last_seq = max(new_last_seq, seq)
                ev_actor = ev["actor_id"]
                if ev_actor == agent_id:
                    continue
                ev_depth = int(ev["loop_depth"])
                if ev_depth >= MAX_EVENT_LOOP_DEPTH:
                    continue

                ev_topic = str(ev["topic"])
                ev_domain = str(ev["producer_domain"] or "")
                ev_resource = str(ev["resource_ref"] or "")
                ev_targets = json.loads(ev["target_ids_json"] or "[]")
                ev_payload = json.loads(ev["payload_json"] or "{}")
                is_addressed = agent_id in ev_targets

                matched = is_addressed
                if not matched and agent_subs:
                    for sub in agent_subs:
                        if not match_topic_pattern(str(sub["topic_pattern"]), ev_topic):
                            continue
                        rfilter = sub["resource_filter"]
                        if rfilter and not match_pattern(str(rfilter), ev_resource):
                            continue
                        matched = True
                        break
                if not matched:
                    continue

                # Enforce live Grants and audience/membership visibility uniformly on BOTH
                # directly addressed (DM/@mention/approval/timer) and broadcast deliveries
                # so static membership or target_ids can never defeat live Grant revocation.
                if ev_topic.startswith(
                    "message:"
                ) and not _can_receive_channel_broadcast(
                    conn,
                    company_id,
                    agent_id=agent_id,
                    resource_ref=ev_resource,
                    now_ns=ts,
                ):
                    continue
                if ev_topic.startswith(
                    "approval:"
                ) and not _can_receive_approval_broadcast(
                    conn,
                    company_id,
                    agent_id=agent_id,
                    resource_ref=ev_resource,
                    ev_payload=ev_payload,
                ):
                    continue
                if ev_topic.startswith("timer:") and not _can_receive_timer_broadcast(
                    conn,
                    company_id,
                    agent_id=agent_id,
                    resource_ref=ev_resource,
                    ev_payload=ev_payload,
                ):
                    continue
                if ev_domain not in ("core", "company") and not evaluate_grant(
                    conn,
                    company_id,
                    agent_id,
                    "domain.projection.read",
                    f"domain:{ev_domain}",
                    now_ns=ts,
                ):
                    continue

                priority_tier = _event_priority(
                    conn,
                    company_id,
                    actor_id=str(ev_actor) if ev_actor is not None else None,
                    is_directly_addressed=is_addressed,
                    topic=ev_topic,
                )
                res = enqueue_fn(
                    conn,
                    company_id,
                    agent_id=agent_id,
                    event_id=str(ev["event_id"]),
                    topic=ev_topic,
                    priority_tier=priority_tier,
                    resource_ref=ev_resource or f"event:{ev['event_id']}",
                    payload={
                        "event_id": str(ev["event_id"]),
                        "event_seq": seq,
                        "topic": ev_topic,
                        "producer_domain": str(ev["producer_domain"]),
                        "actor_id": ev_actor,
                        "target_ids": ev_targets,
                        "event_payload": ev_payload,
                    },
                    correlation_id=str(ev["correlation_id"]),
                    causation_id=str(ev["event_id"]),
                    loop_depth=ev_depth + 1,
                    now_ns=ts,
                )
                if res is not None:
                    enqueued += 1

            if new_last_seq > last_seq:
                advance_principal_event_seq(conn, company_id, agent_id, new_last_seq)
        return enqueued


__all__ = [
    "EnqueueFn",
    "EventBus",
    "MAX_EVENT_LOOP_DEPTH",
    "disable_agent_subscriptions",
    "disable_subscription",
    "latest_event_seq",
    "list_events_after",
    "list_recent_events",
    "list_subscriptions",
    "match_topic_pattern",
    "publish_event",
    "upsert_subscription",
]
