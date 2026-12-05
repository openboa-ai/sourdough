"""Production :8080 recovery & connector mutation helpers (inbox, outbox, patch, OAuth)."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlencode

from sourdough.company.connectors import ConnectorService
from sourdough.company.handlers.common import paginate_items
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import InboxState, WorkItemRecord
from sourdough.foundation.contracts.types import Clock, is_board_principal, normalize_agent_id
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)

OAUTH_STATE_TTL_NS = 600 * 1_000_000_000

AuditFn = Callable[..., None]
EmitFn = Callable[..., Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RecoveryCtx:
    """Shared dependencies for outbox resolution and connector patch helpers."""

    state: StateStore
    connectors: ConnectorService
    clock: Clock
    record_audit: AuditFn
    emit: EmitFn


def list_briefings_rollup(
    state: StateStore,
    *,
    cursor: str | None = None,
    limit: int = 20,
    since_ns: int | None = None,
) -> Mapping[str, Any]:
    """Server-side paginated Executive Briefings projected strictly from work_entries (ADR-44)."""
    with state.begin_read() as ro:
        raw_entries = list(
            ro.collab.list_entries_by_kinds(
                ("status_update", "outcome", "escalation"),
                since_ns=since_ns,
                limit=500,
            )
        )
        roots = [e for e in raw_entries if e.reply_to_entry_id is None]
        work_cache: dict[str, Any] = {}
        filtered: list[tuple[Any, Any, dict[str, Any]]] = []
        for entry in roots:
            work = work_cache.get(entry.work_id)
            if work is None:
                work = ro.collab.get_work_item(entry.work_id)
                work_cache[entry.work_id] = work
            if work is None:
                continue
            try:
                meta = json.loads(entry.meta_json or "{}")
            except json.JSONDecodeError:
                meta = {}
            meta_dict = meta if isinstance(meta, dict) else {}
            audience = meta_dict.get("audience") or (
                "board" if work.kind == "initiative" else "internal"
            )
            if entry.kind == "status_update" and audience != "board":
                continue
            filtered.append((entry, work, meta_dict))

        replies_all = ro.collab.list_entry_replies([e.entry_id for e, _, _ in filtered])
        by_root: dict[int, list[Any]] = {}
        for rep in replies_all:
            if rep.reply_to_entry_id is not None:
                by_root.setdefault(rep.reply_to_entry_id, []).append(rep)

        items: list[dict[str, Any]] = []
        for entry, work, meta_dict in filtered:
            replies = sorted(by_root.get(entry.entry_id, []), key=lambda r: r.created_at_ns)
            items.append(
                {
                    "entry_id": entry.entry_id,
                    "work_id": work.work_id,
                    "work_title": work.title,
                    "work_kind": work.kind,
                    "work_status": work.status,
                    "health": meta_dict.get("health") or work.health,
                    "outcome_status": work.outcome_status,
                    "entry_kind": entry.kind,
                    "author_id": entry.author_id,
                    "body": entry.body,
                    "links": json.loads(entry.links_json or "[]"),
                    "meta": meta_dict,
                    "created_at_ns": entry.created_at_ns,
                    "reply_count": len(replies),
                    "replies": [
                        {
                            "entry_id": r.entry_id,
                            "author_id": r.author_id,
                            "body": r.body,
                            "created_at_ns": r.created_at_ns,
                        }
                        for r in replies
                    ],
                }
            )
    items.sort(key=lambda x: int(x["created_at_ns"]), reverse=True)
    page, nxt = paginate_items(items, cursor=cursor, limit=max(1, min(limit, 100)))
    return {"briefings": page, "next_cursor": nxt}


def list_inbox_items(
    state: StateStore,
    *,
    agent_id: str | None = None,
    state_filter: str | None = None,
    limit: int = 100,
) -> Mapping[str, Any]:
    """List durable inbox items filtered by agent_id and/or state."""
    st_val: InboxState | None = None
    if state_filter is not None and state_filter.strip():
        raw = state_filter.strip()
        if raw == "in_flight":
            raw = "running"
        if raw not in {"queued", "running", "batched", "done", "cancelled", "dead_letter"}:
            raise ValidationFailedError(f"Invalid inbox state '{raw}'.")
        st_val = raw  # type: ignore[assignment]
    clean_aid = normalize_agent_id(agent_id) if agent_id else None
    with state.begin_read() as ro:
        rows = ro.scheduler.list_inbox_items(
            agent_id=clean_aid, state=st_val, limit=max(1, min(limit, 500))
        )
    return {
        "items": [
            {
                "item_id": r.item_id,
                "agent_id": r.agent_id,
                "event_id": r.event_id,
                "topic": r.topic,
                "priority": r.priority,
                "state": r.state,
                "attempt_count": r.attempt_count,
                "next_attempt_at_ns": r.next_attempt_at_ns,
                "shift_id": r.shift_id,
                "last_error": r.last_error,
                "created_at_ns": r.created_at_ns,
                "updated_at_ns": r.updated_at_ns,
            }
            for r in rows
        ]
    }


def retry_inbox_item(
    state: StateStore,
    item_id: str,
    *,
    actor_id: str,
    clock: Clock,
    record_audit: AuditFn,
) -> Mapping[str, Any]:
    """Reset a dead-lettered or delayed inbox item to queued immediately."""
    with state.begin_write() as uow:
        updated = uow.scheduler.retry_inbox_item(item_id, now_ns=clock.now_ns())
        if updated is None:
            raise NotFoundError(f"Inbox item '{item_id}' not found.")
        uow.commit()
    record_audit(
        actor_id=actor_id,
        action="inbox.retry",
        resource=f"inbox:{item_id}",
        reason_code="board_retry",
        metadata={"agent_id": updated.agent_id, "topic": updated.topic},
    )
    return {"item_id": updated.item_id, "agent_id": updated.agent_id, "state": updated.state}


def cancel_inbox_item(
    state: StateStore,
    item_id: str,
    *,
    actor_id: str,
    clock: Clock,
    record_audit: AuditFn,
) -> Mapping[str, Any]:
    """Mark an inbox item cancelled/done so it will not be re-dispatched."""
    with state.begin_write() as uow:
        updated = uow.scheduler.cancel_inbox_item(item_id, now_ns=clock.now_ns())
        if updated is None:
            raise NotFoundError(f"Inbox item '{item_id}' not found.")
        uow.commit()
    record_audit(
        actor_id=actor_id,
        action="inbox.cancel",
        resource=f"inbox:{item_id}",
        reason_code="board_cancel",
        metadata={"agent_id": updated.agent_id, "topic": updated.topic},
    )
    return {"item_id": updated.item_id, "agent_id": updated.agent_id, "state": updated.state}


async def resolve_outbox_item(
    ctx: RecoveryCtx,
    outbox_id: str,
    *,
    outcome: str,
    reason: str,
    actor_id: str,
) -> Mapping[str, Any]:
    """Board terminal resolution for an outcome_unknown connector outbox row."""
    if outcome not in {"succeeded", "failed"}:
        raise ValidationFailedError("Outbox resolution outcome must be 'succeeded' or 'failed'.")
    out_lit: Literal["succeeded", "failed"] = outcome  # type: ignore[assignment]
    now_ns = ctx.clock.now_ns()
    with ctx.state.begin_write() as uow:
        row = uow.connectors.get_outbox(outbox_id)
        if row is None:
            raise NotFoundError(f"Outbox record '{outbox_id}' not found.")
        if row.state != "outcome_unknown":
            raise PreconditionFailedError(
                f"Outbox '{outbox_id}' is in state '{row.state}', not 'outcome_unknown'."
            )
        uow.connectors.update_outbox_state(
            outbox_id,
            state=out_lit,
            updated_at_ns=now_ns,
            receipt_redacted_json=json.dumps(
                {"resolved_by": actor_id, "outcome": outcome, "reason": reason.strip()}
            ),
            error_code=None if outcome == "succeeded" else "board_resolved_failed",
        )
        uow.commit()
    ctx.record_audit(
        actor_id=actor_id,
        action="outbox.resolve",
        resource=f"outbox:{outbox_id}",
        reason_code=f"board_resolved_{outcome}",
        metadata={"connector_id": row.connector_id, "reason": reason.strip()},
    )
    await ctx.emit(
        topic="connector.reconciled",
        actor_id=actor_id,
        resource_ref=f"outbox:{outbox_id}",
        payload={
            "outbox_id": outbox_id,
            "connector_id": row.connector_id,
            "outcome": outcome,
            "manual_resolution": True,
        },
    )
    return {"outbox_id": outbox_id, "state": outcome, "resolved_by": actor_id}


def patch_connector_record(
    ctx: RecoveryCtx,
    name: str,
    payload: Mapping[str, Any],
    *,
    actor_id: str,
) -> Mapping[str, Any]:
    """Atomically update connector config/auth_kind/inbound_mode/call_policy/status."""
    rec = ctx.connectors.patch_connector(name, payload)
    ctx.record_audit(
        actor_id=actor_id,
        action="connector.patch",
        resource=f"connector:{name}",
        reason_code="board_updated",
        metadata={"environment": rec.environment, "status": rec.status},
    )
    return {
        "connector_id": rec.connector_id,
        "name": rec.name,
        "adapter_type": rec.adapter_type,
        "environment": rec.environment,
        "auth_kind": rec.auth_kind,
        "inbound_mode": rec.inbound_mode,
        "status": rec.status,
    }


def _find_oauth_config(connectors: ConnectorService, adapter_type: str) -> dict[str, Any] | None:
    for entry in connectors.list_catalog():
        if entry.get("adapter_type") == adapter_type:
            cfg = entry.get("oauth_config")
            return cfg if isinstance(cfg, dict) else None
    return None


def start_oauth_flow(
    connectors: ConnectorService,
    oauth_states: dict[str, tuple[str, str, int]],
    name: str,
    *,
    clock: Clock,
) -> Mapping[str, Any]:
    """Create PKCE S256 OAuth 2.1 authorization URL & bounded one-time state token."""
    rec = connectors.get_connector(name)
    oauth = _find_oauth_config(connectors, rec.adapter_type)
    if oauth is None:
        raise ValidationFailedError(
            f"Connector '{name}' adapter '{rec.adapter_type}' does not support OAuth 2.1."
        )
    state_tok = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(32)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    if len(oauth_states) >= 64:
        oauth_states.pop(next(iter(oauth_states)), None)
    oauth_states[state_tok] = (name, verifier, clock.now_ns())
    scopes = [str(s) for s in oauth.get("scopes", ())]
    params: dict[str, str] = {"response_type": "code", "state": state_tok}
    if scopes:
        params["scope"] = " ".join(scopes)
    if oauth.get("pkce_required", True):
        params["code_challenge"] = challenge
        params["code_challenge_method"] = "S256"
    sep = "&" if "?" in str(oauth["authorize_url"]) else "?"
    return {
        "name": name,
        "state": state_tok,
        "authorize_url": f"{oauth['authorize_url']}{sep}{urlencode(params)}",
        "token_url": str(oauth["token_url"]),
        "scopes": scopes,
        "pkce_required": bool(oauth.get("pkce_required", True)),
    }


def finish_oauth_callback(
    ctx: RecoveryCtx,
    oauth_states: dict[str, tuple[str, str, int]],
    name: str,
    *,
    code: str,
    state_param: str,
    actor_id: str = "board:owner",
) -> Mapping[str, Any]:
    """Validate PKCE state + 600s TTL and fail closed when token exchange is unavailable."""
    if not code.strip() or not state_param.strip():
        raise ValidationFailedError("OAuth callback requires non-empty 'code' and 'state'.")
    state_key = state_param.strip()
    entry = oauth_states.get(state_key)
    if entry is None or entry[0] != name:
        raise ValidationFailedError("Invalid or expired OAuth state parameter.")
    oauth_states.pop(state_key, None)
    _conn_name, _verifier, created_at_ns = entry
    if (ctx.clock.now_ns() - created_at_ns) > OAUTH_STATE_TTL_NS:
        raise ValidationFailedError("Invalid or expired OAuth state parameter.")
    rec = ctx.connectors.get_connector(name)
    ctx.record_audit(
        actor_id=actor_id,
        action="connector.oauth_callback",
        resource=f"connector:{name}",
        reason_code="oauth_state_verified",
        metadata={"adapter_type": rec.adapter_type, "token_exchange_configured": False},
    )
    raise PreconditionFailedError(
        f"OAuth PKCE state verified for connector '{name}', "
        "but server-side token exchange is not configured.",
        hint=(
            "Store the provider OAuth token in SecretStore and patch the connector's "
            "'secret_ref' instead of relying on unconfigured token exchange."
        ),
    )


def is_board_escalated_work(item: WorkItemRecord, known_agent_ids: set[str]) -> bool:
    """Strict REQ-UI-02 filter separating Board escalations from peer agent reviews."""
    if item.status != "in_review":
        return False
    rev = (item.reviewer_id or "").strip()
    if not rev or is_board_principal(rev):
        return True
    return not (rev.startswith("agent:") or rev in known_agent_ids)


def extract_work_branch(links_json: str) -> str | None:
    try:
        raw = json.loads(links_json or "[]")
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, list):
        return None
    for entry in raw:
        if not isinstance(entry, str):
            continue
        clean = entry.strip().removeprefix("branch:")
        if clean.startswith("work/"):
            return clean
    return None
