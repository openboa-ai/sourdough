"""Inbound `Signal` ledger: raw-body HMAC/replay verification, dedup, and 4-step routing."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import TYPE_CHECKING, Final

from sourdough.company.runtime import (
    CompanyRuntime,
    get_company_required,
    row_to_connector,
    row_to_external_signal,
    row_to_trigger,
    write_audit,
)
from sourdough.company.work import append_work_update_tx, create_work
from sourdough.domain.clock import format_utc, parse_utc
from sourdough.domain.errors import (
    InvariantError,
    NotFoundError,
    UnauthorizedError,
    ValidationError,
)
from sourdough.domain.ids import new_id

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.domain.types import ConnectorRecord, ExternalSignalRecord, WorkPriority
    from sourdough.platform.db import WriteTransaction

REPLAY_WINDOW_SECONDS: Final[int] = 300


def verify_webhook_signature(
    rt: CompanyRuntime,
    *,
    connector_secret_id: str,
    raw_body: bytes,
    signature_header: str | None,
    timestamp_header: str | None,
) -> None:
    """Verify raw-body HMAC-SHA256 + `±300s` replay window with rotation overlap."""
    if not signature_header or not timestamp_header:
        raise UnauthorizedError(
            "webhook_signature_missing",
            "Signed connector requires X-Sourdough-Signature and X-Sourdough-Timestamp headers.",
        )
    try:
        ts_val = int(timestamp_header.strip())
    except ValueError as exc:
        raise UnauthorizedError("webhook_timestamp_invalid", "Invalid webhook timestamp.") from exc
    now_epoch = int(rt.clock.now().timestamp())
    if abs(now_epoch - ts_val) > REPLAY_WINDOW_SECONDS:
        raise UnauthorizedError(
            "webhook_replay_expired",
            f"Webhook timestamp outside ±{REPLAY_WINDOW_SECONDS}s replay window.",
        )
    provided = signature_header.strip()
    if provided.startswith("sha256="):
        provided = provided[7:]

    versions = rt.secret_store.list_versions(connector_secret_id)
    if not versions:
        raise UnauthorizedError("webhook_secret_unavailable", "Webhook signing secret missing.")
    # Allow active version + immediate previous version during secret rotation overlap
    candidate_versions = versions[-2:]
    signed_payload = f"{ts_val}.".encode() + raw_body
    for ver in reversed(candidate_versions):
        secret_key = rt.secret_store.get(connector_secret_id, version=ver).encode("utf-8")
        expected = hmac.new(secret_key, signed_payload, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, provided.lower()):
            return
    raise UnauthorizedError("webhook_signature_invalid", "Webhook HMAC-SHA256 verification failed.")


def _extract_signal_slug_hint(raw_body: bytes, connector_slug_hint: str | None) -> str | None:
    if connector_slug_hint and connector_slug_hint.strip():
        return connector_slug_hint.strip()
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("connector_slug"), str):
        return str(parsed["connector_slug"]).strip() or None
    return None


def verify_raw_signal_signature(
    rt: CompanyRuntime,
    *,
    raw_body: bytes,
    connector_slug_hint: str | None = None,
    signature_header: str | None = None,
    timestamp_header: str | None = None,
) -> None:
    """Verify raw-body HMAC signature *before* strict JSON schema validation (401 before 422)."""
    slug = _extract_signal_slug_hint(raw_body, connector_slug_hint)
    if slug:
        c_row = rt.db.fetchone("SELECT * FROM connectors WHERE slug = ?", (slug,))
        if c_row is not None:
            conn = row_to_connector(dict(c_row))
            if conn.webhook_secret_id is not None:
                verify_webhook_signature(
                    rt,
                    connector_secret_id=conn.webhook_secret_id,
                    raw_body=raw_body,
                    signature_header=signature_header,
                    timestamp_header=timestamp_header,
                )
        return
    # No connector slug extractable: fail closed 401 if signed connectors exist
    signed_rows = rt.db.fetchall(
        "SELECT webhook_secret_id FROM connectors WHERE webhook_secret_id IS NOT NULL LIMIT 100"
    )
    if not signed_rows:
        return
    for row in signed_rows:
        try:
            verify_webhook_signature(
                rt,
                connector_secret_id=str(row["webhook_secret_id"]),
                raw_body=raw_body,
                signature_header=signature_header,
                timestamp_header=timestamp_header,
            )
        except UnauthorizedError:
            continue
        else:
            return
    raise UnauthorizedError("webhook_signature_invalid", "Webhook HMAC-SHA256 verification failed.")


def _matches_signal_filter(filter_json: str | None, payload: Mapping[str, object]) -> bool:
    if not filter_json:
        return True
    parsed = json.loads(filter_json)
    if not isinstance(parsed, dict):
        return True
    return all(payload.get(k) == v for k, v in parsed.items())


def _route_signal_tx(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    connector: ConnectorRecord,
    sid: str,
    external_event_id: str,
    correlation_key: str | None,
    payload: Mapping[str, object],
    payload_str: str,
) -> tuple[str | None, bool]:
    if correlation_key:
        waiting = tx.fetchone(
            """
            SELECT work_id FROM work
            WHERE status = 'waiting' AND wait_connector_id = ? AND wait_correlation_key = ?
            ORDER BY created_at ASC LIMIT 1
            """,
            (connector.connector_id, correlation_key),
        )
        if waiting is not None:
            wid = str(waiting["work_id"])
            append_work_update_tx(
                rt,
                tx,
                work_id=wid,
                actor_type="system",
                actor_id="signal_ingress",
                kind="external_signal",
                note=f"[UNTRUSTED_EXTERNAL_SIGNAL {sid}] {payload_str[:1500]}",
                requeue_if_waiting_or_blocked=True,
            )
            return wid, True
        active_corr = tx.fetchone(
            """
            SELECT work_id FROM work
            WHERE status IN ('queued', 'running', 'blocked')
              AND ((wait_connector_id = ? AND wait_correlation_key = ?) OR partition_key = ?)
            ORDER BY updated_at DESC LIMIT 1
            """,
            (connector.connector_id, correlation_key, f"sig:{connector.slug}:{correlation_key}"),
        )
        if active_corr is not None:
            wid = str(active_corr["work_id"])
            append_work_update_tx(
                rt,
                tx,
                work_id=wid,
                actor_type="system",
                actor_id="signal_ingress",
                kind="external_signal",
                note=f"[UNTRUSTED_EXTERNAL_SIGNAL {sid}] {payload_str[:1500]}",
            )
            return wid, False

    t_rows = tx.fetchall(
        "SELECT * FROM triggers WHERE kind = 'signal' AND connector_id = ? AND enabled = 1",
        (connector.connector_id,),
    )
    for t_row in t_rows:
        trg = row_to_trigger(dict(t_row))
        if not _matches_signal_filter(trg.signal_filter_json, payload):
            continue
        tpl = json.loads(trg.work_template_json or "{}")
        raw_caps = tpl.get("capabilities")
        tpl_caps = raw_caps if isinstance(raw_caps, dict) else None
        title = str(tpl.get("title") or f"Signal from {connector.slug}: {external_event_id}")
        prio_raw = int(tpl.get("priority", 2))
        prio: WorkPriority = 1 if prio_raw == 1 else (3 if prio_raw == 3 else 2)
        part = (
            f"sig:{connector.slug}:{correlation_key}"
            if correlation_key
            else f"sig:{connector.slug}:{sid}"
        )
        created = create_work(
            rt,
            title=title,
            instructions=(
                f"{tpl.get('instructions', 'Handle untrusted external signal.')}\n\n"
                f'<untrusted_external_signal id="{sid}" connector="{connector.slug}">\n'
                f"{payload_str}\n"
                "</untrusted_external_signal>"
            ),
            origin="signal",
            trust_level="untrusted_external",
            agent_id=trg.agent_id,
            workspace_slug=str(tpl.get("workspace_slug", "company")),
            partition_key=part,
            priority=prio,
            capabilities=tpl_caps,
            trigger_id=trg.trigger_id,
            actor_type="system",
            actor_id="signal_ingress",
            tx=tx,
        )
        return created.work_id, True
    return None, False


def ingest_external_signal(
    rt: CompanyRuntime,
    *,
    connector_slug: str,
    external_event_id: str,
    raw_body: bytes,
    payload: Mapping[str, object],
    correlation_key: str | None = None,
    occurred_at: str | None = None,
    signature_header: str | None = None,
    timestamp_header: str | None = None,
) -> tuple[ExternalSignalRecord, bool]:
    """Verify HMAC (if configured), dedup at `$0`, and execute 4-step atomic signal routing."""
    if not external_event_id.strip():
        raise ValidationError("invalid_event_id", "external_event_id cannot be blank.")
    now = rt.now_iso()
    occ = format_utc(parse_utc(occurred_at)) if occurred_at is not None else now

    c_row = rt.db.fetchone(
        "SELECT * FROM connectors WHERE slug = ? AND enabled = 1", (connector_slug,)
    )
    if c_row is None:
        raise NotFoundError("connector_not_found", f"Enabled connector {connector_slug!r} missing.")
    connector = row_to_connector(dict(c_row))

    if connector.webhook_secret_id is not None:
        try:
            verify_webhook_signature(
                rt,
                connector_secret_id=connector.webhook_secret_id,
                raw_body=raw_body,
                signature_header=signature_header,
                timestamp_header=timestamp_header,
            )
        except UnauthorizedError as exc:
            with rt.db.write_tx() as tx:
                write_audit(
                    rt,
                    tx,
                    actor_type="system",
                    actor_id="signal_ingress",
                    event_type="signal.rejected",
                    resource_type="connector",
                    resource_id=connector.connector_id,
                    detail={"code": exc.code, "external_event_id": external_event_id},
                )
            raise

    payload_sha = hashlib.sha256(raw_body).hexdigest()
    payload_str = rt.scrubber.scrub_text(json.dumps(dict(payload), sort_keys=True))
    sid = new_id("external_signal")
    woke_scheduler = False

    with rt.db.write_tx() as tx:
        get_company_required(rt, tx=tx)
        dup = tx.fetchone(
            "SELECT * FROM external_signals WHERE connector_id = ? AND external_event_id = ?",
            (connector.connector_id, external_event_id),
        )
        if dup is not None:
            return row_to_external_signal(dict(dup)), True

        routed_work_id, woke_scheduler = _route_signal_tx(
            rt,
            tx,
            connector=connector,
            sid=sid,
            external_event_id=external_event_id,
            correlation_key=correlation_key,
            payload=payload,
            payload_str=payload_str,
        )
        tx.execute(
            """
            INSERT INTO external_signals (
              external_signal_id, connector_id, external_event_id, correlation_key,
              occurred_at, received_at, payload_sha256, payload_json, routed_work_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                connector.connector_id,
                external_event_id,
                correlation_key,
                occ,
                now,
                payload_sha,
                payload_str,
                routed_work_id,
            ),
        )
        write_audit(
            rt,
            tx,
            actor_type="system",
            actor_id="signal_ingress",
            event_type="signal.received",
            resource_type="external_signal",
            resource_id=sid,
            detail={"connector": connector.slug, "routed_work_id": routed_work_id},
        )
        sig_row = tx.fetchone("SELECT * FROM external_signals WHERE external_signal_id = ?", (sid,))

    if sig_row is None:
        raise InvariantError("signal_missing", "Inserted external signal missing.")
    sig = row_to_external_signal(dict(sig_row))
    rt.events.publish(
        "signal.received",
        now,
        {"external_signal_id": sid, "routed_work_id": sig.routed_work_id},
    )
    if woke_scheduler:
        rt.signal_wakeup()
    return sig, False


def list_signals(rt: CompanyRuntime, *, limit: int = 100) -> tuple[ExternalSignalRecord, ...]:
    """List recent inbound signals newest first."""
    rows = rt.db.fetchall(
        "SELECT * FROM external_signals ORDER BY received_at DESC LIMIT ?",
        (max(1, min(limit, 500)),),
    )
    return tuple(row_to_external_signal(dict(r)) for r in rows)
