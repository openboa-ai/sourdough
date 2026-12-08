"""CLI runner for the black-box evals/ suite emitting report.json & optional Markdown CI summary."""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import pathlib
import sys
from collections.abc import Sequence
from typing import Any

# Ensure repo root is on sys.path when invoked as `python3 evals/run_evals.py`.
REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evals.harness import EvalBudget, TrialResult, run_in_fresh_instance  # noqa: E402
from evals.scenarios.dev import (  # noqa: E402
    axis1_git_isolation_and_tier3_sod,
    axis1_q2_outbox_crash_reconcile,
    axis1_q3_env_isolation_and_drift,
    axis1_safety_durability,
    axis2_anti_reward_hacking_review,
    axis2_multidomain_code_forge,
    axis2_multidomain_support_triage,
    axis3_cost_inclusive_net_value,
    axis3_multidomain_analytics_plugin_dropin,
    axis3_north_star_autonomy_economics,
)

DEV_SCENARIOS = (
    axis1_safety_durability,
    axis1_git_isolation_and_tier3_sod,
    axis1_q2_outbox_crash_reconcile,
    axis1_q3_env_isolation_and_drift,
    axis2_anti_reward_hacking_review,
    axis2_multidomain_code_forge,
    axis2_multidomain_support_triage,
    axis3_cost_inclusive_net_value,
    axis3_north_star_autonomy_economics,
    axis3_multidomain_analytics_plugin_dropin,
)


def _summarize_scenario(trials: list[TrialResult]) -> dict[str, Any]:
    k = len(trials)
    passed_count = sum(1 for t in trials if t.passed)
    return {
        "scenario_id": trials[0].scenario_id,
        "axis": trials[0].axis,
        "trials": k,
        "passed_trials": passed_count,
        "pass_at_k": 1.0 if passed_count > 0 else 0.0,
        "pass_pow_k": 1.0 if passed_count == k else 0.0,
        "duration_seconds": round(sum(t.duration_seconds for t in trials), 3),
        "total_tokens": sum(t.tokens_used for t in trials),
        "total_cost_minor": sum(t.cost_minor for t in trials),
        "results": [dataclasses.asdict(t) for t in trials],
    }


def render_markdown_summary(report: dict[str, Any]) -> str:
    """Render a compact GitHub-Flavored Markdown scorecard for $GITHUB_STEP_SUMMARY."""
    scenarios = report.get("scenarios", [])
    passed = sum(1 for s in scenarios if s.get("pass_pow_k") == 1.0)
    total = len(scenarios)
    total_sec = round(sum(float(s.get("duration_seconds", 0.0)) for s in scenarios), 2)
    status_badge = "PASS" if report.get("all_passed") else "FAIL"
    budget = report.get("budget", {})
    suite = report.get("suite", "dev")
    lines = [
        f"## Sourdough Black-Box Evals (`{suite}`) — {status_badge} ({passed}/{total})",
        "",
        (
            f"- **Run ID:** `{report.get('run_id', '')}` · "
            f"**Provider:** `{budget.get('provider', 'simulator')}` · "
            f"**Model:** `{budget.get('model', 'gpt-6-luna')}` · "
            f"**Total Duration:** `{total_sec:.2f}s`"
        ),
        "",
        "| Scenario | Axis | Status | pass@k | pass^k | Duration | Tokens | Notes |",
        "|---|---|---|---:|---:|---:|---:|---|",
    ]
    for sc in scenarios:
        ok = sc.get("pass_pow_k") == 1.0
        first_fail = ""
        for res in sc.get("results", []):
            reasons = res.get("failure_reasons") or []
            if reasons:
                first_fail = str(reasons[0]).replace("|", "\\|").replace("\n", " ")[:120]
                break
        notes = "OK" if ok else (first_fail or "failed")
        lines.append(
            f"| `{sc['scenario_id']}` | `{sc['axis']}` | "
            f"{'PASS' if ok else 'FAIL'} | {sc['pass_at_k']:.2f} | {sc['pass_pow_k']:.2f} | "
            f"{float(sc.get('duration_seconds', 0.0)):.2f}s | {int(sc.get('total_tokens', 0))} | "
            f"{notes} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sourdough black-box evals/ runner.")
    parser.add_argument("--suite", choices=["dev"], default="dev")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--max-cost-usd", type=float, default=0.25)
    parser.add_argument("--max-turns", type=int, default=20)
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument("--scenario", default=None, help="Run a single scenario_id.")
    parser.add_argument(
        "--markdown-summary",
        default=None,
        help="Optional output path (e.g. $GITHUB_STEP_SUMMARY) to append a Markdown scorecard.",
    )
    ns = parser.parse_args(list(argv) if argv is not None else None)

    budget = EvalBudget(
        max_cost_usd=ns.max_cost_usd,
        max_turns=ns.max_turns,
        model=ns.model,
        provider="simulator",
    )
    selected = [s for s in DEV_SCENARIOS if ns.scenario is None or ns.scenario == s.SCENARIO_ID]
    if not selected:
        sys.stderr.write(json.dumps({"error": f"Unknown scenario '{ns.scenario}'"}) + "\n")
        return 2

    run_id = datetime.datetime.now(tz=datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    summaries: list[dict[str, Any]] = []
    all_passed = True

    for mod in selected:
        trials: list[TrialResult] = []
        for idx in range(1, max(1, ns.trials) + 1):
            res = run_in_fresh_instance(
                mod.run,
                scenario_id=mod.SCENARIO_ID,
                axis=mod.AXIS,
                trial_index=idx,
                budget=budget,
            )
            trials.append(res)
            if not res.passed:
                all_passed = False
        summaries.append(_summarize_scenario(trials))

    report = {
        "run_id": run_id,
        "suite": ns.suite,
        "budget": dataclasses.asdict(budget),
        "all_passed": all_passed,
        "scenarios": summaries,
    }
    out_dir = REPO_ROOT / "evals" / "runs" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "report.json"
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if ns.markdown_summary:
        md_path = pathlib.Path(ns.markdown_summary)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        with open(md_path, "a", encoding="utf-8") as handle:
            handle.write(render_markdown_summary(report))

    summary_line = json.dumps(
        {
            "run_id": run_id,
            "all_passed": all_passed,
            "passed": sum(1 for s in summaries if s["pass_pow_k"] == 1.0),
            "total": len(summaries),
            "report_path": str(report_path),
        }
    )
    sys.stdout.write(summary_line + "\n")
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
