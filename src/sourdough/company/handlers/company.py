"""2 workflow-consolidated company.* Core actions (company.status, company.publish)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Literal

from sourdough.company.handlers.common import ActionSpec, optional_str, require_str
from sourdough.company.pause import OperationalPauseService
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.repos import PublishRequest, RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.errors import ValidationFailedError


def build_company_actions(
    *,
    state: StateStore,
    config_provider: Callable[[], RuntimeConfig],
    repo: RepoStore,
    pause: OperationalPauseService,
) -> list[ActionSpec]:
    """Build company.status and company.publish (2 actions)."""

    async def _status(req: ActionCallRequest) -> Mapping[str, Any]:
        del req
        cfg = config_provider()
        with state.begin_read() as ro:
            active_agents = ro.agents.list(status="active")
            open_work = ro.collab.list_work_items(status="open", limit=100)
            in_review = ro.collab.list_work_items(status="in_review", limit=100)
            unknown_outbox = ro.connectors.list_outbox(states=("outcome_unknown",), limit=50)
        repo_ok, repo_err = repo.is_available()
        return {
            "instance_id": cfg.instance_id,
            "company_name": cfg.company.name,
            "active_agents": len(active_agents),
            "open_work_items": len(open_work),
            "in_review_work_items": len(in_review),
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
        branch = require_str(req.args, "branch")
        res = repo.publish_change(
            PublishRequest(
                mode=mode,
                branch=branch,
                actor_id=req.actor_id,
                title=optional_str(req.args, "title") or "",
                body=optional_str(req.args, "body") or "",
                work_id=optional_str(req.args, "work_id"),
                dry_run=req.dry_run,
            )
        )
        return {
            "status": res.status,
            "branch": res.branch,
            "base_branch": res.base_branch,
            "commit_sha": res.commit_sha,
            "pr_url": res.pr_url,
            "changed_files": list(res.changed_files),
        }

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
                summary="Propose or merge work/<id>/<slug> branch (blocks Tier 3 self-merge).",
                input_schema={"type": "object", "required": ["mode", "branch"]},
                mutating=True,
                supports_dry_run=True,
            ),
            handler=_publish,
        ),
    ]
