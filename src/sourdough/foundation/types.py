"""Canonical domain enums, immutable value objects, JSON codec, and pagination primitives."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import pathlib
import re
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# ---------------------------------------------------------------------------
# Canonical Literal Unions (1:1 parity with glossary.md & storage.md)
# ---------------------------------------------------------------------------

type MemberRole = Literal["owner", "operator", "viewer"]
type MemberStatus = Literal["active", "revoked"]
type DeviceKind = Literal["browser", "mobile", "desktop", "cli", "loopback"]
type StepUpCredentialKind = Literal["none", "webauthn_uv", "local_dev_key"]

type CompanyStatus = Literal["active", "deleted"]
type AgentStatus = Literal["active", "paused", "retired"]
type ConnectorKind = Literal["mcp", "http", "git", "channel"]
type ConnectorStatus = Literal["active", "disabled"]
type TriggerKind = Literal["cron", "timer", "event"]
type TriggerStatus = Literal["active", "paused", "fired", "cancelled"]
type PriorityLane = Literal[1, 2, 3]

type TaskStatus = Literal["open", "running", "blocked", "waiting_human", "done", "cancelled"]
type IsolationScope = Literal["standard", "read_only", "workspace_blind"]
type SessionStatus = Literal[
    "queued",
    "running",
    "waiting_proposal",
    "waiting_async",
    "completed",
    "failed",
    "cancelled",
]
type SessionEventType = Literal[
    "turn_input",
    "llm_output",
    "tool_result",
    "compaction",
    "proposal_resolution",
    "merge_gate_receipt",
    "review_attestation",
    "skill_loaded",
    "finding",
    "system_notice",
]

type Provenance = Literal[
    "trusted_charter",
    "human_judgment",
    "internal_workspace",
    "untrusted_external",
]
type ActionRisk = Literal["read", "internal_write", "external_write", "financial"]
type PolicyDecisionKind = Literal["allow", "deny", "require_proposal"]

type StopKind = Literal[
    "financial_threshold",
    "authority_expansion",
    "irreversible_external",
    "unresolvable_deadlock",
]
type ProposalActionKind = Literal[
    "external_action",
    "gated_merge",
    "strategic_choice",
    "deadlock_reconcile",
    "deadlock_retry",
]
type ProposalStatus = Literal[
    "pending",
    "approved",
    "steered",
    "rejected",
    "reconciled",
    "expired",
    "cancelled",
]
type FulfillmentStatus = Literal[
    "not_applicable",
    "pending",
    "completed",
    "failed",
    "cancelled",
]
type ExternalActionStatus = Literal[
    "held",
    "executing",
    "confirmed",
    "failed",
    "unknown",
    "cancelled",
]
type BudgetPeriodKind = Literal["daily", "monthly"]
type BudgetScopeKind = Literal["operating", "autonomous_financial", "approved_financial"]

type FindingKind = Literal["opportunity", "risk", "assumption_challenge", "anomaly"]
type FindingStatus = Literal["open", "acknowledged", "promoted", "dismissed"]
type SecretStatus = Literal["pending", "active", "awaiting_rebind", "revoked"]
type IdempotencyScopeKind = Literal[
    "api",
    "auth_nonce",
    "step_up_challenge",
    "webhook",
    "trigger",
    "spend",
    "alert",
]
type AuditActorType = Literal["member", "agent", "system"]
type AuditOutcome = Literal["allowed", "denied", "paused", "succeeded", "failed"]

type PresenceState = Literal["waiting_on_you", "working", "quiet"]
type ExportMode = Literal["declarative", "snapshot"]
type BlobTier = Literal["artifacts", "ephemeral"]
type SearchMode = Literal["ranked", "exact"]
type LlmProviderName = Literal["anthropic", "openai", "google"]
type LlmBindingMethod = Literal["api", "cli"]
type LlmCostBasis = Literal["api_rate_card", "cli_subscription"]
type LlmAdapterKind = Literal[
    "anthropic-native",
    "openai-native",
    "google-native",
    "openai-compat",
    "codex-cli",
    "claude-cli",
    "gemini-cli",
]

_CLI_ADAPTER_KINDS: frozenset[str] = frozenset({"codex-cli", "claude-cli", "gemini-cli"})


def is_cli_adapter_kind(adapter_kind: str) -> bool:
    """Return True strictly for local tool-less CLI `LlmGateway` adapters."""
    return adapter_kind in _CLI_ADAPTER_KINDS


def cli_adapter_for_provider(provider: LlmProviderName) -> LlmAdapterKind:
    """Map canonical provider family to its local tool-less CLI adapter kind."""
    if provider == "anthropic":
        return "claude-cli"
    if provider == "google":
        return "gemini-cli"
    return "codex-cli"


def provider_for_adapter_kind(adapter_kind: str) -> LlmProviderName | None:
    """Return canonical provider family for an `LlmAdapterKind`, or `None` for `openai-compat`."""
    if adapter_kind in {"anthropic-native", "claude-cli"}:
        return "anthropic"
    if adapter_kind in {"openai-native", "codex-cli"}:
        return "openai"
    if adapter_kind in {"google-native", "gemini-cli"}:
        return "google"
    return None


# ---------------------------------------------------------------------------
# Strict JSON Value Codec & Hashing (zero untyped Any bags)
# ---------------------------------------------------------------------------

type JsonPrimitive = str | int | float | bool | None
type JsonValue = JsonPrimitive | Sequence["JsonValue"] | Mapping[str, "JsonValue"]
type JsonObject = Mapping[str, JsonValue]


def _coerce_json_value(value: JsonValue) -> object:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite float (NaN/Infinity) is not valid RFC 8259 JSON.")
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise TypeError("Raw bytes are not valid JSON values.")
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f"JSON object keys must be strings, got {type(k).__name__}.")
            out[k] = _coerce_json_value(v)
        return out
    if isinstance(value, Sequence):
        return [_coerce_json_value(item) for item in value]
    raise TypeError(f"Unsupported JSON value type: {type(value).__name__}")


def canonical_json_dumps(value: JsonValue) -> str:
    """Serialize RFC 8259 JSON deterministically (sorted keys, compact, finite numbers)."""
    normalized = _coerce_json_value(value)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def sha256_hex(data: bytes | str) -> str:
    """Compute lowercase 64-char SHA-256 hex digest."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def canonical_json_sha256(value: JsonValue) -> str:
    """Compute SHA-256 over canonical deterministic JSON encoding."""
    return sha256_hex(canonical_json_dumps(value))


# ---------------------------------------------------------------------------
# Cancellation Token (cooperative 0ms Company Pause & lease-loss abort)
# ---------------------------------------------------------------------------


def _resolve_cancel_future(fut: asyncio.Future[str], reason: str) -> None:
    if not fut.done():
        fut.set_result(reason)


class CancellationToken:
    """Thread-safe cooperative cancellation handle triggered on Company Pause or lease loss."""

    def __init__(self) -> None:
        """Initialize an uncancelled token (safe across sync init and multiple event loops)."""
        self._lock = threading.Lock()
        self._cancelled = False
        self._reason: str | None = None
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[str]]] = []

    def cancel(self, reason: str = "cancelled") -> None:
        """Mark token cancelled atomically and wake any registered waiters immediately."""
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            self._reason = reason
            waiters = self._waiters
            self._waiters = []
        for loop, fut in waiters:
            if not fut.done() and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(_resolve_cancel_future, fut, reason)
                except RuntimeError:
                    continue

    @property
    def is_cancelled(self) -> bool:
        """Return whether cancellation has been signaled."""
        with self._lock:
            return self._cancelled

    @property
    def reason(self) -> str | None:
        """Return cancellation reason if cancelled."""
        with self._lock:
            return self._reason

    async def wait(self) -> str:
        """Suspend until cancellation is signaled and return the reason."""
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._cancelled:
                return self._reason if self._reason is not None else "cancelled"
            fut: asyncio.Future[str] = loop.create_future()
            entry = (loop, fut)
            self._waiters.append(entry)
        try:
            return await fut
        finally:
            with self._lock:
                if entry in self._waiters:
                    self._waiters.remove(entry)


# ---------------------------------------------------------------------------
# Closed Boundary Models (Policy, Receipts, Artifacts, Pagination)
# ---------------------------------------------------------------------------


class ReviewPolicy(BaseModel):
    """Owner-configured security approval paths and optional peer quality-review paths."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    require_owner_approval_paths: tuple[str, ...] = ()
    require_non_author_review_paths: tuple[str, ...] = ()


class LearningBounds(BaseModel):
    """Hard owner-enforced pace and budget bounds on autonomous P3 learning triggers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_learning_interval_seconds: int = Field(default=3600, ge=60, le=86400 * 7)
    max_learning_fires_per_day: int = Field(default=4, ge=1, le=24)
    learning_budget_cutoff_bps: int = Field(default=8500, ge=0, le=10000)


class ConnectorRateLimit(BaseModel):
    """Per-agent bounded call rate on one connector."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_calls_per_minute: int = Field(ge=1, le=10000)


_OCI_HOST_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?"
_OCI_DOMAIN_RE = re.compile(
    rf"^(?:localhost(?::[1-9][0-9]{{0,4}})?|"
    rf"{_OCI_HOST_LABEL}(?:\.{_OCI_HOST_LABEL})+(?::[1-9][0-9]{{0,4}})?|"
    rf"{_OCI_HOST_LABEL}:[1-9][0-9]{{0,4}})\Z"
)
_OCI_PATH_SEG_RE = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*\Z")
_OCI_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
_OCI_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")


def _validate_oci_domain(domain: str) -> None:
    if _OCI_DOMAIN_RE.fullmatch(domain) is None:
        raise ValueError(f"Invalid OCI registry domain: {domain!r}")
    if ":" in domain:
        port = int(domain.rsplit(":", 1)[1])
        if not (1 <= port <= 65535):
            raise ValueError(f"Invalid OCI registry port in {domain!r}")


def validate_sandbox_image_ref(image: str, *, require_digest: bool = False) -> str:
    """Validate an OCI image reference per strict OCI distribution grammar."""
    if not image or len(image) > 255:
        raise ValueError("Sandbox image reference must be 1..255 characters.")
    if image.startswith("-") or ".." in image or "//" in image or any(c.isspace() for c in image):
        raise ValueError(f"Invalid sandbox image reference: {image!r}")
    rest, sep, digest = image.partition("@")
    if sep:
        if _OCI_DIGEST_RE.fullmatch(digest) is None:
            raise ValueError(f"Invalid OCI digest suffix: {image!r}")
    elif require_digest:
        raise ValueError(
            "Production sandbox image references must be digest-pinned (@sha256:<64-hex>)."
        )
    parts = rest.split("/")
    if len(parts) >= 2 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        _validate_oci_domain(parts[0])
        repo_parts = parts[1:]
    else:
        repo_parts = parts
    last, tag_sep, tag = repo_parts[-1].partition(":")
    if tag_sep and _OCI_TAG_RE.fullmatch(tag) is None:
        raise ValueError(f"Invalid OCI tag in image reference: {image!r}")
    repo_parts = [*repo_parts[:-1], last]
    if not repo_parts or any(_OCI_PATH_SEG_RE.fullmatch(seg) is None for seg in repo_parts):
        raise ValueError(f"Sandbox image reference does not match OCI grammar: {image!r}")
    return image


class CompanyPolicy(BaseModel):
    """Five-axis founder-facing policy model stored in `company.policy_json`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Axis 1: Spend & Financial Ceilings (exact integer *_micros)
    daily_budget_micros: int = Field(default=50_000_000, ge=0)
    monthly_budget_micros: int | None = Field(default=750_000_000, ge=0)
    max_task_cost_micros: int = Field(default=25_000_000, ge=0)
    financial_auto_limit_micros: int = Field(default=0, ge=0)
    daily_financial_limit_micros: int = Field(default=0, ge=0)
    monthly_financial_limit_micros: int | None = Field(default=None, ge=0)

    # Axis 2: Concurrency, Default Entry & Compute Profile
    max_concurrent_sessions: int = Field(default=4, ge=1, le=64)
    default_agent_id: str | None = None
    default_sandbox_image: str = "sourdough-sandbox:local"

    # Axis 3: External Surface (allowed_hosts defaults strictly empty [])
    allowed_connectors: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    action_risk_overrides: dict[str, PolicyDecisionKind] = Field(default_factory=dict)

    # Axis 4: Branch Review Protection
    review_policy: ReviewPolicy = Field(default_factory=ReviewPolicy)

    # Axis 5: Learning Pace Bounds
    learning_bounds: LearningBounds = Field(default_factory=LearningBounds)

    @model_validator(mode="after")
    def _validate_consistency(self) -> CompanyPolicy:
        validate_sandbox_image_ref(self.default_sandbox_image)
        if (
            self.monthly_budget_micros is not None
            and self.monthly_budget_micros < self.daily_budget_micros
        ):
            raise ValueError("monthly_budget_micros cannot be smaller than daily_budget_micros.")
        if (
            self.monthly_financial_limit_micros is not None
            and self.monthly_financial_limit_micros < self.daily_financial_limit_micros
        ):
            raise ValueError(
                "monthly_financial_limit_micros cannot be smaller than "
                "daily_financial_limit_micros."
            )
        return self


class AgentPolicy(BaseModel):
    """Optional least-privilege narrowing stored in `agents.policy_json`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed_connectors: tuple[str, ...] | None = None
    allowed_hosts: tuple[str, ...] | None = None
    action_risk_overrides: dict[str, PolicyDecisionKind] = Field(default_factory=dict)
    financial_auto_limit_micros: int | None = Field(default=None, ge=0)
    daily_financial_limit_micros: int | None = Field(default=None, ge=0)
    daily_operating_budget_micros: int | None = Field(default=None, ge=0)
    max_concurrent_sessions: int | None = Field(default=None, ge=1, le=64)
    connector_rate_limits: dict[str, ConnectorRateLimit] = Field(default_factory=dict)
    writable_path_globs: tuple[str, ...] | None = None


class ArtifactRef(BaseModel):
    """Structured deliverable pointer declared on `task_complete`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str | None = None
    blob_id: str | None = None
    title: str = Field(min_length=1, max_length=256)
    kind: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def _validate_target_and_labels(self) -> ArtifactRef:
        if not self.title.strip() or not self.kind.strip():
            raise ValueError("ArtifactRef 'title' and 'kind' must be non-blank.")
        if (self.path is None) == (self.blob_id is None):
            raise ValueError("ArtifactRef requires exactly one of 'path' or 'blob_id'.")
        if self.path is not None:
            cleaned = self.path.strip()
            if not cleaned or cleaned != self.path or "\\" in cleaned:
                raise ValueError("ArtifactRef 'path' must be a non-blank clean relative path.")
            posix = pathlib.PurePosixPath(cleaned)
            if posix.is_absolute() or any(part in {"", ".", ".."} for part in posix.parts):
                raise ValueError("ArtifactRef 'path' must stay relative without traversal.")
        if self.blob_id is not None and not self.blob_id.strip():
            raise ValueError("ArtifactRef 'blob_id' must be non-blank.")
        return self


class MergeReceipt(BaseModel):
    """Honest verification receipt stored in `tasks.merge_receipt_json`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    checks_executed: int = Field(ge=0)
    checks_passed: int = Field(ge=0)
    commit_sha: str | None = None
    diff_digest_sha256: str | None = None
    artifact_refs: tuple[ArtifactRef, ...] = ()
    attestation_ref: str | None = None
    coverage_complete: bool

    @model_validator(mode="after")
    def _validate_check_counts(self) -> MergeReceipt:
        if self.checks_passed > self.checks_executed:
            raise ValueError("checks_passed cannot exceed checks_executed.")
        return self


@dataclass(frozen=True, slots=True)
class CursorPage[T]:
    """Bounded cursor-paginated collection response."""

    items: tuple[T, ...]
    next_cursor: str | None
    has_more: bool


@dataclass(frozen=True, slots=True)
class CoverageResult[T]:
    """Bounded query or scan result carrying explicit honest completeness flag."""

    items: tuple[T, ...]
    has_more: bool
    coverage_complete: bool
