"""L4 deterministic `$0`-LLM server `MergeGateService` (autonomous merge, gated merge, & undo)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sourdough.company.agents import get_agent
from sourdough.company.merge_checks import (
    DiffGateResult,
    MergeGateOutcome,
    evaluate_diff_gates_with_handle,
    find_merge_commit_complete,
    paths_overlap_or_touch_checks,
    validate_artifact_refs,
)
from sourdough.company.merge_gated_fulfillment import (
    GatedMergeFulfiller,
    StandingCheckRunner,
    StandingCheckRunResult,
)
from sourdough.company.merge_settlement import (
    commit_task_done_lease_independent,
    escalate_gated_merge_proposal_in_tx,
    handle_merge_conflict_in_tx,
    restore_workspace_tree,
    undo_task_merge,
)
from sourdough.company.task_control import _resolve_recovered_merge_receipt
from sourdough.company.tasks import TaskRecord, WaitOutput, get_task, require_settled_dependents
from sourdough.foundation.clock import Clock, format_utc
from sourdough.foundation.errors import ConflictError, NotFoundError
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import (
    AgentPolicy,
    ArtifactRef,
    CancellationToken,
    CompanyPolicy,
    MemberRole,
    MergeReceipt,
)
from sourdough.platform.sovereignty import get_company
from sourdough.runtime.continuity_store import record_task_publication_settling
from sourdough.runtime.sessions import append_session_event, get_session
from sourdough.runtime.trigger_inputs import assert_inputs_current

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sourdough.foundation.config import RuntimeConfig
    from sourdough.foundation.ports import BlobStore, GitDiffResult, GitProvider, SandboxProvider
    from sourdough.platform.db.runtime import CompanyDatabase, SqlReadHandle, SqlWriteHandle
    from sourdough.runtime.sessions import SessionRecord


@dataclass(frozen=True, slots=True)
class _TaskDraft:
    """The task head before integration and its normalized contribution."""

    head: str
    digest: str


def _candidate_changed(expected: str, current: str, *, changes: str = "") -> ConflictError:
    recovery = (
        "To keep the earlier files, read them with "
        f"workspace_read(ref='{expected}') and reapply the intended changes. "
        if changes
        else ""
    )
    return ConflictError(
        "task_candidate_changed",
        f"Cannot submit the selected changes from {expected}. The current draft is {current}.",
        remediation=(
            "Submitting the current revision would accept its changes. Inspect workspace_diff. "
            f"{recovery}Verify the resulting draft before submitting it."
        ),
        details={"changes_since_selection": changes} if changes else {},
    )


class MergeGateService:
    """Deterministic `$0`-LLM server Merge Gate, fenced gated-merge fulfillment, and `[Undo]`."""

    def __init__(
        self,
        *,
        company_id: str,
        db: CompanyDatabase,
        git: GitProvider,
        sandbox: SandboxProvider,
        config: RuntimeConfig,
        clock: Clock,
        scrubber: SecretScrubber | None = None,
        blob_store: BlobStore | None = None,
        fulfillment_heartbeat_interval_seconds: float | None = None,
    ) -> None:
        """Initialize Merge Gate service for one mounted company."""
        self._company_id = company_id
        self._db = db
        self._git = git
        self._sandbox = sandbox
        self._config = config
        self._clock = clock
        self._scrubber = scrubber or SecretScrubber()
        self._blob_store = blob_store
        self._wait_output = WaitOutput(config, blob_store, company_id)
        self._check_runner = StandingCheckRunner(
            company_id=company_id,
            db=db,
            git=git,
            sandbox=sandbox,
            config=config,
            clock=clock,
            scrubber=self._scrubber,
        )
        self._fulfiller = GatedMergeFulfiller(
            company_id=company_id,
            db=db,
            git=git,
            check_runner=self._check_runner,
            config=config,
            clock=clock,
            scrubber=self._scrubber,
            blob_store=blob_store,
            fulfillment_heartbeat_interval_seconds=fulfillment_heartbeat_interval_seconds,
        )

    def active_sandbox_ids(self) -> frozenset[str]:
        """Return sandbox IDs currently executing Merge Gate standing checks."""
        return self._check_runner.active_sandbox_ids()

    def cancel_active_checks(self, reason: str = "company_paused") -> tuple[str, ...]:
        """Cancel active standing-check tokens and return check sandbox IDs for teardown."""
        return self._check_runner.cancel_active_checks(reason)

    async def fulfill_approved_gated_merge(
        self,
        *,
        proposal_id: str,
        worker_id: str,
        trace_id: str,
    ) -> str | None:
        """Execute fenced P1 gated-merge fulfillment for an approved `gated_merge` Proposal."""
        return await self._fulfiller.fulfill_approved_gated_merge(
            proposal_id=proposal_id, worker_id=worker_id, trace_id=trace_id
        )

    def undo_task_merge(
        self,
        *,
        task_id: str,
        caller_role: MemberRole,
        caller_step_up_verified: bool,
        member_id: str,
        device_id: str | None,
        reason: str | None,
        trace_id: str,
    ) -> TaskRecord:
        """Authorization-checked, crash-idempotent 1-click `[Undo]`."""
        return undo_task_merge(
            self._db,
            company_id=self._company_id,
            git=self._git,
            task_id=task_id,
            caller_role=caller_role,
            caller_step_up_verified=caller_step_up_verified,
            member_id=member_id,
            device_id=device_id,
            reason=reason,
            trace_id=trace_id,
            clock=self._clock,
        )

    def restore_workspace_tree(
        self,
        *,
        target_commit_sha: str,
        expected_main_sha: str,
        caller_role: MemberRole,
        caller_step_up_verified: bool,
        member_id: str,
        device_id: str | None,
        reason: str,
        trace_id: str,
    ) -> str:
        """`owner`-only step-up non-force atomic CAS restore on `main`."""
        return restore_workspace_tree(
            self._db,
            company_id=self._company_id,
            git=self._git,
            target_commit_sha=target_commit_sha,
            expected_main_sha=expected_main_sha,
            caller_role=caller_role,
            caller_step_up_verified=caller_step_up_verified,
            member_id=member_id,
            device_id=device_id,
            reason=reason,
            trace_id=trace_id,
            clock=self._clock,
        )

    async def _destroy_sandboxes(self, sandbox_ids: Sequence[str]) -> None:
        await self._check_runner.destroy_sandboxes(sandbox_ids)

    @staticmethod
    def _assert_not_cancelled(cancel_token: CancellationToken | None) -> None:
        if cancel_token is not None and cancel_token.is_cancelled:
            raise ConflictError(
                "merge_checks_cancelled",
                cancel_token.reason or "Task completion cancelled before landing.",
            )

    @staticmethod
    def _assert_owning_session_identity(
        handle: SqlReadHandle | SqlWriteHandle,
        *,
        task: TaskRecord,
        session_id: str,
        agent_id: str,
    ) -> SessionRecord:
        ses = get_session(handle, session_id)
        if (
            ses.task_id != task.task_id
            or ses.agent_id != agent_id
            or task.owner_agent_id != agent_id
            or ses.parent_session_id is not None
            or ses.isolation_scope != "standard"
        ):
            raise ConflictError(
                "session_task_mismatch",
                f"Session '{session_id}' is not the owning top-level standard session for "
                f"task '{task.task_id}'.",
            )
        return ses

    def _assert_live_owning_session(
        self,
        handle: SqlReadHandle | SqlWriteHandle,
        *,
        task: TaskRecord,
        session_id: str,
        agent_id: str,
        lease_epoch: int,
    ) -> None:
        ses = self._assert_owning_session_identity(
            handle, task=task, session_id=session_id, agent_id=agent_id
        )
        now_iso = format_utc(self._clock.now_utc())
        if (
            ses.status != "running"
            or ses.lease_epoch != lease_epoch
            or ses.lease_expires_at is None
            or ses.lease_expires_at <= now_iso
        ):
            raise ConflictError(
                "session_lease_lost",
                f"Session '{session_id}' lost or expired lease before task_complete.",
            )

        assert_inputs_current(handle, task.task_id)

    async def _commit_zero_diff(
        self,
        *,
        task: TaskRecord,
        session_id: str,
        agent_id: str,
        lease_epoch: int,
        diff_digest_sha256: str | None,
        artifact_refs: Sequence[ArtifactRef],
        trace_id: str,
        tool_call_id: str | None,
        candidate_sha: str | None,
        cancel_token: CancellationToken | None,
    ) -> MergeGateOutcome:
        self._assert_not_cancelled(cancel_token)
        validate_artifact_refs(
            artifact_refs,
            company_id=self._company_id,
            git=self._git,
            blob_store=self._blob_store,
            commit_sha=task.base_commit_sha,
            candidate_sha=candidate_sha,
        )
        with self._db.read_conn() as ro:
            self._assert_live_owning_session(
                ro, task=task, session_id=session_id, agent_id=agent_id, lease_epoch=lease_epoch
            )
            require_settled_dependents(ro, task.task_id)
        receipt = MergeReceipt(
            checks_executed=0,
            checks_passed=0,
            commit_sha=None,
            diff_digest_sha256=diff_digest_sha256,
            artifact_refs=tuple(artifact_refs),
            coverage_complete=True,
        )
        if self._git.head_sha(self._company_id, task.git_branch) != candidate_sha:
            raise ConflictError(
                "git_cas_conflict", "The task branch changed during zero-diff verification."
            )
        self._assert_not_cancelled(cancel_token)
        _, sandboxes = commit_task_done_lease_independent(
            self._db,
            task=task,
            session_id=session_id,
            agent_id=agent_id,
            commit_sha=None,
            receipt=receipt,
            trace_id=trace_id,
            clock=self._clock,
            expected_lease_epoch=lease_epoch,
            tool_call_id=tool_call_id,
            scrubber=self._scrubber,
            wait_output=self._wait_output,
        )
        await self._destroy_sandboxes(sandboxes)
        if (
            candidate_sha is not None
            and self._git.head_sha(self._company_id, task.git_branch) == candidate_sha
        ):
            self._git.delete_branch(self._company_id, task.git_branch)
        return MergeGateOutcome(status="zero_diff", commit_sha=None, receipt=receipt)

    async def recover_task_completion(
        self, session: SessionRecord, tool_call_id: str, trace_id: str
    ) -> bool:
        """Settle only a proven merge. Never replay the agent's interrupted submission."""
        result = await self._try_converge_already_landed_merge(
            task_id=session.task_id,
            session_id=session.session_id,
            agent_id=session.agent_id,
            recovered=True,
            trace_id=trace_id,
            tool_call_id=tool_call_id,
        )
        return result is not None

    async def _try_converge_already_landed_merge(
        self,
        *,
        task_id: str,
        session_id: str,
        agent_id: str,
        trace_id: str,
        recovered: bool = False,
        tool_call_id: str | None = None,
    ) -> MergeGateOutcome | None:
        # A committed merge survives pause and lease loss. Verify identity before scanning Git.
        with self._db.read_conn() as ro:
            task = get_task(ro, task_id)
            self._assert_owning_session_identity(
                ro, task=task, session_id=session_id, agent_id=agent_id
            )
        already_landed = find_merge_commit_complete(
            self._git, self._company_id, task.task_id, task.base_commit_sha
        )
        if already_landed is None:
            return None
        with self._db.read_conn() as ro:
            receipt = _resolve_recovered_merge_receipt(
                ro,
                task=task,
                landed_sha=already_landed,
                matched_proposal_id=None,
            )
        return await self._finalize_landed_autonomous_merge(
            task=task,
            session_id=session_id,
            agent_id=agent_id,
            landed_sha=already_landed,
            receipt=receipt,
            trace_id=trace_id,
            recovered=recovered,
            tool_call_id=tool_call_id,
        )

    def _changes_since_selection(self, selected: str, current: str) -> str:
        """Preview only a direct comparison. Missing or divergent history needs inspection."""
        try:
            delta = self._git.diff(self._company_id, selected, current)
        except NotFoundError, ConflictError:
            return ""
        # A three-dot diff compares the two drafts only when the selection is an ancestor.
        if delta.merge_base_sha != selected:
            return ""
        text = delta.unified_diff
        return text if len(text) <= 2048 else text[:2048] + "\n[truncated]"

    async def _prepare_submission(
        self,
        *,
        task: TaskRecord,
        expected_head_commit_sha: str | None,
        session_id: str,
        agent_id: str,
        lease_epoch: int,
        artifact_refs: Sequence[ArtifactRef],
        trace_id: str,
        tool_call_id: str | None = None,
        cancel_token: CancellationToken | None = None,
    ) -> MergeGateOutcome | _TaskDraft:
        self._assert_not_cancelled(cancel_token)
        branch_head = self._git.head_sha(self._company_id, task.git_branch)
        current = branch_head or task.base_commit_sha
        if expected_head_commit_sha is not None and expected_head_commit_sha != current:
            changes = self._changes_since_selection(expected_head_commit_sha, current)
            raise _candidate_changed(expected_head_commit_sha, current, changes=changes)
        digest = None
        if branch_head is not None:
            diff = self._git.diff(self._company_id, "main", branch_head)
            digest = diff.diff_digest_sha256
            if diff.entries:
                return _TaskDraft(branch_head, digest)
        return await self._commit_zero_diff(
            task=task,
            session_id=session_id,
            agent_id=agent_id,
            lease_epoch=lease_epoch,
            diff_digest_sha256=digest,
            artifact_refs=artifact_refs,
            trace_id=trace_id,
            tool_call_id=tool_call_id,
            candidate_sha=branch_head,
            cancel_token=cancel_token,
        )

    def _check_selected_draft(
        self, selected: _TaskDraft, candidate: GitDiffResult, artifacts: Sequence[ArtifactRef]
    ) -> None:
        """Allow concurrent main changes while preserving the selected contribution."""
        if selected.digest != candidate.diff_digest_sha256:
            raise _candidate_changed(selected.head, candidate.head_ref)
        if selected.head == candidate.head_ref or not artifacts:
            return
        # The digest already covers declared files that were edited by this draft.
        paths = {ref.path for ref in artifacts if ref.path is not None}
        paths.difference_update(candidate.changed_paths)
        if paths:
            before = self._git.tree_manifest(self._company_id, selected.head)
            after = self._git.tree_manifest(self._company_id, candidate.head_ref)
            if [e for e in before if e.path in paths] != [e for e in after if e.path in paths]:
                raise _candidate_changed(selected.head, candidate.head_ref)

    def _reject_diff_gate_failures(
        self,
        *,
        gate_eval: DiffGateResult,
        diff_digest_sha256: str,
    ) -> MergeGateOutcome | None:
        if gate_eval.denied_paths:
            return MergeGateOutcome(
                status="check_failed",
                details={"reason": "hard_denied_path", "paths": list(gate_eval.denied_paths)},
            )
        if gate_eval.skill_errors:
            return MergeGateOutcome(
                status="check_failed",
                details={"reason": "invalid_skill_schema", "errors": list(gate_eval.skill_errors)},
            )
        if gate_eval.needs_peer_review and gate_eval.peer_attestation is None:
            return MergeGateOutcome(
                status="review_required",
                details={
                    "reason": "non_author_peer_review_required",
                    "diff_digest_sha256": diff_digest_sha256,
                    "paths": list(gate_eval.peer_review_paths),
                },
            )
        return None

    def _preflight_task_complete_read(
        self,
        *,
        task_id: str,
        session_id: str,
        agent_id: str,
        lease_epoch: int,
    ) -> tuple[TaskRecord, str, str, str | None, AgentPolicy, CompanyPolicy]:
        with self._db.read_conn() as ro:
            company = get_company(ro)
            if company.status != "active" or company.paused:
                raise ConflictError("company_paused", "Company paused before task_complete.")
            task = get_task(ro, task_id)
            self._assert_live_owning_session(
                ro, task=task, session_id=session_id, agent_id=agent_id, lease_epoch=lease_epoch
            )
            agent = get_agent(ro, agent_id)
            if agent.status != "active":
                raise ConflictError("agent_not_active", f"Agent '{agent.slug}' is not active.")
            require_settled_dependents(ro, task_id)
            return (
                task,
                agent.name,
                agent.slug,
                agent.sandbox_image,
                agent.policy,
                company.policy,
            )

    @staticmethod
    def _standing_check_failure_outcome(
        check_res: StandingCheckRunResult,
        *,
        checked_head: str,
    ) -> MergeGateOutcome | None:
        if check_res.was_cancelled:
            raise ConflictError(
                "merge_checks_cancelled", check_res.failed_check or "Standing checks yielded."
            )
        if check_res.budget_outcome is not None:
            return MergeGateOutcome(
                status="budget_deferred",
                details={
                    "reason": check_res.budget_outcome.kind,
                    "check": check_res.failed_check,
                    "remaining_micros": check_res.budget_outcome.remaining_micros,
                    "defer_until_utc": check_res.budget_outcome.defer_until_utc,
                },
            )
        if check_res.failed_check is not None:
            return MergeGateOutcome(
                status="check_failed",
                details={
                    "reason": "standing_check_failed",
                    "check": check_res.failed_check,
                    "checked_head_commit_sha": checked_head,
                },
            )
        return None

    async def _finalize_landed_autonomous_merge(
        self,
        *,
        task: TaskRecord,
        session_id: str,
        agent_id: str,
        landed_sha: str,
        receipt: MergeReceipt,
        trace_id: str,
        recovered: bool = False,
        tool_call_id: str | None,
    ) -> MergeGateOutcome:
        final_receipt = receipt.model_copy(update={"commit_sha": landed_sha})
        _, done_sandboxes = commit_task_done_lease_independent(
            self._db,
            task=task,
            session_id=session_id,
            agent_id=agent_id,
            commit_sha=landed_sha,
            receipt=final_receipt,
            trace_id=trace_id,
            clock=self._clock,
            recovered=recovered,
            tool_call_id=tool_call_id,
            scrubber=self._scrubber,
            wait_output=self._wait_output,
        )
        await self._destroy_sandboxes(done_sandboxes)
        self._git.delete_branch(self._company_id, task.git_branch)
        return MergeGateOutcome(status="merged", commit_sha=landed_sha, receipt=final_receipt)

    async def _rebase_for_autonomous_round(
        self,
        *,
        task: TaskRecord,
        session_id: str,
        agent_id: str,
        agent_name: str,
        agent_slug: str,
        lease_epoch: int,
        pinned_main: str,
        branch_head: str,
        trace_id: str,
        tool_call_id: str | None,
    ) -> tuple[str | None, MergeGateOutcome | None]:
        """Rebase `pinned_main` onto task branch; return `(candidate_sha, conflict_outcome)`."""
        try:
            rebase_res = self._git.merge_into_branch(
                self._company_id,
                pinned_main,
                task.git_branch,
                branch_head,
                author_name=agent_name,
                author_email=f"{agent_slug}@sourdough.local",
            )
        except ConflictError as exc:
            if exc.code == "git_cas_conflict":
                return None, None
            raise
        if rebase_res.has_conflicts:
            with self._db.write_tx() as tx:
                self._assert_live_owning_session(
                    tx, task=task, session_id=session_id, agent_id=agent_id, lease_epoch=lease_epoch
                )
                outcome, sandboxes = handle_merge_conflict_in_tx(
                    tx,
                    task_id=task.task_id,
                    session_id=session_id,
                    lease_epoch=lease_epoch,
                    conflicting_paths=rebase_res.conflicting_paths,
                    tool_call_id=tool_call_id,
                    config=self._config,
                    trace_id=trace_id,
                    clock=self._clock,
                    wait_output=self._wait_output,
                    scrubber=self._scrubber,
                )
            await self._destroy_sandboxes(sandboxes)
            return None, outcome
        return rebase_res.merged_commit_sha or branch_head, None

    async def _attempt_autonomous_merge_round(
        self,
        *,
        task: TaskRecord,
        selected: _TaskDraft | None,
        session_id: str,
        agent_id: str,
        agent_name: str,
        agent_slug: str,
        agent_sbx_img: str | None,
        agent_pol: AgentPolicy,
        comp_pol: CompanyPolicy,
        lease_epoch: int,
        branch_head: str,
        summary: str,
        artifact_refs: Sequence[ArtifactRef],
        trace_id: str,
        tool_call_id: str | None,
        cancel_token: CancellationToken | None,
        remaining_cas: int,
    ) -> tuple[MergeGateOutcome | None, int]:
        """Run one pinned-candidate verify + CAS landing round; `(None, used)` means retry."""
        self._assert_not_cancelled(cancel_token)
        pinned_main = self._git.head_sha(self._company_id, "main") or task.base_commit_sha
        candidate_sha, conflict_out = await self._rebase_for_autonomous_round(
            task=task,
            session_id=session_id,
            agent_id=agent_id,
            agent_name=agent_name,
            agent_slug=agent_slug,
            lease_epoch=lease_epoch,
            pinned_main=pinned_main,
            branch_head=branch_head,
            trace_id=trace_id,
            tool_call_id=tool_call_id,
        )
        if candidate_sha is None:
            return conflict_out, 1
        diff = self._git.diff(self._company_id, pinned_main, candidate_sha)
        if selected is not None:
            self._check_selected_draft(selected, diff, artifact_refs)
        if not diff.entries:
            zero_out = await self._commit_zero_diff(
                task=task,
                session_id=session_id,
                agent_id=agent_id,
                lease_epoch=lease_epoch,
                diff_digest_sha256=diff.diff_digest_sha256,
                artifact_refs=artifact_refs,
                trace_id=trace_id,
                tool_call_id=tool_call_id,
                candidate_sha=candidate_sha,
                cancel_token=cancel_token,
            )
            return zero_out, 1

        with self._db.read_conn() as ro:
            gate_eval = evaluate_diff_gates_with_handle(
                ro,
                company_id=self._company_id,
                git=self._git,
                task=task,
                agent_slug=agent_slug,
                company_policy=comp_pol,
                agent_policy=agent_pol,
                diff=diff,
                candidate_ref=candidate_sha,
            )
        early_reject = self._reject_diff_gate_failures(
            gate_eval=gate_eval, diff_digest_sha256=diff.diff_digest_sha256
        )
        if early_reject is not None:
            return early_reject, 1

        check_res = await self._check_runner.run_standing_checks(
            pinned_main_sha=pinned_main,
            branch_ref=candidate_sha,
            changed_paths=diff.changed_paths,
            sandbox_image=agent_sbx_img or comp_pol.default_sandbox_image,
            task_id=task.task_id,
            session_id=session_id,
            agent_id=agent_id,
            company_policy=comp_pol,
            agent_policy=agent_pol,
            trace_id=trace_id,
            cancel_token=cancel_token,
            bypass_operating_budget=False,
        )
        check_fail = self._standing_check_failure_outcome(check_res, checked_head=candidate_sha)
        if check_fail is not None:
            return check_fail, 1

        self._assert_not_cancelled(cancel_token)
        artifact_paths = validate_artifact_refs(
            artifact_refs,
            company_id=self._company_id,
            git=self._git,
            blob_store=self._blob_store,
            commit_sha=candidate_sha,
        )
        self._assert_not_cancelled(cancel_token)
        if self._git.head_sha(self._company_id, task.git_branch) != candidate_sha:
            return None, 1
        post_check_outcome, receipt, escalated_sandboxes = self._admit_post_check_merge_or_escalate(
            task=task,
            session_id=session_id,
            agent_id=agent_id,
            lease_epoch=lease_epoch,
            base_main_sha=pinned_main,
            head_commit_sha=candidate_sha,
            diff=diff,
            checks_run=check_res.checks_run,
            checks_passed=check_res.checks_passed,
            artifact_refs=artifact_refs,
            summary=summary or f"Merge gated changes for '{task.title}'",
            trace_id=trace_id,
            tool_call_id=tool_call_id,
        )
        if escalated_sandboxes:
            await self._destroy_sandboxes(escalated_sandboxes)
        if post_check_outcome is not None:
            return post_check_outcome, 1

        landed_sha, used = self._cas_merge_pinned_candidate(
            task=task,
            session_id=session_id,
            agent_id=agent_id,
            agent_name=agent_name,
            agent_slug=agent_slug,
            lease_epoch=lease_epoch,
            expected_main_sha=pinned_main,
            candidate_sha=candidate_sha,
            diff=diff,
            artifact_paths=artifact_paths,
            watched_globs=check_res.watched_globs,
            has_global_checks=check_res.has_global,
            message=f"Task {task.task_id}: {task.title}",
            cancel_token=cancel_token,
            remaining_attempts=remaining_cas,
        )
        if landed_sha is None:
            return None, used
        outcome = await self._finalize_landed_autonomous_merge(
            task=task,
            session_id=session_id,
            agent_id=agent_id,
            landed_sha=landed_sha,
            receipt=receipt,
            trace_id=trace_id,
            tool_call_id=tool_call_id,
        )
        return outcome, used

    async def run_task_complete(
        self,
        *,
        task_id: str,
        session_id: str,
        agent_id: str,
        lease_epoch: int,
        summary: str,
        expected_head_commit_sha: str | None = None,
        artifact_refs: Sequence[ArtifactRef] = (),
        trace_id: str,
        tool_call_id: str | None = None,
        cancel_token: CancellationToken | None = None,
    ) -> MergeGateOutcome:
        """Execute unified Merge Gate inside `task_complete`."""
        converged = await self._try_converge_already_landed_merge(
            task_id=task_id,
            session_id=session_id,
            agent_id=agent_id,
            trace_id=trace_id,
            tool_call_id=tool_call_id,
        )
        if converged is not None:
            return converged

        task, agent_name, agent_slug, agent_sbx_img, agent_pol, comp_pol = (
            self._preflight_task_complete_read(
                task_id=task_id,
                session_id=session_id,
                agent_id=agent_id,
                lease_epoch=lease_epoch,
            )
        )
        draft = await self._prepare_submission(
            task=task,
            expected_head_commit_sha=expected_head_commit_sha,
            session_id=session_id,
            agent_id=agent_id,
            lease_epoch=lease_epoch,
            artifact_refs=artifact_refs,
            trace_id=trace_id,
            tool_call_id=tool_call_id,
            cancel_token=cancel_token,
        )
        if isinstance(draft, MergeGateOutcome):
            return draft

        remaining_cas = max(1, self._config.max_cas_retries)
        selected = draft if expected_head_commit_sha is not None else None
        cur_branch_head: str | None = draft.head
        while remaining_cas > 0:
            if cur_branch_head is None:
                if selected is not None:
                    raise _candidate_changed(selected.head, task.base_commit_sha)
                return await self._commit_zero_diff(
                    task=task,
                    session_id=session_id,
                    agent_id=agent_id,
                    lease_epoch=lease_epoch,
                    diff_digest_sha256=None,
                    artifact_refs=artifact_refs,
                    trace_id=trace_id,
                    tool_call_id=tool_call_id,
                    candidate_sha=None,
                    cancel_token=cancel_token,
                )
            outcome, used = await self._attempt_autonomous_merge_round(
                task=task,
                selected=selected,
                session_id=session_id,
                agent_id=agent_id,
                agent_name=agent_name,
                agent_slug=agent_slug,
                agent_sbx_img=agent_sbx_img,
                agent_pol=agent_pol,
                comp_pol=comp_pol,
                lease_epoch=lease_epoch,
                branch_head=cur_branch_head,
                summary=summary,
                artifact_refs=artifact_refs,
                trace_id=trace_id,
                tool_call_id=tool_call_id,
                cancel_token=cancel_token,
                remaining_cas=remaining_cas,
            )
            remaining_cas -= max(1, used)
            if outcome is not None:
                return outcome
            cur_branch_head = self._git.head_sha(self._company_id, task.git_branch)

        raise ConflictError(
            "merge_cas_retries_exhausted", "Exceeded max_cas_retries merging to main."
        )

    def _admit_post_check_merge_or_escalate(
        self,
        *,
        task: TaskRecord,
        session_id: str,
        agent_id: str,
        lease_epoch: int,
        base_main_sha: str,
        head_commit_sha: str,
        diff: GitDiffResult,
        checks_run: int,
        checks_passed: int,
        artifact_refs: Sequence[ArtifactRef],
        summary: str,
        trace_id: str,
        tool_call_id: str | None,
    ) -> tuple[MergeGateOutcome | None, MergeReceipt, tuple[str, ...]]:
        with self._db.write_tx() as tx:
            live_comp = get_company(tx)
            if live_comp.status != "active" or live_comp.paused:
                raise ConflictError("company_paused", "Company paused before merge.")
            live_task = get_task(tx, task.task_id)
            if live_task.status in {"done", "cancelled"}:
                raise ConflictError("task_terminal", f"Task '{task.task_id}' is terminal.")
            self._assert_live_owning_session(
                tx,
                task=live_task,
                session_id=session_id,
                agent_id=agent_id,
                lease_epoch=lease_epoch,
            )
            live_agent = get_agent(tx, agent_id)
            if live_agent.status != "active":
                raise ConflictError("agent_not_active", f"Agent '{live_agent.slug}' is not active.")
            require_settled_dependents(tx, live_task.task_id)
            live_gate = evaluate_diff_gates_with_handle(
                tx,
                company_id=self._company_id,
                git=self._git,
                task=live_task,
                agent_slug=live_agent.slug,
                company_policy=live_comp.policy,
                agent_policy=live_agent.policy,
                diff=diff,
                candidate_ref=head_commit_sha,
            )
            receipt = MergeReceipt(
                checks_executed=checks_run,
                checks_passed=checks_passed,
                commit_sha=None,
                diff_digest_sha256=diff.diff_digest_sha256,
                attestation_ref=(
                    str(live_gate.peer_attestation["session_id"])
                    if live_gate.peer_attestation is not None
                    else None
                ),
                artifact_refs=tuple(artifact_refs),
                coverage_complete=True,
            )
            rejected = self._reject_diff_gate_failures(
                gate_eval=live_gate, diff_digest_sha256=diff.diff_digest_sha256
            )
            if rejected is not None:
                return rejected, receipt, ()
            if live_gate.needs_owner_proposal:
                prop_id, sandboxes = escalate_gated_merge_proposal_in_tx(
                    tx,
                    task=live_task,
                    session_id=session_id,
                    lease_epoch=lease_epoch,
                    base_main_sha=base_main_sha,
                    head_commit_sha=head_commit_sha,
                    diff=diff,
                    receipt=receipt,
                    summary=summary,
                    trace_id=trace_id,
                    clock=self._clock,
                    tool_call_id=tool_call_id,
                    scrubber=self._scrubber,
                )
                return (
                    MergeGateOutcome(status="gated_proposal", proposal_id=prop_id, receipt=receipt),
                    receipt,
                    sandboxes,
                )
            ev = append_session_event(
                tx,
                session_id=session_id,
                event_type="merge_gate_receipt",
                provenance="internal_workspace",
                payload={
                    "merge_id": live_task.task_id,
                    "tool_call_id": tool_call_id,
                    "receipt": json.loads(receipt.model_dump_json()),
                },
                clock=self._clock,
                expected_lease_epoch=lease_epoch,
                require_running=True,
            )
            record_task_publication_settling(
                tx,
                task_id=live_task.task_id,
                session_id=session_id,
                tool_call_id=tool_call_id or f"merge:{ev.event_seq}",
                receipt_event_seq=ev.event_seq,
                submitted_title=live_task.title,
                submitted_description=live_task.description,
                submitted_priority_lane=live_task.priority_lane,
                clock=self._clock,
            )
            return None, receipt, ()

    def _assert_live_autonomous_merge_allowed(
        self,
        handle: SqlReadHandle | SqlWriteHandle,
        *,
        task: TaskRecord,
        session_id: str,
        agent_id: str,
        lease_epoch: int,
        candidate_sha: str,
        diff: GitDiffResult,
    ) -> None:
        comp = get_company(handle)
        if comp.status != "active" or comp.paused:
            raise ConflictError("company_paused", "Company paused before merge.")
        live_task = get_task(handle, task.task_id)
        if live_task.status in {"done", "cancelled"}:
            raise ConflictError("task_terminal", f"Task '{task.task_id}' is terminal.")
        self._assert_live_owning_session(
            handle,
            task=live_task,
            session_id=session_id,
            agent_id=agent_id,
            lease_epoch=lease_epoch,
        )
        live_agent = get_agent(handle, live_task.owner_agent_id)
        if live_agent.status != "active":
            raise ConflictError("agent_not_active", f"Agent '{live_agent.slug}' is not active.")
        require_settled_dependents(handle, live_task.task_id)
        live_gate = evaluate_diff_gates_with_handle(
            handle,
            company_id=self._company_id,
            git=self._git,
            task=live_task,
            agent_slug=live_agent.slug,
            company_policy=comp.policy,
            agent_policy=live_agent.policy,
            diff=diff,
            candidate_ref=candidate_sha,
        )
        if (
            live_gate.denied_paths
            or live_gate.skill_errors
            or live_gate.needs_owner_proposal
            or (live_gate.needs_peer_review and live_gate.peer_attestation is None)
        ):
            raise ConflictError(
                "merge_policy_changed",
                "Live company or agent path policy no longer permits autonomous merge.",
            )

    def _cas_merge_pinned_candidate(
        self,
        *,
        task: TaskRecord,
        session_id: str,
        agent_id: str,
        agent_name: str,
        agent_slug: str,
        lease_epoch: int,
        expected_main_sha: str,
        candidate_sha: str,
        diff: GitDiffResult,
        artifact_paths: tuple[str, ...],
        watched_globs: Sequence[str],
        has_global_checks: bool,
        message: str,
        cancel_token: CancellationToken | None,
        remaining_attempts: int,
    ) -> tuple[str | None, int]:
        """Land exact `candidate_sha`; return `(sha, used)` or `(None, used)` to re-verify."""
        cur_expected = expected_main_sha
        attempts_used = 0
        while attempts_used < remaining_attempts:
            self._assert_not_cancelled(cancel_token)
            if self._git.head_sha(self._company_id, task.git_branch) != candidate_sha:
                return None, max(1, attempts_used)
            with self._db.read_conn() as ro:
                self._assert_live_autonomous_merge_allowed(
                    ro,
                    task=task,
                    session_id=session_id,
                    agent_id=agent_id,
                    lease_epoch=lease_epoch,
                    candidate_sha=candidate_sha,
                    diff=diff,
                )
            attempts_used += 1
            try:
                sha = self._git.merge_branch(
                    self._company_id,
                    candidate_sha,
                    cur_expected,
                    task.task_id,
                    author_name=agent_name,
                    author_email=f"{agent_slug}@sourdough.local",
                    message=message,
                )
            except ConflictError as exc:
                if exc.code == "merge_conflict":
                    return None, attempts_used
                if exc.code != "git_cas_conflict":
                    raise
                new_main = self._git.head_sha(self._company_id, "main")
                if new_main is None:
                    raise
                intervening = self._git.diff(self._company_id, cur_expected, new_main)
                if paths_overlap_or_touch_checks(
                    intervening.changed_paths,
                    (*diff.changed_paths, *artifact_paths),
                    watched_globs,
                    has_global_checks=has_global_checks,
                ):
                    return None, attempts_used
                cur_expected = new_main
            else:
                return sha, attempts_used
        return None, attempts_used
