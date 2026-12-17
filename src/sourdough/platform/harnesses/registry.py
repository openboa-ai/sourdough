"""Open `HarnessRegistry` and `HarnessDriver` protocol (zero rigid vendor enum lock-in)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from sourdough.domain.errors import NotFoundError
from sourdough.domain.policy import validate_harness_slug

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.domain.types import GuestPaths, WorkerRunSpec
    from sourdough.platform.harnesses.usage import UsageAccumulator


@dataclass(frozen=True, slots=True)
class HarnessInvocation:
    """Prepared process command, staged config files, env, and optional stdin bytes."""

    command: tuple[str, ...]
    env: tuple[tuple[str, str], ...] = ()
    staged_files: tuple[tuple[str, str], ...] = ()
    stdin_payload: bytes = b""
    use_acp_stdio: bool = False
    extra_rw_subdirs: tuple[str, ...] = ()
    ephemeral_secrets: tuple[str, ...] = ()
    metadata: tuple[tuple[str, object], ...] = field(default_factory=tuple)


class HarnessDriver(Protocol):
    """Thin pluggable adapter translating a `WorkerRunSpec` into a sandboxed process invocation."""

    @property
    def driver_id(self) -> str:
        """Return canonical lowercase driver slug (`codex`, `claude`, `gemini`, `acp`, ...)."""

    @property
    def default_provider(self) -> str | None:
        """Return default LLM provider slug for proxy routing, or None."""

    def prepare_invocation(
        self,
        spec: WorkerRunSpec,
        guest_paths: GuestPaths,
    ) -> HarnessInvocation:
        """Build command, env, staged config files, and stdin for one isolated run."""

    def parse_output_line(self, line: str, acc: UsageAccumulator) -> None:
        """Extract lossless token telemetry and summary from one JSONL stdout line."""


class HarnessRegistry:
    """Extensible registry mapping open `agents.harness` slugs to `HarnessDriver`s."""

    def __init__(self, drivers: Mapping[str, HarnessDriver] | None = None) -> None:
        """Initialize registry with optional pre-registered drivers."""
        self._drivers: dict[str, HarnessDriver] = {}
        for slug, driver in (drivers or {}).items():
            self.register(driver, slug_override=slug)

    def register(self, driver: HarnessDriver, *, slug_override: str | None = None) -> None:
        """Register a driver under its validated slug."""
        slug = validate_harness_slug(slug_override or driver.driver_id)
        self._drivers[slug] = driver

    def get(self, slug: str) -> HarnessDriver:
        """Resolve a registered driver by slug, failing closed if unknown."""
        valid = validate_harness_slug(slug)
        driver = self._drivers.get(valid)
        if driver is None:
            known = ", ".join(sorted(self._drivers))
            raise NotFoundError(
                "unknown_harness_driver",
                f"Harness driver {valid!r} is not registered (known: {known}).",
            )
        return driver

    def list_drivers(self) -> tuple[str, ...]:
        """Return sorted registered driver slugs."""
        return tuple(sorted(self._drivers))
