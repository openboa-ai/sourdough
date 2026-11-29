"""Pure skill-slug and trigger-summary formatting helpers for Desk harness projections."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from hashlib import sha256
from typing import Any


def skill_slug(method_id: str) -> str:
    """Return a safe case-normalized directory slug for an active method/skill ID."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", method_id.strip()).strip(".-").lower()
    return slug or "skill"


_skill_slug = skill_slug


def assign_skill_slugs(method_ids: Sequence[str]) -> dict[str, str]:
    """Map distinct method_ids to collision-free, case-folded directory slugs."""
    unique_ids = sorted({str(mid).strip() for mid in method_ids if str(mid).strip()})
    groups: dict[str, list[str]] = {}
    for mid in unique_ids:
        groups.setdefault(skill_slug(mid), []).append(mid)

    assigned: dict[str, str] = {}
    used: set[str] = set()
    for base, mids in sorted(groups.items()):
        if len(mids) == 1 and base not in used:
            assigned[mids[0]] = base
            used.add(base)
            continue
        for mid in mids:
            digest = sha256(mid.encode("utf-8")).hexdigest()
            width = 8
            candidate = f"{base}-{digest[:width]}"
            while candidate in used:
                width += 4
                candidate = f"{base}-{digest[:width]}"
            assigned[mid] = candidate
            used.add(candidate)
    return assigned


def summarize_when_to_use(raw: Mapping[str, Any]) -> str:
    """Format a bounded single-line trigger summary for Skill Index projections."""
    explicit = raw.get("when_to_use")
    if isinstance(explicit, str) and explicit.strip():
        return " ".join(explicit.strip().split())[:160]
    trig = raw.get("trigger_spec")
    if isinstance(trig, Mapping) and trig:
        parts: list[str] = []
        for k in sorted(str(key) for key in trig.keys()):
            v = trig[k]
            if isinstance(v, (str, int, float, bool)):
                parts.append(f"{k}={v}")
            elif isinstance(v, (list, tuple)):
                parts.append(f"{k}={','.join(str(x) for x in v[:4])}")
            else:
                parts.append(
                    f"{k}={json.dumps(v, sort_keys=True, separators=(',', ':'))}"
                )
        summary = "; ".join(parts)
        if summary:
            return summary[:160]
    for fallback_key in ("title", "description"):
        val = raw.get(fallback_key)
        if isinstance(val, str) and val.strip():
            return " ".join(val.strip().split())[:160]
    return ""


__all__ = [
    "_skill_slug",
    "assign_skill_slugs",
    "skill_slug",
    "summarize_when_to_use",
]
