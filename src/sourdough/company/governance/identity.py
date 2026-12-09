"""Pure neutral static employee identity catalog & 4-tier maximal-spread allocator."""

from __future__ import annotations

import functools
import pathlib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sourdough.foundation.contracts.state_models import AgentRecord
from sourdough.foundation.errors import ValidationFailedError
from sourdough.foundation.json_codec import dump_json, parse_json_list

_CATALOG_PATH = pathlib.Path(__file__).with_name("identity_catalog_data.json")


@dataclass(frozen=True, slots=True)
class IdentityCatalogEntry:
    """Single neutral (name, avatar_type, avatar_color) catalog triple."""

    name: str
    avatar_type: str
    avatar_color: str

    @property
    def shape(self) -> str:
        return shape_family(self.avatar_type)

    @property
    def hue(self) -> str:
        return hue_family(self.avatar_color)


@dataclass(frozen=True, slots=True)
class AllocatedIdentity:
    """Resolved immutable employee identity allocated or validated at hire."""

    name: str
    avatar_type: str
    avatar_color: str


def shape_family(avatar_type: str) -> str:
    """Extract the base silhouette family (15 families across 45 oriented variants)."""
    return avatar_type.rsplit("-", 1)[0] if "-" in avatar_type else avatar_type


def hue_family(avatar_color: str) -> str:
    """Extract the base color hue family (18 hues across 26 color tokens)."""
    return avatar_color.split(".", 1)[0] if "." in avatar_color else avatar_color


@functools.lru_cache(maxsize=1)
def load_identity_catalog() -> tuple[IdentityCatalogEntry, ...]:
    """Load the 1,170 neutral static (name, type, color) entries with zero UI library imports."""
    raw = parse_json_list(_CATALOG_PATH.read_text(encoding="utf-8"), strict=True)
    entries: list[IdentityCatalogEntry] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise TypeError("Identity catalog entries must be JSON objects.")
        entries.append(
            IdentityCatalogEntry(
                name=str(item["name"]),
                avatar_type=str(item["type"]),
                avatar_color=str(item["color"]),
            )
        )
    return tuple(entries)


@functools.lru_cache(maxsize=1)
def _catalog_indexes() -> tuple[
    frozenset[str],
    frozenset[str],
    dict[tuple[str, str], IdentityCatalogEntry],
]:
    entries = load_identity_catalog()
    valid_types = frozenset(e.avatar_type for e in entries)
    valid_colors = frozenset(e.avatar_color for e in entries)
    by_pair = {(e.avatar_type, e.avatar_color): e for e in entries}
    return valid_types, valid_colors, by_pair


def _usage_counters(
    existing_pairs: Sequence[tuple[str, str]],
) -> tuple[Counter[str], Counter[str], Counter[str], Counter[str], Counter[tuple[str, str]]]:
    shapes: Counter[str] = Counter()
    hues: Counter[str] = Counter()
    types: Counter[str] = Counter()
    colors: Counter[str] = Counter()
    pairs: Counter[tuple[str, str]] = Counter()
    for av_type, av_color in existing_pairs:
        if not av_type or not av_color:
            continue
        shapes[shape_family(av_type)] += 1
        hues[hue_family(av_color)] += 1
        types[av_type] += 1
        colors[av_color] += 1
        pairs[(av_type, av_color)] += 1
    return shapes, hues, types, colors, pairs


def allocate_avatar(existing_pairs: Sequence[tuple[str, str]]) -> tuple[str, str]:
    """Select the next maximally distinct (avatar_type, avatar_color) via 4-tier spread."""
    entries = load_identity_catalog()
    shapes, hues, types, colors, pairs = _usage_counters(existing_pairs)

    # Tier 1 (employees 1-15): unused base silhouette family AND unused hue family.
    for entry in entries:
        if shapes[entry.shape] == 0 and hues[entry.hue] == 0:
            return entry.avatar_type, entry.avatar_color

    # Tier 2 (employees 16-26): unused type AND unused color minimizing shape reuse.
    tier2 = [e for e in entries if types[e.avatar_type] == 0 and colors[e.avatar_color] == 0]
    if tier2:
        best = min(tier2, key=lambda e: (shapes[e.shape], hues[e.hue]))
        return best.avatar_type, best.avatar_color

    # Tier 3 (employees 27-45): unused type minimizing (hue_count, color_count, shape_count).
    tier3 = [e for e in entries if types[e.avatar_type] == 0]
    if tier3:
        best = min(tier3, key=lambda e: (hues[e.hue], colors[e.avatar_color], shapes[e.shape]))
        return best.avatar_type, best.avatar_color

    # Tier 4 (employees 46-1,170): unused exact pair minimizing (shape, hue, type, color).
    tier4 = [e for e in entries if pairs[(e.avatar_type, e.avatar_color)] == 0]
    if tier4:
        best = min(
            tier4,
            key=lambda e: (
                shapes[e.shape],
                hues[e.hue],
                types[e.avatar_type],
                colors[e.avatar_color],
            ),
        )
        return best.avatar_type, best.avatar_color

    # Saturation fallback (> 1,170 active agents): least-used exact pair.
    best = min(
        entries,
        key=lambda e: (
            pairs[(e.avatar_type, e.avatar_color)],
            shapes[e.shape],
            hues[e.hue],
            types[e.avatar_type],
            colors[e.avatar_color],
        ),
    )
    return best.avatar_type, best.avatar_color


def suggest_unused_avatars(
    existing_pairs: Sequence[tuple[str, str]], *, count: int = 3
) -> tuple[tuple[str, str], ...]:
    """Return up to `count` maximally distinct unused avatar suggestions for error hints."""
    simulated = list(existing_pairs)
    out: list[tuple[str, str]] = []
    for _ in range(count):
        nxt = allocate_avatar(simulated)
        out.append(nxt)
        simulated.append(nxt)
    return tuple(out)


def suggest_unused_names(active_names_lower: set[str], *, count: int = 3) -> tuple[str, ...]:
    """Return up to `count` unused catalog names for duplicate-name error hints."""
    out: list[str] = []
    for entry in load_identity_catalog():
        if entry.name.lower() not in active_names_lower:
            out.append(entry.name)
            if len(out) >= count:
                break
    return tuple(out)


def allocate_name(avatar: tuple[str, str], active_names_lower: set[str]) -> str:
    """Return paired catalog name if unused, else first unused catalog name."""
    _, _, by_pair = _catalog_indexes()
    paired = by_pair.get(avatar)
    if paired is not None and paired.name.lower() not in active_names_lower:
        return paired.name
    for entry in load_identity_catalog():
        if entry.name.lower() not in active_names_lower:
            return entry.name
    idx = len(active_names_lower) + 1
    while f"Agent-{idx}".lower() in active_names_lower:
        idx += 1
    return f"Agent-{idx}"


def _format_avatar_suggestions(pairs: Sequence[tuple[str, str]]) -> str:
    return ", ".join(f'{{"type": "{t}", "color": "{c}"}}' for t, c in pairs)


def validate_or_allocate_identity(
    active_agents: Sequence[AgentRecord],
    *,
    requested_name: str | None = None,
    requested_avatar: tuple[str, str] | None = None,
) -> AllocatedIdentity:
    """Validate explicit name/avatar or auto-allocate maximally distinct defaults."""
    valid_types, valid_colors, by_pair = _catalog_indexes()
    active_pairs = [
        (a.avatar_type, a.avatar_color) for a in active_agents if a.avatar_type and a.avatar_color
    ]
    active_pair_set = set(active_pairs)
    active_names = [a.name for a in active_agents if a.name]
    active_names_lower = {n.lower() for n in active_names}

    if requested_avatar is not None:
        req_type, req_color = requested_avatar[0].strip(), requested_avatar[1].strip()
        if req_type not in valid_types or req_color not in valid_colors:
            sugg = _format_avatar_suggestions(suggest_unused_avatars(active_pairs))
            raise ValidationFailedError(
                f"Invalid avatar ({{'type': '{req_type}', 'color': '{req_color}'}}).",
                hint=f"Omit 'avatar' for auto-allocation or choose one of: {sugg}.",
            )
        if (req_type, req_color) in active_pair_set and len(active_pair_set) < len(by_pair):
            sugg = _format_avatar_suggestions(suggest_unused_avatars(active_pairs))
            raise ValidationFailedError(
                f"Avatar ('{req_type}', '{req_color}') is already assigned to an active employee.",
                hint=f"Omit 'avatar' or pick an unused option: {sugg}.",
            )
        chosen_avatar = (req_type, req_color)
    else:
        chosen_avatar = allocate_avatar(active_pairs)

    clean_name = (requested_name or "").strip()
    if clean_name:
        if clean_name.lower() in active_names_lower:
            sugg_names = ", ".join(suggest_unused_names(active_names_lower))
            active_preview = ", ".join(sorted(active_names)[:8])
            raise ValidationFailedError(
                f"Employee name '{clean_name}' is already in use by an active employee "
                "(active names must be unique case-insensitively).",
                hint=(
                    f"Active names: [{active_preview}]. "
                    f"Omit 'name' or pick an unused name such as: {sugg_names}."
                ),
            )
        chosen_name = clean_name
    else:
        chosen_name = allocate_name(chosen_avatar, active_names_lower)

    return AllocatedIdentity(
        name=chosen_name,
        avatar_type=chosen_avatar[0],
        avatar_color=chosen_avatar[1],
    )


def default_agent_scaffold(
    agent_id: str, name: str, role: str = "", mission: str = ""
) -> dict[str, bytes]:
    """Build initial Desk scaffold files for a newly hired employee."""
    header = f"# {name} (`{agent_id}`)" + (f" — {role}" if role else "")
    mission_note = mission.strip() or "Deliver CHARTER.md within your authorized policy boundary."
    return {
        f"agents/{agent_id}/AGENTS.md": (
            f"{header} Operating Manual\n\n"
            "Personal operating playbook owned 100% by this employee "
            "(keep <= 200 lines / 16 KiB).\n\n"
            f"## Role & Mission\n- {mission_note}\n\n"
            "## Operating Habits\n"
            "- Inherit and apply company shared skills in `/repo/.agents/skills/` "
            "(`code-mode-batching`, `work-execution-protocol`, `proactive-operations`, "
            "`financial-reconciliation`).\n"
            "- On periodic `work-checkin` wakes, follow `proactive-operations/SKILL.md`: advance "
            "unblocked work or parallel tracks when blocked on Board; exit `NO_OP` when idle.\n"
            "- Register any role-specific recurring cadence yourself via `timer.set`.\n"
            "- Keep durable learnings in `MEMORY.md`, daily observations in `memory/daily/`, "
            "deep notes in `memory/topics/`, checkpoints in `state/progress.json`, and personal "
            "reusable workflows in `.agents/skills/`.\n"
        ).encode(),
        f"agents/{agent_id}/MEMORY.md": (
            f"{header} Curated Memory\n\n"
            "High-signal durable facts, decisions & verified lessons "
            "(keep <= 200 lines / 16 KiB).\n\n"
            "## Facts & Conventions\n\n"
            "## Verified Lessons\n\n"
            "## Skill References\n"
        ).encode(),
        f"agents/{agent_id}/memory/daily/.gitkeep": b"",
        f"agents/{agent_id}/memory/topics/.gitkeep": b"",
        f"agents/{agent_id}/state/progress.json": (
            dump_json(
                {"schema_version": 1, "active_work_id": None, "notes": []},
                sort_keys=False,
                indent=2,
            )
            + "\n"
        ).encode(),
        f"agents/{agent_id}/.agents/skills/.gitkeep": b"",
    }
