"""Compare independently observed company outcomes under a shared evaluation protocol."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

type Label = Annotated[str, Field(min_length=1, pattern=r"\S")]


def _total(values: list[int | None]) -> int | None:
    """A missing observation precludes a total, even when all known values are zero."""
    total = 0
    for value in values:
        if value is None:
            return None
        total += value
    return total


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Observation(Record):
    """Only an independently measured, constraint-compliant outcome can earn a hit."""

    state: Literal["measured", "violation", "incomplete", "unknown"]
    value: int | None
    cost: Annotated[int, Field(ge=0)] | None
    human_interventions: Annotated[int, Field(ge=0)] | None
    evidence: Label

    @model_validator(mode="after")
    def check_value(self) -> Self:
        if (self.state == "measured") != (self.value is not None):
            raise ValueError("Only measured outcomes have a scoreable value.")
        return self


class Case(Record):
    """One assigned trial, with a common target in the objective's own units."""

    case_id: Label
    objective: Label
    unit: Label
    direction: Literal["min", "max"]
    target: int
    baseline: Observation
    candidate: Observation

    def gap(self, observed: Observation) -> int | None:
        if observed.value is None:
            return None
        delta = observed.value - self.target
        return max(0, delta if self.direction == "min" else -delta)


class Comparison(Record):
    """Keep source, budget and scoring conditions visible alongside every paired result."""

    question: Label
    protocol: Label
    source: Literal["simulation", "replay", "fresh_model", "operation"]
    baseline_revision: Label
    candidate_revision: Label
    cost_unit: Label
    assigned_ids: Annotated[list[Label], Field(min_length=1)]
    cases: Annotated[list[Case], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_trials(self) -> Self:
        expected = set(self.assigned_ids)
        observed = {case.case_id for case in self.cases}
        if len(expected) != len(self.assigned_ids) or len(observed) != len(self.cases):
            raise ValueError("Each assigned trial must appear exactly once.")
        if expected != observed:
            raise ValueError("Record every assigned trial, including unknown outcomes.")
        return self

    def report(self) -> dict[str, object]:
        result = self.model_dump()
        for side in ("baseline", "candidate"):
            observations: list[Observation] = []
            hits = 0
            for case, row in zip(self.cases, result["cases"], strict=True):
                observation = case.baseline if side == "baseline" else case.candidate
                gap = case.gap(observation)
                row[side]["gap"] = gap
                hits += int(gap == 0)
                observations.append(observation)
            states = [o.state for o in observations]
            result[side] = {
                "hits": hits,
                "assigned": len(self.cases),
                "measured": states.count("measured"),
                "violations": states.count("violation"),
                "incomplete": states.count("incomplete"),
                "unknown": states.count("unknown"),
                "cost": _total([o.cost for o in observations]),
                "human_interventions": _total([o.human_interventions for o in observations]),
            }
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=pathlib.Path)
    args = parser.parse_args()
    try:
        pairs = Comparison.model_validate_json(args.observations.read_bytes())
    except (OSError, ValidationError) as exc:
        parser.error(str(exc))
    sys.stdout.write(json.dumps(pairs.report(), ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
