"""Epistemic coverage accumulators and bounded-list truncation tracking."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

CoverageStatus = Literal["complete", "partial", "unknown"]

_STATUS_RANK: dict[CoverageStatus, int] = {
    "complete": 0,
    "partial": 1,
    "unknown": 2,
}


@dataclass(frozen=True, slots=True)
class BoundedList[T]:
    """Bounded slice preserving exact omitted item count for epistemic honesty."""

    items: tuple[T, ...]
    omitted_count: int = 0

    def __post_init__(self) -> None:
        if self.omitted_count < 0:
            raise ValueError("omitted_count must be >= 0")

    @property
    def total_count(self) -> int:
        return len(self.items) + self.omitted_count

    @property
    def truncated(self) -> bool:
        return self.omitted_count > 0

    def omitted_suffix(self) -> str:
        return f" (+{self.omitted_count} omitted)" if self.omitted_count > 0 else ""

    @classmethod
    def from_sequence(
        cls,
        seq: Sequence[T],
        *,
        limit: int,
        take_tail: bool = False,
    ) -> BoundedList[T]:
        """Slice seq to at most limit items, preserving exact omitted_count."""
        if limit < 0:
            raise ValueError("limit must be >= 0")
        full = tuple(seq)
        if len(full) <= limit:
            return cls(items=full, omitted_count=0)
        kept = full[-limit:] if (take_tail and limit > 0) else full[:limit]
        return cls(items=kept, omitted_count=len(full) - len(kept))


class CoverageAccumulator:
    """Monotonic epistemic coverage tracker with precedence unknown > partial > complete.

    Zero observations finalize to ``"unknown"`` so empty or unmeasured queries never
    masquerade as complete coverage.
    """

    def __init__(self) -> None:
        self._observations: int = 0
        self._status: CoverageStatus = "complete"
        self._reasons: list[str] = []
        self._omitted_counts: dict[str, int] = {}

    def _raise_status(self, candidate: CoverageStatus) -> None:
        if _STATUS_RANK[candidate] > _STATUS_RANK[self._status]:
            self._status = candidate

    def _add_reason(self, reason: str) -> None:
        clean = reason.strip()
        if clean and clean not in self._reasons:
            self._reasons.append(clean)

    def observe_complete(self) -> None:
        """Record one complete, untruncated observation."""
        self._observations += 1

    def observe_partial(
        self,
        source: str,
        *,
        reason: str,
        omitted: int | None = None,
    ) -> None:
        """Record a truncated or capped observation and optional exact omitted count."""
        self._observations += 1
        self._raise_status("partial")
        self._add_reason(reason)
        if omitted is not None and omitted > 0:
            self._omitted_counts[source] = self._omitted_counts.get(source, 0) + omitted

    def observe_unknown(self, source: str, *, reason: str) -> None:
        """Record an unmeasurable or failed observation (highest severity)."""
        del source
        self._observations += 1
        self._raise_status("unknown")
        self._add_reason(reason)

    def observe_bounded_query(self, source: str, *, returned: int, limit: int) -> None:
        """Observe a `.limit(limit)` query; hitting the cap downgrades coverage to partial."""
        if limit <= 0:
            self.observe_unknown(source, reason=f"{source}_invalid_limit:{limit}")
            return
        if returned >= limit:
            self.observe_partial(source, reason=f"{source}_limit_reached:{limit}")
            return
        self.observe_complete()

    def observe_bounded_list(self, source: str, bounded: BoundedList[Any]) -> None:
        """Observe a BoundedList slice, recording exact omitted count when truncated."""
        if bounded.omitted_count > 0:
            self.observe_partial(
                source,
                reason=f"{source}_truncated:{len(bounded.items)}/{bounded.total_count}",
                omitted=bounded.omitted_count,
            )
            return
        self.observe_complete()

    @property
    def status(self) -> CoverageStatus:
        """Final coverage status: zero observations always report 'unknown'."""
        if self._observations == 0:
            return "unknown"
        return self._status

    @property
    def reasons(self) -> tuple[str, ...]:
        if self._observations == 0:
            return ("no_observations",)
        return tuple(self._reasons)

    @property
    def omitted_counts(self) -> dict[str, int]:
        return dict(self._omitted_counts)

    def to_dict(self) -> dict[str, Any]:
        """Serialize coverage report for API, scorecard, and summary payloads."""
        return {
            "status": self.status,
            "reasons": list(self.reasons),
            "omitted_counts": dict(self._omitted_counts),
        }


__all__ = ["BoundedList", "CoverageAccumulator", "CoverageStatus"]
