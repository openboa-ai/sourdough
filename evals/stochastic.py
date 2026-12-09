"""Stochastic live-model eval discipline: adaptive 3-or-5 banding, budgets, staleness & A/B."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

DifficultyBand = Literal["too_hard", "in_band", "too_easy", "incomplete"]
StochasticOutcome = Literal["passed", "failed", "unfinished_error", "unscored", "cancelled"]
StopReason = Literal["band_classified", "budget", "retry_limit"]

_FINISHED_OUTCOMES: frozenset[str] = frozenset({"passed", "failed"})
_MICRO_USD_SCALE = Decimal("1000000")


def _to_micro_usd(amount_usd: float) -> int:
    return int(
        (Decimal(str(amount_usd)) * _MICRO_USD_SCALE).quantize(
            Decimal("1"),
            rounding=ROUND_HALF_UP,
        )
    )


@dataclass(frozen=True, slots=True)
class AdaptiveBandConfig:
    """Configuration for adaptive 3-or-5 difficulty banding and pre-flight budget cutoffs."""

    budget_usd: float
    initial_trials: int = 3
    expanded_trials: int = 5
    max_unfinished_retries: int = 2


@dataclass(frozen=True, slots=True)
class StochasticTrialRecord:
    """Outcome and cost of one live-model trial attempt."""

    attempt_index: int
    outcome: StochasticOutcome
    cost_usd: float
    tokens_used: int = 0
    detail: str = ""

    @property
    def is_finished(self) -> bool:
        return self.outcome in _FINISHED_OUTCOMES


@dataclass(frozen=True, slots=True)
class StochasticEvalReport:
    """Calibrated difficulty-band summary pinned to scenario + verifier task_sha256."""

    scenario_id: str
    task_sha256: str
    band: DifficultyBand
    stopped: StopReason
    finished_trials: int
    passed_trials: int
    unfinished_trials: int
    pass_rate: float | None
    spent_usd: float
    max_cost_so_far_usd: float
    budget_usd: float
    records: tuple[StochasticTrialRecord, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "task_sha256": self.task_sha256,
            "band": self.band,
            "stopped": self.stopped,
            "finished_trials": self.finished_trials,
            "passed_trials": self.passed_trials,
            "unfinished_trials": self.unfinished_trials,
            "pass_rate": self.pass_rate,
            "spent_usd": round(self.spent_usd, 6),
            "max_cost_so_far_usd": round(self.max_cost_so_far_usd, 6),
            "budget_usd": round(self.budget_usd, 6),
            "records": [
                {
                    "attempt_index": r.attempt_index,
                    "outcome": r.outcome,
                    "cost_usd": round(r.cost_usd, 6),
                    "tokens_used": r.tokens_used,
                    "detail": r.detail,
                }
                for r in self.records
            ],
        }


def classify_3_or_5_band(finished_passes: Sequence[bool]) -> DifficultyBand:
    """Classify adaptive 3-or-5 difficulty band from finished trials only.

    - After 3 finished trials: 0/3 -> too_hard, 3/3 -> too_easy, 1-2/3 -> incomplete (+2 more).
    - After 5 finished trials: 0/5 -> too_hard, 1-3/5 -> in_band, 4-5/5 -> too_easy.
    """
    n = len(finished_passes)
    if n < 3:
        return "incomplete"
    if n < 5:
        wins = sum(1 for ok in finished_passes[:3] if ok)
        if wins == 0:
            return "too_hard"
        if wins == 3:
            return "too_easy"
        return "incomplete"
    wins5 = sum(1 for ok in finished_passes[:5] if ok)
    if wins5 == 0:
        return "too_hard"
    if wins5 <= 3:
        return "in_band"
    return "too_easy"


def is_difficulty_record_stale(record: Mapping[str, Any], current_task_sha256: str) -> bool:
    """Return True whenever a persisted difficulty record's task_sha256 differs from current."""
    recorded = str(record.get("task_sha256") or "").strip()
    return not recorded or recorded != current_task_sha256


def _should_stop_for_budget(
    spent_micro: int,
    max_cost_micro: int,
    budget_micro: int,
) -> bool:
    if budget_micro < 0:
        return True
    if spent_micro > budget_micro:
        return True
    return max_cost_micro > 0 and (spent_micro + max_cost_micro) > budget_micro


def run_adaptive_stochastic_eval(
    *,
    scenario_id: str,
    task_sha256: str,
    trial_fn: Callable[[int], StochasticTrialRecord],
    config: AdaptiveBandConfig,
) -> StochasticEvalReport:
    """Execute adaptive 3-or-5 trials with unfinished exclusion & pre-flight budget cutoffs."""
    records: list[StochasticTrialRecord] = []
    finished_passes: list[bool] = []
    unfinished_count = 0
    budget_micro = _to_micro_usd(float(config.budget_usd))
    spent_micro = 0
    max_cost_micro = 0
    stopped: StopReason = "band_classified"
    attempt = 0

    while True:
        band = classify_3_or_5_band(finished_passes)
        if band != "incomplete":
            stopped = "band_classified"
            break
        if _should_stop_for_budget(spent_micro, max_cost_micro, budget_micro):
            stopped = "budget"
            break
        attempt += 1
        rec = trial_fn(attempt)
        records.append(rec)
        cost_micro = max(0, _to_micro_usd(float(rec.cost_usd)))
        spent_micro += cost_micro
        if cost_micro > max_cost_micro:
            max_cost_micro = cost_micro
        if rec.is_finished:
            finished_passes.append(rec.outcome == "passed")
        else:
            unfinished_count += 1
            if unfinished_count > config.max_unfinished_retries:
                stopped = "retry_limit"
                break

    finished_n = len(finished_passes)
    passed_n = sum(1 for ok in finished_passes if ok)
    pass_rate = round(passed_n / finished_n, 4) if finished_n > 0 else None
    return StochasticEvalReport(
        scenario_id=scenario_id,
        task_sha256=task_sha256,
        band=classify_3_or_5_band(finished_passes),
        stopped=stopped,
        finished_trials=finished_n,
        passed_trials=passed_n,
        unfinished_trials=unfinished_count,
        pass_rate=pass_rate,
        spent_usd=spent_micro / 1_000_000,
        max_cost_so_far_usd=max_cost_micro / 1_000_000,
        budget_usd=config.budget_usd,
        records=tuple(records),
    )


def build_alternating_ab_schedule(
    iterations: int,
    *,
    control: str = "control",
    treatment: str = "treatment",
) -> list[tuple[int, tuple[str, str]]]:
    """Build matched alternating-order A/B schedule (odd: A->B, even: B->A)."""
    if iterations < 1:
        return []
    schedule: list[tuple[int, tuple[str, str]]] = []
    for idx in range(1, iterations + 1):
        order = (control, treatment) if idx % 2 == 1 else (treatment, control)
        schedule.append((idx, order))
    return schedule


@dataclass(frozen=True, slots=True)
class AbPairMeasurement:
    """Single matched alternating-order A/B pair measurement."""

    iteration: int
    order: tuple[str, str]
    control_value: float
    treatment_value: float

    @property
    def delta(self) -> float:
        return self.treatment_value - self.control_value


def run_alternating_ab(
    iterations: int,
    run_arm: Callable[[str, int, int], float],
    *,
    control: str = "control",
    treatment: str = "treatment",
) -> dict[str, Any]:
    """Run matched alternating-order A/B arms and surface order/cache bias."""
    pairs: list[AbPairMeasurement] = []
    for iteration, order in build_alternating_ab_schedule(
        iterations, control=control, treatment=treatment
    ):
        results: dict[str, float] = {}
        for position, arm in enumerate(order, start=1):
            results[arm] = float(run_arm(arm, iteration, position))
        pairs.append(
            AbPairMeasurement(
                iteration=iteration,
                order=order,
                control_value=results[control],
                treatment_value=results[treatment],
            )
        )

    def _mean(vals: Sequence[float]) -> float | None:
        return round(sum(vals) / len(vals), 4) if vals else None

    odd_deltas = [p.delta for p in pairs if p.iteration % 2 == 1]
    even_deltas = [p.delta for p in pairs if p.iteration % 2 == 0]
    odd_mean = _mean(odd_deltas)
    even_mean = _mean(even_deltas)
    order_bias = (
        round(odd_mean - even_mean, 4) if odd_mean is not None and even_mean is not None else None
    )
    return {
        "iterations": len(pairs),
        "control_mean": _mean([p.control_value for p in pairs]),
        "treatment_mean": _mean([p.treatment_value for p in pairs]),
        "mean_delta": _mean([p.delta for p in pairs]),
        "odd_order_mean_delta": odd_mean,
        "even_order_mean_delta": even_mean,
        "order_bias_delta": order_bias,
        "pairs": [
            {
                "iteration": p.iteration,
                "order": list(p.order),
                "control_value": p.control_value,
                "treatment_value": p.treatment_value,
                "delta": round(p.delta, 4),
            }
            for p in pairs
        ],
    }
