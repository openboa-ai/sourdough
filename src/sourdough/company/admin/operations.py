"""Board :8080 audit, transcript, steer & production operations facades."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass

from sourdough.company.admin.oauth import ConnectorOAuthService
from sourdough.company.admin.overview import BoardOverviewReadModel, is_board_escalated_work
from sourdough.company.admin.production import AdminProductionDeps, CompanyAdminProductionOps
from sourdough.company.admin.recovery import (
    MAX_REPO_TEXT_BYTES,
    AdminRepoWriteInput,
    BoardRecoveryOps,
    RepoAdminContext,
)
from sourdough.company.admin.recovery import (
    diff_repo as _diff_repo,
)
from sourdough.company.admin.recovery import (
    list_repo_files as _list_repo_files,
)
from sourdough.company.admin.recovery import (
    list_repo_log as _list_repo_log,
)
from sourdough.company.admin.recovery import (
    read_repo_file as _read_repo_file,
)
from sourdough.company.admin.recovery import (
    rollback_agent_repo as _rollback_agent_repo,
)
from sourdough.company.admin.recovery import (
    write_repo_file as _write_repo_file,
)
from sourdough.company.governance import AuditEventInput, AuditService
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.admin import (
    AgentSteerDto,
    RepoDiffDto,
    RepoFileContentDto,
    RepoFilesDto,
    RepoFileWriteDto,
    RepoLogDto,
    RepoRollbackDto,
    ShiftListDto,
    ShiftTranscriptDto,
)
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.execution import SessionRecord, SessionStore
from sourdough.foundation.contracts.proxy import PauseGuard
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import InboxItemRecord, ShiftRecord, ShiftStatus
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
)
from sourdough.foundation.inbox_payload import InboxPayloadEnvelope, encode_inbox_payload
from sourdough.foundation.json_codec import JsonMapping, JsonObject, json_dict, parse_json_object
from sourdough.foundation.scrubbing import scrub_value


def _serialize_shift(shift: ShiftRecord, *, receipt: JsonMapping | None = None) -> JsonObject:
    return {
        "shift_id": shift.shift_id,
        "agent_id": shift.agent_id,
        "work_id": shift.work_id,
        "session_scope": shift.session_scope,
        "fencing_token": shift.fencing_token,
        "status": shift.status,
        "error_code": shift.error_code,
        "no_op": shift.no_op,
        "sandbox_id": shift.sandbox_id,
        "repo_before_sha": shift.repo_before_sha,
        "repo_after_sha": shift.repo_after_sha,
        "started_at_ns": shift.started_at_ns,
        "finished_at_ns": shift.finished_at_ns,
        "receipt": scrub_value(dict(receipt)) if isinstance(receipt, Mapping) else None,
    }


def _extract_receipt(session_rows: Sequence[SessionRecord]) -> JsonObject | None:
    for rec in reversed(session_rows):
        if rec.kind == "shift_end":
            raw = rec.data.get("receipt")
            if isinstance(raw, Mapping):
                return scrub_value(json_dict(raw))
    return None


@dataclass(frozen=True, slots=True)
class AdminAuditDeps:
    """Bounded dependencies wired into CompanyAdminAuditOps."""

    state: StateStore
    repo: RepoStore
    transport: EventTransport | None = None
    sessions: SessionStore | None = None
    audit: AuditService | None = None
    pause_guard: PauseGuard | None = None
    revoke_shift_token: Callable[[str], bool] | None = None
    interrupt_shift: Callable[[str, str], Awaitable[bool]] | None = None
    config_provider: Callable[[], RuntimeConfig] | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


class CompanyAdminAuditOps:
    """Implements AdminAuditHandler (:8080 /repos/*, /shifts*, /agents/{id}/steer)."""

    def __init__(self, deps: AdminAuditDeps) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._ids: IdGenerator = deps.ids or UuidIdGenerator()

    def _repo_ctx(self) -> RepoAdminContext:
        return RepoAdminContext(
            state=self._deps.state,
            repo=self._deps.repo,
            clock=self._clock,
            ids=self._ids,
            transport=self._deps.transport,
            audit=self._deps.audit,
            config_provider=self._deps.config_provider,
        )

    async def list_repo_files(self, *, ref: str = "main", prefix: str = "") -> RepoFilesDto:
        return _list_repo_files(self._repo_ctx(), ref=ref, prefix=prefix)

    async def read_repo_file(self, path: str, *, ref: str = "main") -> RepoFileContentDto:
        return _read_repo_file(self._repo_ctx(), path, ref=ref)

    async def write_repo_file(
        self,
        path: str,
        content: str,
        *,
        expected_blob_sha: str | None = None,
        message: str = "",
        actor_id: str = "board:owner",
    ) -> RepoFileWriteDto:
        return await _write_repo_file(
            self._repo_ctx(),
            AdminRepoWriteInput(
                path=path,
                content=content,
                expected_blob_sha=expected_blob_sha,
                message=message,
                actor_id=actor_id,
            ),
        )

    async def list_repo_log(
        self, *, ref: str = "main", path: str = "", limit: int = 20
    ) -> RepoLogDto:
        return _list_repo_log(self._repo_ctx(), ref=ref, path=path, limit=limit)

    async def diff_repo(self, base: str, head: str, *, path: str = "") -> RepoDiffDto:
        return _diff_repo(self._repo_ctx(), base, head, path=path)

    async def rollback_agent_repo(
        self,
        agent_id: str,
        *,
        target_sha: str,
        reason: str = "",
        actor_id: str = "board:owner",
    ) -> RepoRollbackDto:
        return _rollback_agent_repo(
            self._repo_ctx(), agent_id, target_sha=target_sha, reason=reason, actor_id=actor_id
        )

    async def list_shifts(
        self,
        *,
        agent_id: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 30,
    ) -> ShiftListDto:
        bounded = max(1, min(limit, 200))
        valid_status: ShiftStatus | None = None
        if status is not None and status.strip():
            raw_st = status.strip()
            if raw_st not in {
                "running",
                "succeeded",
                "failed",
                "timed_out",
                "paused",
                "interrupted",
                "cancelled",
            }:
                raise ValidationFailedError(f"Invalid shift status '{raw_st}'.")
            valid_status = raw_st  # type: ignore[assignment]
        offset = 0
        if cursor is not None and cursor.strip():
            try:
                offset = max(0, int(cursor.strip()))
            except ValueError as exc:
                raise ValidationFailedError("Invalid shifts cursor.") from exc
        clean_aid = normalize_agent_id(agent_id) if agent_id else None
        with self._deps.state.begin_read() as ro:
            rows = list(
                ro.scheduler.list_shifts(
                    agent_id=clean_aid,
                    status=valid_status,
                    limit=bounded + 1,
                    offset=offset,
                )
            )
        has_more = len(rows) > bounded
        page = rows[:bounded]
        next_cursor = str(offset + bounded) if has_more else None
        shifts_out = []
        for s in page:
            rec_rows = (
                self._deps.sessions.read_shift(s.agent_id, s.shift_id)
                if self._deps.sessions is not None
                else ()
            )
            shifts_out.append(_serialize_shift(s, receipt=_extract_receipt(rec_rows)))
        return ShiftListDto(shifts=tuple(shifts_out), next_cursor=next_cursor)

    async def get_shift_transcript(self, shift_id: str) -> ShiftTranscriptDto:
        with self._deps.state.begin_read() as ro:
            shift = ro.scheduler.get_shift(shift_id)
            if shift is None:
                raise NotFoundError(f"Shift '{shift_id}' not found.")
            audit_rows = ro.audit.list_entries(shift_id=shift_id, limit=200)
            usage_rows = ro.ledger.list_usage(shift_id=shift_id, limit=50)

        session_rows = (
            self._deps.sessions.read_shift(shift.agent_id, shift_id)
            if self._deps.sessions is not None
            else ()
        )
        receipt = _extract_receipt(session_rows)
        return ShiftTranscriptDto(
            shift=_serialize_shift(shift, receipt=receipt),
            receipt=receipt,
            session_entries=tuple(
                {
                    "shift_id": rec.shift_id,
                    "agent_id": rec.agent_id,
                    "occurred_at_ns": rec.occurred_at_ns,
                    "kind": rec.kind,
                    "data": scrub_value(dict(rec.data)),
                }
                for rec in session_rows
            ),
            audit_entries=tuple(
                {
                    "audit_id": a.audit_id,
                    "occurred_at_ns": a.occurred_at_ns,
                    "actor_id": a.actor_id,
                    "action": a.action,
                    "resource": a.resource,
                    "outcome": a.outcome,
                    "reason_code": a.reason_code,
                    "trace_id": a.trace_id,
                    "metadata": parse_json_object(a.metadata_redacted_json),
                }
                for a in audit_rows
            ),
            usage=tuple(
                {
                    "usage_id": u.usage_id,
                    "provider": u.provider,
                    "model": u.model,
                    "billing_mode": u.billing_mode,
                    "request_count": u.request_count,
                    "input_tokens": u.input_tokens,
                    "output_tokens": u.output_tokens,
                    "cached_tokens": u.cached_tokens,
                    "peak_context_tokens": u.peak_context_tokens,
                    "reasoning_tokens": u.reasoning_tokens,
                    "cost_minor": u.cost_minor,
                    "currency": u.currency,
                    "minor_exponent": u.minor_exponent,
                    "router_reason": u.router_reason,
                }
                for u in usage_rows
            ),
        )

    async def steer_agent(
        self,
        agent_id: str,
        *,
        mode: str,
        message: str,
        actor_id: str = "board:owner",
    ) -> AgentSteerDto:
        agent_id = normalize_agent_id(agent_id)
        if mode not in {"follow_up", "interrupt_redirect"}:
            raise ValidationFailedError("Steer mode must be 'follow_up' or 'interrupt_redirect'.")
        clean_msg = message.strip()
        if not clean_msg:
            raise ValidationFailedError("Steer message cannot be empty.")

        paused_state = (
            self._deps.pause_guard.is_paused(agent_id=agent_id)
            if self._deps.pause_guard is not None
            else None
        )
        now_ns = self._clock.now_ns()
        event_id = self._ids.new_id("ev")
        item_id = self._ids.new_id("inb")
        payload_dict = scrub_value(
            {
                "mode": mode,
                "message": clean_msg,
                "actor_id": actor_id,
                "source": "board",
            }
        )
        encoded_payload = encode_inbox_payload(
            InboxPayloadEnvelope(
                source="board",
                actor_id=actor_id,
                resource_ref=f"agent:{agent_id}",
                correlation_id=event_id,
                loop_depth=0,
                payload=payload_dict,
            )
        )

        with self._deps.state.begin_write() as uow:
            agent = uow.agents.get(agent_id)
            if agent is None:
                raise NotFoundError(f"Agent '{agent_id}' not found.")
            if agent.status != "active":
                raise PreconditionFailedError(f"Agent '{agent_id}' is not active.")
            uow.scheduler.enqueue_inbox_idempotent(
                InboxItemRecord(
                    item_id=item_id,
                    agent_id=agent_id,
                    event_id=event_id,
                    topic="board.steer",
                    event_payload_json=encoded_payload,
                    priority=0,
                    state="queued",
                    attempt_count=0,
                    next_attempt_at_ns=now_ns,
                    created_at_ns=now_ns,
                    updated_at_ns=now_ns,
                )
            )
            running = uow.scheduler.get_running_shift(agent_id)
            if self._deps.audit is not None:
                self._deps.audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="agent.steer",
                        resource=f"agent:{agent_id}",
                        outcome="allowed",
                        reason_code=mode,
                        metadata={
                            "inbox_item_id": item_id,
                            "running_shift_id": running.shift_id if running is not None else None,
                        },
                    ),
                    now_ns=now_ns,
                )
            uow.commit()

        interrupted_shift_id: str | None = None
        interrupted = False
        if mode == "interrupt_redirect" and running is not None:
            interrupted_shift_id = running.shift_id
            if self._deps.revoke_shift_token is not None:
                self._deps.revoke_shift_token(running.shift_id)
            if self._deps.interrupt_shift is not None:
                interrupted = await self._deps.interrupt_shift(agent_id, running.shift_id)

        if self._deps.transport is not None:
            await self._deps.transport.publish(
                EventEnvelope(
                    event_id=event_id,
                    topic="board.steer",
                    source="board",
                    actor_id=actor_id,
                    resource_ref=f"agent:{agent_id}",
                    target_ids=(),
                    dedupe_key=f"steer:{event_id}",
                    occurred_at_ns=now_ns,
                    payload={
                        **payload_dict,
                        "agent_id": agent_id,
                        "inbox_item_id": item_id,
                        "interrupted_shift_id": interrupted_shift_id,
                        "interrupted": interrupted,
                    },
                )
            )

        return AgentSteerDto(
            agent_id=agent_id,
            mode=mode,
            inbox_item_id=item_id,
            interrupted_shift_id=interrupted_shift_id,
            interrupted=interrupted,
            paused=paused_state is not None,
            pause_scope=paused_state.scope if paused_state is not None else None,
        )


__all__ = [
    "MAX_REPO_TEXT_BYTES",
    "AdminAuditDeps",
    "AdminProductionDeps",
    "BoardOverviewReadModel",
    "BoardRecoveryOps",
    "CompanyAdminAuditOps",
    "CompanyAdminProductionOps",
    "ConnectorOAuthService",
    "is_board_escalated_work",
]
