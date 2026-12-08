"""Cohesive Board operational recovery, work approval & atomic mutation ops (REQ-REF-15)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.collab import (
    PublishCoordinator,
    PublishFlowInput,
    UpdateWorkInput,
    WorkBoardService,
)
from sourdough.company.connectors import ConnectorService
from sourdough.company.executive import resolve_active_executive_targets, resolve_executive_id
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.admin import (
    ConnectorPatchDto,
    InboxActionDto,
    InboxItemDto,
    InboxListDto,
    OutboxResolveDto,
    WorkApprovalDto,
)
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import InboxState
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    normalize_agent_id,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.foundation.telemetry import get_logger
from sourdough.foundation.work_branches import resolve_work_branch

_log = get_logger("sourdough.admin.recovery")


@dataclass(frozen=True, slots=True)
class BoardRecoveryDeps:
    state: StateStore
    repo: RepoStore
    config_mgr: ConfigManager
    work_board: WorkBoardService
    connectors: ConnectorService
    publish_coordinator: PublishCoordinator | None = None
    transport: EventTransport | None = None
    audit: AuditService | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


class BoardRecoveryOps:
    """Board work approval, inbox recovery, outbox resolution & connector patching."""

    def __init__(self, deps: BoardRecoveryDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._ids: IdGenerator = deps.ids or UuidIdGenerator()
        self._publisher: PublishCoordinator = deps.publish_coordinator or PublishCoordinator(
            state=deps.state,
            config_provider=deps.config_mgr.current_config,
            repo=deps.repo,
            work_board=deps.work_board,
            transport=deps.transport,
            clock=self._clock,
        )

    async def _emit(
        self,
        *,
        topic: str,
        actor_id: str,
        resource_ref: str,
        payload: Mapping[str, Any],
        target_ids: tuple[str, ...] = (),
    ) -> None:
        if self._deps.transport is None:
            return
        ev_id = self._ids.new_id("ev")
        try:
            await self._deps.transport.publish(
                EventEnvelope(
                    event_id=ev_id,
                    topic=topic,
                    source="admin",
                    actor_id=actor_id,
                    resource_ref=resource_ref,
                    target_ids=target_ids,
                    dedupe_key=f"{topic}:{ev_id}",
                    occurred_at_ns=self._clock.now_ns(),
                    payload=dict(payload),
                )
            )
        except Exception as exc:
            _log.warning("board_recovery_event_publish_failed", topic=topic, error=str(exc))

    async def approve_work(
        self,
        work_id: str,
        *,
        expected_version: int,
        title: str = "",
        actor_id: str = "board:owner",
    ) -> WorkApprovalDto:
        details = self._deps.work_board.get_details(work_id)
        item = details.item
        if item.version != expected_version:
            raise VersionConflictError(
                f"Work '{work_id}' version mismatch: "
                f"expected {expected_version}, got {item.version}."
            )
        try:
            existing_names = [b.name for b in self._deps.repo.list_branches(prefix="work/")]
        except Exception as exc:
            _log.warning("approve_work_list_branches_failed", work_id=work_id, error=str(exc))
            existing_names = []
        branch = resolve_work_branch(item.links_json, item.assignee_id, existing_names)
        merged_sha: str | None = None
        changed_files: tuple[str, ...] = ()
        if branch is not None:
            try:
                pub = await self._publisher.publish(
                    PublishFlowInput(
                        mode="merge",
                        branch=branch,
                        actor_id=actor_id,
                        title=title or f"approve: {item.title}",
                        work_id=work_id,
                        complete_work=True,
                        expected_work_version=expected_version,
                    )
                )
            except PreconditionFailedError as exc:
                owner = item.assignee_id or resolve_executive_id(
                    self._deps.config_mgr.current_config()
                )
                raise PreconditionFailedError(
                    f"Merge conflict merging '{branch}' for work '{work_id}'.",
                    hint=f"Send back to {owner} to rebase '{branch}' onto main.",
                ) from exc
            merged_sha = pub.commit_sha
            changed_files = pub.changed_files
            unblocked = pub.unblocked_work_ids
            saved_status = pub.work_status or "done"
            saved_version = pub.work_version or (expected_version + 1)
        else:
            saved, unblocked = await self._deps.work_board.update_item(
                UpdateWorkInput(
                    work_id=work_id,
                    expected_version=expected_version,
                    actor_id=actor_id,
                    status="done",
                )
            )
            saved_status = saved.status
            saved_version = saved.version
        if self._deps.audit is not None:
            self._deps.audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action="work.approve",
                    resource=f"work:{work_id}",
                    outcome="allowed",
                    reason_code="board_approved",
                    metadata={
                        "branch": branch,
                        "commit_sha": merged_sha,
                        "unblocked": list(unblocked),
                    },
                )
            )
        return WorkApprovalDto(
            work_id=work_id,
            status=saved_status,
            version=saved_version,
            merged_branch=branch,
            commit_sha=merged_sha,
            changed_files=changed_files,
            unblocked_work_ids=unblocked,
        )

    async def list_inbox(
        self, *, agent_id: str | None = None, state: str | None = None, limit: int = 100
    ) -> InboxListDto:
        st_val: InboxState | None = None
        if state is not None and state.strip():
            raw = state.strip()
            if raw == "in_flight":
                raw = "running"
            if raw not in {"queued", "running", "batched", "done", "cancelled", "dead_letter"}:
                raise ValidationFailedError(f"Invalid inbox state '{raw}'.")
            st_val = raw  # type: ignore[assignment]
        clean_aid = normalize_agent_id(agent_id) if agent_id else None
        with self._deps.state.begin_read() as ro:
            rows = ro.scheduler.list_inbox_items(
                agent_id=clean_aid, state=st_val, limit=max(1, min(limit, 500))
            )
        return InboxListDto(
            items=tuple(
                InboxItemDto(
                    item_id=r.item_id,
                    agent_id=r.agent_id,
                    event_id=r.event_id,
                    topic=r.topic,
                    priority=r.priority,
                    state=r.state,
                    attempt_count=r.attempt_count,
                    next_attempt_at_ns=r.next_attempt_at_ns,
                    shift_id=r.shift_id,
                    last_error=r.last_error,
                    created_at_ns=r.created_at_ns,
                    updated_at_ns=r.updated_at_ns,
                )
                for r in rows
            )
        )

    async def retry_inbox(self, item_id: str, *, actor_id: str = "board:owner") -> InboxActionDto:
        now_ns = self._clock.now_ns()
        with self._deps.state.begin_write() as uow:
            updated = uow.scheduler.retry_inbox_item(item_id, now_ns=now_ns)
            if updated is None:
                raise NotFoundError(f"Inbox item '{item_id}' not found.")
            if self._deps.audit is not None:
                self._deps.audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="inbox.retry",
                        resource=f"inbox:{item_id}",
                        outcome="allowed",
                        reason_code="board_retry",
                        metadata={"agent_id": updated.agent_id, "topic": updated.topic},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        return InboxActionDto(
            item_id=updated.item_id, agent_id=updated.agent_id, state=updated.state
        )

    async def cancel_inbox(self, item_id: str, *, actor_id: str = "board:owner") -> InboxActionDto:
        now_ns = self._clock.now_ns()
        with self._deps.state.begin_write() as uow:
            updated = uow.scheduler.cancel_inbox_item(item_id, now_ns=now_ns)
            if updated is None:
                raise NotFoundError(f"Inbox item '{item_id}' not found.")
            if self._deps.audit is not None:
                self._deps.audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="inbox.cancel",
                        resource=f"inbox:{item_id}",
                        outcome="allowed",
                        reason_code="board_cancel",
                        metadata={"agent_id": updated.agent_id, "topic": updated.topic},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        return InboxActionDto(
            item_id=updated.item_id, agent_id=updated.agent_id, state=updated.state
        )

    async def resolve_outbox(
        self,
        outbox_id: str,
        *,
        outcome: str,
        reason: str = "",
        actor_id: str = "board:owner",
    ) -> OutboxResolveDto:
        if outcome not in {"succeeded", "failed"}:
            raise ValidationFailedError(
                "Outbox resolution outcome must be 'succeeded' or 'failed'."
            )
        out_lit: Literal["succeeded", "failed"] = outcome  # type: ignore[assignment]
        now_ns = self._clock.now_ns()
        with self._deps.state.begin_write() as uow:
            row = uow.connectors.get_outbox(outbox_id)
            if row is None:
                raise NotFoundError(f"Outbox record '{outbox_id}' not found.")
            if row.state != "outcome_unknown":
                raise PreconditionFailedError(
                    f"Outbox '{outbox_id}' is in state '{row.state}', not 'outcome_unknown'."
                )
            uow.connectors.update_outbox_state(
                outbox_id,
                state=out_lit,
                updated_at_ns=now_ns,
                receipt_redacted_json=json.dumps(
                    {"resolved_by": actor_id, "outcome": outcome, "reason": reason.strip()}
                ),
                error_code=None if outcome == "succeeded" else "board_resolved_failed",
            )
            if self._deps.audit is not None:
                self._deps.audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="outbox.resolve",
                        resource=f"outbox:{outbox_id}",
                        outcome="allowed",
                        reason_code=f"board_resolved_{outcome}",
                        metadata={"connector_id": row.connector_id, "reason": reason.strip()},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
        await self._emit(
            topic="connector.reconciled",
            actor_id=actor_id,
            resource_ref=f"outbox:{outbox_id}",
            payload={
                "outbox_id": outbox_id,
                "connector_id": row.connector_id,
                "outcome": outcome,
                "manual_resolution": True,
            },
        )
        return OutboxResolveDto(outbox_id=outbox_id, state=outcome, resolved_by=actor_id)

    async def patch_connector(
        self, name: str, payload: Mapping[str, Any], *, actor_id: str = "board:owner"
    ) -> ConnectorPatchDto:
        prev = self._deps.connectors.get_connector(name)
        rec = self._deps.connectors.patch_connector(name, payload, actor_id=actor_id)
        cfg = self._deps.config_mgr.current_config()
        targets = resolve_active_executive_targets(self._deps.state, cfg)
        ev_payload = {
            "name": rec.name,
            "adapter_type": rec.adapter_type,
            "environment": rec.environment,
            "status": rec.status,
            "patched_fields": sorted(str(k) for k in payload),
        }
        await self._emit(
            topic="connector.updated",
            actor_id=actor_id,
            resource_ref=f"connector:{rec.name}",
            target_ids=targets,
            payload=ev_payload,
        )
        if prev.status != "active" and rec.status == "active":
            await self._emit(
                topic="connector.ready",
                actor_id=actor_id,
                resource_ref=f"connector:{rec.name}",
                target_ids=targets,
                payload=ev_payload,
            )
        return ConnectorPatchDto(
            connector_id=rec.connector_id,
            name=rec.name,
            adapter_type=rec.adapter_type,
            environment=rec.environment,
            auth_kind=rec.auth_kind,
            inbound_mode=rec.inbound_mode,
            status=rec.status,
        )
