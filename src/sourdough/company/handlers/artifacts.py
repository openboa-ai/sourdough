"""Built-in read-only artifact.read action handler for paging retained delivery spills & blobs."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import Field

from sourdough.company.artifacts import MAX_ARTIFACT_READ_BYTES, ArtifactService
from sourdough.company.governance import PolicyService
from sourdough.company.handlers.common import ActionArgsModel, ActionSpec, NonEmptyStr, typed_action
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor
from sourdough.foundation.errors import PreconditionFailedError


class ArtifactReadArgs(ActionArgsModel):
    """Arguments for paging a stored artifact or delivery_spill blob."""

    artifact_id: NonEmptyStr
    offset_bytes: int = Field(default=0, ge=0)
    max_bytes: int = Field(default=MAX_ARTIFACT_READ_BYTES)


def build_artifact_actions(
    *,
    artifacts: ArtifactService | None,
    policies: PolicyService,
) -> list[ActionSpec]:
    """Assemble the read-only artifact.read Core action."""

    async def _artifact_read(req: ActionCallRequest, args: ArtifactReadArgs) -> Mapping[str, Any]:
        if artifacts is None:
            raise PreconditionFailedError("ArtifactService is not configured.")
        return artifacts.read_artifact_chunk(
            args.artifact_id,
            actor_id=req.actor_id,
            is_board=policies.is_board_actor(req.actor_id),
            offset_bytes=args.offset_bytes,
            max_bytes=args.max_bytes,
        )

    return [
        typed_action(
            ArtifactReadArgs,
            _artifact_read,
            descriptor=ActionDescriptor(
                name="artifact.read",
                namespace="artifact",
                summary=(
                    "Read a bounded byte chunk from a stored artifact or delivery_spill "
                    "(clamped to <= 24 KiB per page; preserves original provenance)."
                ),
                input_schema={},
                mutating=False,
            ),
            resource_fn=lambda req: f"artifact:{req.args.get('artifact_id', '*')}",
        )
    ]


__all__ = ["ArtifactReadArgs", "build_artifact_actions"]
