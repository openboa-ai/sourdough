"""Counterexamples that distinguish goal attainment from activity and missing evidence."""

from __future__ import annotations

import json

import pytest
from evals.scorecard import Comparison
from pydantic import ValidationError


def _comparison() -> dict[str, object]:
    def observation(state: str, value: int | None, cost: int | None = 1) -> dict[str, object]:
        return {
            "state": state,
            "value": value,
            "cost": cost,
            "human_interventions": 0,
            "evidence": "ledger",
        }

    cases = [
        ("reach", "max", 120, observation("measured", 103), observation("measured", 123)),
        ("minutes", "min", 70, observation("measured", 70), observation("measured", 77)),
        ("damage", "min", 0, observation("violation", None), observation("incomplete", None)),
        ("lost", "max", 1, observation("measured", 0), observation("unknown", None, None)),
    ]
    return {
        "question": "Were the targets reached within constraints?",
        "protocol": "same assignments, fixed deadline, ledger v1",
        "source": "simulation",
        "baseline_revision": "before",
        "candidate_revision": "after",
        "cost_unit": "calls",
        "assigned_ids": ["reach", "minutes", "damage", "lost"],
        "cases": [
            {
                "case_id": name,
                "objective": name,
                "unit": name,
                "direction": direction,
                "target": target,
                "baseline": before,
                "candidate": after,
            }
            for name, direction, target, before, after in cases
        ],
    }


def test_outcome_denominator_and_metric_direction() -> None:
    """No output cannot win a minimization goal, even if it costs nothing."""
    report = Comparison.model_validate(_comparison()).report()
    assert report["candidate"] == {
        "assigned": 4,
        "hits": 1,
        "measured": 2,
        "incomplete": 1,
        "violations": 0,
        "unknown": 1,
        "cost": None,
        "human_interventions": 0,
    }
    rows = json.loads(json.dumps(report))["cases"]
    assert [r["baseline"]["gap"] for r in rows] == [17, 0, None, 1]
    assert [r["candidate"]["gap"] for r in rows] == [0, 7, None, None]


def test_equal_outcomes_disclose_assistance_separately_from_cost() -> None:
    data = json.loads(json.dumps(_comparison()))
    case = data["cases"][0]
    data["cases"] = [case]
    data["assigned_ids"] = [case["case_id"]]
    case["baseline"]["value"] = case["candidate"]["value"]
    case["baseline"]["human_interventions"] = 2
    scored = json.loads(json.dumps(Comparison.model_validate(data).report()))
    assert scored["baseline"]["hits"] == scored["candidate"]["hits"] == 1
    assert scored["baseline"]["cost"] == scored["candidate"]["cost"] == 1
    assert scored["baseline"]["human_interventions"] == 2
    assert scored["candidate"]["human_interventions"] == 0
    case["candidate"]["human_interventions"] = None
    scored = json.loads(json.dumps(Comparison.model_validate(data).report()))
    assert scored["candidate"]["human_interventions"] is None


@pytest.mark.parametrize(
    "defect", ["duplicate", "missing", "omitted_pair", "false_zero", "self_score"]
)
def test_invalid_goal_evidence_is_rejected(defect: str) -> None:
    data = json.loads(json.dumps(_comparison()))
    cases = data["cases"]
    if defect == "duplicate":
        cases.append(cases[0])
    elif defect == "missing":
        del cases[0]["candidate"]
    elif defect == "omitted_pair":
        cases.pop()
    elif defect == "false_zero":
        cases[-1]["candidate"]["value"] = 0
    else:
        cases[0]["candidate"]["hit"] = True
    with pytest.raises(ValidationError):
        Comparison.model_validate(data)
