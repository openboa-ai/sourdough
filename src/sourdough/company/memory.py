"""3-Plane Compounding Memory: Company vs Agent isolation, `<=2KiB` index, Taste Anchor, GC."""

from __future__ import annotations

import pathlib
from typing import TYPE_CHECKING, Final

import yaml

from sourdough.company.runtime import CompanyRuntime, get_company_required, write_audit
from sourdough.company.workspaces import get_workspace_by_slug
from sourdough.domain.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from sourdough.domain.policy import check_agent_memory_access, normalize_repo_path
from sourdough.platform.git_cli import (
    commit_direct_files_cas,
    list_files_at_ref,
    read_file_at_ref,
    resolve_ref_sha,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sourdough.domain.types import CompanyPolicy

FOUNDER_DECISIONS_PATH: Final[str] = "memory/company/founder-decisions.md"
MAX_LAZY_INDEX_BYTES: Final[int] = 2048
EXPIRED_MARKER: Final[str] = "[EXPIRED]"


def validate_skill_frontmatter(rel_path: str, content: str) -> None:
    """Validate `agentskills.io` YAML frontmatter (`name`, `description`) on `SKILL.md`."""
    if not content.startswith("---\n"):
        raise ValidationError(
            "invalid_skill_frontmatter",
            f"Skill {rel_path!r} must open with YAML frontmatter ('---').",
        )
    parts = content.split("\n---\n", 1)
    if len(parts) < 2:
        raise ValidationError(
            "invalid_skill_frontmatter",
            f"Skill {rel_path!r} missing closing frontmatter delimiter ('---').",
        )
    try:
        parsed = yaml.safe_load(parts[0][4:])
    except yaml.YAMLError as exc:
        raise ValidationError(
            "invalid_skill_frontmatter",
            f"Skill {rel_path!r} YAML frontmatter failed to parse: {exc}",
        ) from exc
    if not isinstance(parsed, dict):
        raise ValidationError(
            "invalid_skill_frontmatter", f"Skill {rel_path!r} YAML must be a map."
        )
    name = parsed.get("name")
    desc = parsed.get("description")
    if (
        not isinstance(name, str)
        or not name.strip()
        or not isinstance(desc, str)
        or not desc.strip()
    ):
        raise ValidationError(
            "invalid_skill_frontmatter",
            f"Skill {rel_path!r} requires non-empty frontmatter 'name' and 'description'.",
        )


def _active_memory_bytes(data: bytes) -> int:
    """Measure non-`[EXPIRED]` line bytes consistent with `run_sleep_time_memory_gc`."""
    text = data.decode("utf-8", errors="replace")
    kept = "\n".join(line for line in text.splitlines() if EXPIRED_MARKER not in line)
    return len(kept.encode("utf-8")) if kept else 0


def validate_memory_and_skill_changes(
    *,
    agent_slug: str,
    retired_agent_slugs: frozenset[str],
    workspace_slug: str,
    changed_paths: Sequence[str],
    workspace_files: Mapping[str, bytes],
    policy: CompanyPolicy,
) -> None:
    """Enforce 3-Plane Memory isolation, archive freeze, byte cap, and SKILL.md rules."""
    if workspace_slug != "company":
        return
    for raw_path in changed_paths:
        norm = normalize_repo_path(raw_path)
        low = norm.lower()
        if low.startswith("memory/agents/"):
            owner = low.split("/", 3)[2] if len(low.split("/")) >= 4 else ""
            if owner in retired_agent_slugs:
                raise ForbiddenError(
                    "retired_agent_memory_frozen",
                    f"Retired agent memory {norm!r} is permanently frozen.",
                )
            if not check_agent_memory_access(agent_slug, workspace_slug, norm):
                raise ForbiddenError(
                    "cross_agent_memory_denied",
                    f"Agent {agent_slug!r} cannot mutate another agent's memory: {norm!r}.",
                )
        if low.startswith("skills/") and low.endswith("/skill.md"):
            raw_bytes = workspace_files.get(norm)
            if raw_bytes is not None:
                try:
                    decoded = raw_bytes.decode("utf-8", errors="strict")
                except UnicodeDecodeError as exc:
                    raise ValidationError(
                        "invalid_skill_encoding",
                        f"Skill {norm!r} must be valid UTF-8.",
                    ) from exc
                validate_skill_frontmatter(norm, decoded)

    active_company_bytes = sum(
        _active_memory_bytes(data)
        for rel, data in workspace_files.items()
        if rel.lower().startswith("memory/company/")
        and rel.lower() != FOUNDER_DECISIONS_PATH.lower()
    )
    if active_company_bytes > policy.max_company_memory_bytes:
        raise ValidationError(
            "company_memory_cap_exceeded",
            f"Active Company Memory ({active_company_bytes}B) exceeds cap "
            f"({policy.max_company_memory_bytes}B); prune or expire stale notes first.",
        )


async def build_lazy_memory_index(rt: CompanyRuntime, *, agent_slug: str) -> str:
    """Generate compact `<= 2 KiB` lazy index for Company Memory, Agent Memory, and Skills."""
    ws = get_workspace_by_slug(rt, "company")
    repo = pathlib.Path(ws.root_path)
    ref = f"refs/heads/{ws.default_branch}"
    company_mem = await list_files_at_ref(repo, ref=ref, prefix="memory/company")
    agent_mem = await list_files_at_ref(repo, ref=ref, prefix=f"memory/agents/{agent_slug}")
    skills = await list_files_at_ref(repo, ref=ref, prefix="skills")

    sections = [
        "# Memory & Skills Index (Read files on demand)",
        "## Company Memory (read-only; propose promotions via Changeset)",
        *(f"- company:{p}" for p in company_mem),
        f"## Your Agent Memory (exclusive writable: company:memory/agents/{agent_slug}/)",
        *(f"- company:{p}" for p in agent_mem),
        "## Portable Skills (agentskills.io)",
        *(f"- company:{p}" for p in skills if p.lower().endswith("/skill.md")),
    ]
    rendered = "\n".join(sections) + "\n"
    encoded = rendered.encode("utf-8")
    if len(encoded) <= MAX_LAZY_INDEX_BYTES:
        return rendered
    suffix = "\n...[index truncated at 2 KiB; list directories directly]\n"
    keep = MAX_LAZY_INDEX_BYTES - len(suffix.encode("utf-8"))
    return encoded[:keep].decode("utf-8", errors="ignore").rstrip() + suffix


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


async def run_sleep_time_memory_gc(
    rt: CompanyRuntime,
    *,
    expected_head_sha: str | None = None,
) -> tuple[int, str | None]:
    """Archive `[EXPIRED]` Company Memory entries under strict CAS, preserving Founder Anchors."""
    ws = get_workspace_by_slug(rt, "company")
    repo = pathlib.Path(ws.root_path)
    ref = f"refs/heads/{ws.default_branch}"
    async with rt.workspace_git_lock:
        current_head = await resolve_ref_sha(repo, ref)
        if expected_head_sha is not None and current_head != expected_head_sha:
            raise ConflictError(
                "memory_gc_cas_conflict",
                "Concurrent promotion advanced main; aborting Sleep-Time Memory GC cleanly.",
            )
        mem_files = await list_files_at_ref(repo, ref=ref, prefix="memory/company")
        rewritten: dict[str, str] = {}
        reclaimed = 0
        for rel in mem_files:
            if rel.lower() == FOUNDER_DECISIONS_PATH.lower():
                continue
            body = await read_file_at_ref(repo, rel, ref=ref)
            if EXPIRED_MARKER not in body:
                continue
            kept_lines = [line for line in body.splitlines() if EXPIRED_MARKER not in line]
            reclaimed += 1
            rewritten[rel] = "\n".join(kept_lines).strip() + "\n"
        if not rewritten:
            return 0, None
        new_sha = await commit_direct_files_cas(
            repo,
            rt.staging_dir,
            branch=ws.default_branch,
            expected_branch_sha=current_head,
            files=rewritten,
            commit_message=f"Sleep-Time Memory GC: compacted {reclaimed} expired note(s)",
        )
    with rt.db.write_tx() as tx:
        company = get_company_required(rt, tx=tx)
        write_audit(
            rt,
            tx,
            actor_type="system",
            actor_id="memory_gc",
            event_type="memory.gc_completed",
            resource_type="company",
            resource_id=company.company_id,
            detail={"reclaimed_files": reclaimed, "commit_sha": new_sha},
        )
    return reclaimed, new_sha
