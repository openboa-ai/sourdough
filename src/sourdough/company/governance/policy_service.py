"""PolicyService orchestrating StateStore bindings, pure evaluator, delegation & audit."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypedDict, Unpack

from sourdough.company.governance.audit import AuditEventInput, AuditService
from sourdough.company.governance.policy import (
    AccessDecision,
    AccessRequest,
    ActionCandidate,
    ResolvedBinding,
    can_action_possibly_be_allowed,
    evaluate_access,
    validate_resource_scope,
    verify_non_escalating_delegation,
)
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    BindingKind,
    PolicyBindingRecord,
    PolicyRecord,
    PolicyStatementRecord,
)
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    is_board_principal,
)
from sourdough.foundation.errors import NotFoundError, PolicyDeniedError
from sourdough.foundation.json_codec import JsonMapping


class AuthorizeOptions(TypedDict, total=False):
    """Optional resource, ABAC context, shift, audit, and approval flags for authorize."""

    resource: str
    context: JsonMapping | None
    shift_id: str | None
    record_audit: bool
    approval_granted: bool


class UpsertPolicyOptions(TypedDict, total=False):
    """Optional CAS version and explicit policy_id for upsert_policy."""

    expected_version: int | None
    policy_id: str | None


@dataclass(frozen=True, slots=True)
class BindPolicyInput:
    """Parameters for creating a 3-tuple (subject, policy, resource_scope) binding."""

    subject_id: str
    policy_id: str
    binding_kind: BindingKind
    actor_id: str
    resource_scope: str = "*"
    reason: str = ""
    expires_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class PolicyServiceHooks:
    """Optional audit, clock, and id generator hooks for PolicyService."""

    audit: AuditService | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


def is_board_actor(actor_id: str, config: RuntimeConfig) -> bool:
    """Return True iff actor_id is listed in RuntimeConfig company.admin_ids."""
    return is_board_principal(actor_id, config.company.admin_ids)


def load_resolved_bindings(
    uow: UnitOfWork, subject_id: str, *, now_ns: int
) -> list[ResolvedBinding]:
    """Load all active bindings for subject_id paired with their normalized statements."""
    bindings = uow.policies.list_active_bindings(subject_id, now_ns=now_ns)
    resolved: list[ResolvedBinding] = []
    for binding in bindings:
        stmts = tuple(uow.policies.list_statements(binding.policy_id))
        resolved.append(ResolvedBinding(binding=binding, statements=stmts))
    return resolved


class PolicyService:
    """Stateful Company OS authorization & policy lifecycle manager (zero role enums)."""

    def __init__(
        self,
        *,
        state: StateStore,
        config_provider: Callable[[], RuntimeConfig],
        hooks: PolicyServiceHooks | None = None,
    ) -> None:
        h = hooks or PolicyServiceHooks()
        self._state = state
        self._config_provider = config_provider
        self._audit = h.audit
        self._clock: Clock = h.clock or SystemClock()
        self._ids: IdGenerator = h.ids or UuidIdGenerator()

    def is_board_actor(self, actor_id: str) -> bool:
        """Return True iff actor_id is listed in live RuntimeConfig company.admin_ids."""
        return is_board_actor(actor_id, self._config_provider())

    def authorize(
        self,
        *,
        actor_id: str,
        action: str,
        **opts: Unpack[AuthorizeOptions],
    ) -> AccessDecision:
        """Evaluate authorization for actor_id; Board admins pass, employees run 6-step lattice."""
        resource = opts.get("resource", "*")
        cfg = self._config_provider()
        if is_board_actor(actor_id, cfg):
            decision = AccessDecision(allowed=True, reason_code="board_admin")
        else:
            now_ns = self._clock.now_ns()
            with self._state.begin_read() as ro:
                resolved = load_resolved_bindings(ro, actor_id, now_ns=now_ns)
            decision = evaluate_access(
                AccessRequest(
                    subject_id=actor_id,
                    action=action,
                    resource=resource,
                    context=opts.get("context") or {},
                ),
                resolved,
                company_denied_actions=cfg.company.denied_actions,
                external_effect_policy=cfg.company.external_effect_policy.model_dump(),
                now_ns=now_ns,
                approval_granted=opts.get("approval_granted", False),
            )
        if (
            opts.get("record_audit", False)
            and self._audit is not None
            and not decision.requires_approval
        ):
            self._audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action=action,
                    resource=resource,
                    outcome="allowed" if decision.allowed else "denied",
                    reason_code=decision.reason_code,
                    shift_id=opts.get("shift_id"),
                )
            )
        return decision

    def require_allowed(
        self,
        *,
        actor_id: str,
        action: str,
        resource: str = "*",
        context: JsonMapping | None = None,
        shift_id: str | None = None,
    ) -> AccessDecision:
        """Evaluate and raise PolicyDeniedError (403) when denied."""
        decision = self.authorize(
            actor_id=actor_id,
            action=action,
            resource=resource,
            context=context,
            shift_id=shift_id,
            record_audit=True,
        )
        if not decision.allowed:
            if decision.requires_approval and self._audit is not None:
                self._audit.record(
                    AuditEventInput(
                        actor_id=actor_id,
                        action=action,
                        resource=resource,
                        outcome="denied",
                        reason_code=decision.reason_code,
                        shift_id=shift_id,
                    )
                )
            raise PolicyDeniedError(
                f"Actor '{actor_id}' denied '{action}' on '{resource}' ({decision.reason_code}).",
                hint="Inspect active policy bindings or request scoped delegation from Board.",
            )
        return decision

    def filter_authorized_candidates(
        self, actor_id: str, candidates: Sequence[ActionCandidate]
    ) -> list[ActionCandidate]:
        """Partial evaluation over ActionCandidates preserving resource & ABAC context."""
        cfg = self._config_provider()
        if is_board_actor(actor_id, cfg):
            return list(candidates)
        now_ns = self._clock.now_ns()
        with self._state.begin_read() as ro:
            resolved = load_resolved_bindings(ro, actor_id, now_ns=now_ns)
        return [
            cand
            for cand in candidates
            if can_action_possibly_be_allowed(
                cand,
                resolved,
                company_denied_actions=cfg.company.denied_actions,
                external_effect_policy=cfg.company.external_effect_policy.model_dump(),
                now_ns=now_ns,
            )
        ]

    def filter_authorized_actions(
        self, actor_id: str, candidate_actions: Sequence[str | ActionCandidate]
    ) -> list[str]:
        """Partial evaluation removing unauthorized actions before LLM discovery."""
        normalized = [
            act if isinstance(act, ActionCandidate) else ActionCandidate(action=act)
            for act in candidate_actions
        ]
        return [c.action for c in self.filter_authorized_candidates(actor_id, normalized)]

    def upsert_policy(
        self,
        *,
        name: str,
        description: str,
        statements: Sequence[PolicyStatementRecord],
        actor_id: str,
        **opts: Unpack[UpsertPolicyOptions],
    ) -> PolicyRecord:
        """Create or CAS-update a policy document, enforcing non-escalation for non-Board actors."""
        cfg = self._config_provider()
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            existing = uow.policies.get_policy_by_name(name)
            if not is_board_actor(actor_id, cfg):
                if existing is not None:
                    if is_board_actor(existing.created_by, cfg):
                        raise PolicyDeniedError(
                            f"Non-Board actor '{actor_id}' cannot mutate Board-authored "
                            f"policy '{name}'.",
                            hint="Create a new delegated policy or request a Board policy change.",
                        )
                    active_bindings = uow.policies.list_active_bindings_for_policy(
                        existing.policy_id, now_ns=now_ns
                    )
                    if any(
                        b.binding_kind == "boundary"
                        and (b.subject_id == actor_id or is_board_actor(b.granted_by, cfg))
                        for b in active_bindings
                    ):
                        raise PolicyDeniedError(
                            f"Non-Board actor '{actor_id}' cannot mutate protected boundary "
                            f"policy '{name}'.",
                            hint="Escalate boundary modifications to the Board.",
                        )
                delegator = load_resolved_bindings(uow, actor_id, now_ns=now_ns)
                verify_non_escalating_delegation(
                    delegator_bindings=delegator,
                    candidate_statements=statements,
                    candidate_resource_scope="*",
                    company_denied_actions=cfg.company.denied_actions,
                    now_ns=now_ns,
                )
            pid = (
                existing.policy_id
                if existing
                else (opts.get("policy_id") or self._ids.new_id("pol"))
            )
            normalized = [
                PolicyStatementRecord(
                    statement_id=s.statement_id or self._ids.new_id("stmt"),
                    policy_id=pid,
                    effect=s.effect,
                    action_pattern=s.action_pattern,
                    resource_pattern=s.resource_pattern,
                    condition_json=s.condition_json,
                )
                for s in statements
            ]
            rec = PolicyRecord(
                policy_id=pid,
                name=name,
                description=description,
                version=existing.version if existing else 1,
                created_by=existing.created_by if existing else actor_id,
                created_at_ns=existing.created_at_ns if existing else now_ns,
                updated_at_ns=now_ns,
            )
            saved = uow.policies.upsert_policy(
                rec, normalized, expected_version=opts.get("expected_version")
            )
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="policy.upsert",
                        resource=f"policy:{saved.name}",
                        outcome="allowed",
                        reason_code="policy_upserted",
                        metadata={"policy_id": saved.policy_id, "version": saved.version},
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
            return saved

    def bind_policy(self, req: BindPolicyInput) -> PolicyBindingRecord:
        """Bind a policy (grant or boundary) to subject_id with non-escalating check."""
        scope = validate_resource_scope(req.resource_scope)
        cfg = self._config_provider()
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            pol = uow.policies.get_policy(req.policy_id)
            if pol is None:
                raise NotFoundError(f"Policy '{req.policy_id}' not found.")
            stmts = uow.policies.list_statements(req.policy_id)
            if not is_board_actor(req.actor_id, cfg):
                delegator = load_resolved_bindings(uow, req.actor_id, now_ns=now_ns)
                verify_non_escalating_delegation(
                    delegator_bindings=delegator,
                    candidate_statements=stmts,
                    candidate_resource_scope=scope,
                    company_denied_actions=cfg.company.denied_actions,
                    now_ns=now_ns,
                    target_binding_kind=req.binding_kind,
                )
            binding = PolicyBindingRecord(
                binding_id=self._ids.new_id("bnd"),
                subject_id=req.subject_id,
                policy_id=req.policy_id,
                binding_kind=req.binding_kind,
                resource_scope=scope,
                granted_by=req.actor_id,
                created_at_ns=now_ns,
                reason=req.reason,
                expires_at_ns=req.expires_at_ns,
            )
            uow.policies.bind_policy(binding)
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=req.actor_id,
                        action="policy.binding.manage",
                        resource=f"subject:{req.subject_id}",
                        outcome="allowed",
                        reason_code="binding_created",
                        metadata={
                            "binding_id": binding.binding_id,
                            "policy_id": req.policy_id,
                            "binding_kind": req.binding_kind,
                            "resource_scope": req.resource_scope,
                        },
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
            return binding

    def revoke_binding(self, binding_id: str, *, actor_id: str) -> bool:
        """Revoke an active policy binding with boundary/Board protection and audit logging."""
        cfg = self._config_provider()
        now_ns = self._clock.now_ns()
        with self._state.begin_write() as uow:
            binding = uow.policies.get_binding(binding_id)
            if binding is not None and not is_board_actor(actor_id, cfg):
                if binding.binding_kind == "boundary" and binding.subject_id == actor_id:
                    raise PolicyDeniedError(
                        f"Actor '{actor_id}' cannot revoke their own boundary binding "
                        f"'{binding_id}'.",
                        hint="Boundary bindings can only be revoked by the Board.",
                    )
                if is_board_actor(binding.granted_by, cfg):
                    raise PolicyDeniedError(
                        f"Non-Board actor '{actor_id}' cannot revoke Board-granted binding "
                        f"'{binding_id}'.",
                        hint="Escalate Board-granted binding changes to the Board.",
                    )
                if binding.granted_by != actor_id:
                    stmts = uow.policies.list_statements(binding.policy_id)
                    delegator = load_resolved_bindings(uow, actor_id, now_ns=now_ns)
                    verify_non_escalating_delegation(
                        delegator_bindings=delegator,
                        candidate_statements=stmts,
                        candidate_resource_scope=binding.resource_scope,
                        company_denied_actions=cfg.company.denied_actions,
                        now_ns=now_ns,
                        target_binding_kind=binding.binding_kind,
                    )
            revoked = uow.policies.revoke_binding(binding_id, revoked_at_ns=now_ns)
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action="policy.binding.manage",
                        resource=f"binding:{binding_id}",
                        outcome="allowed",
                        reason_code="binding_revoked" if revoked else "binding_not_found",
                    ),
                    now_ns=now_ns,
                )
            uow.commit()
            return revoked
