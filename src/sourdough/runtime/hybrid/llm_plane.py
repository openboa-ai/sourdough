"""Offline-eval-gated asynchronous LLM Meta Plane executor."""

from __future__ import annotations

import hmac
import math
from collections.abc import Mapping

from .types import (
    HybridAntiLookaheadViolation,
    HybridExecutionRefused,
    HybridOfflineEvalRequired,
    OfflineEvalVerdict,
    ParameterBound,
    PlaneExecutionProposal,
    PolicyPatchProposal,
    _require_finite_number,
    _require_safe_id,
)


class LlmMetaPlaneExecutor:
    """Plane 3 asynchronous meta-reasoning gate admitting bounded, offline-evaluated policy patches."""

    def __init__(
        self,
        *,
        parameter_bounds: Mapping[str, ParameterBound],
        min_eval_samples: int = 30,
        min_holdout_margin: float = 0.0,
        max_drawdown_bps: int = 2_000,
    ) -> None:
        if not isinstance(parameter_bounds, Mapping) or not parameter_bounds:
            raise HybridExecutionRefused(
                "LlmMetaPlaneExecutor requires nonempty parameter_bounds"
            )
        clean_bounds: dict[str, ParameterBound] = {}
        for name, bound in parameter_bounds.items():
            _require_safe_id(str(name), "parameter_bounds key")
            if not isinstance(bound, ParameterBound):
                raise HybridExecutionRefused(
                    f"parameter_bounds[{name}] must be a ParameterBound"
                )
            clean_bounds[str(name)] = bound
        if type(min_eval_samples) is not int or min_eval_samples <= 0:
            raise HybridExecutionRefused("min_eval_samples must be a positive integer")
        margin = _require_finite_number(min_holdout_margin, "min_holdout_margin")
        if type(max_drawdown_bps) is not int or max_drawdown_bps < 0:
            raise HybridExecutionRefused(
                "max_drawdown_bps must be a nonnegative integer"
            )
        self._parameter_bounds = clean_bounds
        self._min_eval_samples = min_eval_samples
        self._min_holdout_margin = margin
        self._max_drawdown_bps = max_drawdown_bps

    def admit_policy_patch(
        self,
        proposal: PolicyPatchProposal,
        *,
        current_parameters: Mapping[str, float],
        verdict: OfflineEvalVerdict | None,
        decision_at_ns: int,
    ) -> PlaneExecutionProposal:
        """Validate parameter bounds and OfflineEvalVerdict before emitting a control-plane proposal."""
        if not isinstance(proposal, PolicyPatchProposal):
            raise HybridExecutionRefused("proposal must be a PolicyPatchProposal")
        if type(decision_at_ns) is not int or decision_at_ns <= 0:
            raise HybridExecutionRefused("decision_at_ns must be a positive integer")
        if verdict is None or not isinstance(verdict, OfflineEvalVerdict):
            raise HybridOfflineEvalRequired(
                "LLM meta-reasoning policy patch requires an OfflineEvalVerdict"
            )
        if not verdict.passed:
            raise HybridOfflineEvalRequired(
                f"Offline evaluation verdict '{verdict.verdict_id}' did not pass"
            )
        if verdict.policy_id != proposal.policy_id:
            raise HybridOfflineEvalRequired(
                "OfflineEvalVerdict policy_id does not match PolicyPatchProposal"
            )
        if verdict.target_revision != proposal.target_revision:
            raise HybridOfflineEvalRequired(
                "OfflineEvalVerdict target_revision does not match PolicyPatchProposal"
            )
        expected_digest = proposal.canonical_digest()
        if not hmac.compare_digest(verdict.proposal_digest, expected_digest):
            raise HybridOfflineEvalRequired(
                "OfflineEvalVerdict proposal_digest does not match canonical PolicyPatchProposal"
            )
        if verdict.evaluated_at_ns > decision_at_ns:
            raise HybridAntiLookaheadViolation(
                f"OfflineEvalVerdict evaluated_at_ns ({verdict.evaluated_at_ns}) "
                f"exceeds decision_at_ns ({decision_at_ns})"
            )
        if verdict.sample_count < self._min_eval_samples:
            raise HybridOfflineEvalRequired(
                f"OfflineEvalVerdict sample_count ({verdict.sample_count}) "
                f"below minimum ({self._min_eval_samples})"
            )
        if verdict.holdout_margin < self._min_holdout_margin:
            raise HybridOfflineEvalRequired(
                f"OfflineEvalVerdict holdout_margin ({verdict.holdout_margin}) "
                f"below minimum ({self._min_holdout_margin})"
            )
        if verdict.max_drawdown_bps > self._max_drawdown_bps:
            raise HybridOfflineEvalRequired(
                f"OfflineEvalVerdict max_drawdown_bps ({verdict.max_drawdown_bps}) "
                f"exceeds maximum ({self._max_drawdown_bps})"
            )

        updated_parameters: dict[str, float] = {}
        for key, delta in proposal.parameter_deltas.items():
            if key not in self._parameter_bounds:
                raise HybridExecutionRefused(
                    f"Parameter '{key}' is outside allowed LLM meta-plane bounds"
                )
            if key not in current_parameters:
                raise HybridExecutionRefused(
                    f"Base parameter '{key}' missing from current_parameters"
                )
            bound = self._parameter_bounds[key]
            base_val = _require_finite_number(
                current_parameters[key], f"current_parameters[{key}]"
            )
            if not math.isclose(
                base_val,
                float(proposal.base_parameters[key]),
                rel_tol=1e-9,
                abs_tol=1e-9,
            ):
                raise HybridExecutionRefused(
                    f"Live base parameter '{key}' ({base_val}) drifted from evaluated "
                    f"base_parameters ({proposal.base_parameters[key]})"
                )
            if abs(delta) > bound.max_abs_delta:
                raise HybridExecutionRefused(
                    f"Parameter '{key}' delta ({delta}) exceeds max_abs_delta ({bound.max_abs_delta})"
                )
            new_val = base_val + delta
            if not (bound.min_value <= new_val <= bound.max_value):
                raise HybridExecutionRefused(
                    f"Parameter '{key}' updated value ({new_val}) falls outside "
                    f"[{bound.min_value}, {bound.max_value}]"
                )
            updated_parameters[key] = new_val

        return PlaneExecutionProposal(
            proposal_id=proposal.proposal_id,
            plane="llm",
            engine_id=proposal.policy_id,
            engine_revision=proposal.target_revision,
            action_kind="approve",
            rationale=proposal.rationale,
            decision_at_ns=decision_at_ns,
            evidence=proposal.evidence,
            proposed_notional_minor_units=0,
            target_scope_ref=proposal.target_scope_ref,
            active_snapshot_id=proposal.active_snapshot_id,
            parameters={
                "policy_id": proposal.policy_id,
                "base_revision": proposal.base_revision,
                "target_revision": proposal.target_revision,
                "base_parameters": dict(proposal.base_parameters),
                "parameter_deltas": dict(proposal.parameter_deltas),
                "updated_parameters": updated_parameters,
                "produced_by_run_id": proposal.produced_by_run_id,
                "verdict_id": verdict.verdict_id,
                "suite_revision": verdict.suite_revision,
                "evaluator_id": verdict.evaluator_id,
            },
            connector_effect=None,
            token_usage=proposal.token_usage,
            fallback_used=False,
            fallback_reason=None,
            eval_verdict=verdict,
            eval_verdict_digest=verdict.canonical_digest(),
            policy_patch_digest=expected_digest,
        )
