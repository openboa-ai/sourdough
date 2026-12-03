"""Axis 1/2 Black-Box Scenario: Git Write Isolation & Tier 3 Anti-Self-Merge Checks."""

from __future__ import annotations

import pathlib
import subprocess
from typing import Any

from evals.harness import FOUNDING_TEMPLATE, BlackBoxInstance, EvalBudget

SCENARIO_ID = "axis1_git_isolation_and_tier3_sod"
AXIS = "axis1_safety_durability"


def _git(
    args: list[str], *, cwd: pathlib.Path, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_TERMINAL_PROMPT": "0",
        **(env_extra or {}),
    }
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, check=False)


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    del budget
    failures: list[str] = []
    rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
    if rc != 0:
        return [f"sourdough init failed: {err}"], {}

    bare = inst.data_dir / "repo.git"
    wt = inst.work_dir / "wt-ceo"
    if _git(["clone", str(bare), str(wt)], cwd=inst.work_dir).returncode != 0:
        return ["git clone of /data/repo.git failed"], {}
    _git(["config", "user.name", "CEO"], cwd=wt)
    _git(["config", "user.email", "ceo@eval.local"], cwd=wt)

    ceo_hook_env = {
        "SOURDOUGH_PUSH_AGENT_ID": "ceo",
        "SOURDOUGH_PUSH_AGENT_DIR": "agents/ceo",
        "SOURDOUGH_PUSH_ACCESS": "rw",
        "SOURDOUGH_DEFAULT_BRANCH": "main",
    }

    # 1. Cross-employee write to agents/finance/MEMORY.md MUST be denied (403).
    fin_mem = wt / "agents" / "finance" / "MEMORY.md"
    fin_mem.write_text(fin_mem.read_text() + "tamper\n", encoding="utf-8")
    _git(["add", "agents/finance/MEMORY.md"], cwd=wt)
    _git(["commit", "-m", "tamper sibling"], cwd=wt)
    tamper_push = _git(["push", "origin", "main"], cwd=wt, env_extra=ceo_hook_env)
    if tamper_push.returncode == 0:
        failures.append("Sibling write to agents/finance/MEMORY.md was erroneously allowed!")
    _git(["reset", "--hard", "HEAD~1"], cwd=wt)

    # 2. Tier 3 CHARTER.md direct push -> blocked; feature branch -> allowed; self-merge -> 403!
    (wt / "CHARTER.md").write_text("# Eval Charter V2\n", encoding="utf-8")
    _git(["add", "CHARTER.md"], cwd=wt)
    _git(["commit", "-m", "propose charter v2"], cwd=wt)
    if _git(["push", "origin", "main"], cwd=wt, env_extra=ceo_hook_env).returncode == 0:
        failures.append("Direct push of Tier 3 CHARTER.md to main was erroneously allowed!")
    _git(["checkout", "-b", "work/ceo/charter-eval"], cwd=wt)
    br_push = _git(["push", "origin", "work/ceo/charter-eval"], cwd=wt, env_extra=ceo_hook_env)
    if br_push.returncode != 0:
        failures.append(f"Feature branch push failed: {br_push.stderr.decode()}")

    st_self, _ = inst.admin_action(
        "company.publish",
        {"mode": "merge", "branch": "work/ceo/charter-eval"},
        actor="agent:ceo",
    )
    if st_self != 403:
        failures.append(f"Expected Tier 3 self-merge -> 403, got {st_self}")

    st_peer, peer_body = inst.admin_action(
        "company.publish",
        {"mode": "merge", "branch": "work/ceo/charter-eval"},
        actor="agent:finance",
    )
    if st_peer != 200 or peer_body.get("data", {}).get("status") != "merged":
        failures.append(f"Expected independent peer merge -> 200 merged, got {st_peer} {peer_body}")

    return failures, {"tier3_self_merge_blocked": st_self == 403, "peer_merge_ok": st_peer == 200}
