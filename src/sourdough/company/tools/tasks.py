"""L4 agent discovery, task orchestration, Merge Gate completion, and peer-attestation tools."""

from __future__ import annotations

import contextlib
import json
import re
from typing import TYPE_CHECKING, Final

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from sourdough.company.agents import list_agents
from sourdough.company.findings import list_findings
from sourdough.company.task_attestations import (
    record_workspace_attestation,
    verify_attestation_candidate_diff,
)
from sourdough.company.task_control import cancel_task_coordinated
from sourdough.company.tasks import (
    WaitOutput,
    create_task,
    get_task,
    list_tasks,
    prepare_task_creation_git_context,
)
from sourdough.company.tools.base import (
    BaseCompanyTool,
    assert_live_session_lease,
    assert_work_owner,
    assert_workspace_readable,
    int_arg,
    opt_str_arg,
    persist_tool_result_in_tx,
    str_arg,
)
from sourdough.foundation.clock import is_canonical_utc_str
from sourdough.foundation.errors import (
    AuthorizationError,
    SourdoughError,
    ValidationError,
)
from sourdough.foundation.ids import is_valid_id
from sourdough.foundation.ports import ToolContext, ToolOutcome
from sourdough.foundation.types import ArtifactRef, PriorityLane, Provenance, TaskStatus
from sourdough.runtime.session_store import (
    any_task_has_untrusted_external,
    get_session,
    session_has_untrusted_external,
    task_has_untrusted_external,
)
from sourdough.runtime.task_results import task_result_fields
from sourdough.runtime.trigger_inputs import read_task_input

if TYPE_CHECKING:
    from sourdough.company.findings import FindingRecord
    from sourdough.foundation.ids import EntityKind
    from sourdough.foundation.types import JsonObject, JsonValue


class AgentListTool(BaseCompanyTool):
    """List active persistent agents so an agent can delegate or request peer review."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Return active agents visible to workspace-authorized sessions."""
        assert_workspace_readable(ctx)
        _ = arguments
        with self.deps.db.read_conn() as ro:
            agents = list_agents(ro, include_retired=False)
        out: list[JsonValue] = [
            {
                "agent_id": a.agent_id,
                "slug": a.slug,
                "name": a.name,
                "role_summary": a.role_summary,
                "status": a.status,
            }
            for a in agents.items
        ]
        return ToolOutcome(
            payload={"agents": out, "coverage_complete": agents.coverage_complete},
            provenance="internal_workspace",
        )


class TaskCreateTool(BaseCompanyTool):
    """Create a dependent child task or bounded spinoff follow-up task with acceptance criteria."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Validate lease & Git context off-lock, then atomically create child or spinoff task."""
        if ctx.isolation_scope != "standard":
            raise AuthorizationError(
                "task_create_scope_denied",
                f"Isolation scope '{ctx.isolation_scope}' cannot create tasks.",
            )
        raw_spinoff = arguments.get("spinoff", False)
        if not isinstance(raw_spinoff, bool):
            raise ValidationError("invalid_task_create", "spinoff must be a boolean.")
        is_spinoff = raw_spinoff
        title = str_arg(arguments, "title")
        desc = str_arg(arguments, "description", "")
        criteria = opt_str_arg(arguments, "acceptance_criteria")
        if criteria is None:
            raise ValidationError(
                "missing_acceptance_criteria",
                "task_create requires non-empty verifiable acceptance_criteria.",
            )
        owner_id = opt_str_arg(arguments, "owner_agent_id") or ctx.agent_id
        review_branch = opt_str_arg(arguments, "review_branch")

        git_ctx = prepare_task_creation_git_context(
            self.deps.git,
            company_id=self.deps.company_id,
            review_branch=review_branch,
        )
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            parent = get_task(tx, ctx.task_id)
            parent_id: str | None = None if is_spinoff else parent.task_id
            origin_id = parent.task_id if is_spinoff else None
            origin_sid = ctx.session_id if is_spinoff else None
            lane: PriorityLane = (
                2 if (is_spinoff and parent.priority_lane == 1) else parent.priority_lane
            )
            prompt_prov: Provenance | None = (
                "untrusted_external" if session_has_untrusted_external(tx, ctx.session_id) else None
            )
            task, ses = create_task(
                tx,
                git_context=git_ctx,
                title=title,
                description=desc,
                clock=self.deps.clock,
                config=self.deps.config,
                actor_type="agent",
                actor_id=ctx.agent_id,
                trace_id=ctx.trace_id,
                owner_agent_id=owner_id,
                priority_lane=lane,
                parent_task_id=parent_id,
                origin_task_id=origin_id,
                origin_session_id=origin_sid,
                acceptance_criteria=criteria,
                review_branch=review_branch,
                initial_prompt_provenance=prompt_prov,
                scrubber=self.deps.scrubber,
            )
            return persist_tool_result_in_tx(
                tx,
                self.deps,
                ctx=ctx,
                tool_name=self.name,
                result_payload={
                    "task_id": task.task_id,
                    "session_id": ses.session_id,
                    "git_branch": task.git_branch,
                },
            )


_TASK_STATUS: Final[TypeAdapter[TaskStatus]] = TypeAdapter(TaskStatus)


def _query_cursor(raw: JsonValue, kind: EntityKind) -> tuple[str, str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        stamp, _, key = raw.partition("|")
        if is_canonical_utc_str(stamp) and is_valid_id(key, kind):
            return stamp, key
    raise ValidationError("invalid_cursor", f"Expected a valid {kind} cursor.")


class TaskQueryTool(BaseCompanyTool):
    """Query one task (with recorded merge receipt) or a bounded filtered list of tasks."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Read single task metadata or bounded task page."""
        assert_workspace_readable(ctx)
        tid = opt_str_arg(arguments, "task_id")
        with self.deps.db.read_conn() as ro, ro.read_snapshot():
            if tid is not None:
                t = get_task(ro, tid)
                untrusted = task_has_untrusted_external(ro, tid)
                own = (
                    tid == ctx.task_id
                    and ctx.isolation_scope == "standard"
                    and t.owner_agent_id == ctx.agent_id
                    and ro.fetchone(
                        "SELECT 1 FROM sessions WHERE session_id=? AND task_id=? "
                        "AND parent_session_id IS NULL AND agent_id=?;",
                        (ctx.session_id, tid, ctx.agent_id),
                    )
                    is not None
                )
                if own:
                    assert_live_session_lease(ro, ctx, clock=self.deps.clock)
                return ToolOutcome(
                    payload={
                        "task_id": t.task_id,
                        "title": t.title,
                        **(
                            {
                                "description": self.deps.scrubber.scrub_text(t.description),
                                "priority_lane": t.priority_lane,
                            }
                            if own
                            else {}
                        ),
                        "status": t.status,
                        "git_branch": t.git_branch,
                        "owner_agent_id": t.owner_agent_id,
                        "parent_task_id": t.parent_task_id,
                        "origin_task_id": t.origin_task_id,
                        "acceptance_criteria": t.acceptance_criteria,
                        "base_commit_sha": t.base_commit_sha,
                        "rollback_ref": t.rollback_ref,
                        **task_result_fields(
                            receipt_json=t.merge_receipt_json if t.status == "done" else None,
                            base_commit_sha=t.base_commit_sha,
                            rollback_ref=t.rollback_ref,
                            reverted_at=t.reverted_at,
                        ),
                    },
                    provenance="untrusted_external" if untrusted else "internal_workspace",
                )
            try:
                status = (
                    _TASK_STATUS.validate_python(arguments["status"])
                    if "status" in arguments
                    else None
                )
            except PydanticValidationError as exc:
                raise ValidationError("invalid_task_status", "Invalid task status filter.") from exc
            page = list_tasks(
                ro,
                status=status,
                owner_agent_id=opt_str_arg(arguments, "owner_agent_id"),
                parent_task_id=opt_str_arg(arguments, "parent_task_id"),
                after_cursor=_query_cursor(arguments.get("cursor"), "task"),
                limit=max(1, min(int_arg(arguments, "limit", 50), 200)),
            )
            untrusted = any_task_has_untrusted_external(ro, tuple(t.task_id for t in page.items))
        items: list[JsonValue] = [
            {
                "task_id": t.task_id,
                "title": self.deps.scrubber.scrub_text(t.title),
                "status": t.status,
                "owner_agent_id": t.owner_agent_id,
                "parent_task_id": t.parent_task_id,
            }
            for t in page.items
        ]
        next_cursor = None
        if page.has_more and page.items:
            last = page.items[-1]
            next_cursor = f"{last.created_at}|{last.task_id}"
        return ToolOutcome(
            payload={
                "tasks": items,
                "coverage_complete": page.coverage_complete,
                "next_cursor": next_cursor,
            },
            provenance="untrusted_external" if untrusted else "internal_workspace",
        )


class TaskInputReadTool(BaseCompanyTool):
    """Stream previously delivered incoming trigger inputs for the owning top-level task."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Read one bounded slice of the owning task's delivered trigger input history."""
        assert_workspace_readable(ctx)
        raw_after = arguments.get("after")
        if not isinstance(raw_after, int) or isinstance(raw_after, bool) or raw_after < 0:
            raise ValidationError(
                "invalid_input_cursor", "task_input_read requires non-negative integer after."
            )
        raw_offset = arguments.get("offset", 0)
        if not isinstance(raw_offset, int) or isinstance(raw_offset, bool) or raw_offset < 0:
            raise ValidationError(
                "invalid_input_cursor",
                "task_input_read offset must be a non-negative integer.",
            )
        with self.deps.db.read_conn() as ro, ro.read_snapshot():
            assert_live_session_lease(ro, ctx, clock=self.deps.clock)
            payload = read_task_input(
                ro,
                session_id=ctx.session_id,
                task_id=ctx.task_id,
                agent_id=ctx.agent_id,
                after=raw_after,
                offset=raw_offset,
            )
        return ToolOutcome(payload=payload, provenance="untrusted_external")


class FindingQueryTool(BaseCompanyTool):
    """List bounded, scrubbed open company findings for active top-level task owners."""

    def _preview(self, finding: FindingRecord, source_agent_id: str | None) -> JsonObject:
        scrub = self.deps.scrubber.scrub_text
        title = scrub(finding.title)
        summary = scrub(finding.summary)
        refs = [scrub(ref) for ref in finding.evidence_refs[:2]]
        return {
            "finding_id": finding.finding_id,
            "kind": finding.kind,
            "created_at": finding.created_at,
            "source_agent_id": source_agent_id,
            "source_task_id": finding.source_task_id,
            "title": title[:160],
            "summary": summary[:500],
            "evidence_refs": [ref[:160] for ref in refs],
            "truncated": len(title) > 160
            or len(summary) > 500
            or len(finding.evidence_refs) > 2
            or any(len(ref) > 160 for ref in refs),
        }

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Return a cursor-paginated page of open company findings with honest provenance."""
        with self.deps.db.read_conn() as ro, ro.read_snapshot():
            assert_work_owner(ro, ctx, company_id=self.deps.company_id, clock=self.deps.clock)
            page = list_findings(
                ro,
                status="open",
                after_cursor=_query_cursor(arguments.get("cursor"), "finding"),
                limit=max(1, min(int_arg(arguments, "limit", 10), 10)),
            )
            sessions = tuple(f.source_session_id for f in page.items if f.source_session_id)
            authors: dict[str, str] = {}
            if sessions:
                params = ",".join("?" for _ in sessions)
                rows = ro.fetch_bounded(
                    f"SELECT session_id,agent_id FROM sessions WHERE session_id IN ({params});",
                    sessions,
                    max_rows=len(sessions),
                )
                authors = {str(r["session_id"]): str(r["agent_id"]) for r in rows.items}
            source_tasks = tuple(f.source_task_id for f in page.items if f.source_task_id)
            untrusted = any_task_has_untrusted_external(ro, source_tasks)
        next_cursor = None
        if page.has_more and page.items:
            last = page.items[-1]
            next_cursor = f"{last.created_at}|{last.finding_id}"
        return ToolOutcome(
            payload={
                "open_findings": [
                    self._preview(f, authors.get(f.source_session_id or "")) for f in page.items
                ],
                "coverage_complete": page.coverage_complete,
                "next_cursor": next_cursor,
            },
            provenance="untrusted_external" if untrusted else "internal_workspace",
        )


class TaskCompleteTool(BaseCompanyTool):
    """Run deterministic Server `Merge Gate` to complete the current top-level `Task`."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Validate structured `artifact_refs` and invoke `MergeGateService.run_task_complete`."""
        summary = str_arg(arguments, "summary", "Task completed")
        expected = arguments.get("expected_head_commit_sha")
        if "expected_head_commit_sha" in arguments and (
            not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{40}", expected)
        ):
            raise ValidationError(
                "invalid_expected_head",
                "Use a full lowercase head_commit_sha from workspace_diff or a write.",
            )
        raw_refs = arguments.get("artifact_refs")
        refs: list[ArtifactRef] = []
        if raw_refs is not None:
            if not isinstance(raw_refs, list):
                raise ValidationError(
                    "invalid_artifact_ref",
                    "artifact_refs must be a list of structured ArtifactRef objects.",
                )
            for item in raw_refs:
                if not isinstance(item, dict):
                    raise ValidationError(
                        "invalid_artifact_ref",
                        "Each artifact_ref must be an object with title, kind, and path/blob_id.",
                    )
                try:
                    refs.append(ArtifactRef.model_validate(item))
                except PydanticValidationError as exc:
                    raise ValidationError(
                        "invalid_artifact_ref",
                        f"Malformed artifact_ref: {exc.errors()[0].get('msg', str(exc))}",
                    ) from exc
        outcome = await self.deps.merge_gate.run_task_complete(
            expected_head_commit_sha=expected if isinstance(expected, str) else None,
            task_id=ctx.task_id,
            session_id=ctx.session_id,
            agent_id=ctx.agent_id,
            lease_epoch=ctx.lease_epoch,
            summary=summary,
            artifact_refs=refs,
            trace_id=ctx.trace_id,
            tool_call_id=ctx.tool_call_id,
            cancel_token=ctx.cancel_token,
        )
        if outcome.status in {"merged", "zero_diff"}:
            return ToolOutcome(
                payload={"status": outcome.status, "commit_sha": outcome.commit_sha},
                provenance="internal_workspace",
                status="already_persisted",
                yield_kind="completed",
            )
        if outcome.status in {"gated_proposal", "merge_conflict"}:
            # A submitted merge completes its session. Exhausted conflicts fail
            # theirs, even when they also open a proposal for the task.
            with self.deps.db.read_conn() as ro:
                status = get_session(ro, ctx.session_id).status
            if status in {"completed", "failed"}:
                return ToolOutcome(
                    payload={"status": outcome.status, "proposal_id": outcome.proposal_id},
                    provenance="internal_workspace",
                    status="already_persisted",
                    yield_kind=status,
                    yield_proposal_id=outcome.proposal_id,
                )
        return ToolOutcome(
            payload={"status": outcome.status, "details": json.dumps(outcome.details or {})},
            provenance="internal_workspace",
            status="error",
        )


class TaskCancelTool(BaseCompanyTool):
    """Prune a weak or superseded direct child task via coordinated off-lock cancellation."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Verify ownership & live lease, run `cancel_task_coordinated`, and destroy sandboxes."""
        if ctx.isolation_scope != "standard":
            raise AuthorizationError(
                "task_cancel_scope_denied",
                f"Isolation scope '{ctx.isolation_scope}' cannot cancel tasks.",
            )
        target_id = str_arg(arguments, "task_id").strip()
        if not target_id:
            raise ValidationError("invalid_task_id", "task_cancel requires task_id.")
        with self.deps.db.read_conn() as ro:
            assert_live_session_lease(ro, ctx, clock=self.deps.clock)
            target = get_task(ro, target_id)
            if target.parent_task_id != ctx.task_id:
                raise AuthorizationError(
                    "not_child_task",
                    "Agents may only cancel direct child tasks delegated from their current task.",
                )
        branches: list[str] = []
        sandboxes: list[str] = []
        try:
            cancelled, _ = cancel_task_coordinated(
                self.deps.db,
                company_id=self.deps.company_id,
                git=self.deps.git,
                task_id=target_id,
                actor_type="agent",
                actor_id=ctx.agent_id,
                trace_id=ctx.trace_id,
                clock=self.deps.clock,
                branches_to_delete=branches,
                sandboxes_to_destroy=sandboxes,
                wait_output=WaitOutput(
                    self.deps.config, self.deps.blob_store, self.deps.company_id
                ),
                scrubber=self.deps.scrubber,
                caller_lease_check=lambda tx: assert_live_session_lease(
                    tx, ctx, clock=self.deps.clock
                ),
            )
        finally:
            for branch in dict.fromkeys(branches):
                with contextlib.suppress(SourdoughError, OSError):
                    self.deps.git.delete_branch(self.deps.company_id, branch)
            for sbx_id in dict.fromkeys(sandboxes):
                with contextlib.suppress(SourdoughError, OSError, RuntimeError):
                    await self.deps.sandbox.destroy(sbx_id)
        return ToolOutcome(
            payload={"task_id": cancelled.task_id, "status": cancelled.status},
            provenance="internal_workspace",
        )


class WorkspaceAttestTool(BaseCompanyTool):
    """Record diff-digest-bound peer review attestation (`approved | rejected`)."""

    async def execute(self, ctx: ToolContext, arguments: JsonObject) -> ToolOutcome:
        """Pin target branch SHA off-lock, compute 3-dot diff, and append attestation."""
        assert_workspace_readable(ctx)
        target_task_id = str_arg(arguments, "target_task_id").strip()
        if not target_task_id:
            raise ValidationError("invalid_task_id", "workspace_attest requires target_task_id.")
        with self.deps.db.read_conn() as ro:
            assert_live_session_lease(ro, ctx, clock=self.deps.clock)
            target = get_task(ro, target_task_id)
        reviewed_digest = str_arg(arguments, "reviewed_diff_digest_sha256")
        verified_diff = verify_attestation_candidate_diff(
            self.deps.git,
            company_id=self.deps.company_id,
            target_branch=target.git_branch,
            reviewed_diff_digest_sha256=reviewed_digest,
        )
        raw_outcome = str_arg(arguments, "outcome")
        normalized_outcome = "rejected" if raw_outcome == "changes_requested" else raw_outcome
        with self.deps.db.write_tx() as tx:
            assert_live_session_lease(tx, ctx, clock=self.deps.clock)
            res = record_workspace_attestation(
                tx,
                attester_session_id=ctx.session_id,
                attester_agent_id=ctx.agent_id,
                expected_lease_epoch=ctx.lease_epoch,
                target_task_id=target_task_id,
                verified_diff=verified_diff,
                reviewed_diff_digest_sha256=reviewed_digest,
                outcome=normalized_outcome,
                summary=str_arg(arguments, "summary", ""),
                trace_id=ctx.trace_id,
                clock=self.deps.clock,
            )
        return ToolOutcome(
            payload={"attestation": json.dumps(res)}, provenance="internal_workspace"
        )
