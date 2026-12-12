"""L2 Gateway persistence: Connector registry, MCP pinning, and External Actions ledger."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from sourdough.foundation.clock import Clock, format_utc, utc_date_str
from sourdough.foundation.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from sourdough.foundation.ids import is_valid_slug, new_id
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import (
    ActionRisk,
    ConnectorKind,
    ConnectorStatus,
    CoverageResult,
    ExternalActionStatus,
    JsonValue,
    canonical_json_dumps,
    sha256_hex,
)
from sourdough.security.audit import serialize_scrubbed_json
from sourdough.security.gateway_egress import (
    BoundHttpOperation,
    ConnectorRecord,
    DnsResolver,
    OutboundTrafficGuard,
    PinnedEndpoint,
    _parse_action_risk_label,
    bind_http_connector_operation,
    canonicalize_http_connector_path,
    classify_external_driver_outcome,
    connector_destination_fingerprint,
    derive_financial_amount_micros,
    extract_mcp_tool_payload,
    is_globally_routable_ip,
    project_workspace_blind_output,
    resolve_canonical_http_connector_target,
    resolve_connector_action_name,
    resolve_connector_destination_url,
    validate_and_resolve_outbound_url,
    validate_outbound_url_syntax,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ids import EntityKind
    from sourdough.platform.db.runtime import SqlReadHandle, SqlWriteHandle

__all__ = (
    "BoundHttpOperation",
    "ConnectorRecord",
    "DnsResolver",
    "ExternalActionRecord",
    "OutboundTrafficGuard",
    "PinnedEndpoint",
    "bind_http_connector_operation",
    "canonicalize_http_connector_path",
    "classify_external_driver_outcome",
    "compute_tool_manifest_sha256",
    "connector_destination_fingerprint",
    "create_connector",
    "delete_connector",
    "derive_external_idempotency_key",
    "derive_financial_amount_micros",
    "extract_browser_navigation_urls",
    "extract_mcp_tool_payload",
    "get_connector",
    "get_connector_by_slug",
    "get_external_action",
    "has_unknown_financial_on_connector",
    "is_browser_mcp_connector",
    "is_browser_navigation_action",
    "is_globally_routable_ip",
    "list_connectors",
    "list_external_actions",
    "project_workspace_blind_output",
    "register_external_action",
    "resolve_browser_navigation_policy_target",
    "resolve_canonical_http_connector_target",
    "resolve_connector_action_name",
    "resolve_connector_action_risk",
    "resolve_connector_destination_url",
    "settle_executing_external_action",
    "sum_inflight_autonomous_financial",
    "update_connector",
    "validate_and_resolve_outbound_url",
    "validate_outbound_url_syntax",
    "verify_mcp_manifest_pin",
)

# ---------------------------------------------------------------------------
# 3. Connector Registry & Tool Manifest Pinning (`connectors` table)
# ---------------------------------------------------------------------------


def _coerce_finite_json(value: object) -> JsonValue:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationError("non_finite_json", "JSON payload cannot contain NaN or Infinity.")
        return value
    if isinstance(value, Mapping):
        return {str(k): _coerce_finite_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_coerce_finite_json(item) for item in value]
    raise ValidationError(
        "invalid_json_value", f"Unsupported non-JSON value of type {type(value).__name__}."
    )


def _assert_finite_json(value: object) -> None:
    _coerce_finite_json(value)


def _encode_connector_config(config: Mapping[str, object]) -> str:
    return canonical_json_dumps(_coerce_finite_json(config))


def compute_tool_manifest_sha256(tools_manifest: Sequence[Mapping[str, object]]) -> str:
    """Compute canonical SHA-256 hash over sorted MCP tool names, descriptions, and schemas."""
    items: list[dict[str, JsonValue]] = [
        {
            "name": str(t.get("name", "")),
            "description": str(t.get("description", "")),
            "inputSchema": _coerce_finite_json(t.get("inputSchema", {})),
        }
        for t in tools_manifest
    ]
    sorted_items = sorted(
        items,
        key=lambda item: (str(item["name"]), canonical_json_dumps(item)),
    )
    normalized: list[JsonValue] = list(sorted_items)
    return sha256_hex(canonical_json_dumps(normalized).encode("utf-8"))


def verify_mcp_manifest_pin(
    connector: ConnectorRecord,
    live_tools_manifest: Sequence[Mapping[str, object]],
) -> str:
    """Verify live MCP `tools/list` matches pinned `tool_manifest_sha256` (fail-closed on drift)."""
    pinned = connector.config.get("tool_manifest_sha256")
    live_hash = compute_tool_manifest_sha256(live_tools_manifest)
    if not isinstance(pinned, str) or pinned.lower() != live_hash:
        raise ConflictError(
            "mcp_manifest_drift",
            f"MCP connector '{connector.slug}' tool manifest drifted from pinned SHA-256.",
            details={
                "connector_id": connector.connector_id,
                "expected_sha256": str(pinned or ""),
                "observed_sha256": live_hash,
            },
        )
    return live_hash


def create_connector(
    tx: SqlWriteHandle,
    *,
    slug: str,
    kind: ConnectorKind,
    config: Mapping[str, object],
    clock: Clock,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> ConnectorRecord:
    """Register a new external `Connector`."""
    if not is_valid_slug(slug):
        raise BadRequestError("invalid_slug", f"Connector slug '{slug}' must match [a-z0-9-].")
    if get_connector_by_slug(tx, slug) is not None:
        raise ConflictError("connector_slug_exists", f"Connector slug '{slug}' already exists.")
    cid = id_generator("connector")
    now_iso = format_utc(clock.now_utc())
    config_json = _encode_connector_config(config)
    tx.execute(
        "INSERT INTO connectors (connector_id, slug, kind, config_json, status, version, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, 'active', 1, ?, ?);",
        (cid, slug, kind, config_json, now_iso, now_iso),
    )
    return get_connector(tx, cid)


def get_connector(handle: SqlReadHandle | SqlWriteHandle, connector_id: str) -> ConnectorRecord:
    """Fetch a connector by `connector_id`."""
    row = handle.fetchone("SELECT * FROM connectors WHERE connector_id = ?;", (connector_id,))
    if row is None:
        raise NotFoundError("connector_not_found", f"Connector '{connector_id}' not found.")
    return _row_to_connector(row)


def get_connector_by_slug(
    handle: SqlReadHandle | SqlWriteHandle, slug: str
) -> ConnectorRecord | None:
    """Fetch a connector by unique `slug`."""
    row = handle.fetchone("SELECT * FROM connectors WHERE slug = ?;", (slug,))
    return _row_to_connector(row) if row is not None else None


def list_connectors(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    limit: int = 200,
) -> CoverageResult[ConnectorRecord]:
    """List connectors ordered by slug with explicit bound and honest coverage."""
    bounded = max(1, min(limit, 500))
    page = handle.fetch_bounded(
        "SELECT * FROM connectors ORDER BY slug ASC;",
        max_rows=bounded,
    )
    return CoverageResult(
        items=tuple(_row_to_connector(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


def _normalized_allowed_hosts(config: Mapping[str, object]) -> tuple[str, ...] | tuple[str, object]:
    """Return canonical allowed_hosts fingerprint for connector secret-rebind guards."""
    raw = config.get("allowed_hosts")
    if raw is None:
        return ()
    if isinstance(raw, list | tuple) and all(isinstance(host, str) for host in raw):
        return tuple(sorted({host.strip().lower().rstrip(".") for host in raw}))
    return ("__non_string_list__", raw)


def update_connector(
    tx: SqlWriteHandle,
    *,
    connector_id: str,
    expected_version: int,
    config: Mapping[str, object] | None = None,
    status: ConnectorStatus | None = None,
    clock: Clock,
) -> ConnectorRecord:
    """Update connector config/status with optimistic `version` CAS and secret-rebind guard."""
    current = get_connector(tx, connector_id)
    if current.version != expected_version:
        raise ConflictError(
            "version_conflict",
            f"Connector version mismatch: expected {expected_version}, got {current.version}.",
        )
    new_cfg = dict(config) if config is not None else current.config
    destination_changed = connector_destination_fingerprint(
        current.kind, current.config
    ) != connector_destination_fingerprint(current.kind, new_cfg)
    allowed_hosts_changed = _normalized_allowed_hosts(current.config) != _normalized_allowed_hosts(
        new_cfg
    )
    if destination_changed or allowed_hosts_changed:
        bound_secret = tx.fetchone(
            "SELECT 1 AS hit FROM secrets "
            "WHERE connector_id = ? AND status IN ('active', 'pending') LIMIT 1;",
            (connector_id,),
        )
        if bound_secret is not None:
            raise ConflictError(
                "connector_secret_rebind_required",
                "Cannot change connector destination or allowed_hosts while active or pending "
                "secrets are bound.",
            )
    new_status = status if status is not None else current.status
    now_iso = format_utc(clock.now_utc())
    config_json = _encode_connector_config(new_cfg)
    updated = tx.execute(
        "UPDATE connectors SET config_json = ?, status = ?, version = version + 1, updated_at = ? "
        "WHERE connector_id = ? AND version = ?;",
        (config_json, new_status, now_iso, connector_id, expected_version),
    )
    if updated != 1:
        raise ConflictError("version_conflict", "Concurrent connector modification detected.")
    return get_connector(tx, connector_id)


def delete_connector(tx: SqlWriteHandle, *, connector_id: str) -> None:
    """Delete a connector, blocking if bound secrets, active actions, or event triggers remain."""
    unrevoked_secret = tx.fetchone(
        "SELECT 1 AS hit FROM secrets WHERE connector_id = ? AND status <> 'revoked' LIMIT 1;",
        (connector_id,),
    )
    if unrevoked_secret is not None:
        raise ConflictError(
            "connector_has_unrevoked_secrets",
            "Cannot delete connector while unrevoked secrets reference it.",
        )
    unresolved_action = tx.fetchone(
        "SELECT 1 AS hit FROM external_actions "
        "WHERE connector_id = ? AND status IN ('held', 'executing', 'unknown') LIMIT 1;",
        (connector_id,),
    )
    if unresolved_action is not None:
        raise ConflictError(
            "connector_has_unresolved_external_actions",
            "Cannot delete connector while held, executing, or unknown actions reference it.",
        )
    active_trig = tx.fetchone(
        "SELECT 1 AS hit FROM triggers "
        "WHERE connector_id = ? AND kind = 'event' AND status <> 'cancelled' LIMIT 1;",
        (connector_id,),
    )
    if active_trig is not None:
        raise ConflictError(
            "connector_has_active_event_triggers",
            "Cannot delete connector while active or paused event triggers reference it.",
        )
    deleted = tx.execute("DELETE FROM connectors WHERE connector_id = ?;", (connector_id,))
    if deleted != 1:
        raise NotFoundError("connector_not_found", f"Connector '{connector_id}' not found.")


def _parse_connector_kind(raw: str) -> ConnectorKind:
    if raw == "mcp":
        return "mcp"
    if raw == "http":
        return "http"
    if raw == "git":
        return "git"
    return "channel"


def _parse_connector_status(raw: str) -> ConnectorStatus:
    return "active" if raw == "active" else "disabled"


def _row_to_connector(row: Mapping[str, str | int | float | bytes | None]) -> ConnectorRecord:
    adapter: TypeAdapter[dict[str, object]] = TypeAdapter(dict[str, object])
    try:
        cfg = adapter.validate_json(str(row["config_json"]))
    except PydanticValidationError as exc:
        raise ValidationError(
            "invalid_connector_config", "Stored connector config_json is malformed."
        ) from exc
    return ConnectorRecord(
        connector_id=str(row["connector_id"]),
        slug=str(row["slug"]),
        kind=_parse_connector_kind(str(row["kind"])),
        config=cfg,
        status=_parse_connector_status(str(row["status"])),
        version=int(row["version"] or 1),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


# ---------------------------------------------------------------------------
# 4. External Actions Idempotency Store (`external_actions` table)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExternalActionRecord:
    """Authoritative row from SQLite `external_actions`."""

    external_action_id: str
    session_id: str
    proposal_id: str | None
    reconcile_proposal_id: str | None
    connector_id: str | None
    lease_epoch: int
    action_risk: ActionRisk
    idempotency_key: str
    request_payload_json: str | None
    request_sha256: str
    window_date: str
    amount_micros: int | None
    status: ExternalActionStatus
    upstream_ref: str | None
    reconciled_at: str | None
    created_at: str
    updated_at: str


def derive_external_idempotency_key(
    *,
    company_id: str,
    session_id: str,
    llm_output_event_seq: int,
    tool_call_id: str,
) -> str:
    """Deterministically derive `external_actions.idempotency_key`."""
    return sha256_hex(f"{company_id}:{session_id}:{llm_output_event_seq}:{tool_call_id}")


def has_unknown_financial_on_connector(
    handle: SqlReadHandle | SqlWriteHandle,
    connector_id: str | None,
) -> bool:
    """Check cross-day `unknown` financial circuit stop across ANY `window_date`."""
    if connector_id is None:
        return False
    row = handle.fetchone(
        "SELECT 1 AS hit FROM external_actions "
        "WHERE connector_id = ? AND action_risk = 'financial' AND status = 'unknown' LIMIT 1;",
        (connector_id,),
    )
    return row is not None


def sum_inflight_autonomous_financial(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    window_date: str,
    period_kind: str = "daily",
    agent_id: str | None = None,
) -> int:
    """Sum in-flight (`executing | unknown`) autonomous financial actions."""
    if period_kind == "monthly":
        date_clause = "ea.window_date LIKE ?"
        date_param = f"{window_date[:7]}-%"
    elif period_kind == "daily":
        date_clause = "ea.window_date = ?"
        date_param = window_date
    else:
        raise ValidationError(
            "invalid_period_kind", f"Unsupported financial period_kind '{period_kind}'."
        )

    if agent_id is not None:
        row = handle.fetchone(
            f"SELECT COALESCE(SUM(ea.amount_micros), 0) AS total "
            f"FROM external_actions ea JOIN sessions s ON s.session_id = ea.session_id "
            f"WHERE ea.action_risk = 'financial' AND ea.proposal_id IS NULL "
            f"AND ea.status IN ('executing', 'unknown') AND {date_clause} AND s.agent_id = ?;",
            (date_param, agent_id),
        )
    else:
        row = handle.fetchone(
            f"SELECT COALESCE(SUM(ea.amount_micros), 0) AS total FROM external_actions ea "
            f"WHERE ea.action_risk = 'financial' AND ea.proposal_id IS NULL "
            f"AND ea.status IN ('executing', 'unknown') AND {date_clause};",
            (date_param,),
        )
    return int(row["total"] or 0) if row is not None else 0


def _validate_external_action_inputs(
    *,
    lease_epoch: int,
    action_risk: ActionRisk,
    status: ExternalActionStatus,
    amount_micros: int | None,
) -> int | None:
    if isinstance(lease_epoch, bool) or lease_epoch < 0:
        raise ValidationError("invalid_lease_epoch", "lease_epoch must be a non-negative integer.")
    if amount_micros is not None and (isinstance(amount_micros, bool) or amount_micros < 0):
        raise ValidationError(
            "invalid_amount_micros", "amount_micros must be a non-negative integer."
        )
    if action_risk == "financial":
        if status in {"executing", "confirmed", "unknown"} and amount_micros is None:
            raise ValidationError(
                "missing_financial_amount",
                f"Financial action in status '{status}' requires non-null amount_micros.",
            )
        return amount_micros
    return None


def register_external_action(
    tx: SqlWriteHandle,
    *,
    session_id: str,
    connector_id: str | None,
    lease_epoch: int,
    action_risk: ActionRisk,
    idempotency_key: str,
    request_payload: Mapping[str, object],
    status: ExternalActionStatus,
    clock: Clock,
    amount_micros: int | None = None,
    proposal_id: str | None = None,
    scrubber: SecretScrubber | None = None,
    id_generator: Callable[[EntityKind], str] = new_id,
) -> tuple[ExternalActionRecord, bool]:
    """Pre-register an external action idempotently; returns `(record, created_new)`."""
    checked_amount = _validate_external_action_inputs(
        lease_epoch=lease_epoch,
        action_risk=action_risk,
        status=status,
        amount_micros=amount_micros,
    )
    _assert_finite_json(request_payload)
    active_scrubber = scrubber or SecretScrubber()
    try:
        scrubbed_json = serialize_scrubbed_json(
            request_payload,
            scrubber=active_scrubber,
            separators=(",", ":"),
            ensure_ascii=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            "invalid_action_payload", "External action request_payload is not valid JSON."
        ) from exc
    req_sha = sha256_hex(scrubbed_json.encode("utf-8"))

    existing_row = tx.fetchone(
        "SELECT * FROM external_actions WHERE idempotency_key = ?;",
        (idempotency_key,),
    )
    if existing_row is not None:
        existing = _row_to_external_action(existing_row)
        if existing.request_sha256 != req_sha:
            raise ConflictError(
                "external_action_payload_mismatch",
                "Idempotency key reused with a different request payload.",
            )
        return existing, False

    action_id = id_generator("external_action")
    now = clock.now_utc()
    now_iso = format_utc(now)
    window_date = utc_date_str(now)
    tx.execute(
        "INSERT INTO external_actions ("
        "external_action_id, session_id, proposal_id, reconcile_proposal_id, connector_id, "
        "lease_epoch, action_risk, idempotency_key, request_payload_json, request_sha256, "
        "window_date, amount_micros, status, created_at, updated_at"
        ") VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
        (
            action_id,
            session_id,
            proposal_id,
            connector_id,
            lease_epoch,
            action_risk,
            idempotency_key,
            scrubbed_json,
            req_sha,
            window_date,
            checked_amount,
            status,
            now_iso,
            now_iso,
        ),
    )
    return get_external_action(tx, action_id), True


def get_external_action(
    handle: SqlReadHandle | SqlWriteHandle,
    external_action_id: str,
) -> ExternalActionRecord:
    """Fetch one external action row by ID."""
    row = handle.fetchone(
        "SELECT * FROM external_actions WHERE external_action_id = ?;",
        (external_action_id,),
    )
    if row is None:
        raise NotFoundError(
            "external_action_not_found",
            f"External action '{external_action_id}' not found.",
        )
    return _row_to_external_action(row)


def settle_executing_external_action(
    tx: SqlWriteHandle,
    *,
    external_action_id: str,
    dispatched_lease_epoch: int,
    new_status: ExternalActionStatus,
    clock: Clock,
    upstream_ref: str | None = None,
    reconcile_proposal_id: str | None = None,
) -> ExternalActionRecord | None:
    """Lease-independent fact settlement strictly matching `(executing, dispatched_lease_epoch)`."""
    if new_status not in {"confirmed", "failed", "unknown"}:
        raise ValidationError("invalid_settlement_status", f"Cannot settle into '{new_status}'.")
    now_iso = format_utc(clock.now_utc())
    updated = tx.execute(
        "UPDATE external_actions SET status = ?, upstream_ref = COALESCE(?, upstream_ref), "
        "reconcile_proposal_id = COALESCE(?, reconcile_proposal_id), updated_at = ? "
        "WHERE external_action_id = ? AND status = 'executing' AND lease_epoch = ?;",
        (
            new_status,
            upstream_ref,
            reconcile_proposal_id,
            now_iso,
            external_action_id,
            dispatched_lease_epoch,
        ),
    )
    if updated != 1:
        return None
    return get_external_action(tx, external_action_id)


def _parse_action_risk(raw: str) -> ActionRisk:
    if raw == "read":
        return "read"
    if raw == "internal_write":
        return "internal_write"
    if raw == "financial":
        return "financial"
    return "external_write"


def _parse_external_action_status(raw: str) -> ExternalActionStatus:
    if raw == "held":
        return "held"
    if raw == "executing":
        return "executing"
    if raw == "confirmed":
        return "confirmed"
    if raw == "failed":
        return "failed"
    if raw == "cancelled":
        return "cancelled"
    return "unknown"


def _row_to_external_action(
    row: Mapping[str, str | int | float | bytes | None],
) -> ExternalActionRecord:
    return ExternalActionRecord(
        external_action_id=str(row["external_action_id"]),
        session_id=str(row["session_id"]),
        proposal_id=str(row["proposal_id"]) if row["proposal_id"] is not None else None,
        reconcile_proposal_id=(
            str(row["reconcile_proposal_id"]) if row["reconcile_proposal_id"] is not None else None
        ),
        connector_id=str(row["connector_id"]) if row["connector_id"] is not None else None,
        lease_epoch=int(row["lease_epoch"] or 0),
        action_risk=_parse_action_risk(str(row["action_risk"])),
        idempotency_key=str(row["idempotency_key"]),
        request_payload_json=(
            str(row["request_payload_json"]) if row["request_payload_json"] is not None else None
        ),
        request_sha256=str(row["request_sha256"]),
        window_date=str(row["window_date"]),
        amount_micros=int(row["amount_micros"]) if row["amount_micros"] is not None else None,
        status=_parse_external_action_status(str(row["status"])),
        upstream_ref=str(row["upstream_ref"]) if row["upstream_ref"] is not None else None,
        reconciled_at=str(row["reconciled_at"]) if row["reconciled_at"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


# ---------------------------------------------------------------------------
# 5. Per-Connector Circuit Breaker & Per-Agent Rate Limiter (gateway.md §3.3)
# ---------------------------------------------------------------------------


def list_external_actions(
    handle: SqlReadHandle | SqlWriteHandle,
    *,
    status: str | None = None,
    after_cursor: tuple[str, str] | None = None,
    limit: int = 50,
) -> CoverageResult[ExternalActionRecord]:
    """List external actions newest-first with optional status filter and keyset pagination."""
    bounded = max(1, min(limit, 500))
    clauses: list[str] = []
    params: list[str] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if after_cursor is not None:
        clauses.append("(created_at < ? OR (created_at = ? AND external_action_id < ?))")
        params.extend((after_cursor[0], after_cursor[0], after_cursor[1]))
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    page = handle.fetch_bounded(
        f"SELECT * FROM external_actions {where}ORDER BY created_at DESC, external_action_id DESC;",
        tuple(params),
        max_rows=bounded,
    )
    return CoverageResult(
        items=tuple(_row_to_external_action(r) for r in page.items),
        has_more=page.has_more,
        coverage_complete=page.coverage_complete,
    )


_BROWSER_URL_ARG_KEYS: frozenset[str] = frozenset(
    {
        "url",
        "target_url",
        "href",
        "uri",
        "page_url",
        "destination_url",
        "start_url",
        "location",
    }
)
_URL_SCHEME_PREFIXES: tuple[str, ...] = (
    "http://",
    "https://",
    "file:",
    "chrome:",
    "devtools:",
    "javascript:",
    "data:",
    "ftp:",
    "ws://",
    "wss://",
)
_BROWSER_NAV_ACTION_TOKENS: tuple[str, ...] = (
    "navigate",
    "goto",
    "open_url",
    "open_page",
    "new_page",
    "tab_new",
    "visit",
)
_BROWSER_HISTORY_NAV_TOKENS: tuple[str, ...] = ("back", "forward", "reload")


def is_browser_mcp_connector(connector: ConnectorRecord | None) -> bool:
    """Return True if `connector` is an Isolated Browser MCP connector."""
    return (
        connector is not None
        and connector.kind == "mcp"
        and connector.config.get("driver") == "browser"
    )


def is_browser_navigation_action(action_name: str) -> bool:
    """Return True if `action_name` represents a browser page navigation tool."""
    low = action_name.strip().lower()
    return any(tok in low for tok in _BROWSER_NAV_ACTION_TOKENS) and not any(
        tok in low for tok in _BROWSER_HISTORY_NAV_TOKENS
    )


def _collect_browser_urls(
    obj: object,
    *,
    include_url_like: bool,
    out: list[str],
) -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_low = str(k).strip().lower()
            if isinstance(v, str):
                val_s = v.strip()
                if val_s and (
                    key_low in _BROWSER_URL_ARG_KEYS
                    or (include_url_like and val_s.lower().startswith(_URL_SCHEME_PREFIXES))
                ):
                    out.append(val_s)
            else:
                _collect_browser_urls(v, include_url_like=include_url_like, out=out)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            if isinstance(item, str):
                val_s = item.strip()
                if val_s and include_url_like and val_s.lower().startswith(_URL_SCHEME_PREFIXES):
                    out.append(val_s)
            else:
                _collect_browser_urls(item, include_url_like=include_url_like, out=out)


def extract_browser_navigation_urls(
    *,
    action_name: str,
    arguments: Mapping[str, object],
) -> tuple[str, ...]:
    """Extract all navigation destination URLs from browser MCP connector arguments."""
    found: list[str] = []
    top_url = arguments.get("url")
    if isinstance(top_url, str) and top_url.strip():
        found.append(top_url.strip())
    mcp_payload = extract_mcp_tool_payload(arguments)
    _collect_browser_urls(
        mcp_payload,
        include_url_like=is_browser_navigation_action(action_name),
        out=found,
    )
    seen: set[str] = set()
    deduped: list[str] = []
    for url in found:
        if url not in seen:
            seen.add(url)
            deduped.append(url)
    return tuple(deduped)


def resolve_browser_navigation_policy_target(
    *,
    isolation_scope: str,
    action_name: str,
    arguments: Mapping[str, object],
    effective_hosts: frozenset[str],
    config: RuntimeConfig,
) -> tuple[str | None, bool]:
    """Resolve `(target_host, is_open_web)` for an Isolated Browser MCP invocation."""
    urls = extract_browser_navigation_urls(action_name=action_name, arguments=arguments)
    dest_hosts = tuple(validate_outbound_url_syntax(u, config=config)[1] for u in urls)
    if dest_hosts:
        unlisted = [h for h in dest_hosts if h not in effective_hosts]
        return (unlisted[0], True) if unlisted else (dest_hosts[0], False)
    if isolation_scope == "workspace_blind":
        return None, True
    if is_browser_navigation_action(action_name) or not effective_hosts:
        return None, True
    return None, False


def resolve_connector_action_risk(
    *,
    tool_name: str,
    default_risk: ActionRisk,
    connector: ConnectorRecord | None,
    action_name: str,
    arguments: Mapping[str, object],
) -> tuple[ActionRisk, bool]:
    """Resolve `action_risk` strictly from server-owned connector config & dispatched HTTP op."""
    if tool_name in {"web_search", "web_fetch"}:
        return "read", False
    if connector is not None:
        if connector.kind == "http":
            bound = bind_http_connector_operation(
                connector=connector,
                action_name=action_name,
                arguments=arguments,
            )
            return bound.risk, bound.unclassified
        raw_map = connector.config.get("action_risks")
        if isinstance(raw_map, Mapping):
            parsed = _parse_action_risk_label(raw_map.get(action_name))
            if parsed is not None:
                return parsed, False
        # Unclassified connector tool fails closed to `external_write`!
        return "external_write", True
    return default_risk, False
