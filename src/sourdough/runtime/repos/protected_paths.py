"""Board-only protected path matcher and merge guard helpers for runtime/repos/ (REQ-CONN-05)."""

from __future__ import annotations

from collections.abc import Sequence

from sourdough.foundation.contracts.repos import PublishRequest
from sourdough.foundation.contracts.types import is_board_principal
from sourdough.foundation.errors import PolicyDeniedError, VersionConflictError
from sourdough.foundation.protected_paths import (
    DEFAULT_PROTECTED_PATHS,
    PROTECTED_PATHS_CONFIG_FILE,
    enforce_protected_paths_on_merge,
    glob_matches_path,
    matches_protected_paths,
    parse_protected_paths_config,
)
from sourdough.runtime.repos.pre_receive import touches_tier3_paths


def check_local_merge_guards(
    request: PublishRequest,
    changed_files: Sequence[str],
    protected_config_bytes: bytes | None,
    *,
    actual_head_sha: str | None = None,
) -> None:
    """Enforce verified-head CAS, Tier-3 self-merge ban & Board protected_paths under repo lock."""
    if (
        request.expected_head_sha
        and actual_head_sha
        and request.expected_head_sha != actual_head_sha
    ):
        raise VersionConflictError(
            f"Branch '{request.branch}' advanced from verified commit "
            f"{request.expected_head_sha[:12]} to {actual_head_sha[:12]} before merge.",
            hint="Retry company.publish(mode='merge') to verify and merge the latest branch head.",
        )
    parts = request.branch.split("/")
    branch_owner = f"agent:{parts[1]}" if len(parts) >= 2 else ""
    if touches_tier3_paths(changed_files) and request.actor_id == branch_owner:
        raise PolicyDeniedError(
            "Self-merge is prohibited on Tier 3 files (CHARTER.md, AGENTS.md, skills).",
            hint="Request an independent reviewer or Board to run company.publish.",
        )
    is_board = request.is_board_actor or is_board_principal(request.actor_id)
    enforce_protected_paths_on_merge(changed_files, protected_config_bytes, is_board=is_board)


__all__ = [
    "DEFAULT_PROTECTED_PATHS",
    "PROTECTED_PATHS_CONFIG_FILE",
    "check_local_merge_guards",
    "enforce_protected_paths_on_merge",
    "glob_matches_path",
    "matches_protected_paths",
    "parse_protected_paths_config",
]
