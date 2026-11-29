"""4-Plane Hybrid Execution: Code Plane, Decision Model Plane, LLM Meta Plane, and Unified Control Gate."""

from __future__ import annotations

from .types import (
    DEFENSIVE_ACTION_KINDS,
    MAX_MODEL_ARTIFACT_BYTES,
    HybridExecutionRefused,
    HybridControlGateDenied,
    HybridAntiLookaheadViolation,
    HybridOfflineEvalRequired,
    FeaturePoint,
    FeatureSnapshot,
    ConnectorEffectIntent,
    ParameterBound,
    PolicyPatchProposal,
    OfflineEvalVerdict,
    PlaneExecutionProposal,
    CodeRuleDecision,
    ModelScore,
    PlaneExecutionOutcome,
    EffectAdmissionDecision,
    EffectAdmissionAuthorizer,
)

from .code_plane import (
    CodePlaneExecutor,
    CodePlaneRuntimeAdapter,
)

from .model_plane import (
    DecisionModelPlaneExecutor,
    DecisionModelRuntimeAdapter,
)

from .llm_plane import (
    LlmMetaPlaneExecutor,
)

from .gate import (
    DeterministicControlPlaneGate,
)


__all__ = [
    "CodePlaneExecutor",
    "CodePlaneRuntimeAdapter",
    "CodeRuleDecision",
    "ConnectorEffectIntent",
    "DEFENSIVE_ACTION_KINDS",
    "DecisionModelPlaneExecutor",
    "DecisionModelRuntimeAdapter",
    "DeterministicControlPlaneGate",
    "EffectAdmissionAuthorizer",
    "EffectAdmissionDecision",
    "FeaturePoint",
    "FeatureSnapshot",
    "HybridAntiLookaheadViolation",
    "HybridControlGateDenied",
    "HybridExecutionRefused",
    "HybridOfflineEvalRequired",
    "LlmMetaPlaneExecutor",
    "MAX_MODEL_ARTIFACT_BYTES",
    "ModelScore",
    "OfflineEvalVerdict",
    "ParameterBound",
    "PlaneExecutionOutcome",
    "PlaneExecutionProposal",
    "PolicyPatchProposal",
]
