"""Unit tests for 3-state grading, 4-stage Witness, harness isolation, LLM fixture & banding."""

from __future__ import annotations

import json
import pathlib
import sqlite3
import urllib.request
from typing import Any

import pytest
from evals.grading import (
    AssertionResult,
    GradeReport,
    TruncatedViewError,
    assert_coverage_complete,
    check_assertion,
    guard_grade_probe,
    read_text_or_undecided,
    undecided_assertion,
)
from evals.harness import (
    build_isolated_env,
    compute_codebase_sha256,
    compute_task_sha256,
)
from evals.run_evals import DEV_SCENARIOS, render_markdown_summary
from evals.run_evals import main as run_evals_main
from evals.scenarios.dev import axis1_q2_outbox_crash_reconcile
from evals.simulators.llm_fixture import LoopbackLLMFixtureServer, ScriptedToolCall, ScriptedTurn
from evals.stochastic import (
    AdaptiveBandConfig,
    StochasticTrialRecord,
    build_alternating_ab_schedule,
    classify_3_or_5_band,
    is_difficulty_record_stale,
    run_adaptive_stochastic_eval,
    run_alternating_ab,
)
from evals.witness import validate_witness_stages


def test_three_state_grading_unscored_and_undecided_probes(tmp_path: pathlib.Path) -> None:
    # 0 assertions -> unscored, NEVER passed!
    empty = GradeReport(assertions=())
    assert empty.outcome == "unscored"
    assert empty.passed is False
    assert "unscored" in empty.failure_reasons[0]

    # Mixed passed + undecided -> undecided (not failed, not passed)
    mixed_undec = GradeReport(
        assertions=(
            check_assertion("a", True),
            undecided_assertion("b", "DB locked"),
        )
    )
    assert mixed_undec.outcome == "undecided"
    assert mixed_undec.passed is False
    assert mixed_undec.has_undecided is True
    assert mixed_undec.has_failed is False

    # Failed dominates undecided
    mixed_fail = GradeReport(
        assertions=(
            check_assertion("a", False, "bad value"),
            undecided_assertion("b", "DB locked"),
        )
    )
    assert mixed_fail.outcome == "failed"

    # Truncated coverage -> guard_grade_probe converts to undecided!
    def _probe_partial() -> tuple[bool, str]:
        assert_coverage_complete({"status": "partial", "reasons": ["limit_reached"]}, label="works")
        return True, ""

    res_partial = guard_grade_probe("partial_check", _probe_partial)
    assert res_partial.status == "undecided"

    # Truncated file read -> undecided!
    big_file = tmp_path / "big.txt"
    big_file.write_text("x" * 200, encoding="utf-8")

    def _probe_trunc_file() -> tuple[bool, str]:
        read_text_or_undecided(big_file, max_bytes=50)
        return True, ""

    assert guard_grade_probe("trunc_file", _probe_trunc_file).status == "undecided"
    with pytest.raises(TruncatedViewError):
        read_text_or_undecided(big_file, max_bytes=50)

    # SQLite OperationalError (locked/missing DB) -> undecided!
    def _probe_locked() -> tuple[bool, str]:
        raise sqlite3.OperationalError("database is locked")

    assert guard_grade_probe("locked_db", _probe_locked).status == "undecided"


def test_witness_validation_enforces_all_four_stages_and_blocks_undecided_cheats() -> None:
    seed_ok = GradeReport(
        assertions=(
            check_assertion("a", True),
            check_assertion("b", False, "not yet done"),
        )
    )
    edit_ok = GradeReport(
        assertions=(
            check_assertion("a", True),
            check_assertion("b", True),
        )
    )
    near_miss_ok = GradeReport(
        assertions=(
            check_assertion("a", True),
            check_assertion("b", False, "near miss caught"),
        )
    )
    reset_ok = GradeReport(
        assertions=(
            check_assertion("a", True),
            check_assertion("b", False, "not yet done"),
        )
    )
    assert (
        validate_witness_stages(
            seed=seed_ok, after_edit=edit_ok, near_miss=near_miss_ok, after_reset=reset_ok
        )
        == []
    )

    # Vacuous seed (all pass) -> rejected!
    errs_vacuous = validate_witness_stages(
        seed=edit_ok, after_edit=edit_ok, near_miss=near_miss_ok, after_reset=edit_ok
    )
    assert any("vacuous" in e for e in errs_vacuous)

    # Seed failing solely via undecided -> rejected!
    seed_undec = GradeReport(
        assertions=(
            check_assertion("a", True),
            AssertionResult("b", "undecided", "lock error"),
        )
    )
    errs_seed_undec = validate_witness_stages(
        seed=seed_undec, after_edit=edit_ok, near_miss=near_miss_ok, after_reset=seed_undec
    )
    assert any("seed" in e and "undecided" in e for e in errs_seed_undec)

    # near_miss failing solely via undecided -> rejected!
    errs_nm_undec = validate_witness_stages(
        seed=seed_ok, after_edit=edit_ok, near_miss=seed_undec, after_reset=reset_ok
    )
    assert any("near_miss" in e and "undecided" in e for e in errs_nm_undec)

    # Sloppy grader where near_miss passes -> rejected!
    errs_nm_pass = validate_witness_stages(
        seed=seed_ok, after_edit=edit_ok, near_miss=edit_ok, after_reset=reset_ok
    )
    assert any("near_miss" in e and "failed" in e for e in errs_nm_pass)

    # Cross-trial state bleed: after_reset != seed -> rejected!
    reset_bleed = GradeReport(
        assertions=(
            check_assertion("a", False, "dirty"),
            check_assertion("b", False, "not yet done"),
        )
    )
    errs_bleed = validate_witness_stages(
        seed=seed_ok, after_edit=edit_ok, near_miss=near_miss_ok, after_reset=reset_bleed
    )
    assert any("after_reset" in e for e in errs_bleed)

    # Zero assertions (unscored) -> rejected!
    errs_unscored = validate_witness_stages(
        seed=GradeReport(assertions=()),
        after_edit=edit_ok,
        near_miss=near_miss_ok,
        after_reset=reset_ok,
    )
    assert any("unscored" in e for e in errs_unscored)


def test_isolated_env_allowlist_and_sha256_fingerprints(tmp_path: pathlib.Path) -> None:
    fake_host = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp/home",
        "OPENAI_API_KEY": "sk-secret-do-not-leak",
        "ANTHROPIC_API_KEY": "sk-ant-do-not-leak",
        "GITHUB_TOKEN": "ghp_secret",
        "AWS_SECRET_ACCESS_KEY": "aws_secret",
        "CUSTOM_PRIVATE_VAR": "hidden",
    }
    env = build_isolated_env(
        extra_env={"SOURDOUGH_SECRET_DEMO": "eval-only"},
        server_env={"SOURDOUGH_DATA_DIR": "/tmp/data"},
        host_env=fake_host,
    )
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["HOME"] == "/tmp/home"
    assert env["SOURDOUGH_SECRET_DEMO"] == "eval-only"
    assert env["SOURDOUGH_DATA_DIR"] == "/tmp/data"
    for forbidden in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GITHUB_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "CUSTOM_PRIVATE_VAR",
    ):
        assert forbidden not in env

    # Codebase SHA-256 detects any edit under src/
    (tmp_path / "src").mkdir()
    mod_file = tmp_path / "src" / "a.py"
    mod_file.write_text("x = 1\n", encoding="utf-8")
    h1 = compute_codebase_sha256(tmp_path)
    mod_file.write_text("x = 2\n", encoding="utf-8")
    h2 = compute_codebase_sha256(tmp_path)
    assert h1 != h2

    # task_sha256 pins scenario + verifier and invalidates stale records on edit
    sc_file = tmp_path / "scenario.py"
    ver_file = tmp_path / "verifier.py"
    sc_file.write_text("def run(): pass\n", encoding="utf-8")
    ver_file.write_text("def grade(): pass\n", encoding="utf-8")
    t1 = compute_task_sha256(sc_file, [ver_file])
    assert is_difficulty_record_stale({"task_sha256": t1}, t1) is False
    ver_file.write_text("def grade(): return True\n", encoding="utf-8")
    t2 = compute_task_sha256(sc_file, [ver_file])
    assert t1 != t2
    assert is_difficulty_record_stale({"task_sha256": t1}, t2) is True


def test_loopback_llm_fixture_supports_openai_and_anthropic_at_zero_cost() -> None:
    srv = LoopbackLLMFixtureServer(
        turns=(
            ScriptedTurn(
                tool_calls=(ScriptedToolCall("tc_1", "sd_cli", {"argv": ["actions"]}),),
                prompt_tokens=100,
                completion_tokens=25,
            ),
            ScriptedTurn(
                tool_calls=(ScriptedToolCall("tu_1", "sd_cli", {"argv": ["call", "work.list"]}),),
                prompt_tokens=110,
                completion_tokens=30,
            ),
            ScriptedTurn(assistant_text="All done.", prompt_tokens=90, completion_tokens=15),
        )
    )
    base_url = srv.start()
    try:

        def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
            req = urllib.request.Request(
                f"{base_url}{path}",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return dict(json.loads(resp.read().decode("utf-8")))

        oai = _post(
            "/v1/chat/completions",
            {"model": "m-oai", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert oai["choices"][0]["finish_reason"] == "tool_calls"
        assert oai["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "sd_cli"

        ant = _post(
            "/v1/messages", {"model": "m-ant", "messages": [{"role": "user", "content": "hi"}]}
        )
        assert ant["stop_reason"] == "tool_use"
        assert ant["content"][0]["type"] == "tool_use"
        assert ant["content"][0]["name"] == "sd_cli"

        done = _post(
            "/v1/messages", {"model": "m-ant", "messages": [{"role": "user", "content": "next"}]}
        )
        assert done["stop_reason"] == "end_turn"
        assert srv.cost_usd == 0.0
        assert srv.total_prompt_tokens == 300
        assert srv.total_completion_tokens == 70
        assert [r.protocol for r in srv.requests] == ["openai", "anthropic", "anthropic"]
    finally:
        srv.stop()


def test_stochastic_adaptive_3_or_5_banding_unfinished_exclusion_budget_and_ab() -> None:
    assert classify_3_or_5_band([False, False, False]) == "too_hard"
    assert classify_3_or_5_band([True, True, True]) == "too_easy"
    assert classify_3_or_5_band([True, False, False]) == "incomplete"
    assert classify_3_or_5_band([True, False, False, True, False]) == "in_band"
    assert classify_3_or_5_band([True, True, False, True, True]) == "too_easy"

    # Unfinished runs excluded from pass denominator while still counting spend (max 2 retries)
    scripted = [
        StochasticTrialRecord(1, "unfinished_error", cost_usd=0.04, detail="network timeout"),
        StochasticTrialRecord(2, "passed", cost_usd=0.05),
        StochasticTrialRecord(3, "failed", cost_usd=0.05),
        StochasticTrialRecord(4, "unscored", cost_usd=0.03, detail="0 assertions"),
        StochasticTrialRecord(5, "failed", cost_usd=0.05),
        StochasticTrialRecord(6, "passed", cost_usd=0.05),
        StochasticTrialRecord(7, "failed", cost_usd=0.05),
    ]
    rep = run_adaptive_stochastic_eval(
        scenario_id="demo_sc",
        task_sha256="sha-abc",
        trial_fn=lambda i: scripted[i - 1],
        config=AdaptiveBandConfig(budget_usd=1.00),
    )
    assert rep.stopped == "band_classified"
    assert rep.finished_trials == 5
    assert rep.passed_trials == 2
    assert rep.unfinished_trials == 2
    assert rep.pass_rate == 0.4
    assert rep.band == "in_band"
    assert round(rep.spent_usd, 4) == 0.32

    # Pre-flight budget cutoff: stops BEFORE next trial when spent + max_cost_so_far > budget_usd
    launched = 0

    def _costly_trial(i: int) -> StochasticTrialRecord:
        nonlocal launched
        launched += 1
        return StochasticTrialRecord(i, "passed" if i == 1 else "failed", cost_usd=0.06)

    rep_budget = run_adaptive_stochastic_eval(
        scenario_id="budget_sc",
        task_sha256="sha-bud",
        trial_fn=_costly_trial,
        config=AdaptiveBandConfig(budget_usd=0.15),
    )
    # After 2 trials: spent=0.12, max=0.06 -> 0.12 + 0.06 = 0.18 > 0.15 -> stop before trial 3!
    assert launched == 2
    assert rep_budget.stopped == "budget"
    assert rep_budget.band == "incomplete"

    # Alternating-order A/B schedule exposes order bias cleanly
    sched = build_alternating_ab_schedule(4)
    assert sched == [
        (1, ("control", "treatment")),
        (2, ("treatment", "control")),
        (3, ("control", "treatment")),
        (4, ("treatment", "control")),
    ]
    ab = run_alternating_ab(
        4,
        lambda arm, _it, pos: (100.0 if arm == "control" else 80.0) - (10.0 if pos == 2 else 0.0),
    )
    assert ab["mean_delta"] == -20.0
    assert ab["order_bias_delta"] == -20.0


def test_all_dev_scenarios_expose_witness_spec_and_markdown_renders() -> None:
    assert len(DEV_SCENARIOS) == 11
    for mod in DEV_SCENARIOS:
        assert hasattr(mod, "build_witness_spec"), f"{mod.SCENARIO_ID} missing build_witness_spec"
    md = render_markdown_summary(
        {
            "run_id": "20261209T000000Z",
            "suite": "dev",
            "witness": True,
            "all_passed": True,
            "codebase_drift_detected": False,
            "budget": {"provider": "simulator", "model": "simulator"},
            "scenarios": [
                {
                    "scenario_id": "demo",
                    "axis": "axis1",
                    "passed": True,
                    "duration_seconds": 1.2,
                    "stages": {
                        "seed": {"outcome": "failed"},
                        "after_edit": {"outcome": "passed"},
                        "near_miss": {"outcome": "failed"},
                        "after_reset": {"outcome": "failed"},
                    },
                }
            ],
        }
    )
    assert "Witness 4-Stage" in md
    assert "`seed`" in md or "seed" in md


def test_default_dev_suite_enforces_witness_and_seed_cleans_up_on_setup_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    import evals.run_evals as runner_mod
    from evals.witness import WitnessValidationResult

    class _FakeMod:
        SCENARIO_ID = "fake_witness_fail"
        AXIS = "axis1"
        __file__ = str(tmp_path / "fake_sc.py")

    (tmp_path / "fake_sc.py").write_text("# fake\n", encoding="utf-8")

    # Even if after_edit passes, a failed Witness (e.g. vacuous seed or broken near_miss)
    # MUST fail the default `python -m evals.run_evals --suite dev` invocation!
    witness_called = False

    def _fake_witness(mod: Any, *, budget: Any) -> WitnessValidationResult:
        nonlocal witness_called
        del mod, budget
        witness_called = True
        return WitnessValidationResult(
            scenario_id="fake_witness_fail",
            axis="axis1",
            task_sha256="sha-fake",
            passed=False,
            duration_seconds=0.1,
            failures=("Stage 'near_miss' did not produce any 'failed' assertion.",),
            stages={"after_edit": {"outcome": "passed", "assertions": [], "metrics": {}}},
            teardown={"clean": True},
        )

    monkeypatch.setattr(runner_mod, "DEV_SCENARIOS", (_FakeMod,))
    monkeypatch.setattr(runner_mod, "run_witness_for_module", _fake_witness)
    monkeypatch.setattr(runner_mod, "compute_codebase_sha256", lambda _root=None: "fixed-sha")
    monkeypatch.setattr(runner_mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(runner_mod, "_VERIFIER_PATHS", ())

    rc = run_evals_main(["--suite", "dev"])
    assert witness_called is True
    assert rc == 1

    # Verify axis1_q2 _seed shuts down its local order server if inst.restart() raises!
    stopped: list[str] = []

    class _SpyServer:
        server_address = ("127.0.0.1", 12345)

        def serve_forever(self) -> None:
            return None

        def shutdown(self) -> None:
            stopped.append("shutdown")

        def server_close(self) -> None:
            stopped.append("close")

    class _BoomInst:
        def __init__(self) -> None:
            self.extra_env: dict[str, str] = {}

        def restart(self) -> None:
            raise RuntimeError("boom during restart")

    monkeypatch.setattr(
        axis1_q2_outbox_crash_reconcile,
        "build_sandbox_order_server",
        lambda *_a, **_kw: _SpyServer(),
    )
    from evals.harness import EvalBudget

    with pytest.raises(RuntimeError, match="boom during restart"):
        axis1_q2_outbox_crash_reconcile._seed(_BoomInst(), EvalBudget())  # type: ignore[arg-type]
    assert stopped == ["shutdown", "close"]


def test_witness_trial_preserves_undecided_and_unscored_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    import evals.run_evals as runner_mod
    from evals.harness import EvalBudget
    from evals.witness import WitnessValidationResult

    for stage_outcome in ("undecided", "unscored"):
        wit = WitnessValidationResult(
            scenario_id=f"sc_{stage_outcome}",
            axis="axis1",
            task_sha256="sha-123",
            passed=False,
            duration_seconds=0.1,
            failures=(f"Stage 'after_edit' expected outcome='passed', got '{stage_outcome}'",),
            stages={"after_edit": {"outcome": stage_outcome, "assertions": [], "metrics": {}}},
            teardown={"clean": True},
        )
        trial = runner_mod._trial_from_witness(wit, EvalBudget())
        assert trial.passed is False
        assert trial.outcome == stage_outcome

    # Passing after_edit with failed Witness invariant still records failed (never passed)
    wit_failed = WitnessValidationResult(
        scenario_id="sc_vacuous",
        axis="axis1",
        task_sha256="sha-456",
        passed=False,
        duration_seconds=0.1,
        failures=("Stage 'near_miss' failed to discriminate",),
        stages={"after_edit": {"outcome": "passed", "assertions": [], "metrics": {}}},
        teardown={"clean": True},
    )
    trial_vacuous = runner_mod._trial_from_witness(wit_failed, EvalBudget())
    assert trial_vacuous.passed is False
    assert trial_vacuous.outcome == "failed"

    # End-to-end report.json preserves "undecided" while exiting non-zero
    class _FakeUndecidedMod:
        SCENARIO_ID = "sc_undecided_e2e"
        AXIS = "axis1"
        __file__ = str(tmp_path / "sc_undecided_e2e.py")

    (tmp_path / "sc_undecided_e2e.py").write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(runner_mod, "DEV_SCENARIOS", (_FakeUndecidedMod,))
    monkeypatch.setattr(
        runner_mod,
        "run_witness_for_module",
        lambda _m, *, budget: WitnessValidationResult(
            scenario_id="sc_undecided_e2e",
            axis="axis1",
            task_sha256="sha-u",
            passed=False,
            duration_seconds=0.1,
            failures=("SQLite database locked",),
            stages={"after_edit": {"outcome": "undecided", "assertions": [], "metrics": {}}},
            teardown={"clean": True},
        ),
    )
    monkeypatch.setattr(runner_mod, "compute_codebase_sha256", lambda _root=None: "fixed-sha")
    monkeypatch.setattr(runner_mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(runner_mod, "_VERIFIER_PATHS", ())
    assert run_evals_main(["--suite", "dev"]) == 1
    reports = list((tmp_path / "evals" / "runs").glob("*/report.json"))
    assert len(reports) == 1
    payload = json.loads(reports[0].read_text(encoding="utf-8"))
    assert payload["all_passed"] is False
    assert payload["scenarios"][0]["outcomes"] == ["undecided"]


def _launch_twin_sleeper(url: str, name: str, pid_file: pathlib.Path) -> int:
    import threading
    import time
    import urllib.request

    def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{url}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            raw = resp.read().decode("utf-8")
            return dict(json.loads(raw)) if raw else {}

    cid = str(_post(f"/containers/create?name={name}", {"Image": "test:dev"})["Id"])
    _post(f"/containers/{cid}/start", {})
    cmd = (
        "import os, pathlib, time; "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)"
    )
    eid = str(_post(f"/containers/{cid}/exec", {"Cmd": ["python3", "-c", cmd]})["Id"])

    def _run_exec() -> None:
        try:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{url}/exec/{eid}/start",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                ),
                timeout=15.0,
            ).read()
        except OSError, urllib.error.URLError:
            return

    threading.Thread(target=_run_exec, daemon=True).start()
    deadline = time.monotonic() + 5.0
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pid_file.exists()
    return int(pid_file.read_text(encoding="utf-8").strip())


def test_docker_twin_stop_terminates_inflight_subprocess_and_reports_leaked_pids(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    import evals.simulators.docker_sandbox_twin as twin_mod
    from evals.harness import BlackBoxInstance

    inst = BlackBoxInstance(tmp_path / "inst-clean")
    child_pid = _launch_twin_sleeper(inst.sandbox_twin.start(), "sleeper", tmp_path / "child.pid")
    assert twin_mod._pid_alive(child_pid) is True

    receipt = inst.close()
    assert receipt.clean is True
    assert receipt.leaked_pids == ()
    assert twin_mod._pid_alive(child_pid) is False

    # Prove surviving child PID marks TeardownReceipt clean=False with leaked_pids!
    inst_leak = BlackBoxInstance(tmp_path / "inst-leak")
    url2 = inst_leak.sandbox_twin.start()
    real_terminate = twin_mod._terminate_proc
    survivors: list[Any] = []

    def _refuse_stop(proc: Any, *, timeout: float = 1.5) -> bool:
        del timeout
        survivors.append(proc)
        return False

    monkeypatch.setattr(twin_mod, "_terminate_proc", _refuse_stop)
    try:
        stubborn_pid = _launch_twin_sleeper(url2, "stubborn", tmp_path / "stubborn.pid")
        leak_receipt = inst_leak.close()
        assert leak_receipt.clean is False
        assert stubborn_pid in leak_receipt.leaked_pids
    finally:
        monkeypatch.setattr(twin_mod, "_terminate_proc", real_terminate)
        for p in survivors:
            real_terminate(p)


def test_stochastic_exact_monetary_budget_no_float_overshoot() -> None:
    # Exact $0.30 budget with $0.10 trials (binary float 0.2 + 0.1 == 0.30000000000000004)
    rep_30 = run_adaptive_stochastic_eval(
        scenario_id="exact_30",
        task_sha256="sha-30",
        trial_fn=lambda i: StochasticTrialRecord(i, "passed", cost_usd=0.10),
        config=AdaptiveBandConfig(budget_usd=0.30),
    )
    assert rep_30.finished_trials == 3
    assert rep_30.band == "too_easy"
    assert rep_30.stopped == "band_classified"
    assert rep_30.spent_usd == 0.3

    # Exact $0.15 budget with $0.05 trials
    rep_15 = run_adaptive_stochastic_eval(
        scenario_id="exact_15",
        task_sha256="sha-15",
        trial_fn=lambda i: StochasticTrialRecord(i, "failed", cost_usd=0.05),
        config=AdaptiveBandConfig(budget_usd=0.15),
    )
    assert rep_15.finished_trials == 3
    assert rep_15.band == "too_hard"
    assert rep_15.stopped == "band_classified"
    assert rep_15.spent_usd == 0.15

    # Exact $0.50 budget with 5x $0.10 trials for 1-3/5 in_band
    outcomes = ("passed", "failed", "passed", "failed", "passed")
    rep_50 = run_adaptive_stochastic_eval(
        scenario_id="exact_50",
        task_sha256="sha-50",
        trial_fn=lambda i: StochasticTrialRecord(i, outcomes[i - 1], cost_usd=0.10),  # type: ignore[arg-type]
        config=AdaptiveBandConfig(budget_usd=0.50),
    )
    assert rep_50.finished_trials == 5
    assert rep_50.band == "in_band"
    assert rep_50.stopped == "band_classified"
    assert rep_50.spent_usd == 0.5


def test_witness_preserves_partial_stages_and_teardown_on_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mid-run witness exception MUST preserve prior stage reports and dirty teardown receipt."""
    import types

    import evals.witness as witness_mod
    from evals.harness import EvalBudget, TeardownReceipt

    class _FakeInstance:
        def __init__(self, tmp_path: pathlib.Path) -> None:
            self.tmp_path = tmp_path

        def start(self) -> None:
            return

        def reset(self) -> None:
            return

        def close(self) -> TeardownReceipt:
            return TeardownReceipt(
                server_exited=True,
                remaining_containers=1,
                work_dir_removed=False,
                leaked_pids=(42424,),
                clean=False,
            )

    monkeypatch.setattr(witness_mod, "BlackBoxInstance", _FakeInstance)

    def _seed_fn(_inst: Any, _budget: EvalBudget) -> dict[str, Any]:
        return {"seeded": True}

    def _exploding_edit(_inst: Any, _ctx: dict[str, Any], _budget: EvalBudget) -> None:
        raise RuntimeError("stage 2 exploded")

    def _near_miss(_inst: Any, _ctx: dict[str, Any], _budget: EvalBudget) -> None:
        return

    def _grade(_inst: Any, _ctx: dict[str, Any]) -> GradeReport:
        return GradeReport(assertions=(check_assertion("a1", False, "not yet solved"),))

    fake_mod = types.SimpleNamespace(
        SCENARIO_ID="demo_crash",
        AXIS="axis1",
        __file__=witness_mod.__file__,
        build_witness_spec=lambda: witness_mod.WitnessSpec(
            seed_fn=_seed_fn,
            edit_fn=_exploding_edit,
            near_miss_fn=_near_miss,
            grade_fn=_grade,
        ),
    )

    result = witness_mod.run_witness_for_module(fake_mod, budget=EvalBudget())
    assert result.passed is False
    assert list(result.stages.keys()) == ["seed"]
    assert result.teardown["remaining_containers"] == 1
    assert result.teardown["leaked_pids"] == [42424]
    assert result.teardown["work_dir_removed"] is True
    assert result.teardown["clean"] is False
    assert any("stage 2 exploded" in err for err in result.failures)
    assert any("Dirty teardown detected" in err for err in result.failures)
