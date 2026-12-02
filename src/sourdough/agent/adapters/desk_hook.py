"""Lightweight stdlib-only CLI PreToolUse / BeforeTool guardrail hook for Sourdough Desks.

Executed by local CLI harnesses (`codex` PreToolUse, `gemini` BeforeTool) via `python -I`.
Provides fast pre-execution feedback for protected paths, MEMORY.md caps, raw secret
patterns, and active Pause sentinels; OS kernel sandboxes and Zone 2 post-shift
finalization remain the authoritative enforcement boundaries.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

_MEMORY_MD_MAX_LINES = 200
_MEMORY_MD_MAX_BYTES = 24_576
_MEMORY_CURATED_MAX_FILES = 256
_MEMORY_CURATED_MAX_BYTES = 4_194_304
_PROTECTED_PREFIXES = (".git", ".harness", "skills")
_PROTECTED_EXACT = frozenset({"AGENTS.md", ".gitignore"})
_DAILY_LOG_RE = re.compile(r"^memory/\d{4}-\d{2}-\d{2}\.md$")
_CANONICAL_CURATED_RE = re.compile(
    r"^memory/(?:topics|tasks|procedures)/[a-z0-9][a-z0-9_-]{0,63}\.md$"
)
_WRITE_TOOL_HINTS = ("write", "edit", "replace", "patch", "apply", "create", "delete")
_SHELL_TOOL_HINTS = ("bash", "shell", "exec", "command", "terminal")

_SECRET_PATTERNS = (
    re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{24,}\b"),
)


def _normalize_relpath(raw_path: str, desk_root: Path | None) -> str | None:
    clean = raw_path.strip().replace("\\", "/")
    if not clean:
        return None
    if desk_root is not None:
        try:
            cand = Path(clean)
            if not cand.is_absolute():
                cand = desk_root / cand
            rel = cand.resolve(strict=False).relative_to(desk_root.resolve())
            return rel.as_posix()
        except ValueError:
            return "__OUTSIDE_DESK__"
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def _is_protected_path(rel: str, excluded_paths: frozenset[str]) -> str | None:
    if rel == "__OUTSIDE_DESK__":
        return "Target path is outside the employee Desk boundary."
    if rel in excluded_paths:
        return "Target file belongs to a different restricted channel scope."
    if rel in _PROTECTED_EXACT:
        return f"{rel} is read-only; edit MEMORY.md or memory/{{topics,tasks,procedures}}/<slug>.md instead."
    for pref in _PROTECTED_PREFIXES:
        if rel == pref or rel.startswith(f"{pref}/"):
            return f"{pref}/ is protected; edit MEMORY.md or memory/{{topics,tasks,procedures}}/<slug>.md instead."
    if _DAILY_LOG_RE.fullmatch(rel) is not None:
        return (
            "Daily episodic logs (memory/YYYY-MM-DD.md) are append-only; use "
            "desk.write(mode='append') or edit memory/{topics,tasks,procedures}/<slug>.md."
        )
    if rel != "MEMORY.md" and _CANONICAL_CURATED_RE.fullmatch(rel) is None:
        return (
            "Native Desk writes are restricted to MEMORY.md or canonical "
            "memory/{topics,tasks,procedures}/<slug>.md files."
        )
    return None


def _desk_curated_quota_exceeded(desk_root: Path | None) -> str | None:
    if desk_root is None or not desk_root.is_dir():
        return None
    total_files = 0
    total_bytes = 0
    mem_md = desk_root / "MEMORY.md"
    try:
        if mem_md.exists() and not mem_md.is_symlink() and mem_md.is_file():
            total_files += 1
            total_bytes += int(mem_md.stat().st_size)
    except OSError:
        pass
    for sub in ("topics", "tasks", "procedures"):
        sub_dir = desk_root / "memory" / sub
        if not sub_dir.is_dir() or sub_dir.is_symlink():
            continue
        for dirpath, dirnames, filenames in os.walk(sub_dir, followlinks=False):
            dp = Path(dirpath)
            kept_dirs: list[str] = []
            for dname in dirnames:
                sub_p = dp / dname
                total_files += 1
                if total_files > _MEMORY_CURATED_MAX_FILES:
                    return (
                        "Desk curated memory quota exceeded (max 256 entries / 4 MiB); "
                        "consolidate or remove notes before writing more files."
                    )
                if not sub_p.is_symlink():
                    kept_dirs.append(dname)
            dirnames[:] = kept_dirs
            for fname in filenames:
                fp = dp / fname
                try:
                    st = os.lstat(fp)
                except OSError:
                    continue
                total_files += 1
                total_bytes += int(st.st_size)
                if (
                    total_files > _MEMORY_CURATED_MAX_FILES
                    or total_bytes > _MEMORY_CURATED_MAX_BYTES
                ):
                    return (
                        "Desk curated memory quota exceeded (max 256 entries / 4 MiB); "
                        "consolidate or remove notes before writing more files."
                    )
    return None


def _contains_secret(text: str) -> bool:
    return any(pat.search(text) is not None for pat in _SECRET_PATTERNS)


def _extract_candidate_paths(tool_input: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("path", "file_path", "target_file", "filename", "file", "dest"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            found.append(val.strip())
    patch_text = tool_input.get("patch") or tool_input.get("input")
    if isinstance(patch_text, str):
        for match in re.finditer(
            r"^\*\*\* (?:Update|Add|Delete) File:\s*(.+)$", patch_text, re.MULTILINE
        ):
            found.append(match.group(1).strip())
    return found


def _extract_written_text(tool_input: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("content", "new_string", "text", "patch", "input", "replacement"):
        val = tool_input.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
    return "\n".join(parts)


def evaluate_hook_payload(
    payload: dict[str, Any],
    *,
    desk_root: Path | None = None,
    excluded_paths: frozenset[str] = frozenset(),
    pause_sentinel: Path | None = None,
    desk_readonly: bool = False,
) -> tuple[bool, str]:
    """Return (allowed, reason) for a PreToolUse / BeforeTool payload."""
    if pause_sentinel is not None and pause_sentinel.exists():
        return False, "Company or agent is paused; tool execution is blocked."

    tool_name = str(payload.get("tool_name") or payload.get("name") or "").strip()
    tool_lower = tool_name.lower()
    raw_input = payload.get("tool_input") or payload.get("input") or {}
    tool_input: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}

    # Always allow read-only / MCP gateway tools to be evaluated by CompanyGateway directly.
    if tool_lower.startswith("mcp__sourdough") or tool_lower.startswith("sourdough__"):
        return True, ""

    is_shell = any(h in tool_lower for h in _SHELL_TOOL_HINTS)
    is_write = any(h in tool_lower for h in _WRITE_TOOL_HINTS)

    if desk_readonly and (is_write or is_shell):
        return (
            False,
            "Direct edits to live Desk memory are blocked during read-only/Dream shifts; "
            "use stage.write / stage.delete instead.",
        )

    if is_write or is_shell:
        quota_reason = _desk_curated_quota_exceeded(desk_root)
        if quota_reason is not None:
            return False, quota_reason

    if is_shell:
        cmd_text = str(tool_input.get("command") or tool_input.get("cmd") or "")
        for token in (".harness", "AGENTS.md", "skills/"):
            if token in cmd_text and any(
                op in cmd_text
                for op in (">", "rm ", "mv ", "cp ", "sed -i", "tee ", "chmod ")
            ):
                return (
                    False,
                    f"Shell mutation of protected Desk path '{token}' is blocked.",
                )
        if re.search(r"(^|\s)(\.git(/|\s|$))", cmd_text):
            return (
                False,
                "Direct manipulation of personal Desk .git internals is blocked.",
            )
        if re.search(
            r"(^|[;&|\s])(fallocate|truncate|mkfile|dd)\b|/dev/(zero|urandom)\b",
            cmd_text,
        ):
            return (
                False,
                "Disk-amplifying file allocation commands are blocked inside the employee Desk.",
            )
        if _contains_secret(cmd_text):
            return False, "Secret pattern detected in command; never embed raw secrets."
        return True, ""

    paths = _extract_candidate_paths(tool_input)
    written_text = _extract_written_text(tool_input)

    for raw_p in paths:
        rel = _normalize_relpath(raw_p, desk_root)
        if rel is None:
            continue
        if rel in excluded_paths:
            return False, "Target file belongs to a different restricted channel scope."
        if is_write:
            protected_reason = _is_protected_path(rel, excluded_paths)
            if protected_reason is not None:
                return False, protected_reason
            if rel == "MEMORY.md" and isinstance(tool_input.get("content"), str):
                content = str(tool_input["content"])
                line_count = len(content.splitlines())
                byte_len = len(content.encode("utf-8"))
                if line_count > _MEMORY_MD_MAX_LINES or byte_len > _MEMORY_MD_MAX_BYTES:
                    return (
                        False,
                        "MEMORY.md exceeds 200 lines / 24 KiB cap; move detailed notes to "
                        "memory/topics/<slug>.md or memory/tasks/<slug>.md.",
                    )

    if is_write and written_text and _contains_secret(written_text):
        return (
            False,
            "High-confidence secret pattern detected; never write raw secrets into Desk files.",
        )

    return True, ""


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0

    desk_env = os.environ.get("SOURDOUGH_DESK_ROOT", "").strip()
    desk_root = Path(desk_env) if desk_env else None
    excluded_raw = os.environ.get("SOURDOUGH_EXCLUDED_PATHS", "").strip()
    excluded: set[str] = set()
    if excluded_raw:
        try:
            parsed_ex = json.loads(excluded_raw)
            if isinstance(parsed_ex, list):
                excluded = {str(x).strip() for x in parsed_ex if str(x).strip()}
        except json.JSONDecodeError:
            pass
    sentinel_env = os.environ.get("SOURDOUGH_PAUSE_SENTINEL", "").strip()
    pause_sentinel = Path(sentinel_env) if sentinel_env else None
    desk_readonly = os.environ.get("SOURDOUGH_DESK_READONLY", "").strip() == "1"

    allowed, reason = evaluate_hook_payload(
        payload,
        desk_root=desk_root,
        excluded_paths=frozenset(excluded),
        pause_sentinel=pause_sentinel,
        desk_readonly=desk_readonly,
    )
    if allowed:
        return 0

    event_name = str(payload.get("hook_event_name") or "PreToolUse")
    out = {
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stderr.write(f"sourdough desk hook blocked: {reason}\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
