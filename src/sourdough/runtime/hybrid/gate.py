"""DeterministicControlPlaneGate unifying fencing, restrictions, caps, and connector admission across all planes."""

from __future__ import annotations

import hmac
import math
import threading
from collections.abc import Mapping, Sequence
from hashlib import sha256
from time import time_ns
from typing import Any

from ...connectors.preflight import verify_fenced_actor
from ...connectors.protocol import ConnectorRefused, ConnectorResponse
from ...connectors.proxy import ConnectorProxy
from ...connectors.registry import (
    issue_connector_admission_in_tx,
    revoke_connector_admission,
)
from ...storage.db import write_uow
from ...storage.kernel import append_audit_event
from ...storage.lease import WriterLease
from ...storage.restrictions import find_blocking_restrictions
from ...work import (
    RunFenced,
    WorkDecision,
    WorkKernelRefused,
    record_work_decision,
)
from ...work.claims import ExecutionClaim
from ..shift.flow_guard import ShiftFlowGuard
from .types import (
    _SAFE_ID_RE,
    DEFENSIVE_ACTION_KINDS,
    EffectAdmissionAuthorizer,
    EffectAdmissionDecision,
    HybridControlGateDenied,
    HybridExecutionRefused,
    ParameterBound,
    PlaneExecutionOutcome,
    PlaneExecutionProposal,
    _canonical_json,
    _require_finite_number,
    _require_safe_id,
)


class DeterministicControlPlaneGate:
    """Single authoritative pre-commit gate governing proposals from all 3 execution planes.

    Enforces live WorkRunClaim fencing, active standing_grant, active restriction_cause
    blocks, domain-authorized effectful connector admissions, notional ceilings,
    LLM offline-eval verdict & resulting-parameter verification, evidence-backed
    work_decision persistence, immutable audit trails, and service-owned ConnectorProxy
    admission/dispatch without holding SQLite write locks during outbound network I/O.
    """

    def __init__(
        self,
        *,
        connector_proxy: ConnectorProxy | None = None,
        effect_authorizers: Mapping[str, EffectAdmissionAuthorizer] | None = None,
        llm_parameter_bounds: Mapping[str, ParameterBound] | None = None,
        max_notional_minor_units: int = 0,
        min_llm_eval_samples: int = 1,
        min_llm_holdout_margin: float = 0.0,
        domain_plugins: Sequence[Any] = (),
        tx_lock: threading.RLock | None = None,
    ) -> None:
        if type(max_notional_minor_units) is not int or max_notional_minor_units < 0:
            raise HybridExecutionRefused(
                "max_notional_minor_units must be a nonnegative integer"
            )
        if type(min_llm_eval_samples) is not int or min_llm_eval_samples <= 0:
            raise HybridExecutionRefused("min_llm_eval_samples must be positive int")
        min_margin = _require_finite_number(
            min_llm_holdout_margin, "min_llm_holdout_margin"
        )
        clean_authorizers: dict[str, EffectAdmissionAuthorizer] = {}
        if effect_authorizers is not None:
            for kind, fn in effect_authorizers.items():
                _require_safe_id(str(kind), "effect_authorizers key")
                if not callable(fn):
                    raise HybridExecutionRefused(
                        f"effect_authorizers[{kind}] must be callable"
                    )
                clean_authorizers[str(kind)] = fn
        clean_bounds: dict[str, ParameterBound] | None = None
        if llm_parameter_bounds is not None:
            clean_bounds = {}
            for name, bound in llm_parameter_bounds.items():
                _require_safe_id(str(name), "llm_parameter_bounds key")
                if not isinstance(bound, ParameterBound):
                    raise HybridExecutionRefused(
                        f"llm_parameter_bounds[{name}] must be a ParameterBound"
                    )
                clean_bounds[str(name)] = bound
        self._connector_proxy = connector_proxy
        self._effect_authorizers = clean_authorizers
        self._llm_parameter_bounds = clean_bounds
        self._max_notional_minor_units = max_notional_minor_units
        self._min_llm_eval_samples = min_llm_eval_samples
        self._min_llm_holdout_margin = min_margin
        self._domain_plugins = tuple(domain_plugins)
        self._tx_lock = tx_lock

    def _resolve_effect_authorizer(
        self, connector_kind: str
    ) -> EffectAdmissionAuthorizer | None:
        explicit = self._effect_authorizers.get(connector_kind)
        if explicit is not None:
            return explicit
        for plugin in self._domain_plugins:
            fn = getattr(plugin, "authorize_connector_effect", None)
            if callable(fn):
                handles = getattr(plugin, "handles_connector_kind", None)
                if callable(handles):
                    if handles(connector_kind):
                        return fn
                else:
                    return fn
        return None

    def _verify_llm_eval_gate(self, proposal: PlaneExecutionProposal) -> str | None:
        if proposal.plane != "llm":
            return None
        if proposal.connector_effect is not None:
            return "llm_meta_plane_direct_connector_effect_prohibited"
        if proposal.action_kind in DEFENSIVE_ACTION_KINDS:
            return None
        verdict = proposal.eval_verdict
        if verdict is None or not proposal.eval_verdict_digest:
            return "llm_offline_eval_verdict_missing"
        if not verdict.passed:
            return "llm_offline_eval_verdict_failed"
        if not hmac.compare_digest(
            proposal.eval_verdict_digest, verdict.canonical_digest()
        ):
            return "llm_offline_eval_digest_mismatch"
        if (
            verdict.policy_id != proposal.engine_id
            or verdict.target_revision != proposal.engine_revision
        ):
            return "llm_offline_eval_policy_target_mismatch"
        base_rev = proposal.parameters.get("base_revision")
        raw_base_params = proposal.parameters.get("base_parameters")
        raw_deltas = proposal.parameters.get("parameter_deltas")
        raw_updated_params = proposal.parameters.get("updated_parameters")
        if (
            not isinstance(base_rev, str)
            or not base_rev.strip()
            or not isinstance(raw_base_params, Mapping)
            or not raw_base_params
            or not isinstance(raw_deltas, Mapping)
            or not raw_deltas
            or not isinstance(raw_updated_params, Mapping)
            or not raw_updated_params
        ):
            return "llm_offline_eval_missing_patch_terms"
        validated_base: dict[str, float] = {}
        for k, v in raw_base_params.items():
            if not isinstance(k, str) or _SAFE_ID_RE.fullmatch(k) is None:
                return "llm_offline_eval_invalid_base_key"
            if (
                isinstance(v, bool)
                or not isinstance(v, (int, float))
                or not math.isfinite(float(v))
            ):
                return "llm_offline_eval_invalid_base_value"
            validated_base[k] = float(v)
        validated_deltas: dict[str, float] = {}
        for k, v in raw_deltas.items():
            if not isinstance(k, str) or _SAFE_ID_RE.fullmatch(k) is None:
                return "llm_offline_eval_invalid_delta_key"
            if (
                isinstance(v, bool)
                or not isinstance(v, (int, float))
                or not math.isfinite(float(v))
            ):
                return "llm_offline_eval_invalid_delta_value"
            validated_deltas[k] = float(v)
        validated_updated: dict[str, float] = {}
        for k, v in raw_updated_params.items():
            if not isinstance(k, str) or _SAFE_ID_RE.fullmatch(k) is None:
                return "llm_offline_eval_invalid_updated_key"
            if (
                isinstance(v, bool)
                or not isinstance(v, (int, float))
                or not math.isfinite(float(v))
            ):
                return "llm_offline_eval_invalid_updated_value"
            validated_updated[k] = float(v)
        if set(validated_base.keys()) != set(validated_deltas.keys()) or set(
            validated_updated.keys()
        ) != set(validated_deltas.keys()):
            return "llm_offline_eval_parameter_key_mismatch"
        for k, delta in validated_deltas.items():
            expected_val = validated_base[k] + delta
            if not math.isclose(
                validated_updated[k], expected_val, rel_tol=1e-9, abs_tol=1e-9
            ):
                return "llm_offline_eval_updated_parameter_mismatch"
            if self._llm_parameter_bounds is not None:
                if k not in self._llm_parameter_bounds:
                    return "llm_offline_eval_parameter_outside_gate_bounds"
                bound = self._llm_parameter_bounds[k]
                if abs(delta) > bound.max_abs_delta or not (
                    bound.min_value <= validated_updated[k] <= bound.max_value
                ):
                    return "llm_offline_eval_parameter_bounds_exceeded"
        recomputed_patch_digest = sha256(
            _canonical_json(
                {
                    "proposal_id": proposal.proposal_id,
                    "policy_id": proposal.engine_id,
                    "base_revision": base_rev,
                    "target_revision": proposal.engine_revision,
                    "base_parameters": validated_base,
                    "parameter_deltas": validated_deltas,
                    "updated_parameters": validated_updated,
                    "rationale": proposal.rationale,
                }
            ).encode("utf-8")
        ).hexdigest()
        if (
            proposal.policy_patch_digest is None
            or not hmac.compare_digest(
                proposal.policy_patch_digest, recomputed_patch_digest
            )
            or not hmac.compare_digest(verdict.proposal_digest, recomputed_patch_digest)
        ):
            return "llm_offline_eval_proposal_binding_mismatch"
        if verdict.evaluated_at_ns > proposal.decision_at_ns:
            return "llm_offline_eval_lookahead_violation"
        if verdict.sample_count < self._min_llm_eval_samples:
            return "llm_offline_eval_insufficient_samples"
        if verdict.holdout_margin < self._min_llm_holdout_margin:
            return "llm_offline_eval_insufficient_margin"
        return None

    def commit(
        self,
        writer: WriterLease,
        claim: ExecutionClaim,
        proposal: PlaneExecutionProposal,
        *,
        flow_guard: ShiftFlowGuard | None = None,
        timeout_seconds: float = 15.0,
        now_ns: int | None = None,
    ) -> PlaneExecutionOutcome:
        """Validate authority, restrictions, limits, persist work_decision, and dispatch connector effects."""
        if not isinstance(proposal, PlaneExecutionProposal):
            raise HybridExecutionRefused("proposal must be a PlaneExecutionProposal")
        company_id = writer.company_id
        if claim.company_id != company_id:
            raise HybridControlGateDenied("Execution claim company_id mismatch")
        ts = time_ns() if now_ns is None else now_ns
        action_id = f"hyb:{proposal.plane}:{proposal.proposal_id}"
        agent_id = claim.founder_id

        # ------------------------------------------------------------------
        # Phase 1: Atomic authority, restriction, risk, pre-flight connector,
        #          work_decision, and service-owned admission issuance
        # ------------------------------------------------------------------
        denial_reason: str | None = None
        decision: WorkDecision | None = None
        issued_admission_id: str | None = None
        effect = proposal.connector_effect

        with write_uow(writer, tx_lock=self._tx_lock) as db:
            # 1. Live WorkRunClaim fencing & active standing_grant
            verify_fenced_actor(
                db,
                claim,
                expected_company_id=company_id,
                error_cls=HybridControlGateDenied,
            )

            # 2. Plane-specific invariants (LLM offline-eval gate & notional ceiling)
            llm_err = self._verify_llm_eval_gate(proposal)
            if llm_err is not None:
                denial_reason = llm_err
            elif (
                self._max_notional_minor_units > 0
                and proposal.proposed_notional_minor_units
                > self._max_notional_minor_units
            ):
                denial_reason = (
                    f"notional_cap_exceeded:{proposal.proposed_notional_minor_units}"
                    f">{self._max_notional_minor_units}"
                )

            # 3. Active restriction_cause gate (uniform across ALL 3 planes)
            if denial_reason is None and (
                proposal.action_kind not in DEFENSIVE_ACTION_KINDS or effect is not None
            ):
                extra_scopes = (
                    (f"connector:{effect.binding_id}",) if effect is not None else ()
                )
                blocking = find_blocking_restrictions(
                    db,
                    company_id,
                    target_scope_ref=proposal.target_scope_ref,
                    extra_scopes=extra_scopes,
                    include_company_wide=True,
                )
                if blocking:
                    first = blocking[0]
                    denial_reason = (
                        f"active_restriction:{first.restriction_id}:{first.scope_ref}"
                    )

            # 4. Pre-flight connector authorization, domain effect authorizer & taint validation
            binding = None
            binding_op = None
            effect_auth_decision: EffectAdmissionDecision | None = None
            effective_notional = proposal.proposed_notional_minor_units
            if denial_reason is None and effect is not None:
                if self._connector_proxy is None:
                    denial_reason = "connector_proxy_not_configured"
                else:
                    validated_call, preflight_denial = self._connector_proxy.preflight(
                        db,
                        company_id=company_id,
                        claim=claim,
                        binding_id=effect.binding_id,
                        operation=effect.operation,
                        payload=effect.payload,
                        expected_environment=effect.expected_environment,
                        flow_guard=flow_guard,
                        validate_endpoint=False,
                    )
                    if preflight_denial is not None:
                        denial_reason = preflight_denial.code
                    else:
                        assert validated_call is not None
                        binding = validated_call.binding
                        binding_op = validated_call.binding_op
                    # Effectful connector admissions MUST be authorized & valued by an
                    # authoritative domain/connector EffectAdmissionAuthorizer (never blindly
                    # trusting self-reported notional or skipping domain risk reservations!).
                    if (
                        denial_reason is None
                        and binding is not None
                        and binding_op is not None
                        and binding_op.mode == "effectful"
                    ):
                        authorizer = self._resolve_effect_authorizer(
                            binding.connector_kind
                        )
                        if authorizer is None:
                            denial_reason = (
                                f"effect_domain_authorizer_missing:"
                                f"{binding.connector_kind}:{binding_op.name}"
                            )
                        else:
                            db.execute("SAVEPOINT hybrid_effect_auth")
                            try:
                                raw_auth = authorizer(
                                    db,
                                    company_id,
                                    agent_id,
                                    binding,
                                    binding_op.name,
                                    effect.payload,
                                    proposal,
                                )
                                if not isinstance(raw_auth, EffectAdmissionDecision):
                                    raise HybridControlGateDenied(
                                        "Effect authorizer must return EffectAdmissionDecision"
                                    )
                                effective_notional = max(
                                    proposal.proposed_notional_minor_units,
                                    raw_auth.authoritative_notional_minor_units,
                                )
                                if (
                                    self._max_notional_minor_units > 0
                                    and effective_notional
                                    > self._max_notional_minor_units
                                ):
                                    raise HybridControlGateDenied(
                                        f"authoritative_notional_cap_exceeded:"
                                        f"{effective_notional}>{self._max_notional_minor_units}"
                                    )
                                effect_auth_decision = raw_auth
                                db.execute("RELEASE SAVEPOINT hybrid_effect_auth")
                            except HybridExecutionRefused as error:
                                db.execute("ROLLBACK TO SAVEPOINT hybrid_effect_auth")
                                db.execute("RELEASE SAVEPOINT hybrid_effect_auth")
                                denial_reason = f"effect_domain_denied:{error}"

            if denial_reason is not None:
                append_audit_event(
                    db,
                    company_id=company_id,
                    domain="work",
                    entity_type="hybrid_proposal",
                    entity_id=action_id,
                    event_type="hybrid.proposal_denied",
                    actor_id=agent_id,
                    run_id=claim.run_id,
                    payload={
                        "plane": proposal.plane,
                        "engine_id": proposal.engine_id,
                        "engine_revision": proposal.engine_revision,
                        "action_kind": proposal.action_kind,
                        "target_scope_ref": proposal.target_scope_ref,
                        "reason": denial_reason,
                    },
                    recorded_at_ns=ts,
                )
            else:
                # 5. Persist evidence-backed work_decision atomically, binding replay
                #    to the complete proposal terms including connector intent.
                terms_digest = sha256(
                    _canonical_json(
                        {
                            "plane": proposal.plane,
                            "engine_id": proposal.engine_id,
                            "engine_revision": proposal.engine_revision,
                            "action_kind": proposal.action_kind,
                            "target_scope_ref": proposal.target_scope_ref,
                            "proposed_notional_minor_units": effective_notional,
                            "parameters": dict(proposal.parameters),
                            "eval_verdict_digest": proposal.eval_verdict_digest,
                            "policy_patch_digest": proposal.policy_patch_digest,
                            "connector_effect": (
                                None
                                if effect is None
                                else {
                                    "binding_id": effect.binding_id,
                                    "operation": effect.operation,
                                    "request_id": effect.request_id,
                                    "payload": dict(effect.payload),
                                    "expected_environment": effect.expected_environment,
                                }
                            ),
                        }
                    ).encode("utf-8")
                ).hexdigest()
                try:
                    decision = record_work_decision(
                        db,
                        company_id=company_id,
                        work_item_id=claim.duty_id,
                        run_id=claim.run_id,
                        fencing_token=claim.fencing_token,
                        agent_id=agent_id,
                        action_kind=proposal.action_kind,
                        rationale=(
                            f"[{proposal.plane}:{proposal.engine_id}@{proposal.engine_revision}"
                            f"|terms={terms_digest[:16]}] {proposal.rationale}"
                        ),
                        evidence=proposal.evidence,
                        decision_at_ns=proposal.decision_at_ns,
                        action_id=action_id,
                        active_snapshot_id=proposal.active_snapshot_id,
                        domain_plugins=self._domain_plugins,
                    )
                except (WorkKernelRefused, RunFenced) as error:
                    raise HybridControlGateDenied(str(error)) from error

                if proposal.fallback_used:
                    append_audit_event(
                        db,
                        company_id=company_id,
                        domain="work",
                        entity_type="work_decision",
                        entity_id=decision.decision_id,
                        event_type="hybrid.fallback_triggered",
                        actor_id=agent_id,
                        run_id=claim.run_id,
                        payload={
                            "plane": proposal.plane,
                            "engine_id": proposal.engine_id,
                            "engine_revision": proposal.engine_revision,
                            "fallback_reason": proposal.fallback_reason,
                            "action_kind": proposal.action_kind,
                            "reproducibility_digest": proposal.reproducibility_digest,
                        },
                        recorded_at_ns=ts,
                    )

                # 6. Atomically issue service-owned connector admission for effectful operations
                #    keyed strictly to (company_id, agent_id, action_id) so one proposal can
                #    never mint multiple admissions even across replay attempts.
                if (
                    effect is not None
                    and binding is not None
                    and binding_op is not None
                    and binding_op.mode == "effectful"
                ):
                    assert effect_auth_decision is not None
                    det_aid = (
                        "hybadm-"
                        + sha256(
                            f"{company_id}:{agent_id}:{action_id}".encode("utf-8")
                        ).hexdigest()[:24]
                    )
                    try:
                        adm = issue_connector_admission_in_tx(
                            db,
                            company_id=company_id,
                            binding_id=binding.binding_id,
                            binding_revision=binding.revision,
                            operation=binding_op.name,
                            request_id=effect.request_id,
                            payload=effect.payload,
                            issued_by_service=effect_auth_decision.issued_by_service,
                            actor_id=agent_id,
                            admission_id=det_aid,
                            now_ns=ts,
                        )
                    except ConnectorRefused as error:
                        raise HybridControlGateDenied(str(error)) from error
                    issued_admission_id = adm.admission_id

                append_audit_event(
                    db,
                    company_id=company_id,
                    domain="work",
                    entity_type="work_decision",
                    entity_id=decision.decision_id,
                    event_type=(
                        "hybrid.proposal_admitted"
                        if effect is not None
                        else "hybrid.proposal_committed"
                    ),
                    actor_id=agent_id,
                    run_id=claim.run_id,
                    command_id=issued_admission_id,
                    payload={
                        "plane": proposal.plane,
                        "engine_id": proposal.engine_id,
                        "engine_revision": proposal.engine_revision,
                        "action_kind": proposal.action_kind,
                        "target_scope_ref": proposal.target_scope_ref,
                        "proposed_notional_minor_units": proposal.proposed_notional_minor_units,
                        "token_input": proposal.token_usage.input_tokens,
                        "token_output": proposal.token_usage.output_tokens,
                        "fallback_used": proposal.fallback_used,
                        "reproducibility_digest": proposal.reproducibility_digest,
                        "eval_verdict_digest": proposal.eval_verdict_digest,
                        "connector_binding_id": (
                            effect.binding_id if effect is not None else None
                        ),
                    },
                    recorded_at_ns=ts,
                )

        if denial_reason is not None:
            raise HybridControlGateDenied(
                f"DeterministicControlPlaneGate denied proposal '{action_id}': {denial_reason}"
            )
        assert decision is not None

        # ------------------------------------------------------------------
        # Phase 2: Outbound connector dispatch (NO SQLite write lock held!)
        # ------------------------------------------------------------------
        connector_response: ConnectorResponse | None = None
        if effect is not None:
            assert self._connector_proxy is not None
            try:
                connector_response = self._connector_proxy.invoke(
                    writer,
                    claim,
                    binding_id=effect.binding_id,
                    operation=effect.operation,
                    request_id=effect.request_id,
                    payload=effect.payload,
                    flow_guard=flow_guard,
                    admission_id=issued_admission_id,
                    expected_environment=effect.expected_environment,
                    timeout_seconds=timeout_seconds,
                    now_ns=ts,
                )
            except Exception as error:
                fail_ts = time_ns() if now_ns is None else (now_ns + 2)
                if issued_admission_id is not None:
                    try:
                        revoke_connector_admission(
                            writer,
                            company_id=company_id,
                            admission_id=issued_admission_id,
                            actor_id=agent_id,
                            now_ns=fail_ts,
                            tx_lock=self._tx_lock,
                        )
                    except ConnectorRefused:
                        pass
                with write_uow(writer, tx_lock=self._tx_lock) as db:
                    append_audit_event(
                        db,
                        company_id=company_id,
                        domain="work",
                        entity_type="work_decision",
                        entity_id=decision.decision_id,
                        event_type="hybrid.proposal_connector_failed",
                        actor_id=agent_id,
                        run_id=claim.run_id,
                        command_id=issued_admission_id,
                        payload={
                            "plane": proposal.plane,
                            "binding_id": effect.binding_id,
                            "operation": effect.operation,
                            "error_type": type(error).__name__,
                        },
                        recorded_at_ns=fail_ts,
                    )
                raise

            # Phase 3: Record final committed audit linking decision & connector outcome
            commit_ts = time_ns() if now_ns is None else (now_ns + 2)
            with write_uow(writer, tx_lock=self._tx_lock) as db:
                append_audit_event(
                    db,
                    company_id=company_id,
                    domain="work",
                    entity_type="work_decision",
                    entity_id=decision.decision_id,
                    event_type="hybrid.proposal_committed",
                    actor_id=agent_id,
                    run_id=claim.run_id,
                    command_id=issued_admission_id,
                    payload={
                        "plane": proposal.plane,
                        "engine_id": proposal.engine_id,
                        "engine_revision": proposal.engine_revision,
                        "action_kind": proposal.action_kind,
                        "connector_binding_id": effect.binding_id,
                        "connector_operation": effect.operation,
                        "connector_status": connector_response.status,
                        "connector_source_ref": connector_response.source_ref,
                        "reproducibility_digest": proposal.reproducibility_digest,
                    },
                    recorded_at_ns=commit_ts,
                )

        return PlaneExecutionOutcome(
            decision=decision,
            proposal=proposal,
            connector_response=connector_response,
            admission_id=issued_admission_id,
        )
