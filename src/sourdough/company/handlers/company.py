"""4 workflow-consolidated company.* Core actions (status, publish, scorecard, readiness)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal, NotRequired, TypedDict, Unpack

from pydantic import Field, StrictBool, StrictInt

from sourdough.company.governance import OperationalPauseService, resolve_executive_id
from sourdough.company.handlers.common import ActionArgsModel, ActionSpec, NonEmptyStr, typed_action
from sourdough.company.intelligence import ReadinessService, ReadinessServiceHooks
from sourdough.company.scorecard import MAX_SCORECARD_WINDOW_DAYS, compute_scorecard
from sourdough.company.work import PublishCoordinator, PublishFlowInput
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.types import Clock, normalize_agent_id
from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.json_codec import JsonMapping


class CompanyActionsDeps(TypedDict):
    """Required and optional collaborators accepted by build_company_actions."""

    state: StateStore
    config_provider: Callable[[], RuntimeConfig]
    repo: RepoStore
    pause: OperationalPauseService
    publish_coordinator: PublishCoordinator
    readiness: NotRequired[ReadinessService | None]
    clock: NotRequired[Clock | None]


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


class CompanyScorecardArgs(ActionArgsModel):
    """Strict input model for company.scorecard."""

    agent_id: str | None = Field(
        default=None, description="Optional employee agent_id or 'self' (omit for org-wide)."
    )
    window_days: StrictInt = Field(
        default=7, ge=1, le=MAX_SCORECARD_WINDOW_DAYS, description="Rolling lookback window (days)."
    )


class CompanyReadinessArgs(ActionArgsModel):
    """Strict input model for company.readiness."""

    include_custom: StrictBool = Field(
        default=True,
        description="Evaluate Board custom criteria in .sourdough/readiness_criteria.json.",
    )
    persist_report: StrictBool = Field(
        default=False,
        description="Persist evaluated readiness report as a durable report artifact.",
    )


def _scorecard_context(req: ActionCallRequest) -> JsonMapping:
    caller = normalize_agent_id(req.actor_id) if req.actor_id.startswith("agent:") else ""
    raw = req.args.get("agent_id")
    target = ""
    if isinstance(raw, str) and raw.strip():
        target = caller if raw.strip().lower() == "self" else normalize_agent_id(raw)
    return {"target_agent_id": target, "is_self": bool(caller and target and caller == target)}


def build_company_actions(**deps: Unpack[CompanyActionsDeps]) -> list[ActionSpec]:
    """Build company.status, company.publish, company.scorecard & company.readiness (4 actions)."""
    state = deps["state"]
    config_provider = deps["config_provider"]
    repo = deps["repo"]
    pause = deps["pause"]
    coordinator = deps["publish_coordinator"]
    clock = deps.get("clock")
    readiness_svc = deps.get("readiness") or ReadinessService(
        state=state,
        config_provider=config_provider,
        repo=repo,
        hooks=ReadinessServiceHooks(
            active_pauses_fn=lambda: tuple(sorted(pause.list_active().keys())),
            clock=clock,
        ),
    )

    async def _status(req: ActionCallRequest, args: CompanyStatusArgs) -> JsonMapping:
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
        profiles = {
            name: {
                "adapter": prof.adapter,
                "provider": prof.provider,
                "model": prof.model,
                "reasoning_effort": prof.reasoning_effort,
                "auth_mode": prof.auth_mode,
                "billing_mode": prof.billing_mode,
                "context_window_tokens": prof.context_window_tokens,
            }
            for name, prof in sorted(cfg.execution_profiles.items())
        }
        return {
            "instance_id": cfg.instance_id,
            "company_name": cfg.company.name,
            "executive_agent_id": resolve_executive_id(cfg),
            "external_effect_policy": cfg.company.external_effect_policy.model_dump(),
            "execution_profiles": profiles,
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

    async def _publish(req: ActionCallRequest, args: CompanyPublishArgs) -> JsonMapping:
        res = await coordinator.publish(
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
        return res.to_action_data()

    async def _scorecard(req: ActionCallRequest, args: CompanyScorecardArgs) -> JsonMapping:
        target = args.agent_id
        if target is not None and target.strip().lower() == "self":
            if not req.actor_id.startswith("agent:"):
                raise ValidationFailedError("Alias 'self' requires an agent actor.")
            target = normalize_agent_id(req.actor_id)
        cfg = config_provider()
        return compute_scorecard(
            state,
            agent_id=target,
            window_days=args.window_days,
            clock=clock,
            repo=repo,
            default_branch=cfg.repo.default_branch,
        )

    async def _readiness(req: ActionCallRequest, args: CompanyReadinessArgs) -> JsonMapping:
        report = readiness_svc.evaluate(
            include_custom=bool(args.include_custom),
            persist_report=bool(args.persist_report),
            actor_id=req.actor_id,
        )
        return report.to_dict()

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
        typed_action(
            CompanyScorecardArgs,
            _scorecard,
            descriptor=ActionDescriptor(
                name="company.scorecard",
                namespace="company",
                summary=(
                    "Quantitative per-agent and company scorecard + Effectiveness v2 views "
                    "(throughput, strategic output, double-count-free attribution, router/cache)."
                ),
                input_schema={},
            ),
            context_fn=_scorecard_context,
        ),
        typed_action(
            CompanyReadinessArgs,
            _readiness,
            descriptor=ActionDescriptor(
                name="company.readiness",
                namespace="company",
                summary=(
                    "Evaluate 8-pillar L1-L5 Company Readiness maturity, L5 live-connector gate "
                    "posture, and optional Board custom criteria."
                ),
                input_schema={},
            ),
        ),
    ]
