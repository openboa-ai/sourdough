"""4-Plane Hybrid Execution types, constants, exceptions, and causal/numeric validators."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

from ...agent_runtime.protocol import (
    VALID_EXECUTION_PLANES,
    ExecutionPlane,
    TokenUsage,
)
from ...connectors.protocol import ConnectorBinding, ConnectorResponse
from ...errors import DomainRefused
from ...work import WORK_DECISION_ACTION_KINDS, DecisionEvidence, WorkDecision


DEFENSIVE_ACTION_KINDS: frozenset[str] = frozenset({"hold", "noop", "defer", "reject"})

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")

MAX_MODEL_ARTIFACT_BYTES = 64 * 1024 * 1024


class HybridExecutionRefused(DomainRefused):
    """Base error for refused hybrid execution configuration or inputs."""


class HybridControlGateDenied(HybridExecutionRefused):
    """DeterministicControlPlaneGate refused to commit a plane proposal."""


class HybridAntiLookaheadViolation(HybridExecutionRefused):
    """Feature or evaluation input violated causal availability (available_at_ns > decision_at_ns)."""


class HybridOfflineEvalRequired(HybridExecutionRefused):
    """LLM meta-reasoning policy patch lacked a passing, digest-bound offline evaluation verdict."""


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _clone_json_mapping(mapping: Mapping[str, Any], *, label: str) -> dict[str, Any]:
    if not isinstance(mapping, Mapping):
        raise HybridExecutionRefused(f"{label} must be a mapping")
    try:
        serialized = json.dumps(dict(mapping), allow_nan=False)
    except (TypeError, ValueError) as error:
        raise HybridExecutionRefused(
            f"{label} must contain strictly finite JSON-serializable values"
        ) from error
    loaded = json.loads(serialized)
    if not isinstance(loaded, dict):
        raise HybridExecutionRefused(f"{label} must serialize to a JSON object")
    return loaded


def _require_safe_id(value: str, label: str) -> str:
    if not isinstance(value, str) or _SAFE_ID_RE.fullmatch(value) is None:
        raise HybridExecutionRefused(f"Invalid {label}: {value!r}")
    return value


def _require_hex64(value: str, label: str) -> str:
    if not isinstance(value, str) or _HEX64_RE.fullmatch(value) is None:
        raise HybridExecutionRefused(f"{label} must be a lowercase 64-hex SHA-256")
    return value


def _require_finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HybridExecutionRefused(f"{label} must be a finite number")
    fval = float(value)
    if not math.isfinite(fval):
        raise HybridExecutionRefused(f"{label} must be finite (no NaN/Inf)")
    return fval


@dataclass(frozen=True)
class FeaturePoint:
    """Single point-in-time feature observation with explicit causal availability."""

    name: str
    value: float | int | str | bool
    observed_at_ns: int
    available_at_ns: int

    def __post_init__(self) -> None:
        _require_safe_id(self.name, "feature.name")
        if type(self.observed_at_ns) is not int or self.observed_at_ns < 0:
            raise HybridExecutionRefused(
                "feature.observed_at_ns must be a nonnegative integer"
            )
        if type(self.available_at_ns) is not int or self.available_at_ns < 0:
            raise HybridExecutionRefused(
                "feature.available_at_ns must be a nonnegative integer"
            )
        if self.available_at_ns < self.observed_at_ns:
            raise HybridAntiLookaheadViolation(
                f"Feature '{self.name}' available_at_ns ({self.available_at_ns}) "
                f"precedes observed_at_ns ({self.observed_at_ns})"
            )
        if isinstance(self.value, float) and not math.isfinite(self.value):
            raise HybridExecutionRefused(
                f"Feature '{self.name}' contains non-finite float value"
            )
        if not isinstance(self.value, (int, float, str, bool)):
            raise HybridExecutionRefused(
                f"Feature '{self.name}' has unsupported value type"
            )


@dataclass(frozen=True)
class FeatureSnapshot:
    """Point-in-time structured feature input enforcing strict anti-lookahead."""

    snapshot_id: str
    schema_version: str
    decision_at_ns: int
    features: tuple[FeaturePoint, ...]
    source_evidence: tuple[DecisionEvidence, ...] = ()

    def __post_init__(self) -> None:
        _require_safe_id(self.snapshot_id, "snapshot_id")
        _require_safe_id(self.schema_version, "schema_version")
        if type(self.decision_at_ns) is not int or self.decision_at_ns <= 0:
            raise HybridExecutionRefused("decision_at_ns must be a positive integer")
        if not isinstance(self.features, tuple):
            raise HybridExecutionRefused("features must be a tuple of FeaturePoint")
        seen: set[str] = set()
        for point in self.features:
            if not isinstance(point, FeaturePoint):
                raise HybridExecutionRefused("features entries must be FeaturePoint")
            if point.name in seen:
                raise HybridExecutionRefused(
                    f"Duplicate feature name in snapshot: '{point.name}'"
                )
            seen.add(point.name)
        self.validate_anti_lookahead()

    def validate_anti_lookahead(self, *, at_ns: int | None = None) -> None:
        cutoff = self.decision_at_ns if at_ns is None else at_ns
        if type(cutoff) is not int or cutoff <= 0:
            raise HybridExecutionRefused("anti-lookahead cutoff must be positive int")
        for point in self.features:
            if point.available_at_ns > cutoff:
                raise HybridAntiLookaheadViolation(
                    f"Feature '{point.name}' available_at_ns ({point.available_at_ns}) "
                    f"exceeds decision_at_ns ({cutoff})"
                )
        for ev in self.source_evidence:
            if ev.available_at_ns > cutoff:
                raise HybridAntiLookaheadViolation(
                    f"Evidence '{ev.resource_id}' available_at_ns ({ev.available_at_ns}) "
                    f"exceeds decision_at_ns ({cutoff})"
                )

    def feature_map(self) -> dict[str, float | int | str | bool]:
        return {point.name: point.value for point in self.features}

    def content_digest(self) -> str:
        payload = {
            "snapshot_id": self.snapshot_id,
            "schema_version": self.schema_version,
            "decision_at_ns": self.decision_at_ns,
            "features": [
                {
                    "name": p.name,
                    "value": p.value,
                    "observed_at_ns": p.observed_at_ns,
                    "available_at_ns": p.available_at_ns,
                }
                for p in sorted(self.features, key=lambda item: item.name)
            ],
        }
        return sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ConnectorEffectIntent:
    """Structured external connector intent proposed by an execution plane.

    Never carries credentials or admission IDs; DeterministicControlPlaneGate is the
    sole owner permitted to issue a service-owned connector_admission.
    """

    binding_id: str
    operation: str
    request_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    expected_environment: str | None = None

    def __post_init__(self) -> None:
        _require_safe_id(self.binding_id, "connector_effect.binding_id")
        _require_safe_id(self.operation, "connector_effect.operation")
        _require_safe_id(self.request_id, "connector_effect.request_id")
        clean_payload = _clone_json_mapping(
            self.payload, label="connector_effect.payload"
        )
        if "admission_id" in clean_payload:
            raise HybridExecutionRefused(
                "connector_effect.payload must not include admission_id"
            )
        object.__setattr__(self, "payload", clean_payload)
        if self.expected_environment is not None:
            _require_safe_id(
                self.expected_environment, "connector_effect.expected_environment"
            )


@dataclass(frozen=True)
class ParameterBound:
    """Numeric safety envelope for an LLM-proposed policy parameter delta."""

    min_value: float
    max_value: float
    max_abs_delta: float

    def __post_init__(self) -> None:
        lo = _require_finite_number(self.min_value, "min_value")
        hi = _require_finite_number(self.max_value, "max_value")
        delta = _require_finite_number(self.max_abs_delta, "max_abs_delta")
        if lo > hi:
            raise HybridExecutionRefused("ParameterBound min_value > max_value")
        if delta < 0:
            raise HybridExecutionRefused("ParameterBound max_abs_delta must be >= 0")
        object.__setattr__(self, "min_value", lo)
        object.__setattr__(self, "max_value", hi)
        object.__setattr__(self, "max_abs_delta", delta)


@dataclass(frozen=True)
class PolicyPatchProposal:
    """Structured parameter patch produced asynchronously by LLM meta-reasoning."""

    proposal_id: str
    policy_id: str
    base_revision: str
    target_revision: str
    parameter_deltas: Mapping[str, float]
    rationale: str
    produced_by_run_id: str
    base_parameters: Mapping[str, float]
    evidence: tuple[DecisionEvidence, ...] = ()
    token_usage: TokenUsage = field(default_factory=lambda: TokenUsage(0, 0))
    target_scope_ref: str = "company"
    active_snapshot_id: str | None = None

    def __post_init__(self) -> None:
        _require_safe_id(self.proposal_id, "proposal_id")
        _require_safe_id(self.policy_id, "policy_id")
        _require_safe_id(self.base_revision, "base_revision")
        _require_safe_id(self.target_revision, "target_revision")
        _require_safe_id(self.produced_by_run_id, "produced_by_run_id")
        _require_safe_id(self.target_scope_ref, "target_scope_ref")
        if not isinstance(self.rationale, str) or not self.rationale.strip():
            raise HybridExecutionRefused(
                "PolicyPatchProposal rationale must be nonempty"
            )
        if not isinstance(self.parameter_deltas, Mapping) or not self.parameter_deltas:
            raise HybridExecutionRefused(
                "PolicyPatchProposal parameter_deltas must be a nonempty mapping"
            )
        if not isinstance(self.base_parameters, Mapping) or not self.base_parameters:
            raise HybridExecutionRefused(
                "PolicyPatchProposal base_parameters must be a nonempty mapping"
            )
        clean_deltas: dict[str, float] = {}
        for k, v in self.parameter_deltas.items():
            _require_safe_id(str(k), "parameter_deltas key")
            clean_deltas[str(k)] = _require_finite_number(v, f"parameter_deltas[{k}]")
        clean_base: dict[str, float] = {}
        for k, v in self.base_parameters.items():
            _require_safe_id(str(k), "base_parameters key")
            clean_base[str(k)] = _require_finite_number(v, f"base_parameters[{k}]")
        if set(clean_base.keys()) != set(clean_deltas.keys()):
            raise HybridExecutionRefused(
                "PolicyPatchProposal base_parameters keys must match parameter_deltas keys"
            )
        object.__setattr__(self, "parameter_deltas", clean_deltas)
        object.__setattr__(self, "base_parameters", clean_base)

    def resulting_parameters(self) -> dict[str, float]:
        return {
            k: float(self.base_parameters[k]) + float(delta)
            for k, delta in self.parameter_deltas.items()
        }

    def canonical_digest(self) -> str:
        resulting = self.resulting_parameters()
        return sha256(
            _canonical_json(
                {
                    "proposal_id": self.proposal_id,
                    "policy_id": self.policy_id,
                    "base_revision": self.base_revision,
                    "target_revision": self.target_revision,
                    "base_parameters": dict(self.base_parameters),
                    "parameter_deltas": dict(self.parameter_deltas),
                    "updated_parameters": resulting,
                    "rationale": self.rationale,
                }
            ).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True)
class OfflineEvalVerdict:
    """Deterministic offline evaluation receipt gating LLM meta-plane patches."""

    verdict_id: str
    policy_id: str
    target_revision: str
    proposal_digest: str
    suite_revision: str
    passed: bool
    sample_count: int
    holdout_margin: float
    max_drawdown_bps: int
    evaluated_at_ns: int
    evaluator_id: str

    def __post_init__(self) -> None:
        _require_safe_id(self.verdict_id, "verdict_id")
        _require_safe_id(self.policy_id, "policy_id")
        _require_safe_id(self.target_revision, "target_revision")
        _require_hex64(self.proposal_digest, "proposal_digest")
        _require_safe_id(self.suite_revision, "suite_revision")
        _require_safe_id(self.evaluator_id, "evaluator_id")
        if type(self.passed) is not bool:
            raise HybridExecutionRefused("OfflineEvalVerdict.passed must be bool")
        if type(self.sample_count) is not int or self.sample_count < 0:
            raise HybridExecutionRefused(
                "OfflineEvalVerdict.sample_count must be nonnegative int"
            )
        margin = _require_finite_number(self.holdout_margin, "holdout_margin")
        object.__setattr__(self, "holdout_margin", margin)
        if type(self.max_drawdown_bps) is not int or self.max_drawdown_bps < 0:
            raise HybridExecutionRefused(
                "OfflineEvalVerdict.max_drawdown_bps must be nonnegative int"
            )
        if type(self.evaluated_at_ns) is not int or self.evaluated_at_ns <= 0:
            raise HybridExecutionRefused(
                "OfflineEvalVerdict.evaluated_at_ns must be positive int"
            )

    def canonical_digest(self) -> str:
        return sha256(
            _canonical_json(
                {
                    "verdict_id": self.verdict_id,
                    "policy_id": self.policy_id,
                    "target_revision": self.target_revision,
                    "proposal_digest": self.proposal_digest,
                    "suite_revision": self.suite_revision,
                    "passed": self.passed,
                    "sample_count": self.sample_count,
                    "holdout_margin": self.holdout_margin,
                    "max_drawdown_bps": self.max_drawdown_bps,
                    "evaluated_at_ns": self.evaluated_at_ns,
                    "evaluator_id": self.evaluator_id,
                }
            ).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True)
class PlaneExecutionProposal:
    """Normalized decision proposal produced by any of the 3 execution planes."""

    proposal_id: str
    plane: ExecutionPlane
    engine_id: str
    engine_revision: str
    action_kind: str
    rationale: str
    decision_at_ns: int
    evidence: tuple[DecisionEvidence, ...] = ()
    proposed_notional_minor_units: int = 0
    target_scope_ref: str = "company"
    active_snapshot_id: str | None = None
    parameters: Mapping[str, Any] = field(default_factory=dict)
    connector_effect: ConnectorEffectIntent | None = None
    token_usage: TokenUsage = field(default_factory=lambda: TokenUsage(0, 0))
    fallback_used: bool = False
    fallback_reason: str | None = None
    reproducibility_digest: str = ""
    eval_verdict: OfflineEvalVerdict | None = None
    eval_verdict_digest: str | None = None
    policy_patch_digest: str | None = None

    def __post_init__(self) -> None:
        _require_safe_id(self.proposal_id, "proposal_id")
        if self.plane not in VALID_EXECUTION_PLANES:
            raise HybridExecutionRefused(f"Unsupported execution plane: {self.plane!r}")
        _require_safe_id(self.engine_id, "engine_id")
        _require_safe_id(self.engine_revision, "engine_revision")
        if self.action_kind not in WORK_DECISION_ACTION_KINDS:
            raise HybridExecutionRefused(
                f"Unsupported work_decision action_kind: {self.action_kind!r}"
            )
        if not isinstance(self.rationale, str) or not self.rationale.strip():
            raise HybridExecutionRefused("proposal rationale must be nonempty")
        if type(self.decision_at_ns) is not int or self.decision_at_ns <= 0:
            raise HybridExecutionRefused("decision_at_ns must be a positive integer")
        if (
            type(self.proposed_notional_minor_units) is not int
            or self.proposed_notional_minor_units < 0
        ):
            raise HybridExecutionRefused(
                "proposed_notional_minor_units must be a nonnegative integer"
            )
        _require_safe_id(self.target_scope_ref, "target_scope_ref")
        clean_params = _clone_json_mapping(self.parameters, label="proposal.parameters")
        object.__setattr__(self, "parameters", clean_params)
        if self.connector_effect is not None and not isinstance(
            self.connector_effect, ConnectorEffectIntent
        ):
            raise HybridExecutionRefused(
                "connector_effect must be a ConnectorEffectIntent or None"
            )
        if self.plane in ("code", "decision_model") and (
            self.token_usage.input_tokens != 0 or self.token_usage.output_tokens != 0
        ):
            raise HybridExecutionRefused(
                f"Non-LLM execution plane '{self.plane}' must report zero LLM tokens"
            )
        if self.eval_verdict_digest is not None:
            _require_hex64(self.eval_verdict_digest, "eval_verdict_digest")
        if self.policy_patch_digest is not None:
            _require_hex64(self.policy_patch_digest, "policy_patch_digest")
        if not self.reproducibility_digest:
            digest = sha256(
                _canonical_json(
                    {
                        "proposal_id": self.proposal_id,
                        "plane": self.plane,
                        "engine_id": self.engine_id,
                        "engine_revision": self.engine_revision,
                        "action_kind": self.action_kind,
                        "decision_at_ns": self.decision_at_ns,
                        "parameters": clean_params,
                        "fallback_used": self.fallback_used,
                        "fallback_reason": self.fallback_reason,
                    }
                ).encode("utf-8")
            ).hexdigest()
            object.__setattr__(self, "reproducibility_digest", digest)


@dataclass(frozen=True)
class CodeRuleDecision:
    """Output returned by a pure deterministic CodePlaneExecutor rule callable."""

    action_kind: str
    rationale: str
    parameters: Mapping[str, Any] = field(default_factory=dict)
    proposed_notional_minor_units: int = 0
    target_scope_ref: str = "company"
    connector_effect: ConnectorEffectIntent | None = None


@dataclass(frozen=True)
class ModelScore:
    """Structured scoring output returned by a pinned DecisionModelPlaneExecutor scorer."""

    score: float
    confidence: float
    regime_label: str
    action_kind: str
    rationale: str
    parameters: Mapping[str, Any] = field(default_factory=dict)
    proposed_notional_minor_units: int = 0
    target_scope_ref: str = "company"
    connector_effect: ConnectorEffectIntent | None = None


@dataclass(frozen=True)
class PlaneExecutionOutcome:
    """Committed outcome returned by DeterministicControlPlaneGate.commit."""

    decision: WorkDecision
    proposal: PlaneExecutionProposal
    connector_response: ConnectorResponse | None = None
    admission_id: str | None = None


@dataclass(frozen=True)
class EffectAdmissionDecision:
    """Authoritative domain authorization & exposure valuation for an effectful connector intent."""

    issued_by_service: str
    authoritative_notional_minor_units: int
    reservation_ref: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.issued_by_service, str)
            or not self.issued_by_service.strip()
        ):
            raise HybridExecutionRefused(
                "EffectAdmissionDecision issued_by_service must be nonempty"
            )
        if (
            type(self.authoritative_notional_minor_units) is not int
            or self.authoritative_notional_minor_units < 0
        ):
            raise HybridExecutionRefused(
                "EffectAdmissionDecision authoritative_notional_minor_units must be nonnegative int"
            )
        if self.reservation_ref is not None:
            _require_safe_id(self.reservation_ref, "reservation_ref")


EffectAdmissionAuthorizer = Callable[
    [
        Any,
        str,
        str,
        ConnectorBinding,
        str,
        Mapping[str, Any],
        PlaneExecutionProposal,
    ],
    EffectAdmissionDecision,
]
