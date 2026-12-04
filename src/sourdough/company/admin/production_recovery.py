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

from sourdough.company.connectors import ConnectorService, RegisterConnectorInput
from sourdough.company.handlers.common import paginate_items
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    ConnectorAuthKind,
    ConnectorEnv,
    ConnectorInboundMode,
    ConnectorRecord,
    InboxState,
    WorkItemRecord,
)
from sourdough.foundation.contracts.types import Clock
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)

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
    clean_aid = agent_id.removeprefix("agent:") if agent_id else None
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
    """Non-destructively update connector config/auth_kind/inbound_mode/call_policy/status."""
    existing = ctx.connectors.get_connector(name)
    env_raw = str(payload.get("environment") or existing.environment).strip()
    if env_raw not in {"sandbox", "test", "live"}:
        raise ValidationFailedError(f"Invalid connector environment '{env_raw}'.")
    auth_raw = str(payload.get("auth_kind") or existing.auth_kind).strip()
    if auth_raw not in {"none", "bearer", "oauth2"}:
        raise ValidationFailedError(f"Invalid connector auth_kind '{auth_raw}'.")
    in_raw = str(payload.get("inbound_mode") or existing.inbound_mode).strip()
    if in_raw not in {"none", "webhook", "transport"}:
        raise ValidationFailedError(f"Invalid connector inbound_mode '{in_raw}'.")
    status_raw = str(payload.get("status") or existing.status).strip()
    if status_raw not in {"active", "disabled"}:
        raise ValidationFailedError(f"Invalid connector status '{status_raw}'.")
    merged_cfg = (
        dict(payload["config"])
        if isinstance(payload.get("config"), Mapping)
        else json.loads(existing.config_json or "{}")
    )
    merged_policy = (
        dict(payload["call_policy"])
        if isinstance(payload.get("call_policy"), Mapping)
        else json.loads(existing.call_policy_json or "{}")
    )
    secret_ref = (
        (str(payload["secret_ref"]) if payload["secret_ref"] else None)
        if "secret_ref" in payload
        else existing.secret_ref
    )
    webhook_secret_ref = (
        (str(payload["webhook_secret_ref"]) if payload["webhook_secret_ref"] else None)
        if "webhook_secret_ref" in payload
        else existing.webhook_secret_ref
    )
    env: ConnectorEnv = env_raw  # type: ignore[assignment]
    auth_kind: ConnectorAuthKind = auth_raw  # type: ignore[assignment]
    inbound_mode: ConnectorInboundMode = in_raw  # type: ignore[assignment]
    rec = ctx.connectors.register_connector(
        RegisterConnectorInput(
            name=existing.name,
            adapter_type=existing.adapter_type,
            environment=env,
            config=merged_cfg,
            auth_kind=auth_kind,
            inbound_mode=inbound_mode,
            secret_ref=secret_ref,
            webhook_secret_ref=webhook_secret_ref,
            call_policy=merged_policy,
        )
    )
    if status_raw != rec.status:
        with ctx.state.begin_write() as uow:
            uow.connectors.upsert_connector(
                ConnectorRecord(
                    connector_id=rec.connector_id,
                    name=rec.name,
                    adapter_type=rec.adapter_type,
                    environment=rec.environment,
                    config_json=rec.config_json,
                    auth_kind=rec.auth_kind,
                    inbound_mode=rec.inbound_mode,
                    call_policy_json=rec.call_policy_json,
                    status="disabled" if status_raw == "disabled" else "active",
                    created_at_ns=rec.created_at_ns,
                    updated_at_ns=ctx.clock.now_ns(),
                    secret_ref=rec.secret_ref,
                    webhook_secret_ref=rec.webhook_secret_ref,
                )
            )
            uow.commit()
    ctx.record_audit(
        actor_id=actor_id,
        action="connector.patch",
        resource=f"connector:{name}",
        reason_code="board_updated",
        metadata={"environment": env_raw, "status": status_raw},
    )
    return {
        "connector_id": rec.connector_id,
        "name": rec.name,
        "adapter_type": rec.adapter_type,
        "environment": env_raw,
        "auth_kind": auth_raw,
        "inbound_mode": in_raw,
        "status": status_raw,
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
    connectors: ConnectorService,
    oauth_states: dict[str, tuple[str, str, int]],
    name: str,
    *,
    code: str,
    state_param: str,
    record_audit: AuditFn,
) -> Mapping[str, Any]:
    """Validate and consume one-time OAuth 2.1 state parameter and audit completion."""
    if not code.strip() or not state_param.strip():
        raise ValidationFailedError("OAuth callback requires non-empty 'code' and 'state'.")
    entry = oauth_states.pop(state_param.strip(), None)
    if entry is None or entry[0] != name:
        raise ValidationFailedError("Invalid or expired OAuth state parameter.")
    rec = connectors.get_connector(name)
    oauth = _find_oauth_config(connectors, rec.adapter_type)
    record_audit(
        actor_id="board:owner",
        action="connector.oauth_callback",
        resource=f"connector:{name}",
        reason_code="oauth_state_verified",
        metadata={"adapter_type": rec.adapter_type},
    )
    return {
        "name": name,
        "connected": True,
        "state_verified": True,
        "token_url": str(oauth["token_url"]) if oauth else None,
    }


def is_board_escalated_work(item: WorkItemRecord, known_agent_ids: set[str]) -> bool:
    """Strict REQ-UI-02 filter separating Board escalations from peer agent reviews."""
    if item.status != "in_review":
        return False
    rev = (item.reviewer_id or "").strip()
    if not rev or rev == "board" or rev.startswith("board:"):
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
