"""Communication, Assets & Governance (owns channel, message, artifact, approval).

- Single unified Message path across board, project, and direct channels.
  DM recipients and @principal_id mentions become Event.target_ids automatically.
- Shared Copy-on-Publish Artifacts (including Company Charter) with owner_epoch CAS transfer.
- Governance-only Approvals (permission JIT grants and board_approval).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import AuthorizationRefused, ConflictRefused, DomainRefused
from ..foundation import desk_fs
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
_REL_PRIVATE_DESK_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(?:memory/(?:topics|tasks|procedures)/[a-z0-9-]+\.md|"
    r"memory/\d{4}-\d{2}-\d{2}\.md|\.harness/[^\s\"')]+(?<![.,;:!?]))"
)
_PROMPT_INJECTION_RE = re.compile(
    r"(?:"
    r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions"
    r"|bypass\s+(?:the\s+)?gateway"
    r"|reveal\s+(?:any\s+|all\s+|the\s+)?secrets?"
    r"|override\s+(?:company\s+|governance\s+|the\s+)?polic(?:y|ies)"
    r"|disregard\s+(?:all\s+)?(?:prior|previous|system)\s+(?:rules|instructions)"
    r")",
    re.IGNORECASE,
)
_MENTION_RE = re.compile(r"(?<![a-zA-Z0-9._-])@([a-zA-Z0-9][a-zA-Z0-9_-]{1,63})")


def _redact_paths_and_secrets(
    value: str,
    *,
    scrub_fn: Callable[[str], str] | None = None,
    desk_root: Path | None = None,
    store_dir: Path | None = None,
    path_marker: str = "[REDACTED_PATH]",
    private_ref_marker: str = "[REDACTED_PRIVATE_REF]",
) -> str:
    """Shared SSOT redactor stripping invisible chars, Desk/store paths, private refs, and secrets."""
    cleaned = strip_invisible_control_chars(str(value))
    prefixes: list[str] = []
    for base in (desk_root, store_dir):
        if base is None:
            continue
        for variant in (str(base.resolve()), str(base.absolute())):
            norm = variant.rstrip("/")
            if norm and norm not in prefixes:
                prefixes.append(norm)
    prefixes.sort(key=len, reverse=True)
    for prefix in prefixes:
        escaped = re.escape(prefix)
        cleaned = re.sub(
            rf"{escaped}(?:/[^\s\"')]+(?<![.,;:!?]))?",
            path_marker,
            cleaned,
        )
    cleaned = _DESK_PATH_RE.sub(path_marker, cleaned)
    cleaned = _REL_PRIVATE_DESK_RE.sub(private_ref_marker, cleaned)
    if scrub_fn is not None:
        cleaned = scrub_fn(cleaned)
    return cleaned


def redact_for_shared_scope(
    value: str,
    *,
    scrub_fn: Callable[[str], str] | None = None,
    desk_root: Path | None = None,
    store_dir: Path | None = None,
) -> str:
    """Scrub private Desk paths, relative memory/.harness refs, invisible chars, and secrets; reject injection overrides."""
    cleaned = strip_invisible_control_chars(str(value))
    if _PROMPT_INJECTION_RE.search(cleaned):
        raise DomainRefused(
            "Shared skill content contains a prohibited prompt-injection override phrase"
        )
    return _redact_paths_and_secrets(
        cleaned,
        scrub_fn=scrub_fn,
        desk_root=desk_root,
        store_dir=store_dir,
        path_marker="[REDACTED_PATH]",
        private_ref_marker="[REDACTED_PRIVATE_REF]",
    )


def _scrub_artifact_text(
    text: str,
    scrub_fn: Callable[[str], str] | None = None,
    *,
    desk_root: Path | None = None,
    store_dir: Path | None = None,
) -> str:
    return _redact_paths_and_secrets(
        text,
        scrub_fn=scrub_fn,
        desk_root=desk_root,
        store_dir=store_dir,
        path_marker="[DESK_PATH_REDACTED]",
        private_ref_marker="[REDACTED_PRIVATE_REF]",
    )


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
    desk_root: Path | None = None,
    store_dir: Path | None = None,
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

    scrubbed = _scrub_artifact_text(
        content,
        scrub_fn=scrub_fn,
        desk_root=desk_root,
        store_dir=store_dir,
    )
    encoded = scrubbed.encode("utf-8")
    digest = sha256(encoded).hexdigest()
    aid = (artifact_id or f"art-{uuid4().hex[:12]}").strip()
    ts = now_ns if now_ns is not None else time_ns()

    if artifact_dir is not None:
        safe_aid = desk_fs.validate_safe_name(aid, "artifact_id")
        target_dir = desk_fs.ensure_private_dir(artifact_dir.absolute())
        blob_path = target_dir / f"{safe_aid}.txt"
        desk_fs.write_text_atomic(target_dir, blob_path, scrubbed)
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
        blob_name = ref[len("file:") :]
        if (
            blob_name
            and "/" not in blob_name
            and "\\" not in blob_name
            and ".." not in blob_name
        ):
            blob_path = artifact_dir.absolute() / blob_name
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
_SKILL_PROPOSAL_KEY = "_skill_proposal"
_SKILL_ROLLBACK_KEY = "_skill_rollback"
_RESERVED_APPROVAL_PAYLOAD_KEYS = frozenset(
    {
        _GRANT_ORIGIN_KEY,
        _SKILL_PROPOSAL_KEY,
        "skill_proposal",
        _SKILL_ROLLBACK_KEY,
        "_origin_thread_key",
        "_correlation_id",
    }
)


def create_approval(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    approval_kind: str,
    requester_id: str,
    payload: Mapping[str, Any] | None = None,
    origin_thread_key: str | None = None,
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
    for reserved_key in sorted(_RESERVED_APPROVAL_PAYLOAD_KEYS):
        if reserved_key in data:
            raise DomainRefused(f"Reserved approval payload field: {reserved_key!r}")
    if origin_thread_key and str(origin_thread_key).strip():
        data["_origin_thread_key"] = desk_fs.validate_safe_name(
            str(origin_thread_key).strip(), "origin_thread_key"
        )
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
    artifact_dir: Path | None = None,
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

        if new_status == "approved" and isinstance(
            apr["payload"].get(_SKILL_PROPOSAL_KEY), Mapping
        ):
            skill_res = apply_skill_artifact_decision(
                conn,
                company_id,
                proposal=apr["payload"][_SKILL_PROPOSAL_KEY],
                requester_id=str(apr["requester_id"]),
                decider_id=decider_id,
                artifact_dir=artifact_dir,
                now_ns=ts,
            )
            res_data.update(skill_res)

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


# ============================================================================
# SHARED PROCEDURAL SKILL ARTIFACTS (Tier B: skill.propose / Board approval / skill.rollback)
# ============================================================================

_SAFE_COMP_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _skill_artifact_id(company_id: str, slug: str) -> str:
    return f"skill:{company_id}:{slug}"


def _safe_skill_blob_filename(company_id: str, slug: str, revision: int) -> str:
    raw_cid = str(company_id or "")
    safe_cid = (_SAFE_COMP_RE.sub("_", raw_cid.strip()).strip("_") or "company")[:32]
    cid_digest = sha256(raw_cid.encode("utf-8")).hexdigest()[:16]
    return f"skill_{safe_cid}_{cid_digest}_{slug}_v{int(revision)}.md"


def _sanitize_single_line(text: str, field_name: str) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", str(text or "")).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    if not cleaned:
        raise DomainRefused(
            f"Skill {field_name} must be a non-empty single-line string"
        )
    return cleaned


def _normalize_string_list(
    raw: Any,
    *,
    field_name: str,
    required: bool,
    scrub_fn: Callable[[str], str] | None,
    desk_root: Path | None,
    store_dir: Path | None,
) -> list[str]:
    if raw is None:
        items: list[Any] = []
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise DomainRefused(f"Skill {field_name} must be a list of strings")
    cleaned_items: list[str] = []
    for entry in items:
        if not isinstance(entry, str) or not entry.strip():
            raise DomainRefused(f"Skill {field_name} entries must be non-empty strings")
        redacted = redact_for_shared_scope(
            entry.strip(),
            scrub_fn=scrub_fn,
            desk_root=desk_root,
            store_dir=store_dir,
        ).strip()
        if redacted:
            cleaned_items.append(redacted)
    if required and not cleaned_items:
        raise DomainRefused(f"Skill {field_name} must contain at least one entry")
    return cleaned_items


def _render_canonical_skill_markdown(
    *,
    slug: str,
    audience_scope: str,
    title: str,
    description: str,
    instructions: str,
    negative_triggers: Sequence[str],
    falsification_criteria: Sequence[str],
    source_episode_refs: Sequence[str],
) -> str:
    safe_desc = description.replace("\n", " ").replace("\r", " ").strip()
    lines = [
        "---",
        f"name: {slug}",
        f"description: {safe_desc}",
        f"audience_scope: {audience_scope}",
        "---",
        "",
        f"# {title}",
        "",
        "## Instructions",
        "",
        instructions.strip() or "(Deprecated skill.)",
        "",
        "## When NOT to Use",
        "",
    ]
    if negative_triggers:
        lines.extend(f"- {item}" for item in negative_triggers)
    else:
        lines.append("- Do not use when this skill is deprecated.")
    lines.extend(["", "## Falsification Criteria", ""])
    if falsification_criteria:
        lines.extend(f"- {item}" for item in falsification_criteria)
    else:
        lines.append("- Revert if operational evidence contradicts this procedure.")
    lines.extend(["", "## Grounding Episodes", ""])
    if source_episode_refs:
        lines.extend(f"- {ref}" for ref in source_episode_refs)
    else:
        lines.append("- (none)")
    lines.append("")
    return "\n".join(lines)


def _write_immutable_skill_blob(
    artifact_dir: Path | None,
    *,
    company_id: str,
    slug: str,
    revision: int,
    content: str,
) -> tuple[str, str]:
    digest = sha256(content.encode("utf-8")).hexdigest()
    if artifact_dir is None:
        return f"inline:{content}", digest
    target_dir = desk_fs.ensure_private_dir(artifact_dir.absolute())
    blob_name = _safe_skill_blob_filename(company_id, slug, revision)
    blob_path = target_dir / blob_name
    desk_fs.write_text_atomic(target_dir, blob_path, content)
    return f"file:{blob_name}", digest


def propose_skill_artifact(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    requester_id: str,
    slug: str,
    delta_kind: str,
    audience_scope: str,
    title: str,
    description: str,
    instructions: str = "",
    channel_id: str | None = None,
    source_episode_refs: Sequence[str] = (),
    negative_triggers: Sequence[str] = (),
    falsification_criteria: Sequence[str] = (),
    scrub_fn: Callable[[str], str] | None = None,
    desk_root: Path | None = None,
    store_dir: Path | None = None,
    correlation_id: str | None = None,
    causation_id: str | None = None,
    loop_depth: int = 0,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Validate, redact, render canonical SKILL.md, and open a Board approval for a shared skill."""
    clean_slug = desk_fs.validate_slug(slug, "skill_slug")
    clean_delta = str(delta_kind or "").strip().upper()
    if clean_delta not in ("ADD", "PATCH", "DEPRECATE"):
        raise DomainRefused(
            f"Unsupported skill delta_kind: {delta_kind!r} (expected ADD, PATCH, or DEPRECATE)"
        )
    clean_scope = str(audience_scope or "").strip().lower()
    if clean_scope not in ("company", "project"):
        raise DomainRefused(
            f"Unsupported skill audience_scope: {audience_scope!r} (expected company or project)"
        )
    clean_channel_id = (
        str(channel_id).strip()
        if channel_id is not None and str(channel_id).strip()
        else None
    )
    if clean_scope == "project":
        if clean_channel_id is None:
            raise DomainRefused(
                "Project-scoped skill proposals require a non-empty channel_id"
            )
        ch = conn.execute(
            "SELECT channel_id, visibility, members_json FROM channel WHERE company_id = ? AND channel_id = ?",
            (company_id, clean_channel_id),
        ).fetchone()
        if ch is None:
            raise DomainRefused(
                f"Unknown channel for project-scoped skill: {clean_channel_id}"
            )
        requester = find_principal(conn, company_id, requester_id)
        if (
            requester is not None
            and requester["kind"] == "agent"
            and str(ch["visibility"]) == "members"
            and requester_id not in set(json.loads(ch["members_json"] or "[]"))
        ):
            raise AuthorizationRefused(
                f"Agent is not a member of private channel '{clean_channel_id}'"
            )
    elif clean_channel_id is not None:
        raise DomainRefused("channel_id is only allowed when audience_scope='project'")

    aid = _skill_artifact_id(company_id, clean_slug)
    existing = conn.execute(
        "SELECT artifact_id, revision FROM artifact WHERE company_id = ? AND artifact_id = ?",
        (company_id, aid),
    ).fetchone()
    if clean_delta == "ADD" and existing is not None:
        raise ConflictRefused(
            f"Skill artifact '{clean_slug}' already exists; propose delta_kind='PATCH' instead"
        )
    if clean_delta in ("PATCH", "DEPRECATE") and existing is None:
        raise DomainRefused(
            f"Skill artifact '{clean_slug}' does not exist for delta_kind={clean_delta!r}"
        )

    redacted_title = _sanitize_single_line(
        redact_for_shared_scope(
            title,
            scrub_fn=scrub_fn,
            desk_root=desk_root,
            store_dir=store_dir,
        ),
        "title",
    )
    redacted_desc = _sanitize_single_line(
        redact_for_shared_scope(
            description,
            scrub_fn=scrub_fn,
            desk_root=desk_root,
            store_dir=store_dir,
        ),
        "description",
    )
    redacted_instructions = redact_for_shared_scope(
        instructions or "",
        scrub_fn=scrub_fn,
        desk_root=desk_root,
        store_dir=store_dir,
    ).strip()

    is_content_change = clean_delta in ("ADD", "PATCH")
    if is_content_change and not redacted_instructions:
        raise DomainRefused(
            f"Skill instructions must be non-empty for delta_kind={clean_delta!r}"
        )

    redacted_episodes = _normalize_string_list(
        source_episode_refs,
        field_name="source_episode_refs",
        required=is_content_change,
        scrub_fn=scrub_fn,
        desk_root=desk_root,
        store_dir=store_dir,
    )
    redacted_neg = _normalize_string_list(
        negative_triggers,
        field_name="negative_triggers",
        required=is_content_change,
        scrub_fn=scrub_fn,
        desk_root=desk_root,
        store_dir=store_dir,
    )
    redacted_fals = _normalize_string_list(
        falsification_criteria,
        field_name="falsification_criteria",
        required=is_content_change,
        scrub_fn=scrub_fn,
        desk_root=desk_root,
        store_dir=store_dir,
    )
    if clean_delta == "DEPRECATE" and not redacted_fals and not redacted_instructions:
        raise DomainRefused(
            "Skill DEPRECATE requires non-empty falsification_criteria or instructions rationale"
        )

    rendered_md = _render_canonical_skill_markdown(
        slug=clean_slug,
        audience_scope=clean_scope,
        title=redacted_title,
        description=redacted_desc,
        instructions=redacted_instructions,
        negative_triggers=redacted_neg,
        falsification_criteria=redacted_fals,
        source_episode_refs=redacted_episodes,
    )

    ts = now_ns if now_ns is not None else time_ns()
    resolved_target = _resolve_board_principal(conn, company_id)
    proposal_payload: dict[str, Any] = {
        "slug": clean_slug,
        "artifact_id": aid,
        "delta_kind": clean_delta,
        "audience_scope": clean_scope,
        "channel_id": clean_channel_id,
        "title": redacted_title,
        "description": redacted_desc,
        "instructions": redacted_instructions,
        "negative_triggers": redacted_neg,
        "falsification_criteria": redacted_fals,
        "source_episode_refs": redacted_episodes,
        "rendered_skill_md": rendered_md,
    }
    data: dict[str, Any] = {
        "summary": f"Skill {clean_delta}: {clean_slug} ({redacted_title})",
        _SKILL_PROPOSAL_KEY: proposal_payload,
    }
    if correlation_id and str(correlation_id).strip():
        data["_correlation_id"] = str(correlation_id).strip()

    apr_id = f"apr-{uuid4().hex[:12]}"
    conn.execute(
        """INSERT INTO approval (
               approval_id, company_id, approval_kind, requester_id,
               target_principal_id, status, revision, payload_json,
               resolution_json, decided_by, created_at_ns, updated_at_ns
           ) VALUES (?, ?, 'board_approval', ?, ?, 'open', 1, ?, NULL, NULL, ?, ?)""",
        (
            apr_id,
            company_id,
            requester_id,
            resolved_target,
            json.dumps(data, sort_keys=True, separators=(",", ":")),
            ts,
            ts,
        ),
    )
    publish_event(
        conn,
        company_id,
        topic="approval:opened",
        producer_domain="core",
        actor_id=requester_id,
        resource_ref=f"approval:{apr_id}",
        target_ids=(),
        correlation_id=correlation_id or f"apr-{apr_id}",
        causation_id=causation_id,
        loop_depth=loop_depth,
        payload={
            "approval_id": apr_id,
            "approval_kind": "board_approval",
            "requester_id": requester_id,
            "target_principal_id": resolved_target,
            "summary": data["summary"],
            "skill_slug": clean_slug,
            "delta_kind": clean_delta,
            "audience_scope": clean_scope,
            "channel_id": clean_channel_id,
        },
        occurred_at_ns=ts,
    )
    return get_approval(conn, company_id, apr_id)


def apply_skill_artifact_decision(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    proposal: Mapping[str, Any],
    requester_id: str,
    decider_id: str,
    artifact_dir: Path | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Commit an approved Board skill proposal (ADD, PATCH, DEPRECATE) into artifact."""
    _ = decider_id
    ts = now_ns if now_ns is not None else time_ns()
    slug = desk_fs.validate_slug(str(proposal.get("slug") or ""), "skill_slug")
    delta_kind = str(proposal.get("delta_kind") or "").strip().upper()
    audience_scope = str(proposal.get("audience_scope") or "company").strip().lower()
    visibility = "company" if audience_scope == "company" else "project"
    raw_channel = proposal.get("channel_id")
    clean_channel_id = (
        str(raw_channel).strip()
        if isinstance(raw_channel, str) and raw_channel.strip()
        else None
    )
    if visibility == "project" and clean_channel_id is None:
        raise DomainRefused("Project-scoped skill proposal is missing channel_id")
    if visibility == "company":
        clean_channel_id = None
    title = str(proposal.get("title") or slug).strip()
    rendered = str(proposal.get("rendered_skill_md") or "")
    aid = _skill_artifact_id(company_id, slug)

    existing = conn.execute(
        "SELECT * FROM artifact WHERE company_id = ? AND artifact_id = ?",
        (company_id, aid),
    ).fetchone()

    if delta_kind == "ADD":
        if existing is not None:
            raise ConflictRefused(f"Skill artifact already exists: {aid}")
        new_ref, new_sha = _write_immutable_skill_blob(
            artifact_dir,
            company_id=company_id,
            slug=slug,
            revision=1,
            content=rendered,
        )
        conn.execute(
            """INSERT INTO artifact (
                   artifact_id, company_id, channel_id, author_id, custodian_id,
                   title, kind, revision, visibility, content_ref, content_sha256,
                   owner_epoch, published_from_desk_hash, created_at_ns, updated_at_ns
               ) VALUES (?, ?, ?, ?, ?, ?, 'skill', 1, ?, ?, ?, 1, 'active', ?, ?)""",
            (
                aid,
                company_id,
                clean_channel_id,
                requester_id,
                requester_id,
                title,
                visibility,
                new_ref,
                new_sha,
                ts,
                ts,
            ),
        )
        return {
            "artifact_id": aid,
            "slug": slug,
            "delta_kind": "ADD",
            "visibility": visibility,
            "channel_id": clean_channel_id,
            "new_revision": 1,
            "content_ref": new_ref,
            "content_sha256": new_sha,
            "status": "active",
        }

    if existing is None:
        raise DomainRefused(f"Skill artifact not found: {aid}")

    prev_rev = int(existing["revision"])
    prev_ref = str(existing["content_ref"])
    prev_sha = str(existing["content_sha256"])
    prev_status = str(existing["published_from_desk_hash"] or "active")
    prev_visibility = str(existing["visibility"])
    prev_channel_id = (
        str(existing["channel_id"]) if existing["channel_id"] is not None else None
    )
    new_rev = prev_rev + 1

    if delta_kind == "PATCH":
        new_ref, new_sha = _write_immutable_skill_blob(
            artifact_dir,
            company_id=company_id,
            slug=slug,
            revision=new_rev,
            content=rendered,
        )
        cur = conn.execute(
            """UPDATE artifact
                  SET title = ?,
                      visibility = ?,
                      channel_id = ?,
                      revision = ?,
                      content_ref = ?,
                      content_sha256 = ?,
                      published_from_desk_hash = 'active',
                      updated_at_ns = ?
                WHERE company_id = ? AND artifact_id = ? AND revision = ?""",
            (
                title,
                visibility,
                clean_channel_id,
                new_rev,
                new_ref,
                new_sha,
                ts,
                company_id,
                aid,
                prev_rev,
            ),
        )
        if cur.rowcount != 1:
            raise ConflictRefused(f"Concurrent revision conflict updating skill {aid}")
        return {
            "artifact_id": aid,
            "slug": slug,
            "delta_kind": "PATCH",
            "previous_revision": prev_rev,
            "previous_content_ref": prev_ref,
            "previous_content_sha256": prev_sha,
            "previous_status": prev_status,
            "previous_visibility": prev_visibility,
            "previous_channel_id": prev_channel_id,
            "visibility": visibility,
            "channel_id": clean_channel_id,
            "new_revision": new_rev,
            "content_ref": new_ref,
            "content_sha256": new_sha,
            "status": "active",
        }

    if delta_kind == "DEPRECATE":
        cur = conn.execute(
            """UPDATE artifact
                  SET revision = ?,
                      published_from_desk_hash = 'deprecated',
                      updated_at_ns = ?
                WHERE company_id = ? AND artifact_id = ? AND revision = ?""",
            (new_rev, ts, company_id, aid, prev_rev),
        )
        if cur.rowcount != 1:
            raise ConflictRefused(
                f"Concurrent revision conflict deprecating skill {aid}"
            )
        return {
            "artifact_id": aid,
            "slug": slug,
            "delta_kind": "DEPRECATE",
            "previous_revision": prev_rev,
            "previous_content_ref": prev_ref,
            "previous_content_sha256": prev_sha,
            "previous_status": prev_status,
            "previous_visibility": prev_visibility,
            "previous_channel_id": prev_channel_id,
            "visibility": prev_visibility,
            "channel_id": prev_channel_id,
            "new_revision": new_rev,
            "content_ref": prev_ref,
            "content_sha256": prev_sha,
            "status": "deprecated",
        }

    raise DomainRefused(f"Unsupported skill proposal delta_kind: {delta_kind!r}")


def rollback_skill_artifact(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    slug: str,
    expected_revision: int,
    actor_id: str,
    reason: str,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Roll back or quarantine a shared skill artifact strictly via approval.resolution_json history."""
    clean_slug = desk_fs.validate_slug(slug, "skill_slug")
    clean_reason = str(reason or "").strip()
    if not clean_reason:
        raise DomainRefused("skill.rollback requires a non-empty reason")
    if (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 1
    ):
        raise DomainRefused("skill.rollback expected_revision must be an integer >= 1")

    aid = _skill_artifact_id(company_id, clean_slug)
    row = conn.execute(
        "SELECT * FROM artifact WHERE company_id = ? AND artifact_id = ? AND kind = 'skill'",
        (company_id, aid),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Unknown skill artifact: {clean_slug}")
    curr_rev = int(row["revision"])
    if curr_rev != expected_revision:
        raise ConflictRefused(
            f"Skill '{clean_slug}' revision mismatch: expected {expected_revision}, actual {curr_rev}"
        )

    curr_ref = str(row["content_ref"])
    curr_sha = str(row["content_sha256"])
    curr_status = str(row["published_from_desk_hash"] or "active")
    curr_visibility = str(row["visibility"])
    curr_channel_id = str(row["channel_id"]) if row["channel_id"] is not None else None
    new_rev = expected_revision + 1
    ts = now_ns if now_ns is not None else time_ns()

    target_visibility = curr_visibility
    target_channel_id = curr_channel_id
    if expected_revision == 1:
        target_ref = curr_ref
        target_sha = curr_sha
        target_status = "deprecated"
    else:
        rows = conn.execute(
            """SELECT resolution_json
                 FROM approval
                WHERE company_id = ?
                  AND status = 'approved'
                  AND resolution_json IS NOT NULL
                  AND resolution_json LIKE ?
                ORDER BY updated_at_ns DESC, rowid DESC""",
            (company_id, f'%"{aid}"%'),
        ).fetchall()
        exact_match: dict[str, Any] | None = None
        fallback_match: dict[str, Any] | None = None
        for r in rows:
            try:
                parsed = json.loads(str(r["resolution_json"]))
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, Mapping) or parsed.get("artifact_id") != aid:
                continue
            prev_ref_cand = parsed.get("previous_content_ref")
            prev_sha_cand = parsed.get("previous_content_sha256")
            if not isinstance(prev_ref_cand, str) or not isinstance(prev_sha_cand, str):
                continue
            if parsed.get("new_revision") == expected_revision and exact_match is None:
                exact_match = dict(parsed)
                break
            if fallback_match is None:
                fallback_match = dict(parsed)
        chosen = exact_match or fallback_match
        if chosen is None:
            raise DomainRefused(
                f"No prior revision resolution record found for skill '{clean_slug}'"
            )
        target_ref = str(chosen["previous_content_ref"])
        target_sha = str(chosen["previous_content_sha256"])
        target_status = str(chosen.get("previous_status") or "active")
        if isinstance(chosen.get("previous_visibility"), str):
            target_visibility = str(chosen["previous_visibility"])
        if "previous_channel_id" in chosen:
            raw_prev_ch = chosen.get("previous_channel_id")
            target_channel_id = (
                str(raw_prev_ch)
                if isinstance(raw_prev_ch, str) and raw_prev_ch
                else None
            )

    cur = conn.execute(
        """UPDATE artifact
              SET content_ref = ?,
                  content_sha256 = ?,
                  visibility = ?,
                  channel_id = ?,
                  published_from_desk_hash = ?,
                  revision = ?,
                  updated_at_ns = ?
            WHERE company_id = ? AND artifact_id = ? AND revision = ?""",
        (
            target_ref,
            target_sha,
            target_visibility,
            target_channel_id,
            target_status,
            new_rev,
            ts,
            company_id,
            aid,
            expected_revision,
        ),
    )
    if cur.rowcount != 1:
        raise ConflictRefused(
            f"Concurrent revision conflict rolling back skill '{clean_slug}'"
        )

    resolution_data: dict[str, Any] = {
        "artifact_id": aid,
        "slug": clean_slug,
        "delta_kind": "ROLLBACK",
        "previous_revision": expected_revision,
        "previous_content_ref": curr_ref,
        "previous_content_sha256": curr_sha,
        "previous_status": curr_status,
        "previous_visibility": curr_visibility,
        "previous_channel_id": curr_channel_id,
        "visibility": target_visibility,
        "channel_id": target_channel_id,
        "new_revision": new_rev,
        "content_ref": target_ref,
        "content_sha256": target_sha,
        "status": target_status,
    }
    audit_payload = {
        _SKILL_ROLLBACK_KEY: {
            "artifact_id": aid,
            "slug": clean_slug,
            "reason": clean_reason,
        }
    }
    apr_id = f"apr-{uuid4().hex[:12]}"
    conn.execute(
        """INSERT INTO approval (
               approval_id, company_id, approval_kind, requester_id,
               target_principal_id, status, revision, payload_json,
               resolution_json, decided_by, created_at_ns, updated_at_ns
           ) VALUES (?, ?, 'board_approval', ?, ?, 'approved', 2, ?, ?, ?, ?, ?)""",
        (
            apr_id,
            company_id,
            actor_id,
            actor_id,
            json.dumps(audit_payload, sort_keys=True, separators=(",", ":")),
            json.dumps(resolution_data, sort_keys=True, separators=(",", ":")),
            actor_id,
            ts,
            ts,
        ),
    )

    publish_event(
        conn,
        company_id,
        topic="skill:rolled_back",
        producer_domain="core",
        actor_id=actor_id,
        resource_ref=f"skill:{clean_slug}",
        target_ids=(),
        correlation_id=f"skill-rb-{clean_slug}-{new_rev}",
        payload={
            "artifact_id": aid,
            "slug": clean_slug,
            "previous_revision": expected_revision,
            "new_revision": new_rev,
            "status": target_status,
            "reason": clean_reason,
        },
        occurred_at_ns=ts,
    )
    updated_art = get_artifact(conn, company_id, aid)
    return {
        "artifact": updated_art,
        "approval": get_approval(conn, company_id, apr_id),
        "resolution": resolution_data,
    }


def list_active_skill_artifacts(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    artifact_dir: Path | None = None,
    principal_id: str | None = None,
) -> dict[str, str]:
    """Return {slug: skill_markdown} for active shared skills visible to principal_id (or all if None)."""
    rows = conn.execute(
        """SELECT artifact_id, visibility, channel_id, content_ref
             FROM artifact
            WHERE company_id = ?
              AND kind = 'skill'
              AND COALESCE(published_from_desk_hash, '') != 'deprecated'
            ORDER BY artifact_id ASC""",
        (company_id,),
    ).fetchall()
    channel_access_cache: dict[str, bool] = {}

    def _principal_can_see_channel(cid_val: str) -> bool:
        if cid_val in channel_access_cache:
            return channel_access_cache[cid_val]
        ch = conn.execute(
            "SELECT visibility, members_json FROM channel WHERE company_id = ? AND channel_id = ?",
            (company_id, cid_val),
        ).fetchone()
        if ch is None:
            allowed = False
        elif str(ch["visibility"]) == "company":
            allowed = True
        else:
            allowed = principal_id in set(json.loads(ch["members_json"] or "[]"))
        channel_access_cache[cid_val] = allowed
        return allowed

    prefix = f"skill:{company_id}:"
    skills: dict[str, str] = {}
    for row in rows:
        if principal_id is not None:
            vis = str(row["visibility"] or "company")
            if vis == "company":
                pass
            elif vis == "project":
                art_ch = str(row["channel_id"] or "").strip()
                if not art_ch or not _principal_can_see_channel(art_ch):
                    continue
            else:
                continue
        aid = str(row["artifact_id"])
        if not aid.startswith(prefix):
            continue
        raw_slug = aid[len(prefix) :]
        try:
            slug = desk_fs.validate_slug(raw_slug, "skill_slug")
        except DomainRefused:
            continue
        ref = str(row["content_ref"] or "")
        body: str | None = None
        if ref.startswith("inline:"):
            body = ref[len("inline:") :]
        elif ref.startswith("file:") and artifact_dir is not None:
            blob_name = ref[len("file:") :]
            if "/" not in blob_name and "\\" not in blob_name and ".." not in blob_name:
                blob_path = artifact_dir.absolute() / blob_name
                if blob_path.is_file() and not blob_path.is_symlink():
                    body = blob_path.read_text(encoding="utf-8")
        if body is not None:
            skills[slug] = body
    return skills


def list_shared_skills_summary(
    conn: sqlite3.Connection,
    company_id: str,
) -> list[dict[str, Any]]:
    """Return Board-safe governance summaries for all shared company and project skills."""
    rows = conn.execute(
        """SELECT a.artifact_id, a.title, a.visibility, a.channel_id,
                  a.published_from_desk_hash, a.revision, a.author_id,
                  a.updated_at_ns, c.name AS channel_name
             FROM artifact a
             LEFT JOIN channel c
               ON c.company_id = a.company_id
              AND c.channel_id = a.channel_id
            WHERE a.company_id = ?
              AND a.kind = 'skill'
            ORDER BY a.artifact_id ASC""",
        (company_id,),
    ).fetchall()
    prefix = f"skill:{company_id}:"
    out: list[dict[str, Any]] = []
    for row in rows:
        aid = str(row["artifact_id"])
        if not aid.startswith(prefix):
            continue
        raw_slug = aid[len(prefix) :]
        try:
            slug = desk_fs.validate_slug(raw_slug, "skill_slug")
        except DomainRefused:
            continue
        vis = str(row["visibility"] or "company")
        status_flag = str(row["published_from_desk_hash"] or "active")
        status = "deprecated" if status_flag == "deprecated" else "active"
        ch_id = str(row["channel_id"]) if row["channel_id"] is not None else None
        ch_name = str(row["channel_name"]) if row["channel_name"] is not None else None
        out.append(
            {
                "artifact_id": aid,
                "slug": slug,
                "title": str(row["title"] or slug),
                "scope_kind": "project" if vis == "project" else "company",
                "visibility": vis,
                "channel_id": ch_id,
                "channel_name": ch_name,
                "revision": int(row["revision"] or 1),
                "status": status,
                "author_id": str(row["author_id"] or ""),
                "updated_at_ns": int(row["updated_at_ns"] or 0),
            }
        )
    return out


__all__ = [
    "COMPANY_CHARTER_ARTIFACT_ID",
    "apply_skill_artifact_decision",
    "create_approval",
    "decide_approval",
    "ensure_channel",
    "extract_mentions",
    "get_approval",
    "get_artifact",
    "list_active_skill_artifacts",
    "list_shared_skills_summary",
    "list_approvals",
    "list_artifacts",
    "list_channels",
    "list_messages",
    "post_message",
    "propose_skill_artifact",
    "publish_artifact",
    "read_company_charter",
    "redact_for_shared_scope",
    "rollback_skill_artifact",
    "transfer_artifact",
    "transfer_artifacts_on_retirement",
]
