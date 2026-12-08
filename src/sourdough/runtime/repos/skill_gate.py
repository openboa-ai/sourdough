"""Pure Tier-2 & Tier-3 Skill Hygiene & Redaction Gate for `.agents/skills/**` (REQ-CW3-03)."""

from __future__ import annotations

import re
from collections.abc import Mapping

from sourdough.foundation.contracts.repos import PreReceiveDecision
from sourdough.foundation.contracts.types import AGENT_ID_PATTERN

_PRIVATE_DESK_RE = re.compile(rf"(?:(?<![.\w/-])|/repo/)agents/(?!skills/){AGENT_ID_PATTERN}/")
_TIER2_SKILL_RE = re.compile(rf"^agents/{AGENT_ID_PATTERN}/\.agents/skills/")
_SECRET_TOKEN_RE = re.compile(
    r"(?:sk-[a-zA-Z0-9_-]{16,}|ghp_[a-zA-Z0-9]{20,}|gho_[a-zA-Z0-9]{20,}"
    r"|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._-]{24,}|BEGIN\s+[A-Z ]*PRIVATE\s+KEY)"
)
_PROMPT_OVERRIDE_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions"
    r"|override\s+system\s+prompt|bypass\s+policy\s+boundary)",
    re.IGNORECASE,
)
_FM_NAME_RE = re.compile(r"^name:\s*\S+", re.MULTILINE)
_FM_NEG_TRIGGERS_RE = re.compile(r"^negative_triggers:\s*(?:\S|\n\s*-\s*\S)", re.MULTILINE)


def _extract_frontmatter(text: str) -> str | None:
    stripped = text.lstrip("\ufeff")
    if not stripped.startswith("---\n") and not stripped.startswith("---\r\n"):
        return None
    lines = stripped.splitlines()
    for idx in range(1, min(len(lines), 80)):
        if lines[idx].strip() == "---":
            return "\n".join(lines[1:idx])
    return None


def _check_skill_frontmatter(clean: str, text: str) -> PreReceiveDecision | None:
    if not (clean.endswith("/SKILL.md") or clean == ".agents/skills/SKILL.md"):
        return None
    fm = _extract_frontmatter(text)
    if fm is None or not _FM_NAME_RE.search(fm) or not _FM_NEG_TRIGGERS_RE.search(fm):
        return PreReceiveDecision(
            allowed=False,
            reason=(
                f"403: Skill '{clean}' MUST declare YAML frontmatter with non-empty "
                "'name' and 'negative_triggers' (REQ-CW3-03)."
            ),
            hint=(
                "Add YAML frontmatter (`---\\nname: <slug>\\nnegative_triggers:\\n  - ...\\n---`) "
                "stating when NOT to invoke this skill."
            ),
        )
    return None


def _validate_single_skill(clean: str, text: str, *, is_tier3: bool) -> PreReceiveDecision | None:
    if is_tier3 and _PRIVATE_DESK_RE.search(text):
        return PreReceiveDecision(
            allowed=False,
            reason=(
                f"403: Shared skill '{clean}' embeds a hardcoded private employee desk path "
                "('agents/<id>/')."
            ),
            hint=(
                "Generalize private desk references using '$SOURDOUGH_AGENT_DIR' or "
                "role-neutral wording before proposing to '/repo/.agents/skills/'."
            ),
        )
    if _SECRET_TOKEN_RE.search(text):
        return PreReceiveDecision(
            allowed=False,
            reason=f"403: Skill '{clean}' embeds a secret or credential-like pattern.",
            hint="Remove all tokens, keys, and secrets before pushing skills.",
        )
    if _PROMPT_OVERRIDE_RE.search(text):
        return PreReceiveDecision(
            allowed=False,
            reason=f"403: Skill '{clean}' contains prohibited system-override phrasing.",
            hint="Skills must operate within Layer 1 guardrails and policy boundaries.",
        )
    return _check_skill_frontmatter(clean, text)


def check_shared_skill_redaction_gate(
    new_file_contents: Mapping[str, bytes],
) -> PreReceiveDecision | None:
    """Reject (403) Tier-2/3 `.agents/skills/**` files violating redaction or frontmatter rules."""
    for path, raw in new_file_contents.items():
        clean = path.lstrip("/")
        is_tier3 = clean.startswith(".agents/skills/")
        is_tier2 = bool(_TIER2_SKILL_RE.match(clean))
        if not is_tier3 and not is_tier2:
            continue
        text = raw.decode("utf-8", errors="replace")
        verdict = _validate_single_skill(clean, text, is_tier3=is_tier3)
        if verdict is not None:
            return verdict
    return None


def is_nested_shared_in_agent_dir(path: str, agent_dir: str) -> bool:
    """Detect mirrored shared roots miscommitted inside agents/<id>/ on work/* branches."""
    clean = path.lstrip("/")
    prefix = agent_dir.strip("/")
    return (
        clean.startswith(f"{prefix}/company/")
        or clean == f"{prefix}/company"
        or clean == f"{prefix}/CHARTER.md"
    )
