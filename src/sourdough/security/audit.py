"""L2 append-only `audit_log` ledger writer and cursor-paginated reader."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.ids import new_id
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import ActionRisk, CursorPage

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from sourdough.foundation.ids import EntityKind
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle


_HEADER_CONTEXT_SCRUB_KEYS: frozenset[str] = frozenset({"authorization", "proxy-authorization"})


def _scrub_header_value(key: str, val: str, scrubber: SecretScrubber) -> str:
    prefix = f"{key}: "
    combined = f"{prefix}{val}"
    scrubbed_combined = scrubber.scrub_text(combined)
    if scrubbed_combined.startswith(prefix):
        return scrubbed_combined[len(prefix) :]
    return scrubber.scrub_text(val)


def _scrub_json_value(value: object, scrubber: SecretScrubber) -> object:
    if isinstance(value, str):
        return scrubber.scrub_text(value)
    if isinstance(value, dict):
        out: dict[str, object] = {}
        for k, v in value.items():
            raw_k = str(k)
            clean_k = scrubber.scrub_text(raw_k)
            if isinstance(v, str) and raw_k.lower() in _HEADER_CONTEXT_SCRUB_KEYS:
                out[clean_k] = _scrub_header_value(raw_k, v, scrubber)
            else:
                out[clean_k] = _scrub_json_value(v, scrubber)
        return out
    if isinstance(value, (list, tuple)):
        return [_scrub_json_value(item, scrubber) for item in value]
    return value


def serialize_scrubbed_json(
    payload: Mapping[str, object] | None,
    *,
    scrubber: SecretScrubber,
    separators: tuple[str, str] | None = None,
    ensure_ascii: bool = False,
) -> str:
    """Scrub all structured string keys and values before canonical JSON serialization."""
    raw_dict = dict(payload) if payload is not None else {}
    scrubbed = _scrub_json_value(raw_dict, scrubber)
    return json.dumps(scrubbed, sort_keys=True, separators=separators, ensure_ascii=ensure_ascii)


@dataclass(frozen=True, slots=True)
class AuditEventRecord:
    """One immutable row from the company's append-only `audit_log`."""

    audit_id: str
    actor_type: str
    actor_id: str
    device_id: str | None
    event_name: str
    action_risk: ActionRisk | None
    target_ref: str | None
    outcome: str
    cost_micros: int
    trace_id: str
    details_json: str
    created_at: str


_DEFAULT_STATIC_SCRUBBER = SecretScrubber()


def append_audit_event(
    tx: SqlWriteHandle,
    *,
    actor_type: str,
    actor_id: str,
    event_name: str,
    outcome: str,
    trace_id: str,
    clock: Clock,
    device_id: str | None = None,
    action_risk: ActionRisk | None = None,
    target_ref: str | None = None,
    cost_micros: int = 0,
    details: Mapping[str, object] | None = None,
    scrubber: SecretScrubber | None = None,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> AuditEventRecord:
    """Scrub details centrally and append one immutable `audit_log` entry inside `tx`."""
    audit_id = id_generator("audit")
    now_iso = format_utc(clock.now_utc())
    active_scrubber = scrubber or _DEFAULT_STATIC_SCRUBBER
    scrubbed_json = serialize_scrubbed_json(details, scrubber=active_scrubber)
    scrubbed_target = active_scrubber.scrub_text(target_ref) if target_ref is not None else None
    tx.execute(
        "INSERT INTO audit_log ("
        "audit_id, actor_type, actor_id, device_id, event_name, action_risk, "
        "target_ref, outcome, cost_micros, trace_id, details_json, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
        (
            audit_id,
            actor_type,
            actor_id,
            device_id,
            event_name,
            action_risk,
            scrubbed_target,
            outcome,
            max(0, cost_micros),
            trace_id,
            scrubbed_json,
            now_iso,
        ),
    )
    return AuditEventRecord(
        audit_id=audit_id,
        actor_type=actor_type,
        actor_id=actor_id,
        device_id=device_id,
        event_name=event_name,
        action_risk=action_risk,
        target_ref=scrubbed_target,
        outcome=outcome,
        cost_micros=max(0, cost_micros),
        trace_id=trace_id,
        details_json=scrubbed_json,
        created_at=now_iso,
    )


def list_audit_events(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    event_name: str | None = None,
    actor_id: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
) -> CursorPage[AuditEventRecord]:
    """Return newest-first cursor-paginated `audit_log` entries."""
    bounded = max(1, min(limit, 200))
    clauses: list[str] = []
    params: list[str | int] = []
    if event_name is not None:
        clauses.append("event_name = ?")
        params.append(event_name)
    if actor_id is not None:
        clauses.append("actor_id = ?")
        params.append(actor_id)
    if cursor is not None:
        clauses.append("audit_id < ?")
        params.append(cursor)
    where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    params.append(bounded + 1)
    page = handle.fetch_bounded(
        f"SELECT * FROM audit_log {where_sql}ORDER BY audit_id DESC LIMIT ?;",
        tuple(params),
        max_rows=bounded,
    )
    items = tuple(_row_to_audit(r) for r in page.items)
    next_cursor = items[-1].audit_id if page.has_more and items else None
    return CursorPage(items=items, next_cursor=next_cursor, has_more=page.has_more)


def _parse_action_risk(raw: object) -> ActionRisk | None:
    if raw == "read":
        return "read"
    if raw == "internal_write":
        return "internal_write"
    if raw == "external_write":
        return "external_write"
    if raw == "financial":
        return "financial"
    return None


def _row_to_audit(row: Mapping[str, str | int | float | bytes | None]) -> AuditEventRecord:
    risk = _parse_action_risk(row["action_risk"])
    return AuditEventRecord(
        audit_id=str(row["audit_id"]),
        actor_type=str(row["actor_type"]),
        actor_id=str(row["actor_id"]),
        device_id=str(row["device_id"]) if row["device_id"] is not None else None,
        event_name=str(row["event_name"]),
        action_risk=risk,
        target_ref=str(row["target_ref"]) if row["target_ref"] is not None else None,
        outcome=str(row["outcome"]),
        cost_micros=int(row["cost_micros"] or 0),
        trace_id=str(row["trace_id"]),
        details_json=str(row["details_json"]),
        created_at=str(row["created_at"]),
    )
