"""Dual-control ApprovalService: non-blocking connector split, single-use consume & config stage."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, Literal

from pydantic import ValidationError

from sourdough.company.governance.approval_models import (
    DEFAULT_APPROVAL_TTL_NS,
    LOCAL_CORE_APPROVAL_ACTIONS,
    ApprovalDecisionResult,
    ApprovalRequestInput,
    ApprovalServiceHooks,
    LocalActionExecutor,
    agent_target_from_principal,
    build_local_payload_json,
    check_approver_authority,
    compute_args_hash,
    is_local_core_approval_action,
    serialize_approval_record,
)
from sourdough.company.governance.audit import AuditEventInput
from sourdough.company.governance.managed_controls import build_config_patch_diff
from sourdough.company.governance.policy_service import PolicyService
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.config_patch import apply_rfc7396_patch, compute_config_hash
from sourdough.foundation.contracts.events import EventEnvelope
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import ApprovalRequestRecord, ApprovalStatus
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    SourdoughError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.foundation.scrubbing import (
    contains_raw_secret,
    contains_redacted_sentinel,
    scrub_text,
    scrub_value,
)
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.approvals")


class ApprovalService:
    """Manages approval_requests lifecycle, StageConfigChanges & atomic single-use consumption."""

    def __init__(
        self,
        *,
        state: StateStore,
        policies: PolicyService,
        hooks: ApprovalServiceHooks | None = None,
    ) -> None:
        h = hooks or ApprovalServiceHooks()
        self._state = state
        self._policies = policies
        self._config_mgr = h.config_mgr
        self._transport = h.transport
        self._audit = h.audit
        self._local_executor = h.local_executor
        self._autonomous_effect_policy_gate = h.autonomous_effect_policy_gate
        self._clock: Clock = h.clock or SystemClock()
        self._ids: IdGenerator = h.ids or UuidIdGenerator()

    async def _publish_event(
        self,
        *,
        topic: str,
        actor_id: str,
        rec: ApprovalRequestRecord,
        now_ns: int,
        target_ids: tuple[str, ...] = (),
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        if self._transport is None:
            return
        ev_id = self._ids.new_id("ev")
        payload: dict[str, Any] = {
            "approval_id": rec.approval_id,
            "requester_id": rec.requester_id,
            "action": rec.action,
            "resource": rec.resource,
            "status": rec.status,
            "required_approver": rec.required_approver,
            "work_id": rec.work_id,
            "decided_by": rec.decided_by,
        }
        if extra:
            payload.update(extra)
        try:
            await self._transport.publish(
                EventEnvelope(
                    event_id=ev_id,
                    topic=topic,
                    source="core.governance",
                    actor_id=actor_id,
                    resource_ref=f"approval:{rec.approval_id}",
                    target_ids=target_ids,
                    dedupe_key=f"{topic}:{rec.approval_id}:{rec.status}",
                    occurred_at_ns=now_ns,
                    payload=payload,
                )
            )
        except Exception as exc:
            _log.warning(
                "approval_event_publish_failed",
                topic=topic,
                approval_id=rec.approval_id,
                error=str(exc),
            )

    async def request_approval(
        self, inp: ApprovalRequestInput
    ) -> tuple[ApprovalRequestRecord, bool]:
        """Create or return an existing unexpired pending approval_requests row."""
        now_ns = self._clock.now_ns()
        args_hash = compute_args_hash(inp.action, inp.resource, inp.args)
        redacted_json = json.dumps(scrub_value(dict(inp.args)), sort_keys=True, ensure_ascii=False)
        payload_json = build_local_payload_json(inp.action, inp.args)
        preview_json = json.dumps(
            scrub_value(dict(inp.preview)) if inp.preview is not None else {},
            sort_keys=True,
            ensure_ascii=False,
        )
        expires_at = (now_ns + inp.ttl_ns) if (inp.ttl_ns is not None and inp.ttl_ns > 0) else None
        work_id = inp.work_id
        if not work_id:
            raw_wid = inp.args.get("work_id")
            if isinstance(raw_wid, str) and raw_wid.strip():
                work_id = raw_wid.strip()

        with self._state.begin_write() as uow:
            uow.approvals.expire_pending(now_ns=now_ns)
            existing = uow.approvals.find_matching_pending(
                requester_id=inp.requester_id,
                action=inp.action,
                resource=inp.resource,
                args_hash=args_hash,
                now_ns=now_ns,
            )
            if existing is not None:
                return existing, True
            eff_work_id = (
                work_id if (work_id and uow.collab.get_work_item(work_id) is not None) else None
            )
            rec = ApprovalRequestRecord(
                approval_id=self._ids.new_id("apr"),
                requester_id=inp.requester_id,
                action=inp.action,
                resource=inp.resource,
                args_redacted_json=redacted_json,
                payload_json=payload_json,
                args_hash=args_hash,
                preview_json=preview_json,
                work_id=eff_work_id,
                required_approver=inp.required_approver.strip() or "board",
                status="pending",
                expires_at_ns=expires_at,
                created_at_ns=now_ns,
            )
            uow.approvals.create(rec)
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=inp.requester_id,
                        action=inp.action,
                        resource=inp.resource,
                        outcome="allowed",
                        reason_code="approval_requested",
                        metadata={
                            "approval_id": rec.approval_id,
                            "args_hash": args_hash,
                            "required_approver": rec.required_approver,
                        },
                    ),
                    now_ns=now_ns,
                )
            uow.commit()

        await self._publish_event(
            topic="approval.requested",
            actor_id=inp.requester_id,
            rec=rec,
            now_ns=now_ns,
        )
        return rec, False

    def preview_config_patch(
        self,
        *,
        patch: Mapping[str, Any],
        base_hash: str | None = None,
        replace_paths: Sequence[str] = (),
        reason: str = "",
    ) -> tuple[str, dict[str, Any]]:
        """Validate & dry-run a RuntimeConfig patch without persisting; return (base_hash, diff)."""
        if self._config_mgr is None:
            raise PreconditionFailedError("ConfigManager is not wired into ApprovalService.")
        if not isinstance(patch, Mapping) or not patch:
            raise ValidationFailedError(
                "StageConfigChanges requires a non-empty JSON object patch."
            )
        if contains_redacted_sentinel(patch):
            raise ValidationFailedError(
                "Staged config patch contains the reserved redaction sentinel.",
                hint="Omit unchanged secret fields instead of sending '__SOURDOUGH_REDACTED__'.",
            )
        if contains_raw_secret(json.dumps(dict(patch), sort_keys=True, ensure_ascii=False)):
            raise ValidationFailedError(
                "Staged config patch contains raw secret material; use opaque SecretRefs only."
            )
        snap = self._config_mgr.get()
        eff_base_hash = (
            base_hash.strip()
            if isinstance(base_hash, str) and base_hash.strip()
            else snap.base_hash
        )
        if eff_base_hash != snap.base_hash:
            raise VersionConflictError(
                "Configuration changed concurrently (stale base_hash).",
                hint="Refresh current config base_hash before staging changes.",
            )
        raw_authored = (
            json.loads(self._config_mgr.config_path.read_text(encoding="utf-8"))
            if self._config_mgr.config_path.exists()
            else RuntimeConfig().model_dump(mode="json")
        )
        raw_authored = RuntimeConfig.model_validate(raw_authored).model_dump(mode="json")
        if compute_config_hash(raw_authored) != eff_base_hash:
            raise VersionConflictError("Configuration changed concurrently (stale base_hash).")
        merged = apply_rfc7396_patch(raw_authored, patch, replace_paths=replace_paths)
        try:
            validated = RuntimeConfig.model_validate(merged).model_dump(mode="json")
        except ValidationError as exc:
            raise ValidationFailedError(
                f"Staged RuntimeConfig validation failed: {exc}",
                hint="Fix schema validation errors before staging config changes.",
            ) from None
        preview = build_config_patch_diff(raw_authored, validated, reason=reason)
        preview["base_hash"] = eff_base_hash
        preview["replace_paths"] = list(replace_paths)
        return eff_base_hash, preview

    async def stage_config_patch(
        self,
        *,
        actor_id: str,
        patch: Mapping[str, Any],
        base_hash: str | None = None,
        replace_paths: Sequence[str] = (),
        reason: str = "",
        work_id: str | None = None,
    ) -> tuple[ApprovalRequestRecord, dict[str, Any]]:
        """Stage a validated, CAS-bound RuntimeConfig patch with structured diff preview."""
        eff_base_hash, preview = self.preview_config_patch(
            patch=patch, base_hash=base_hash, replace_paths=replace_paths, reason=reason
        )
        stage_payload = {
            "patch": dict(patch),
            "base_hash": eff_base_hash,
            "replace_paths": list(replace_paths),
        }
        now_ns = self._clock.now_ns()
        args_hash = compute_args_hash("config.stage_patch", "config:runtime", stage_payload)
        redacted_json = json.dumps(scrub_value(stage_payload), sort_keys=True, ensure_ascii=False)
        payload_json = json.dumps(stage_payload, sort_keys=True, ensure_ascii=False)
        preview_json = json.dumps(preview, sort_keys=True, ensure_ascii=False)

        with self._state.begin_write() as uow:
            eff_work_id = (
                work_id if (work_id and uow.collab.get_work_item(work_id) is not None) else None
            )
            rec = ApprovalRequestRecord(
                approval_id=self._ids.new_id("apr"),
                requester_id=actor_id,
                action="config.stage_patch",
                resource="config:runtime",
                args_redacted_json=redacted_json,
                payload_json=payload_json,
                args_hash=args_hash,
                preview_json=preview_json,
                work_id=eff_work_id,
                required_approver="board",
                status="pending",
                expires_at_ns=now_ns + DEFAULT_APPROVAL_TTL_NS,
                created_at_ns=now_ns,
            )
            uow.approvals.create(rec)
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="config.stage_patch",
                        resource="config:runtime",
                        outcome="allowed",
                        reason_code="config_patch_staged",
                        metadata={
                            "approval_id": rec.approval_id,
                            "base_hash": eff_base_hash,
                            "changed_count": preview["changed_count"],
                        },
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        await self._publish_event(
            topic="approval.requested",
            actor_id=actor_id,
            rec=rec,
            now_ns=now_ns,
            extra={"changed_count": preview["changed_count"]},
        )
        return rec, preview

    def consume_approved(
        self,
        *,
        approval_id: str | None,
        requester_id: str,
        action: str,
        resource: str,
        args_hash: str,
    ) -> ApprovalRequestRecord | None:
        """Atomically stamp consumed_at_ns on a matching unexpired approved row (single-use)."""
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            target_id = approval_id
            if target_id is None:
                found = uow.approvals.find_matching_approved(
                    requester_id=requester_id,
                    action=action,
                    resource=resource,
                    args_hash=args_hash,
                    now_ns=now_ns,
                )
                if found is None:
                    return None
                target_id = found.approval_id
            consumed = uow.approvals.consume(
                target_id,
                requester_id=requester_id,
                action=action,
                resource=resource,
                args_hash=args_hash,
                now_ns=now_ns,
            )
            if consumed is None:
                return None
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=requester_id,
                        action=action,
                        resource=resource,
                        outcome="allowed",
                        reason_code="approval_consumed",
                        metadata={"approval_id": consumed.approval_id, "args_hash": args_hash},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
            return consumed

    def list_approvals(
        self,
        *,
        actor_id: str,
        status: ApprovalStatus | None = None,
        requester_id: str | None = None,
        work_id: str | None = None,
        limit: int = 50,
    ) -> Sequence[ApprovalRequestRecord]:
        """List approvals: employees see strictly their own; Board sees all."""
        eff_requester = requester_id if self._policies.is_board_actor(actor_id) else actor_id
        now_ns = self._clock.now_ns()
        with self._state.begin_read() as ro:
            raw_rows = ro.approvals.list(
                status=status,
                requester_id=eff_requester,
                work_id=work_id,
                limit=limit,
                now_ns=now_ns,
            )
        projected: list[ApprovalRequestRecord] = []
        for rec in raw_rows:
            eff = (
                replace(rec, status="expired")
                if rec.status in {"pending", "approved"}
                and rec.expires_at_ns is not None
                and now_ns >= rec.expires_at_ns
                else rec
            )
            if status is not None and eff.status != status:
                continue
            projected.append(eff)
        return projected

    async def _execute_local_payload(
        self, req: ApprovalRequestRecord, *, approver_id: str
    ) -> Mapping[str, Any]:
        assert req.payload_json is not None
        parsed: dict[str, Any] = json.loads(req.payload_json)
        if req.action == "config.stage_patch":
            if self._config_mgr is None:
                raise PreconditionFailedError("ConfigManager is not configured.")
            payload_obj = parsed.get("args") if "patch" not in parsed else parsed
            if not isinstance(payload_obj, Mapping) or not isinstance(
                payload_obj.get("patch"), Mapping
            ):
                raise ValidationFailedError("Malformed staged config patch payload.")
            base_hash = payload_obj.get("base_hash")
            if not isinstance(base_hash, str) or not base_hash.strip():
                raise ValidationFailedError("Staged config patch payload missing CAS 'base_hash'.")
            patch_dict = dict(payload_obj["patch"])
            rep_paths = tuple(payload_obj.get("replace_paths") or ())
            if self._autonomous_effect_policy_gate is not None:
                cur_snap = self._config_mgr.get()
                if base_hash.strip() != cur_snap.base_hash:
                    raise VersionConflictError(
                        "Configuration changed concurrently (stale base_hash)."
                    )
                merged = apply_rfc7396_patch(
                    cur_snap.config.model_dump(mode="json"), patch_dict, replace_paths=rep_paths
                )
                prop_comp = merged.get("company")
                prop_eff = (
                    prop_comp.get("external_effect_policy")
                    if isinstance(prop_comp, Mapping)
                    else None
                )
                if isinstance(prop_eff, Mapping):
                    self._autonomous_effect_policy_gate(
                        previous_policy=cur_snap.config.company.external_effect_policy.model_dump(),
                        proposed_policy=prop_eff,
                        override_readiness_gate=False,
                        override_reason=None,
                        actor_id=approver_id,
                    )
            snap = self._config_mgr.patch(
                patch_dict,
                base_hash=base_hash.strip(),
                replace_paths=rep_paths,
            )
            return {
                "base_hash": snap.base_hash,
                "applied": True,
            }
        if self._local_executor is None:
            raise PreconditionFailedError(
                f"Local approval executor not configured for action '{req.action}'."
            )
        return await self._local_executor(
            req.action,
            dict(parsed.get("args") or {}),
            approver_id,
            req.requester_id,
        )

    def record_consumed_outcome(
        self,
        approval_id: str,
        *,
        succeeded: bool,
        error: str | None = None,
    ) -> ApprovalRequestRecord | None:
        """Stamp final executed/failed status after an external consumed approval executes."""
        now_ns = self._clock.now_ns()
        final_status: Literal["executed", "failed"] = "executed" if succeeded else "failed"
        with self._state.begin_write() as uow:
            cur = uow.approvals.get(approval_id)
            if cur is None:
                return None
            note = cur.decision_note
            if error:
                note = f"{note}; execution_failed: {error}".lstrip("; ")
            finished = uow.approvals.mark_execution_outcome(
                approval_id,
                status=final_status,
                executed_at_ns=now_ns,
                decision_note=note,
            )
            uow.commit()
            return finished

    def _load_preview_and_context(
        self, approval_id: str
    ) -> tuple[ApprovalRequestRecord, dict[str, Any]]:
        extra_ctx: dict[str, Any] = {}
        with self._state.begin_read() as ro:
            preview_req = ro.approvals.get(approval_id)
            if (
                preview_req is not None
                and preview_req.action.startswith("connector.")
                and preview_req.resource.startswith("connector:")
            ):
                conn_name = preview_req.resource.removeprefix("connector:")
                conn_rec = ro.connectors.get_connector(conn_name)
                if conn_rec is not None:
                    extra_ctx["ledger_authority"] = conn_rec.ledger_authority
                    if preview_req.action == "connector.view":
                        extra_ctx["effect_class"] = "read"
                    else:
                        act_name = preview_req.action.removeprefix(f"connector.{conn_name}.")
                        eff_class = "external_commit"
                        try:
                            pol_obj = json.loads(conn_rec.call_policy_json or "{}")
                        except json.JSONDecodeError:
                            pol_obj = {}
                        act_pols = (
                            pol_obj.get("action_policies") if isinstance(pol_obj, dict) else None
                        )
                        ov = act_pols.get(act_name) if isinstance(act_pols, dict) else None
                        if isinstance(ov, dict):
                            if isinstance(ov.get("effect_class"), str):
                                eff_class = ov["effect_class"]
                            elif (
                                ov.get("read_only") is True
                                and ov.get("outbox_required") is not True
                            ):
                                eff_class = "read"
                        extra_ctx["effect_class"] = eff_class
        if preview_req is None:
            raise NotFoundError(f"Approval request '{approval_id}' not found.")
        return preview_req, extra_ctx

    def _commit_decision_transition(
        self,
        approval_id: str,
        *,
        decision: Literal["approve", "reject"],
        actor_id: str,
        note: str,
        now_ns: int,
    ) -> ApprovalRequestRecord:
        with self._state.begin_write() as uow:
            req = uow.approvals.get(approval_id)
            if req is None:
                raise NotFoundError(f"Approval request '{approval_id}' not found.")
            if req.status != "pending":
                raise PreconditionFailedError(
                    f"Approval request '{approval_id}' is already in status '{req.status}'."
                )
            if req.expires_at_ns is not None and now_ns >= req.expires_at_ns:
                uow.approvals.decide(
                    approval_id,
                    status="expired",
                    decided_by="system",
                    decision_note="Approval expired prior to decision.",
                )
                uow.commit()
                raise PreconditionFailedError(f"Approval request '{approval_id}' has expired.")
            target_status: ApprovalStatus = "rejected" if decision == "reject" else "approved"
            local_consumed_ns = (
                now_ns if decision == "approve" and req.payload_json is not None else None
            )
            decided = uow.approvals.decide(
                approval_id,
                status=target_status,
                decided_by=actor_id,
                decision_note=note.strip(),
                consumed_at_ns=local_consumed_ns,
            )
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="approval.decide",
                        resource=f"approval:{approval_id}",
                        outcome="allowed",
                        reason_code=f"approval_{target_status}",
                        metadata={
                            "requester_id": req.requester_id,
                            "target_action": req.action,
                            "target_resource": req.resource,
                            "decision": decision,
                        },
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
            return decided

    async def decide_approval(
        self,
        approval_id: str,
        *,
        decision: Literal["approve", "reject"],
        actor_id: str,
        note: str = "",
    ) -> ApprovalDecisionResult:
        """Approve or reject a pending request with SoD, authority check & local/external split."""
        if decision not in {"approve", "reject"}:
            raise ValidationFailedError("Decision must be 'approve' or 'reject'.")
        preview_req, extra_ctx = self._load_preview_and_context(approval_id)
        check_approver_authority(
            self._policies, preview_req, actor_id=actor_id, extra_context=extra_ctx
        )
        now_ns = self._clock.now_ns()
        decided = self._commit_decision_transition(
            approval_id, decision=decision, actor_id=actor_id, note=note, now_ns=now_ns
        )

        wake_targets = agent_target_from_principal(decided.requester_id)
        if decision == "reject" or decided.payload_json is None:
            await self._publish_event(
                topic="approval.decided",
                actor_id=actor_id,
                rec=decided,
                now_ns=now_ns,
                target_ids=wake_targets,
                extra={"decision": decision},
            )
            return ApprovalDecisionResult(record=decided)

        exec_result: Mapping[str, Any] | None = None
        exec_error: str | None = None
        final_status: Literal["executed", "failed"] = "executed"
        final_note = decided.decision_note
        try:
            exec_result = await self._execute_local_payload(decided, approver_id=actor_id)
        except SourdoughError as exc:
            final_status = "failed"
            exec_error = exc.message
            final_note = f"{final_note}; execution_failed: {exc.message}".lstrip("; ")
        except Exception as exc:
            final_status = "failed"
            exec_error = scrub_text(str(exc)) or type(exc).__name__
            final_note = f"{final_note}; execution_failed: {exec_error}".lstrip("; ")

        exec_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            finished = uow.approvals.mark_execution_outcome(
                approval_id,
                status=final_status,
                executed_at_ns=exec_ns,
                decision_note=final_note,
            )
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action=decided.action,
                        resource=decided.resource,
                        outcome="allowed" if final_status == "executed" else "error",
                        reason_code=f"approval_{final_status}",
                        metadata={
                            "approval_id": approval_id,
                            "error": exec_error,
                        },
                    ),
                    now_ns=exec_ns,
                )
            uow.commit()

        await self._publish_event(
            topic="approval.decided",
            actor_id=actor_id,
            rec=finished,
            now_ns=exec_ns,
            target_ids=wake_targets,
            extra={"decision": decision, "execution_error": exec_error},
        )
        return ApprovalDecisionResult(
            record=finished,
            execution_result=exec_result,
            execution_error=exec_error,
        )


__all__ = [
    "DEFAULT_APPROVAL_TTL_NS",
    "LOCAL_CORE_APPROVAL_ACTIONS",
    "ApprovalDecisionResult",
    "ApprovalRequestInput",
    "ApprovalService",
    "ApprovalServiceHooks",
    "LocalActionExecutor",
    "compute_args_hash",
    "is_local_core_approval_action",
    "serialize_approval_record",
]
