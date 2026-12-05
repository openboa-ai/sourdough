"""2 workflow-consolidated company.* Core actions (company.status, company.publish)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Literal

from pydantic import Field, StrictBool, StrictInt

from sourdough.company.collab import PublishCoordinator, PublishFlowInput, WorkBoardService
from sourdough.company.handlers.common import ActionArgsModel, ActionSpec, NonEmptyStr, typed_action
from sourdough.company.pause import OperationalPauseService
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore


class CompanyStatusArgs(ActionArgsModel):
    """Empty arguments for company.status."""


class CompanyPublishArgs(ActionArgsModel):
    """Strict input model for company.publish."""

    mode: Literal["propose", "merge"]
    branch: NonEmptyStr = Field(description="Feature branch name (e.g. 'work/<agent_id>/<slug>').")
    title: str = ""
    body: str = ""
    work_id: str | None = Field(
        default=None, description="Linked WorkItem ID (required for atomic complete_work=true)."
    )
    complete_work: StrictBool = Field(
        default=False, description="Atomically mark linked work_id 'done' after merge."
    )
    expected_work_version: StrictInt | None = Field(
        default=None, description="CAS version of work_id when complete_work=true."
    )


def build_company_actions(
    *,
    state: StateStore,
    config_provider: Callable[[], RuntimeConfig],
    repo: RepoStore,
    pause: OperationalPauseService,
    work_board: WorkBoardService,
    transport: EventTransport | None = None,
) -> list[ActionSpec]:
    """Build company.status and atomic SoD-enforced company.publish (2 actions)."""
    coordinator = PublishCoordinator(
        state=state,
        config_provider=config_provider,
        repo=repo,
        work_board=work_board,
        transport=transport,
    )

    async def _status(req: ActionCallRequest, args: CompanyStatusArgs) -> Mapping[str, Any]:
        del req, args
        cfg = config_provider()
        with state.begin_read() as ro:
            active_agents = ro.agents.list(status="active")
            triage_work = ro.collab.list_work_items(status="triage", limit=5000)
            open_work = ro.collab.list_work_items(status="open", limit=5000)
            needs_input = ro.collab.list_work_items(status="needs_input", limit=5000)
            in_review = ro.collab.list_work_items(status="in_review", limit=5000)
            pending_outcomes = ro.collab.list_work_items(outcome_status="pending", limit=5000)
            unknown_outbox = ro.connectors.list_outbox(states=("outcome_unknown",), limit=5000)
        repo_ok, repo_err = repo.is_available()
        return {
            "instance_id": cfg.instance_id,
            "company_name": cfg.company.name,
            "active_agents": len(active_agents),
            "triage_work_items": len(triage_work),
            "open_work_items": len(open_work),
            "needs_input_work_items": len(needs_input),
            "in_review_work_items": len(in_review),
            "pending_outcome_reviews": len(pending_outcomes),
            "outcome_unknown_outbox": len(unknown_outbox),
            "active_pauses": sorted(pause.list_active().keys()),
            "repo_backend": repo.backend_name,
            "repo_available": repo_ok,
            "repo_error": repo_err,
        }

    async def _publish(req: ActionCallRequest, args: CompanyPublishArgs) -> Mapping[str, Any]:
        return await coordinator.publish(
            PublishFlowInput(
                mode=args.mode,
                branch=args.branch,
                actor_id=req.actor_id,
                title=args.title,
                body=args.body,
                work_id=args.work_id,
                dry_run=req.dry_run,
                complete_work=args.complete_work,
                expected_work_version=args.expected_work_version,
                trigger_loop_depth=req.trigger_loop_depth,
                correlation_id=req.correlation_id,
                causation_id=req.causation_id,
            )
        )

    return [
        typed_action(
            CompanyStatusArgs,
            _status,
            descriptor=ActionDescriptor(
                name="company.status",
                namespace="company",
                summary="Compact snapshot of instance health, active work, pauses & repo state.",
                input_schema={},
            ),
        ),
        typed_action(
            CompanyPublishArgs,
            _publish,
            descriptor=ActionDescriptor(
                name="company.publish",
                namespace="company",
                summary=(
                    "Propose or atomically merge work/<id>/<slug> "
                    "(enforces SoD & optional complete_work)."
                ),
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
        ),
    ]
