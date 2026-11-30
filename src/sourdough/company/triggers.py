"""Primitive 4: Event Bus & Trigger Router (event, trigger_rule)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import DomainRefused
from .access import get_principal, is_paused, match_pattern

MAX_EVENT_LOOP_DEPTH = 6


def match_topic_pattern(pattern: str, topic: str) -> bool:
    """Match an exact topic or trailing '*' prefix glob (e.g. 'interaction:request_*')."""
    return match_pattern(pattern, topic)


def publish_event(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    topic: str,
    producer_domain: str,
    producer_actor_id: str | None = None,
    resource_ref: str = "",
    source_event_id: str | None = None,
    correlation_id: str | None = None,
    causation_id: str | None = None,
    loop_depth: int = 0,
    payload: Mapping[str, Any] | None = None,
    occurred_at_ns: int | None = None,
) -> dict[str, Any]:
    """Append an event to the durable event bus with source_event_id deduplication."""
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
            out = dict(existing)
            out["payload"] = json.loads(out.get("payload_json") or "{}")
            out["deduplicated"] = True
            return out

    ev_id = f"ev-{uuid4().hex[:12]}"
    corr = (correlation_id or f"corr-{uuid4().hex[:12]}").strip()
    ts = occurred_at_ns if occurred_at_ns is not None else time_ns()
    payload_json = json.dumps(
        dict(payload or {}), sort_keys=True, separators=(",", ":")
    )
    conn.execute(
        """INSERT INTO event (
               event_id, company_id, topic, producer_domain, producer_actor_id,
               resource_ref, source_event_id, correlation_id, causation_id,
               loop_depth, payload_json, occurred_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            ev_id,
            company_id,
            clean_topic,
            clean_domain,
            producer_actor_id,
            resource_ref or "",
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
    out = dict(row)
    out["payload"] = json.loads(out.get("payload_json") or "{}")
    out["deduplicated"] = False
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
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["payload"] = json.loads(item.get("payload_json") or "{}")
        out.append(item)
    return out


def upsert_trigger_rule(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    target_agent_id: str,
    trigger_kind: str,
    label: str,
    created_by: str,
    trigger_id: str | None = None,
    enabled: bool = True,
    topic_pattern: str | None = None,
    resource_filter: str | None = None,
    interval_ns: int | None = None,
    next_fire_at_ns: int | None = None,
    cooldown_ns: int | None = None,
    max_fires: int | None = None,
    expires_at_ns: int | None = None,
    misfire_policy: str = "coalesce_single",
    overlap_policy: str = "buffer_one",
    start_from_latest_event: bool = False,
    now_ns: int | None = None,
) -> dict[str, Any]:
    if trigger_kind not in ("timer", "event"):
        raise DomainRefused(f"Unsupported trigger_kind: {trigger_kind!r}")
    if misfire_policy not in ("coalesce_single", "skip_missed"):
        raise DomainRefused(f"Unsupported misfire_policy: {misfire_policy!r}")
    if overlap_policy not in ("buffer_one", "skip"):
        raise DomainRefused(f"Unsupported overlap_policy: {overlap_policy!r}")
    clean_label = (label or "").strip()
    if not clean_label:
        raise DomainRefused("Trigger rule label must be non-empty")

    agent = get_principal(conn, company_id, target_agent_id)
    if agent["kind"] != "agent" or agent["status"] != "active":
        raise DomainRefused(
            f"Trigger target must be an active agent principal: {target_agent_id}"
        )

    ts = now_ns if now_ns is not None else time_ns()
    if trigger_kind == "timer":
        if interval_ns is None and next_fire_at_ns is None:
            raise DomainRefused("Timer trigger requires interval_ns or next_fire_at_ns")
        if interval_ns is not None and int(interval_ns) <= 0:
            raise DomainRefused("Timer interval_ns must be positive")
        resolved_next = (
            int(next_fire_at_ns)
            if next_fire_at_ns is not None
            else ts + int(interval_ns or 0)
        )
        clean_topic = None
    else:
        clean_topic = (topic_pattern or "").strip()
        if not clean_topic:
            raise DomainRefused("Event trigger requires non-empty topic_pattern")
        resolved_next = None

    existing = None
    if trigger_id is not None:
        existing = conn.execute(
            "SELECT * FROM trigger_rule WHERE company_id = ? AND trigger_id = ?",
            (company_id, trigger_id),
        ).fetchone()
    else:
        existing = conn.execute(
            """SELECT * FROM trigger_rule
                WHERE company_id = ? AND target_agent_id = ? AND label = ?""",
            (company_id, target_agent_id, clean_label),
        ).fetchone()

    if existing is not None:
        tid = str(existing["trigger_id"])
        conn.execute(
            """UPDATE trigger_rule
                  SET trigger_kind = ?,
                      rule_revision = rule_revision + 1,
                      enabled = ?,
                      topic_pattern = ?,
                      resource_filter = ?,
                      next_fire_at_ns = ?,
                      interval_ns = ?,
                      cooldown_ns = ?,
                      max_fires = ?,
                      expires_at_ns = ?,
                      misfire_policy = ?,
                      overlap_policy = ?,
                      label = ?,
                      updated_at_ns = ?
                WHERE company_id = ? AND trigger_id = ?""",
            (
                trigger_kind,
                1 if enabled else 0,
                clean_topic,
                resource_filter,
                resolved_next,
                int(interval_ns) if interval_ns is not None else None,
                int(cooldown_ns) if cooldown_ns is not None else None,
                int(max_fires) if max_fires is not None else None,
                int(expires_at_ns) if expires_at_ns is not None else None,
                misfire_policy,
                overlap_policy,
                clean_label,
                ts,
                company_id,
                tid,
            ),
        )
    else:
        tid = (trigger_id or f"trig-{uuid4().hex[:12]}").strip()
        initial_seq = 0
        if start_from_latest_event:
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM event WHERE company_id = ?",
                (company_id,),
            ).fetchone()
            initial_seq = int(seq_row["max_seq"]) if seq_row else 0
        conn.execute(
            """INSERT INTO trigger_rule (
                   trigger_id, company_id, target_agent_id, trigger_kind,
                   rule_revision, enabled, topic_pattern, resource_filter,
                   last_event_seq, next_fire_at_ns, interval_ns, cooldown_ns,
                   max_fires, fire_count, expires_at_ns, misfire_policy,
                   overlap_policy, label, created_by, created_at_ns, updated_at_ns
               ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)""",
            (
                tid,
                company_id,
                target_agent_id,
                trigger_kind,
                1 if enabled else 0,
                clean_topic,
                resource_filter,
                initial_seq,
                resolved_next,
                int(interval_ns) if interval_ns is not None else None,
                int(cooldown_ns) if cooldown_ns is not None else None,
                int(max_fires) if max_fires is not None else None,
                int(expires_at_ns) if expires_at_ns is not None else None,
                misfire_policy,
                overlap_policy,
                clean_label,
                created_by,
                ts,
                ts,
            ),
        )

    row = conn.execute(
        "SELECT * FROM trigger_rule WHERE company_id = ? AND trigger_id = ?",
        (company_id, tid),
    ).fetchone()
    return dict(row)


def disable_trigger_rule(
    conn: sqlite3.Connection,
    company_id: str,
    trigger_id: str,
    *,
    now_ns: int | None = None,
) -> bool:
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE trigger_rule
              SET enabled = 0, rule_revision = rule_revision + 1, updated_at_ns = ?
            WHERE company_id = ? AND trigger_id = ? AND enabled = 1""",
        (ts, company_id, trigger_id),
    )
    return cur.rowcount == 1


def disable_agent_triggers(
    conn: sqlite3.Connection,
    company_id: str,
    agent_id: str,
    *,
    now_ns: int | None = None,
) -> int:
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE trigger_rule
              SET enabled = 0, rule_revision = rule_revision + 1, updated_at_ns = ?
            WHERE company_id = ? AND target_agent_id = ? AND enabled = 1""",
        (ts, company_id, agent_id),
    )
    return int(cur.rowcount)


def list_trigger_rules(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    target_agent_id: str | None = None,
    enabled_only: bool = False,
) -> list[dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: list[Any] = [company_id]
    if target_agent_id is not None:
        clauses.append("target_agent_id = ?")
        params.append(target_agent_id)
    if enabled_only:
        clauses.append("enabled = 1")
    rows = conn.execute(
        f"""SELECT * FROM trigger_rule
             WHERE {" AND ".join(clauses)}
             ORDER BY created_at_ns ASC, trigger_id ASC""",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def _classify_event_source(topic: str) -> tuple[str, int]:
    if topic == "board:message":
        return ("board_message", 0)
    if topic.startswith("interaction:handoff"):
        return ("handoff", 1)
    if topic.startswith("interaction:request"):
        return ("request", 1)
    if topic == "interaction:peer_message":
        return ("peer_message", 2)
    return ("domain_event", 3)


EnqueueFn = Callable[..., dict[str, Any] | None]


class TriggerRouter:
    """Routes due timers and event-bus rows into agent_queue under unconditional Pause checks."""

    def tick(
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
        enqueued = 0
        enqueued += self._tick_timers(
            conn, company_id, enqueue_fn=enqueue_fn, now_ns=ts
        )
        enqueued += self._tick_events(
            conn, company_id, enqueue_fn=enqueue_fn, now_ns=ts
        )
        return enqueued

    def _has_overlapping_envelope(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str,
        trigger_id: str,
        overlap_policy: str,
    ) -> bool:
        if overlap_policy == "skip":
            row = conn.execute(
                """SELECT 1 FROM agent_queue
                    WHERE company_id = ? AND trigger_id = ? AND state IN ('queued', 'running')
                    LIMIT 1""",
                (company_id, trigger_id),
            ).fetchone()
            return row is not None
        # buffer_one: allow at most 1 queued item for this trigger_id while running.
        row = conn.execute(
            """SELECT 1 FROM agent_queue
                WHERE company_id = ? AND trigger_id = ? AND state = 'queued'
                LIMIT 1""",
            (company_id, trigger_id),
        ).fetchone()
        return row is not None

    def _tick_timers(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        *,
        enqueue_fn: EnqueueFn,
        now_ns: int,
    ) -> int:
        rows = conn.execute(
            """SELECT * FROM trigger_rule
                WHERE company_id = ?
                  AND enabled = 1
                  AND trigger_kind = 'timer'
                  AND next_fire_at_ns IS NOT NULL
                  AND next_fire_at_ns <= ?
                ORDER BY next_fire_at_ns ASC, trigger_id ASC""",
            (company_id, now_ns),
        ).fetchall()
        enqueued = 0
        for row in rows:
            tid = str(row["trigger_id"])
            expires_at = row["expires_at_ns"]
            max_fires = row["max_fires"]
            fire_count = int(row["fire_count"])
            if (expires_at is not None and now_ns >= int(expires_at)) or (
                max_fires is not None and fire_count >= int(max_fires)
            ):
                conn.execute(
                    "UPDATE trigger_rule SET enabled = 0, updated_at_ns = ? WHERE trigger_id = ?",
                    (now_ns, tid),
                )
                continue

            scheduled_ns = int(row["next_fire_at_ns"])
            interval_ns = row["interval_ns"]
            misfire_policy = str(row["misfire_policy"])
            overlap_policy = str(row["overlap_policy"])

            if interval_ns is not None and int(interval_ns) > 0:
                iv = int(interval_ns)
                steps_missed = (now_ns - scheduled_ns) // iv
                next_fire: int | None = scheduled_ns + (steps_missed + 1) * iv
                should_emit = not (
                    misfire_policy == "skip_missed" and steps_missed >= 1
                )
            else:
                next_fire = None
                should_emit = True

            if should_emit and self._has_overlapping_envelope(
                conn,
                company_id=company_id,
                trigger_id=tid,
                overlap_policy=overlap_policy,
            ):
                should_emit = False

            new_enabled = 1 if next_fire is not None else 0
            new_fire_count = fire_count
            if should_emit:
                res = enqueue_fn(
                    conn,
                    company_id,
                    agent_id=str(row["target_agent_id"]),
                    source_kind="timer",
                    priority_tier=3,
                    resource_ref=str(row["resource_filter"] or f"trigger:{tid}"),
                    payload={
                        "trigger_id": tid,
                        "label": str(row["label"]),
                        "scheduled_at_ns": scheduled_ns,
                    },
                    correlation_id=f"timer-{tid}-{scheduled_ns}",
                    trigger_id=tid,
                    trigger_revision=int(row["rule_revision"]),
                    occurrence_key=f"timer:{scheduled_ns}",
                    now_ns=now_ns,
                )
                if res is not None:
                    enqueued += 1
                    new_fire_count += 1
                    if max_fires is not None and new_fire_count >= int(max_fires):
                        new_enabled = 0

            conn.execute(
                """UPDATE trigger_rule
                      SET next_fire_at_ns = ?,
                          fire_count = ?,
                          enabled = ?,
                          updated_at_ns = ?
                    WHERE trigger_id = ?""",
                (next_fire, new_fire_count, new_enabled, now_ns, tid),
            )
        return enqueued

    def _tick_events(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        *,
        enqueue_fn: EnqueueFn,
        now_ns: int,
    ) -> int:
        rules = conn.execute(
            """SELECT * FROM trigger_rule
                WHERE company_id = ?
                  AND enabled = 1
                  AND trigger_kind = 'event'
                  AND topic_pattern IS NOT NULL
                ORDER BY created_at_ns ASC, trigger_id ASC""",
            (company_id,),
        ).fetchall()
        enqueued = 0
        for rule in rules:
            tid = str(rule["trigger_id"])
            target_agent_id = str(rule["target_agent_id"])
            last_seq = int(rule["last_event_seq"])
            expires_at = rule["expires_at_ns"]
            max_fires = rule["max_fires"]
            fire_count = int(rule["fire_count"])
            if (expires_at is not None and now_ns >= int(expires_at)) or (
                max_fires is not None and fire_count >= int(max_fires)
            ):
                conn.execute(
                    "UPDATE trigger_rule SET enabled = 0, updated_at_ns = ? WHERE trigger_id = ?",
                    (now_ns, tid),
                )
                continue

            events = conn.execute(
                """SELECT * FROM event
                    WHERE company_id = ? AND seq > ?
                    ORDER BY seq ASC
                    LIMIT 250""",
                (company_id, last_seq),
            ).fetchall()
            if not events:
                continue

            new_last_seq = last_seq
            new_enabled = 1
            topic_pattern = str(rule["topic_pattern"])
            resource_filter = rule["resource_filter"]
            overlap_policy = str(rule["overlap_policy"])
            cooldown_ns = rule["cooldown_ns"]
            last_updated = int(rule["updated_at_ns"])

            for ev in events:
                seq = int(ev["seq"])
                ev_topic = str(ev["topic"])
                ev_resource = str(ev["resource_ref"] or "")
                if not match_topic_pattern(topic_pattern, ev_topic):
                    new_last_seq = max(new_last_seq, seq)
                    continue
                if resource_filter and not match_pattern(
                    str(resource_filter), ev_resource
                ):
                    new_last_seq = max(new_last_seq, seq)
                    continue
                # Per-event anti-self-wake: ignore events produced by target_agent_id itself.
                if ev["producer_actor_id"] == target_agent_id:
                    new_last_seq = max(new_last_seq, seq)
                    continue
                # Cascade loop breaker.
                ev_depth = int(ev["loop_depth"])
                if ev_depth >= MAX_EVENT_LOOP_DEPTH:
                    new_last_seq = max(new_last_seq, seq)
                    continue
                # If an event payload explicitly names a target_principal_id, route only to that target.
                ev_payload = json.loads(ev["payload_json"] or "{}")
                explicit_target = ev_payload.get("target_principal_id")
                if explicit_target and str(explicit_target) != target_agent_id:
                    new_last_seq = max(new_last_seq, seq)
                    continue
                if (
                    cooldown_ns is not None
                    and fire_count > 0
                    and (now_ns - last_updated) < int(cooldown_ns)
                ):
                    if overlap_policy == "buffer_one":
                        break
                    new_last_seq = max(new_last_seq, seq)
                    continue
                if self._has_overlapping_envelope(
                    conn,
                    company_id=company_id,
                    trigger_id=tid,
                    overlap_policy=overlap_policy,
                ):
                    # Backpressure without silent event loss: hold cursor before deferred event.
                    if overlap_policy == "buffer_one":
                        break
                    new_last_seq = max(new_last_seq, seq)
                    continue
                if max_fires is not None and fire_count >= int(max_fires):
                    new_enabled = 0
                    break
                new_last_seq = max(new_last_seq, seq)

                source_kind, priority_tier = _classify_event_source(ev_topic)
                res = enqueue_fn(
                    conn,
                    company_id,
                    agent_id=target_agent_id,
                    source_kind=source_kind,
                    priority_tier=priority_tier,
                    resource_ref=ev_resource or f"event:{ev['event_id']}",
                    payload={
                        "event_id": str(ev["event_id"]),
                        "event_seq": seq,
                        "topic": ev_topic,
                        "producer_domain": str(ev["producer_domain"]),
                        "producer_actor_id": ev["producer_actor_id"],
                        "event_payload": ev_payload,
                    },
                    correlation_id=str(ev["correlation_id"]),
                    causation_id=str(ev["event_id"]),
                    loop_depth=ev_depth + 1,
                    trigger_id=tid,
                    trigger_revision=int(rule["rule_revision"]),
                    occurrence_key=f"event:{seq}",
                    now_ns=now_ns,
                )
                if res is not None:
                    enqueued += 1
                    fire_count += 1
                    last_updated = now_ns
                    if max_fires is not None and fire_count >= int(max_fires):
                        new_enabled = 0
                        break

            conn.execute(
                """UPDATE trigger_rule
                      SET last_event_seq = ?,
                          fire_count = ?,
                          enabled = ?,
                          updated_at_ns = ?
                    WHERE trigger_id = ?""",
                (new_last_seq, fire_count, new_enabled, now_ns, tid),
            )
        return enqueued


__all__ = [
    "MAX_EVENT_LOOP_DEPTH",
    "TriggerRouter",
    "disable_agent_triggers",
    "disable_trigger_rule",
    "list_events_after",
    "list_trigger_rules",
    "match_topic_pattern",
    "publish_event",
    "upsert_trigger_rule",
]
