"""L4 workspace Git ODB tools and company-scoped `BlobReadTool`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from sourdough.company.agents import AgentRecord, get_agent
from sourdough.company.tasks import TaskRecord, advance_unbranched_task_base, get_task
from sourdough.company.tools.base import (
    BaseCompanyTool,
    assert_live_session_lease,
    assert_session_owns_blob_for_blind,
    assert_work_owner,
    assert_workspace_readable,
    int_arg,
    opt_str_arg,
    resolve_read_ref,
    str_arg,
)
from sourdough.foundation.clock import format_utc
from sourdough.foundation.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ports import FileChange, SurgicalEdit, ToolContext, ToolOutcome
from sourdough.foundation.types import canonical_json_dumps
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.sessions import (
    append_session_event,
    child_workspace_exports,
    get_session,
    session_has_untrusted_external,
)
from sourdough.security.policy import classify_workspace_path

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sourdough.foundation.scrubbing import SecretScrubber
    from sourdough.foundation.types import JsonObject, JsonValue


class WorkspaceListTool(BaseCompanyTool):
    """List workspace tree files directly from Git ODB."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """List bounded tree entries under `path` at `ref`."""
        assert_workspace_readable(ctx)
        ref = resolve_read_ref(self.deps, ctx, opt_str_arg(arguments, "ref"))
        path = str_arg(arguments, "path", "")
        entries = self.deps.git.list_tree(self.deps.company_id, ref, path)
        items: list[JsonValue] = [
            {"path": e.path, "size_bytes": e.size_bytes, "blob_sha": e.blob_sha}
            for e in entries[:500]
        ]
        return ToolOutcome(
            payload={"ref": ref, "entries": items, "truncated": len(entries) > 500},
            provenance="internal_workspace",
        )


class WorkspaceReadTool(BaseCompanyTool):
    """Read file from Git ODB, stamping `[EXPIRED]` on stale memory and logging `skill_loaded`."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Read one UTF-8 file from Git ODB and record `skill_loaded` for `skills/*/SKILL.md`."""
        assert_workspace_readable(ctx)
        path = str_arg(arguments, "path")
        if not path:
            raise ValidationError("invalid_workspace_path", "workspace_read requires path.")
        ref = resolve_read_ref(self.deps, ctx, opt_str_arg(arguments, "ref"))
        now_iso = format_utc(self.deps.clock.now_utc())
        with self.deps.db.read_conn() as ro:
            task = get_task(ro, ctx.task_id)
        compare = not arguments.get("ref") and task.review_branch is None
        raw = self._read(ref, path, now_iso, task.base_commit_sha if compare else None)
        text = raw.decode("utf-8", errors="replace")
        norm_path = path.lstrip("/")
        parts = norm_path.split("/")
        if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md":
            with self.deps.db.write_tx() as tx:
                append_session_event(
                    tx,
                    session_id=ctx.session_id,
                    event_type="skill_loaded",
                    provenance="internal_workspace",
                    payload={"skill_name": parts[1], "path": norm_path, "ref": ref},
                    clock=self.deps.clock,
                    expected_lease_epoch=ctx.lease_epoch,
                    require_running=True,
                )
        is_pinned_main = ref == "main" or (
            task.review_branch is None and ref == task.base_commit_sha
        )
        is_main_charter = is_pinned_main and norm_path == "COMPANY.md"
        result: dict[str, JsonValue] = {"ref": ref, "path": norm_path, "content": text}
        if compare and not is_main_charter:
            update = self._company_change(task.base_commit_sha, path, raw, now_iso)
            if update:
                result["company_change"] = update
        return ToolOutcome(
            payload=result,
            provenance="trusted_charter" if is_main_charter else "internal_workspace",
        )

    def _read(self, ref: str, path: str, now: str, base: str | None) -> bytes:
        try:
            return self.deps.git.read_file(self.deps.company_id, ref, path, now_utc_iso=now)
        except NotFoundError as error:
            if not base or error.code != "workspace_file_not_found":
                raise
            update = self._company_change(base, path, None, now)
            if not update:
                raise
            raise NotFoundError(
                error.code,
                error.message,
                details=error.details,
                remediation=f"The company added this file. Read it with ref={update['ref']}.",
            ) from error

    def _company_change(
        self, base: str, path: str, content: bytes | None, now: str
    ) -> JsonObject | None:
        """Distinguish a newer company copy from this task's own unpublished edits."""
        git, cid = self.deps.git, self.deps.company_id
        current = git.head_sha(cid, "main")
        if not current or current == base:
            return None
        try:
            issued = git.read_file(cid, current, path, now_utc_iso=now)
        except NotFoundError:
            issued = None
        if issued == content:
            return None
        try:
            original = git.read_file(cid, base, path, now_utc_iso=now)
        except NotFoundError:
            original = None
        if issued == original:
            return None
        if issued is None:
            return {"ref": current, "deleted": True}
        return {
            "ref": current,
            "preview": issued[:1024].decode("utf-8", errors="replace"),
            "truncated": len(issued) > 1024,
        }


def _parse_delete_flag(arguments: JsonObject) -> bool:
    raw_delete = arguments.get("delete", False)
    if not isinstance(raw_delete, bool):
        raise ValidationError("invalid_workspace_write", "delete must be a boolean.")
    return raw_delete


def _apply_and_scrub_surgical_edits(
    path: str,
    original: bytes,
    edits: tuple[SurgicalEdit, ...],
    *,
    scrubber: SecretScrubber,
) -> bytes:
    try:
        text = original.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "binary_file_edit",
            f"Cannot apply surgical text edits to binary file: {path}",
            details={"path": path},
        ) from exc
    for edit in edits:
        if not edit.old_text:
            raise ValidationError(
                "empty_edit_target",
                f"Surgical edit old_text must not be empty for {path}",
                details={"path": path},
            )
        first = text.find(edit.old_text)
        if first == -1:
            raise ConflictError(
                "edit_not_found",
                f"Surgical edit target not found in {path}",
                details={"path": path},
            )
        if text.find(edit.old_text, first + 1) != -1:
            raise ConflictError(
                "ambiguous_edit",
                f"Surgical edit target matched multiple locations in {path}",
                details={"path": path},
            )
        text = text[:first] + edit.new_text + text[first + len(edit.old_text) :]
    return scrubber.scrub_text(text).encode("utf-8")


def _build_file_change(
    path: str,
    arguments: JsonObject,
    *,
    delete: bool,
    scrubber: SecretScrubber,
) -> FileChange:
    has_edits = arguments.get("edits") is not None
    has_content = arguments.get("content") is not None
    selected_ops = int(delete) + int(has_edits) + int(has_content)
    if selected_ops != 1:
        raise ValidationError(
            "invalid_workspace_write",
            "Provide exactly one of content, edits, or delete=true.",
        )
    if delete:
        return FileChange(path=path, delete=True)
    raw_edits = arguments.get("edits")
    if raw_edits is not None:
        if not isinstance(raw_edits, list) or not raw_edits:
            raise ValidationError(
                "invalid_workspace_write", "edits must be a non-empty list of objects."
            )
        edits: list[SurgicalEdit] = []
        for item in raw_edits:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("old_text"), str)
                or not isinstance(item.get("new_text"), str)
            ):
                raise ValidationError(
                    "invalid_workspace_write",
                    "Each edit requires string old_text and new_text fields.",
                )
            edits.append(
                SurgicalEdit(
                    old_text=str(item["old_text"]),
                    new_text=str(item["new_text"]),
                )
            )
        return FileChange(path=path, edits=tuple(edits))
    content = arguments.get("content")
    if not isinstance(content, str):
        raise ValidationError("invalid_workspace_write", "content must be a string.")
    return FileChange(path=path, content=scrubber.scrub_text(content).encode("utf-8"))


def _validate_writable_task_path(
    tool: BaseCompanyTool,
    ctx: ToolContext,
    *,
    path: str,
    is_delete: bool,
) -> tuple[AgentRecord, TaskRecord, str]:
    """Verify standard scope, live lease, active agent, non-review task, and Protected-Path gate."""
    if ctx.isolation_scope != "standard":
        raise AuthorizationError(
            "workspace_write_scope_denied",
            f"Isolation scope '{ctx.isolation_scope}' cannot mutate workspace files.",
        )
    if not path:
        raise ValidationError("invalid_workspace_path", "Workspace mutation requires path.")
    with tool.deps.db.read_conn() as ro:
        assert_live_session_lease(ro, ctx, clock=tool.deps.clock)
        company = get_company(ro)
        agent = get_agent(ro, ctx.agent_id)
        if agent.status != "active":
            raise ConflictError("agent_not_active", f"Agent '{agent.slug}' is not active.")
        task = get_task(ro, ctx.task_id)
    if task.review_branch is not None:
        raise AuthorizationError(
            "review_task_read_only",
            "Peer-review tasks are check-only and cannot mutate workspace files.",
        )
    gate = classify_workspace_path(
        normalized_path=path,
        acting_agent_slug=ctx.agent_slug,
        company_policy=company.policy,
        agent_policy=agent.policy,
        is_delete=is_delete,
    )
    if gate == "hard_denied":
        raise AuthorizationError(
            "hard_denied_path",
            f"Write to '{path}' is unconditionally forbidden for agent '{ctx.agent_slug}'.",
        )
    branch_head = tool.deps.git.head_sha(tool.deps.company_id, task.git_branch)
    return agent, task, branch_head or task.base_commit_sha


class WorkspaceWriteTool(BaseCompanyTool):
    """Server-side surgical edit, upsert, or delete on `tasks.git_branch` with path gating."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Apply lease-fenced write to `tasks.git_branch` enforcing Protected-Path gates."""
        path = str_arg(arguments, "path")
        delete = _parse_delete_flag(arguments)
        agent, task, expected = _validate_writable_task_path(self, ctx, path=path, is_delete=delete)
        change = _build_file_change(path, arguments, delete=delete, scrubber=self.deps.scrubber)
        if change.edits:
            original = self.deps.git.read_file(self.deps.company_id, expected, path)
            assembled = _apply_and_scrub_surgical_edits(
                path,
                original,
                change.edits,
                scrubber=self.deps.scrubber,
            )
            change = FileChange(path=path, content=assembled)
        with self.deps.db.read_conn() as ro:
            assert_live_session_lease(ro, ctx, clock=self.deps.clock)
        new_sha = self.deps.git.commit_tree(
            self.deps.company_id,
            task.git_branch,
            expected,
            [change],
            author_name=agent.name,
            author_email=f"{agent.slug}@sourdough.local",
            message=self.deps.scrubber.scrub_text(str_arg(arguments, "message", f"Update {path}")),
            max_file_bytes=self.deps.config.max_file_bytes,
            max_commit_diff_bytes=self.deps.config.max_commit_diff_bytes,
        )
        return ToolOutcome(
            payload={"branch": task.git_branch, "head_commit_sha": new_sha, "path": path},
            provenance="internal_workspace",
        )


class WorkspaceAdoptExportTool(BaseCompanyTool):
    """Adopt one verified `/workspace/` export from a direct `read_only` child into task draft."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Verify ownership, snapshot freshness, path policy, and commit the child export."""
        path = str_arg(arguments, "path")
        child_id = str_arg(arguments, "session_id")
        blob_id = str_arg(arguments, "blob_id")
        if not child_id or not blob_id:
            raise ValidationError(
                "invalid_adopt_export",
                "workspace_adopt_export requires path, session_id, and blob_id.",
            )
        agent, task, expected = _validate_writable_task_path(self, ctx, path=path, is_delete=False)
        with self.deps.db.read_conn() as ro:
            assert_work_owner(ro, ctx, company_id=self.deps.company_id, clock=self.deps.clock)
            exports = child_workspace_exports(
                ro, parent=get_session(ro, ctx.session_id), child_session_id=child_id
            )
            entry = next(
                (item for item in exports if item["path"] == path and item["blob_id"] == blob_id),
                None,
            )
            if entry is None:
                raise AuthorizationError(
                    "child_export_unavailable",
                    "Select a current workspace export from a direct child via session_wait.",
                )
            untrusted = session_has_untrusted_external(ro, child_id)
        base = str(entry["input_commit_sha"])
        git, company = self.deps.git, self.deps.company_id
        if base != expected and git.list_tree(company, base, path) != git.list_tree(
            company, expected, path
        ):
            raise ConflictError(
                "child_export_conflict",
                f"'{path}' changed since the child snapshot. Review and reconcile the file.",
            )
        size = entry["size_bytes"]
        if not isinstance(size, int) or size > self.deps.config.max_file_bytes:
            raise PayloadTooLargeError("file_too_large", "The export exceeds max_file_bytes.")
        data, meta = self.deps.blob_store.get(company, blob_id)
        if (
            meta.sha256 != entry["sha256"]
            or meta.size_bytes != entry["size_bytes"]
            or self.deps.scrubber.scrub_bytes(data) != data
        ):
            raise ConflictError("child_export_changed", "The selected export is no longer exact.")
        with self.deps.db.read_conn() as ro:
            assert_live_session_lease(ro, ctx, clock=self.deps.clock)
        new_sha = git.commit_tree(
            company,
            task.git_branch,
            expected,
            [FileChange(path=path, content=data)],
            author_name=agent.name,
            author_email=f"{agent.slug}@sourdough.local",
            message=self.deps.scrubber.scrub_text(
                str_arg(arguments, "message", f"Adopt {path} from {child_id}")
            ),
            max_file_bytes=self.deps.config.max_file_bytes,
            max_commit_diff_bytes=self.deps.config.max_commit_diff_bytes,
        )
        return ToolOutcome(
            payload={
                "branch": task.git_branch,
                "head_commit_sha": new_sha,
                "path": path,
                "adopted_from": {"session_id": child_id, "blob_id": blob_id},
            },
            provenance="untrusted_external" if untrusted else meta.provenance,
        )


class WorkspaceSyncMainTool(BaseCompanyTool):
    """Merge current `main` into the owning task's private draft and reset any stale sandbox."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Advance or 3-way merge `main` into `tasks.git_branch` without publishing."""
        _ = arguments
        if ctx.cancel_token is not None and ctx.cancel_token.is_cancelled:
            raise ConflictError(
                "workspace_sync_cancelled",
                ctx.cancel_token.reason or "workspace_sync_main cancelled before dispatch.",
            )
        with self.deps.db.read_conn() as ro:
            assert_work_owner(ro, ctx, company_id=self.deps.company_id, clock=self.deps.clock)
            agent = get_agent(ro, ctx.agent_id)
            if agent.status != "active":
                raise ConflictError("agent_not_active", f"Agent '{agent.slug}' is not active.")
            task = get_task(ro, ctx.task_id)
            ses = get_session(ro, ctx.session_id)
        git, cid = self.deps.git, self.deps.company_id
        pinned = git.head_sha(cid, "main")
        if pinned is None:
            raise ConflictError("workspace_uninitialized", "Company workspace main is missing.")
        head = git.head_sha(cid, task.git_branch)
        if head is None:
            with self.deps.db.write_tx() as tx:
                assert_live_session_lease(tx, ctx, clock=self.deps.clock)
                advance_unbranched_task_base(
                    tx, task_id=task.task_id, new_base_sha=pinned, clock=self.deps.clock
                )
            merged_sha = pinned
        else:
            with self.deps.db.read_conn() as ro:
                assert_live_session_lease(ro, ctx, clock=self.deps.clock)
            merged = git.merge_into_branch(
                cid,
                pinned,
                task.git_branch,
                head,
                author_name=agent.name,
                author_email=f"{agent.slug}@sourdough.local",
            )
            if merged.has_conflicts or merged.merged_commit_sha is None:
                paths = canonical_json_dumps(list(merged.conflicting_paths[:8]))
                raise ConflictError(
                    "workspace_merge_conflict",
                    "Could not merge main into the task draft; the draft was unchanged.",
                    remediation=(
                        f"Compare workspace_read at main ref={pinned} and task ref={head}. "
                        f"Path sample (data): {self.deps.scrubber.scrub_text(paths)[:1024]}"
                    ),
                    details={"conflicting_paths": merged.conflicting_paths},
                )
            merged_sha = merged.merged_commit_sha
        stale_sbx = ses.sandbox_id
        if stale_sbx is not None:
            with self.deps.db.write_tx() as tx:
                tx.execute(
                    "UPDATE sessions SET sandbox_id = NULL, sandbox_created_at = NULL "
                    "WHERE session_id = ? AND sandbox_id = ?;",
                    (ctx.session_id, stale_sbx),
                )
            cache = self.deps.active_sandboxes
            if cache is not None:
                cached = cache.get(ctx.session_id)
                if cached is not None and cached.handle.sandbox_id == stale_sbx:
                    cache.pop(ctx.session_id, None)
            try:
                await self.deps.sandbox.destroy(stale_sbx)
            except (OSError, RuntimeError) as exc:
                raise ServiceUnavailableError(
                    "sandbox_teardown_unconfirmed",
                    "Stale sandbox removal was not confirmed after sync; it will not be reused.",
                ) from exc
        return ToolOutcome(
            payload={
                "branch": task.git_branch,
                "head_commit_sha": merged_sha,
                "included_main_sha": pinned,
                "status": "synced",
            },
            provenance="internal_workspace",
        )


class WorkspaceDiffTool(BaseCompanyTool):
    """Return canonical three-dot merge-base diff and `diff_digest_sha256`."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Compute canonical three-dot diff between `base_ref` and `head_ref`."""
        assert_workspace_readable(ctx)
        base_ref = str_arg(arguments, "base_ref", "main")
        head_ref = resolve_read_ref(self.deps, ctx, opt_str_arg(arguments, "head_ref"))
        git, cid = self.deps.git, self.deps.company_id
        base = git.head_sha(cid, base_ref)
        head = base if head_ref == base_ref else git.head_sha(cid, head_ref)
        if base is None or head is None:
            missing = base_ref if base is None else head_ref
            raise NotFoundError("git_ref_not_found", f"Git ref not found: {missing}")
        diff = git.diff(cid, base, head)
        return ToolOutcome(
            payload={
                "base_ref": base_ref,
                "head_ref": head_ref,
                "base_commit_sha": base,
                "head_commit_sha": head,
                "diff_digest_sha256": diff.diff_digest_sha256,
                "changed_paths": list(diff.changed_paths),
                "unified_diff": diff.unified_diff[:16_384],
                "unified_diff_truncated": len(diff.unified_diff) > 16_384,
            },
            provenance="internal_workspace",
        )


class WorkspaceSearchTool(BaseCompanyTool):
    """Execute bounded live ranked or exact search directly over Git ODB."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Run bounded live search directly over Git tree at `ref`."""
        assert_workspace_readable(ctx)
        query = str_arg(arguments, "query")
        ref = resolve_read_ref(self.deps, ctx, opt_str_arg(arguments, "ref"))
        prefix = str_arg(arguments, "path_prefix", "")
        mode: Literal["ranked", "exact"] = (
            "exact" if str_arg(arguments, "mode", "ranked") == "exact" else "ranked"
        )
        limit = max(1, min(int_arg(arguments, "limit", 20), 100))
        res = self.deps.git.search(
            self.deps.company_id,
            ref,
            query,
            path_prefix=prefix,
            mode=mode,
            limit=limit,
            now_utc_iso=format_utc(self.deps.clock.now_utc()),
        )
        hits: list[JsonValue] = [
            {
                "path": h.path,
                "line_number": h.line_number,
                "snippet": h.snippet,
                "score": h.score,
                "expired": h.expired,
            }
            for h in res.results
        ]
        return ToolOutcome(
            payload={
                "ref": res.ref,
                "head_commit_sha": res.head_commit_sha,
                "results": hits,
                "has_more": res.has_more,
                "coverage_complete": res.coverage_complete,
            },
            provenance="internal_workspace",
        )


def _utf8_expected_seq_len(lead_byte: int) -> int:
    if lead_byte < 0x80:
        return 1
    if 0xC2 <= lead_byte <= 0xDF:
        return 2
    if 0xE0 <= lead_byte <= 0xEF:
        return 3
    if 0xF0 <= lead_byte <= 0xF4:
        return 4
    return 1


def _align_utf8_page(window: bytes, *, max_bytes: int, at_eof: bool, offset: int) -> bytes:
    """Slice `window` to `<= max_bytes` without splitting a trailing valid UTF-8 character."""
    chunk = window[:max_bytes]
    if at_eof or not chunk or chunk[-1] < 0x80:
        return chunk
    scan_start = max(0, len(chunk) - 4)
    idx = len(chunk) - 1
    while idx > scan_start and (chunk[idx] & 0xC0) == 0x80:
        idx -= 1
    expected = _utf8_expected_seq_len(chunk[idx])
    actual = len(chunk) - idx
    if expected <= 1 or actual >= expected:
        return chunk
    if idx > 0:
        return chunk[:idx]
    if len(window) >= expected:
        try:
            window[:expected].decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return chunk
        raise ValidationError(
            "max_bytes_too_small",
            f"max_bytes ({max_bytes}) is smaller than the {expected}-byte UTF-8 character at "
            f"offset {offset}; request at least 4 bytes.",
        )
    return chunk


def _read_bounded_blob_window(
    stream: Iterator[bytes],
    *,
    offset: int,
    window_bytes: int,
) -> bytes:
    """Stream strictly `[offset, offset + window_bytes)` without buffering the full blob."""
    out = bytearray()
    pos = 0
    end = offset + window_bytes
    for piece in stream:
        piece_len = len(piece)
        piece_end = pos + piece_len
        if piece_end > offset and pos < end:
            s = max(0, offset - pos)
            e = min(piece_len, end - pos)
            out.extend(piece[s:e])
        pos = piece_end
        if pos >= end:
            break
    close_fn = getattr(stream, "close", None)
    if callable(close_fn):
        close_fn()
    return bytes(out)


class BlobReadTool(BaseCompanyTool):
    """Read bounded company-scoped blob content (`workspace_blind` restricted to own blobs)."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Stream a bounded UTF-8-aligned slice of a company blob while preserving provenance."""
        blob_id = str_arg(arguments, "blob_id").strip()
        if not blob_id:
            raise ValidationError("invalid_blob_id", "blob_read requires blob_id.")
        with self.deps.db.read_conn() as ro:
            assert_session_owns_blob_for_blind(ro, ctx=ctx, blob_id=blob_id)
        offset = max(0, int_arg(arguments, "offset", 0))
        max_bytes = max(1, min(int_arg(arguments, "max_bytes", 16_384), 32_768))
        stream, meta = self.deps.blob_store.open_verified_stream(
            self.deps.company_id, blob_id, chunk_size=min(65_536, max(4096, max_bytes + 4))
        )
        window = _read_bounded_blob_window(stream, offset=offset, window_bytes=max_bytes + 4)
        at_eof = (offset + len(window)) >= meta.size_bytes and len(window) <= max_bytes
        chunk = _align_utf8_page(window, max_bytes=max_bytes, at_eof=at_eof, offset=offset)
        next_pos = offset + len(chunk)
        has_more = next_pos < meta.size_bytes
        preview = self.deps.scrubber.scrub_text(chunk.decode("utf-8", errors="replace"))
        return ToolOutcome(
            payload={
                "blob_id": meta.blob_id,
                "size_bytes": meta.size_bytes,
                "offset": offset,
                "returned_bytes": len(chunk),
                "next_offset": next_pos if has_more else None,
                "has_more": has_more,
                "content_type": meta.content_type,
                "content": preview,
                "truncated": has_more,
            },
            provenance=meta.provenance,
        )
