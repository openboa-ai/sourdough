"""2 workflow-consolidated company.* Core actions (company.status, company.publish)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Literal

from sourdough.company.collab import PublishCoordinator, PublishFlowInput, WorkBoardService
from sourdough.company.handlers.common import ActionSpec, optional_int, optional_str, require_str
from sourdough.company.pause import OperationalPauseService
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.errors import ValidationFailedError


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

    async def _status(req: ActionCallRequest) -> Mapping[str, Any]:
        del req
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

    async def _publish(req: ActionCallRequest) -> Mapping[str, Any]:
        mode_raw = require_str(req.args, "mode")
        if mode_raw not in {"propose", "merge"}:
            raise ValidationFailedError("company.publish mode must be 'propose' or 'merge'.")
        mode: Literal["propose", "merge"] = mode_raw  # type: ignore[assignment]
        return await coordinator.publish(
            PublishFlowInput(
                mode=mode,
                branch=require_str(req.args, "branch"),
                actor_id=req.actor_id,
                title=optional_str(req.args, "title") or "",
                body=optional_str(req.args, "body") or "",
                work_id=optional_str(req.args, "work_id"),
                dry_run=req.dry_run,
                complete_work=bool(req.args.get("complete_work", False)),
                expected_work_version=optional_int(req.args, "expected_work_version"),
                trigger_loop_depth=req.trigger_loop_depth,
                correlation_id=req.correlation_id,
                causation_id=req.causation_id,
            )
        )

    return [
        ActionSpec(
            descriptor=ActionDescriptor(
                name="company.status",
                namespace="company",
                summary="Compact snapshot of instance health, active work, pauses & repo state.",
                input_schema={"type": "object"},
            ),
            handler=_status,
        ),
        ActionSpec(
            descriptor=ActionDescriptor(
                name="company.publish",
                namespace="company",
                summary=(
                    "Propose or atomically merge work/<id>/<slug> "
                    "(enforces SoD & optional complete_work)."
                ),
                input_schema={"type": "object", "required": ["mode", "branch"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=_publish,
        ),
    ]
