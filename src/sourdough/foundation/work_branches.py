"""Canonical Tier 0 work/* branch-link & alias normalization helpers (REQ-REF-13)."""

from __future__ import annotations

import json
from collections.abc import Sequence

from sourdough.foundation.contracts.types import normalize_agent_id


def normalize_work_branch(raw: str) -> str | None:
    """Normalize a raw work link or branch string; return canonical 'work/...' or None."""
    clean = raw.strip().removeprefix("branch:").strip()
    if clean.startswith("work/"):
        return clean
    return None


def extract_work_branches(links_json: str) -> tuple[str, ...]:
    """Extract deduplicated 'work/...' branch names from a WorkItem links_json string."""
    try:
        raw_links = json.loads(links_json or "[]")
    except json.JSONDecodeError:
        return ()
    if not isinstance(raw_links, list):
        return ()
    seen: set[str] = set()
    out: list[str] = []
    for entry in raw_links:
        if not isinstance(entry, str):
            continue
        branch = normalize_work_branch(entry)
        if branch and branch not in seen:
            seen.add(branch)
            out.append(branch)
    return tuple(out)


def work_branch_aliases(links_json: str, assignee_id: str | None) -> set[str]:
    """Return canonical + legacy agent-scoped branch aliases matching a WorkItem's links."""
    branches = extract_work_branches(links_json)
    aliases: set[str] = set(branches)
    clean_assignee = normalize_agent_id(assignee_id) if assignee_id else ""
    for br in branches:
        parts = br.split("/")
        if len(parts) == 2 and clean_assignee:
            aliases.add(f"work/{clean_assignee}/{parts[1]}")
    return aliases


def resolve_work_branch(
    links_json: str,
    assignee_id: str | None,
    existing_branches: Sequence[str] = (),
) -> str | None:
    """Resolve the best matching 'work/...' branch for a WorkItem against existing repo branches."""
    branches = extract_work_branches(links_json)
    if not branches:
        return None
    existing_set = set(existing_branches)
    if existing_set:
        for br in branches:
            if br in existing_set:
                return br
        for alias in sorted(work_branch_aliases(links_json, assignee_id)):
            if alias in existing_set:
                return alias
    return branches[0]


def branch_matches_work_item(branch: str, *, links_json: str, assignee_id: str | None) -> bool:
    """Return True iff branch matches any canonical or agent-scoped alias linked on a WorkItem."""
    clean = normalize_work_branch(branch)
    if not clean:
        return False
    return clean in work_branch_aliases(links_json, assignee_id)


__all__ = [
    "branch_matches_work_item",
    "extract_work_branches",
    "normalize_work_branch",
    "resolve_work_branch",
    "work_branch_aliases",
]
