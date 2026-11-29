"""Version-pinned quantitative/ML Decision Model Plane executor and runtime adapter."""

from __future__ import annotations

import hmac
import threading
from collections.abc import Callable, Sequence
from hashlib import sha256
from pathlib import Path
from time import time_ns
from typing import Any

from ...agent_runtime.protocol import (
    PROVIDER_DECISION_MODEL,
    AdapterEvent,
    AdapterManifest,
    AgentProfileBinding,
    AgentRuntimeRefused,
    OuterToolBroker,
    ShiftRequest,
    ShiftResult,
    TokenUsage,
)
from ...work import WORK_DECISION_ACTION_KINDS, DecisionEvidence
from .code_plane import CodePlaneExecutor
from .types import (
    MAX_MODEL_ARTIFACT_BYTES,
    FeatureSnapshot,
    HybridAntiLookaheadViolation,
    HybridExecutionRefused,
    ModelScore,
    PlaneExecutionProposal,
    _canonical_json,
    _clone_json_mapping,
    _require_finite_number,
    _require_hex64,
    _require_safe_id,
)


class DecisionModelPlaneExecutor:
    """Plane 2 version- and SHA-256-pinned model scorer with explicit deterministic fallback."""

    def __init__(
        self,
        *,
        model_id: str,
        model_revision: str,
        expected_artifact_sha256: str,
        feature_schema_version: str,
        scorer_fn: Callable[[FeatureSnapshot, bytes], ModelScore],
        artifact_bytes: bytes | None = None,
        artifact_path: Path | None = None,
        min_confidence: float = 0.6,
        timeout_seconds: float = 2.0,
        fallback_executor: CodePlaneExecutor | None = None,
    ) -> None:
        self._model_id = _require_safe_id(model_id, "model_id")
        self._model_revision = _require_safe_id(model_revision, "model_revision")
        self._expected_artifact_sha256 = _require_hex64(
            expected_artifact_sha256, "expected_artifact_sha256"
        )
        self._feature_schema_version = _require_safe_id(
            feature_schema_version, "feature_schema_version"
        )
        if not callable(scorer_fn):
            raise HybridExecutionRefused("scorer_fn must be callable")
        if (artifact_bytes is None) == (artifact_path is None):
            raise HybridExecutionRefused(
                "DecisionModelPlaneExecutor requires exactly one of artifact_bytes or artifact_path"
            )
        if artifact_bytes is not None and not isinstance(artifact_bytes, bytes):
            raise HybridExecutionRefused("artifact_bytes must be bytes")
        min_conf = _require_finite_number(min_confidence, "min_confidence")
        if not (0.0 < min_conf <= 1.0):
            raise HybridExecutionRefused("min_confidence must be in (0.0, 1.0]")
        t_sec = _require_finite_number(timeout_seconds, "timeout_seconds")
        if t_sec <= 0:
            raise HybridExecutionRefused("timeout_seconds must be positive")
        self._scorer_fn = scorer_fn
        self._artifact_bytes = artifact_bytes
        self._artifact_path = artifact_path
        self._min_confidence = min_conf
        self._timeout_seconds = t_sec
        self._fallback_executor = fallback_executor

    def _load_verified_artifact(self) -> tuple[bytes | None, str | None]:
        if self._artifact_bytes is not None:
            raw = self._artifact_bytes
        else:
            assert self._artifact_path is not None
            try:
                if not self._artifact_path.is_file():
                    return None, "artifact_unavailable"
                size = self._artifact_path.stat().st_size
                if size > MAX_MODEL_ARTIFACT_BYTES:
                    return None, "artifact_oversized"
                raw = self._artifact_path.read_bytes()
            except OSError:
                return None, "artifact_unavailable"
        actual_sha = sha256(raw).hexdigest()
        if not hmac.compare_digest(actual_sha, self._expected_artifact_sha256):
            return None, "artifact_digest_mismatch"
        return raw, None

    def _run_fallback(
        self,
        snapshot: FeatureSnapshot,
        *,
        proposal_id: str | None,
        reason: str,
        extra_evidence: Sequence[DecisionEvidence],
    ) -> PlaneExecutionProposal:
        if self._fallback_executor is not None:
            try:
                return self._fallback_executor.evaluate(
                    snapshot,
                    proposal_id=proposal_id,
                    extra_evidence=extra_evidence,
                    fallback_used=True,
                    fallback_reason=reason,
                )
            except HybridAntiLookaheadViolation:
                raise
            except HybridExecutionRefused:
                reason = f"{reason}:fallback_failed"
        pid = proposal_id or f"dmfb-{snapshot.content_digest()[:16]}"
        return PlaneExecutionProposal(
            proposal_id=pid,
            plane="decision_model",
            engine_id=self._model_id,
            engine_revision=self._model_revision,
            action_kind="hold",
            rationale=f"Deterministic fallback to hold ({reason})",
            decision_at_ns=snapshot.decision_at_ns,
            evidence=tuple(snapshot.source_evidence) + tuple(extra_evidence),
            proposed_notional_minor_units=0,
            target_scope_ref="company",
            active_snapshot_id=snapshot.snapshot_id,
            parameters={"fallback_reason": reason},
            connector_effect=None,
            token_usage=TokenUsage(0, 0),
            fallback_used=True,
            fallback_reason=reason,
        )

    def _invoke_with_timeout(
        self, snapshot: FeatureSnapshot, artifact: bytes
    ) -> tuple[ModelScore | None, str | None]:
        done = threading.Event()
        holder: dict[str, Any] = {}

        def _worker() -> None:
            try:
                holder["result"] = self._scorer_fn(snapshot, artifact)
            except Exception as error:
                holder["error"] = error
            finally:
                done.set()

        thread = threading.Thread(
            target=_worker,
            name=f"sourdough-dm-{self._model_id}",
            daemon=True,
        )
        thread.start()
        if not done.wait(timeout=self._timeout_seconds):
            return None, "model_timeout"
        if "error" in holder:
            err = holder["error"]
            if isinstance(err, HybridAntiLookaheadViolation):
                raise err
            return None, f"model_error:{type(err).__name__}"
        return holder.get("result"), None

    def evaluate(
        self,
        snapshot: FeatureSnapshot,
        *,
        proposal_id: str | None = None,
        extra_evidence: Sequence[DecisionEvidence] = (),
    ) -> PlaneExecutionProposal:
        # Anti-lookahead violations are hard data-integrity errors (never silent fallback).
        snapshot.validate_anti_lookahead()

        if snapshot.schema_version != self._feature_schema_version:
            return self._run_fallback(
                snapshot,
                proposal_id=proposal_id,
                reason="feature_schema_mismatch",
                extra_evidence=extra_evidence,
            )

        artifact, art_err = self._load_verified_artifact()
        if art_err is not None or artifact is None:
            return self._run_fallback(
                snapshot,
                proposal_id=proposal_id,
                reason=art_err or "artifact_unavailable",
                extra_evidence=extra_evidence,
            )

        result, run_err = self._invoke_with_timeout(snapshot, artifact)
        if run_err is not None or not isinstance(result, ModelScore):
            return self._run_fallback(
                snapshot,
                proposal_id=proposal_id,
                reason=run_err or "invalid_model_output",
                extra_evidence=extra_evidence,
            )

        # Validate finite score, confidence in [0, 1], valid regime & action_kind.
        try:
            score_val = _require_finite_number(result.score, "model.score")
            conf_val = _require_finite_number(result.confidence, "model.confidence")
            if not (0.0 <= conf_val <= 1.0):
                raise HybridExecutionRefused("confidence out of [0, 1]")
            if (
                not isinstance(result.regime_label, str)
                or not result.regime_label.strip()
            ):
                raise HybridExecutionRefused("regime_label must be nonempty")
            if result.action_kind not in WORK_DECISION_ACTION_KINDS:
                raise HybridExecutionRefused("unsupported action_kind")
            if not isinstance(result.rationale, str) or not result.rationale.strip():
                raise HybridExecutionRefused("rationale must be nonempty")
            out_params = _clone_json_mapping(
                result.parameters, label="model.parameters"
            )
        except HybridExecutionRefused:
            return self._run_fallback(
                snapshot,
                proposal_id=proposal_id,
                reason="invalid_model_output",
                extra_evidence=extra_evidence,
            )

        if conf_val < self._min_confidence:
            return self._run_fallback(
                snapshot,
                proposal_id=proposal_id,
                reason="confidence_below_threshold",
                extra_evidence=extra_evidence,
            )

        enriched_params = {
            **out_params,
            "model_score": score_val,
            "model_confidence": conf_val,
            "regime_label": result.regime_label.strip(),
            "artifact_sha256": self._expected_artifact_sha256,
        }
        repro_digest = sha256(
            _canonical_json(
                {
                    "model_id": self._model_id,
                    "model_revision": self._model_revision,
                    "artifact_sha256": self._expected_artifact_sha256,
                    "snapshot_digest": snapshot.content_digest(),
                    "action_kind": result.action_kind,
                    "parameters": enriched_params,
                }
            ).encode("utf-8")
        ).hexdigest()
        pid = proposal_id or f"dm-{repro_digest[:16]}"
        return PlaneExecutionProposal(
            proposal_id=pid,
            plane="decision_model",
            engine_id=self._model_id,
            engine_revision=self._model_revision,
            action_kind=result.action_kind,
            rationale=result.rationale,
            decision_at_ns=snapshot.decision_at_ns,
            evidence=tuple(snapshot.source_evidence) + tuple(extra_evidence),
            proposed_notional_minor_units=result.proposed_notional_minor_units,
            target_scope_ref=result.target_scope_ref,
            active_snapshot_id=snapshot.snapshot_id,
            parameters=enriched_params,
            connector_effect=result.connector_effect,
            token_usage=TokenUsage(0, 0),
            fallback_used=False,
            fallback_reason=None,
            reproducibility_digest=repro_digest,
        )


class DecisionModelRuntimeAdapter:
    """AgentRuntimeAdapter hosting a version-pinned Decision Model scorer at $0 LLM cost."""

    def __init__(
        self,
        *,
        provider: str = PROVIDER_DECISION_MODEL,
        handler: Callable[[AgentProfileBinding, ShiftRequest, OuterToolBroker], str],
        adapter_revision: str = "decision-model-adapter-v1",
        default_timeout_seconds: float = 10.0,
    ) -> None:
        if not callable(handler):
            raise AgentRuntimeRefused(
                "DecisionModelRuntimeAdapter handler must be callable"
            )
        self._handler = handler
        self._manifest = AdapterManifest(
            provider=provider,
            adapter_revision=adapter_revision,
            transport="in_process",
            supports_tool_mediation=True,
            supports_usage_accounting=True,
            supports_sandbox_desk=False,
            execution_plane="decision_model",
            default_timeout_seconds=default_timeout_seconds,
        )

    @property
    def manifest(self) -> AdapterManifest:
        return self._manifest

    def run_shift(
        self,
        profile: AgentProfileBinding,
        request: ShiftRequest,
        broker: OuterToolBroker,
    ) -> ShiftResult:
        if profile.provider != self._manifest.provider:
            raise AgentRuntimeRefused(
                f"DecisionModelRuntimeAdapter cannot run provider '{profile.provider}'"
            )
        output_text = self._handler(profile, request, broker)
        if not isinstance(output_text, str):
            raise AgentRuntimeRefused(
                "DecisionModelRuntimeAdapter handler must return str"
            )
        events = list(broker.events)
        events.append(
            AdapterEvent(
                kind="terminal",
                recorded_at_ns=time_ns(),
                payload={"plane": "decision_model", "output_chars": len(output_text)},
            )
        )
        return ShiftResult(
            provider=self._manifest.provider,
            model=profile.model,
            run_id=request.run_id,
            turn_id=request.turn_id,
            output_text=output_text,
            usage=TokenUsage(0, 0),
            tool_calls_executed=broker.call_count,
            events=tuple(events),
        )
