"""L5 Workspace Git, Blobs, Policy, Budget, and Audit routes."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import pathlib
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from sourdough.api.auth_deps import (
    authenticate_company_in_tx,
    get_mounted_or_404,
    get_node,
    parse_if_match_version,
    read_verified_context,
    upgrade_caller_step_up,
)
from sourdough.api.schemas import (
    PagedListResponse,
    PolicyUpdateRequest,
    WorkspaceFilePutRequest,
    WorkspaceRestoreRequest,
)
from sourdough.company.presence import compute_budget_summary
from sourdough.foundation.clock import format_utc, utc_date_str, utc_month_start_str
from sourdough.foundation.errors import (
    RateLimitError,
    ValidationError,
)
from sourdough.foundation.ports import FileChange
from sourdough.platform.sovereignty import get_company, update_company_policy
from sourdough.security.audit import append_audit_event, list_audit_events
from sourdough.security.budget import get_budget_window
from sourdough.security.policy import validate_skill_markdown

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from starlette.types import Receive, Scope, Send

    from sourdough.foundation.types import CompanyPolicy, MemberRole

_OWNER_ONLY: frozenset[MemberRole] = frozenset({"owner"})

workspace_policy_router = APIRouter(
    prefix="/api/v1/companies/{company_id}", tags=["workspace-security"]
)


# ---------------------------------------------------------------------------
# Workspace & Blobs
# ---------------------------------------------------------------------------


@workspace_policy_router.get("/workspace/tree")
async def get_workspace_tree(
    company_id: str,
    request: Request,
    ref: str = Query(default="main"),
    prefix: str = Query(default=""),
) -> JSONResponse:
    """List workspace Git tree manifest at `ref`."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
    head_sha = await asyncio.to_thread(mounted.git.head_sha, company_id, ref)
    target_ref = head_sha if head_sha is not None else ref
    entries = await asyncio.to_thread(mounted.git.list_tree, company_id, target_ref, prefix)
    return JSONResponse(
        content={
            "ref": ref,
            "head_commit_sha": head_sha,
            "entries": [
                {
                    "path": e.path,
                    "mode": e.mode,
                    "size_bytes": e.size_bytes,
                    "blob_sha": e.blob_sha,
                }
                for e in entries
            ],
        },
    )


@workspace_policy_router.get("/workspace/file")
async def get_workspace_file(
    company_id: str,
    request: Request,
    path: str = Query(...),
    ref: str = Query(default="main"),
) -> JSONResponse:
    """Read one workspace file at `ref`."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
    head_sha = await asyncio.to_thread(mounted.git.head_sha, company_id, ref)
    target_ref = head_sha if head_sha is not None else ref
    raw = await asyncio.to_thread(mounted.git.read_file, company_id, target_ref, path)
    return JSONResponse(
        content={
            "ref": ref,
            "path": path,
            "head_commit_sha": head_sha,
            "content": raw.decode("utf-8", errors="replace"),
            "size_bytes": len(raw),
        },
    )


_GOVERNANCE_OWNER_FILES: frozenset[str] = frozenset(
    {"company.md", "skills/learning/skill.md", "skills/verification/skill.md"}
)


def _path_matches_owner_approval(low: str, patterns: tuple[str, ...]) -> bool:
    for pat in patterns:
        pat_low = pat.strip().lower()
        if not pat_low:
            continue
        if pat_low.endswith("/**"):
            pref = pat_low[:-3]
            if low == pref or low.startswith(f"{pref}/"):
                return True
        if fnmatch.fnmatch(low, pat_low):
            return True
    return False


def _validate_owner_workspace_path(raw_path: str, policy: CompanyPolicy) -> tuple[str, bool]:
    """Validate owner workspace edit/delete path; returns `(norm_path, requires_step_up)`."""
    if not raw_path or raw_path != raw_path.strip() or raw_path.startswith("/") or "\\" in raw_path:
        raise ValidationError("hard_denied_path", f"Path '{raw_path}' is invalid.")
    pure = pathlib.PurePosixPath(raw_path)
    if pure.is_absolute() or ".." in pure.parts:
        raise ValidationError("hard_denied_path", f"Path '{raw_path}' escapes workspace root.")
    norm = pure.as_posix()
    if norm in {"", "."}:
        raise ValidationError("hard_denied_path", f"Path '{raw_path}' is invalid.")
    low = norm.lower()
    if low in {".git", ".gitattributes", ".gitmodules"} or low.startswith(".git/"):
        raise ValidationError("hard_denied_path", f"Path '{raw_path}' cannot be modified.")
    needs_step_up = (
        low in _GOVERNANCE_OWNER_FILES
        or low == ".sourdough"
        or low.startswith(".sourdough/")
        or _path_matches_owner_approval(low, policy.review_policy.require_owner_approval_paths)
    )
    return norm, needs_step_up


@workspace_policy_router.put("/workspace/file")
async def put_workspace_file(
    company_id: str,
    request: Request,
    body: WorkspaceFilePutRequest,
) -> JSONResponse:
    """Owner direct commit of one workspace file with Git CAS (step-up on governance paths)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    scrubbed_content = mounted.scrubber.scrub_text(body.content)
    scrubbed_message = mounted.scrubber.scrub_text(body.message)
    raw_content = scrubbed_content.encode("utf-8")
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        comp = get_company(tx)
        norm_path, needs_step_up = _validate_owner_workspace_path(body.path, comp.policy)
        if needs_step_up:
            caller = upgrade_caller_step_up(tx, caller=caller, node=node, ctx=ctx)
        if norm_path.startswith("skills/") and norm_path.endswith("/SKILL.md"):
            validate_skill_markdown(norm_path, raw_content)

    # Git I/O strictly outside SQLite write transaction and off the event loop.
    new_sha = await asyncio.to_thread(
        mounted.git.commit_tree,
        company_id,
        "main",
        body.expected_head_sha,
        [FileChange(path=norm_path, content=raw_content)],
        author_name=caller.member.display_name,
        author_email="owner@sourdough.local",
        message=scrubbed_message,
    )
    with mounted.db.write_tx() as tx:
        append_audit_event(
            tx,
            actor_type="member",
            actor_id=caller.member.member_id,
            device_id=caller.device.device_id,
            event_name="workspace.file.updated",
            target_ref=norm_path,
            outcome="succeeded",
            trace_id=ctx.trace_id,
            clock=node.clock,
            details={"head_commit_sha": new_sha},
            scrubber=mounted.scrubber,
        )
    return JSONResponse(content={"path": norm_path, "head_commit_sha": new_sha})


@workspace_policy_router.delete("/workspace/file")
async def delete_workspace_file(
    company_id: str,
    request: Request,
    path: str = Query(...),
    expected_head_sha: str = Query(...),
) -> JSONResponse:
    """Owner direct deletion of one workspace file with Git CAS (step-up on governance paths)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx, mounted=mounted, node=node, ctx=ctx, required_roles=_OWNER_ONLY
        )
        comp = get_company(tx)
        norm_path, needs_step_up = _validate_owner_workspace_path(path, comp.policy)
        if needs_step_up:
            caller = upgrade_caller_step_up(tx, caller=caller, node=node, ctx=ctx)

    new_sha = await asyncio.to_thread(
        mounted.git.commit_tree,
        company_id,
        "main",
        expected_head_sha,
        [FileChange(path=norm_path, delete=True)],
        author_name=caller.member.display_name,
        author_email="owner@sourdough.local",
        message=f"Delete {norm_path}",
    )
    with mounted.db.write_tx() as tx:
        append_audit_event(
            tx,
            actor_type="member",
            actor_id=caller.member.member_id,
            device_id=caller.device.device_id,
            event_name="workspace.file.deleted",
            target_ref=norm_path,
            outcome="succeeded",
            trace_id=ctx.trace_id,
            clock=node.clock,
            details={"head_commit_sha": new_sha},
            scrubber=mounted.scrubber,
        )
    return JSONResponse(content={"path": norm_path, "deleted": True, "head_commit_sha": new_sha})


@workspace_policy_router.get("/workspace/diff")
async def get_workspace_diff(
    company_id: str,
    request: Request,
    base_ref: str = Query(default="main"),
    head_ref: str = Query(...),
) -> JSONResponse:
    """Compute canonical three-dot diff and SHA-256 digest between `base_ref` and `head_ref`."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
    diff = await asyncio.to_thread(mounted.git.diff, company_id, base_ref, head_ref)
    return JSONResponse(
        content={
            "base_ref": diff.base_ref,
            "head_ref": diff.head_ref,
            "merge_base_sha": diff.merge_base_sha,
            "diff_digest_sha256": diff.diff_digest_sha256,
            "changed_paths": list(diff.changed_paths),
            "unified_diff": diff.unified_diff,
            "entries": [
                {
                    "path": e.path,
                    "status": e.status,
                    "base_blob_sha": e.base_blob_sha,
                    "head_blob_sha": e.head_blob_sha,
                }
                for e in diff.entries
            ],
        },
    )


@workspace_policy_router.get("/workspace/search")
async def get_workspace_search(
    company_id: str,
    request: Request,
    query: str = Query(...),
    ref: str = Query(default="main"),
    path_prefix: str = Query(default=""),
    mode: str = Query(default="ranked"),
    limit: int = Query(default=20, ge=1, le=200),
) -> JSONResponse:
    """Run bounded live Git search with `[EXPIRED]` stamping and honest `coverage_complete`."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
    s_mode: Literal["ranked", "exact"] = "exact" if mode == "exact" else "ranked"
    res = await asyncio.to_thread(
        mounted.git.search,
        company_id,
        ref,
        query,
        path_prefix=path_prefix,
        mode=s_mode,
        limit=limit,
        now_utc_iso=format_utc(node.clock.now_utc()),
    )
    return JSONResponse(
        content={
            "ref": res.ref,
            "head_commit_sha": res.head_commit_sha,
            "has_more": res.has_more,
            "coverage_complete": res.coverage_complete,
            "results": [
                {
                    "path": h.path,
                    "line_number": h.line_number,
                    "snippet": h.snippet,
                    "score": h.score,
                    "expired": h.expired,
                }
                for h in res.results
            ],
        },
    )


@workspace_policy_router.post("/workspace/restore")
async def post_workspace_restore(
    company_id: str,
    request: Request,
    body: WorkspaceRestoreRequest,
) -> JSONResponse:
    """Owner non-force atomic workspace tree restore commit (step-up required)."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx,
            mounted=mounted,
            node=node,
            ctx=ctx,
            required_roles=_OWNER_ONLY,
            require_step_up=True,
        )
    scrubbed_reason = mounted.scrubber.scrub_text(body.reason)
    new_sha = await asyncio.to_thread(
        mounted.merge_gate.restore_workspace_tree,
        target_commit_sha=body.target_commit_sha,
        expected_main_sha=body.expected_head_sha,
        caller_role=caller.member.role,
        caller_step_up_verified=caller.step_up_verified,
        member_id=caller.member.member_id,
        device_id=caller.device.device_id,
        reason=scrubbed_reason,
        trace_id=ctx.trace_id,
    )
    return JSONResponse(content={"restored_to": body.target_commit_sha, "head_commit_sha": new_sha})


class _ManagedBlobResponse(StreamingResponse):
    """StreamingResponse guaranteeing blob download slot release on pre-iteration abort."""

    def __init__(
        self,
        content: Iterator[bytes],
        *,
        on_finish: Callable[[], None],
        media_type: str,
        headers: Mapping[str, str],
    ) -> None:
        super().__init__(content, media_type=media_type, headers=dict(headers))
        self._on_finish = on_finish

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._on_finish()


@workspace_policy_router.get("/blobs/{blob_key:path}")
async def get_blob_route(company_id: str, blob_key: str, request: Request) -> Response:
    """Stream verified company-scoped BlobStore artifact under bounded RAM and concurrency."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
    if not node.try_acquire_blob_download_slot():
        raise RateLimitError(
            "blob_download_concurrency_limit_exceeded",
            "Too many concurrent blob downloads in progress on this node; retry shortly.",
        )
    open_task = asyncio.create_task(
        asyncio.to_thread(mounted.blob_store.open_verified_stream, company_id, blob_key)
    )

    def _release_on_orphan(done_task: asyncio.Task[object]) -> None:
        if not done_task.cancelled():
            done_task.exception()
        node.release_blob_download_slot()

    try:
        chunk_iter, meta = await asyncio.shield(open_task)
    except asyncio.CancelledError:
        open_task.add_done_callback(_release_on_orphan)
        raise
    except BaseException:
        node.release_blob_download_slot()
        raise

    released = False

    def _release_once() -> None:
        nonlocal released
        if not released:
            released = True
            node.release_blob_download_slot()

    def _stream_and_release() -> Iterator[bytes]:
        try:
            yield from chunk_iter
        finally:
            _release_once()

    return _ManagedBlobResponse(
        _stream_and_release(),
        on_finish=_release_once,
        media_type=meta.content_type,
        headers={
            "Content-Disposition": f'attachment; filename="{meta.blob_id}"',
            "Content-Length": str(meta.size_bytes),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


# ---------------------------------------------------------------------------
# Policy & Budget
# ---------------------------------------------------------------------------


@workspace_policy_router.get("/policy")
async def get_policy_route(company_id: str, request: Request) -> JSONResponse:
    """Return 5-axis founder CompanyPolicy and CAS version."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        comp = get_company(tx)
    return JSONResponse(
        content={
            "company_id": comp.company_id,
            "version": comp.version,
            "policy": json.loads(comp.policy.model_dump_json()),
        },
    )


@workspace_policy_router.put("/policy")
async def put_policy_route(
    company_id: str,
    request: Request,
    body: PolicyUpdateRequest,
) -> JSONResponse:
    """Update 5-axis CompanyPolicy with If-Match CAS & owner step-up, clearing budget deferrals."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    expected_ver = parse_if_match_version(request, body.version)
    with mounted.db.write_tx() as tx:
        caller = authenticate_company_in_tx(
            tx,
            mounted=mounted,
            node=node,
            ctx=ctx,
            required_roles=_OWNER_ONLY,
            require_step_up=True,
        )
        updated = update_company_policy(
            tx,
            policy=body.policy,
            expected_version=expected_ver,
            clock=node.clock,
        )
        now = node.clock.now_utc()
        now_iso = format_utc(now)
        day_str = utc_date_str(now)
        month_str = utc_month_start_str(now)
        d_win = get_budget_window(
            tx, period_kind="daily", window_date=day_str, scope_kind="operating", scope_ref=""
        )
        m_win = get_budget_window(
            tx, period_kind="monthly", window_date=month_str, scope_kind="operating", scope_ref=""
        )
        daily_ok = (d_win.spent_micros + d_win.reserved_micros) < updated.policy.daily_budget_micros
        monthly_ok = (
            updated.policy.monthly_budget_micros is None
            or (m_win.spent_micros + m_win.reserved_micros) < updated.policy.monthly_budget_micros
        )
        if daily_ok:
            tx.execute(
                "UPDATE sessions SET not_before_at = NULL, wait_spec_json = NULL, updated_at = ? "
                "WHERE status = 'queued' AND not_before_at IS NOT NULL "
                "AND json_extract(wait_spec_json, '$.deferral_kind') = 'company_daily_exhausted';",
                (now_iso,),
            )
        if monthly_ok:
            tx.execute(
                "UPDATE sessions SET not_before_at = NULL, wait_spec_json = NULL, updated_at = ? "
                "WHERE status = 'queued' AND not_before_at IS NOT NULL "
                "AND json_extract(wait_spec_json, '$.deferral_kind') = "
                "'company_monthly_exhausted';",
                (now_iso,),
            )
            tx.execute(
                "UPDATE findings SET status = 'dismissed', resolved_at = ?, updated_at = ? "
                "WHERE status = 'open' AND dedupe_key = ?;",
                (now_iso, now_iso, f"critical:operating_budget.monthly_exhausted:{month_str[:7]}"),
            )
        append_audit_event(
            tx,
            actor_type="member",
            actor_id=caller.member.member_id,
            device_id=caller.device.device_id,
            event_name="policy.updated",
            target_ref=company_id,
            outcome="succeeded",
            trace_id=ctx.trace_id,
            clock=node.clock,
        )
    return JSONResponse(
        content={
            "company_id": updated.company_id,
            "version": updated.version,
            "policy": json.loads(updated.policy.model_dump_json()),
        },
    )


@workspace_policy_router.get("/budget")
async def get_budget_route(company_id: str, request: Request) -> JSONResponse:
    """Return exact integer UTC `budget_windows` summary."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        summary = compute_budget_summary(tx, clock=node.clock)
    return JSONResponse(content=summary)


@workspace_policy_router.get("/audit", response_model=PagedListResponse)
async def get_audit_route(
    company_id: str,
    request: Request,
    event_name: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> PagedListResponse:
    """Query cursor-paginated append-only `audit_log` ledger."""
    node = get_node(request)
    mounted = get_mounted_or_404(node, company_id)
    ctx = await read_verified_context(request)
    with mounted.db.write_tx() as tx:
        authenticate_company_in_tx(tx, mounted=mounted, node=node, ctx=ctx)
        page = list_audit_events(tx, event_name=event_name, cursor=cursor, limit=limit)
    items: list[dict[str, object]] = [
        {
            "audit_id": e.audit_id,
            "actor_type": e.actor_type,
            "actor_id": e.actor_id,
            "device_id": e.device_id,
            "event_name": e.event_name,
            "action_risk": e.action_risk,
            "target_ref": e.target_ref,
            "outcome": e.outcome,
            "trace_id": e.trace_id,
            "details": json.loads(e.details_json),
            "created_at": e.created_at,
        }
        for e in page.items
    ]
    return PagedListResponse(items=items, next_cursor=page.next_cursor, has_more=page.has_more)
