"""Atomic Deliverable Publish Coordinator (ADR-39, REQ-SYS-13): SoD + merge-before-done."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sourdough.company.access.service import is_board_actor
from sourdough.company.collab.publish_verify import (
    VerificationGateContext,
    enforce_plane1_verification_gate,
)
from sourdough.company.collab.work_board import UpdateWorkInput, WorkBoardService
from sourdough.company.collab.work_events import clean_agent_id
from sourdough.company.events.causal import next_causal_fields
from sourdough.company.executive import resolve_active_executive_targets
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import EventEnvelope, EventTransport
from sourdough.foundation.contracts.repos import BranchVerifier, PublishRequest, RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import WorkItemRecord, WorkStatus
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    is_board_principal,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PolicyDeniedError,
    PreconditionFailedError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.foundation.protected_paths import (
    PROTECTED_PATHS_CONFIG_FILE,
    enforce_protected_paths_on_merge,
)
from sourdough.foundation.telemetry import get_logger
from sourdough.foundation.work_branches import normalize_work_branch, work_branch_aliases

_log = get_logger("sourdough.publish")


@dataclass(frozen=True, slots=True)
class PublishResult:
    """Typed result returned by PublishCoordinator.publish() (REQ-REF-13)."""

    status: str
    branch: str
    base_branch: str
    commit_sha: str | None = None
    pr_url: str | None = None
    changed_files: tuple[str, ...] = ()
    work_id: str | None = None
    work_status: WorkStatus | None = None
    work_version: int | None = None
    unblocked_work_ids: tuple[str, ...] = ()

    def to_action_data(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "branch": self.branch,
            "base_branch": self.base_branch,
            "commit_sha": self.commit_sha,
            "pr_url": self.pr_url,
            "changed_files": list(self.changed_files),
        }
        if self.work_id is not None:
            out["work_id"] = self.work_id
        if self.work_status is not None:
            out["work_status"] = self.work_status
        if self.work_version is not None:
            out["work_version"] = self.work_version
        if self.unblocked_work_ids or (self.status == "merged" and self.work_status == "done"):
            out["unblocked_work_ids"] = list(self.unblocked_work_ids)
        return out


@dataclass(frozen=True, slots=True)
class PublishFlowInput:
    """Normalized request handled by PublishCoordinator for both company.publish & Board Approve."""

    mode: Literal["propose", "merge"]
    branch: str
    actor_id: str
    title: str = ""
    body: str = ""
    work_id: str | None = None
    dry_run: bool = False
    complete_work: bool = False
    expected_work_version: int | None = None
    trigger_loop_depth: int = 0
    correlation_id: str = ""
    causation_id: str | None = None


def _branch_owner_actor(branch: str) -> str:
    parts = branch.strip().split("/")
    return f"agent:{parts[1]}" if len(parts) >= 2 and parts[0] == "work" else ""


def _enforce_independent_reviewer_sod(
    *,
    branch: str,
    actor_id: str,
    is_board: bool,
    associated: list[WorkItemRecord],
    admin_ids: Sequence[str] | None = None,
) -> None:
    """Fail-closed Separation of Duties across EVERY non-cancelled WorkItem linked to branch."""
    if is_board:
        return
    actor_norm = clean_agent_id(actor_id)
    owner_actor = _branch_owner_actor(branch)
    for item in associated:
        reviewer_raw = (item.reviewer_id or "").strip()
        if not reviewer_raw:
            continue
        assignee_norm = clean_agent_id(item.assignee_id)
        reviewer_norm = clean_agent_id(reviewer_raw)
        if reviewer_norm == assignee_norm:
            continue
        if actor_id == owner_actor or (assignee_norm and actor_norm == assignee_norm):
            raise PolicyDeniedError(
                f"Self-merge is prohibited on peer-reviewed work item '{item.work_id}' "
                f"(designated reviewer: '{reviewer_raw}').",
                hint=f"Request '{reviewer_raw}' or Board to run company.publish(mode='merge').",
            )
        if is_board_principal(reviewer_raw, admin_ids) or actor_norm != reviewer_norm:
            raise PolicyDeniedError(
                f"Only designated reviewer '{reviewer_raw}' or Board may merge branch '{branch}' "
                f"for work item '{item.work_id}'.",
                hint=f"Ask '{reviewer_raw}' or Board to review and merge this deliverable.",
            )


class PublishCoordinator:
    """Single atomic server-side path for company.publish and Board Approve & Merge (ADR-39)."""

    def __init__(
        self,
        *,
        state: StateStore,
        config_provider: Callable[[], RuntimeConfig],
        repo: RepoStore,
        work_board: WorkBoardService,
        transport: EventTransport | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._state = state
        self._config_provider = config_provider
        self._repo = repo
        self._work_board = work_board
        self._transport = transport
        self._clock: Clock = clock or SystemClock()
        self._ids: IdGenerator = UuidIdGenerator()
        self._branch_verifier: BranchVerifier | None = None

    def set_branch_verifier(self, verifier: BranchVerifier | None) -> None:
        """Attach optional Plane 1 isolated branch verifier for merge verification gates."""
        self._branch_verifier = verifier

    async def _submit_branch_for_review(self, req: PublishFlowInput) -> WorkItemRecord:
        assert req.work_id is not None
        with self._state.begin_read() as ro:
            item = ro.collab.get_work_item(req.work_id)
        if item is None:
            raise NotFoundError(f"Work item '{req.work_id}' not found.")
        links: list[str] = json.loads(item.links_json or "[]")
        normalized = {
            normalize_work_branch(str(x)) or str(x).strip().removeprefix("branch:") for x in links
        }
        if req.branch not in normalized:
            links.append(req.branch)
        next_status: WorkStatus | None = (
            "in_review" if item.status in {"open", "in_progress"} else None
        )
        saved, _ = await self._work_board.update_item(
            UpdateWorkInput(
                work_id=item.work_id,
                expected_version=item.version,
                actor_id=req.actor_id,
                status=next_status,
                links=tuple(links),
                trigger_loop_depth=req.trigger_loop_depth,
                correlation_id=req.correlation_id,
                causation_id=req.causation_id,
            )
        )
        return saved

    def _validate_merge_preconditions(
        self, req: PublishFlowInput
    ) -> tuple[WorkItemRecord | None, list[WorkItemRecord]]:
        cfg = self._config_provider()
        is_board = is_board_actor(req.actor_id, cfg)
        if req.complete_work and not req.work_id:
            raise ValidationFailedError(
                "company.publish with complete_work=true requires 'work_id'."
            )
        with self._state.begin_read() as ro:
            associated = list(ro.collab.find_work_items_by_branch(req.branch))
            target: WorkItemRecord | None = None
            if req.work_id:
                target = ro.collab.get_work_item(req.work_id)
                if target is None:
                    raise NotFoundError(f"Work item '{req.work_id}' not found.")
                if req.branch not in work_branch_aliases(target.links_json, target.assignee_id):
                    raise PreconditionFailedError(
                        f"Branch '{req.branch}' is not linked to work item '{req.work_id}'.",
                        hint=(
                            f"Run company.publish(mode='propose', branch='{req.branch}', "
                            f"work_id='{req.work_id}') or link it on the work item first."
                        ),
                    )
                if target.work_id not in {w.work_id for w in associated}:
                    associated.append(target)
                if (
                    req.complete_work
                    and req.expected_work_version is not None
                    and target.version != req.expected_work_version
                ):
                    raise VersionConflictError(
                        f"Work item '{req.work_id}' version mismatch: "
                        f"expected {req.expected_work_version}, current {target.version}.",
                        hint=(
                            f"Call work.get for '{req.work_id}' to refresh version before merging."
                        ),
                    )
        _enforce_independent_reviewer_sod(
            branch=req.branch,
            actor_id=req.actor_id,
            is_board=is_board,
            associated=associated,
            admin_ids=cfg.company.admin_ids,
        )
        if not is_board:
            preview = self._repo.publish_change(
                PublishRequest(
                    mode="propose",
                    branch=req.branch,
                    actor_id=req.actor_id,
                    dry_run=True,
                    is_board_actor=False,
                )
            )
            try:
                raw_prot: bytes | None = self._repo.read_file(
                    PROTECTED_PATHS_CONFIG_FILE, ref=cfg.repo.default_branch
                )
            except NotFoundError:
                raw_prot = None
            enforce_protected_paths_on_merge(preview.changed_files, raw_prot, is_board=False)
        return target, associated

    async def publish(self, req: PublishFlowInput) -> PublishResult:
        """Validate SoD & work links, run RepoStore.publish_change, and transition linked work."""
        target_work: WorkItemRecord | None = None
        cfg = self._config_provider()
        is_board = is_board_actor(req.actor_id, cfg)
        verified_head_sha: str | None = None
        if req.mode == "merge":
            target_work, _ = self._validate_merge_preconditions(req)
            if not req.dry_run:
                preview = self._repo.publish_change(
                    PublishRequest(
                        mode="propose",
                        branch=req.branch,
                        actor_id=req.actor_id,
                        dry_run=True,
                        is_board_actor=is_board,
                    )
                )
                verified_head_sha = await enforce_plane1_verification_gate(
                    VerificationGateContext(
                        state=self._state,
                        repo=self._repo,
                        default_branch=cfg.repo.default_branch,
                        branch=req.branch,
                        work_id=req.work_id,
                        changed_files=preview.changed_files,
                        now_ns=self._clock.now_ns(),
                        branch_verifier=self._branch_verifier,
                        head_sha=preview.commit_sha,
                    )
                )

        res = self._repo.publish_change(
            PublishRequest(
                mode=req.mode,
                branch=req.branch,
                actor_id=req.actor_id,
                title=req.title,
                body=req.body,
                work_id=req.work_id,
                dry_run=req.dry_run,
                complete_work=req.complete_work,
                expected_work_version=req.expected_work_version,
                is_board_actor=is_board,
                expected_head_sha=verified_head_sha,
            )
        )
        work_id: str | None = None
        work_status: WorkStatus | None = None
        work_version: int | None = None
        unblocked: tuple[str, ...] = ()
        if req.mode == "propose" and req.work_id and not req.dry_run:
            proposed_work = await self._submit_branch_for_review(req)
            work_id = proposed_work.work_id
            work_status = proposed_work.status
            work_version = proposed_work.version

        if res.status == "merged":
            await self._emit_published(
                req, res.branch, res.base_branch, res.commit_sha, res.changed_files
            )
            if req.complete_work and target_work is not None and not req.dry_run:
                saved, unblocked = await self._complete_merged_work(
                    req, target_work, commit_sha=res.commit_sha
                )
                work_id = saved.work_id
                work_status = saved.status
                work_version = saved.version
        return PublishResult(
            status=res.status,
            branch=res.branch,
            base_branch=res.base_branch,
            commit_sha=res.commit_sha,
            pr_url=res.pr_url,
            changed_files=tuple(res.changed_files),
            work_id=work_id,
            work_status=work_status,
            work_version=work_version,
            unblocked_work_ids=unblocked,
        )

    async def _complete_merged_work(
        self,
        req: PublishFlowInput,
        target_work: WorkItemRecord,
        *,
        commit_sha: str | None,
    ) -> tuple[WorkItemRecord, tuple[str, ...]]:
        """Transition already-merged work to done with bounded CAS retries on version drift."""
        current = target_work
        expected_ver = req.expected_work_version or current.version
        for attempt in range(3):
            links: list[str] = json.loads(current.links_json or "[]")
            if commit_sha and f"commit:{commit_sha}" not in links:
                links.append(f"commit:{commit_sha}")
            try:
                return await self._work_board.update_item(
                    UpdateWorkInput(
                        work_id=current.work_id,
                        expected_version=expected_ver,
                        actor_id=req.actor_id,
                        status="done",
                        links=tuple(links),
                        trigger_loop_depth=req.trigger_loop_depth,
                        correlation_id=req.correlation_id,
                        causation_id=req.causation_id,
                    )
                )
            except VersionConflictError:
                if attempt >= 2:
                    raise
                with self._state.begin_read() as ro:
                    refreshed = ro.collab.get_work_item(current.work_id)
                if refreshed is None:
                    raise NotFoundError(f"Work item '{current.work_id}' not found.") from None
                if refreshed.status == "done":
                    return refreshed, ()
                current = refreshed
                expected_ver = refreshed.version
        raise AssertionError("unreachable")  # pragma: no cover

    async def _emit_published(
        self,
        req: PublishFlowInput,
        branch: str,
        base_branch: str,
        commit_sha: str | None,
        changed_files: tuple[str, ...],
    ) -> None:
        if self._transport is None:
            return
        ev_id = self._ids.new_id("ev")
        depth, corr, caus = next_causal_fields(
            actor_id=req.actor_id,
            trigger_loop_depth=req.trigger_loop_depth,
            correlation_id=req.correlation_id,
            causation_id=req.causation_id,
            fallback_correlation_id=ev_id,
        )
        try:
            await self._transport.publish(
                EventEnvelope(
                    event_id=ev_id,
                    topic="company.published",
                    source="core.company",
                    actor_id=req.actor_id,
                    resource_ref=f"repo:{branch}",
                    target_ids=(),
                    dedupe_key=f"published:{commit_sha or ev_id}",
                    correlation_id=corr,
                    causation_id=caus,
                    loop_depth=depth,
                    occurred_at_ns=self._clock.now_ns(),
                    payload={
                        "branch": branch,
                        "base_branch": base_branch,
                        "commit_sha": commit_sha,
                        "work_id": req.work_id,
                        "changed_files": list(changed_files),
                    },
                )
            )
            if "CHARTER.md" in changed_files:
                targets = resolve_active_executive_targets(self._state, self._config_provider())
                c_ev_id = self._ids.new_id("ev")
                await self._transport.publish(
                    EventEnvelope(
                        event_id=c_ev_id,
                        topic="company.charter_updated",
                        source="core.company",
                        actor_id=req.actor_id,
                        resource_ref="repo:CHARTER.md",
                        target_ids=targets,
                        dedupe_key=f"charter:{commit_sha or c_ev_id}",
                        correlation_id=corr,
                        causation_id=ev_id,
                        loop_depth=depth,
                        occurred_at_ns=self._clock.now_ns(),
                        payload={
                            "path": "CHARTER.md",
                            "branch": branch,
                            "base_branch": base_branch,
                            "commit_sha": commit_sha,
                            "work_id": req.work_id,
                        },
                    )
                )
        except Exception as exc:
            _log.warning("publish_event_emit_failed", branch=branch, error=str(exc))
