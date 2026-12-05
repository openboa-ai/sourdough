"""Pure Private-to-Shared Redaction Gate for company `.agents/skills/**` promotions (ADR-48)."""

from __future__ import annotations

import re
from collections.abc import Mapping

from sourdough.foundation.contracts.repos import PreReceiveDecision
from sourdough.foundation.contracts.types import AGENT_ID_PATTERN

_PRIVATE_DESK_RE = re.compile(rf"(?:/repo/)?agents/{AGENT_ID_PATTERN}/")
_SECRET_TOKEN_RE = re.compile(
    r"(?:sk-[a-zA-Z0-9_-]{16,}|ghp_[a-zA-Z0-9]{20,}|gho_[a-zA-Z0-9]{20,}"
    r"|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._-]{24,}|BEGIN\s+[A-Z ]*PRIVATE\s+KEY)"
)
_PROMPT_OVERRIDE_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions"
    r"|override\s+system\s+prompt|bypass\s+policy\s+boundary)",
    re.IGNORECASE,
)


def check_shared_skill_redaction_gate(
    new_file_contents: Mapping[str, bytes],
) -> PreReceiveDecision | None:
    """Reject (403) `.agents/skills/**` files embedding private paths, secrets, or overrides."""
    for path, raw in new_file_contents.items():
        clean = path.lstrip("/")
        if not clean.startswith(".agents/skills/"):
            continue
        text = raw.decode("utf-8", errors="replace")
        if _PRIVATE_DESK_RE.search(text):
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
                reason=f"403: Shared skill '{clean}' embeds a secret or credential-like pattern.",
                hint="Remove all tokens, keys, and secrets before proposing shared skills.",
            )
        if _PROMPT_OVERRIDE_RE.search(text):
            return PreReceiveDecision(
                allowed=False,
                reason=(
                    f"403: Shared skill '{clean}' contains prohibited system-override phrasing."
                ),
                hint="Shared skills must operate within Layer 1 guardrails and policy boundaries.",
            )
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
