"""Founder Taste Anchor auto-mirroring into `company:memory/company/founder-decisions.md`."""

from __future__ import annotations

import pathlib
from typing import TYPE_CHECKING, Final

from sourdough.company.workspaces import get_workspace_by_slug
from sourdough.domain.errors import NotFoundError
from sourdough.platform.git_cli import commit_direct_files_cas, read_file_at_ref, resolve_ref_sha

if TYPE_CHECKING:
    from sourdough.company.runtime import CompanyRuntime

FOUNDER_DECISIONS_PATH: Final[str] = "memory/company/founder-decisions.md"


async def mirror_founder_resolution_note(
    rt: CompanyRuntime,
    *,
    proposal_id: str,
    title: str,
    action: str,
    resolution_note: str,
) -> str | None:
    """Auto-mirror non-empty founder `resolution_note` into `founder-decisions.md`."""
    note = resolution_note.strip()
    if not note:
        return None
    ws = get_workspace_by_slug(rt, "company")
    repo = pathlib.Path(ws.root_path)
    async with rt.workspace_git_lock:
        head_sha = await resolve_ref_sha(repo, f"refs/heads/{ws.default_branch}")
        try:
            existing = await read_file_at_ref(
                repo, FOUNDER_DECISIONS_PATH, ref=f"refs/heads/{ws.default_branch}"
            )
        except NotFoundError:
            existing = "# Founder Taste Anchors & Sovereign Decisions\n\n"
        entry = (
            f"## {rt.now_iso()} · `{proposal_id}` ({action})\n"
            f"- **Decision:** {title}\n"
            f"- **Taste Anchor:** {rt.scrubber.scrub_text(note)}\n\n"
        )
        return await commit_direct_files_cas(
            repo,
            rt.staging_dir,
            branch=ws.default_branch,
            expected_branch_sha=head_sha,
            files={FOUNDER_DECISIONS_PATH: existing + entry},
            commit_message=f"Mirror founder taste anchor from {proposal_id}",
        )
