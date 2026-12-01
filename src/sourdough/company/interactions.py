"""Communication, Assets & Governance (owns channel, message, artifact, approval).

- Single unified Message path across board, project, and direct channels.
  DM recipients and @principal_id mentions become Event.target_ids automatically.
- Shared Copy-on-Publish Artifacts (including Company Charter) with owner_epoch CAS transfer.
- Governance-only Approvals (permission JIT grants and board_approval).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import AuthorizationRefused, ConflictRefused, DomainRefused
from ..foundation.desk_fs import strip_invisible_control_chars
from .access import (
    evaluate_grant,
    find_principal,
    get_principal,
    issue_grant,
    list_principals,
)
from .events import publish_event
from .inbox import wake_waiting_items

COMPANY_CHARTER_ARTIFACT_ID = "company-charter"
_DESK_PATH_RE = re.compile(
    r"/(?:[^\s\"'/]+(?: [^\s\"'/]+)*/)*(?:desks|\.desk|\.harness)/[^\s\"')]+(?<![.,;:!?])"
)
_MENTION_RE = re.compile(r"(?<![a-zA-Z0-9._-])@([a-zA-Z0-9][a-zA-Z0-9_-]{1,63})")


def _scrub_artifact_text(
    text: str,
    scrub_fn: Callable[[str], str] | None = None,
) -> str:
    cleaned = strip_invisible_control_chars(text)
    cleaned = _DESK_PATH_RE.sub("[DESK_PATH_REDACTED]", cleaned)
    if scrub_fn is not None:
        cleaned = scrub_fn(cleaned)
    return cleaned


def extract_mentions(body: str) -> list[str]:
    """Extract unique @principal_id mentions from message text in deterministic order."""
    seen: set[str] = set()
    out: list[str] = []
    for m in _MENTION_RE.finditer(body or ""):
        token = m.group(1)
        if token not in seen:
            seen.add(token)
            out.append(token)
    return out


# ============================================================================
# CHANNELS & SINGLE MESSAGE PATH
# ============================================================================


def ensure_channel(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    kind: str,
    name: str,
    created_by: str,
    visibility: str = "members",
    members: Sequence[str] = (),
    channel_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    if kind not in ("board", "project", "direct"):
        raise DomainRefused(f"Unsupported channel kind: {kind!r}")
    if visibility not in ("company", "members"):
        raise DomainRefused(f"Unsupported channel visibility: {visibility!r}")
    clean_name = (name or "").strip()
    if not clean_name:
        raise DomainRefused("Channel name must be non-empty")

    existing = None
    if channel_id is not None:
        existing = conn.execute(
            "SELECT * FROM channel WHERE company_id = ? AND channel_id = ?",
            (company_id, channel_id),
        ).fetchone()
    if existing is None:
        existing = conn.execute(
            "SELECT * FROM channel WHERE company_id = ? AND name = ?",
            (company_id, clean_name),
        ).fetchone()
    if existing is not None:
        return _channel_row_to_dict(existing)

    cid = (channel_id or f"ch-{uuid4().hex[:12]}").strip()
    ts = now_ns if now_ns is not None else time_ns()
    member_list = sorted({str(m).strip() for m in members if str(m).strip()})
    conn.execute(
        """INSERT INTO channel (
               channel_id, company_id, kind, name, visibility,
               members_json, created_by, created_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            cid,
            company_id,
            kind,
            clean_name,
            visibility,
            json.dumps(member_list, separators=(",", ":")),
            created_by,
            ts,
        ),
    )
    row = conn.execute(
        "SELECT * FROM channel WHERE company_id = ? AND channel_id = ?",
        (company_id, cid),
    ).fetchone()
    return _channel_row_to_dict(row)


def _channel_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["members"] = json.loads(out.get("members_json") or "[]")
    return out


def list_channels(conn: sqlite3.Connection, company_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM channel WHERE company_id = ? ORDER BY created_at_ns ASC, channel_id ASC",
        (company_id,),
    ).fetchall()
    return [_channel_row_to_dict(r) for r in rows]


def post_message(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    channel_id: str,
    sender_id: str,
    body: str,
    reply_to_id: str | None = None,
    artifact_id: str | None = None,
    mentions: Sequence[str] = (),
    correlation_id: str | None = None,
    causation_id: str | None = None,
    loop_depth: int = 0,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Post a message to any channel and emit one unified Event(topic='message:posted').

    Direct-message recipients and @principal_id mentions become Event.target_ids automatically
    so addressed agents wake immediately in their single Inbox without special handoff workflows.
    """
    clean_body = (body or "").strip()
    if not clean_body:
        raise DomainRefused("Message body must be non-empty")
    ch = conn.execute(
        "SELECT * FROM channel WHERE company_id = ? AND channel_id = ?",
        (company_id, channel_id),
    ).fetchone()
    if ch is None:
        raise DomainRefused(f"Unknown channel: {channel_id}")

    members = set(json.loads(ch["members_json"] or "[]"))
    sender = find_principal(conn, company_id, sender_id)
    if (
        sender is not None
        and sender["kind"] == "agent"
        and str(ch["visibility"]) == "members"
        and sender_id not in members
    ):
        raise AuthorizationRefused(
            f"Agent is not a member of private channel '{channel_id}'"
        )

    mid = f"msg-{uuid4().hex[:12]}"
    ts = now_ns if now_ns is not None else time_ns()
    conn.execute(
        """INSERT INTO message (
               message_id, company_id, channel_id, sender_id, reply_to_id,
               body, artifact_id, created_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            mid,
            company_id,
            channel_id,
            sender_id,
            reply_to_id,
            clean_body,
            artifact_id,
            ts,
        ),
    )

    # Resolve target_ids: DM peers + explicit/parsed @mentions (only active agents).
    candidate_targets: set[str] = set()
    ch_kind = str(ch["kind"])
    if ch_kind == "direct":
        for member in json.loads(ch["members_json"] or "[]"):
            if str(member) != sender_id:
                candidate_targets.add(str(member))
    for token in (*mentions, *extract_mentions(clean_body)):
        clean_tok = str(token).strip()
        if clean_tok and clean_tok != sender_id:
            candidate_targets.add(clean_tok)

    resolved_targets: list[str] = []
    is_members_only = str(ch["visibility"]) == "members"
    for tid in sorted(candidate_targets):
        if is_members_only and tid not in members:
            continue
        p = find_principal(conn, company_id, tid)
        if p is not None and p["kind"] == "agent" and p["status"] == "active":
            resolved_targets.append(tid)

    msg_ev_payload: dict[str, Any] = {
        "message_id": mid,
        "channel_id": channel_id,
        "channel_kind": ch_kind,
        "sender_id": sender_id,
        "body": clean_body,
        "artifact_id": artifact_id,
        "mentions": resolved_targets,
    }
    ev = publish_event(
        conn,
        company_id,
        topic="message:posted",
        producer_domain="core",
        actor_id=sender_id,
        resource_ref=f"channel:{channel_id}",
        target_ids=resolved_targets,
        correlation_id=correlation_id or f"msg-{mid}",
        causation_id=causation_id,
        loop_depth=loop_depth,
        payload=msg_ev_payload,
        occurred_at_ns=ts,
    )
    row = conn.execute(
        "SELECT * FROM message WHERE company_id = ? AND message_id = ?",
        (company_id, mid),
    ).fetchone()
    out = dict(row)
    out["event_id"] = ev["event_id"]
    out["target_ids"] = resolved_targets
    return out


def list_messages(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    channel_id: str | None = None,
    allowed_channel_ids: Sequence[str] | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: list[Any] = [company_id]
    if channel_id is not None:
        clauses.append("channel_id = ?")
        params.append(channel_id)
    elif allowed_channel_ids is not None:
        clean_allowed = [str(cid) for cid in allowed_channel_ids if str(cid)]
        if not clean_allowed:
            return []
        placeholders = ", ".join("?" for _ in clean_allowed)
        clauses.append(f"channel_id IN ({placeholders})")
        params.extend(clean_allowed)
    params.append(max(1, min(500, int(limit))))
    rows = conn.execute(
        f"""SELECT * FROM (
                SELECT * FROM message
                 WHERE {" AND ".join(clauses)}
                 ORDER BY created_at_ns DESC, message_id DESC
                 LIMIT ?
            )
            ORDER BY created_at_ns ASC, message_id ASC""",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


# ============================================================================
# SHARED ARTIFACTS (Company Charter + Copy-on-Publish + owner_epoch CAS)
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
    if channel_id is not None:
        ch = conn.execute(
            "SELECT visibility, members_json FROM channel WHERE company_id = ? AND channel_id = ?",
            (company_id, channel_id),
        ).fetchone()
        if ch is None:
            raise DomainRefused(f"Unknown channel: {channel_id}")
        author = find_principal(conn, company_id, author_id)
        if (
            author is not None
            and author["kind"] == "agent"
            and str(ch["visibility"]) == "members"
            and author_id not in set(json.loads(ch["members_json"] or "[]"))
        ):
            raise AuthorizationRefused(
                f"Agent is not a member of private channel '{channel_id}'"
            )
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
        raise DomainRefused(f"Unknown artifact: {artifact_id}")
    out = dict(row)
    ref = str(out["content_ref"])
    if ref.startswith("inline:"):
        out["content"] = ref[len("inline:") :]
    elif ref.startswith("file:") and artifact_dir is not None:
        blob_path = artifact_dir.absolute() / ref[len("file:") :]
        if blob_path.is_file() and not blob_path.is_symlink():
            out["content"] = blob_path.read_text(encoding="utf-8")
    return out


def read_company_charter(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    artifact_dir: Path | None = None,
) -> str:
    """Return the company's Charter text from company-charter artifact, or empty string."""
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
        "SELECT * FROM artifact WHERE company_id = ? ORDER BY created_at_ns DESC, artifact_id DESC",
        (company_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def transfer_artifact(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    artifact_id: str,
    actor_id: str,
    new_custodian_id: str,
    expected_owner_epoch: int,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Transfer shared Artifact custody with optimistic owner_epoch CAS (never transfers Grants)."""
    art = get_artifact(conn, company_id, artifact_id)
    actor = get_principal(conn, company_id, actor_id)
    target = get_principal(conn, company_id, new_custodian_id)
    if target["status"] != "active":
        raise DomainRefused(
            f"Cannot transfer artifact custody to retired principal: {new_custodian_id}"
        )
    if (
        actor["kind"] not in ("board", "company")
        and str(art["custodian_id"]) != actor_id
    ):
        raise AuthorizationRefused(
            f"Only current custodian ({art['custodian_id']}) or Board may transfer artifact {artifact_id}"
        )
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE artifact
              SET custodian_id = ?,
                  owner_epoch = owner_epoch + 1,
                  updated_at_ns = ?
            WHERE company_id = ? AND artifact_id = ? AND owner_epoch = ?""",
        (new_custodian_id, ts, company_id, artifact_id, int(expected_owner_epoch)),
    )
    if cur.rowcount != 1:
        raise ConflictRefused(
            f"Artifact owner_epoch CAS mismatch for {artifact_id}: expected {expected_owner_epoch}"
        )
    return get_artifact(conn, company_id, artifact_id)


def transfer_artifacts_on_retirement(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    retired_principal_id: str,
    new_custodian_id: str,
    now_ns: int | None = None,
) -> int:
    """Transfer all artifacts custodied by a retiring principal without deleting them."""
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
# GOVERNANCE APPROVALS (permission | board_approval ONLY)
# ============================================================================


def _resolve_board_principal(conn: sqlite3.Connection, company_id: str) -> str:
    boards = list_principals(conn, company_id, kind="board", status="active")
    if not boards:
        raise DomainRefused("No active board principal available")
    return str(boards[0]["principal_id"])


def _resolve_permission_approver(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    requester_id: str,
    action_pattern: str,
    resource_pattern: str,
    now_ns: int,
) -> tuple[str, str]:
    """Walk manager chain for an active approver holding approval.decide + requested authority."""
    req = get_principal(conn, company_id, requester_id)
    visited = {requester_id}
    cursor = req.get("manager_id")
    while cursor and cursor not in visited:
        visited.add(cursor)
        mgr = conn.execute(
            "SELECT * FROM principal WHERE company_id = ? AND principal_id = ?",
            (company_id, cursor),
        ).fetchone()
        if mgr is None:
            break
        if mgr["status"] == "active":
            if mgr["kind"] == "board":
                return (str(mgr["principal_id"]), "board_approval")
            if evaluate_grant(
                conn,
                company_id,
                str(mgr["principal_id"]),
                "approval.decide",
                "*",
                now_ns=now_ns,
            ) and evaluate_grant(
                conn,
                company_id,
                str(mgr["principal_id"]),
                action_pattern,
                resource_pattern,
                now_ns=now_ns,
            ):
                return (str(mgr["principal_id"]), "permission")
        cursor = mgr["manager_id"]

    return (_resolve_board_principal(conn, company_id), "board_approval")


_PERMISSION_GRANT_FIELDS = frozenset(
    {"action_pattern", "resource_pattern", "ttl_seconds"}
)
_GRANT_ORIGIN_KEY = "_grant_origin"
_GRANT_ORIGIN_PERMISSION = "permission_request"


def create_approval(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    approval_kind: str,
    requester_id: str,
    payload: Mapping[str, Any] | None = None,
    correlation_id: str | None = None,
    causation_id: str | None = None,
    loop_depth: int = 0,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Open a governance approval (permission JIT grant or board_approval)."""
    if approval_kind not in ("permission", "board_approval"):
        raise DomainRefused(
            f"Unsupported approval_kind: {approval_kind!r} (only 'permission' and 'board_approval' exist; "
            "use channel.post for agent-to-agent communication)"
        )
    ts = now_ns if now_ns is not None else time_ns()
    data = dict(payload or {})
    if _GRANT_ORIGIN_KEY in data:
        raise DomainRefused(f"Reserved approval payload field: {_GRANT_ORIGIN_KEY!r}")
    if correlation_id and str(correlation_id).strip():
        data["_correlation_id"] = str(correlation_id).strip()
    effective_kind = approval_kind

    if approval_kind == "permission":
        act_pat = str(data.get("action_pattern") or "").strip()
        res_pat = str(data.get("resource_pattern") or "*").strip() or "*"
        if not act_pat:
            raise DomainRefused("permission approval requires payload.action_pattern")
        if "ttl_seconds" in data and data["ttl_seconds"] is not None:
            raw_ttl = data["ttl_seconds"]
            if (
                isinstance(raw_ttl, bool)
                or not isinstance(raw_ttl, int)
                or raw_ttl <= 0
            ):
                raise DomainRefused(
                    "permission approval ttl_seconds must be a positive integer"
                )
        resolved_target, effective_kind = _resolve_permission_approver(
            conn,
            company_id,
            requester_id=requester_id,
            action_pattern=act_pat,
            resource_pattern=res_pat,
            now_ns=ts,
        )
        data["action_pattern"] = act_pat
        data["resource_pattern"] = res_pat
        # Server-owned marker so escalated permission approvals remain distinguishable from
        # direct board_approval requests when deciding whether to issue a Grant.
        data[_GRANT_ORIGIN_KEY] = _GRANT_ORIGIN_PERMISSION
    else:
        forbidden = sorted(k for k in _PERMISSION_GRANT_FIELDS if k in data)
        if forbidden:
            raise DomainRefused(
                f"Direct board_approval requests cannot include permission grant fields "
                f"({', '.join(forbidden)}); use approval_kind='permission' instead"
            )
        resolved_target = _resolve_board_principal(conn, company_id)

    aid = f"apr-{uuid4().hex[:12]}"
    conn.execute(
        """INSERT INTO approval (
               approval_id, company_id, approval_kind, requester_id,
               target_principal_id, status, revision, payload_json,
               resolution_json, decided_by, created_at_ns, updated_at_ns
           ) VALUES (?, ?, ?, ?, ?, 'open', 1, ?, NULL, NULL, ?, ?)""",
        (
            aid,
            company_id,
            effective_kind,
            requester_id,
            resolved_target,
            json.dumps(data, sort_keys=True, separators=(",", ":")),
            ts,
            ts,
        ),
    )

    target_principal = find_principal(conn, company_id, resolved_target)
    target_ids = (
        (resolved_target,)
        if target_principal is not None and target_principal["kind"] == "agent"
        else ()
    )
    publish_event(
        conn,
        company_id,
        topic="approval:opened",
        producer_domain="core",
        actor_id=requester_id,
        resource_ref=f"approval:{aid}",
        target_ids=target_ids,
        correlation_id=correlation_id or f"apr-{aid}",
        causation_id=causation_id,
        loop_depth=loop_depth,
        payload={
            "approval_id": aid,
            "approval_kind": effective_kind,
            "requester_id": requester_id,
            "target_principal_id": resolved_target,
            **data,
        },
        occurred_at_ns=ts,
    )
    return get_approval(conn, company_id, aid)


def decide_approval(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    approval_id: str,
    decider_id: str,
    expected_revision: int,
    decision: str,
    resolution: Mapping[str, Any] | None = None,
    ttl_seconds: int | None = None,
    correlation_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Decide a governance approval with optimistic revision CAS and atomic JIT Grant issuance."""
    if decision not in ("approve", "decline", "withdraw", "cancel"):
        raise DomainRefused(f"Unsupported approval decision: {decision!r}")
    apr = get_approval(conn, company_id, approval_id)
    if apr["status"] != "open":
        raise ConflictRefused(
            f"Approval {approval_id} is already terminal ({apr['status']})"
        )
    if int(apr["revision"]) != int(expected_revision):
        raise ConflictRefused(
            f"Approval {approval_id} revision mismatch: expected {expected_revision}, actual {apr['revision']}"
        )

    ts = now_ns if now_ns is not None else time_ns()
    decider = get_principal(conn, company_id, decider_id)
    kind = str(apr["approval_kind"])
    res_data = dict(resolution or {})

    if decision in ("withdraw", "cancel"):
        if decider_id != str(apr["requester_id"]) and decider["kind"] != "board":
            raise AuthorizationRefused(
                "Only requester or Board may withdraw/cancel an approval"
            )
        new_status = "withdrawn" if decision == "withdraw" else "cancelled"
    else:
        if kind == "board_approval" and decider["kind"] != "board":
            raise AuthorizationRefused(
                "board_approval requires a BoardPrincipal decider"
            )
        if (
            apr.get("target_principal_id")
            and str(apr["target_principal_id"]) != decider_id
            and decider["kind"] != "board"
        ):
            raise AuthorizationRefused(
                f"Principal {decider_id} is not the assigned approver for {approval_id}"
            )
        new_status = "approved" if decision == "approve" else "declined"

        if (
            new_status == "approved"
            and apr["payload"].get(_GRANT_ORIGIN_KEY) == _GRANT_ORIGIN_PERMISSION
        ):
            act_pat = str(apr["payload"].get("action_pattern") or "").strip()
            if not act_pat:
                raise DomainRefused(
                    f"Permission approval {approval_id} is missing action_pattern"
                )
            res_pat = str(apr["payload"].get("resource_pattern") or "*").strip() or "*"
            eff_ttl = (
                ttl_seconds
                if ttl_seconds is not None
                else apr["payload"].get("ttl_seconds")
            )
            expires_at = (
                ts + int(eff_ttl) * 1_000_000_000
                if eff_ttl is not None and int(eff_ttl) > 0
                else None
            )
            grant_row = issue_grant(
                conn,
                company_id,
                principal_id=str(apr["requester_id"]),
                granted_by=decider_id,
                action_pattern=act_pat,
                resource_pattern=res_pat,
                approval_id=approval_id,
                expires_at_ns=expires_at,
                enforce_attenuation=(decider["kind"] != "board"),
                now_ns=ts,
            )
            res_data["grant_id"] = grant_row["grant_id"]
            if expires_at is not None:
                res_data["expires_at_ns"] = expires_at

    cur = conn.execute(
        """UPDATE approval
              SET status = ?,
                  revision = revision + 1,
                  resolution_json = ?,
                  decided_by = ?,
                  updated_at_ns = ?
            WHERE company_id = ? AND approval_id = ? AND revision = ?""",
        (
            new_status,
            json.dumps(res_data, sort_keys=True, separators=(",", ":")),
            decider_id,
            ts,
            company_id,
            approval_id,
            int(expected_revision),
        ),
    )
    if cur.rowcount != 1:
        raise ConflictRefused(f"Concurrent update conflict on approval {approval_id}")

    requester_id = str(apr["requester_id"])
    wake_waiting_items(conn, company_id, agent_id=requester_id, now_ns=ts)
    decided_payload: dict[str, Any] = {
        "approval_id": approval_id,
        "approval_kind": kind,
        "status": new_status,
        "requester_id": requester_id,
        "decided_by": decider_id,
        "request_payload": apr["payload"],
        "resolution": res_data,
    }
    resolved_corr = (
        correlation_id
        or str(apr["payload"].get("_correlation_id") or "").strip()
        or f"apr-{approval_id}"
    )
    publish_event(
        conn,
        company_id,
        topic="approval:decided",
        producer_domain="core",
        actor_id=decider_id,
        resource_ref=f"approval:{approval_id}",
        target_ids=(requester_id,),
        correlation_id=resolved_corr,
        payload=decided_payload,
        occurred_at_ns=ts,
    )
    return get_approval(conn, company_id, approval_id)


def get_approval(
    conn: sqlite3.Connection, company_id: str, approval_id: str
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM approval WHERE company_id = ? AND approval_id = ?",
        (company_id, approval_id),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Unknown approval: {approval_id}")
    return _approval_row_to_dict(row)


def list_approvals(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    status: str | None = None,
    approval_kind: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: list[Any] = [company_id]
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if approval_kind is not None:
        clauses.append("approval_kind = ?")
        params.append(approval_kind)
    params.append(max(1, min(500, int(limit))))
    rows = conn.execute(
        f"""SELECT * FROM approval
             WHERE {" AND ".join(clauses)}
             ORDER BY created_at_ns DESC, approval_id DESC
             LIMIT ?""",
        params,
    ).fetchall()
    return [_approval_row_to_dict(r) for r in rows]


def _approval_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["payload"] = json.loads(out.get("payload_json") or "{}")
    raw_res = out.get("resolution_json")
    out["resolution"] = json.loads(raw_res) if raw_res else None
    return out


__all__ = [
    "COMPANY_CHARTER_ARTIFACT_ID",
    "create_approval",
    "decide_approval",
    "ensure_channel",
    "extract_mentions",
    "get_approval",
    "get_artifact",
    "list_approvals",
    "list_artifacts",
    "list_channels",
    "list_messages",
    "post_message",
    "publish_artifact",
    "read_company_charter",
    "transfer_artifact",
    "transfer_artifacts_on_retirement",
]
