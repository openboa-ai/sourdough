"""Board operational recovery, work approval & repository inspection/rollback operations."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from sourdough.company.connectors import ConnectorService
from sourdough.company.governance import (
    AuditEventInput,
    AuditService,
    resolve_active_executive_targets,
    resolve_executive_id,
)
from sourdough.company.work import (
    PublishCoordinator,
    PublishFlowInput,
    UpdateWorkInput,
    WorkBoardService,
)
from sourdough.foundation.config import ConfigManager, RuntimeConfig
from sourdough.foundation.contracts.admin import (
    ConnectorPatchDto,
    InboxActionDto,
    InboxItemDto,
    InboxListDto,
    OutboxResolveDto,
    RepoCommitEntryDto,
    RepoDiffDto,
    RepoFileContentDto,
    RepoFileEntryDto,
    RepoFilesDto,
    RepoFileWriteDto,
    RepoLogDto,
    RepoRollbackDto,
    WorkApprovalDto,
)
from sourdough.foundation.contracts.connector_manifest import parse_target_binding
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.repos import RepoStore, RepoWriteRequest
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import InboxState
from sourdough.foundation.contracts.types import (
    AGENT_ID_RE,
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    normalize_agent_id,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    SourdoughError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.foundation.json_codec import JsonMapping, dump_json
from sourdough.foundation.telemetry import get_logger
from sourdough.foundation.work_branches import resolve_work_branch

MAX_REPO_TEXT_BYTES = 256 * 1024
_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_log = get_logger("sourdough.admin.recovery")
_RECOVERY_BOUNDARY_ERRORS = (SourdoughError, OSError, TimeoutError, RuntimeError, ValueError)


@dataclass(frozen=True, slots=True)
class AdminRepoWriteInput:
    """Bundled Board direct repository file write parameters."""

    path: str
    content: str
    expected_blob_sha: str | None = None
    message: str = ""
    actor_id: str = "board:owner"


def safe_utf8_slice(raw: bytes, cap: int) -> tuple[str, bool]:
    if b"\x00" in raw[:8192]:
        raise ValidationFailedError("Binary file cannot be displayed as UTF-8 text.")
    truncated = len(raw) > cap
    chunk = raw[:cap]
    if truncated:
        for trim in range(4):
            end = len(chunk) - trim
            try:
                return chunk[:end].decode("utf-8"), True
            except UnicodeDecodeError:
                continue
    try:
        return chunk.decode("utf-8"), truncated
    except UnicodeDecodeError as exc:
        raise ValidationFailedError("File is not valid UTF-8 text.") from exc


@dataclass(frozen=True, slots=True)
class RepoAdminContext:
    state: StateStore
    repo: RepoStore
    clock: Clock
    ids: IdGenerator
    transport: EventTransport | None = None
    audit: AuditService | None = None
    config_provider: Callable[[], RuntimeConfig] | None = None


def list_repo_files(ctx: RepoAdminContext, *, ref: str = "main", prefix: str = "") -> RepoFilesDto:
    entries = ctx.repo.list_files(ref=ref, prefix=prefix)
    return RepoFilesDto(
        ref=ref,
        prefix=prefix,
        files=tuple(
            RepoFileEntryDto(path=e.path, kind=e.kind, size_bytes=e.size_bytes) for e in entries
        ),
    )


def read_repo_file(ctx: RepoAdminContext, path: str, *, ref: str = "main") -> RepoFileContentDto:
    clean = path.strip().lstrip("/")
    if not clean or ".." in clean.split("/"):
        raise ValidationFailedError("Invalid repository file path.")
    commits = ctx.repo.log(ref=ref, limit=1)
    pinned_ref = commits[0].sha if commits and commits[0].sha else ref
    raw = ctx.repo.read_file(clean, ref=pinned_ref)
    content, truncated = safe_utf8_slice(raw, MAX_REPO_TEXT_BYTES)
    blob_sha = ctx.repo.get_blob_sha(clean, ref=pinned_ref) or ""
    return RepoFileContentDto(
        path=clean,
        ref=ref,
        content=content,
        size_bytes=len(raw),
        truncated=truncated,
        blob_sha=blob_sha,
    )


async def write_repo_file(
    ctx: RepoAdminContext,
    req: AdminRepoWriteInput,
) -> RepoFileWriteDto:
    raw = req.content.encode("utf-8")
    if len(raw) > MAX_REPO_TEXT_BYTES:
        raise ValidationFailedError(
            f"File content exceeds maximum direct write size ({MAX_REPO_TEXT_BYTES} bytes)."
        )
    cfg = ctx.config_provider() if ctx.config_provider is not None else None
    branch = cfg.repo.default_branch if cfg is not None else "main"
    commit_msg = req.message.strip() or f"chore(board): update {req.path.strip().lstrip('/')}"
    res = ctx.repo.write_file(
        RepoWriteRequest(
            path=req.path,
            content=raw,
            expected_blob_sha=req.expected_blob_sha,
            message=commit_msg,
            author_name=req.actor_id,
            author_email="board@sourdough.local",
            branch=branch,
        )
    )
    if ctx.audit is not None:
        ctx.audit.record(
            AuditEventInput(
                actor_id=req.actor_id,
                action="repo.file_write",
                resource=f"repo:{res.path}",
                outcome="allowed",
                reason_code="board_file_write",
                metadata={
                    "branch": res.branch,
                    "commit_sha": res.commit_sha,
                    "blob_sha": res.blob_sha,
                    "size_bytes": res.size_bytes,
                },
            )
        )
    if res.path == "CHARTER.md" and ctx.transport is not None:
        targets = resolve_active_executive_targets(ctx.state, cfg)
        ev_id = ctx.ids.new_id("ev")
        try:
            await ctx.transport.publish(
                EventEnvelope(
                    event_id=ev_id,
                    topic="company.charter_updated",
                    source="admin",
                    actor_id=req.actor_id,
                    resource_ref="repo:CHARTER.md",
                    target_ids=targets,
                    dedupe_key=f"charter:{res.commit_sha}",
                    occurred_at_ns=ctx.clock.now_ns(),
                    payload={
                        "path": res.path,
                        "branch": res.branch,
                        "commit_sha": res.commit_sha,
                        "blob_sha": res.blob_sha,
                        "message": commit_msg,
                        "actor_id": req.actor_id,
                    },
                )
            )
        except _RECOVERY_BOUNDARY_ERRORS as exc:
            _log.warning("charter_updated_publish_failed", error=str(exc))
    return RepoFileWriteDto(
        path=res.path,
        ref=res.branch,
        commit_sha=res.commit_sha,
        blob_sha=res.blob_sha,
        size_bytes=res.size_bytes,
    )


def list_repo_log(
    ctx: RepoAdminContext, *, ref: str = "main", path: str = "", limit: int = 20
) -> RepoLogDto:
    bounded = max(1, min(limit, 100))
    commits = ctx.repo.log(ref=ref, path=path, limit=bounded)
    with ctx.state.begin_read() as ro:
        recent_shifts = ro.scheduler.list_shifts(limit=500)
    shift_by_sha = {s.repo_after_sha: s for s in recent_shifts if s.repo_after_sha}
    return RepoLogDto(
        ref=ref,
        path=path,
        commits=tuple(
            RepoCommitEntryDto(
                sha=c.sha,
                author_name=c.author_name,
                author_email=c.author_email,
                timestamp_ns=c.timestamp_ns,
                subject=c.subject,
                shift_id=shift_by_sha[c.sha].shift_id if c.sha in shift_by_sha else None,
                agent_id=shift_by_sha[c.sha].agent_id if c.sha in shift_by_sha else None,
            )
            for c in commits
        ),
    )


def diff_repo(ctx: RepoAdminContext, base: str, head: str, *, path: str = "") -> RepoDiffDto:
    if not base.strip() or not head.strip():
        raise ValidationFailedError("Repo diff requires non-empty 'base' and 'head' refs.")
    raw_diff = ctx.repo.diff(base.strip(), head.strip(), path=path)
    encoded = raw_diff.encode("utf-8")
    truncated = len(encoded) > MAX_REPO_TEXT_BYTES
    diff_text = (
        encoded[:MAX_REPO_TEXT_BYTES].decode("utf-8", errors="ignore") if truncated else raw_diff
    )
    return RepoDiffDto(
        base=base.strip(), head=head.strip(), path=path, diff=diff_text, truncated=truncated
    )


def rollback_agent_repo(
    ctx: RepoAdminContext,
    agent_id: str,
    *,
    target_sha: str,
    reason: str = "",
    actor_id: str = "board:owner",
) -> RepoRollbackDto:
    if not AGENT_ID_RE.match(agent_id):
        raise ValidationFailedError(f"Invalid agent_id '{agent_id}'.")
    sha = target_sha.strip()
    if not _SHA_RE.match(sha):
        raise ValidationFailedError("Rollback requires a valid hex commit SHA 'target_sha'.")
    with ctx.state.begin_read() as ro:
        agent = ro.agents.get(agent_id)
    if agent is None:
        raise NotFoundError(f"Agent '{agent_id}' not found.")
    expected_prefix = f"agents/{agent_id}"
    if agent.agent_dir.strip("/") != expected_prefix:
        raise PreconditionFailedError(
            f"Agent directory '{agent.agent_dir}' does not match scoped '{expected_prefix}'."
        )
    commit_sha = ctx.repo.rollback(
        path_prefix=expected_prefix,
        target_sha=sha,
        actor_name=actor_id,
        actor_email="board@sourdough.local",
        reason=reason,
    )
    if ctx.audit is not None:
        ctx.audit.record(
            AuditEventInput(
                actor_id=actor_id,
                action="repo.rollback",
                resource=f"repo:{expected_prefix}",
                outcome="allowed",
                reason_code="board_rollback",
                metadata={
                    "agent_id": agent_id,
                    "target_sha": sha,
                    "commit_sha": commit_sha,
                    "reason": reason,
                },
            )
        )
    return RepoRollbackDto(
        agent_id=agent_id, path_prefix=expected_prefix, commit_sha=commit_sha, target_sha=sha
    )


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
        payload: JsonMapping,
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
        except _RECOVERY_BOUNDARY_ERRORS as exc:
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
        except _RECOVERY_BOUNDARY_ERRORS as exc:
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
                msg_low = exc.message.lower()
                if "validation_spec_json" in msg_low or "plane 1" in msg_low:
                    raise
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
                receipt_redacted_json=dump_json(
                    {"resolved_by": actor_id, "outcome": outcome, "reason": reason.strip()},
                    sort_keys=False,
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
        self, name: str, payload: JsonMapping, *, actor_id: str = "board:owner"
    ) -> ConnectorPatchDto:
        prev = self._deps.connectors.get_connector(name)
        rec = self._deps.connectors.patch_connector(name, payload, actor_id=actor_id)
        cfg = self._deps.config_mgr.current_config()
        targets = resolve_active_executive_targets(self._deps.state, cfg)
        binding_dict = parse_target_binding(rec.target_binding_json).model_dump(mode="json")
        ev_payload = {
            "name": rec.name,
            "adapter_type": rec.adapter_type,
            "ledger_authority": rec.ledger_authority,
            "target_binding": binding_dict,
            "status": rec.status,
            "patched_fields": sorted(
                str(k) for k in payload if k not in {"override_readiness_gate", "override_reason"}
            ),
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
            ledger_authority=rec.ledger_authority,
            target_binding=binding_dict,
            auth_kind=rec.auth_kind,
            inbound_mode=rec.inbound_mode,
            status=rec.status,
        )
