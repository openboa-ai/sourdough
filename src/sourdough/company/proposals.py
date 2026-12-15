"""L2 Proposals (4 Human Stops) resolution truth table and startup recovery."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final, Literal

from sourdough.company.outbound import (
    OutboundExecutor,
    debit_financial_window,
    release_financial_window,
    unblock_task_if_no_open_proposals_tx,
    upsert_unknown_reconciliation_proposal_tx,
)
from sourdough.company.validators import require_row, validate_page_bounds
from sourdough.domain.clock import format_utc, now_utc_str, utc_month_key
from sourdough.domain.errors import (
    ConflictError,
    InvariantError,
    NotFoundError,
    PausedError,
    ValidationError,
)
from sourdough.domain.ids import canonical_json_sha256

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.company.company import CompanyService
    from sourdough.company.merge_gate import MergeGate
    from sourdough.platform.db import SqlTx
    from sourdough.platform.egress import OutboundGateway

ProposalAction = Literal["approve", "steer", "reject", "reconcile"]
ReconcileOutcome = Literal["succeeded", "failed"]
_VALID_PROPOSAL_ACTIONS: Final[frozenset[str]] = frozenset(
    {"approve", "steer", "reject", "reconcile"}
)
_VALID_RECONCILE_OUTCOMES: Final[frozenset[str]] = frozenset({"succeeded", "failed"})


class ProposalService:
    """Authoritative L2 manager for the 4 Human Stops, outbound orchestration, and recovery."""

    def __init__(
        self,
        *,
        company: CompanyService,
        merge_gate: MergeGate,
        egress: OutboundGateway,
    ) -> None:
        """Bind `CompanyService`, `MergeGate`, and `OutboundGateway`."""
        self._company = company
        self._merge_gate = merge_gate
        self._outbound = OutboundExecutor(company=company, egress=egress)

    async def cancel_and_drain_inflight_egress(self) -> int:
        """Cancel all active outbound gateway tasks and await fail-closed settlement."""
        return await self._outbound.cancel_and_drain_inflight_egress()

    def list_proposals(
        self, *, status: str | None = None, limit: int = 200, offset: int = 0
    ) -> dict[str, object]:
        """List proposals optionally filtered by lifecycle status with bounded pagination."""
        lim, off = validate_page_bounds(limit, offset)
        with self._company.db.read_tx() as tx:
            if status is not None:
                rows, truncated = tx.fetch_bounded(
                    "SELECT * FROM proposals WHERE status = ? "
                    "ORDER BY created_at DESC, proposal_id ASC LIMIT ? OFFSET ?",
                    (status, lim + 1, off),
                    limit=lim,
                )
            else:
                rows, truncated = tx.fetch_bounded(
                    "SELECT * FROM proposals "
                    "ORDER BY created_at DESC, proposal_id ASC LIMIT ? OFFSET ?",
                    (lim + 1, off),
                    limit=lim,
                )
        return {"proposals": rows, "truncated": truncated, "limit": lim, "offset": off}

    def list_external_actions(
        self,
        *,
        task_id: str | None = None,
        status: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, object]:
        """List external actions optionally filtered by `task_id` and/or `status`."""
        lim, off = validate_page_bounds(limit, offset)
        clauses: list[str] = []
        params: list[object] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.extend((lim + 1, off))
        with self._company.db.read_tx() as tx:
            rows, truncated = tx.fetch_bounded(
                f"SELECT * FROM external_actions {where}"
                "ORDER BY created_at DESC, external_action_id ASC LIMIT ? OFFSET ?",
                tuple(params),
                limit=lim,
            )
        return {"external_actions": rows, "truncated": truncated, "limit": lim, "offset": off}

    async def execute_outbound_action(
        self,
        *,
        session_id: str,
        task_id: str,
        agent_id: str,
        connector_slug: str,
        client_call_id: str,
        method: str = "POST",
        path: str = "/",
        tool_name: str | None = None,
        body: object | None = None,
        arguments: Mapping[str, object] | None = None,
        claimed_amount_micros: int | None = None,
    ) -> dict[str, object]:
        """Classify, gate, reserve, and dispatch one server-controlled outbound call."""
        return await self._outbound.execute_outbound_action(
            session_id=session_id,
            task_id=task_id,
            agent_id=agent_id,
            connector_slug=connector_slug,
            client_call_id=client_call_id,
            method=method,
            path=path,
            tool_name=tool_name,
            body=body,
            arguments=arguments,
            claimed_amount_micros=claimed_amount_micros,
        )

    def request_decision(
        self,
        *,
        session_id: str,
        task_id: str,
        agent_id: str,
        title: str,
        summary: str,
        options: tuple[str, ...] = (),
    ) -> dict[str, object]:
        """Create an `unresolvable_deadlock` decision `Proposal` and block the running task."""
        clean_title = self._company.scrubber.scrub_text(title.strip())
        clean_summary = self._company.scrubber.scrub_text(summary.strip())
        if not clean_title or not clean_summary:
            raise ValidationError("invalid_decision", "Decision title and summary are required.")
        clean_opts = [
            self._company.scrubber.scrub_text(o.strip()) for o in options if o and o.strip()
        ]
        payload = {"title": clean_title, "summary": clean_summary, "options": clean_opts}
        prop_id, now = self._company.ids.new_id("proposal"), now_utc_str(self._company.clock)
        with self._company.db.write_tx() as tx:
            self._company.require_active_company(tx)
            ag = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?", (agent_id,))
            if ag is None:
                raise NotFoundError("agent_not_found", f"Agent not found: {agent_id}")
            if str(ag["status"]) != "active":
                raise ConflictError("agent_not_active", "Inactive agents cannot escalate.")
            task = tx.fetchone("SELECT agent_id, status FROM tasks WHERE task_id = ?", (task_id,))
            if task is None:
                raise NotFoundError("task_not_found", f"Task not found: {task_id}")
            if task["status"] != "running" or str(task["agent_id"]) != agent_id:
                raise ConflictError(
                    "task_not_running", "Only the owning running task can escalate."
                )
            ses = tx.fetchone(
                "SELECT task_id, agent_id, status FROM sessions WHERE session_id = ?",
                (session_id,),
            )
            if (
                ses is None
                or ses["status"] != "running"
                or str(ses["task_id"]) != task_id
                or str(ses["agent_id"]) != agent_id
            ):
                raise ConflictError("session_not_running", "Session is not actively running.")
            tx.execute(
                "INSERT INTO proposals (proposal_id, task_id, session_id, agent_id, "
                "external_action_id, stop_kind, action_kind, title, summary, base_main_sha, "
                "payload_sha256, payload_json, status, resolution_note, fulfillment_status, "
                "created_at, resolved_at) VALUES (?, ?, ?, ?, NULL, 'unresolvable_deadlock', "
                "'decision', ?, ?, NULL, ?, ?, 'pending', '', 'none', ?, NULL)",
                (
                    prop_id,
                    task_id,
                    session_id,
                    agent_id,
                    clean_title,
                    clean_summary,
                    canonical_json_sha256(payload),
                    json.dumps(payload, sort_keys=True),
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
                event_type="proposal.decision_requested",
                resource_type="proposal",
                resource_id=prop_id,
                detail={"task_id": task_id, "title": clean_title},
            )
            created = tx.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (prop_id,))
        self._company.emit_event("proposal.created", {"proposal_id": prop_id, "task_id": task_id})
        return require_row(created, "proposal")

    def _cas_proposal_tx(
        self,
        tx: SqlTx,
        *,
        proposal_id: str,
        expected_sha: str,
        new_status: str,
        resolution_note: str,
        fulfillment_status: str,
        now: str,
    ) -> None:
        cur = tx.execute(
            "UPDATE proposals SET status = ?, resolution_note = ?, fulfillment_status = ?, "
            "resolved_at = ? WHERE proposal_id = ? AND status = 'pending' AND payload_sha256 = ?",
            (new_status, resolution_note, fulfillment_status, now, proposal_id, expected_sha),
        )
        if cur.rowcount != 1:
            raise ConflictError(
                "proposal_not_pending",
                "Proposal was already resolved or payload_sha256 did not match.",
            )

    def _require_active_agent_and_blocked_task_tx(
        self, tx: SqlTx, *, agent_id: str, task_id: str
    ) -> None:
        ag = tx.fetchone("SELECT status FROM agents WHERE agent_id = ?", (agent_id,))
        if ag is None:
            raise NotFoundError("agent_not_found", f"Agent not found: {agent_id}")
        if str(ag["status"]) != "active":
            raise ConflictError("agent_not_active", "Resume agent before approving its proposal.")
        task = tx.fetchone("SELECT status FROM tasks WHERE task_id = ?", (task_id,))
        if task is None:
            raise NotFoundError("task_not_found", f"Task not found: {task_id}")
        if str(task["status"]) != "blocked_proposal":
            raise ConflictError("task_not_blocked", f"Task {task_id} is {task['status']!r}.")

    def _resolve_simple_proposal(
        self,
        *,
        prop: Mapping[str, object],
        action: ProposalAction,
        expected_sha: str,
        note: str,
        now: str,
    ) -> dict[str, object]:
        if action == "reconcile":
            raise ValidationError(
                "invalid_action", "This proposal kind does not support reconcile."
            )
        prop_id, task_id, kind = (
            str(prop["proposal_id"]),
            str(prop["task_id"]),
            str(prop["action_kind"]),
        )
        new_status = {"approve": "approved", "steer": "steered", "reject": "rejected"}[action]
        with self._company.db.write_tx() as tx:
            if action in {"approve", "steer"}:
                self._company.require_active_company(tx)
            self._cas_proposal_tx(
                tx,
                proposal_id=prop_id,
                expected_sha=expected_sha,
                new_status=new_status,
                resolution_note=note,
                fulfillment_status="none",
                now=now,
            )
            if action == "reject":
                child_row = tx.fetchone(
                    "SELECT task_id, parent_task_id, mode, pending_merge_id "
                    "FROM tasks WHERE task_id = ?",
                    (task_id,),
                )
                if child_row is not None and child_row["pending_merge_id"] is not None:
                    raise ConflictError(
                        "merge_in_flight",
                        "Cannot reject proposal while task has an unrecovered pending merge.",
                    )
                if tx.fetchone(
                    "SELECT 1 FROM external_actions WHERE task_id = ? AND status = 'executing'",
                    (task_id,),
                ):
                    raise ConflictError(
                        "external_action_executing",
                        "Cannot reject proposal while an external action is executing.",
                    )
                if tx.fetchone(
                    "SELECT 1 FROM proposals WHERE task_id = ? AND fulfillment_status = 'pending'",
                    (task_id,),
                ):
                    raise ConflictError(
                        "proposal_fulfillment_in_flight",
                        "Cannot reject proposal while another proposal fulfillment is in flight.",
                    )
                tx.execute(
                    "UPDATE proposals SET status = 'superseded', resolved_at = ? "
                    "WHERE task_id = ? AND proposal_id != ? AND status = 'pending' "
                    "AND (external_action_id IS NULL OR external_action_id NOT IN "
                    "(SELECT external_action_id FROM external_actions WHERE status = 'unknown'))",
                    (now, task_id, prop_id),
                )
                tx.execute(
                    "UPDATE external_actions SET status = 'cancelled', updated_at = ? "
                    "WHERE task_id = ? AND status = 'held'",
                    (now, task_id),
                )
                cur = tx.execute(
                    "UPDATE tasks SET status = 'cancelled', completed_at = ?, updated_at = ? "
                    "WHERE task_id = ? AND status = 'blocked_proposal'",
                    (now, now, task_id),
                )
                if cur.rowcount == 1 and child_row is not None:
                    self._company.notify_parent_task_tx(
                        tx,
                        child_row=child_row,
                        outcome_text="cancelled (proposal rejected)",
                        now=now,
                    )
            else:
                self._company.append_task_update(
                    tx,
                    task_id=task_id,
                    source="proposal",
                    text=f"Founder {new_status}: {note or 'proceed'}",
                )
                unblock_task_if_no_open_proposals_tx(tx, task_id=task_id, now=now)
            self._company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type=f"proposal.{action}",
                resource_type="proposal",
                resource_id=prop_id,
                detail={"action_kind": kind},
            )
            res = require_row(
                tx.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (prop_id,)), "proposal"
            )
        self._company.emit_event("proposal.resolved", {"proposal_id": prop_id, "action": action})
        return res

    def _parse_gated_merge_payload(self, prop: Mapping[str, object]) -> tuple[str, int, str]:
        try:
            payload = json.loads(str(prop["payload_json"]))
        except (TypeError, ValueError) as exc:
            raise InvariantError(
                "invalid_proposal_payload", "Malformed gated_merge payload."
            ) from exc
        if not isinstance(payload, dict):
            raise InvariantError("invalid_proposal_payload", "gated_merge payload must be object.")
        sha = payload.get("checked_sha")
        seq = payload.get("expected_update_seq")
        if not isinstance(sha, str) or not sha.strip():
            raise InvariantError("invalid_proposal_payload", "gated_merge missing checked_sha.")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise InvariantError("invalid_proposal_payload", "gated_merge bad expected_update_seq.")
        return sha.strip(), seq, str(payload.get("summary") or prop["summary"])

    def _recover_failed_gated_merge_tx(self, *, prop_id: str, task_id: str, reason: str) -> None:
        now = now_utc_str(self._company.clock)
        with self._company.db.write_tx() as tx:
            task = tx.fetchone(
                "SELECT status, pending_merge_id FROM tasks WHERE task_id = ?", (task_id,)
            )
            if task is not None and (task["status"] == "done" or task["pending_merge_id"]):
                return
            cur = tx.execute(
                "UPDATE proposals SET fulfillment_status = 'failed' "
                "WHERE proposal_id = ? AND fulfillment_status = 'pending'",
                (prop_id,),
            )
            if cur.rowcount == 1 and task is not None:
                self._company.append_task_update(
                    tx,
                    task_id=task_id,
                    source="proposal",
                    text=f"Approved gated_merge {prop_id} did not complete: {reason[:300]}",
                )
                unblock_task_if_no_open_proposals_tx(tx, task_id=task_id, now=now)

    async def _approve_gated_merge(
        self,
        *,
        comp_status: str,
        prop: Mapping[str, object],
        expected_sha: str,
        note: str,
        now: str,
    ) -> dict[str, object]:
        if comp_status != "active":
            raise PausedError("company_paused", "Cannot approve gated_merge while paused.")
        prop_id, task_id, agent_id = (
            str(prop["proposal_id"]),
            str(prop["task_id"]),
            str(prop["agent_id"]),
        )
        checked_sha, expected_seq, summary = self._parse_gated_merge_payload(prop)
        with self._company.db.write_tx() as tx:
            self._company.require_active_company(tx)
            self._require_active_agent_and_blocked_task_tx(tx, agent_id=agent_id, task_id=task_id)
            self._cas_proposal_tx(
                tx,
                proposal_id=prop_id,
                expected_sha=expected_sha,
                new_status="approved",
                resolution_note=note,
                fulfillment_status="pending",
                now=now,
            )
            self._company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="proposal.approve",
                resource_type="proposal",
                resource_id=prop_id,
                detail={"action_kind": "gated_merge"},
            )
        try:
            merge_res = await self._merge_gate.fulfill_approved_gated_merge(
                proposal_id=prop_id,
                task_id=task_id,
                checked_sha=checked_sha,
                expected_update_seq=expected_seq,
                summary=summary,
            )
        except BaseException as exc:
            self._recover_failed_gated_merge_tx(
                prop_id=prop_id,
                task_id=task_id,
                reason=self._company.scrubber.scrub_text(f"{type(exc).__name__}: {exc}"),
            )
            raise
        with self._company.db.read_tx() as tx:
            updated = require_row(
                tx.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (prop_id,)), "proposal"
            )
        self._company.emit_event(
            "proposal.resolved",
            {"proposal_id": prop_id, "action": "approve", "merge": merge_res.status},
        )
        return {**updated, "merge_status": merge_res.status, "merge_sha": merge_res.merge_sha}

    def _resolve_unknown_reconcile(
        self,
        *,
        company_id: str,
        prop: Mapping[str, object],
        ext_id: str,
        expected_sha: str,
        note: str,
        reconcile_outcome: ReconcileOutcome | None,
        now: str,
    ) -> dict[str, object]:
        if reconcile_outcome not in _VALID_RECONCILE_OUTCOMES:
            raise ValidationError(
                "invalid_reconcile_outcome",
                "Reconciling requires reconcile_outcome='succeeded'|'failed'.",
            )
        prop_id, task_id = str(prop["proposal_id"]), str(prop["task_id"])
        with self._company.db.write_tx() as tx:
            ext_row = tx.fetchone(
                "SELECT * FROM external_actions WHERE external_action_id = ?", (ext_id,)
            )
            if ext_row is None or str(ext_row["status"]) != "unknown":
                raise ConflictError("action_not_unknown", "External action is no longer unknown.")
            self._cas_proposal_tx(
                tx,
                proposal_id=prop_id,
                expected_sha=expected_sha,
                new_status="reconciled",
                resolution_note=note,
                fulfillment_status="none",
                now=now,
            )
            new_reserved = int(str(ext_row["budget_reserved"]))
            if reconcile_outcome == "failed" and new_reserved == 1:
                if ext_row["budget_window_key"] and ext_row["amount_micros"] is not None:
                    release_financial_window(
                        tx,
                        company_id=company_id,
                        month_key=str(ext_row["budget_window_key"]),
                        amount_micros=int(str(ext_row["amount_micros"])),
                        now=now,
                    )
                new_reserved = 0
            sum_json = json.dumps(
                {"reconcile_outcome": reconcile_outcome, "note": note}, sort_keys=True
            )
            cur = tx.execute(
                "UPDATE external_actions SET status = 'reconciled', budget_reserved = ?, "
                "response_summary_json = ?, updated_at = ? "
                "WHERE external_action_id = ? AND status = 'unknown'",
                (new_reserved, sum_json, now, ext_id),
            )
            if cur.rowcount != 1:
                raise ConflictError("action_not_unknown", "External action is no longer unknown.")
            self._company.append_task_update(
                tx,
                task_id=task_id,
                source="proposal",
                text=f"Founder reconciled unknown action {ext_id} as {reconcile_outcome}: {note}",
            )
            unblock_task_if_no_open_proposals_tx(tx, task_id=task_id, now=now)
            self._company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="proposal.reconcile",
                resource_type="proposal",
                resource_id=prop_id,
                detail={"reconcile_outcome": reconcile_outcome, "external_action_id": ext_id},
            )
            res = require_row(
                tx.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (prop_id,)), "proposal"
            )
        self._company.emit_event(
            "proposal.resolved", {"proposal_id": prop_id, "action": "reconcile"}
        )
        return res

    def _prepare_approved_held_tx(
        self, *, prop: Mapping[str, object], ext_id: str, expected_sha: str, note: str
    ) -> tuple[str, dict[str, object], dict[str, object], dict[str, object], str | None]:
        prop_id, task_id, agent_id = (
            str(prop["proposal_id"]),
            str(prop["task_id"]),
            str(prop["agent_id"]),
        )
        now_dt = self._company.clock.now_utc()
        now, month_key = format_utc(now_dt), utc_month_key(now_dt)
        with self._company.db.write_tx() as tx:
            comp, _ = self._company.require_active_company(tx)
            company_id = str(comp["company_id"])
            self._require_active_agent_and_blocked_task_tx(tx, agent_id=agent_id, task_id=task_id)
            ext_row = tx.fetchone(
                "SELECT * FROM external_actions WHERE external_action_id = ?", (ext_id,)
            )
            if ext_row is None or str(ext_row["status"]) != "held":
                raise ConflictError("action_not_held", "External action is no longer held.")
            risk = str(ext_row["action_risk"])
            connector_id = str(ext_row["connector_id"])
            if risk == "financial" and tx.fetchone(
                "SELECT 1 FROM external_actions "
                "WHERE connector_id = ? AND action_risk = 'financial' AND status = 'unknown' "
                "LIMIT 1",
                (connector_id,),
            ):
                raise ConflictError("unknown_action_pending", "Reconcile unknown financial first.")
            if risk in {"external_write", "financial"} and tx.fetchone(
                "SELECT 1 FROM external_actions "
                "WHERE task_id = ? AND connector_id = ? AND status = 'unknown' LIMIT 1",
                (task_id, connector_id),
            ):
                raise ConflictError("unknown_action_pending", "Reconcile unknown action first.")
            conn = tx.fetchone(
                "SELECT * FROM connectors WHERE connector_id = ? AND enabled = 1",
                (str(ext_row["connector_id"]),),
            )
            if conn is None:
                raise ConflictError("connector_disabled", "Connector is disabled or missing.")
            connector_row = dict(conn)
            secret_val = self._outbound.load_active_connector_secret(tx, connector_row["secret_id"])
            self._cas_proposal_tx(
                tx,
                proposal_id=prop_id,
                expected_sha=expected_sha,
                new_status="approved",
                resolution_note=note,
                fulfillment_status="pending",
                now=now,
            )
            budget_res, win_key = (0, None)
            if str(ext_row["action_risk"]) == "financial" and ext_row["amount_micros"] is not None:
                debit_financial_window(
                    tx,
                    company_id=company_id,
                    month_key=month_key,
                    amount_micros=int(str(ext_row["amount_micros"])),
                    now=now,
                )
                budget_res, win_key = 1, month_key
            cur = tx.execute(
                "UPDATE external_actions SET status = 'executing', budget_window_key = ?, "
                "budget_reserved = ?, updated_at = ? "
                "WHERE external_action_id = ? AND status = 'held' AND budget_reserved = 0",
                (win_key, budget_res, now, ext_id),
            )
            if cur.rowcount != 1:
                raise ConflictError("action_not_held", "External action is no longer held.")
            self._company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type="proposal.approve",
                resource_type="proposal",
                resource_id=prop_id,
                detail={"external_action_id": ext_id},
            )
            req_data = json.loads(str(ext_row["request_json"]))
            return company_id, dict(ext_row), connector_row, dict(req_data), secret_val

    async def _approve_held_external_action(
        self, *, prop: Mapping[str, object], ext_id: str, expected_sha: str, note: str
    ) -> dict[str, object]:
        prop_id = str(prop["proposal_id"])
        company_id, ext_row, connector_row, req_data, secret_val = self._prepare_approved_held_tx(
            prop=prop, ext_id=ext_id, expected_sha=expected_sha, note=note
        )
        raw_tool = req_data.get("tool_name")
        clean_tool = raw_tool.strip() if isinstance(raw_tool, str) and raw_tool.strip() else None
        raw_args = req_data.get("arguments")
        dispatch_result = await self._outbound.dispatch_and_settle_executing(
            company_id=company_id,
            ext_id=ext_id,
            connector=connector_row,
            method=str(ext_row["method"]),
            path=str(ext_row["path"]),
            tool_name=clean_tool,
            body=req_data.get("body"),
            arguments=raw_args if isinstance(raw_args, dict) else None,
            secret_value=secret_val,
            proposal_id_to_close=prop_id,
            append_task_note=True,
        )
        with self._company.db.read_tx() as tx:
            updated = require_row(
                tx.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (prop_id,)), "proposal"
            )
        self._company.emit_event("proposal.resolved", {"proposal_id": prop_id, "action": "approve"})
        return {**updated, "dispatch": dispatch_result}

    def _cancel_held_external_action(
        self,
        *,
        prop: Mapping[str, object],
        ext_id: str,
        action: Literal["steer", "reject"],
        expected_sha: str,
        note: str,
        now: str,
    ) -> dict[str, object]:
        prop_id, task_id = str(prop["proposal_id"]), str(prop["task_id"])
        new_status = "steered" if action == "steer" else "rejected"
        verb = "steered" if action == "steer" else "denied"
        with self._company.db.write_tx() as tx:
            if action == "steer":
                self._company.require_active_company(tx)
            self._cas_proposal_tx(
                tx,
                proposal_id=prop_id,
                expected_sha=expected_sha,
                new_status=new_status,
                resolution_note=note,
                fulfillment_status="none",
                now=now,
            )
            cur = tx.execute(
                "UPDATE external_actions SET status = 'cancelled', updated_at = ? "
                "WHERE external_action_id = ? AND status = 'held'",
                (now, ext_id),
            )
            if cur.rowcount != 1:
                raise ConflictError("action_not_held", "External action is no longer held.")
            self._company.append_task_update(
                tx,
                task_id=task_id,
                source="proposal",
                text=f"Founder {verb} held external action {ext_id}: {note}",
            )
            unblock_task_if_no_open_proposals_tx(tx, task_id=task_id, now=now)
            self._company.record_audit(
                tx,
                actor_type="founder",
                actor_id="founder",
                event_type=f"proposal.{action}",
                resource_type="proposal",
                resource_id=prop_id,
                detail={"external_action_id": ext_id},
            )
            res = require_row(
                tx.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (prop_id,)), "proposal"
            )
        self._company.emit_event("proposal.resolved", {"proposal_id": prop_id, "action": action})
        return res

    async def _resolve_external_action_proposal(
        self,
        *,
        comp_status: str,
        company_id: str,
        prop: Mapping[str, object],
        ext_row: Mapping[str, object],
        action: ProposalAction,
        expected_sha: str,
        note: str,
        reconcile_outcome: ReconcileOutcome | None,
        now: str,
    ) -> dict[str, object]:
        ext_id, ext_status = str(ext_row["external_action_id"]), str(ext_row["status"])
        if ext_status == "unknown":
            if action != "reconcile":
                raise ValidationError("invalid_action", "Unknown actions require 'reconcile'.")
            return self._resolve_unknown_reconcile(
                company_id=company_id,
                prop=prop,
                ext_id=ext_id,
                expected_sha=expected_sha,
                note=note,
                reconcile_outcome=reconcile_outcome,
                now=now,
            )
        if ext_status != "held":
            raise ConflictError("action_not_resolvable", f"External action status={ext_status!r}.")
        if action == "reconcile":
            raise ValidationError("invalid_action", "Held external actions cannot be reconciled.")
        if action == "approve":
            if comp_status != "active":
                raise PausedError("company_paused", "Cannot approve external_action while paused.")
            return await self._approve_held_external_action(
                prop=prop, ext_id=ext_id, expected_sha=expected_sha, note=note
            )
        return self._cancel_held_external_action(
            prop=prop, ext_id=ext_id, action=action, expected_sha=expected_sha, note=note, now=now
        )

    async def resolve_proposal(
        self,
        *,
        proposal_id: str,
        action: ProposalAction,
        expected_payload_sha256: str,
        resolution_note: str = "",
        reconcile_outcome: ReconcileOutcome | None = None,
    ) -> dict[str, object]:
        """Resolve one pending `Proposal` following the exact `(action_kind x action)` matrix."""
        if action not in _VALID_PROPOSAL_ACTIONS:
            raise ValidationError("invalid_action", f"Unsupported proposal action: {action!r}")
        clean_note = self._company.scrubber.scrub_text(resolution_note.strip())
        now = now_utc_str(self._company.clock)
        with self._company.db.read_tx() as tx:
            comp = self._company.require_company_row(tx)
            company_id, comp_status = str(comp["company_id"]), str(comp["status"])
            prop = tx.fetchone("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,))
            if prop is None:
                raise NotFoundError("proposal_not_found", f"Proposal not found: {proposal_id}")
            if str(prop["status"]) != "pending":
                raise ConflictError("proposal_not_pending", "Proposal is already resolved.")
            if str(prop["payload_sha256"]) != expected_payload_sha256:
                raise ConflictError("payload_sha256_mismatch", "Pinned payload_sha256 mismatch.")
            ext_row = (
                tx.fetchone(
                    "SELECT * FROM external_actions WHERE external_action_id = ?",
                    (str(prop["external_action_id"]),),
                )
                if prop["external_action_id"]
                else None
            )
        kind = str(prop["action_kind"])
        if kind == "decision" or (kind == "gated_merge" and action != "approve"):
            return self._resolve_simple_proposal(
                prop=prop,
                action=action,
                expected_sha=expected_payload_sha256,
                note=clean_note,
                now=now,
            )
        if kind == "gated_merge":
            return await self._approve_gated_merge(
                comp_status=comp_status,
                prop=prop,
                expected_sha=expected_payload_sha256,
                note=clean_note,
                now=now,
            )
        if kind != "external_action" or ext_row is None:
            raise InvariantError("invalid_proposal_state", f"Malformed proposal {proposal_id}.")
        return await self._resolve_external_action_proposal(
            comp_status=comp_status,
            company_id=company_id,
            prop=prop,
            ext_row=ext_row,
            action=action,
            expected_sha=expected_payload_sha256,
            note=clean_note,
            reconcile_outcome=reconcile_outcome,
            now=now,
        )

    def _reconcile_stale_fulfillments_tx(self, tx: SqlTx, now: str) -> None:
        # Close pending fulfillments whose external_action is no longer executing.
        tx.execute(
            "UPDATE proposals SET fulfillment_status = CASE "
            "WHEN (SELECT status FROM external_actions e "
            "      WHERE e.external_action_id = proposals.external_action_id) = 'succeeded' "
            "THEN 'completed' ELSE 'failed' END "
            "WHERE action_kind = 'external_action' AND fulfillment_status = 'pending' "
            "AND external_action_id IN ("
            "  SELECT external_action_id FROM external_actions WHERE status != 'executing'"
            ")"
        )
        # Recover orphaned pre-Phase-A gated_merge proposals whose task never reached Phase A/done.
        while True:
            rows, trunc = tx.fetch_bounded(
                "SELECT p.proposal_id, p.task_id FROM proposals p "
                "JOIN tasks t ON t.task_id = p.task_id "
                "WHERE p.action_kind = 'gated_merge' AND p.status = 'approved' "
                "AND p.fulfillment_status = 'pending' "
                "AND t.status != 'done' AND t.pending_merge_id IS NULL "
                "ORDER BY p.proposal_id ASC",
                limit=500,
            )
            for row in rows:
                pid, tid = str(row["proposal_id"]), str(row["task_id"])
                tx.execute(
                    "UPDATE proposals SET fulfillment_status = 'failed' WHERE proposal_id = ?",
                    (pid,),
                )
                self._company.append_task_update(
                    tx,
                    task_id=tid,
                    source="system",
                    text=f"Recovered orphaned approved gated_merge {pid} on startup; resubmit.",
                )
                unblock_task_if_no_open_proposals_tx(tx, task_id=tid, now=now)
            if not trunc:
                break

    def reconcile_executing_actions_on_startup(self) -> int:
        """Crash recovery (`start == recover`): settle orphaned `executing` actions to `unknown`."""
        now = now_utc_str(self._company.clock)
        count = 0
        sum_json = json.dumps({"error_code": "server_restarted_while_executing"}, sort_keys=True)
        with self._company.db.write_tx() as tx:
            while True:
                executing, trunc = tx.fetch_bounded(
                    "SELECT * FROM external_actions WHERE status = 'executing' "
                    "ORDER BY external_action_id ASC",
                    limit=500,
                )
                for row in executing:
                    ext_id = str(row["external_action_id"])
                    tx.execute(
                        "UPDATE external_actions SET status = 'unknown', "
                        "response_summary_json = ?, updated_at = ? "
                        "WHERE external_action_id = ? AND status = 'executing'",
                        (sum_json, now, ext_id),
                    )
                    reconcile_pid = upsert_unknown_reconciliation_proposal_tx(
                        self._company,
                        tx,
                        action_row=row,
                        reason="Server restarted while external action was executing.",
                        now=now,
                    )
                    self._company.record_audit(
                        tx,
                        actor_type="system",
                        actor_id="startup_recovery",
                        event_type="external_action.unknown",
                        resource_type="external_action",
                        resource_id=ext_id,
                        detail={"reconcile_proposal_id": reconcile_pid},
                    )
                    count += 1
                if not trunc:
                    break
            self._reconcile_stale_fulfillments_tx(tx, now)
            offset = 0
            while True:
                unknowns, trunc = tx.fetch_bounded(
                    "SELECT * FROM external_actions WHERE status = 'unknown' "
                    "ORDER BY external_action_id ASC LIMIT -1 OFFSET ?",
                    (offset,),
                    limit=500,
                )
                for row in unknowns:
                    upsert_unknown_reconciliation_proposal_tx(
                        self._company,
                        tx,
                        action_row=row,
                        reason="Unreconciled unknown external action recovered at startup.",
                        now=now,
                    )
                if not trunc:
                    break
                offset += len(unknowns)
        return count
