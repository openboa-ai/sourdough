"""Pure Functional Core native Git pre-receive policy gate."""

from __future__ import annotations

import pathlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from sourdough.foundation.checks_config import CHECKS_MANIFEST_FILE
from sourdough.foundation.contracts.repos import PreReceiveDecision
from sourdough.foundation.managed_controls import (
    POLICY_FILES_PREFIX,
    validate_repo_hard_control_files,
)
from sourdough.foundation.protected_paths import PROTECTED_PATHS_CONFIG_FILE, is_oracle_path
from sourdough.runtime.repos.skill_gate import (
    check_shared_skill_redaction_gate,
    is_nested_shared_in_agent_dir,
)

MAX_PERSONAL_DOC_LINES = 200
MAX_PERSONAL_DOC_BYTES = 16 * 1024
MAX_CONSOLIDATION_DROP_RATIO = 0.5

TIER3_EXACT_PATHS = frozenset({"CHARTER.md", "AGENTS.md"})
TIER3_PREFIXES = (".agents/skills/", ".sourdough/")


@dataclass(frozen=True, slots=True)
class PushEvaluationInput:
    """Pure input describing one Git ref update evaluated inside Plane 1 pre-receive."""

    agent_id: str
    agent_dir: str
    ref_name: str
    access: Literal["ro", "rw"]
    is_fast_forward: bool
    changed_files: tuple[str, ...]
    new_file_contents: Mapping[str, bytes] = field(default_factory=dict)
    old_file_contents: Mapping[str, bytes] = field(default_factory=dict)
    old_memory_lines: int | None = None
    is_consolidation: bool = False
    shift_id: str = ""
    default_branch: str = "main"


def touches_tier3_paths(paths: Sequence[str]) -> bool:
    """Return True if any changed file is a Tier 3 company governance file (no self-merge)."""
    for path in paths:
        clean = path.lstrip("/")
        if clean in TIER3_EXACT_PATHS or clean.startswith(TIER3_PREFIXES):
            return True
    return False


def _is_own_agent_path(path: str, agent_dir: str) -> bool:
    prefix = agent_dir.strip("/") + "/"
    return path.lstrip("/").startswith(prefix)


def _is_sibling_agent_path(path: str, agent_dir: str) -> bool:
    clean = path.lstrip("/")
    return clean.startswith("agents/") and not _is_own_agent_path(clean, agent_dir)


def _check_personal_doc_guards(req: PushEvaluationInput) -> PreReceiveDecision | None:
    prefix = req.agent_dir.strip("/")
    capped_paths = {f"{prefix}/AGENTS.md", f"{prefix}/MEMORY.md"}
    memory_path = f"{prefix}/MEMORY.md"
    for path, content in req.new_file_contents.items():
        clean = path.lstrip("/")
        if clean not in capped_paths:
            continue
        line_count = len(content.splitlines())
        if line_count > MAX_PERSONAL_DOC_LINES or len(content) > MAX_PERSONAL_DOC_BYTES:
            return PreReceiveDecision(
                allowed=False,
                reason=(
                    f"403: '{clean}' exceeds size cap "
                    f"({line_count} lines / {len(content)} bytes; "
                    f"limit {MAX_PERSONAL_DOC_LINES} lines / {MAX_PERSONAL_DOC_BYTES} bytes)."
                ),
                hint="Move detailed notes into memory/<topic>.md and keep the index concise.",
            )
        if (
            clean == memory_path
            and req.is_consolidation
            and req.old_memory_lines
            and req.old_memory_lines > 0
        ):
            drop_ratio = (req.old_memory_lines - line_count) / req.old_memory_lines
            if drop_ratio > MAX_CONSOLIDATION_DROP_RATIO:
                divert = f"consolidation-review/{req.agent_id}/{req.shift_id or 'review'}"
                return PreReceiveDecision(
                    allowed=False,
                    reason=(
                        f"403: Consolidation dropped '{clean}' by {drop_ratio:.0%} (> 50%). "
                        f"Diverting to '{divert}' for review."
                    ),
                    hint=(
                        f"Push consolidation commit to '{divert}' "
                        f"instead of '{req.default_branch}'."
                    ),
                    divert_branch=divert,
                )
    return None


def _allowed_feature_branch(ref_name: str, agent_id: str) -> bool:
    allowed_prefixes = (
        f"refs/heads/work/{agent_id}/",
        f"refs/heads/conflict/{agent_id}/",
        f"refs/heads/consolidation-review/{agent_id}/",
    )
    return ref_name.startswith(allowed_prefixes)


def _check_policy_and_oracle_guards(req: PushEvaluationInput) -> PreReceiveDecision | None:
    oracle_paths = [p for p in req.changed_files if is_oracle_path(p)]
    if oracle_paths:
        return PreReceiveDecision(
            allowed=False,
            reason=(
                f"403: Held-out oracle path(s) cannot be modified by agent pushes: "
                f"{', '.join(oracle_paths[:5])}."
            ),
            hint="Only Board operators may author or update '.sourdough/oracles/**'.",
        )
    policy_errors = validate_repo_hard_control_files(req.new_file_contents, req.old_file_contents)
    if policy_errors:
        return PreReceiveDecision(
            allowed=False,
            reason=f"403: Policy/hard-control gate failed: {'; '.join(policy_errors[:3])}",
            hint=(
                "Ensure all '.sourdough/policies/*.json' assertions pass and "
                "Hard Controls are not weakened."
            ),
        )
    return None


def _check_feature_branch_policy(req: PushEvaluationInput) -> PreReceiveDecision:
    if not _allowed_feature_branch(req.ref_name, req.agent_id):
        return PreReceiveDecision(
            allowed=False,
            reason=f"403: Unauthorized branch push '{req.ref_name}'.",
            hint=f"Use 'work/{req.agent_id}/<slug>' for shared changes.",
        )
    if not req.is_fast_forward:
        return PreReceiveDecision(
            allowed=False,
            reason="403: Force/non-fast-forward branch pushes are prohibited.",
            hint="Create a new branch slug or fast-forward cleanly.",
        )
    if req.ref_name.startswith(f"refs/heads/work/{req.agent_id}/"):
        nested = [p for p in req.changed_files if is_nested_shared_in_agent_dir(p, req.agent_dir)]
        if nested:
            prefix = req.agent_dir.strip("/")
            return PreReceiveDecision(
                allowed=False,
                reason=(
                    f"403: Shared deliverable paths cannot be nested inside '{prefix}/' "
                    f"on a work branch: {', '.join(nested[:5])}."
                ),
                hint=(
                    "Place shared deliverables under '/repo/company/...' or '/repo/CHARTER.md' "
                    "(use $SOURDOUGH_REPO_ROOT), not relative to your personal directory."
                ),
            )
        return (
            _check_policy_and_oracle_guards(req)
            or _check_personal_doc_guards(req)
            or check_shared_skill_redaction_gate(req.new_file_contents)
            or PreReceiveDecision(allowed=True)
        )
    return _check_policy_and_oracle_guards(req) or PreReceiveDecision(allowed=True)


def evaluate_push_policy(req: PushEvaluationInput) -> PreReceiveDecision:
    """Evaluate Plane 1 native Git pre-receive rules deterministically."""
    if req.access != "rw":
        return PreReceiveDecision(
            allowed=False,
            reason="403: Repository mount is read-only for this shift.",
            hint="No Git push is permitted on read-only shifts.",
        )
    for path in req.changed_files:
        if _is_sibling_agent_path(path, req.agent_dir):
            return PreReceiveDecision(
                allowed=False,
                reason=f"403: Cross-employee write to '{path}' is prohibited.",
                hint=f"Employees may only write under '{req.agent_dir}/' or shared company paths.",
            )
    if req.ref_name != f"refs/heads/{req.default_branch}":
        return _check_feature_branch_policy(req)
    if not req.is_fast_forward:
        return PreReceiveDecision(
            allowed=False,
            reason=f"403: Force/non-fast-forward push to '{req.default_branch}' is prohibited.",
            hint=f"Run 'git pull --rebase origin {req.default_branch}' before pushing.",
        )
    non_personal = [p for p in req.changed_files if not _is_own_agent_path(p, req.agent_dir)]
    if non_personal:
        return PreReceiveDecision(
            allowed=False,
            reason=(
                f"403: Direct push to '{req.default_branch}' cannot modify shared paths: "
                f"{', '.join(non_personal[:5])}."
            ),
            hint=f"Push to 'work/{req.agent_id}/<slug>' and run 'sd call company.publish'.",
        )
    return (
        _check_personal_doc_guards(req)
        or check_shared_skill_redaction_gate(req.new_file_contents)
        or PreReceiveDecision(allowed=True)
    )


def _is_inspected_governance_path(path: str) -> bool:
    clean = path.lstrip("/")
    return clean in {CHECKS_MANIFEST_FILE, PROTECTED_PATHS_CONFIG_FILE} or (
        clean.startswith(POLICY_FILES_PREFIX) and clean.endswith(".json")
    )


def _list_changed_files(old_sha: str, new_sha: str, default_branch: str) -> tuple[str, ...]:
    import subprocess

    zero = "0" * 40
    if old_sha != zero:
        out = subprocess.check_output(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "diff",
                "--no-renames",
                "--name-only",
                f"{old_sha}..{new_sha}",
            ],
            text=True,
            timeout=15.0,
        )
        return tuple(f for f in out.splitlines() if f)
    has_base = (
        subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/heads/{default_branch}"],
            capture_output=True,
            check=False,
            timeout=15.0,
        ).returncode
        == 0
    )
    if has_base:
        diff_proc = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "diff",
                "--no-renames",
                "--name-only",
                f"{default_branch}...{new_sha}",
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=15.0,
        )
        if diff_proc.returncode == 0:
            return tuple(f for f in diff_proc.stdout.splitlines() if f)
    out = subprocess.check_output(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "diff-tree",
            "--root",
            "--no-commit-id",
            "--name-only",
            "-r",
            new_sha,
        ],
        text=True,
        timeout=15.0,
    )
    return tuple(f for f in out.splitlines() if f)


def _inspect_git_update(
    old_sha: str,
    new_sha: str,
    agent_dir: str,
    *,
    is_consolidation: bool,
    default_branch: str = "main",
) -> tuple[bool, tuple[str, ...], dict[str, bytes], dict[str, bytes], int | None]:
    import subprocess

    zero = "0" * 40
    is_ff = (
        True
        if old_sha == zero
        else subprocess.run(
            ["git", "merge-base", "--is-ancestor", old_sha, new_sha],
            check=False,
            timeout=15.0,
        ).returncode
        == 0
    )
    files = _list_changed_files(old_sha, new_sha, default_branch)
    contents: dict[str, bytes] = {}
    old_contents: dict[str, bytes] = {}
    targets = {f"{agent_dir}/AGENTS.md", f"{agent_dir}/MEMORY.md"}
    base_ref = default_branch if old_sha == zero else old_sha
    for path in files:
        is_gov = _is_inspected_governance_path(path)
        if path in targets or "/.agents/skills/" in f"/{path}" or is_gov:
            p = subprocess.run(
                ["git", "show", f"{new_sha}:{path}"],
                capture_output=True,
                check=False,
                timeout=15.0,
            )
            if p.returncode == 0:
                contents[path] = p.stdout
        if is_gov:
            prev = subprocess.run(
                ["git", "show", f"{base_ref}:{path}"],
                capture_output=True,
                check=False,
                timeout=15.0,
            )
            if prev.returncode == 0:
                old_contents[path] = prev.stdout
    old_mem: int | None = None
    if is_consolidation and old_sha != zero:
        p = subprocess.run(
            ["git", "show", f"{old_sha}:{agent_dir}/MEMORY.md"],
            capture_output=True,
            check=False,
            timeout=15.0,
        )
        if p.returncode == 0:
            old_mem = len(p.stdout.splitlines())
    return is_ff, files, contents, old_contents, old_mem


def run_hook_from_stdin() -> int:
    """Execute native Git pre-receive validation reading ref updates from stdin."""
    import os
    import sys

    if os.environ.get("SOURDOUGH_BYPASS_HOOK") == "1":
        return 0
    agent_id = os.environ.get("SOURDOUGH_PUSH_AGENT_ID", "")
    if not agent_id:
        sys.stderr.write("403: Missing Plane 1 push identity.\n")
        return 1
    agent_dir = os.environ.get("SOURDOUGH_PUSH_AGENT_DIR", f"agents/{agent_id}")
    access: Literal["ro", "rw"] = (
        "rw" if os.environ.get("SOURDOUGH_PUSH_ACCESS", "ro") == "rw" else "ro"
    )
    is_cons = os.environ.get("SOURDOUGH_PUSH_CONSOLIDATION", "0") == "1"
    shift_id = os.environ.get("SOURDOUGH_PUSH_SHIFT_ID", "")
    default_br = os.environ.get("SOURDOUGH_DEFAULT_BRANCH", "main")
    zero = "0" * 40

    for raw in sys.stdin:
        parts = raw.strip().split()
        if len(parts) != 3:
            continue
        old_sha, new_sha, ref_name = parts
        if new_sha == zero:
            sys.stderr.write("403: Branch deletion via sandbox push is prohibited.\n")
            return 1
        is_ff, files, contents, old_contents, old_mem = _inspect_git_update(
            old_sha, new_sha, agent_dir, is_consolidation=is_cons, default_branch=default_br
        )
        dec = evaluate_push_policy(
            PushEvaluationInput(
                agent_id=agent_id,
                agent_dir=agent_dir,
                ref_name=ref_name,
                access=access,
                is_fast_forward=is_ff,
                changed_files=files,
                new_file_contents=contents,
                old_file_contents=old_contents,
                old_memory_lines=old_mem,
                is_consolidation=is_cons,
                shift_id=shift_id,
                default_branch=default_br,
            )
        )
        if not dec.allowed:
            sys.stderr.write(f"{dec.reason}\n")
            if dec.hint:
                sys.stderr.write(f"{dec.hint}\n")
            return 1
    return 0


def render_pre_receive_hook(python_executable: str) -> str:
    """Render a minimal native Git pre-receive hook invoking run_hook_from_stdin()."""
    return (
        f"#!{python_executable}\n"
        "import sys\n"
        "from sourdough.runtime.repos.pre_receive import run_hook_from_stdin\n"
        "sys.exit(run_hook_from_stdin())\n"
    )


def install_pre_receive_hook(bare_repo_path: pathlib.Path) -> None:
    """Install executable native Git pre-receive hook into a bare repository."""
    import sys

    hook_path = bare_repo_path / "hooks" / "pre-receive"
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    hook_path.write_text(render_pre_receive_hook(sys.executable), encoding="utf-8")
    hook_path.chmod(0o755)
