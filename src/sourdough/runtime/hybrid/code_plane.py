"""Deterministic $0 Code Plane executor and runtime adapter."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
from time import time_ns
from typing import Any

from ...agent_runtime.protocol import (
    PROVIDER_CODE_PLANE,
    AdapterEvent,
    AdapterManifest,
    AgentProfileBinding,
    AgentRuntimeRefused,
    OuterToolBroker,
    ShiftRequest,
    ShiftResult,
    TokenUsage,
)
from ...work import DecisionEvidence
from .types import (
    CodeRuleDecision,
    FeatureSnapshot,
    HybridExecutionRefused,
    PlaneExecutionProposal,
    _canonical_json,
    _clone_json_mapping,
    _require_finite_number,
    _require_safe_id,
)


class CodePlaneExecutor:
    """Plane 1 deterministic rule executor running at $0 LLM cost with reproducible digests."""

    def __init__(
        self,
        *,
        rule_id: str,
        code_revision: str,
        rule_fn: Callable[[FeatureSnapshot, Mapping[str, Any]], CodeRuleDecision],
        default_parameters: Mapping[str, Any] | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._rule_id = _require_safe_id(rule_id, "rule_id")
        self._code_revision = _require_safe_id(code_revision, "code_revision")
        if not callable(rule_fn):
            raise HybridExecutionRefused("rule_fn must be callable")
        self._rule_fn = rule_fn
        self._default_parameters = _clone_json_mapping(
            default_parameters or {}, label="default_parameters"
        )
        self._timeout_seconds = _require_finite_number(
            timeout_seconds, "timeout_seconds"
        )
        if self._timeout_seconds <= 0:
            raise HybridExecutionRefused("timeout_seconds must be positive")

    @property
    def rule_id(self) -> str:
        return self._rule_id

    @property
    def code_revision(self) -> str:
        return self._code_revision

    def evaluate(
        self,
        snapshot: FeatureSnapshot,
        *,
        proposal_id: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        extra_evidence: Sequence[DecisionEvidence] = (),
        fallback_used: bool = False,
        fallback_reason: str | None = None,
    ) -> PlaneExecutionProposal:
        snapshot.validate_anti_lookahead()
        merged_params = dict(self._default_parameters)
        if parameters is not None:
            merged_params.update(_clone_json_mapping(parameters, label="parameters"))
        done = threading.Event()
        holder: dict[str, Any] = {}

        def _worker() -> None:
            try:
                holder["result"] = self._rule_fn(snapshot, merged_params)
            except BaseException as error:
                holder["error"] = error
            finally:
                done.set()

        thread = threading.Thread(
            target=_worker,
            name=f"sourdough-code-{self._rule_id}",
            daemon=True,
        )
        thread.start()
        if not done.wait(timeout=self._timeout_seconds):
            raise HybridExecutionRefused(
                f"CodePlaneExecutor '{self._rule_id}' exceeded timeout ({self._timeout_seconds}s)"
            )
        if "error" in holder:
            err = holder["error"]
            if isinstance(err, HybridExecutionRefused):
                raise err
            raise HybridExecutionRefused(
                f"CodePlaneExecutor '{self._rule_id}' failed ({type(err).__name__}): {err}"
            ) from err
        decision = holder.get("result")
        if not isinstance(decision, CodeRuleDecision):
            raise HybridExecutionRefused(
                "CodePlaneExecutor rule_fn must return a CodeRuleDecision"
            )
        clean_out_params = _clone_json_mapping(
            decision.parameters, label="decision.parameters"
        )
        repro_digest = sha256(
            _canonical_json(
                {
                    "rule_id": self._rule_id,
                    "code_revision": self._code_revision,
                    "snapshot_digest": snapshot.content_digest(),
                    "input_parameters": merged_params,
                    "action_kind": decision.action_kind,
                    "output_parameters": clean_out_params,
                    "proposed_notional_minor_units": decision.proposed_notional_minor_units,
                }
            ).encode("utf-8")
        ).hexdigest()
        pid = proposal_id or f"code-{repro_digest[:16]}"
        return PlaneExecutionProposal(
            proposal_id=pid,
            plane="code",
            engine_id=self._rule_id,
            engine_revision=self._code_revision,
            action_kind=decision.action_kind,
            rationale=decision.rationale,
            decision_at_ns=snapshot.decision_at_ns,
            evidence=tuple(snapshot.source_evidence) + tuple(extra_evidence),
            proposed_notional_minor_units=decision.proposed_notional_minor_units,
            target_scope_ref=decision.target_scope_ref,
            active_snapshot_id=snapshot.snapshot_id,
            parameters=clean_out_params,
            connector_effect=decision.connector_effect,
            token_usage=TokenUsage(0, 0),
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            reproducibility_digest=repro_digest,
        )


class CodePlaneRuntimeAdapter:
    """AgentRuntimeAdapter hosting a deterministic CodePlaneExecutor at $0 LLM cost."""

    def __init__(
        self,
        *,
        provider: str = PROVIDER_CODE_PLANE,
        handler: Callable[[AgentProfileBinding, ShiftRequest, OuterToolBroker], str],
        adapter_revision: str = "code-plane-adapter-v1",
        default_timeout_seconds: float = 5.0,
    ) -> None:
        if not callable(handler):
            raise AgentRuntimeRefused(
                "CodePlaneRuntimeAdapter handler must be callable"
            )
        self._handler = handler
        self._manifest = AdapterManifest(
            provider=provider,
            adapter_revision=adapter_revision,
            transport="in_process",
            supports_tool_mediation=True,
            supports_usage_accounting=True,
            supports_sandbox_desk=False,
            execution_plane="code",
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
                f"CodePlaneRuntimeAdapter cannot run provider '{profile.provider}'"
            )
        output_text = self._handler(profile, request, broker)
        if not isinstance(output_text, str):
            raise AgentRuntimeRefused("CodePlaneRuntimeAdapter handler must return str")
        events = list(broker.events)
        events.append(
            AdapterEvent(
                kind="terminal",
                recorded_at_ns=time_ns(),
                payload={"plane": "code", "output_chars": len(output_text)},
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
