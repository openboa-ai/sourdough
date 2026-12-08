"""Two-phase monotonic execution + finalize deadline (zero wall-clock dependencies)."""

from __future__ import annotations

import time
from collections.abc import Callable


class Deadline:
    """Monotonic two-phase deadline separating active work from idempotent finalization."""

    def __init__(
        self,
        work_s: float,
        finalize_s: float,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if work_s < 0:
            raise ValueError("work_s must be non-negative.")
        if finalize_s < 0:
            raise ValueError("finalize_s must be non-negative.")
        self._monotonic = monotonic
        self._work_s = float(work_s)
        self._finalize_s = float(finalize_s)
        started = monotonic()
        self._work_deadline = started + self._work_s
        self._finalize_deadline: float | None = None

    @property
    def in_finalize(self) -> bool:
        """Return True once begin_finalize() has transitioned into the finalize window."""
        return self._finalize_deadline is not None

    def begin_finalize(self) -> float:
        """Enter the finalize phase idempotently (repeated calls never extend the deadline)."""
        if self._finalize_deadline is None:
            self._finalize_deadline = self._monotonic() + self._finalize_s
        return self.finalize_remaining()

    def work_remaining(self) -> float:
        """Remaining seconds in the active work window (0.0 once finalize has begun)."""
        if self._finalize_deadline is not None:
            return 0.0
        return max(0.0, self._work_deadline - self._monotonic())

    def finalize_remaining(self) -> float:
        """Remaining seconds in the finalize window (full finalize_s before finalize begins)."""
        if self._finalize_deadline is None:
            return self._finalize_s
        return max(0.0, self._finalize_deadline - self._monotonic())

    def remaining(self) -> float:
        """Remaining seconds in the current active phase (work or finalize)."""
        if self._finalize_deadline is not None:
            return self.finalize_remaining()
        return self.work_remaining()

    def expired(self) -> bool:
        """Return True when the current phase budget is exhausted."""
        return self.remaining() <= 0.0

    def clamp_timeout(self, requested_s: float, *, minimum_s: float = 0.0) -> float:
        """Clamp requested_s to the current remaining budget without exceeding requested_s."""
        req = max(0.0, float(requested_s))
        floor = max(0.0, float(minimum_s))
        rem = self.remaining()
        return min(req, max(floor, rem))


__all__ = ["Deadline"]
