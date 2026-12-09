"""Built-in approval.list and config.stage_patch Core actions."""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from typing import Any

from pydantic import Field, StrictInt

from sourdough.company.governance import ApprovalService, serialize_approval_record
from sourdough.company.handlers.common import (
    ActionArgsModel,
    ActionSpec,
    paginate_items,
    typed_action,
)
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.contracts.state_models import ApprovalStatus
from sourdough.foundation.errors import PreconditionFailedError


class ApprovalListArgs(ActionArgsModel):
    status: ApprovalStatus | None = None
    requester_id: str | None = Field(
        default=None, description="Optional requester filter (Board only; employees see own rows)."
    )
    work_id: str | None = None
    cursor: str | None = None
    limit: StrictInt | None = None


class ConfigStagePatchArgs(ActionArgsModel):
    patch: dict[str, Any] = Field(
        description="RFC 7396 RuntimeConfig patch (secret-free; omit unchanged redacted fields)."
    )
    base_hash: str | None = Field(
        default=None, description="Optional CAS base_hash from current config snapshot."
    )
    replace_paths: tuple[str, ...] = Field(
        default=(), description="Optional dot-paths whose maps should be replaced atomically."
    )
    reason: str = Field(
        default="", description="Plain-language rationale surfaced in the Board approval preview."
    )
    work_id: str | None = Field(
        default=None, description="Optional linked work_id for traceability."
    )


async def _handle_approval_list(
    approvals: ApprovalService | None,
    req: ActionCallRequest,
    args: ApprovalListArgs,
) -> Mapping[str, Any]:
    if approvals is None:
        raise PreconditionFailedError("ApprovalService is not configured on this instance.")
    rows = approvals.list_approvals(
        actor_id=req.actor_id,
        status=args.status,
        requester_id=args.requester_id,
        work_id=args.work_id,
        limit=5000,
    )
    page, nxt = paginate_items(rows, cursor=args.cursor, limit=args.limit)
    return {
        "items": [serialize_approval_record(r) for r in page],
        "next_cursor": nxt,
    }


async def _handle_config_stage_patch(
    approvals: ApprovalService | None,
    req: ActionCallRequest,
    args: ConfigStagePatchArgs,
) -> Mapping[str, Any]:
    if approvals is None:
        raise PreconditionFailedError("ApprovalService is not configured on this instance.")
    if req.dry_run:
        base_hash, preview = approvals.preview_config_patch(
            patch=args.patch,
            base_hash=args.base_hash,
            replace_paths=args.replace_paths,
            reason=args.reason,
        )
        return {
            "dry_run": True,
            "base_hash": base_hash,
            "preview": preview,
        }
    rec, preview = await approvals.stage_config_patch(
        actor_id=req.actor_id,
        patch=args.patch,
        base_hash=args.base_hash,
        replace_paths=args.replace_paths,
        reason=args.reason,
        work_id=args.work_id,
    )
    return {
        "approval_id": rec.approval_id,
        "status": rec.status,
        "required_approver": rec.required_approver,
        "args_hash": rec.args_hash,
        "preview": preview,
        "approval": serialize_approval_record(rec),
    }


def _config_resource(req: ActionCallRequest) -> str:
    del req
    return "config:runtime"


def build_approval_actions(approvals: ApprovalService | None = None) -> list[ActionSpec]:
    """Build approval.list and config.stage_patch Core action specs."""
    return [
        typed_action(
            ApprovalListArgs,
            partial(_handle_approval_list, approvals),
            descriptor=ActionDescriptor(
                name="approval.list",
                namespace="approval",
                summary="List approval requests (employees see own requests; Board sees all).",
                input_schema={},
            ),
        ),
        typed_action(
            ConfigStagePatchArgs,
            partial(_handle_config_stage_patch, approvals),
            descriptor=ActionDescriptor(
                name="config.stage_patch",
                namespace="config",
                summary="Stage a validated RuntimeConfig patch for atomic Board CAS approval.",
                input_schema={},
                mutating=True,
                supports_dry_run=True,
            ),
            resource_fn=_config_resource,
        ),
    ]


__all__ = ["ApprovalListArgs", "ConfigStagePatchArgs", "build_approval_actions"]
