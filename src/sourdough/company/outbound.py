"""Secrets/Connectors registry, `OutboundGateway`, MCP rug-pull guard, and Query-First reconcile."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Final

from sourdough.company.runtime import (
    CompanyRuntime,
    add_budget_window,
    assert_company_active,
    get_company_required,
    read_budget_window,
    release_financial_window,
    row_to_agent,
    row_to_connector,
    row_to_external_action,
    row_to_secret,
    row_to_work,
    write_audit,
)
from sourdough.company.work import append_work_update_tx, record_finding
from sourdough.domain.clock import utc_month_key, utc_window_key
from sourdough.domain.errors import (
    ConflictError,
    ExternalGatewayError,
    ForbiddenError,
    InvariantError,
    NotFoundError,
    RateLimitError,
    ValidationError,
)
from sourdough.domain.ids import new_id
from sourdough.domain.policy import (
    canonical_json_sha256,
    classify_external_operation,
    evaluate_financial_stop,
    extract_json_pointer_micros,
    is_connector_allowed_for_agent,
    match_external_operation_rule,
    normalize_http_connector_path,
    validate_slug,
)
from sourdough.domain.scheduling import check_commons_quota
from sourdough.platform.egress.http_client import build_auth_headers, dispatch_connector_http
from sourdough.platform.egress.mcp_client import (
    McpRugPullError,
    call_mcp_tool,
    discover_mcp_tools,
)

if TYPE_CHECKING:
    from sourdough.domain.types import (
        ActionRisk,
        AgentRecord,
        CompanyRecord,
        ConnectorKind,
        ConnectorRecord,
        ExternalActionRecord,
        OperationRule,
        ReconcileProbeStatus,
        SecretRecord,
        SecretScope,
        WorkMode,
        WorkPriority,
        WorkRecord,
    )
    from sourdough.platform.db import WriteTransaction
    from sourdough.platform.egress.mcp_client import DiscoveredMcpTool


def upsert_secret(
    rt: CompanyRuntime,
    *,
    slug: str,
    scope: SecretScope,
    plaintext: str,
) -> SecretRecord:
    """Create or version-rotate a server-side encrypted secret (`connector` or `llm_provider`)."""
    clean_slug = validate_slug(slug, label="secret_slug")
    if not plaintext:
        raise ValidationError("invalid_secret", "Secret plaintext cannot be empty.")
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        get_company_required(rt, tx=tx)
        existing = tx.fetchone("SELECT * FROM secrets WHERE slug = ?", (clean_slug,))
        if existing is None:
            sid = new_id("secret")
            version = 1
            rt.secret_store.put(sid, version, plaintext)
            tx.execute(
                """
                INSERT INTO secrets
                  (secret_id, slug, scope, version, status, created_at)
                VALUES (?, ?, ?, 1, 'active', ?)
                """,
                (sid, clean_slug, scope, now),
            )
            ev_type = "secret.created"
        else:
            prev = row_to_secret(dict(existing))
            if prev.scope != scope:
                raise ConflictError(
                    "secret_scope_mismatch",
                    f"Secret {clean_slug!r} already bound to scope {prev.scope!r}.",
                )
            sid = prev.secret_id
            version = prev.version + 1
            rt.secret_store.put(sid, version, plaintext)
            tx.execute(
                """
                UPDATE secrets
                SET version = ?, status = 'active', rotated_at = ?, revoked_at = NULL
                WHERE secret_id = ?
                """,
                (version, now, sid),
            )
            ev_type = "secret.rotated"
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type=ev_type,
            resource_type="secret",
            resource_id=sid,
            detail={"slug": clean_slug, "scope": scope, "version": version},
        )
        row = tx.fetchone("SELECT * FROM secrets WHERE secret_id = ?", (sid,))
    rt.scrubber.register_secret(sid, plaintext)
    if scope == "connector":
        rt.invalidate_mcp_tool_cache()
    if row is None:
        raise NotFoundError("secret_not_found", "Upserted secret missing.")
    return row_to_secret(dict(row))


def revoke_secret(rt: CompanyRuntime, secret_id: str) -> SecretRecord:
    """Immediately delete ciphertext from `SecretStore` while keeping scrubber drain active."""
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        row = tx.fetchone("SELECT * FROM secrets WHERE secret_id = ?", (secret_id,))
        if row is None:
            raise NotFoundError("secret_not_found", f"Secret {secret_id!r} not found.")
        tx.execute(
            "UPDATE secrets SET status = 'revoked', revoked_at = ? WHERE secret_id = ?",
            (now, secret_id),
        )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="secret.revoked",
            resource_type="secret",
            resource_id=secret_id,
        )
        updated = tx.fetchone("SELECT * FROM secrets WHERE secret_id = ?", (secret_id,))
    rt.secret_store.delete(secret_id)
    rt.scrubber.revoke_secret(secret_id)
    rt.invalidate_mcp_tool_cache()
    if updated is None:
        raise NotFoundError("secret_not_found", f"Secret {secret_id!r} missing.")
    return row_to_secret(dict(updated))


def list_secrets(rt: CompanyRuntime) -> tuple[SecretRecord, ...]:
    """List server-side secret metadata (never returning plaintext)."""
    rows = rt.db.fetchall("SELECT * FROM secrets ORDER BY slug LIMIT 200")
    return tuple(row_to_secret(dict(r)) for r in rows)


def _validate_connector_secret_scope(
    tx_secret_row: Mapping[str, object] | None, *, label: str
) -> str | None:
    if tx_secret_row is None:
        return None
    sec = row_to_secret(tx_secret_row)
    if sec.scope != "connector":
        raise ForbiddenError(
            "secret_scope_violation",
            f"Connector {label} must reference a scope='connector' secret (got {sec.scope!r}).",
        )
    if sec.status != "active":
        raise ConflictError("secret_revoked", f"Secret {sec.slug!r} is revoked.")
    return sec.secret_id


_VALID_ACTION_RISKS: frozenset[str] = frozenset({"read", "external_write", "financial"})


def _validate_str_seq(raw: object, *, label: str, strip: bool = False) -> list[str]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise ValidationError("invalid_connector_config", f"{label} must be a list of strings.")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError(
                "invalid_connector_config", f"{label} items must be non-empty strings."
            )
        out.append(item.strip() if strip else item)
    return out


def _validate_optional_str(raw: object, *, label: str, strip: bool = False) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValidationError("invalid_connector_config", f"{label} must be a non-empty string.")
    return raw.strip() if strip else raw


def _validate_amount_pointer(raw: object, *, label: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.startswith("/"):
        raise ValidationError(
            "invalid_connector_config", f"{label} must be a string starting with '/'."
        )
    return raw


def _validate_operation_rules(raw: object) -> list[dict[str, object]]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise ValidationError("invalid_connector_config", "operation_rules must be a list.")
    validated: list[dict[str, object]] = []
    for idx, rule in enumerate(raw):
        if not isinstance(rule, Mapping):
            raise ValidationError(
                "invalid_connector_config", f"operation_rules[{idx}] must be an object."
            )
        risk = rule.get("action_risk")
        if not isinstance(risk, str) or risk not in _VALID_ACTION_RISKS:
            raise ValidationError(
                "invalid_connector_config",
                f"operation_rules[{idx}].action_risk must be one of "
                f"{sorted(_VALID_ACTION_RISKS)!r}.",
            )
        req_app = rule.get("requires_approval", False)
        if not isinstance(req_app, bool):
            raise ValidationError(
                "invalid_connector_config",
                f"operation_rules[{idx}].requires_approval must be a boolean.",
            )
        methods = _validate_str_seq(
            rule.get("methods", ()), label=f"operation_rules[{idx}].methods", strip=True
        )
        path_prefix = _validate_optional_str(
            rule.get("path_prefix"), label=f"operation_rules[{idx}].path_prefix"
        )
        tool_name = _validate_optional_str(
            rule.get("tool_name"), label=f"operation_rules[{idx}].tool_name"
        )
        amt_ptr = _validate_amount_pointer(
            rule.get("amount_json_pointer"), label=f"operation_rules[{idx}].amount_json_pointer"
        )
        entry: dict[str, object] = {
            "action_risk": risk,
            "requires_approval": req_app,
            "methods": methods,
        }
        if path_prefix is not None:
            entry["path_prefix"] = path_prefix
        if tool_name is not None:
            entry["tool_name"] = tool_name
        if amt_ptr is not None:
            entry["amount_json_pointer"] = amt_ptr
        validated.append(entry)
    return validated


_RFC7230_HEADER_RE: Final[re.Pattern[str]] = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _validate_reconcile_rules(raw: object, *, kind: ConnectorKind) -> list[dict[str, object]]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise ValidationError("invalid_connector_config", "reconcile_rules must be a list.")
    validated: list[dict[str, object]] = []
    for idx, rule in enumerate(raw):
        if not isinstance(rule, Mapping):
            raise ValidationError(
                "invalid_connector_config", f"reconcile_rules[{idx}] must be an object."
            )
        method = _validate_optional_str(
            rule.get("method", "GET"), label=f"reconcile_rules[{idx}].method", strip=True
        )
        path_tpl = rule.get("path_template", "")
        if not isinstance(path_tpl, str):
            raise ValidationError(
                "invalid_connector_config",
                f"reconcile_rules[{idx}].path_template must be a string.",
            )
        tool_name = _validate_optional_str(
            rule.get("tool_name"), label=f"reconcile_rules[{idx}].tool_name"
        )
        if kind == "http":
            if not path_tpl.strip():
                raise ValidationError(
                    "invalid_connector_config",
                    f"reconcile_rules[{idx}].path_template must be non-empty for HTTP connectors.",
                )
            try:
                normalize_http_connector_path(path_tpl.replace("{idempotency_key}", "probe"))
            except ValidationError as exc:
                raise ValidationError(
                    "invalid_connector_config",
                    f"reconcile_rules[{idx}].path_template is invalid: {exc.message}",
                ) from exc
        elif tool_name is None and not path_tpl.strip():
            raise ValidationError(
                "invalid_connector_config",
                f"reconcile_rules[{idx}] requires tool_name or path_template.",
            )
        c_field = _validate_optional_str(
            rule.get("committed_field", "status"),
            label=f"reconcile_rules[{idx}].committed_field",
        )
        c_vals = _validate_str_seq(
            rule.get("committed_values", ("committed",)),
            label=f"reconcile_rules[{idx}].committed_values",
        )
        f_vals = _validate_str_seq(
            rule.get("failed_values", ("failed", "not_found")),
            label=f"reconcile_rules[{idx}].failed_values",
        )
        entry: dict[str, object] = {
            "method": method or "GET",
            "path_template": path_tpl,
            "committed_field": c_field or "status",
            "committed_values": c_vals,
            "failed_values": f_vals,
        }
        if tool_name is not None:
            entry["tool_name"] = tool_name
        validated.append(entry)
    return validated


def _validate_rate_limit_policy(raw: object) -> dict[str, int] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValidationError("invalid_connector_config", "rate_limit_policy must be an object.")
    defaults: dict[str, int] = {
        "window_seconds": 3600,
        "max_calls": 100,
        "per_agent_max_calls": 50,
        "p1_reserved_calls": 10,
    }
    parsed: dict[str, int] = {}
    for key, default in defaults.items():
        val = raw.get(key, default)
        min_val = 0 if key == "p1_reserved_calls" else 1
        if not isinstance(val, int) or isinstance(val, bool) or val < min_val:
            raise ValidationError(
                "invalid_connector_config",
                f"rate_limit_policy.{key} must be an integer >= {min_val}.",
            )
        parsed[key] = val
    if parsed["p1_reserved_calls"] > parsed["max_calls"]:
        raise ValidationError(
            "invalid_connector_config",
            "rate_limit_policy.p1_reserved_calls cannot exceed max_calls.",
        )
    return parsed


def _validate_header_auth(cfg: Mapping[str, object]) -> None:
    header = cfg.get("header", "X-API-Key")
    prefix = cfg.get("prefix", "")
    if not isinstance(header, str) or not _RFC7230_HEADER_RE.fullmatch(header.strip()):
        raise ValidationError(
            "invalid_auth_injection",
            "auth_injection.header must be a valid ASCII HTTP header token.",
        )
    if (
        not isinstance(prefix, str)
        or not prefix.isascii()
        or any(ch in prefix for ch in "\r\n\x00")
    ):
        raise ValidationError(
            "invalid_auth_injection",
            "auth_injection.prefix must be an ASCII string without control characters.",
        )


def _validate_auth_injection(raw: object) -> dict[str, object] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValidationError("invalid_connector_config", "auth_injection must be an object.")
    cfg = dict(raw)
    kind = cfg.get("kind", "bearer")
    if not isinstance(kind, str) or kind.lower() not in {"bearer", "header", "basic"}:
        raise ValidationError(
            "invalid_auth_injection", f"Unsupported auth injection kind: {kind!r}"
        )
    low = kind.lower()
    if low == "header":
        _validate_header_auth(cfg)
    elif low == "basic":
        username = cfg.get("username", "")
        if not isinstance(username, str) or any(ch in username for ch in ":\r\n\x00"):
            raise ValidationError(
                "invalid_auth_injection",
                "auth_injection.username must be a string without ':', CR, LF, or NUL.",
            )
    try:
        dumped = json.dumps(cfg)
    except TypeError as exc:
        raise ValidationError("invalid_auth_injection", f"auth_injection not JSON: {exc}") from exc
    build_auth_headers(dumped, "validation-probe")
    return cfg


def create_connector(
    rt: CompanyRuntime,
    *,
    slug: str,
    kind: ConnectorKind,
    base_url: str,
    allowed_hosts: Sequence[str] = (),
    allowed_methods: Sequence[str] = (),
    allowed_paths: Sequence[str] = (),
    allowed_tools: Sequence[str] = (),
    pinned_tools_sha256: str | None = None,
    operation_rules: Sequence[Mapping[str, object]] = (),
    reconcile_rules: Sequence[Mapping[str, object]] = (),
    rate_limit_policy: Mapping[str, object] | None = None,
    secret_slug: str | None = None,
    webhook_secret_slug: str | None = None,
    auth_injection: Mapping[str, object] | None = None,
) -> ConnectorRecord:
    """Register an external HTTP or MCP connector with strict scope & allowlist validation."""
    clean_slug = validate_slug(slug, label="connector_slug")
    if kind not in {"http", "mcp"}:
        raise ValidationError("invalid_connector_config", f"Unsupported connector kind: {kind!r}")
    try:
        parsed = urllib.parse.urlsplit(base_url)
        _ = parsed.port
    except ValueError as exc:
        raise ValidationError(
            "invalid_base_url", f"Invalid http(s) base_url: {base_url!r}."
        ) from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValidationError("invalid_base_url", f"Invalid http(s) base_url: {base_url!r}.")
    hosts = (
        _validate_str_seq(allowed_hosts, label="allowed_hosts", strip=True)
        if allowed_hosts
        else [parsed.hostname]
    )
    methods = _validate_str_seq(allowed_methods, label="allowed_methods", strip=True)
    paths = _validate_str_seq(allowed_paths, label="allowed_paths")
    tools = _validate_str_seq(allowed_tools, label="allowed_tools")
    clean_pin = _validate_optional_str(pinned_tools_sha256, label="pinned_tools_sha256", strip=True)
    valid_ops = _validate_operation_rules(operation_rules)
    valid_rec = _validate_reconcile_rules(reconcile_rules, kind=kind)
    valid_rl = _validate_rate_limit_policy(rate_limit_policy)
    valid_auth = _validate_auth_injection(auth_injection)
    cid = new_id("connector")
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        get_company_required(rt, tx=tx)
        sec_id = None
        if secret_slug is not None:
            s_row = tx.fetchone("SELECT * FROM secrets WHERE slug = ?", (secret_slug,))
            if s_row is None:
                raise NotFoundError("secret_not_found", f"Secret {secret_slug!r} not found.")
            sec_id = _validate_connector_secret_scope(dict(s_row), label="secret")
        wh_sec_id = None
        if webhook_secret_slug is not None:
            w_row = tx.fetchone("SELECT * FROM secrets WHERE slug = ?", (webhook_secret_slug,))
            if w_row is None:
                raise NotFoundError(
                    "secret_not_found", f"Secret {webhook_secret_slug!r} not found."
                )
            wh_sec_id = _validate_connector_secret_scope(dict(w_row), label="webhook_secret")
        tx.execute(
            """
            INSERT INTO connectors (
              connector_id, slug, kind, base_url, allowed_hosts_json, allowed_methods_json,
              allowed_paths_json, allowed_tools_json, pinned_tools_sha256, operation_rules_json,
              reconcile_rules_json, rate_limit_policy_json, secret_id, webhook_secret_id,
              auth_injection_json, enabled, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                cid,
                clean_slug,
                kind,
                base_url,
                json.dumps(hosts),
                json.dumps(methods),
                json.dumps(paths),
                json.dumps(tools),
                clean_pin,
                json.dumps(valid_ops),
                json.dumps(valid_rec),
                json.dumps(valid_rl) if valid_rl is not None else None,
                sec_id,
                wh_sec_id,
                json.dumps(valid_auth) if valid_auth is not None else None,
                now,
                now,
            ),
        )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="connector.created",
            resource_type="connector",
            resource_id=cid,
            detail={"slug": clean_slug, "kind": kind, "pinned": bool(clean_pin)},
        )
        row = tx.fetchone("SELECT * FROM connectors WHERE connector_id = ?", (cid,))
        if row is None:
            raise NotFoundError("connector_not_found", "Inserted connector missing.")
        return row_to_connector(dict(row))


def update_connector(
    rt: CompanyRuntime,
    connector_id: str,
    *,
    enabled: bool | None = None,
    pinned_tools_sha256: str | None = None,
) -> ConnectorRecord:
    """Enable/disable a connector or re-pin its `pinned_tools_sha256` after founder audit."""
    clean_pin = (
        _validate_optional_str(pinned_tools_sha256, label="pinned_tools_sha256", strip=True)
        if pinned_tools_sha256 is not None
        else None
    )
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        row = tx.fetchone("SELECT * FROM connectors WHERE connector_id = ?", (connector_id,))
        if row is None:
            raise NotFoundError("connector_not_found", f"Connector {connector_id!r} not found.")
        cur = row_to_connector(dict(row))
        new_en = cur.enabled if enabled is None else enabled
        new_pin = cur.pinned_tools_sha256 if clean_pin is None else clean_pin
        tx.execute(
            """
            UPDATE connectors
            SET enabled = ?, pinned_tools_sha256 = ?, updated_at = ?
            WHERE connector_id = ?
            """,
            (1 if new_en else 0, new_pin, now, connector_id),
        )
        write_audit(
            rt,
            tx,
            actor_type="founder",
            actor_id="founder",
            event_type="connector.updated",
            resource_type="connector",
            resource_id=connector_id,
            detail={"enabled": new_en, "pinned_tools_sha256": new_pin},
        )
        updated = tx.fetchone("SELECT * FROM connectors WHERE connector_id = ?", (connector_id,))
    rt.invalidate_mcp_tool_cache(connector_id)
    if updated is None:
        raise NotFoundError("connector_not_found", f"Connector {connector_id!r} missing.")
    return row_to_connector(dict(updated))


def list_connectors(rt: CompanyRuntime) -> tuple[ConnectorRecord, ...]:
    """List all registered connectors."""
    rows = rt.db.fetchall("SELECT * FROM connectors ORDER BY slug LIMIT 200")
    return tuple(row_to_connector(dict(r)) for r in rows)


def list_external_actions(
    rt: CompanyRuntime, *, status: str | None = None, limit: int = 100
) -> tuple[ExternalActionRecord, ...]:
    """List recent external actions optionally filtered by status."""
    bounded = max(1, min(limit, 500))
    if status is not None:
        rows = rt.db.fetchall(
            "SELECT * FROM external_actions WHERE status = ? ORDER BY created_at DESC LIMIT ?",
            (status, bounded),
        )
    else:
        rows = rt.db.fetchall(
            "SELECT * FROM external_actions ORDER BY created_at DESC LIMIT ?", (bounded,)
        )
    return tuple(row_to_external_action(dict(r)) for r in rows)


def _load_connector_secret(rt: CompanyRuntime, connector: ConnectorRecord) -> str | None:
    return _load_connector_secret_with_version(rt, connector)[0]


_MCP_DISCOVERY_CACHE_TTL_SECONDS: Final[float] = 60.0


def _connector_discovery_fingerprint(conn: ConnectorRecord, secret_ver: int) -> str:
    return json.dumps(
        {
            "updated_at": conn.updated_at,
            "base_url": conn.base_url,
            "allowed_tools": conn.allowed_tools,
            "pinned_tools_sha256": conn.pinned_tools_sha256,
            "secret_id": conn.secret_id,
            "secret_ver": secret_ver,
        },
        sort_keys=True,
    )


def _load_connector_secret_with_version(
    rt: CompanyRuntime, connector: ConnectorRecord
) -> tuple[str | None, int]:
    if connector.secret_id is None:
        return None, 0
    row = rt.db.fetchone("SELECT * FROM secrets WHERE secret_id = ?", (connector.secret_id,))
    if row is None:
        raise ForbiddenError("connector_secret_missing", "Connector secret record missing.")
    sec = row_to_secret(dict(row))
    if sec.scope != "connector" or sec.status != "active":
        raise ForbiddenError("connector_secret_invalid", "Connector secret revoked or wrong scope.")
    return rt.secret_store.get(sec.secret_id, version=sec.version), sec.version


async def _discover_connector_tools_cached(
    rt: CompanyRuntime,
    *,
    conn: ConnectorRecord,
    now_ts: float,
) -> tuple[DiscoveredMcpTool, ...] | None:
    try:
        secret, secret_ver = _load_connector_secret_with_version(rt, conn)
    except ForbiddenError:
        rt.invalidate_mcp_tool_cache(conn.connector_id)
        return None
    cache_fp = _connector_discovery_fingerprint(conn, secret_ver)
    cached = rt.get_cached_mcp_tools(
        conn.connector_id,
        fingerprint=cache_fp,
        now_ts=now_ts,
        ttl_seconds=_MCP_DISCOVERY_CACHE_TTL_SECONDS,
    )
    if cached is not None:
        return cached
    cache_gen = rt.mcp_tool_cache_generation()
    try:
        disc = await discover_mcp_tools(
            conn,
            secret_plaintext=secret,
            ssrf_policy=rt.ssrf_policy,
            scrubber=rt.scrubber,
        )
    except McpRugPullError as exc:
        rt.invalidate_mcp_tool_cache(conn.connector_id)
        record_finding(
            rt,
            severity="critical",
            title=f"MCP tool definition drift blocked: {conn.slug}",
            summary=exc.message,
            evidence=dict(exc.detail),
            dedup_key=f"mcp_rug_pull:{conn.connector_id}",
        )
        return None
    except ExternalGatewayError, ForbiddenError, ValidationError:
        return None
    rt.set_cached_mcp_tools(
        conn.connector_id,
        fingerprint=cache_fp,
        now_ts=now_ts,
        tools=disc.tools,
        expected_gen=cache_gen,
    )
    return disc.tools


async def discover_visible_mcp_tools(
    rt: CompanyRuntime,
    *,
    agent_id: str,
    mode: WorkMode = "execute",
) -> list[dict[str, object]]:
    """Discover allowlisted `ext__<connector>__<tool>` descriptors with 60s per-connector cache."""
    ag_row = rt.db.fetchone("SELECT * FROM agents WHERE agent_id = ?", (agent_id,))
    if ag_row is None:
        return []
    agent = row_to_agent(dict(ag_row))
    company = get_company_required(rt)
    rows = rt.db.fetchall("SELECT * FROM connectors WHERE kind = 'mcp' AND enabled = 1")
    now_ts = rt.clock.now().timestamp()
    tools_out: list[dict[str, object]] = []
    for row in rows:
        conn = row_to_connector(dict(row))
        if not is_connector_allowed_for_agent(conn.slug, agent.allowed_connectors):
            continue
        if mode == "audit" and conn.slug not in company.policy.audit_allowed_read_connectors:
            continue
        discovered_tools = await _discover_connector_tools_cached(rt, conn=conn, now_ts=now_ts)
        if discovered_tools is None:
            continue
        for t in discovered_tools:
            if mode in {"audit", "isolated_research"}:
                risk, _ = classify_external_operation(
                    "MCP", t.name, conn.operation_rules, is_mcp=True
                )
                if risk != "read":
                    continue
            tools_out.append(
                {
                    "name": f"ext__{conn.slug}__{t.name}",
                    "description": t.description,
                    "inputSchema": t.input_schema,
                }
            )
    return tools_out


def _compute_idempotency_key(work_id: str, connector_id: str, client_call_id: str) -> str:
    raw = f"{work_id}:{connector_id}:{client_call_id}".encode()
    return hashlib.sha256(raw).hexdigest()


def _create_held_action_proposal_tx(
    *,
    tx_conn_slug: str,
    action: ExternalActionRecord,
    stop_kind: str,
) -> tuple[str, str]:
    payload = {
        "external_action_id": action.external_action_id,
        "connector_slug": tx_conn_slug,
        "action_risk": action.action_risk,
        "amount_micros": action.amount_micros,
        "method": action.method,
        "path": action.path,
        "request_sha256": action.request_sha256,
        "stop_kind": stop_kind,
    }
    return canonical_json_sha256(payload), json.dumps(payload, sort_keys=True)


def _fetch_action_required(tx: WriteTransaction, action_id: str) -> ExternalActionRecord:
    row = tx.fetchone("SELECT * FROM external_actions WHERE external_action_id = ?", (action_id,))
    if row is None:
        raise InvariantError("external_action_missing", f"External action {action_id!r} missing.")
    return row_to_external_action(dict(row))


def _load_call_context_tx(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    work_id: str,
    agent_id: str,
    connector_slug: str,
    method: str,
    path: str,
    is_mcp_tool: bool,
) -> tuple[
    CompanyRecord,
    WorkRecord,
    AgentRecord,
    ConnectorRecord,
    ActionRisk,
    bool,
    OperationRule | None,
]:
    company = assert_company_active(rt, tx=tx)
    w_row = tx.fetchone("SELECT * FROM work WHERE work_id = ?", (work_id,))
    a_row = tx.fetchone("SELECT * FROM agents WHERE agent_id = ?", (agent_id,))
    c_row = tx.fetchone(
        "SELECT * FROM connectors WHERE slug = ? AND enabled = 1", (connector_slug,)
    )
    if w_row is None:
        raise NotFoundError("work_not_found", f"Work {work_id!r} not found.")
    if a_row is None:
        raise NotFoundError("agent_not_found", f"Agent {agent_id!r} not found.")
    if c_row is None:
        raise NotFoundError("connector_not_found", f"Enabled connector {connector_slug!r} missing.")
    work = row_to_work(dict(w_row))
    agent = row_to_agent(dict(a_row))
    connector = row_to_connector(dict(c_row))
    if not is_connector_allowed_for_agent(connector.slug, agent.allowed_connectors):
        raise ForbiddenError(
            "connector_not_permitted_for_agent",
            f"Agent {agent.slug!r} is not allowed to call connector {connector.slug!r}.",
        )
    matched_rule = match_external_operation_rule(
        method, path, connector.operation_rules, is_mcp=is_mcp_tool
    )
    action_risk, req_approval = classify_external_operation(
        method, path, connector.operation_rules, is_mcp=is_mcp_tool
    )
    if work.mode == "audit":
        if action_risk != "read":
            raise ForbiddenError(
                "audit_external_write_forbidden",
                "Clean-room audit mode permits policy-allowlisted read calls only.",
            )
        if connector.slug not in company.policy.audit_allowed_read_connectors:
            raise ForbiddenError(
                "audit_connector_not_allowlisted",
                f"Connector {connector.slug!r} is not allowlisted for audit reads.",
            )
    elif work.mode == "isolated_research" and action_risk != "read":
        raise ForbiddenError(
            "isolated_research_write_forbidden",
            "Isolated research mode permits read-only external calls only.",
        )
    return company, work, agent, connector, action_risk, req_approval, matched_rule


def _hold_external_action_tx(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    action_id: str,
    idem_key: str,
    work_id: str,
    run_id: str,
    agent_id: str,
    connector: ConnectorRecord,
    action_risk: ActionRisk,
    amount_micros: int | None,
    method: str,
    path: str,
    request_sha: str,
    request_json: str,
    stop_kind: str,
    now: str,
) -> ExternalActionRecord:
    tx.execute(
        """
        INSERT INTO external_actions (
          external_action_id, idempotency_key, work_id, run_id, agent_id, connector_id,
          action_risk, amount_micros, budget_window_key, budget_reserved, method, path,
          request_sha256, request_json, status, reconcile_probe_status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?, ?, ?, 'held', 'none', ?, ?)
        """,
        (
            action_id,
            idem_key,
            work_id,
            run_id,
            agent_id,
            connector.connector_id,
            action_risk,
            amount_micros,
            method.upper(),
            path,
            request_sha,
            request_json,
            now,
            now,
        ),
    )
    held_action = _fetch_action_required(tx, action_id)
    p_sha, p_json = _create_held_action_proposal_tx(
        tx_conn_slug=connector.slug, action=held_action, stop_kind=stop_kind
    )
    pid = new_id("proposal")
    tx.execute(
        """
        INSERT INTO proposals (
          proposal_id, work_id, run_id, agent_id, external_action_id, stop_kind,
          action_kind, title, summary, payload_sha256, payload_json, status,
          fulfillment_status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'external_action', ?, ?, ?, ?, 'pending', 'none', ?)
        """,
        (
            pid,
            work_id,
            run_id,
            agent_id,
            action_id,
            stop_kind,
            f"Approve {connector.slug} {method.upper()} {path}",
            f"Held {action_risk} action requiring founder approval.",
            p_sha,
            p_json,
            now,
        ),
    )
    tx.execute(
        """
        UPDATE work SET status = 'blocked', lease_until = NULL, updated_at = ?
        WHERE work_id = ?
        """,
        (now, work_id),
    )
    write_audit(
        rt,
        tx,
        actor_type="system",
        actor_id="outbound_gateway",
        event_type="external_action.held",
        resource_type="external_action",
        resource_id=action_id,
        detail={"proposal_id": pid, "stop_kind": stop_kind},
    )
    return held_action


def _charge_commons_quota_tx(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    connector: ConnectorRecord,
    agent_id: str,
    priority: WorkPriority,
    founder_override: bool,
) -> None:
    if connector.rate_limit_policy is None:
        return
    rl = connector.rate_limit_policy
    w_key = utc_window_key(rt.clock.now(), rl.window_seconds)
    _, _, conn_calls = read_budget_window(
        tx,
        window_kind="connector_window",
        scope_ref=connector.connector_id,
        window_key=w_key,
    )
    _, _, ag_calls = read_budget_window(
        tx,
        window_kind="connector_agent_window",
        scope_ref=f"{connector.connector_id}:{agent_id}",
        window_key=w_key,
    )
    ok_rl, rl_reason = check_commons_quota(
        connector_calls=conn_calls,
        agent_calls=ag_calls,
        priority=priority,
        policy=rl,
        founder_override=founder_override,
    )
    if not ok_rl:
        raise RateLimitError(rl_reason, f"Connector quota denied: {rl_reason}")
    add_budget_window(
        rt,
        tx,
        window_kind="connector_window",
        scope_ref=connector.connector_id,
        window_key=w_key,
        call_delta=1,
    )
    add_budget_window(
        rt,
        tx,
        window_kind="connector_agent_window",
        scope_ref=f"{connector.connector_id}:{agent_id}",
        window_key=w_key,
        call_delta=1,
    )


def _admit_new_action_tx(
    rt: CompanyRuntime,
    tx: WriteTransaction,
    *,
    company: CompanyRecord,
    work: WorkRecord,
    agent_id: str,
    run_id: str,
    connector: ConnectorRecord,
    idem_key: str,
    action_risk: ActionRisk,
    req_approval: bool,
    method: str,
    path: str,
    amount_micros: int | None,
    request_sha: str,
    request_json: str,
    founder_override: bool,
    now: str,
) -> tuple[ExternalActionRecord, bool]:
    if action_risk != "read":
        unk = tx.fetchone(
            """
            SELECT external_action_id FROM external_actions
            WHERE work_id = ? AND connector_id = ? AND status = 'unknown' LIMIT 1
            """,
            (work.work_id, connector.connector_id),
        )
        if unk is not None:
            raise ConflictError(
                "unknown_action_pending",
                f"Reconcile pending unknown action {unk['external_action_id']} first.",
            )
    month_key = utc_month_key(rt.clock.now())
    _, monthly_committed, _ = read_budget_window(
        tx,
        window_kind="company_monthly",
        scope_ref=company.company_id,
        window_key=month_key,
    )
    stop_kind = (
        None
        if founder_override
        else evaluate_financial_stop(
            action_risk=action_risk,
            requires_approval=req_approval,
            amount_micros=amount_micros,
            monthly_committed_micros=monthly_committed,
            policy=company.policy,
        )
    )
    action_id = new_id("external_action")
    if stop_kind is not None:
        held = _hold_external_action_tx(
            rt,
            tx,
            action_id=action_id,
            idem_key=idem_key,
            work_id=work.work_id,
            run_id=run_id,
            agent_id=agent_id,
            connector=connector,
            action_risk=action_risk,
            amount_micros=amount_micros,
            method=method,
            path=path,
            request_sha=request_sha,
            request_json=request_json,
            stop_kind=stop_kind,
            now=now,
        )
        return held, False

    _charge_commons_quota_tx(
        rt,
        tx,
        connector=connector,
        agent_id=agent_id,
        priority=work.priority,
        founder_override=founder_override,
    )
    budget_win = month_key if action_risk == "financial" else None
    budget_res = 1 if (action_risk == "financial" and (amount_micros or 0) > 0) else 0
    if budget_res and budget_win is not None and amount_micros is not None:
        add_budget_window(
            rt,
            tx,
            window_kind="company_monthly",
            scope_ref=company.company_id,
            window_key=budget_win,
            financial_delta_micros=amount_micros,
        )
    tx.execute(
        """
        INSERT INTO external_actions (
          external_action_id, idempotency_key, work_id, run_id, agent_id, connector_id,
          action_risk, amount_micros, budget_window_key, budget_reserved, method, path,
          request_sha256, request_json, status, reconcile_probe_status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'executing', 'none', ?, ?)
        """,
        (
            action_id,
            idem_key,
            work.work_id,
            run_id,
            agent_id,
            connector.connector_id,
            action_risk,
            amount_micros,
            budget_win,
            budget_res,
            method.upper(),
            path,
            request_sha,
            request_json,
            now,
            now,
        ),
    )
    return _fetch_action_required(tx, action_id), True


async def execute_external_call(
    rt: CompanyRuntime,
    *,
    work_id: str,
    run_id: str,
    agent_id: str,
    connector_slug: str,
    client_call_id: str,
    method: str,
    path: str,
    body: object | None = None,
    headers: Mapping[str, str] | None = None,
    amount_micros: int | None = None,
    is_mcp_tool: bool = False,
    mcp_arguments: Mapping[str, object] | None = None,
    founder_override: bool = False,
) -> ExternalActionRecord:
    """Single-chokepoint `OutboundGateway` enforcing scope, risk, quotas, and Query-First."""
    now = rt.now_iso()
    if amount_micros is not None and (
        not isinstance(amount_micros, int) or isinstance(amount_micros, bool)
    ):
        raise ValidationError("invalid_amount_micros", "amount_micros must be an integer.")

    # Step 1: Atomic SQLite admission, server-side amount extraction, idempotency, quota, or hold
    with rt.db.write_tx() as tx:
        company, work, _, connector, action_risk, req_approval, matched_rule = (
            _load_call_context_tx(
                rt,
                tx,
                work_id=work_id,
                agent_id=agent_id,
                connector_slug=connector_slug,
                method=method,
                path=path,
                is_mcp_tool=is_mcp_tool,
            )
        )
        effective_amount = amount_micros
        if matched_rule is not None and matched_rule.amount_json_pointer is not None:
            payload_source: object = mcp_arguments if is_mcp_tool else body
            extracted = extract_json_pointer_micros(
                payload_source, matched_rule.amount_json_pointer
            )
            if amount_micros is not None and amount_micros != extracted:
                raise ValidationError(
                    "amount_mismatch",
                    f"Declared amount_micros ({amount_micros}) does not match payload "
                    f"{matched_rule.amount_json_pointer!r} ({extracted}).",
                )
            effective_amount = extracted
        req_payload = {
            "method": method.upper(),
            "path": path,
            "body": body,
            "mcp_arguments": dict(mcp_arguments) if mcp_arguments is not None else None,
            "amount_micros": effective_amount,
        }
        request_sha = canonical_json_sha256(req_payload)
        request_json = rt.scrubber.scrub_text(json.dumps(req_payload, sort_keys=True))

        idem_key = _compute_idempotency_key(work_id, connector.connector_id, client_call_id)
        existing_row = tx.fetchone(
            "SELECT * FROM external_actions WHERE idempotency_key = ?", (idem_key,)
        )
        if existing_row is not None:
            existing = row_to_external_action(dict(existing_row))
            if existing.request_sha256 != request_sha:
                raise ConflictError(
                    "idempotency_conflict",
                    "Idempotency key reused with a different request payload.",
                )
            if not (existing.action_risk == "read" and existing.status == "failed"):
                return existing
            _charge_commons_quota_tx(
                rt,
                tx,
                connector=connector,
                agent_id=agent_id,
                priority=work.priority,
                founder_override=founder_override,
            )
            tx.execute(
                """
                UPDATE external_actions SET status = 'executing', updated_at = ?
                WHERE external_action_id = ?
                """,
                (now, existing.external_action_id),
            )
            action = _fetch_action_required(tx, existing.external_action_id)
            should_dispatch = True
        else:
            action, should_dispatch = _admit_new_action_tx(
                rt,
                tx,
                company=company,
                work=work,
                agent_id=agent_id,
                run_id=run_id,
                connector=connector,
                idem_key=idem_key,
                action_risk=action_risk,
                req_approval=req_approval,
                method=method,
                path=path,
                amount_micros=effective_amount,
                request_sha=request_sha,
                request_json=request_json,
                founder_override=founder_override,
                now=now,
            )

    if not should_dispatch:
        return action

    # Step 2: Dispatch strictly outside open SQLite transaction
    return await _dispatch_and_settle_action(
        rt,
        connector=connector,
        action=action,
        body=body,
        headers=headers,
        is_mcp_tool=is_mcp_tool,
        mcp_arguments=mcp_arguments,
    )


async def _dispatch_and_settle_action(
    rt: CompanyRuntime,
    *,
    connector: ConnectorRecord,
    action: ExternalActionRecord,
    body: object | None,
    headers: Mapping[str, str] | None,
    is_mcp_tool: bool,
    mcp_arguments: Mapping[str, object] | None,
) -> ExternalActionRecord:
    try:
        secret_plain = _load_connector_secret(rt, connector)
        if is_mcp_tool:
            mcp_res = await call_mcp_tool(
                connector,
                tool_name=action.path,
                arguments=mcp_arguments or {},
                secret_plaintext=secret_plain,
                ssrf_policy=rt.ssrf_policy,
                scrubber=rt.scrubber,
            )
            status_code = 500 if mcp_res.get("is_error") else 200
            summary_json = json.dumps(mcp_res, sort_keys=True)
        else:
            dispatch_headers: dict[str, str] = {
                k: v for k, v in (headers or {}).items() if k.lower() != "idempotency-key"
            }
            if action.action_risk != "read":
                dispatch_headers["Idempotency-Key"] = action.idempotency_key
            http_res = await dispatch_connector_http(
                connector,
                method=action.method,
                path=action.path,
                body=body,
                headers=dispatch_headers,
                secret_plaintext=secret_plain,
                ssrf_policy=rt.ssrf_policy,
                scrubber=rt.scrubber,
            )
            status_code = http_res.status_code
            summary_json = json.dumps(
                {
                    "status_code": http_res.status_code,
                    "body": http_res.body_text,
                    "truncated": http_res.truncated,
                },
                sort_keys=True,
            )
    except McpRugPullError as exc:
        record_finding(
            rt,
            severity="critical",
            title=f"MCP rug-pull blocked on {connector.slug}",
            summary=exc.message,
            evidence=dict(exc.detail),
            work_id=action.work_id,
            run_id=action.run_id,
            agent_id=action.agent_id,
            dedup_key=f"mcp_rug_pull:{connector.connector_id}",
        )
        return _mark_action_terminal_failed(rt, action, reason=exc.message)
    except (ForbiddenError, ValidationError, NotFoundError) as exc:
        _mark_action_terminal_failed(rt, action, reason=exc.message)
        raise
    except ExternalGatewayError as exc:
        if action.action_risk == "read":
            return _mark_action_terminal_failed(rt, action, reason=exc.message)
        return await mark_write_unknown_and_probe(rt, action.external_action_id)

    now = rt.now_iso()
    final_status = "succeeded" if 200 <= status_code < 400 else "failed"
    with rt.db.write_tx() as tx:
        company = get_company_required(rt, tx=tx)
        live_act = _fetch_action_required(tx, action.external_action_id)
        if live_act.status in {"succeeded", "failed", "reconciled", "cancelled"}:
            return live_act
        if (
            final_status == "failed"
            and live_act.budget_reserved
            and live_act.budget_window_key
            and live_act.amount_micros
        ):
            release_financial_window(
                rt,
                tx,
                scope_ref=company.company_id,
                window_key=live_act.budget_window_key,
                amount_micros=live_act.amount_micros,
            )
        tx.execute(
            """
            UPDATE external_actions
            SET status = ?,
                budget_reserved = CASE WHEN ? = 'failed' THEN 0 ELSE budget_reserved END,
                response_status = ?, response_summary_json = ?, updated_at = ?
            WHERE external_action_id = ?
            """,
            (final_status, final_status, status_code, summary_json, now, action.external_action_id),
        )
        return _fetch_action_required(tx, action.external_action_id)


def _mark_action_terminal_failed(
    rt: CompanyRuntime, action: ExternalActionRecord, *, reason: str
) -> ExternalActionRecord:
    now = rt.now_iso()
    with rt.db.write_tx() as tx:
        company = get_company_required(rt, tx=tx)
        live_act = _fetch_action_required(tx, action.external_action_id)
        if live_act.status in {"succeeded", "failed", "reconciled", "cancelled"}:
            return live_act
        if live_act.budget_reserved and live_act.budget_window_key and live_act.amount_micros:
            release_financial_window(
                rt,
                tx,
                scope_ref=company.company_id,
                window_key=live_act.budget_window_key,
                amount_micros=live_act.amount_micros,
            )
        tx.execute(
            """
            UPDATE external_actions
            SET status = 'failed', budget_reserved = 0, response_summary_json = ?, updated_at = ?
            WHERE external_action_id = ?
            """,
            (json.dumps({"error": rt.scrubber.scrub_text(reason)}), now, action.external_action_id),
        )
        return _fetch_action_required(tx, action.external_action_id)


async def mark_write_unknown_and_probe(
    rt: CompanyRuntime, external_action_id: str
) -> ExternalActionRecord:
    """Mark uncertain write `unknown` and run Query-First read probe before founder Proposal."""
    now = rt.now_iso()
    is_read_timeout = False
    connector: ConnectorRecord | None = None
    with rt.db.write_tx() as tx:
        row = tx.fetchone(
            "SELECT * FROM external_actions WHERE external_action_id = ?", (external_action_id,)
        )
        if row is None:
            raise NotFoundError("action_not_found", f"Action {external_action_id!r} not found.")
        action = row_to_external_action(dict(row))
        if action.status in {"succeeded", "failed", "reconciled", "cancelled"}:
            return action
        if action.action_risk == "read":
            is_read_timeout = True
        else:
            tx.execute(
                """
                UPDATE external_actions SET status = 'unknown', updated_at = ?
                WHERE external_action_id = ? AND status IN ('executing', 'unknown')
                """,
                (now, external_action_id),
            )
            c_row = tx.fetchone(
                "SELECT * FROM connectors WHERE connector_id = ?", (action.connector_id,)
            )
            connector = row_to_connector(dict(c_row)) if c_row is not None else None

    if is_read_timeout:
        return _mark_action_terminal_failed(rt, action, reason="Read timeout")

    probe_outcome: ReconcileProbeStatus = "inconclusive"
    if connector is not None and connector.reconcile_rules:
        probe_outcome = await _run_query_first_probe(rt, connector, action)

    with rt.db.write_tx() as tx:
        company = get_company_required(rt, tx=tx)
        live_act = _fetch_action_required(tx, external_action_id)
        if live_act.status != "unknown":
            return live_act
        if probe_outcome in {"matched_committed", "matched_failed"}:
            if (
                probe_outcome == "matched_failed"
                and live_act.budget_reserved
                and live_act.budget_window_key
                and live_act.amount_micros
            ):
                release_financial_window(
                    rt,
                    tx,
                    scope_ref=company.company_id,
                    window_key=live_act.budget_window_key,
                    amount_micros=live_act.amount_micros,
                )
            tx.execute(
                """
                UPDATE external_actions
                SET status = 'reconciled', reconcile_probe_status = ?,
                    budget_reserved = CASE WHEN ? = 'matched_failed' THEN 0
                                           ELSE budget_reserved END,
                    updated_at = ?
                WHERE external_action_id = ? AND status = 'unknown'
                """,
                (probe_outcome, probe_outcome, now, external_action_id),
            )
            append_work_update_tx(
                rt,
                tx,
                work_id=live_act.work_id,
                actor_type="system",
                actor_id="outbound_gateway",
                kind="query_first_reconciled",
                note=f"Action {external_action_id} auto-reconciled: {probe_outcome}.",
                requeue_if_waiting_or_blocked=True,
            )
        else:
            tx.execute(
                """
                UPDATE external_actions
                SET reconcile_probe_status = 'inconclusive', updated_at = ?
                WHERE external_action_id = ? AND status = 'unknown'
                """,
                (now, external_action_id),
            )
            existing_prop = tx.fetchone(
                """
                SELECT proposal_id FROM proposals
                WHERE external_action_id = ? AND status = 'pending'
                """,
                (external_action_id,),
            )
            if existing_prop is None:
                p_payload = {
                    "external_action_id": external_action_id,
                    "reconcile_probe_status": "inconclusive",
                    "budget_window_key": live_act.budget_window_key,
                    "amount_micros": live_act.amount_micros,
                }
                tx.execute(
                    """
                    INSERT INTO proposals (
                      proposal_id, work_id, run_id, agent_id, external_action_id, stop_kind,
                      action_kind, title, summary, payload_sha256, payload_json, status,
                      fulfillment_status, created_at
                    ) VALUES (
                      ?, ?, ?, ?, ?, 'unresolvable_deadlock', 'external_action',
                      ?, ?, ?, ?, 'pending', 'none', ?
                    )
                    """,
                    (
                        new_id("proposal"),
                        live_act.work_id,
                        live_act.run_id,
                        live_act.agent_id,
                        external_action_id,
                        f"Reconcile uncertain external action {external_action_id}",
                        "Query-First probe was inconclusive; founder reconciliation required.",
                        canonical_json_sha256(p_payload),
                        json.dumps(p_payload, sort_keys=True),
                        now,
                    ),
                )
            tx.execute(
                """
                UPDATE work SET status = 'blocked', lease_until = NULL, updated_at = ?
                WHERE work_id = ? AND status NOT IN ('done', 'failed', 'cancelled')
                """,
                (now, live_act.work_id),
            )
        return _fetch_action_required(tx, external_action_id)


async def _run_query_first_probe(
    rt: CompanyRuntime,
    connector: ConnectorRecord,
    action: ExternalActionRecord,
) -> ReconcileProbeStatus:
    rule = connector.reconcile_rules[0]
    probe_path = rule.path_template.replace("{idempotency_key}", action.idempotency_key)
    try:
        secret = _load_connector_secret(rt, connector)
        res = await dispatch_connector_http(
            connector,
            method=rule.method,
            path=probe_path,
            body=None,
            headers=None,
            secret_plaintext=secret,
            ssrf_policy=rt.ssrf_policy,
            scrubber=rt.scrubber,
            timeout_seconds=15.0,
        )
        if res.status_code == 404:
            return "matched_failed"
        parsed = json.loads(res.body_text)
        if isinstance(parsed, dict):
            observed = str(parsed.get(rule.committed_field, "")).lower()
            if observed in {v.lower() for v in rule.committed_values}:
                return "matched_committed"
            if observed in {v.lower() for v in rule.failed_values}:
                return "matched_failed"
    except ExternalGatewayError, ForbiddenError, ValidationError, json.JSONDecodeError, ValueError:
        return "inconclusive"
    return "inconclusive"
