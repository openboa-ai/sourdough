"""Board :8080 repository inspection, optimistic-CAS direct write & rollback ops (REQ-CW2-03)."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.executive import resolve_active_executive_targets
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.admin import (
    RepoCommitEntryDto,
    RepoDiffDto,
    RepoFileContentDto,
    RepoFileEntryDto,
    RepoFilesDto,
    RepoFileWriteDto,
    RepoLogDto,
    RepoRollbackDto,
)
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.repos import RepoStore, RepoWriteRequest
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.types import AGENT_ID_RE, Clock, IdGenerator
from sourdough.foundation.errors import (
    NotFoundError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.telemetry import get_logger

MAX_REPO_TEXT_BYTES = 256 * 1024
_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_log = get_logger("sourdough.admin.repo_ops")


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
    path: str,
    content: str,
    *,
    expected_blob_sha: str | None = None,
    message: str = "",
    actor_id: str = "board:owner",
) -> RepoFileWriteDto:
    raw = content.encode("utf-8")
    if len(raw) > MAX_REPO_TEXT_BYTES:
        raise ValidationFailedError(
            f"File content exceeds maximum direct write size ({MAX_REPO_TEXT_BYTES} bytes)."
        )
    cfg = ctx.config_provider() if ctx.config_provider is not None else None
    branch = cfg.repo.default_branch if cfg is not None else "main"
    commit_msg = message.strip() or f"chore(board): update {path.strip().lstrip('/')}"
    res = ctx.repo.write_file(
        RepoWriteRequest(
            path=path,
            content=raw,
            expected_blob_sha=expected_blob_sha,
            message=commit_msg,
            author_name=actor_id,
            author_email="board@sourdough.local",
            branch=branch,
        )
    )
    if ctx.audit is not None:
        ctx.audit.record(
            AuditEventInput(
                actor_id=actor_id,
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
                    actor_id=actor_id,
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
                        "actor_id": actor_id,
                    },
                )
            )
        except Exception as exc:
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
