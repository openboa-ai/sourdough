"""Open `HarnessRegistry` and `HarnessDriver` protocol (zero rigid vendor enum lock-in)."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol

from sourdough.domain.errors import ForbiddenError, NotFoundError, ValidationError
from sourdough.domain.policy import validate_harness_slug

_CLI_OPTION_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}\Z")
_SESSION_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")


def validate_session_id(raw: str) -> str:
    """Validate a persisted harness session/thread ID against CLI flag injection."""
    clean = raw.strip()
    if not _SESSION_ID_RE.fullmatch(clean):
        raise ValidationError("invalid_session_id", f"Invalid harness session_id {raw!r}.")
    return clean


def try_parse_session_id(raw: object) -> str | None:
    """Return a validated session/thread ID from untrusted harness output, or None."""
    if not isinstance(raw, str):
        return None
    clean = raw.strip()
    return clean if _SESSION_ID_RE.fullmatch(clean) else None


BASE_FORBIDDEN_OPTION_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "mcp",
        "sandbox",
        "approval",
        "approvals",
        "permission",
        "permissions",
        "hook",
        "hooks",
        "shell",
        "plugin",
        "plugins",
        "settings",
        "setting",
        "proxy",
        "auth",
        "policy",
        "dangerously",
    }
)


def _format_cli_flag_args(raw_key: str, flag: str, val: object) -> tuple[str, ...]:
    if isinstance(val, bool):
        return (flag,) if val else ()
    if isinstance(val, (int, float)):
        if isinstance(val, float) and not math.isfinite(val):
            raise ValidationError("invalid_harness_option", f"Option {raw_key!r} must be finite.")
        return (f"{flag}={val}",)
    if isinstance(val, str):
        if not val or val.startswith("-") or any(ord(ch) < 32 for ch in val):
            raise ValidationError(
                "invalid_harness_option",
                f"Option {raw_key!r} must be a non-empty string without leading '-' or control "
                "chars.",
            )
        return (f"{flag}={val}",)
    raise ValidationError(
        "invalid_harness_option", f"Option {raw_key!r} must be str, bool, int, or float."
    )


def build_cli_option_flags(
    options: tuple[tuple[str, object], ...],
    *,
    driver_label: str,
    forbidden_prefixes: tuple[str, ...],
    forbidden_keys: frozenset[str],
    forbidden_tokens: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Validate declarative CLI `harness_options` against security denylist and render `--flags`."""
    flags: list[str] = []
    seen: set[str] = set()
    for raw_key, val in options:
        norm = raw_key.strip().lower().replace("-", "_")
        if not _CLI_OPTION_KEY_RE.fullmatch(norm):
            raise ValidationError(
                "invalid_harness_option", f"Invalid {driver_label} option key {raw_key!r}."
            )
        tokens = set(norm.split("_"))
        if (
            norm in forbidden_keys
            or norm.startswith(forbidden_prefixes)
            or norm.endswith("base_url")
            or bool(tokens & forbidden_tokens)
        ):
            raise ForbiddenError(
                "forbidden_harness_option",
                f"{driver_label} option {raw_key!r} overrides a protected security boundary.",
            )
        if norm in seen:
            raise ValidationError(
                "invalid_harness_option", f"Duplicate {driver_label} option {raw_key!r}."
            )
        seen.add(norm)
        flags.extend(_format_cli_flag_args(raw_key, f"--{norm.replace('_', '-')}", val))
    return tuple(flags)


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
    writable_config_dir: bool = False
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
