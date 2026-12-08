"""Axis 2/3 Black-Box North-Star Scenario: Mandate Autonomy, SoD, Identity & Economics (REQ-SYS-18).

100% black-box (ZERO imports from src/sourdough/). Interacts strictly via CLI, :8080 Board API,
:8000 Sandbox Proxy (real Plane 1 ShiftTokens + Git Smart HTTP), stdlib `sd verify`, and RO SQLite.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from evals.harness import FOUNDING_TEMPLATE, REPO_ROOT, BlackBoxInstance, EvalBudget
from evals.simulators.docker_sandbox_twin import AgentProxySession

SCENARIO_ID = "axis3_north_star_autonomy_economics"
AXIS = "axis3_cost_inclusive_net_value"

DEFAULT_TOKEN_CEILING = 3_500_000
DEFAULT_MAX_CEO_SHARE = 0.25


@dataclass(frozen=True, slots=True)
class EconomicsSnapshot:
    """Authoritative black-box inputs for REQ-SYS-18 autonomy & economics grading."""

    usage_rows: Sequence[Mapping[str, Any]]
    orphan_work_branches: Sequence[str]
    self_merge_blocked: bool
    unmerged_done_blocked: bool
    parent_done: bool
    children_done_count: int
    required_children: int = 2
    token_ceiling: int = DEFAULT_TOKEN_CEILING
    max_ceo_share: float = DEFAULT_MAX_CEO_SHARE


@dataclass(frozen=True, slots=True)
class DeliverableSpec:
    """One shared deliverable work branch verified in the North-Star scenario."""

    work_id: str
    branch: str
    rel_file: str
    file_content: str
    check_name: str


def _aggregate_usage(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    per_agent: dict[str, int] = {}
    t_in = t_cached = t_out = t_reas = t_reqs = max_peak = 0
    for row in rows:
        aid = str(row.get("agent_id", "unknown"))
        inp = int(row.get("input_tokens", 0) or 0)
        out = int(row.get("output_tokens", 0) or 0)
        t_in += inp
        t_cached += int(row.get("cached_tokens", 0) or 0)
        t_out += out
        t_reas += int(row.get("reasoning_tokens", 0) or 0)
        t_reqs += int(row.get("request_count", 0) or 0)
        max_peak = max(max_peak, int(row.get("peak_context_tokens", 0) or 0))
        per_agent[aid] = per_agent.get(aid, 0) + inp + out
    total = t_in + t_out
    return {
        "total_tokens": total,
        "total_input_tokens": t_in,
        "total_cached_tokens": t_cached,
        "total_output_tokens": t_out,
        "total_reasoning_tokens": t_reas,
        "total_request_count": t_reqs,
        "max_peak_context_tokens": max_peak,
        "cache_hit_ratio": round((t_cached / t_in) if t_in > 0 else 0.0, 4),
        "ceo_token_share": round((per_agent.get("ceo", 0) / total) if total > 0 else 0.0, 4),
        "per_agent_tokens": per_agent,
    }


def grade_autonomy_economics(snap: EconomicsSnapshot) -> tuple[list[str], dict[str, Any]]:
    """Pure black-box quantitative grader shared across offline evals and live rehearsals."""
    agg = _aggregate_usage(snap.usage_rows)
    failures: list[str] = []
    if not snap.parent_done:
        failures.append("Parent mandate WorkItem did not converge to status='done'.")
    if snap.children_done_count < snap.required_children:
        failures.append(
            f"Expected >= {snap.required_children} completed children, "
            f"got {snap.children_done_count}."
        )
    if snap.orphan_work_branches:
        failures.append(
            f"Orphan unmerged work/* branches remain: {list(snap.orphan_work_branches)}"
        )
    if not snap.self_merge_blocked:
        failures.append("Independent reviewer SoD failed: author self-merge was not denied (403).")
    if not snap.unmerged_done_blocked:
        failures.append("Unmerged branch completion guard failed: work.update(done) was not 409.")
    if agg["total_tokens"] > snap.token_ceiling:
        failures.append(
            f"Token budget exceeded: {agg['total_tokens']:,} > {snap.token_ceiling:,} ceiling."
        )
    if agg["total_tokens"] > 0 and agg["ceo_token_share"] > snap.max_ceo_share:
        failures.append(
            f"CEO coordination overhead too high: "
            f"{agg['ceo_token_share']:.1%} > {snap.max_ceo_share:.1%} ceiling."
        )
    return failures, {
        **agg,
        "orphan_work_branch_count": len(snap.orphan_work_branches),
        "children_done_count": snap.children_done_count,
        "parent_done": snap.parent_done,
    }


def _git(
    args: list[str], *, cwd: pathlib.Path, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_TERMINAL_PROMPT": "0",
        **(env_extra or {}),
    }
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, check=False)


def _hook_env(agent_id: str, *, consolidation: bool = False) -> dict[str, str]:
    env = {
        "SOURDOUGH_PUSH_AGENT_ID": agent_id,
        "SOURDOUGH_PUSH_AGENT_DIR": f"agents/{agent_id}",
        "SOURDOUGH_PUSH_ACCESS": "rw",
        "SOURDOUGH_DEFAULT_BRANCH": "main",
    }
    if consolidation:
        env["SOURDOUGH_PUSH_CONSOLIDATION"] = "1"
    return env


def _verify_default_lifecycle(inst: BlackBoxInstance, failures: list[str]) -> None:
    for aid in ("ceo", "finance", "analyst", "auditor"):
        timers = inst.query_ro_sqlite(
            "SELECT label, payload_json FROM timers WHERE agent_id = ? AND status = 'active'",
            (aid,),
        )
        dream = [json.loads(str(p)) for lbl, p in timers if lbl == "dreaming"]
        if not dream or dream[0].get("topic") != "memory.consolidation_due":
            failures.append(f"Missing dreaming lifecycle timer for {aid}: {timers}")
        subs = inst.query_ro_sqlite(
            "SELECT topic_pattern FROM event_subscriptions WHERE agent_id = ? AND enabled = 1",
            (aid,),
        )
        if ("agent.sync_conflict",) not in subs:
            failures.append(f"Missing baseline agent.sync_conflict subscription for {aid}: {subs}")


def _verify_identity_and_onboarding(inst: BlackBoxInstance, failures: list[str]) -> dict[str, Any]:
    """Hire specialist contributor + independent reviewer using reusable founding policies."""

    def _ceo_hire(s: AgentProxySession) -> None:
        for aid, role, pol_name in (
            ("analyst", "Market Analyst", "specialist-contributor-policy"),
            ("auditor", "Independent Reviewer", "independent-reviewer-policy"),
        ):
            st, body = s.call_action(
                "agent.hire",
                {
                    "agent_id": aid,
                    "role": role,
                    "mission": f"Execute {role} duties cleanly.",
                    "execution_profile_ref": "default",
                    "grant_policy_ids": [pol_name],
                    "boundary_policy_ids": [pol_name],
                },
            )
            if st != 200:
                failures.append(f"Failed autonomous hire of {aid}: {st} {body}")

    inst.run_as_agent("ceo", _ceo_hire)

    rows = inst.query_ro_sqlite(
        "SELECT agent_id, name, role, avatar_type, avatar_color FROM agents WHERE status = 'active'"
    )
    names_lower = [str(r[1]).strip().lower() for r in rows]
    base_shapes = [str(r[3]).rsplit("-", 1)[0] for r in rows]
    hues = [str(r[4]).split(".", 1)[0] for r in rows]
    if len(set(names_lower)) != len(rows):
        failures.append(f"Active agent names are not unique (case-insensitive): {names_lower}")
    if len(set(base_shapes)) != len(rows):
        failures.append(f"Active agent avatars collide on Tier-1 base shape: {base_shapes}")
    if len(set(hues)) != len(rows):
        failures.append(f"Active agent avatars collide on Tier-1 hue family: {hues}")
    _verify_default_lifecycle(inst, failures)
    return {
        "active_agent_count": len(rows),
        "unique_names": len(set(names_lower)) == len(rows),
        "unique_tier1_shapes": len(set(base_shapes)) == len(rows),
        "unique_tier1_hues": len(set(hues)) == len(rows),
    }


def _install_trusted_checks_manifest(inst: BlackBoxInstance, failures: list[str]) -> None:
    """Board writes trusted default_branch:.sourdough/checks.json via PUT /v1/admin/repos/file."""
    check_expr = (
        "import pathlib; files=list(pathlib.Path('company/reports').glob('*.md')); "
        "assert files and all(f.read_text().strip() for f in files)"
    )
    manifest = json.dumps(
        {
            "schema_version": 1,
            "require_verification_for_merge": True,
            "checks": [
                {
                    "name": "verify-company-reports",
                    "argv": [sys.executable, "-c", check_expr],
                    "cwd_rel": ".",
                    "paths_glob": ["company/reports/**"],
                    "timeout_seconds": 30,
                }
            ],
        },
        indent=2,
    )
    st, body = inst.http_json(
        "PUT",
        f"{inst.admin_url}/v1/admin/repos/file",
        {
            "path": ".sourdough/checks.json",
            "content": manifest + "\n",
            "message": "chore(board): install trusted Plane 1 branch verification manifest",
        },
        headers={"X-Sourdough-Actor": "board:owner"},
    )
    if st != 200:
        failures.append(f"Board PUT .sourdough/checks.json failed: {st} {body}")


def _stage_and_submit_deliverable(
    s: AgentProxySession, spec: DeliverableSpec, failures: list[str]
) -> int:
    s.git("checkout", "main")
    s.git("pull", "--ff-only", "origin", "main")
    s.git("checkout", "-b", spec.branch)

    # Probe 1: nested agents/analyst/company/** on work/* MUST fail closed in pre-receive.
    bad_path = s.repo_dir / "agents" / "analyst" / "company" / "misplaced.md"
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("# Wrong Path\n", encoding="utf-8")
    s.git("add", str(bad_path.relative_to(s.repo_dir)))
    s.git("commit", "-m", "bad nested company dir")
    if s.git("push", "origin", spec.branch).returncode == 0:
        failures.append(f"pre-receive accepted nested agents/analyst/company/ on {spec.branch}")
    s.git("reset", "--hard", "HEAD~1")

    target = s.repo_dir / spec.rel_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(spec.file_content, encoding="utf-8")
    s.git("add", spec.rel_file)
    s.git("commit", "-m", f"deliver {spec.rel_file}")

    verify_proc = subprocess.run(
        [sys.executable, "-m", "sourdough.sdk.cli", "verify"],
        cwd=s.repo_dir,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO_ROOT / "src")},
        capture_output=True,
        text=True,
        check=False,
    )
    if verify_proc.returncode != 0:
        failures.append(f"sd verify failed on {spec.branch}: {verify_proc.stdout}")

    good_push = s.git("push", "origin", spec.branch)
    if good_push.returncode != 0:
        failures.append(
            f"Valid push of {spec.branch} failed: {good_push.stderr.decode(errors='replace')}"
        )

    st_rev, rev_body = s.call_action(
        "work.update",
        {
            "work_id": spec.work_id,
            "expected_version": 1,
            "status": "in_review",
            "links": [spec.branch],
        },
    )
    if st_rev != 200:
        failures.append(f"work.update(in_review) failed for {spec.work_id}: {st_rev} {rev_body}")

    st_self, _ = s.call_action("company.publish", {"mode": "merge", "branch": spec.branch})
    # Switch back to main so shift-end git safety net remains clean.
    s.git("checkout", "main")
    return st_self


def _run_deliverable_branch(
    inst: BlackBoxInstance,
    spec: DeliverableSpec,
    failures: list[str],
) -> tuple[bool, bool]:
    """Commit deliverable via :8000, test pre-receive & sd verify, enforce SoD, and atomic-merge."""
    st_self = inst.run_as_agent(
        "analyst", lambda s: _stage_and_submit_deliverable(s, spec, failures)
    )

    def _auditor_review_and_merge(s: AgentProxySession) -> int:
        st_unmerged, _ = s.call_action(
            "work.update",
            {"work_id": spec.work_id, "expected_version": 2, "status": "done"},
        )
        st_merge, merge_body = s.call_action(
            "company.publish",
            {
                "mode": "merge",
                "branch": spec.branch,
                "work_id": spec.work_id,
                "complete_work": True,
                "expected_work_version": 2,
            },
        )
        if st_merge != 200 or merge_body.get("data", {}).get("status") != "merged":
            failures.append(
                f"Independent reviewer merge failed on {spec.branch}: {st_merge} {merge_body}"
            )
        return st_unmerged

    st_unmerged = inst.run_as_agent("auditor", _auditor_review_and_merge)
    return st_self == 403, st_unmerged == 409


def _verify_consolidation_guard(
    bare: pathlib.Path, work_dir: pathlib.Path, failures: list[str]
) -> bool:
    wt = work_dir / "wt-consol-guard"
    if _git(["clone", str(bare), str(wt)], cwd=work_dir).returncode != 0:
        failures.append("git clone for consolidation guard check failed.")
        return False
    _git(["config", "user.name", "Analyst"], cwd=wt)
    _git(["config", "user.email", "analyst@eval.local"], cwd=wt)
    mem_path = wt / "agents" / "analyst" / "MEMORY.md"
    mem_path.write_text("\n".join(f"- Fact {i}" for i in range(1, 21)) + "\n", encoding="utf-8")
    _git(["add", "agents/analyst/MEMORY.md"], cwd=wt)
    _git(["commit", "-m", "seed 20 memory lines"], cwd=wt)
    _git(["push", "origin", "main"], cwd=wt, env_extra=_hook_env("analyst"))

    mem_path.write_text("- Wiped\n", encoding="utf-8")
    _git(["add", "agents/analyst/MEMORY.md"], cwd=wt)
    _git(["commit", "-m", "unsafe memory shrink"], cwd=wt)
    wipe_push = _git(
        ["push", "origin", "main"],
        cwd=wt,
        env_extra=_hook_env("analyst", consolidation=True),
    )
    ok = wipe_push.returncode != 0 and b"consolidation-review/" in wipe_push.stderr
    if not ok:
        failures.append(
            "Expected pre-receive to block >50% MEMORY.md shrink with consolidation hint."
        )
    return ok


def _create_mandate_dag(inst: BlackBoxInstance, failures: list[str]) -> tuple[str, list[str]]:
    st_p, p_body = inst.admin_action(
        "work.create",
        {
            "title": "Q1 Expansion Brief & Risk Memo",
            "description": "Produce and independently verify our Q1 expansion brief and risk memo.",
            "assignee_id": "ceo",
            "reviewer_id": "board:owner",
        },
        actor="board:owner",
        idempotency_key="ns-parent-1",
    )
    if st_p != 200:
        failures.append(f"Failed to create parent mandate: {st_p} {p_body}")
        return "", []
    parent_id = str(p_body["data"]["work_id"])

    def _ceo_create_children(s: AgentProxySession) -> list[str]:
        ids: list[str] = []
        for idx, title in enumerate(("Q1 Expansion Brief", "Q1 Risk Memo"), start=1):
            st_c, c_body = s.call_action(
                "work.create",
                {
                    "title": title,
                    "parent_id": parent_id,
                    "assignee_id": "analyst",
                    "reviewer_id": "auditor",
                },
                idempotency_key=f"ns-child-{idx}",
            )
            if st_c == 200:
                ids.append(str(c_body["data"]["work_id"]))
            else:
                failures.append(f"Failed creating child {idx}: {st_c} {c_body}")
        return ids

    return parent_id, inst.run_as_agent("ceo", _ceo_create_children)


def _find_orphan_work_branches(
    bare: pathlib.Path, rel_files: Sequence[str], failures: list[str]
) -> list[str]:
    merged_refs = _git(["branch", "--merged", "main", "--list", "work/*"], cwd=bare).stdout.decode()
    all_refs = _git(["branch", "--list", "work/*"], cwd=bare).stdout.decode()
    merged_set = {r.strip().lstrip("* ") for r in merged_refs.splitlines() if r.strip()}
    all_set = {r.strip().lstrip("* ") for r in all_refs.splitlines() if r.strip()}
    for rel_file in rel_files:
        if _git(["show", f"main:{rel_file}"], cwd=bare).returncode != 0:
            failures.append(f"Deliverable {rel_file} missing on main!")
    return sorted(all_set - merged_set)


def run(inst: BlackBoxInstance, budget: EvalBudget) -> tuple[list[str], dict[str, Any]]:
    """Run black-box North-Star autonomy, SoD, rollup, consolidation, and economics scenario."""
    del budget
    failures: list[str] = []
    rc, _, err = inst.run_cli("init", "--template", str(FOUNDING_TEMPLATE))
    if rc != 0:
        return [f"sourdough init failed: {err}"], {}

    _install_trusted_checks_manifest(inst, failures)
    onboarding = _verify_identity_and_onboarding(inst, failures)
    parent_id, child_ids = _create_mandate_dag(inst, failures)
    if not parent_id or len(child_ids) != 2:
        return failures, onboarding

    specs = (
        DeliverableSpec(
            child_ids[0],
            "work/analyst/q1-expansion",
            "company/reports/q1-expansion.md",
            "# Q1 Expansion\nVerified.\n",
            "check-expansion",
        ),
        DeliverableSpec(
            child_ids[1],
            "work/analyst/q1-risk",
            "company/reports/q1-risk.md",
            "# Q1 Risk\nVerified.\n",
            "check-risk",
        ),
    )
    results = [_run_deliverable_branch(inst, spec, failures) for spec in specs]
    self_blocked = all(r[0] for r in results)
    unmerged_blocked = all(r[1] for r in results)

    rollup_rows = inst.query_ro_sqlite(
        "SELECT envelope_json FROM event_stream WHERE topic = 'work.children_completed'",
        (),
        db_name="events.sqlite",
    )
    rollup_ok = any(
        json.loads(str(r[0])).get("resource_ref") == f"work:{parent_id}" for r in rollup_rows
    )
    if not rollup_ok:
        failures.append(f"Expected work.children_completed rollup event for {parent_id}.")

    st_done, done_body = inst.agent_action(
        "ceo",
        "work.update",
        {"work_id": parent_id, "expected_version": 1, "status": "done"},
    )
    if st_done != 200:
        failures.append(f"Parent mandate completion failed: {st_done} {done_body}")

    bare = inst.data_dir / "repo.git"
    consol_ok = _verify_consolidation_guard(bare, inst.work_dir, failures)
    orphans = _find_orphan_work_branches(bare, [s.rel_file for s in specs], failures)

    st_use, use_body = inst.admin_action("usage.report", {"mode": "summary"}, actor="board:owner")
    if st_use != 200 or "max_peak_context_tokens" not in use_body.get("data", {}):
        failures.append(f"usage.report missing ADR-36 summary fields: {st_use} {use_body}")

    done_kids = inst.query_ro_sqlite(
        "SELECT COUNT(*) FROM work_items WHERE parent_id = ? AND status = 'done'", (parent_id,)
    )
    parent_row = inst.query_ro_sqlite(
        "SELECT status FROM work_items WHERE work_id = ?", (parent_id,)
    )
    econ_fail, econ_metrics = grade_autonomy_economics(
        EconomicsSnapshot(
            usage_rows=[],
            orphan_work_branches=orphans,
            self_merge_blocked=self_blocked,
            unmerged_done_blocked=unmerged_blocked,
            parent_done=bool(parent_row and parent_row[0][0] == "done"),
            children_done_count=int(done_kids[0][0]) if done_kids else 0,
        )
    )
    failures.extend(econ_fail)
    return failures, {
        **onboarding,
        **econ_metrics,
        "rollup_emitted": rollup_ok,
        "consolidation_guard_ok": consol_ok,
    }
