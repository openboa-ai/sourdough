"""L2 server-owned outbound classification, financial reservation, and gateway settlement."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, Final, Literal

from sourdough.company.validators import (
    assert_agent_connector_allowed_tx,
    parse_operation_rules,
    parse_stored_rate_limit_policy,
    require_running_worker_tx,
    scrub_json_value,
)
from sourdough.domain.clock import format_utc, now_utc_str, utc_month_key
from sourdough.domain.errors import (
    ConflictError,
    ForbiddenError,
    InvariantError,
    NotFoundError,
    PolicyDeniedError,
    SourdoughError,
    ValidationError,
)
from sourdough.domain.ids import canonical_json_sha256
from sourdough.domain.policy import (
    classify_connector_operation,
    compute_task_idempotency_key,
    evaluate_commons_quota,
    evaluate_external_action_policy,
    has_ascii_ctl,
    rate_limit_bucket_key,
    validate_http_allowlist,
)
from sourdough.platform.egress import McpToolListResult

if TYPE_CHECKING:
    from sourdough.company.company import CompanyService
    from sourdough.domain.types import ActionRisk, ConnectorKind, StopKind
    from sourdough.platform.db import ReadSqlTx, SqlTx
    from sourdough.platform.egress import OutboundGateway, OutboundResponse

_MAX_CALL_ID_LEN: Final[int] = 128
_MAX_INT64: Final[int] = (1 << 63) - 1


def _extract_dotted_field(obj: object, field_path: str) -> object:
    cur: object = obj
    for part in field_path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _require_nonneg_int64(val: object, code: str, msg: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0 or val > _MAX_INT64:
        raise ValidationError(code, msg)
    return val


def resolve_financial_amount(
    *,
    action_risk: ActionRisk,
    amount_field: str | None,
    payload_obj: object,
    claimed_amount_micros: int | None,
) -> int | None:
    """Resolve and strictly validate int64 `amount_micros` for financial calls."""
    if action_risk != "financial":
        return None
    claimed: int | None = None
    if claimed_amount_micros is not None:
        claimed = _require_nonneg_int64(
            claimed_amount_micros,
            "financial_amount_required",
            "claimed_amount_micros must be an int64 in 0..2^63-1.",
        )
    if amount_field is not None:
        extracted = _require_nonneg_int64(
            _extract_dotted_field(payload_obj, amount_field),
            "financial_amount_required",
            f"Financial payload missing valid int64 '{amount_field}'.",
        )
        if claimed is not None and claimed != extracted:
            raise ValidationError(
                "financial_amount_mismatch", "Claimed amount differs from payload amount."
            )
        return extracted
    return _require_nonneg_int64(
        claimed,
        "financial_amount_required",
        "Financial actions require integer amount_micros in 0..2^63-1.",
    )


def current_monthly_financial_committed(tx: SqlTx, company_id: str, month_key: str) -> int:
    """Read current monthly committed financial micros inside a transaction."""
    row = tx.fetchone(
        "SELECT financial_committed_micros FROM budget_windows "
        "WHERE window_kind = 'company_monthly' AND scope_ref = ? AND window_key = ?",
        (company_id, month_key),
    )
    return int(str(row["financial_committed_micros"])) if row is not None else 0


def debit_financial_window(
    tx: SqlTx, *, company_id: str, month_key: str, amount_micros: int, now: str
) -> None:
    """Atomically reserve `amount_micros` in the exact UTC `YYYY-MM` window with int64 guard."""
    amt = _require_nonneg_int64(
        amount_micros, "financial_amount_overflow", "amount_micros exceeds int64 range."
    )
    cur = current_monthly_financial_committed(tx, company_id, month_key)
    if cur + amt > _MAX_INT64:
        raise ValidationError(
            "financial_amount_overflow", "Monthly financial commitment would overflow int64."
        )
    tx.execute(
        "INSERT INTO budget_windows (window_kind, scope_ref, window_key, spent_micros, "
        "financial_committed_micros, updated_at) VALUES ('company_monthly', ?, ?, 0, ?, ?) "
        "ON CONFLICT(window_kind, scope_ref, window_key) DO UPDATE SET "
        "financial_committed_micros = financial_committed_micros + "
        "excluded.financial_committed_micros, updated_at = excluded.updated_at",
        (company_id, month_key, amt, now),
    )


def release_financial_window(
    tx: SqlTx, *, company_id: str, month_key: str, amount_micros: int, now: str
) -> None:
    """Release reserved financial micros strictly from the exact persisted `month_key`."""
    tx.execute(
        "UPDATE budget_windows SET financial_committed_micros = "
        "MAX(0, financial_committed_micros - ?), updated_at = ? "
        "WHERE window_kind = 'company_monthly' AND scope_ref = ? AND window_key = ?",
        (amount_micros, now, company_id, month_key),
    )


def current_commons_window_calls(
    tx: SqlTx, *, connector_id: str, agent_id: str, bucket_key: str
) -> tuple[int, int]:
    """Read `(connector_window_calls, agent_window_calls)` for one exact integer quota bucket."""
    win_row = tx.fetchone(
        "SELECT call_count FROM budget_windows "
        "WHERE window_kind = 'connector_window' AND scope_ref = ? AND window_key = ?",
        (connector_id, bucket_key),
    )
    ag_row = tx.fetchone(
        "SELECT call_count FROM budget_windows "
        "WHERE window_kind = 'connector_agent_window' AND scope_ref = ? AND window_key = ?",
        (f"{connector_id}:{agent_id}", bucket_key),
    )
    return (
        int(str(win_row["call_count"])) if win_row is not None else 0,
        int(str(ag_row["call_count"])) if ag_row is not None else 0,
    )


def debit_commons_quota_window(
    tx: SqlTx, *, connector_id: str, agent_id: str, bucket_key: str, now: str
) -> None:
    """Atomically increment connector and per-agent commons call counts for one bucket."""
    for kind, scope_ref in (
        ("connector_window", connector_id),
        ("connector_agent_window", f"{connector_id}:{agent_id}"),
    ):
        tx.execute(
            "INSERT INTO budget_windows (window_kind, scope_ref, window_key, spent_micros, "
            "financial_committed_micros, call_count, updated_at) "
            "VALUES (?, ?, ?, 0, 0, 1, ?) "
            "ON CONFLICT(window_kind, scope_ref, window_key) DO UPDATE SET "
            "call_count = call_count + 1, updated_at = excluded.updated_at",
            (kind, scope_ref, bucket_key, now),
        )


def enforce_and_debit_commons_quota_tx(
    tx: SqlTx,
    *,
    connector: Mapping[str, object],
    agent_id: str,
    task_priority: int,
    epoch_seconds: int,
    now: str,
    allow_override: bool = False,
) -> None:
    """Enforce (unless founder override) and atomically debit connector commons quota."""
    rate_limit = parse_stored_rate_limit_policy(str(connector.get("rate_limit_policy_json", "{}")))
    if rate_limit is None:
        return
    connector_id = str(connector["connector_id"])
    bucket_key = rate_limit_bucket_key(epoch_seconds, rate_limit.window_seconds)
    if not allow_override:
        win_calls, ag_calls = current_commons_window_calls(
            tx, connector_id=connector_id, agent_id=agent_id, bucket_key=bucket_key
        )
        quota_ev = evaluate_commons_quota(
            priority=task_priority,
            window_calls=win_calls,
            agent_window_calls=ag_calls,
            rate_limit=rate_limit,
        )
        if not quota_ev.allowed:
            raise PolicyDeniedError(quota_ev.code, quota_ev.reason)
    debit_commons_quota_window(
        tx, connector_id=connector_id, agent_id=agent_id, bucket_key=bucket_key, now=now
    )


def unblock_task_if_no_open_proposals_tx(tx: SqlTx, *, task_id: str, now: str) -> bool:
    """Transition `blocked_proposal -> queued` ONLY when zero pending proposals/fulfillments."""
    open_cnt = tx.fetch_int(
        "SELECT COUNT(*) FROM proposals WHERE task_id = ? "
        "AND (status = 'pending' OR fulfillment_status = 'pending')",
        (task_id,),
    )
    if open_cnt > 0:
        return False
    cur = tx.execute(
        "UPDATE tasks SET status = 'queued', updated_at = ? "
        "WHERE task_id = ? AND status = 'blocked_proposal'",
        (now, task_id),
    )
    return cur.rowcount == 1


def assert_no_unknown_blocking_actions_tx(
    tx: SqlTx, *, task_id: str, connector_id: str, action_risk: str
) -> None:
    """Block financial/write dispatch while an `unknown` reconciliation remains unresolved."""
    if action_risk == "financial" and tx.fetchone(
        "SELECT 1 FROM external_actions "
        "WHERE connector_id = ? AND action_risk = 'financial' AND status = 'unknown' LIMIT 1",
        (connector_id,),
    ):
        raise ConflictError("unknown_action_pending", "Reconcile unknown financial first.")
    if action_risk in {"external_write", "financial"} and tx.fetchone(
        "SELECT 1 FROM external_actions "
        "WHERE task_id = ? AND connector_id = ? AND status = 'unknown' LIMIT 1",
        (task_id, connector_id),
    ):
        raise ConflictError("unknown_action_pending", "Reconcile unknown action first.")


def upsert_unknown_reconciliation_proposal_tx(
    company: CompanyService,
    tx: SqlTx,
    *,
    action_row: Mapping[str, object],
    reason: str,
    now: str,
) -> str:
    """Idempotently ensure one pending `unresolvable_deadlock` proposal and block the task."""
    ext_id = str(action_row["external_action_id"])
    task_id = str(action_row["task_id"])
    tx.execute(
        "UPDATE tasks SET status = 'blocked_proposal', updated_at = ? "
        "WHERE task_id = ? AND status NOT IN ('done', 'failed', 'cancelled')",
        (now, task_id),
    )
    existing = tx.fetchone(
        "SELECT proposal_id FROM proposals WHERE external_action_id = ? AND status = 'pending'",
        (ext_id,),
    )
    if existing is not None:
        return str(existing["proposal_id"])
    prop_id = company.ids.new_id("proposal")
    agent_id = str(action_row["agent_id"])
    session_id = str(action_row["session_id"]) if action_row["session_id"] else None
    clean_reason = company.scrubber.scrub_text(reason)
    clean_title = company.scrubber.scrub_text(
        f"Reconcile unknown action ({action_row['method']} {action_row['path']})"
    )
    raw_payload: dict[str, object] = {
        "external_action_id": ext_id,
        "connector_id": action_row["connector_id"],
        "action_risk": action_row["action_risk"],
        "amount_micros": action_row["amount_micros"],
        "method": action_row["method"],
        "path": action_row["path"],
        "budget_window_key": action_row["budget_window_key"],
        "reason": clean_reason,
    }
    scrubbed = scrub_json_value(company.scrubber, raw_payload)
    payload = scrubbed if isinstance(scrubbed, dict) else raw_payload
    tx.execute(
        "INSERT INTO proposals (proposal_id, task_id, session_id, agent_id, external_action_id, "
        "stop_kind, action_kind, title, summary, base_main_sha, payload_sha256, payload_json, "
        "status, resolution_note, fulfillment_status, created_at, resolved_at) "
        "VALUES (?, ?, ?, ?, ?, 'unresolvable_deadlock', 'external_action', ?, ?, NULL, ?, ?, "
        "'pending', '', 'none', ?, NULL)",
        (
            prop_id,
            task_id,
            session_id,
            agent_id,
            ext_id,
            clean_title,
            clean_reason,
            canonical_json_sha256(payload),
            json.dumps(payload, sort_keys=True),
            now,
        ),
    )
    company.record_audit(
        tx,
        actor_type="system",
        actor_id="proposals",
        event_type="proposal.reconciliation_created",
        resource_type="proposal",
        resource_id=prop_id,
        detail={"external_action_id": ext_id, "task_id": task_id},
    )
    return prop_id


def _validate_http_connector_allowlist(
    *, conn: Mapping[str, object], method: str, path: str
) -> tuple[str, str]:
    allowed_methods = [str(m) for m in json.loads(str(conn["allowed_methods_json"]))]
    allowed_paths = [str(p) for p in json.loads(str(conn["allowed_paths_json"])) if str(p).strip()]
    upper_method, _, _ = validate_http_allowlist(
        method=method,
        req_path=path,
        allowed_methods=allowed_methods,
        allowed_paths=allowed_paths,
    )
    return upper_method, path.strip()


class OutboundExecutor:
    """Server-owned outbound classification, reservation, dispatch, and 0ms Pause cancellation."""

    def __init__(self, *, company: CompanyService, egress: OutboundGateway) -> None:
        """Bind `CompanyService` and `OutboundGateway` and register async pause kill hook."""
        self._company = company
        self._egress = egress
        self._lock = threading.Lock()
        self._inflight: dict[asyncio.Task[object], asyncio.Event] = {}
        self._company.register_pause_hook(self.cancel_and_drain_inflight_egress)

    async def cancel_and_drain_inflight_egress(self) -> int:
        """Cancel active outbound gateway tasks and await fail-closed settlement (`0ms` Pause)."""
        with self._lock:
            entries = list(self._inflight.items())
        cancelled = 0
        for task, _ in entries:
            if not task.done():
                task.cancel()
                cancelled += 1
        if entries:
            async with asyncio.timeout(5.0):
                await asyncio.gather(*(ev.wait() for _, ev in entries), return_exceptions=True)
        return cancelled

    def load_active_connector_secret(self, tx: ReadSqlTx, secret_id: object) -> str | None:
        """Load active `scope='connector'` plaintext from `SecretStore` and register scrubber."""
        if not secret_id:
            return None
        sid = str(secret_id)
        sec = tx.fetchone("SELECT scope, status FROM secrets WHERE secret_id = ?", (sid,))
        if sec is None or sec["scope"] != "connector" or sec["status"] != "active":
            raise ForbiddenError("connector_secret_inactive", "Connector secret inactive/revoked.")
        val = self._company.secret_store.get(sid)
        self._company.scrubber.register(val)
        return val

    async def list_connector_mcp_tools(
        self, connector: Mapping[str, object]
    ) -> McpToolListResult | None:
        """Discover allowlisted upstream tools for one enabled `kind='mcp'` connector."""
        if str(connector.get("kind")) != "mcp":
            return None
        allowed_tools = tuple(str(t) for t in json.loads(str(connector["allowed_tools_json"])))
        if not allowed_tools:
            return None
        secret_value: str | None = None
        if connector.get("secret_id"):
            with self._company.db.read_tx() as tx:
                secret_value = self.load_active_connector_secret(tx, connector["secret_id"])
        allowed_hosts = tuple(str(h) for h in json.loads(str(connector["allowed_hosts_json"])))
        auth_cfg = json.loads(str(connector.get("auth_injection_json") or "{}")) or None
        done_ev = asyncio.Event()
        disc_task: asyncio.Task[object] = asyncio.create_task(
            self._egress.list_mcp_tools(
                base_url=str(connector["base_url"]),
                allowed_hosts=allowed_hosts,
                allowed_tools=allowed_tools,
                secret_value=secret_value,
                auth_injection=auth_cfg,
            )
        )
        with self._lock:
            self._inflight[disc_task] = done_ev
        try:
            with self._company.db.read_tx() as tx:
                self._company.require_active_company(tx)
            res = await disc_task
            return res if isinstance(res, McpToolListResult) else None
        except asyncio.CancelledError:
            disc_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, SourdoughError, OSError, ValueError):
                await disc_task
            raise
        finally:
            if not disc_task.done():
                disc_task.cancel()
                with contextlib.suppress(
                    asyncio.CancelledError, SourdoughError, OSError, ValueError
                ):
                    await disc_task
            done_ev.set()
            with self._lock:
                self._inflight.pop(disc_task, None)

    async def dispatch_via_gateway(
        self,
        *,
        connector: Mapping[str, object],
        method: str,
        path: str,
        tool_name: str | None,
        body: object | None,
        arguments: Mapping[str, object] | None,
        secret_value: str | None,
    ) -> OutboundResponse:
        """Dispatch one validated HTTP or MCP connector call via `OutboundGateway`."""
        allowed_hosts = tuple(json.loads(str(connector["allowed_hosts_json"])))
        auth_cfg = json.loads(str(connector["auth_injection_json"])) or None
        if str(connector["kind"]) == "mcp":
            if not tool_name or not tool_name.strip():
                raise ValidationError("invalid_mcp_call", "MCP connector call requires tool_name.")
            return await self._egress.dispatch_mcp_tool(
                base_url=str(connector["base_url"]),
                tool_name=tool_name.strip(),
                arguments=dict(arguments or {}),
                allowed_hosts=allowed_hosts,
                allowed_tools=tuple(json.loads(str(connector["allowed_tools_json"]))),
                secret_value=secret_value,
                auth_injection=auth_cfg,
            )
        return await self._egress.dispatch_http(
            base_url=str(connector["base_url"]),
            method=method,
            path=path,
            allowed_hosts=allowed_hosts,
            allowed_methods=tuple(json.loads(str(connector["allowed_methods_json"]))),
            allowed_paths=tuple(json.loads(str(connector["allowed_paths_json"]))),
            body=body,
            secret_value=secret_value,
            auth_injection=auth_cfg,
        )

    def _apply_settlement_update_tx(
        self,
        tx: SqlTx,
        *,
        company_id: str,
        row: Mapping[str, object],
        outcome: Literal["succeeded", "failed", "unknown"],
        status_code: int | None,
        sum_json: str,
        now: str,
    ) -> None:
        ext_id = str(row["external_action_id"])
        release_budget = outcome == "failed" and int(str(row["budget_reserved"])) == 1
        sql = (
            "UPDATE external_actions SET status = ?, budget_reserved = 0, "
            "response_status = ?, response_summary_json = ?, updated_at = ? "
            "WHERE external_action_id = ? AND status = 'executing'"
            if release_budget
            else "UPDATE external_actions SET status = ?, response_status = ?, "
            "response_summary_json = ?, updated_at = ? "
            "WHERE external_action_id = ? AND status = 'executing'"
        )
        cur = tx.execute(sql, (outcome, status_code, sum_json, now, ext_id))
        if cur.rowcount != 1:
            raise ConflictError("action_not_executing", "Action settled concurrently.")
        if release_budget and row["budget_window_key"] and row["amount_micros"] is not None:
            release_financial_window(
                tx,
                company_id=company_id,
                month_key=str(row["budget_window_key"]),
                amount_micros=int(str(row["amount_micros"])),
                now=now,
            )

    def settle_dispatched_action(
        self,
        *,
        company_id: str,
        ext_id: str,
        outcome: Literal["succeeded", "failed", "unknown"],
        status_code: int | None,
        summary_dict: Mapping[str, object],
        proposal_id_to_close: str | None = None,
        append_task_note: bool = False,
    ) -> dict[str, object]:
        """Atomically settle one `executing` action, release budget on fail, or open reconcile."""
        now = now_utc_str(self._company.clock)
        scrubbed_sum = scrub_json_value(self._company.scrubber, dict(summary_dict))
        sum_json = json.dumps(scrubbed_sum, sort_keys=True)
        reconcile_prop_id: str | None = None
        with self._company.db.write_tx() as tx:
            row = tx.fetchone(
                "SELECT * FROM external_actions WHERE external_action_id = ?", (ext_id,)
            )
            if row is None:
                raise InvariantError("missing_external_action", f"Missing action {ext_id}.")
            if str(row["status"]) != "executing":
                raise ConflictError(
                    "action_not_executing", f"External action {ext_id} is {row['status']!r}."
                )
            task_id = str(row["task_id"])
            self._apply_settlement_update_tx(
                tx,
                company_id=company_id,
                row=row,
                outcome=outcome,
                status_code=status_code,
                sum_json=sum_json,
                now=now,
            )
            if proposal_id_to_close is not None:
                tx.execute(
                    "UPDATE proposals SET fulfillment_status = ? "
                    "WHERE proposal_id = ? AND fulfillment_status = 'pending'",
                    ("completed" if outcome == "succeeded" else "failed", proposal_id_to_close),
                )
            if outcome == "unknown":
                reason = str(summary_dict.get("error_code") or "Upstream outcome ambiguous.")
                reconcile_prop_id = upsert_unknown_reconciliation_proposal_tx(
                    self._company, tx, action_row=row, reason=reason, now=now
                )
            elif append_task_note:
                note = f"Approved action {ext_id} {outcome} (http={status_code}): {sum_json[:400]}"
                self._company.append_task_update(tx, task_id=task_id, source="proposal", text=note)
                unblock_task_if_no_open_proposals_tx(tx, task_id=task_id, now=now)
            self._company.record_audit(
                tx,
                actor_type="system",
                actor_id="egress",
                event_type=f"external_action.{outcome}",
                resource_type="external_action",
                resource_id=ext_id,
                detail={"status_code": status_code, "reconcile_proposal_id": reconcile_prop_id},
            )
        if reconcile_prop_id is not None:
            self._company.emit_event(
                "proposal.created",
                {"proposal_id": reconcile_prop_id, "external_action_id": ext_id},
            )
        return {
            "status": outcome,
            "external_action_id": ext_id,
            "status_code": status_code,
            "response_summary": scrubbed_sum,
            "reconcile_proposal_id": reconcile_prop_id,
        }

    def _validate_caller_and_connector(
        self,
        tx: SqlTx,
        *,
        session_id: str,
        task_id: str,
        agent_id: str,
        connector_slug: str,
        clean_tool: str | None,
        method: str,
        path: str,
    ) -> tuple[dict[str, object], str, str, int]:
        task = require_running_worker_tx(
            tx,
            session_id=session_id,
            task_id=task_id,
            agent_id=agent_id,
            forbid_review=True,
            missing_as_not_found=True,
        )
        task_priority = int(str(task["priority"]))
        clean_slug = connector_slug.strip()
        assert_agent_connector_allowed_tx(tx, agent_id=agent_id, connector_slug=clean_slug)
        conn = tx.fetchone("SELECT * FROM connectors WHERE slug = ? AND enabled = 1", (clean_slug,))
        if conn is None:
            raise NotFoundError(
                "connector_not_found", f"Enabled connector not found: {connector_slug!r}"
            )
        if str(conn["kind"]) == "mcp":
            if not clean_tool:
                raise ValidationError("invalid_mcp_call", "MCP call requires tool_name.")
            allowed_tools = {str(t).strip() for t in json.loads(str(conn["allowed_tools_json"]))}
            if clean_tool not in allowed_tools and "*" not in allowed_tools:
                raise PolicyDeniedError("tool_not_allowlisted", f"MCP tool {clean_tool!r} denied.")
            return dict(conn), "POST", f"/mcp/{clean_tool}", task_priority
        if clean_tool is not None:
            raise ValidationError("invalid_http_call", "HTTP connector forbids tool_name.")
        eff_method, eff_path = _validate_http_connector_allowlist(
            conn=conn, method=method, path=path
        )
        return dict(conn), eff_method, eff_path, task_priority

    def _persist_held_action_tx(
        self,
        tx: SqlTx,
        *,
        ext_id: str,
        task_id: str,
        session_id: str,
        agent_id: str,
        connector: Mapping[str, object],
        idem_key: str,
        risk: ActionRisk,
        amount: int | None,
        method: str,
        path: str,
        req_sha: str,
        raw_req_str: str,
        stop_kind: StopKind,
        reason: str,
        now: str,
    ) -> dict[str, object]:
        tx.execute(
            "INSERT INTO external_actions (external_action_id, task_id, session_id, agent_id, "
            "connector_id, idempotency_key, action_risk, amount_micros, budget_window_key, "
            "budget_reserved, method, path, request_sha256, request_json, status, "
            "response_status, response_summary_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?, ?, ?, 'held', NULL, '{}', ?, ?)",
            (
                ext_id,
                task_id,
                session_id,
                agent_id,
                str(connector["connector_id"]),
                idem_key,
                risk,
                amount,
                method,
                path,
                req_sha,
                raw_req_str,
                now,
                now,
            ),
        )
        prop_id = self._company.ids.new_id("proposal")
        prop_payload: dict[str, object] = {
            "external_action_id": ext_id,
            "connector_slug": connector["slug"],
            "action_risk": risk,
            "amount_micros": amount,
            "method": method,
            "path": path,
            "request_sha256": req_sha,
        }
        tx.execute(
            "INSERT INTO proposals (proposal_id, task_id, session_id, agent_id, "
            "external_action_id, stop_kind, action_kind, title, summary, base_main_sha, "
            "payload_sha256, payload_json, status, resolution_note, fulfillment_status, "
            "created_at, resolved_at) VALUES (?, ?, ?, ?, ?, ?, 'external_action', ?, ?, NULL, "
            "?, ?, 'pending', '', 'none', ?, NULL)",
            (
                prop_id,
                task_id,
                session_id,
                agent_id,
                ext_id,
                stop_kind,
                f"Approve {connector['slug']} {method} {path}",
                reason,
                canonical_json_sha256(prop_payload),
                json.dumps(prop_payload, sort_keys=True),
                now,
            ),
        )
        tx.execute(
            "UPDATE tasks SET status = 'blocked_proposal', updated_at = ? WHERE task_id = ?",
            (now, task_id),
        )
        self._company.record_audit(
            tx,
            actor_type="agent",
            actor_id=agent_id,
            event_type="external_action.held",
            resource_type="external_action",
            resource_id=ext_id,
            detail={"proposal_id": prop_id, "stop_kind": stop_kind},
        )
        return {"status": "held_for_approval", "external_action_id": ext_id, "proposal_id": prop_id}

    def _replay_idempotent_tx(
        self, tx: SqlTx, *, idem_key: str, req_sha: str, amount: int | None
    ) -> dict[str, object] | None:
        existing = tx.fetchone(
            "SELECT * FROM external_actions WHERE idempotency_key = ?", (idem_key,)
        )
        if existing is None:
            return None
        if str(existing["request_sha256"]) != req_sha or existing["amount_micros"] != amount:
            raise ConflictError("idempotency_conflict", "Idempotency payload mismatch.")
        ex_status = str(existing["status"])
        replay_body: dict[str, object] = {
            "status": "held_for_approval" if ex_status == "held" else ex_status,
            "external_action_id": str(existing["external_action_id"]),
            "status_code": existing["response_status"],
            "response_summary": json.loads(str(existing["response_summary_json"])),
            "deduplicated": True,
        }
        if ex_status == "held":
            prop = tx.fetchone(
                "SELECT proposal_id FROM proposals WHERE external_action_id = ? "
                "AND status = 'pending' ORDER BY created_at DESC LIMIT 1",
                (str(existing["external_action_id"]),),
            )
            if prop is not None:
                replay_body["proposal_id"] = str(prop["proposal_id"])
        return replay_body

    def _prepare_outbound_tx(
        self,
        *,
        session_id: str,
        task_id: str,
        agent_id: str,
        connector_slug: str,
        clean_cid: str,
        clean_read_cid: str | None = None,
        method: str,
        path: str,
        clean_tool: str | None,
        body: object | None,
        arguments: Mapping[str, object] | None,
        claimed_amount_micros: int | None,
        req_sha: str,
        raw_req_str: str,
    ) -> tuple[dict[str, object] | None, str, str, dict[str, object], str, str, str | None]:
        now_dt = self._company.clock.now_utc()
        now, month_key = format_utc(now_dt), utc_month_key(now_dt)
        with self._company.db.write_tx() as tx:
            comp, policy = self._company.require_active_company(tx)
            company_id = str(comp["company_id"])
            conn, eff_method, eff_path, task_priority = self._validate_caller_and_connector(
                tx,
                session_id=session_id,
                task_id=task_id,
                agent_id=agent_id,
                connector_slug=connector_slug,
                clean_tool=clean_tool,
                method=method,
                path=path,
            )
            connector_id, raw_kind = str(conn["connector_id"]), str(conn["kind"])
            if raw_kind not in {"http", "mcp"}:
                raise InvariantError(
                    "invalid_connector_kind", f"Corrupt connector kind: {raw_kind!r}"
                )
            conn_kind: ConnectorKind = "mcp" if raw_kind == "mcp" else "http"
            risk, req_app, amt_field = classify_connector_operation(
                connector_kind=conn_kind,
                rules=parse_operation_rules(str(conn["operation_rules_json"])),
                method=eff_method,
                path=eff_path,
                tool_name=clean_tool,
            )
            amount = resolve_financial_amount(
                action_risk=risk,
                amount_field=amt_field,
                payload_obj=arguments if conn_kind == "mcp" else body,
                claimed_amount_micros=claimed_amount_micros,
            )
            effective_cid = (
                clean_read_cid if (risk == "read" and clean_read_cid is not None) else clean_cid
            )
            idem_key = compute_task_idempotency_key(task_id, connector_id, effective_cid)
            replay = self._replay_idempotent_tx(
                tx, idem_key=idem_key, req_sha=req_sha, amount=amount
            )
            if replay is not None:
                return replay, company_id, "", conn, eff_method, eff_path, None
            assert_no_unknown_blocking_actions_tx(
                tx, task_id=task_id, connector_id=connector_id, action_risk=risk
            )
            ev = evaluate_external_action_policy(
                action_risk=risk,
                requires_approval=req_app,
                amount_micros=amount,
                monthly_financial_committed_micros=current_monthly_financial_committed(
                    tx, company_id, month_key
                ),
                policy=policy,
            )
            ext_id = self._company.ids.new_id("external_action")
            if not ev.allowed:
                held = self._persist_held_action_tx(
                    tx,
                    ext_id=ext_id,
                    task_id=task_id,
                    session_id=session_id,
                    agent_id=agent_id,
                    connector=conn,
                    idem_key=idem_key,
                    risk=risk,
                    amount=amount,
                    method=eff_method,
                    path=eff_path,
                    req_sha=req_sha,
                    raw_req_str=raw_req_str,
                    stop_kind=ev.stop_kind or "irreversible_external",
                    reason=ev.reason or "Requires founder authorization.",
                    now=now,
                )
                return held, company_id, ext_id, conn, eff_method, eff_path, None
            secret_value = self.load_active_connector_secret(tx, conn["secret_id"])
            enforce_and_debit_commons_quota_tx(
                tx,
                connector=conn,
                agent_id=agent_id,
                task_priority=task_priority,
                epoch_seconds=int(now_dt.timestamp()),
                now=now,
            )
            budget_res, win_key = (0, None)
            if risk == "financial" and amount is not None:
                debit_financial_window(
                    tx, company_id=company_id, month_key=month_key, amount_micros=amount, now=now
                )
                budget_res, win_key = 1, month_key
            tx.execute(
                "INSERT INTO external_actions (external_action_id, task_id, session_id, agent_id, "
                "connector_id, idempotency_key, action_risk, amount_micros, budget_window_key, "
                "budget_reserved, method, path, request_sha256, request_json, status, "
                "response_status, response_summary_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'executing', NULL, '{}', ?, ?)",
                (
                    ext_id,
                    task_id,
                    session_id,
                    agent_id,
                    connector_id,
                    idem_key,
                    risk,
                    amount,
                    win_key,
                    budget_res,
                    eff_method,
                    eff_path,
                    req_sha,
                    raw_req_str,
                    now,
                    now,
                ),
            )
            return None, company_id, ext_id, conn, eff_method, eff_path, secret_value

    def _serialize_request(
        self,
        *,
        clean_tool: str | None,
        method: str,
        path: str,
        body: object | None,
        arguments: Mapping[str, object] | None,
    ) -> tuple[str, str, object | None, dict[str, object] | None]:
        if arguments is not None and not isinstance(arguments, Mapping):
            raise ValidationError(
                "invalid_outbound_payload", "MCP arguments must be a JSON object."
            )
        req_payload: dict[str, object] = (
            {"tool_name": clean_tool, "arguments": dict(arguments or {})}
            if clean_tool is not None
            else {"method": method.strip().upper(), "path": path.strip(), "body": body}
        )
        try:
            raw = json.dumps(req_payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
            sha = canonical_json_sha256(req_payload)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "invalid_outbound_payload", f"Outbound payload must be finite JSON: {exc}"
            ) from exc
        if self._company.scrubber.contains_secret(raw):
            raise ForbiddenError("secret_in_outbound_request", "Outbound body contains secret.")
        snap = json.loads(raw)
        snap_args = snap.get("arguments") if clean_tool is not None else None
        snap_body = None if clean_tool is not None else snap.get("body")
        return raw, sha, snap_body, snap_args if isinstance(snap_args, dict) else None

    async def execute_outbound_action(
        self,
        *,
        session_id: str,
        task_id: str,
        agent_id: str,
        connector_slug: str,
        client_call_id: str,
        read_client_call_id: str | None = None,
        method: str = "POST",
        path: str = "/",
        tool_name: str | None = None,
        body: object | None = None,
        arguments: Mapping[str, object] | None = None,
        claimed_amount_micros: int | None = None,
    ) -> dict[str, object]:
        """Classify, gate, reserve, and dispatch one server-controlled outbound call."""
        clean_cid = client_call_id.strip()
        if not clean_cid or len(clean_cid) > _MAX_CALL_ID_LEN or has_ascii_ctl(clean_cid):
            raise ValidationError("invalid_client_call_id", "Invalid client_call_id.")
        clean_read_cid: str | None = None
        if read_client_call_id is not None:
            clean_read_cid = read_client_call_id.strip()
            if (
                not clean_read_cid
                or len(clean_read_cid) > _MAX_CALL_ID_LEN
                or has_ascii_ctl(clean_read_cid)
            ):
                raise ValidationError("invalid_client_call_id", "Invalid read_client_call_id.")
        clean_tool = tool_name.strip() if tool_name is not None else None
        raw_req_str, req_sha, snap_body, snap_args = self._serialize_request(
            clean_tool=clean_tool, method=method, path=path, body=body, arguments=arguments
        )
        short, company_id, ext_id, conn, eff_method, eff_path, secret_val = (
            self._prepare_outbound_tx(
                session_id=session_id,
                task_id=task_id,
                agent_id=agent_id,
                connector_slug=connector_slug,
                clean_cid=clean_cid,
                clean_read_cid=clean_read_cid,
                method=method,
                path=path,
                clean_tool=clean_tool,
                body=snap_body,
                arguments=snap_args,
                claimed_amount_micros=claimed_amount_micros,
                req_sha=req_sha,
                raw_req_str=raw_req_str,
            )
        )
        if short is not None:
            if short.get("status") == "held_for_approval" and not short.get("deduplicated"):
                self._company.emit_event(
                    "proposal.created",
                    {"proposal_id": short["proposal_id"], "external_action_id": ext_id},
                )
            return short
        return await self.dispatch_and_settle_executing(
            company_id=company_id,
            ext_id=ext_id,
            connector=conn,
            method=eff_method,
            path=eff_path,
            tool_name=clean_tool,
            body=snap_body,
            arguments=snap_args,
            secret_value=secret_val,
        )

    async def dispatch_and_settle_executing(
        self,
        *,
        company_id: str,
        ext_id: str,
        connector: Mapping[str, object],
        method: str,
        path: str,
        tool_name: str | None,
        body: object | None,
        arguments: Mapping[str, object] | None,
        secret_value: str | None,
        proposal_id_to_close: str | None = None,
        append_task_note: bool = False,
    ) -> dict[str, object]:
        """Dispatch an `executing` action in an isolated child task and settle fail-closed."""
        settled = asyncio.Event()
        child: asyncio.Task[OutboundResponse] = asyncio.create_task(
            self.dispatch_via_gateway(
                connector=connector,
                method=method,
                path=path,
                tool_name=tool_name,
                body=body,
                arguments=arguments,
                secret_value=secret_value,
            )
        )
        with self._lock:
            self._inflight[child] = settled
        try:
            resp = await child
        except (PolicyDeniedError, ForbiddenError, ValidationError) as exc:
            self.settle_dispatched_action(
                company_id=company_id,
                ext_id=ext_id,
                outcome="failed",
                status_code=None,
                summary_dict={"error_code": exc.code, "message": exc.message},
                proposal_id_to_close=proposal_id_to_close,
                append_task_note=append_task_note,
            )
            raise
        except asyncio.CancelledError:
            if not child.done():
                child.cancel()
                with contextlib.suppress(
                    asyncio.CancelledError, SourdoughError, OSError, RuntimeError, ValueError
                ):
                    await child
            self.settle_dispatched_action(
                company_id=company_id,
                ext_id=ext_id,
                outcome="unknown",
                status_code=None,
                summary_dict={"error_code": "cancelled_in_flight"},
                proposal_id_to_close=proposal_id_to_close,
            )
            raise
        except Exception as exc:
            self.settle_dispatched_action(
                company_id=company_id,
                ext_id=ext_id,
                outcome="unknown",
                status_code=None,
                summary_dict={"error_code": type(exc).__name__, "message": str(exc)},
                proposal_id_to_close=proposal_id_to_close,
            )
            raise
        else:
            return self.settle_dispatched_action(
                company_id=company_id,
                ext_id=ext_id,
                outcome=resp.outcome,
                status_code=resp.status_code,
                summary_dict={
                    "body": resp.body_text,
                    "truncated": resp.truncated,
                    "error_code": resp.error_code,
                },
                proposal_id_to_close=proposal_id_to_close,
                append_task_note=append_task_note,
            )
        finally:
            with self._lock:
                self._inflight.pop(child, None)
            settled.set()
