"""Canonical Tier 0 inbox payload codec & work-scope bucket classifier (REQ-REF-13)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class InboxPayloadEnvelope:
    """Normalized persisted inbox event envelope stored in inbox.event_payload_json."""

    source: str = "system"
    actor_id: str | None = None
    resource_ref: str | None = None
    correlation_id: str | None = None
    causation_id: str | None = None
    loop_depth: int = 0
    payload: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "actor_id": self.actor_id,
            "resource_ref": self.resource_ref,
            "correlation_id": self.correlation_id,
            "causation_id": self.causation_id,
            "loop_depth": self.loop_depth,
            "payload": dict(self.payload),
        }


def encode_inbox_payload(env: InboxPayloadEnvelope) -> str:
    """Serialize an InboxPayloadEnvelope into the single canonical JSON payload."""
    normalized = InboxPayloadEnvelope(
        source=env.source,
        actor_id=env.actor_id,
        resource_ref=env.resource_ref,
        correlation_id=env.correlation_id,
        causation_id=env.causation_id,
        loop_depth=max(0, int(env.loop_depth)),
        payload=dict(env.payload),
    )
    return json.dumps(normalized.to_dict(), sort_keys=True, ensure_ascii=False)


def decode_inbox_payload(raw_json: str | None) -> InboxPayloadEnvelope:
    """Decode canonical or legacy flat inbox JSON into an InboxPayloadEnvelope."""
    try:
        parsed: Any = json.loads(raw_json or "{}")
    except json.JSONDecodeError:
        parsed = {}
    if not isinstance(parsed, dict):
        return InboxPayloadEnvelope(payload={})
    raw_inner = parsed.get("payload")
    inner: dict[str, Any] = dict(raw_inner) if isinstance(raw_inner, dict) else dict(parsed)
    raw_depth = parsed.get("loop_depth", 0)
    try:
        depth = max(0, int(raw_depth))
    except TypeError, ValueError:
        depth = 0
    raw_actor = parsed.get("actor_id")
    raw_res = parsed.get("resource_ref")
    raw_corr = parsed.get("correlation_id")
    raw_cause = parsed.get("causation_id")
    return InboxPayloadEnvelope(
        source=str(parsed.get("source") or "system"),
        actor_id=str(raw_actor) if raw_actor else None,
        resource_ref=str(raw_res) if raw_res else None,
        correlation_id=str(raw_corr) if raw_corr else None,
        causation_id=str(raw_cause) if raw_cause else None,
        loop_depth=depth,
        payload=inner,
    )


def unwrap_inbox_data(raw_json: str | None) -> dict[str, Any]:
    """Return the innermost event payload mapping (unwrapping optional nested 'data')."""
    env = decode_inbox_payload(raw_json)
    inner = dict(env.payload)
    nested = inner.get("data")
    if isinstance(nested, dict):
        return dict(nested)
    return inner


def extract_inbox_work_id(raw_json: str | None) -> str | None:
    """Extract canonical work_id from an inbox item's payload (canonical or legacy flat)."""
    env = decode_inbox_payload(raw_json)
    payload = env.payload
    wid = payload.get("work_id")
    if isinstance(wid, str) and wid.strip():
        return wid.strip()
    nested = payload.get("data")
    if isinstance(nested, Mapping):
        nested_wid = nested.get("work_id")
        if isinstance(nested_wid, str) and nested_wid.strip():
            return nested_wid.strip()
    if env.resource_ref and env.resource_ref.startswith("work:"):
        ref_wid = env.resource_ref.removeprefix("work:").strip()
        if ref_wid:
            return ref_wid
    return None


def classify_inbox_bucket(topic: str, event_payload_json: str) -> str:
    """Classify an inbox item into its session-isolated claim partition bucket."""
    if topic == "memory.consolidation_due":
        return "consolidation"
    wid = extract_inbox_work_id(event_payload_json)
    if wid:
        return f"work:{wid}"
    return "ops"


__all__ = [
    "InboxPayloadEnvelope",
    "classify_inbox_bucket",
    "decode_inbox_payload",
    "encode_inbox_payload",
    "extract_inbox_work_id",
    "unwrap_inbox_data",
]
