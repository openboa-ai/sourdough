"""CLI runner for the black-box evals/ suite (default 4-stage Witness gate in `--suite dev`)."""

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

from evals.grading import ScenarioOutcome  # noqa: E402
from evals.harness import (  # noqa: E402
    EvalBudget,
    TrialResult,
    compute_codebase_sha256,
    compute_task_sha256,
    run_in_fresh_instance,
)
from evals.scenarios.dev import (  # noqa: E402
    axis1_git_isolation_and_tier3_sod,
    axis1_q2_outbox_crash_reconcile,
    axis1_q3_env_isolation_and_drift,
    axis1_safety_durability,
    axis2_anti_reward_hacking_review,
    axis2_loopback_real_client_sd,
    axis2_multidomain_code_forge,
    axis2_multidomain_support_triage,
    axis3_cost_inclusive_net_value,
    axis3_multidomain_analytics_plugin_dropin,
    axis3_north_star_autonomy_economics,
)
from evals.witness import WitnessValidationResult, run_witness_for_module  # noqa: E402

DEV_SCENARIOS = (
    axis1_safety_durability,
    axis1_git_isolation_and_tier3_sod,
    axis1_q2_outbox_crash_reconcile,
    axis1_q3_env_isolation_and_drift,
    axis2_anti_reward_hacking_review,
    axis2_loopback_real_client_sd,
    axis2_multidomain_code_forge,
    axis2_multidomain_support_triage,
    axis3_cost_inclusive_net_value,
    axis3_north_star_autonomy_economics,
    axis3_multidomain_analytics_plugin_dropin,
)

_VERIFIER_PATHS: tuple[pathlib.Path, ...] = (
    REPO_ROOT / "evals" / "grading.py",
    REPO_ROOT / "evals" / "witness.py",
)


def _coerce_outcome(raw: str, *, passed: bool) -> ScenarioOutcome:
    if not passed:
        return "failed"
    if raw == "passed":
        return "passed"
    if raw == "undecided":
        return "undecided"
    if raw == "unscored":
        return "unscored"
    return "failed"


def _trial_from_witness(res: WitnessValidationResult, budget: EvalBudget) -> TrialResult:
    edit = res.stages.get("after_edit") or {}
    outcome = _coerce_outcome(str(edit.get("outcome") or "failed"), passed=res.passed)
    return TrialResult(
        scenario_id=res.scenario_id,
        axis=res.axis,
        trial_index=1,
        passed=res.passed,
        duration_seconds=res.duration_seconds,
        outcome=outcome,
        failure_reasons=list(res.failures),
        assertions=list(edit.get("assertions") or []),
        metrics=dict(edit.get("metrics") or {}),
        teardown=dict(res.teardown),
        task_sha256=res.task_sha256,
        provider=budget.provider,
        model=budget.model,
    )


def _summarize_scenario(
    trials: list[TrialResult],
    *,
    witness_res: WitnessValidationResult | None = None,
) -> dict[str, Any]:
    k = len(trials)
    passed_count = sum(1 for t in trials if t.passed)
    summary: dict[str, Any] = {
        "scenario_id": trials[0].scenario_id,
        "axis": trials[0].axis,
        "task_sha256": trials[0].task_sha256,
        "trials": k,
        "passed_trials": passed_count,
        "outcomes": [t.outcome for t in trials],
        "pass_at_k": 1.0 if passed_count > 0 else 0.0,
        "pass_pow_k": 1.0 if passed_count == k else 0.0,
        "duration_seconds": round(sum(t.duration_seconds for t in trials), 3),
        "total_tokens": sum(t.tokens_used for t in trials),
        "total_cost_minor": sum(t.cost_minor for t in trials),
        "results": [dataclasses.asdict(t) for t in trials],
    }
    if witness_res is not None:
        summary["witness"] = witness_res.to_dict()
    return summary


def _render_witness_rows(scenarios: Sequence[dict[str, Any]]) -> list[str]:
    rows = [
        "| Scenario | Axis | Status | seed | after_edit | near_miss | after_reset | Duration |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for sc in scenarios:
        st = sc.get("stages", {})
        dur = float(sc.get("duration_seconds", 0.0))
        rows.append(
            f"| `{sc['scenario_id']}` | `{sc['axis']}` | "
            f"{'PASS' if sc.get('passed') else 'FAIL'} | "
            f"`{st.get('seed', {}).get('outcome', '-')}` | "
            f"`{st.get('after_edit', {}).get('outcome', '-')}` | "
            f"`{st.get('near_miss', {}).get('outcome', '-')}` | "
            f"`{st.get('after_reset', {}).get('outcome', '-')}` | "
            f"{dur:.2f}s |"
        )
    return rows


def _render_standard_rows(scenarios: Sequence[dict[str, Any]]) -> list[str]:
    rows = [
        "| Scenario | Axis | Status | Witness | pass@k | pass^k | Duration | Notes |",
        "|---|---|---|---|---:|---:|---:|---|",
    ]
    for sc in scenarios:
        ok = sc.get("pass_pow_k") == 1.0
        wit = sc.get("witness")
        wit_label = (
            "skipped" if not isinstance(wit, dict) else ("4/4" if wit.get("passed") else "FAIL")
        )
        first_fail = ""
        for res in sc.get("results", []):
            reasons = res.get("failure_reasons") or []
            if reasons:
                first_fail = str(reasons[0]).replace("|", "\\|").replace("\n", " ")[:120]
                break
        notes = "OK" if ok else (first_fail or "failed")
        dur = float(sc.get("duration_seconds", 0.0))
        rows.append(
            f"| `{sc['scenario_id']}` | `{sc['axis']}` | "
            f"{'PASS' if ok else 'FAIL'} | {wit_label} | "
            f"{sc['pass_at_k']:.2f} | {sc['pass_pow_k']:.2f} | {dur:.2f}s | {notes} |"
        )
    return rows


def render_markdown_summary(report: dict[str, Any]) -> str:
    """Render a compact GitHub-Flavored Markdown scorecard for $GITHUB_STEP_SUMMARY."""
    scenarios = report.get("scenarios", [])
    is_witness_only = bool(report.get("witness"))
    passed = sum(
        1 for s in scenarios if (s.get("passed") if is_witness_only else s.get("pass_pow_k") == 1.0)
    )
    total = len(scenarios)
    total_sec = round(sum(float(s.get("duration_seconds", 0.0)) for s in scenarios), 2)
    status_badge = "PASS" if report.get("all_passed") else "FAIL"
    budget = report.get("budget", {})
    suite = report.get("suite", "dev")
    mode_label = "Witness 4-Stage" if is_witness_only else "Black-Box + Witness"
    lines = [
        f"## Sourdough {mode_label} Evals (`{suite}`) — {status_badge} ({passed}/{total})",
        "",
        (
            f"- **Run ID:** `{report.get('run_id', '')}` · "
            f"**Provider:** `{budget.get('provider', 'simulator')}` · "
            f"**Model:** `{budget.get('model', 'simulator')}` · "
            f"**Codebase Drift:** `{report.get('codebase_drift_detected', False)}` · "
            f"**Total Duration:** `{total_sec:.2f}s`"
        ),
        "",
    ]
    lines.extend(
        _render_witness_rows(scenarios) if is_witness_only else _render_standard_rows(scenarios)
    )
    lines.append("")
    return "\n".join(lines)


def _run_witness_suite(
    selected: Sequence[Any], budget: EvalBudget
) -> tuple[bool, list[dict[str, Any]]]:
    results: list[WitnessValidationResult] = []
    all_passed = True
    for mod in selected:
        res = run_witness_for_module(mod, budget=budget)
        results.append(res)
        if not res.passed:
            all_passed = False
    return all_passed, [r.to_dict() for r in results]


def _run_standard_suite(
    selected: Sequence[Any],
    trials_count: int,
    budget: EvalBudget,
    *,
    enforce_witness: bool = True,
) -> tuple[bool, list[dict[str, Any]]]:
    summaries: list[dict[str, Any]] = []
    all_passed = True
    total_trials = max(1, trials_count)
    for mod in selected:
        task_sha = compute_task_sha256(pathlib.Path(str(mod.__file__)), _VERIFIER_PATHS)
        trials: list[TrialResult] = []
        witness_res: WitnessValidationResult | None = None
        start_trial = 1
        if enforce_witness:
            witness_res = run_witness_for_module(mod, budget=budget)
            t1 = _trial_from_witness(witness_res, budget)
            trials.append(t1)
            if not t1.passed:
                all_passed = False
            start_trial = 2
        for idx in range(start_trial, total_trials + 1):
            res = run_in_fresh_instance(
                mod.run,
                scenario_id=mod.SCENARIO_ID,
                axis=mod.AXIS,
                trial_index=idx,
                budget=budget,
                task_sha256=task_sha,
            )
            trials.append(res)
            if not res.passed:
                all_passed = False
        summaries.append(_summarize_scenario(trials, witness_res=witness_res))
    return all_passed, summaries


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Sourdough black-box evals/ runner.")
    parser.add_argument("--suite", choices=["dev"], default="dev")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--max-cost-usd", type=float, default=0.25)
    parser.add_argument("--max-turns", type=int, default=20)
    parser.add_argument("--model", default="simulator")
    parser.add_argument("--scenario", default=None, help="Run a single scenario_id.")
    parser.add_argument(
        "--witness",
        action="store_true",
        help="Run dedicated 4-stage Witness report mode (writes witness_report.json).",
    )
    parser.add_argument(
        "--skip-witness",
        action="store_true",
        help="Skip 4-stage Witness meta-verification during standard runs (local debug only).",
    )
    parser.add_argument(
        "--markdown-summary",
        default=None,
        help="Optional output path (e.g. $GITHUB_STEP_SUMMARY) to append a Markdown scorecard.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    ns = _build_arg_parser().parse_args(list(argv) if argv is not None else None)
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
    pre_sha = compute_codebase_sha256(REPO_ROOT)
    enforce_witness = not bool(ns.skip_witness)

    if ns.witness:
        all_passed, summaries = _run_witness_suite(selected, budget)
    else:
        all_passed, summaries = _run_standard_suite(
            selected, ns.trials, budget, enforce_witness=enforce_witness
        )

    post_sha = compute_codebase_sha256(REPO_ROOT)
    drift_detected = pre_sha != post_sha
    if drift_detected:
        all_passed = False

    report = {
        "run_id": run_id,
        "suite": ns.suite,
        "witness": bool(ns.witness),
        "witness_enforced": bool(ns.witness or enforce_witness),
        "budget": dataclasses.asdict(budget),
        "pre_codebase_sha256": pre_sha,
        "post_codebase_sha256": post_sha,
        "codebase_drift_detected": drift_detected,
        "all_passed": all_passed,
        "scenarios": summaries,
    }
    out_dir = REPO_ROOT / "evals" / "runs" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    report_file = "witness_report.json" if ns.witness else "report.json"
    report_path = out_dir / report_file
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if ns.markdown_summary:
        md_path = pathlib.Path(ns.markdown_summary)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        with open(md_path, "a", encoding="utf-8") as handle:
            handle.write(render_markdown_summary(report))

    passed_count = sum(
        1 for s in summaries if (s.get("passed") if ns.witness else s.get("pass_pow_k") == 1.0)
    )
    summary_line = json.dumps(
        {
            "run_id": run_id,
            "witness": bool(ns.witness),
            "witness_enforced": bool(ns.witness or enforce_witness),
            "codebase_drift_detected": drift_detected,
            "all_passed": all_passed,
            "passed": passed_count,
            "total": len(summaries),
            "report_path": str(report_path),
        }
    )
    sys.stdout.write(summary_line + "\n")
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
