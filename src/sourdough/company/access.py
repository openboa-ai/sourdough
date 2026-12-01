"""Primitive 1: Identity & Policy (principal, role, grant, pause).

Enforces single-grant evaluation (zero cross-grant splicing), role+grant resource
intersection, delegation attenuation ceilings, live JIT expiration/revocation,
and unconditional company:all Pause semantics.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import AuthorizationRefused, ConflictRefused, DomainRefused
from ..foundation.contracts import PrincipalKind


def match_pattern(pattern: str, value: str) -> bool:
    """Match an action or resource pattern (exact, '*', or trailing '*' prefix glob)."""
    pat = (pattern or "").strip()
    val = (value or "").strip()
    if not pat:
        return False
    if pat == "*":
        return True
    if pat.endswith("*"):
        return val.startswith(pat[:-1])
    return pat == val


def _normalize_role_entries(
    action_patterns: Sequence[str | Mapping[str, Any]],
) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for item in action_patterns:
        if isinstance(item, str):
            act = item.strip()
            if not act:
                raise DomainRefused("Role action_pattern cannot be empty")
            entries.append({"action_pattern": act, "resource_pattern": "*"})
        elif isinstance(item, Mapping):
            act = str(item.get("action_pattern") or item.get("action") or "").strip()
            res = str(item.get("resource_pattern") or "*").strip() or "*"
            if not act:
                raise DomainRefused("Role entry requires non-empty action_pattern")
            entries.append({"action_pattern": act, "resource_pattern": res})
        else:
            raise DomainRefused(
                "Role action_patterns entries must be strings or objects"
            )
    if not entries:
        raise DomainRefused("Role requires at least one action pattern")
    return entries


def _is_pattern_subset(child: str, parent: str) -> bool:
    """Return True iff every value matching child also matches parent."""
    c = (child or "").strip()
    p = (parent or "").strip()
    if not c or not p:
        return False
    if p == "*":
        return True
    if p.endswith("*"):
        prefix = p[:-1]
        if c == "*":
            return False
        if c.endswith("*"):
            return c[:-1].startswith(prefix)
        return c.startswith(prefix)
    return not c.endswith("*") and c == p


def patterns_overlap(pattern_a: str, pattern_b: str) -> bool:
    """Return True iff there exists at least one non-empty string matching both patterns."""
    return _is_pattern_subset(pattern_a, pattern_b) or _is_pattern_subset(
        pattern_b, pattern_a
    )


# ============================================================================
# PRINCIPALS
# ============================================================================


_SAFE_PRINCIPAL_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")


def validate_principal_id(value: str, label: str = "principal_id") -> str:
    """Validate that a principal/company identifier is a single safe non-path identifier."""
    clean = (value or "").strip()
    if not clean or _SAFE_PRINCIPAL_ID_RE.fullmatch(clean) is None:
        raise DomainRefused(
            f"Invalid {label}: must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{{0,63}}$"
        )
    return clean


def create_principal(
    conn: sqlite3.Connection,
    *,
    company_id: str,
    kind: PrincipalKind,
    display_name: str,
    principal_id: str | None = None,
    title: str = "",
    manager_id: str | None = None,
    runtime_binding: Mapping[str, Any] | None = None,
    desk_path: str | None = None,
    last_event_seq: int = 0,
    metadata: Mapping[str, Any] | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    pid = validate_principal_id(principal_id or uuid4().hex, "principal_id")
    company_id = validate_principal_id(company_id, "company_id")
    name = (display_name or "").strip()
    if not name:
        raise DomainRefused("display_name must be non-empty")
    ts = now_ns if now_ns is not None else time_ns()
    binding_json = (
        json.dumps(dict(runtime_binding), sort_keys=True, separators=(",", ":"))
        if runtime_binding is not None
        else None
    )
    meta_json = json.dumps(dict(metadata or {}), sort_keys=True, separators=(",", ":"))
    conn.execute(
        """INSERT INTO principal (
               principal_id, company_id, kind, display_name, title, manager_id,
               status, runtime_binding_json, desk_path, next_fencing_token,
               last_event_seq, metadata_json, created_at_ns, retired_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, 1, ?, ?, ?, NULL)""",
        (
            pid,
            company_id,
            kind,
            name,
            title.strip(),
            manager_id,
            binding_json,
            desk_path,
            max(0, int(last_event_seq)),
            meta_json,
            ts,
        ),
    )
    return get_principal(conn, company_id, pid)


def advance_principal_event_seq(
    conn: sqlite3.Connection,
    company_id: str,
    principal_id: str,
    last_event_seq: int,
) -> None:
    """Advance an agent's single consumer offset monotonically."""
    conn.execute(
        """UPDATE principal
              SET last_event_seq = MAX(last_event_seq, ?)
            WHERE company_id = ? AND principal_id = ?""",
        (max(0, int(last_event_seq)), company_id, principal_id),
    )


def get_principal(
    conn: sqlite3.Connection,
    company_id: str,
    principal_id: str,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM principal WHERE company_id = ? AND principal_id = ?",
        (company_id, principal_id),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Principal not found: {principal_id}")
    return _principal_row_to_dict(row)


def find_principal(
    conn: sqlite3.Connection,
    company_id: str,
    principal_id: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM principal WHERE company_id = ? AND principal_id = ?",
        (company_id, principal_id),
    ).fetchone()
    return _principal_row_to_dict(row) if row is not None else None


def list_principals(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    kind: PrincipalKind | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: list[Any] = [company_id]
    if kind is not None:
        clauses.append("kind = ?")
        params.append(kind)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    rows = conn.execute(
        f"SELECT * FROM principal WHERE {' AND '.join(clauses)} ORDER BY created_at_ns ASC, principal_id ASC",
        params,
    ).fetchall()
    return [_principal_row_to_dict(r) for r in rows]


def update_runtime_binding(
    conn: sqlite3.Connection,
    company_id: str,
    principal_id: str,
    runtime_binding: Mapping[str, Any],
) -> dict[str, Any]:
    provider = str(runtime_binding.get("provider") or "").strip()
    model = str(runtime_binding.get("model") or "").strip()
    adapter = str(runtime_binding.get("adapter") or "").strip()
    profile_id = str(runtime_binding.get("profile_id") or "default").strip()
    if not provider or not model or not adapter:
        raise DomainRefused(
            "runtime_binding requires non-empty provider, model, and adapter"
        )
    normalized = {
        "provider": provider,
        "model": model,
        "adapter": adapter,
        "profile_id": profile_id,
    }
    cur = conn.execute(
        """UPDATE principal
              SET runtime_binding_json = ?
            WHERE company_id = ? AND principal_id = ? AND status = 'active'""",
        (
            json.dumps(normalized, sort_keys=True, separators=(",", ":")),
            company_id,
            principal_id,
        ),
    )
    if cur.rowcount != 1:
        raise DomainRefused(f"Active principal not found: {principal_id}")
    return get_principal(conn, company_id, principal_id)


def retire_principal_record(
    conn: sqlite3.Connection,
    company_id: str,
    principal_id: str,
    *,
    now_ns: int | None = None,
) -> dict[str, Any]:
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE principal
              SET status = 'retired', retired_at_ns = ?
            WHERE company_id = ? AND principal_id = ? AND status = 'active'""",
        (ts, company_id, principal_id),
    )
    if cur.rowcount != 1:
        raise DomainRefused(
            f"Active principal not found for retirement: {principal_id}"
        )
    return get_principal(conn, company_id, principal_id)


def _principal_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    raw_binding = data.get("runtime_binding_json")
    data["runtime_binding"] = json.loads(raw_binding) if raw_binding else None
    data["metadata"] = json.loads(data.get("metadata_json") or "{}")
    return data


# ============================================================================
# ROLES & GRANTS
# ============================================================================


def create_role(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    name: str,
    action_patterns: Sequence[str | Mapping[str, Any]],
    created_by: str,
    role_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    clean_name = (name or "").strip()
    if not clean_name:
        raise DomainRefused("Role name must be non-empty")
    entries = _normalize_role_entries(action_patterns)
    rid = (role_id or f"role-{uuid4().hex[:12]}").strip()
    ts = now_ns if now_ns is not None else time_ns()
    conn.execute(
        """INSERT INTO role (
               role_id, company_id, name, action_patterns_json, revision,
               created_by, created_at_ns
           ) VALUES (?, ?, ?, ?, 1, ?, ?)""",
        (
            rid,
            company_id,
            clean_name,
            json.dumps(entries, sort_keys=True, separators=(",", ":")),
            created_by,
            ts,
        ),
    )
    return get_role(conn, company_id, rid)


def get_role(
    conn: sqlite3.Connection,
    company_id: str,
    role_id: str,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM role WHERE company_id = ? AND role_id = ?",
        (company_id, role_id),
    ).fetchone()
    if row is None:
        raise DomainRefused(f"Role not found: {role_id}")
    out = dict(row)
    out["action_patterns"] = json.loads(out["action_patterns_json"])
    return out


def find_role_by_name(
    conn: sqlite3.Connection,
    company_id: str,
    name: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM role WHERE company_id = ? AND name = ?",
        (company_id, name.strip()),
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["action_patterns"] = json.loads(out["action_patterns_json"])
    return out


def list_roles(conn: sqlite3.Connection, company_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM role WHERE company_id = ? ORDER BY name ASC",
        (company_id,),
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["action_patterns"] = json.loads(item["action_patterns_json"])
        result.append(item)
    return result


def _active_effective_pairs(
    conn: sqlite3.Connection,
    company_id: str,
    principal_id: str,
    now_ns: int,
) -> list[tuple[str, str, int | None]]:
    """Return effective (action_pattern, resource_pattern, expires_at_ns) tuples for active grants."""
    rows = conn.execute(
        """SELECT g.role_id, g.action_pattern, g.resource_pattern, g.expires_at_ns,
                  r.action_patterns_json
             FROM "grant" g
             LEFT JOIN role r
               ON r.company_id = g.company_id AND r.role_id = g.role_id
            WHERE g.company_id = ?
              AND g.principal_id = ?
              AND g.revoked_at_ns IS NULL
              AND (g.expires_at_ns IS NULL OR g.expires_at_ns > ?)""",
        (company_id, principal_id, now_ns),
    ).fetchall()
    pairs: list[tuple[str, str, int | None]] = []
    for row in rows:
        grant_res = str(row["resource_pattern"] or "*")
        grant_exp = (
            int(row["expires_at_ns"]) if row["expires_at_ns"] is not None else None
        )
        if row["role_id"] is not None:
            entries = json.loads(row["action_patterns_json"] or "[]")
            for entry in entries:
                act = str(entry["action_pattern"])
                entry_res = str(entry.get("resource_pattern") or "*")
                # Intersection of role resource_pattern and grant resource_pattern:
                if _is_pattern_subset(grant_res, entry_res):
                    effective_res = grant_res
                elif _is_pattern_subset(entry_res, grant_res):
                    effective_res = entry_res
                else:
                    continue
                pairs.append((act, effective_res, grant_exp))
        elif row["action_pattern"] is not None:
            pairs.append((str(row["action_pattern"]), grant_res, grant_exp))
    return pairs


def _check_delegation_attenuation(
    conn: sqlite3.Connection,
    company_id: str,
    granter_id: str,
    requested_pairs: Sequence[tuple[str, str]],
    now_ns: int,
    *,
    requested_expires_at_ns: int | None = None,
) -> None:
    """Ensure granter cannot delegate authority or lifetime exceeding its own active grants."""
    granter = get_principal(conn, company_id, granter_id)
    if granter["status"] != "active":
        raise AuthorizationRefused(f"Granter principal is not active: {granter_id}")
    if granter["kind"] in ("company", "board", "service"):
        return
    granter_pairs = _active_effective_pairs(conn, company_id, granter_id, now_ns)
    for req_action, req_resource in requested_pairs:
        covered = any(
            _is_pattern_subset(req_action, g_act)
            and _is_pattern_subset(req_resource, g_res)
            and (
                g_exp is None
                or (
                    requested_expires_at_ns is not None
                    and requested_expires_at_ns <= g_exp
                )
            )
            for g_act, g_res, g_exp in granter_pairs
        )
        if not covered:
            raise AuthorizationRefused(
                f"Delegation attenuation refused: {granter_id} does not hold "
                f"({req_action}, {req_resource}) covering requested lifetime"
            )


def issue_grant(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    principal_id: str,
    granted_by: str,
    role_id: str | None = None,
    action_pattern: str | None = None,
    resource_pattern: str = "*",
    approval_id: str | None = None,
    expires_at_ns: int | None = None,
    enforce_attenuation: bool = True,
    grant_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    if (role_id is None and action_pattern is None) or (
        role_id is not None and action_pattern is not None
    ):
        raise DomainRefused(
            "Grant must specify exactly one of role_id or action_pattern"
        )
    target = get_principal(conn, company_id, principal_id)
    if target["status"] != "active":
        raise DomainRefused(f"Cannot issue grant to retired principal: {principal_id}")
    res_pat = (resource_pattern or "*").strip() or "*"
    ts = now_ns if now_ns is not None else time_ns()
    if expires_at_ns is not None and expires_at_ns <= ts:
        raise DomainRefused("Grant expires_at_ns must be in the future")

    requested_pairs: list[tuple[str, str]] = []
    if role_id is not None:
        role = get_role(conn, company_id, role_id)
        for entry in role["action_patterns"]:
            entry_res = str(entry.get("resource_pattern") or "*")
            if _is_pattern_subset(res_pat, entry_res):
                eff_res = res_pat
            elif _is_pattern_subset(entry_res, res_pat):
                eff_res = entry_res
            else:
                continue
            requested_pairs.append((str(entry["action_pattern"]), eff_res))
        if not requested_pairs:
            raise DomainRefused(
                "Grant resource_pattern has empty intersection with role entries"
            )
    else:
        act_pat = (action_pattern or "").strip()
        if not act_pat:
            raise DomainRefused("Direct grant action_pattern must be non-empty")
        requested_pairs.append((act_pat, res_pat))
        action_pattern = act_pat

    if enforce_attenuation:
        _check_delegation_attenuation(
            conn,
            company_id,
            granted_by,
            requested_pairs,
            ts,
            requested_expires_at_ns=expires_at_ns,
        )

    gid = (grant_id or f"grant-{uuid4().hex[:12]}").strip()
    conn.execute(
        """INSERT INTO "grant" (
               grant_id, company_id, principal_id, role_id, action_pattern,
               resource_pattern, granted_by, approval_id, expires_at_ns,
               revoked_at_ns, created_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)""",
        (
            gid,
            company_id,
            principal_id,
            role_id,
            action_pattern,
            res_pat,
            granted_by,
            approval_id,
            expires_at_ns,
            ts,
        ),
    )
    row = conn.execute(
        'SELECT * FROM "grant" WHERE company_id = ? AND grant_id = ?',
        (company_id, gid),
    ).fetchone()
    return dict(row)


def revoke_grant(
    conn: sqlite3.Connection,
    company_id: str,
    grant_id: str,
    *,
    now_ns: int | None = None,
) -> bool:
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE "grant"
              SET revoked_at_ns = ?
            WHERE company_id = ? AND grant_id = ? AND revoked_at_ns IS NULL""",
        (ts, company_id, grant_id),
    )
    return cur.rowcount == 1


def revoke_all_principal_grants(
    conn: sqlite3.Connection,
    company_id: str,
    principal_id: str,
    *,
    role_id: str | None = None,
    now_ns: int | None = None,
) -> int:
    ts = now_ns if now_ns is not None else time_ns()
    if role_id is not None:
        cur = conn.execute(
            """UPDATE "grant"
                  SET revoked_at_ns = ?
                WHERE company_id = ? AND principal_id = ? AND role_id = ? AND revoked_at_ns IS NULL""",
            (ts, company_id, principal_id, role_id),
        )
    else:
        cur = conn.execute(
            """UPDATE "grant"
                  SET revoked_at_ns = ?
                WHERE company_id = ? AND principal_id = ? AND revoked_at_ns IS NULL""",
            (ts, company_id, principal_id),
        )
    return int(cur.rowcount)


def list_active_grants(
    conn: sqlite3.Connection,
    company_id: str,
    principal_id: str,
    *,
    now_ns: int | None = None,
) -> list[dict[str, Any]]:
    ts = now_ns if now_ns is not None else time_ns()
    rows = conn.execute(
        """SELECT g.*, r.name AS role_name, r.action_patterns_json AS role_action_patterns_json
             FROM "grant" g
             LEFT JOIN role r
               ON r.company_id = g.company_id AND r.role_id = g.role_id
            WHERE g.company_id = ?
              AND g.principal_id = ?
              AND g.revoked_at_ns IS NULL
              AND (g.expires_at_ns IS NULL OR g.expires_at_ns > ?)
            ORDER BY g.created_at_ns ASC, g.grant_id ASC""",
        (company_id, principal_id, ts),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if item.get("role_action_patterns_json"):
            item["role_action_patterns"] = json.loads(item["role_action_patterns_json"])
        else:
            item["role_action_patterns"] = []
        out.append(item)
    return out


def list_effective_grant_pairs(
    conn: sqlite3.Connection,
    company_id: str,
    principal_id: str,
    *,
    now_ns: int | None = None,
) -> list[tuple[str, str]]:
    """Return active non-expired (action_pattern, resource_pattern) pairs for capability discovery."""
    ts = now_ns if now_ns is not None else time_ns()
    return [
        (act, res)
        for act, res, _exp in _active_effective_pairs(
            conn, company_id, principal_id, ts
        )
    ]


def evaluate_grant(
    conn: sqlite3.Connection,
    company_id: str,
    principal_id: str,
    action: str,
    resource_ref: str,
    *,
    now_ns: int | None = None,
) -> bool:
    """Default-deny single-Grant evaluation (zero cross-grant splicing).

    A single active Grant row (and for role grants, a single role entry intersected with
    the grant's resource_pattern) must cover BOTH action and resource_ref.
    """
    ts = now_ns if now_ns is not None else time_ns()
    rows = conn.execute(
        """SELECT g.role_id, g.action_pattern, g.resource_pattern, r.action_patterns_json
             FROM "grant" g
             LEFT JOIN role r
               ON r.company_id = g.company_id AND r.role_id = g.role_id
            WHERE g.company_id = ?
              AND g.principal_id = ?
              AND g.revoked_at_ns IS NULL
              AND (g.expires_at_ns IS NULL OR g.expires_at_ns > ?)""",
        (company_id, principal_id, ts),
    ).fetchall()
    target_res = resource_ref or "*"
    for row in rows:
        grant_res = str(row["resource_pattern"] or "*")
        if not match_pattern(grant_res, target_res):
            continue
        if row["role_id"] is not None:
            entries = json.loads(row["action_patterns_json"] or "[]")
            for entry in entries:
                entry_act = str(entry["action_pattern"])
                entry_res = str(entry.get("resource_pattern") or "*")
                if match_pattern(entry_act, action) and match_pattern(
                    entry_res, target_res
                ):
                    return True
        elif row["action_pattern"] is not None:
            if match_pattern(str(row["action_pattern"]), action):
                return True
    return False


# ============================================================================
# PAUSE (PR #210 aligned: unconditional company:all + per-cause CAS release)
# ============================================================================


def activate_pause(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    triggered_by: str,
    reason: str,
    scope_ref: str = "company:all",
    cause_category: str = "board_pause",
    pause_id: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    if cause_category not in ("board_pause", "emergency_shutdown", "safety_hold"):
        raise DomainRefused(f"Unsupported pause cause_category: {cause_category!r}")
    clean_scope = (scope_ref or "company:all").strip()
    clean_reason = (reason or "").strip()
    if not clean_scope or not clean_reason:
        raise DomainRefused("Pause scope_ref and reason must be non-empty")
    pid = (pause_id or f"pause-{uuid4().hex[:12]}").strip()
    ts = now_ns if now_ns is not None else time_ns()
    conn.execute(
        """INSERT INTO pause (
               pause_id, company_id, scope_ref, revision, cause_category,
               reason, status, triggered_by, released_by, created_at_ns, released_at_ns
           ) VALUES (?, ?, ?, 1, ?, ?, 'active', ?, NULL, ?, NULL)""",
        (pid, company_id, clean_scope, cause_category, clean_reason, triggered_by, ts),
    )
    row = conn.execute(
        "SELECT * FROM pause WHERE company_id = ? AND pause_id = ?",
        (company_id, pid),
    ).fetchone()
    return dict(row)


def release_pause(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    pause_id: str,
    expected_revision: int,
    released_by: str,
    now_ns: int | None = None,
) -> dict[str, Any]:
    ts = now_ns if now_ns is not None else time_ns()
    cur = conn.execute(
        """UPDATE pause
              SET status = 'released',
                  revision = revision + 1,
                  released_by = ?,
                  released_at_ns = ?
            WHERE company_id = ?
              AND pause_id = ?
              AND revision = ?
              AND status = 'active'""",
        (released_by, ts, company_id, pause_id, int(expected_revision)),
    )
    if cur.rowcount != 1:
        raise ConflictRefused(
            f"Pause CAS release failed for {pause_id} at expected_revision={expected_revision}"
        )
    row = conn.execute(
        "SELECT * FROM pause WHERE company_id = ? AND pause_id = ?",
        (company_id, pause_id),
    ).fetchone()
    return dict(row)


def is_paused(
    conn: sqlite3.Connection,
    company_id: str,
    scope_ref: str = "company:all",
) -> bool:
    """Return True if ANY active company:all pause OR matching scope_ref pause exists."""
    rows = conn.execute(
        """SELECT scope_ref
             FROM pause
            WHERE company_id = ? AND status = 'active'""",
        (company_id,),
    ).fetchall()
    for row in rows:
        active_scope = str(row["scope_ref"])
        if active_scope == "company:all":
            return True
        if scope_ref != "company:all" and match_pattern(active_scope, scope_ref):
            return True
    return False


def list_active_pauses(
    conn: sqlite3.Connection,
    company_id: str,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT * FROM pause
            WHERE company_id = ? AND status = 'active'
            ORDER BY created_at_ns ASC, pause_id ASC""",
        (company_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def list_pauses(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT * FROM pause
            WHERE company_id = ?
            ORDER BY created_at_ns DESC, pause_id DESC
            LIMIT ?""",
        (company_id, max(1, min(200, int(limit)))),
    ).fetchall()
    return [dict(r) for r in rows]


__all__ = [
    "activate_pause",
    "advance_principal_event_seq",
    "create_principal",
    "create_role",
    "evaluate_grant",
    "find_principal",
    "find_role_by_name",
    "get_principal",
    "get_role",
    "is_paused",
    "issue_grant",
    "list_active_grants",
    "list_active_pauses",
    "list_effective_grant_pairs",
    "list_pauses",
    "list_principals",
    "list_roles",
    "match_pattern",
    "patterns_overlap",
    "release_pause",
    "retire_principal_record",
    "revoke_all_principal_grants",
    "revoke_grant",
    "update_runtime_binding",
    "validate_principal_id",
]
