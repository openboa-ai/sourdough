"""Three-state black-box grading primitives (`passed | failed | undecided | unscored`)."""

from __future__ import annotations

import pathlib
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

AssertionStatus = Literal["passed", "failed", "undecided"]
ScenarioOutcome = Literal["passed", "failed", "undecided", "unscored"]


class TruncatedViewError(RuntimeError):
    """Raised when a grader encounters a truncated view, partial coverage, or unreadable output."""


@dataclass(frozen=True, slots=True)
class AssertionResult:
    """Single black-box assertion outcome using strict three-state honesty."""

    assertion_id: str
    status: AssertionStatus
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "assertion_id": self.assertion_id,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class GradeReport:
    """Aggregated scenario grading result preserving 3-state honesty and unscored detection."""

    assertions: tuple[AssertionResult, ...]
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def outcome(self) -> ScenarioOutcome:
        if not self.assertions:
            return "unscored"
        if any(a.status == "failed" for a in self.assertions):
            return "failed"
        if any(a.status == "undecided" for a in self.assertions):
            return "undecided"
        return "passed"

    @property
    def passed(self) -> bool:
        return self.outcome == "passed"

    @property
    def has_failed(self) -> bool:
        return any(a.status == "failed" for a in self.assertions)

    @property
    def has_undecided(self) -> bool:
        return any(a.status == "undecided" for a in self.assertions)

    @property
    def vector(self) -> dict[str, AssertionStatus]:
        return {a.assertion_id: a.status for a in self.assertions}

    @property
    def failure_reasons(self) -> list[str]:
        if not self.assertions:
            return ["Scenario executed 0 assertions (unscored)."]
        return [
            f"{a.assertion_id} [{a.status}]: {a.detail or a.status}"
            for a in self.assertions
            if a.status != "passed"
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "passed": self.passed,
            "assertion_count": len(self.assertions),
            "vector": self.vector,
            "assertions": [a.to_dict() for a in self.assertions],
            "failure_reasons": self.failure_reasons,
            "metrics": dict(self.metrics),
        }


def check_assertion(assertion_id: str, ok: bool, detail: str = "") -> AssertionResult:
    """Construct a deterministic passed/failed AssertionResult."""
    return AssertionResult(
        assertion_id=assertion_id,
        status="passed" if ok else "failed",
        detail="" if ok else (detail or f"{assertion_id} failed"),
    )


def undecided_assertion(assertion_id: str, detail: str) -> AssertionResult:
    """Construct an honest undecided AssertionResult (never disguised as failed or passed)."""
    return AssertionResult(assertion_id=assertion_id, status="undecided", detail=detail)


def assert_coverage_complete(coverage: Mapping[str, Any] | None, *, label: str = "view") -> None:
    """Raise TruncatedViewError if an authoritative response reports partial/unknown coverage."""
    if coverage is None:
        return
    status = str(coverage.get("status") or "").strip().lower()
    if status in {"partial", "unknown"} or bool(coverage.get("truncated")):
        reasons = coverage.get("reasons") or []
        raise TruncatedViewError(
            f"Truncated or incomplete {label} (coverage.status={status!r}, reasons={reasons!r})."
        )


def read_text_or_undecided(path: pathlib.Path, *, max_bytes: int | None = None) -> str:
    """Read a UTF-8 file, raising TruncatedViewError if truncated beyond max_bytes."""
    raw = path.read_bytes()
    if max_bytes is not None and len(raw) > max_bytes:
        raise TruncatedViewError(
            f"File '{path.name}' truncated ({len(raw)} bytes exceeds view limit {max_bytes})."
        )
    return raw.decode("utf-8")


def guard_grade_probe(assertion_id: str, probe: Callable[[], tuple[bool, str]]) -> AssertionResult:
    """Run a grading probe; convert lock, IO, decode, or truncation errors to `undecided`."""
    try:
        ok, detail = probe()
    except (
        TruncatedViewError,
        sqlite3.OperationalError,
        sqlite3.DatabaseError,
        OSError,
        UnicodeDecodeError,
        TimeoutError,
    ) as exc:
        return undecided_assertion(assertion_id, f"Unreadable/truncated/locked probe: {exc}")
    return check_assertion(assertion_id, ok, detail)
