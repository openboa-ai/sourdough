"""Primitive 5: Interaction (channel, message, request, artifact).

Implements board/project/direct channels, Copy-on-Publish artifacts with owner_epoch
CAS custody, and unified Requests (peer_request with DFS cycle detection & hop limit,
handoff without grant transfer, JIT permission grants, and strict board_approval).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import AuthorizationRefused, ConflictRefused, DomainRefused
from .access import evaluate_grant, get_principal, issue_grant, list_principals
from .queue import wake_waiting_envelopes
from .triggers import publish_event

MAX_REQUEST_HOP_COUNT = 6
COMPANY_CHARTER_ARTIFACT_ID = "company-charter"
_DESK_PATH_RE = re.compile(r"/[^\s\"']*/\.desk/[^\s\"']*")


def _scrub_artifact_text(
    text: str,
    scrub_fn: Callable[[str], str] | None = None,
) -> str:
    cleaned = _DESK_PATH_RE.sub("[DESK_PATH_REDACTED]", text)
    if scrub_fn is not None:
        cleaned = scrub_fn(cleaned)
    return cleaned


# ============================================================================
# CHANNELS & MESSAGES
# ============================================================================


def ensure_channel(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    channel_id: str,
    kind: str,
    name: str,
    created_by: str,
    visibility: str = "company",
    members: Sequence[str] = (),
    now_ns: int | None = None,
) -> dict[str, Any]:
    if kind not in ("board", "project", "direct"):
        raise DomainRefused(f"Unsupported channel kind: {kind!r}")
    if visibility not in ("company", "members"):
        raise DomainRefused(f"Unsupported channel visibility: {visibility!r}")
    existing = conn.execute(
        "SELECT * FROM channel WHERE company_id = ? AND channel_id = ?",
        (company_id, channel_id),
    ).fetchone()
    if existing is not None:
        out = dict(existing)
        out["members"] = json.loads(out.get("members_json") or "[]")
        return out
    ts = now_ns if now_ns is not None else time_ns()
    conn.execute(
        """INSERT INTO channel (
               channel_id, company_id, kind, name, visibility, members_json,
               created_by, created_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            channel_id.strip(),
            company_id,
            kind,
            name.strip(),
            visibility,
            json.dumps(list(members), separators=(",", ":")),
            created_by,
            ts,
        ),
    )
    row = conn.execute(
        "SELECT * FROM channel WHERE company_id = ? AND channel_id = ?",
        (company_id, channel_id.strip()),
    ).fetchone()
    out = dict(row)
    out["members"] = json.loads(out.get("members_json") or "[]")
    return out


def list_channels(conn: sqlite3.Connection, company_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM channel WHERE company_id = ? ORDER BY created_at_ns ASC, channel_id ASC",
        (company_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["members"] = json.loads(item.get("members_json") or "[]")
        out.append(item)
    return out


def post_message(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    channel_id: str,
    sender_id: str,
    body: str,
    reply_to_id: str | None = None,
    artifact_id: str | None = None,
    correlation_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    clean_body = (body or "").strip()
    if not clean_body:
        raise DomainRefused("Message body must be non-empty")
    ch = conn.execute(
        "SELECT * FROM channel WHERE company_id = ? AND channel_id = ?",
        (company_id, channel_id),
    ).fetchone()
    if ch is None:
        raise DomainRefused(f"Channel not found: {channel_id}")

    kind = str(ch["kind"])
    wake_policy = "default" if kind == "board" else "notify_only"
    mid = f"msg-{uuid4().hex[:12]}"
    ts = now_ns if now_ns is not None else time_ns()
    conn.execute(
        """INSERT INTO message (
               message_id, company_id, channel_id, sender_id, reply_to_id,
               body, artifact_id, wake_policy, created_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            mid,
            company_id,
            channel_id,
            sender_id,
            reply_to_id,
            clean_body,
            artifact_id,
            wake_policy,
            ts,
        ),
    )

    topic = "board:message" if kind == "board" else "interaction:channel_message"
    publish_event(
        conn,
        company_id,
        topic=topic,
        producer_domain="core",
        producer_actor_id=sender_id,
        resource_ref=f"channel:{channel_id}",
        correlation_id=correlation_id or f"msg-{mid}",
        payload={
            "message_id": mid,
            "channel_id": channel_id,
            "channel_kind": kind,
            "sender_id": sender_id,
            "wake_policy": wake_policy,
            "body_preview": clean_body[:240],
            "artifact_id": artifact_id,
        },
        occurred_at_ns=ts,
    )

    row = conn.execute(
        "SELECT * FROM message WHERE company_id = ? AND message_id = ?",
        (company_id, mid),
    ).fetchone()
    return dict(row)


def list_messages(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    channel_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    if channel_id is not None:
        rows = conn.execute(
            """SELECT * FROM message
                WHERE company_id = ? AND channel_id = ?
                ORDER BY created_at_ns ASC, message_id ASC
                LIMIT ?""",
            (company_id, channel_id, max(1, min(500, int(limit)))),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT * FROM message
                WHERE company_id = ?
                ORDER BY created_at_ns ASC, message_id ASC
                LIMIT ?""",
            (company_id, max(1, min(500, int(limit)))),
        ).fetchall()
    return [dict(r) for r in rows]


# ============================================================================
# ARTIFACTS (Copy-on-Publish & owner_epoch CAS custody)
# ============================================================================


def publish_artifact(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    author_id: str,
    title: str,
    kind: str,
    content: str,
    channel_id: str | None = None,
    visibility: str = "project",
    published_from_desk_hash: str | None = None,
    artifact_dir: Path | None = None,
    scrub_fn: Callable[[str], str] | None = None,
    artifact_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    if kind not in ("document", "code", "dataset", "skill", "report"):
        raise DomainRefused(f"Unsupported artifact kind: {kind!r}")
    if visibility not in ("company", "project", "board"):
        raise DomainRefused(f"Unsupported artifact visibility: {visibility!r}")
    clean_title = (title or "").strip()
    if not clean_title or not isinstance(content, str):
        raise DomainRefused("Artifact title and string content are required")

    scrubbed = _scrub_artifact_text(content, scrub_fn=scrub_fn)
    encoded = scrubbed.encode("utf-8")
    digest = sha256(encoded).hexdigest()
    aid = (artifact_id or f"art-{uuid4().hex[:12]}").strip()
    ts = now_ns if now_ns is not None else time_ns()

    if artifact_dir is not None:
        target_dir = artifact_dir.absolute()
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        blob_path = target_dir / f"{aid}.txt"
        tmp_path = target_dir / f".{aid}.tmp.{os.getpid()}"
        tmp_path.write_text(scrubbed, encoding="utf-8")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, blob_path)
        content_ref = f"file:{blob_path.name}"
    else:
        content_ref = f"inline:{scrubbed}"

    conn.execute(
        """INSERT INTO artifact (
               artifact_id, company_id, channel_id, author_id, custodian_id,
               title, kind, revision, visibility, content_ref, content_sha256,
               owner_epoch, published_from_desk_hash, created_at_ns, updated_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 1, ?, ?, ?)""",
        (
            aid,
            company_id,
            channel_id,
            author_id,
            author_id,
            clean_title,
            kind,
            visibility,
            content_ref,
            digest,
            published_from_desk_hash,
            ts,
            ts,
        ),
    )
    row = conn.execute(
        "SELECT * FROM artifact WHERE company_id = ? AND artifact_id = ?",
        (company_id, aid),
    ).fetchone()
    return dict(row)


def get_artifact(
    conn: sqlite3.Connection,
    company_id: str,
    artifact_id: str,
    *,
    artifact_dir: Path | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM artifact WHERE company_id = ? AND artifact_id = ?",
        (company_id, artifact_id),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Artifact not found: {artifact_id}")
    out = dict(row)
    ref = str(out["content_ref"])
    if ref.startswith("inline:"):
        out["content"] = ref[len("inline:") :]
    elif ref.startswith("file:") and artifact_dir is not None:
        fname = ref[len("file:") :]
        blob = artifact_dir.absolute() / fname
        out["content"] = blob.read_text(encoding="utf-8") if blob.is_file() else ""
    else:
        out["content"] = ""
    return out


def read_company_charter(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    artifact_dir: Path | None = None,
) -> str:
    """Return the company's latest Charter text from the company-charter artifact, or empty string."""
    row = conn.execute(
        "SELECT * FROM artifact WHERE company_id = ? AND artifact_id = ?",
        (company_id, COMPANY_CHARTER_ARTIFACT_ID),
    ).fetchone()
    if row is None:
        return ""
    ref = str(row["content_ref"] or "")
    if ref.startswith("inline:"):
        return ref[len("inline:") :]
    if ref.startswith("file:") and artifact_dir is not None:
        blob_path = artifact_dir.absolute() / ref[len("file:") :]
        if blob_path.is_file() and not blob_path.is_symlink():
            return blob_path.read_text(encoding="utf-8")
    return ""


def list_artifacts(conn: sqlite3.Connection, company_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM artifact WHERE company_id = ? ORDER BY updated_at_ns DESC, artifact_id ASC",
        (company_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def transfer_artifacts_on_retirement(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    retired_principal_id: str,
    new_custodian_id: str,
    now_ns: int | None = None,
) -> int:
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE artifact
              SET custodian_id = ?,
                  owner_epoch = owner_epoch + 1,
                  updated_at_ns = ?
            WHERE company_id = ? AND custodian_id = ?""",
        (new_custodian_id, ts, company_id, retired_principal_id),
    )
    return int(cur.rowcount)


# ============================================================================
# UNIFIED REQUESTS (peer_request, handoff, permission, board_approval)
# ============================================================================


def _would_create_peer_cycle(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    requester_id: str,
    target_principal_id: str,
) -> bool:
    """Return True iff adding requester_id -> target_principal_id closes a mutual-wait cycle."""
    if requester_id == target_principal_id:
        return True
    rows = conn.execute(
        """SELECT requester_id, target_principal_id
             FROM request
            WHERE company_id = ?
              AND request_kind = 'peer_request'
              AND status = 'open'
              AND target_principal_id IS NOT NULL""",
        (company_id,),
    ).fetchall()
    adjacency: dict[str, list[str]] = {}
    for row in rows:
        src = str(row["requester_id"])
        dst = str(row["target_principal_id"])
        adjacency.setdefault(src, []).append(dst)

    visited: set[str] = set()
    queue: deque[str] = deque([target_principal_id])
    while queue:
        node = queue.popleft()
        if node == requester_id:
            return True
        if node in visited:
            continue
        visited.add(node)
        for nxt in adjacency.get(node, ()):
            if nxt not in visited:
                queue.append(nxt)
    return False


def _resolve_board_principal(conn: sqlite3.Connection, company_id: str) -> str:
    boards = list_principals(conn, company_id, kind="board", status="active")
    if not boards:
        raise DomainRefused("No active Board principal exists in company")
    return str(boards[0]["principal_id"])


def _resolve_permission_approver(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    requester_id: str,
    action_pattern: str,
    resource_pattern: str,
    explicit_target: str | None,
    now_ns: int,
) -> tuple[str, str]:
    """Return (resolved_request_kind, resolved_target_principal_id) for permission requests."""
    if explicit_target:
        target = get_principal(conn, company_id, explicit_target)
        if target["status"] != "active":
            raise DomainRefused(f"Target approver is not active: {explicit_target}")
        if target["kind"] == "board":
            return ("board_approval", explicit_target)
        if evaluate_grant(
            conn,
            company_id,
            explicit_target,
            "request.decide",
            "request:permission",
            now_ns=now_ns,
        ) and evaluate_grant(
            conn,
            company_id,
            explicit_target,
            action_pattern,
            resource_pattern,
            now_ns=now_ns,
        ):
            return ("permission", explicit_target)

    # Walk up requester's manager chain first.
    requester = get_principal(conn, company_id, requester_id)
    cursor_mgr = requester.get("manager_id")
    seen: set[str] = {requester_id}
    while cursor_mgr and str(cursor_mgr) not in seen:
        mgr_id = str(cursor_mgr)
        seen.add(mgr_id)
        mgr = get_principal(conn, company_id, mgr_id)
        if mgr["status"] == "active":
            if mgr["kind"] == "board":
                return ("board_approval", mgr_id)
            if evaluate_grant(
                conn,
                company_id,
                mgr_id,
                "request.decide",
                "request:permission",
                now_ns=now_ns,
            ) and evaluate_grant(
                conn,
                company_id,
                mgr_id,
                action_pattern,
                resource_pattern,
                now_ns=now_ns,
            ):
                return ("permission", mgr_id)
        cursor_mgr = mgr.get("manager_id")

    # Otherwise escalate to Board approval.
    return ("board_approval", _resolve_board_principal(conn, company_id))


def create_request(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    request_kind: str,
    requester_id: str,
    target_principal_id: str | None = None,
    channel_id: str | None = None,
    artifact_id: str | None = None,
    payload: Mapping[str, Any] | None = None,
    hop_count: int = 0,
    expires_at_ns: int | None = None,
    correlation_id: str | None = None,
    request_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    if request_kind not in ("peer_request", "handoff", "permission", "board_approval"):
        raise DomainRefused(f"Unsupported request_kind: {request_kind!r}")
    ts = now_ns if now_ns is not None else time_ns()
    data = dict(payload or {})
    effective_kind = request_kind
    resolved_target = target_principal_id

    if request_kind == "peer_request":
        if not resolved_target:
            raise DomainRefused("peer_request requires target_principal_id")
        if int(hop_count) > MAX_REQUEST_HOP_COUNT:
            raise DomainRefused(
                f"peer_request hop_count exceeds limit ({MAX_REQUEST_HOP_COUNT})"
            )
        if _would_create_peer_cycle(
            conn,
            company_id,
            requester_id=requester_id,
            target_principal_id=resolved_target,
        ):
            raise DomainRefused("peer_request refused: mutual-wait cycle detected")
    elif request_kind == "handoff":
        if not resolved_target or not artifact_id:
            raise DomainRefused("handoff requires target_principal_id and artifact_id")
        art = get_artifact(conn, company_id, artifact_id)
        data["expected_owner_epoch"] = int(art["owner_epoch"])
    elif request_kind == "permission":
        act_pat = str(data.get("action_pattern") or "").strip()
        res_pat = str(data.get("resource_pattern") or "*").strip() or "*"
        if not act_pat:
            raise DomainRefused("permission request requires payload.action_pattern")
        data["action_pattern"] = act_pat
        data["resource_pattern"] = res_pat
        effective_kind, resolved_target = _resolve_permission_approver(
            conn,
            company_id,
            requester_id=requester_id,
            action_pattern=act_pat,
            resource_pattern=res_pat,
            explicit_target=resolved_target,
            now_ns=ts,
        )
    elif request_kind == "board_approval":
        resolved_target = _resolve_board_principal(conn, company_id)

    rid = (request_id or f"req-{uuid4().hex[:12]}").strip()
    conn.execute(
        """INSERT INTO request (
               request_id, company_id, request_kind, requester_id,
               target_principal_id, channel_id, artifact_id, status, revision,
               hop_count, payload_json, resolution_json, decided_by,
               expires_at_ns, created_at_ns, updated_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', 1, ?, ?, NULL, NULL, ?, ?, ?)""",
        (
            rid,
            company_id,
            effective_kind,
            requester_id,
            resolved_target,
            channel_id,
            artifact_id,
            max(0, int(hop_count)),
            json.dumps(data, sort_keys=True, separators=(",", ":")),
            expires_at_ns,
            ts,
            ts,
        ),
    )

    topic = (
        "interaction:handoff_opened"
        if effective_kind == "handoff"
        else "interaction:request_opened"
    )
    publish_event(
        conn,
        company_id,
        topic=topic,
        producer_domain="core",
        producer_actor_id=requester_id,
        resource_ref=f"request:{rid}",
        correlation_id=correlation_id or f"req-{rid}",
        payload={
            "request_id": rid,
            "request_kind": effective_kind,
            "requester_id": requester_id,
            "target_principal_id": resolved_target,
            "artifact_id": artifact_id,
            "revision": 1,
        },
        occurred_at_ns=ts,
    )
    return get_request(conn, company_id, rid)


def decide_request(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    request_id: str,
    expected_revision: int,
    decider_id: str,
    decision: str,
    resolution: Mapping[str, Any] | None = None,
    ttl_seconds: int | None = None,
    correlation_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Atomically decide an open Request with strict expected_revision CAS and side effects."""
    decision_map = {
        "accept": "accepted",
        "accepted": "accepted",
        "approve": "accepted",
        "answer": "answered",
        "answered": "answered",
        "decline": "declined",
        "declined": "declined",
        "reject": "declined",
        "withdraw": "withdrawn",
        "withdrawn": "withdrawn",
        "cancel": "cancelled",
        "cancelled": "cancelled",
    }
    new_status = decision_map.get((decision or "").strip().lower())
    if new_status is None:
        raise DomainRefused(f"Unsupported request decision: {decision!r}")

    req = get_request(conn, company_id, request_id)
    if req["status"] != "open":
        raise ConflictRefused(
            f"Request {request_id} is already finalized ({req['status']})"
        )
    if int(req["revision"]) != int(expected_revision):
        raise ConflictRefused(
            f"Request {request_id} revision mismatch: expected {expected_revision}, got {req['revision']}"
        )

    decider = get_principal(conn, company_id, decider_id)
    if decider["status"] != "active":
        raise AuthorizationRefused(f"Decider principal is not active: {decider_id}")

    kind = str(req["request_kind"])
    is_requester = decider_id == str(req["requester_id"])
    is_target = decider_id == str(req["target_principal_id"] or "")
    is_board = decider["kind"] == "board"

    if new_status in ("withdrawn", "cancelled"):
        if not (is_requester or is_board):
            raise AuthorizationRefused(
                "Only the requester or Board may withdraw/cancel a request"
            )
    elif kind == "board_approval":
        if not is_board:
            raise AuthorizationRefused(
                "Only a Board principal may decide a board_approval request"
            )
    elif kind == "permission":
        if not (is_target or is_board):
            raise AuthorizationRefused(
                "Only the designated approver or Board may decide a permission request"
            )
    else:
        if not (is_target or is_board):
            raise AuthorizationRefused(
                "Only the target principal or Board may decide this request"
            )

    ts = now_ns if now_ns is not None else time_ns()
    res_data = dict(resolution or {})
    req_payload = req["payload"]

    if new_status == "accepted":
        if kind == "handoff":
            art_id = req.get("artifact_id")
            expected_epoch = req_payload.get("expected_owner_epoch")
            if not art_id or expected_epoch is None:
                raise DomainRefused(
                    "Handoff request missing artifact_id or owner_epoch"
                )
            cur = conn.execute(
                """UPDATE artifact
                      SET custodian_id = ?,
                          owner_epoch = owner_epoch + 1,
                          updated_at_ns = ?
                    WHERE company_id = ?
                      AND artifact_id = ?
                      AND owner_epoch = ?""",
                (
                    str(req["target_principal_id"]),
                    ts,
                    company_id,
                    str(art_id),
                    int(expected_epoch),
                ),
            )
            if cur.rowcount != 1:
                raise ConflictRefused(
                    f"Artifact {art_id} owner_epoch CAS failed (expected {expected_epoch})"
                )
            res_data["new_custodian_id"] = str(req["target_principal_id"])
            res_data["new_owner_epoch"] = int(expected_epoch) + 1
        elif kind in ("permission", "board_approval") and req_payload.get(
            "action_pattern"
        ):
            ttl = (
                int(ttl_seconds)
                if ttl_seconds is not None
                else (
                    int(req_payload["ttl_seconds"])
                    if req_payload.get("ttl_seconds") is not None
                    else None
                )
            )
            exp_ns = ts + ttl * 10**9 if ttl is not None and ttl > 0 else None
            grant = issue_grant(
                conn,
                company_id,
                principal_id=str(req["requester_id"]),
                granted_by=decider_id,
                action_pattern=str(req_payload["action_pattern"]),
                resource_pattern=str(req_payload.get("resource_pattern") or "*"),
                request_id=request_id,
                expires_at_ns=exp_ns,
                enforce_attenuation=not is_board,
                now_ns=ts,
            )
            res_data["grant_id"] = grant["grant_id"]
            res_data["expires_at_ns"] = grant["expires_at_ns"]

    cur = conn.execute(
        """UPDATE request
              SET status = ?,
                  revision = revision + 1,
                  decided_by = ?,
                  resolution_json = ?,
                  updated_at_ns = ?
            WHERE company_id = ?
              AND request_id = ?
              AND revision = ?
              AND status = 'open'""",
        (
            new_status,
            decider_id,
            json.dumps(res_data, sort_keys=True, separators=(",", ":")),
            ts,
            company_id,
            request_id,
            int(expected_revision),
        ),
    )
    if cur.rowcount != 1:
        raise ConflictRefused(f"Concurrent update conflict on request {request_id}")

    wake_waiting_envelopes(
        conn,
        company_id,
        agent_id=str(req["requester_id"]),
        now_ns=ts,
    )
    publish_event(
        conn,
        company_id,
        topic="interaction:request_decided",
        producer_domain="core",
        producer_actor_id=decider_id,
        resource_ref=f"request:{request_id}",
        correlation_id=correlation_id or f"req-{request_id}",
        payload={
            "request_id": request_id,
            "request_kind": kind,
            "status": new_status,
            "requester_id": str(req["requester_id"]),
            "target_principal_id": str(req["requester_id"]),
            "decided_by": decider_id,
            "resolution": res_data,
        },
        occurred_at_ns=ts,
    )
    return get_request(conn, company_id, request_id)


def get_request(
    conn: sqlite3.Connection,
    company_id: str,
    request_id: str,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM request WHERE company_id = ? AND request_id = ?",
        (company_id, request_id),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Request not found: {request_id}")
    return _request_row_to_dict(row)


def list_requests(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    status: str | None = None,
    request_kind: str | None = None,
    target_principal_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: list[Any] = [company_id]
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if request_kind is not None:
        clauses.append("request_kind = ?")
        params.append(request_kind)
    if target_principal_id is not None:
        clauses.append("target_principal_id = ?")
        params.append(target_principal_id)
    params.append(max(1, min(500, int(limit))))
    rows = conn.execute(
        f"""SELECT * FROM request
             WHERE {" AND ".join(clauses)}
             ORDER BY created_at_ns DESC, request_id DESC
             LIMIT ?""",
        params,
    ).fetchall()
    return [_request_row_to_dict(r) for r in rows]


def _request_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["payload"] = json.loads(out.get("payload_json") or "{}")
    raw_res = out.get("resolution_json")
    out["resolution"] = json.loads(raw_res) if raw_res else None
    return out


__all__ = [
    "COMPANY_CHARTER_ARTIFACT_ID",
    "MAX_REQUEST_HOP_COUNT",
    "create_request",
    "decide_request",
    "ensure_channel",
    "get_artifact",
    "get_request",
    "list_artifacts",
    "list_channels",
    "list_messages",
    "list_requests",
    "post_message",
    "publish_artifact",
    "read_company_charter",
    "transfer_artifacts_on_retirement",
]
