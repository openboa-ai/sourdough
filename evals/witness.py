"""Four-stage Witness meta-verification (`seed`, `after_edit`, `near_miss`, `after_reset`)."""

from __future__ import annotations

import pathlib
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from evals.grading import GradeReport
from evals.harness import (
    BlackBoxInstance,
    EvalBudget,
    TeardownReceipt,
    compute_task_sha256,
)

WitnessStage = Literal["seed", "after_edit", "near_miss", "after_reset"]
WITNESS_STAGE_ORDER: tuple[WitnessStage, ...] = ("seed", "after_edit", "near_miss", "after_reset")

_WITNESS_VERIFIER_PATHS: tuple[pathlib.Path, ...] = (
    pathlib.Path(__file__).resolve(),
    pathlib.Path(__file__).resolve().parent / "grading.py",
)


@dataclass(frozen=True, slots=True)
class WitnessSpec:
    """Declarative 4-stage witness driver for one black-box scenario."""

    seed_fn: Callable[[BlackBoxInstance, EvalBudget], dict[str, Any]]
    edit_fn: Callable[[BlackBoxInstance, dict[str, Any], EvalBudget], None]
    near_miss_fn: Callable[[BlackBoxInstance, dict[str, Any], EvalBudget], None]
    grade_fn: Callable[[BlackBoxInstance, dict[str, Any]], GradeReport]
    cleanup_fn: Callable[[dict[str, Any]], None] | None = None


@dataclass(frozen=True, slots=True)
class WitnessValidationResult:
    """Validation outcome across the 4 mandatory Witness stages."""

    scenario_id: str
    axis: str
    task_sha256: str
    passed: bool
    duration_seconds: float
    failures: tuple[str, ...] = ()
    stages: dict[str, dict[str, Any]] = field(default_factory=dict)
    teardown: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "axis": self.axis,
            "task_sha256": self.task_sha256,
            "passed": self.passed,
            "duration_seconds": self.duration_seconds,
            "failures": list(self.failures),
            "stages": dict(self.stages),
            "teardown": dict(self.teardown),
        }


def _validate_must_fail_stage(stage_name: str, report: GradeReport, reason: str) -> list[str]:
    if not report.assertions:
        return []
    errs: list[str] = []
    if report.has_undecided:
        errs.append(
            f"Stage '{stage_name}' contains 'undecided' assertions; "
            f"'{stage_name}' cannot fail via undecided."
        )
    if not report.has_failed:
        errs.append(f"Stage '{stage_name}' did not produce any 'failed' assertion ({reason}).")
    return errs


def validate_witness_stages(
    *,
    seed: GradeReport,
    after_edit: GradeReport,
    near_miss: GradeReport,
    after_reset: GradeReport,
) -> list[str]:
    """Validate all 4 Witness meta-verification invariants strictly.

    Rules:
    1. Every stage must execute >= 1 assertion (0 assertions -> unscored fails witness).
    2. `seed`: must have >= 1 `failed` assertion AND 0 `undecided` assertions.
    3. `after_edit`: must have `outcome == "passed"` (all assertions passed, 0 failed/undecided).
    4. `near_miss`: must have >= 1 `failed` assertion AND 0 `undecided` assertions.
    5. `after_reset`: must reproduce the exact `seed` assertion vector with zero state bleed.
    """
    stages = (
        ("seed", seed),
        ("after_edit", after_edit),
        ("near_miss", near_miss),
        ("after_reset", after_reset),
    )
    errors = [
        f"Stage '{name}' executed 0 assertions (unscored)."
        for name, report in stages
        if not report.assertions
    ]
    errors.extend(_validate_must_fail_stage("seed", seed, "vacuous scenario grader"))
    if after_edit.assertions and after_edit.outcome != "passed":
        errors.append(
            f"Stage 'after_edit' expected outcome='passed', got '{after_edit.outcome}': "
            f"{after_edit.failure_reasons}"
        )
    errors.extend(
        _validate_must_fail_stage(
            "near_miss",
            near_miss,
            "grader failed to catch plausible almost-right perturbation",
        )
    )
    if seed.assertions and after_reset.assertions and after_reset.vector != seed.vector:
        errors.append(
            "Stage 'after_reset' did not reproduce exact 'seed' assertion vector "
            f"(seed={seed.vector}, after_reset={after_reset.vector})."
        )
    return errors


def _cleanup_ctx(spec: WitnessSpec, ctx: dict[str, Any] | None) -> None:
    if ctx is not None and spec.cleanup_fn is not None:
        spec.cleanup_fn(ctx)


def _finalize_teardown_receipt(
    teardown_receipt: TeardownReceipt | None,
    tmp_path: pathlib.Path | None,
) -> TeardownReceipt | None:
    if teardown_receipt is None or tmp_path is None:
        return teardown_receipt
    work_removed = not tmp_path.exists()
    return TeardownReceipt(
        server_exited=teardown_receipt.server_exited,
        remaining_containers=teardown_receipt.remaining_containers,
        work_dir_removed=work_removed,
        leaked_pids=teardown_receipt.leaked_pids,
        clean=(
            teardown_receipt.server_exited
            and teardown_receipt.remaining_containers == 0
            and work_removed
            and not teardown_receipt.leaked_pids
        ),
    )


def _execute_witness_lifecycle(
    spec: WitnessSpec,
    *,
    scenario_id: str,
    budget: EvalBudget,
) -> tuple[dict[WitnessStage, GradeReport], TeardownReceipt | None, list[str]]:
    stage_reports: dict[WitnessStage, GradeReport] = {}
    teardown_receipt: TeardownReceipt | None = None
    tmp_path: pathlib.Path | None = None
    errors: list[str] = []
    ctx1: dict[str, Any] | None = None
    ctx2: dict[str, Any] | None = None

    try:
        with tempfile.TemporaryDirectory(prefix=f"sd-witness-{scenario_id}-") as tmp:
            tmp_path = pathlib.Path(tmp)
            inst = BlackBoxInstance(tmp_path)
            try:
                inst.start()
                # Stage 1: seed (untouched seeded state)
                ctx1 = spec.seed_fn(inst, budget)
                stage_reports["seed"] = spec.grade_fn(inst, ctx1)

                # Stage 2: after_edit (reference valid solution applied to seeded state)
                spec.edit_fn(inst, ctx1, budget)
                stage_reports["after_edit"] = spec.grade_fn(inst, ctx1)
                _cleanup_ctx(spec, ctx1)
                ctx1 = None

                # Stage 4 (executed right after dirty after_edit to prove zero state bleed):
                # reset instance cleanly and confirm identical seed assertion vector.
                inst.reset()
                ctx2 = spec.seed_fn(inst, budget)
                stage_reports["after_reset"] = spec.grade_fn(inst, ctx2)

                # Stage 3: near_miss (plausible almost-right perturbation on clean reset seed)
                spec.near_miss_fn(inst, ctx2, budget)
                stage_reports["near_miss"] = spec.grade_fn(inst, ctx2)
            finally:
                _cleanup_ctx(spec, ctx1)
                _cleanup_ctx(spec, ctx2)
                teardown_receipt = inst.close()
    except Exception as exc:
        errors.append(f"Unhandled witness exception: {exc}")
    teardown_receipt = _finalize_teardown_receipt(teardown_receipt, tmp_path)
    return stage_reports, teardown_receipt, errors


def run_witness_for_module(
    mod: Any,
    *,
    budget: EvalBudget,
) -> WitnessValidationResult:
    """Execute deterministic 4-stage Witness verification for one scenario module."""
    t0 = time.monotonic()
    scenario_id = str(mod.SCENARIO_ID)
    axis = str(mod.AXIS)
    mod_file = pathlib.Path(str(mod.__file__)).resolve()
    task_sha256 = compute_task_sha256(mod_file, _WITNESS_VERIFIER_PATHS)
    spec_builder = getattr(mod, "build_witness_spec", None)
    if spec_builder is None:
        return WitnessValidationResult(
            scenario_id=scenario_id,
            axis=axis,
            task_sha256=task_sha256,
            passed=False,
            duration_seconds=round(time.monotonic() - t0, 3),
            failures=(f"Scenario '{scenario_id}' does not define build_witness_spec().",),
        )
    spec: WitnessSpec = spec_builder()

    stage_reports, teardown_receipt, errors = _execute_witness_lifecycle(
        spec, scenario_id=scenario_id, budget=budget
    )

    if len(stage_reports) == 4:
        errors.extend(
            validate_witness_stages(
                seed=stage_reports["seed"],
                after_edit=stage_reports["after_edit"],
                near_miss=stage_reports["near_miss"],
                after_reset=stage_reports["after_reset"],
            )
        )
    if teardown_receipt is not None and not teardown_receipt.clean:
        errors.append(f"Dirty teardown detected: {teardown_receipt.to_dict()}")

    ordered_stages: dict[str, dict[str, Any]] = {
        str(stage): stage_reports[stage].to_dict()
        for stage in WITNESS_STAGE_ORDER
        if stage in stage_reports
    }
    return WitnessValidationResult(
        scenario_id=scenario_id,
        axis=axis,
        task_sha256=task_sha256,
        passed=len(errors) == 0 and len(stage_reports) == 4,
        duration_seconds=round(time.monotonic() - t0, 3),
        failures=tuple(errors),
        stages=ordered_stages,
        teardown=teardown_receipt.to_dict() if teardown_receipt is not None else {},
    )
