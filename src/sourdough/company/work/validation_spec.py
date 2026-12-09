"""Pure validation spec schemas, O(N) dot-path predicates, ownership & receipt guards."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Literal, Protocol, TypeGuard

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, model_validator

from sourdough.company.governance.policy_service import PolicyService, is_board_actor
from sourdough.company.work.events import clean_agent_id
from sourdough.company.work.models import RepoValidationSnapshot
from sourdough.foundation.checks_config import CHECKS_MANIFEST_FILE, filter_checks_manifest
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.config_patch import canonical_json_bytes
from sourdough.foundation.contracts.proxy import ActionCallRequest, ActionDescriptor, PauseGuard
from sourdough.foundation.contracts.repos import BranchVerifier, RepoBranch, RepoStore
from sourdough.foundation.contracts.state import StateStore, UnitOfWork
from sourdough.foundation.contracts.state_models import (
    ArtifactKind,
    ConnectorRecord,
    WorkEntryRecord,
    WorkItemRecord,
)
from sourdough.foundation.errors import (
    NotFoundError,
    PausedError,
    PolicyDeniedError,
    PreconditionFailedError,
    ValidationFailedError,
)
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    parse_json_object,
    parse_json_value,
)
from sourdough.foundation.work_branches import resolve_work_branch

PredicateOp = Literal["eq", "neq", "gte", "lte", "gt", "lt", "in", "exists"]
AssertionKind = Literal[
    "repo_check", "state_query", "ledger_invariant", "connector_probe", "human_gate"
]
_MAX_PATH_DEPTH = 16


class _StrictAssertionModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RepoCheckAssertion(_StrictAssertionModel):
    """Plane 1 isolated sandbox check bound to (commit_sha, checks_manifest_sha256)."""

    kind: Literal["repo_check"]
    branch: str | None = None
    check_names: tuple[str, ...] = ()
    oracle: bool = False


class StateQueryAssertion(_StrictAssertionModel):
    """Typed read-model DSL assertion (zero arbitrary SQL)."""

    kind: Literal["state_query"]
    query: Literal["children_all_done", "artifact_present", "outbox_confirmed"]
    artifact_kind: ArtifactKind | None = None
    min_count: StrictInt = Field(default=1, ge=1)
    action: str | None = None
    connector_name: str | None = None
    idempotency_key: str | None = None

    @model_validator(mode="after")
    def _validate_query_params(self) -> StateQueryAssertion:
        if self.query == "outbox_confirmed" and (not self.action or not self.action.strip()):
            raise ValueError("state_query 'outbox_confirmed' requires non-empty 'action'.")
        if self.idempotency_key is not None and not self.idempotency_key.strip():
            raise ValueError("state_query 'idempotency_key' must be non-empty when provided.")
        return self


class LedgerInvariantAssertion(_StrictAssertionModel):
    """Deterministic double-entry ledger invariant over LedgerStore."""

    kind: Literal["ledger_invariant"]
    check: Literal["trial_balance_zero", "tx_posted", "account_balance_gte"]
    source_ref: str | None = None
    account_code: str | None = None
    min_balance_minor: StrictInt | None = None

    @model_validator(mode="after")
    def _validate_ledger_params(self) -> LedgerInvariantAssertion:
        if self.check == "tx_posted" and (not self.source_ref or not self.source_ref.strip()):
            raise ValueError("ledger_invariant 'tx_posted' requires non-empty 'source_ref'.")
        if self.check == "account_balance_gte":
            if not self.account_code or not self.account_code.strip():
                raise ValueError("ledger_invariant 'account_balance_gte' requires 'account_code'.")
            if self.min_balance_minor is None:
                raise ValueError(
                    "ledger_invariant 'account_balance_gte' requires 'min_balance_minor'."
                )
        return self


class ConnectorProbePredicate(_StrictAssertionModel):
    """Bounded O(N) dot-path predicate evaluated over a read-only connector probe response."""

    path: str = Field(min_length=1, max_length=256)
    op: PredicateOp
    expected: object = None


class ConnectorProbeAssertion(_StrictAssertionModel):
    """Strictly OS-owned read_only=True connector action/view probe + bounded predicate."""

    kind: Literal["connector_probe"]
    connector_name: str = Field(min_length=1)
    action: str | None = None
    view_id: str | None = None
    args: JsonObject = Field(default_factory=dict)
    predicate: ConnectorProbePredicate | None = None
    predicates: tuple[ConnectorProbePredicate, ...] = ()
    path: str | None = None
    op: PredicateOp | None = None
    expected: object = None

    @model_validator(mode="after")
    def _validate_probe_fields(self) -> ConnectorProbeAssertion:
        has_action = bool(self.action and self.action.strip())
        has_view = bool(self.view_id and self.view_id.strip())
        if has_action == has_view:
            raise ValueError("connector_probe requires exactly one of 'action' or 'view_id'.")
        if not self.resolved_predicates():
            raise ValueError(
                "connector_probe requires 'predicate', 'predicates', or top-level ('path', 'op')."
            )
        return self

    def resolved_predicates(self) -> tuple[ConnectorProbePredicate, ...]:
        items: list[ConnectorProbePredicate] = []
        if self.predicate is not None:
            items.append(self.predicate)
        items.extend(self.predicates)
        if self.path is not None and self.op is not None:
            items.append(
                ConnectorProbePredicate(path=self.path, op=self.op, expected=self.expected)
            )
        return tuple(items)


class HumanGateAssertion(_StrictAssertionModel):
    """Verifies an approved/executed approval_requests row with strict Separation of Duties."""

    kind: Literal["human_gate"]
    required_approver: str | None = None
    action: str | None = None


ValidationAssertion = Annotated[
    RepoCheckAssertion
    | StateQueryAssertion
    | LedgerInvariantAssertion
    | ConnectorProbeAssertion
    | HumanGateAssertion,
    Field(discriminator="kind"),
]


class ValidationSpec(_StrictAssertionModel):
    """Strict schema persisted in work_items.validation_spec_json."""

    schema_version: Literal[1] = 1
    assertions: tuple[ValidationAssertion, ...] = Field(min_length=1, max_length=32)


def parse_validation_spec(raw: str | JsonMapping) -> ValidationSpec:
    """Parse and strictly validate a work_items.validation_spec_json payload."""
    data: object
    if isinstance(raw, str):
        try:
            data = parse_json_value(raw)
        except ValueError as exc:
            raise ValidationFailedError(f"Invalid validation_spec JSON: {exc}") from None
    elif isinstance(raw, Mapping):
        data = dict(raw)
    else:
        raise ValidationFailedError("validation_spec must be a JSON object or string.")
    try:
        return ValidationSpec.model_validate(data)
    except ValidationError as exc:
        raise ValidationFailedError(f"Invalid validation_spec: {exc}") from None


def canonical_validation_spec_json(raw: str | JsonMapping) -> tuple[str, str]:
    """Normalize a ValidationSpec into canonical JSON and return (canonical_json, sha256)."""
    spec = parse_validation_spec(raw)
    raw_bytes = canonical_json_bytes(spec.model_dump(mode="json"))
    return raw_bytes.decode("utf-8"), hashlib.sha256(raw_bytes).hexdigest()


def compute_validation_spec_sha256(raw: str) -> str:
    """Compute canonical SHA-256 digest of a persisted validation_spec_json string."""
    _, digest = canonical_validation_spec_json(raw)
    return digest


def _is_number(val: object) -> TypeGuard[int | float]:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def resolve_dot_path(payload: object, path: str) -> tuple[bool, object]:
    """Walk bounded O(N) dot-delimited dict/list path without eval or regex."""
    segments = [seg for seg in path.strip().split(".") if seg]
    if not segments or len(segments) > _MAX_PATH_DEPTH:
        return False, None
    cur: object = payload
    for seg in segments:
        if isinstance(cur, Mapping) and seg in cur:
            cur = cur[seg]
        elif isinstance(cur, list) and seg.isdigit():
            idx = int(seg)
            if 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return False, None
        else:
            return False, None
    return True, cur


def evaluate_dot_path_predicate(
    payload: object, pred: ConnectorProbePredicate
) -> tuple[bool, object]:
    """Evaluate one bounded O(N) dot-path predicate against a probe payload."""
    found, actual = resolve_dot_path(payload, pred.path)
    expected = pred.expected
    if pred.op == "exists":
        want = True if expected is None else bool(expected)
        return (found is want), actual
    if not found:
        return False, None
    if pred.op == "eq":
        return bool(actual == expected), actual
    if pred.op == "neq":
        return bool(actual != expected), actual
    if pred.op == "in":
        return isinstance(expected, (list, tuple)) and actual in expected, actual
    if not (_is_number(actual) and _is_number(expected)):
        return False, actual
    if pred.op == "gte":
        return bool(actual >= expected), actual
    if pred.op == "lte":
        return bool(actual <= expected), actual
    if pred.op == "gt":
        return bool(actual > expected), actual
    return bool(actual < expected), actual


def _same_actor(target: str | None, actor_id: str, actor_clean: str | None) -> bool:
    return bool(
        target and (target == actor_id or (actor_clean and clean_agent_id(target) == actor_clean))
    )


def assert_can_mutate_validation_spec(
    cur: WorkItemRecord,
    *,
    actor_id: str,
    is_board: bool,
    has_manage_permission: bool,
) -> None:
    """Enforce tamper-proof ownership: assignee_id CANNOT alter or clear validation_spec_json."""
    if cur.validation_spec_json is None or is_board:
        return
    actor_clean = clean_agent_id(actor_id)
    assignee_clean = clean_agent_id(cur.assignee_id)
    if assignee_clean and actor_clean == assignee_clean:
        raise PolicyDeniedError(
            f"Assignee '{cur.assignee_id}' cannot alter or clear validation_spec_json "
            f"on work '{cur.work_id}'.",
            hint="Only Board, creator/reviewer, or work.validation.manage holder may alter it.",
        )
    if (
        _same_actor(cur.created_by, actor_id, actor_clean)
        or _same_actor(cur.reviewer_id, actor_id, actor_clean)
        or has_manage_permission
    ):
        return
    raise PolicyDeniedError(
        f"Actor '{actor_id}' is not authorized to alter validation_spec_json "
        f"on work '{cur.work_id}'.",
        hint="Requires Board, non-assignee creator/reviewer, or 'work.validation.manage' grant.",
    )


def compute_oracle_tree_sha256(repo: RepoStore, *, default_branch: str) -> str:
    """Compute a deterministic SHA-256 digest of default_branch:.sourdough/oracles/** contents."""
    try:
        entries = sorted(
            e.path
            for e in repo.list_files(ref=default_branch, prefix=".sourdough/oracles")
            if e.kind == "file"
        )
    except NotFoundError, RuntimeError:
        entries = []
    digest = hashlib.sha256()
    for path in entries:
        blob_sha = repo.get_blob_sha(path, ref=default_branch) or ""
        digest.update(f"{path}:{blob_sha}\n".encode())
    return digest.hexdigest()


def snapshot_repo_for_validation(repo: RepoStore, *, default_branch: str) -> RepoValidationSnapshot:
    """Snapshot all branch heads (including default_branch), checks.json & oracle tree digest."""
    branches = list(repo.list_branches())
    if not any(b.name == default_branch for b in branches):
        try:
            head_log = repo.log(ref=default_branch, limit=1)
        except NotFoundError, RuntimeError:
            head_log = ()
        if head_log and head_log[0].sha:
            branches.append(
                RepoBranch(
                    name=default_branch,
                    sha=head_log[0].sha,
                    timestamp_ns=head_log[0].timestamp_ns,
                    subject=head_log[0].subject,
                    merged=True,
                )
            )
    try:
        raw_checks: bytes | None = repo.read_file(CHECKS_MANIFEST_FILE, ref=default_branch)
    except NotFoundError:
        raw_checks = None
    oracle_sha = compute_oracle_tree_sha256(repo, default_branch=default_branch)
    return RepoValidationSnapshot(
        branches=tuple(branches), checks_manifest_raw=raw_checks, oracle_tree_sha256=oracle_sha
    )


def _receipt_matches_repo_assertions(
    meta: JsonMapping,
    *,
    spec: ValidationSpec,
    work: WorkItemRecord,
    repo_snapshot: RepoValidationSnapshot | None,
) -> bool:
    repo_assertions = [a for a in spec.assertions if isinstance(a, RepoCheckAssertion)]
    if not repo_assertions:
        return True
    if repo_snapshot is None or repo_snapshot.checks_manifest_raw is None:
        return False
    by_name = {b.name: b.sha for b in repo_snapshot.branches if b.sha}
    work_names = [b.name for b in repo_snapshot.branches if b.name.startswith("work/")]
    fallback = resolve_work_branch(work.links_json, work.assignee_id, work_names)
    raw_results = meta.get("results")
    rec_results = [
        r
        for r in (raw_results if isinstance(raw_results, list) else [])
        if isinstance(r, Mapping) and r.get("kind") == "repo_check"
    ]
    if len(rec_results) != len(repo_assertions):
        return False
    for assertion, rec in zip(repo_assertions, rec_results, strict=True):
        target = (assertion.branch or "").strip() or fallback
        if not target or target not in by_name:
            return False
        try:
            eff_raw, missing = filter_checks_manifest(
                repo_snapshot.checks_manifest_raw, assertion.check_names
            )
        except ValueError, UnicodeDecodeError:
            return False
        if missing:
            return False
        want_sha = by_name[target]
        want_manifest = hashlib.sha256(eff_raw).hexdigest()
        det = rec.get("details")
        if (
            rec.get("passed") is not True
            or not isinstance(det, Mapping)
            or det.get("branch") != target
            or det.get("commit_sha") != want_sha
            or det.get("checks_manifest_sha256") != want_manifest
            or (
                repo_snapshot.oracle_tree_sha256
                and det.get("oracle_tree_sha256") != repo_snapshot.oracle_tree_sha256
            )
        ):
            return False
    return True


def _iter_verification_entries(uow: UnitOfWork, work_id: str) -> list[WorkEntryRecord]:
    out: list[WorkEntryRecord] = []
    cursor: int | None = None
    for _ in range(50):
        page = uow.collab.list_work_entries(
            work_id, kind="verification", limit=200, after_entry_id=cursor
        )
        if not page:
            break
        out.extend(page)
        if len(page) < 200:
            break
        cursor = page[-1].entry_id
    return out


def _receipt_matches_human_gate_sod(
    meta: JsonMapping, *, spec: ValidationSpec, work: WorkItemRecord
) -> bool:
    hg_count = sum(1 for a in spec.assertions if isinstance(a, HumanGateAssertion))
    if not hg_count:
        return True
    raw_res = meta.get("results")
    hg_res = [
        r
        for r in (raw_res if isinstance(raw_res, list) else [])
        if isinstance(r, Mapping) and r.get("kind") == "human_gate"
    ]
    if len(hg_res) != hg_count:
        return False
    assignee_norm = clean_agent_id(work.assignee_id)
    for rec in hg_res:
        det = rec.get("details")
        decider = det.get("decided_by") if isinstance(det, Mapping) else None
        if rec.get("passed") is not True or not isinstance(decider, str) or not decider.strip():
            return False
        if assignee_norm and clean_agent_id(decider) == assignee_norm:
            return False
    return True


def has_current_validation_receipt(
    uow: UnitOfWork,
    work: WorkItemRecord,
    *,
    repo_snapshot: RepoValidationSnapshot | None = None,
) -> bool:
    """Return True iff the newest Plane 1 receipt for current spec passed and matches live state."""
    if work.validation_spec_json is None:
        return True
    spec = parse_validation_spec(work.validation_spec_json)
    spec_sha = compute_validation_spec_sha256(work.validation_spec_json)
    for entry in reversed(_iter_verification_entries(uow, work.work_id)):
        if entry.author_id != "system":
            continue
        meta = parse_json_object(entry.meta_json)
        if meta.get("verified_by") != "plane1" or meta.get("spec_sha256") != spec_sha:
            continue
        return (
            meta.get("passed") is True
            and _receipt_matches_repo_assertions(
                meta, spec=spec, work=work, repo_snapshot=repo_snapshot
            )
            and _receipt_matches_human_gate_sod(meta, spec=spec, work=work)
        )
    return False


def assert_work_validation_satisfied(
    uow: UnitOfWork,
    work: WorkItemRecord,
    *,
    repo_snapshot: RepoValidationSnapshot | None = None,
) -> None:
    """Fail closed (409) before ANY transition to done unless a current Plane 1 receipt exists."""
    if work.validation_spec_json is None:
        return
    if not has_current_validation_receipt(uow, work, repo_snapshot=repo_snapshot):
        raise PreconditionFailedError(
            f"Work '{work.work_id}' cannot transition to 'done': missing current Plane 1 "
            "validation receipt matching validation_spec_json.",
            hint=f"Run work.validate for '{work.work_id}' and ensure all assertions pass.",
        )


def resolve_candidate_commit_shas(
    links_json: str,
    assignee_id: str | None,
    branches: Sequence[RepoBranch] | None,
    *,
    validation_spec_json: str | None = None,
) -> dict[str, str]:
    """Resolve head commit SHAs for every repo_check branch referenced by work/spec."""
    if not branches:
        return {}
    by_name = {b.name: b.sha for b in branches if b.sha}
    resolved: dict[str, str] = {}
    fallback_branch = resolve_work_branch(links_json, assignee_id, list(by_name.keys()))
    if validation_spec_json:
        for assertion in parse_validation_spec(validation_spec_json).assertions:
            if isinstance(assertion, RepoCheckAssertion):
                target = (assertion.branch or "").strip() or fallback_branch
                if target and target in by_name:
                    resolved[target] = by_name[target]
    if not resolved and fallback_branch and fallback_branch in by_name:
        resolved[fallback_branch] = by_name[fallback_branch]
    return resolved


def resolve_candidate_commit_sha(
    links_json: str,
    assignee_id: str | None,
    branches: Sequence[RepoBranch] | None,
    *,
    validation_spec_json: str | None = None,
) -> str | None:
    """Resolve the candidate work branch head commit SHA from spec or branch links."""
    resolved = resolve_candidate_commit_shas(
        links_json, assignee_id, branches, validation_spec_json=validation_spec_json
    )
    return next(iter(resolved.values()), None)


def resolve_outbox_query_target(
    action: str, connector_name: str | None
) -> tuple[str | None, str, str | None]:
    """Parse outbox_confirmed (action, connector_name) -> (eff_conn, short_act, full_act)."""
    target = action.strip()
    explicit_conn = connector_name.strip() if connector_name and connector_name.strip() else None
    if target.startswith("connector."):
        parts = target.split(".", 2)
        if len(parts) == 3 and parts[1] and parts[2]:
            parsed_conn, short_act = parts[1], parts[2]
            if explicit_conn and explicit_conn != parsed_conn:
                raise ValidationFailedError(
                    f"outbox_confirmed connector_name '{explicit_conn}' mismatches "
                    f"action '{target}'."
                )
            return parsed_conn, short_act, target
    return explicit_conn, target, None


class ConnectorProbePort(Protocol):
    """Narrow read-only connector probe Protocol decoupling company/work from connectors."""

    def get_connector(self, name: str) -> ConnectorRecord: ...

    async def fetch_view(
        self,
        connector_name: str,
        view_id: str,
        *,
        params: JsonMapping,
        refresh: bool = False,
    ) -> JsonMapping: ...

    def resolve_connector_action(
        self, action: str, *, args: JsonMapping | None = None
    ) -> tuple[ActionDescriptor, str, JsonMapping] | None: ...

    async def invoke_connector_action(self, request: ActionCallRequest) -> JsonMapping: ...


@dataclass(frozen=True, slots=True)
class AssertionCheckResult:
    """Deterministic Plane 1 result of evaluating one ValidationAssertion."""

    kind: AssertionKind
    passed: bool
    summary: str
    details: JsonMapping = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ValidationEvalContext:
    """Runtime dependencies exposed to Plane 1 AssertionVerifiers."""

    state: StateStore
    config_provider: Callable[[], RuntimeConfig]
    actor_id: str = "system"
    now_ns: int = 0
    repo: RepoStore | None = None
    branch_verifier: BranchVerifier | None = None
    connectors: ConnectorProbePort | None = None
    policies: PolicyService | None = None
    pause_guard: PauseGuard | None = None


class AssertionVerifier(Protocol):
    """Narrow Plane 1 verifier contract implemented by the 5 domain-neutral kinds."""

    kind: AssertionKind

    async def verify(
        self,
        work: WorkItemRecord,
        assertion: ValidationAssertion,
        ctx: ValidationEvalContext,
    ) -> AssertionCheckResult: ...


def _resolve_probe_iam_target(
    assertion: ConnectorProbeAssertion,
    rec: ConnectorRecord | None,
) -> tuple[str, str | None, JsonObject]:
    base_ctx: JsonObject = {"effect_class": "read"}
    if rec is not None:
        base_ctx.update({"ledger_authority": rec.ledger_authority, "connector_name": rec.name})
    if assertion.view_id is not None:
        return "connector.view", None, base_ctx
    if assertion.action is None:
        raise ValidationFailedError("connector_probe requires 'action' when 'view_id' is not set.")
    clean_act = assertion.action.strip().removeprefix(f"connector.{assertion.connector_name}.")
    full_action = f"connector.{assertion.connector_name}.{clean_act}"
    return full_action, full_action, {**assertion.args, **base_ctx}


def authorize_connector_probe(
    assertion: ConnectorProbeAssertion,
    ctx: ValidationEvalContext,
) -> tuple[ConnectorRecord, str | None]:
    """Enforce caller IAM, pause guard, active status & effect policy before any probe call."""
    if ctx.connectors is None:
        raise PreconditionFailedError("ConnectorService is not configured for probes.")
    cfg = ctx.config_provider()
    is_privileged = ctx.actor_id == "system" or is_board_actor(ctx.actor_id, cfg)
    try:
        rec: ConnectorRecord | None = ctx.connectors.get_connector(assertion.connector_name)
    except NotFoundError:
        rec = None
    iam_action, full_action, iam_ctx = _resolve_probe_iam_target(assertion, rec)
    if not is_privileged:
        if ctx.policies is None:
            raise PolicyDeniedError(
                "connector_probe requires PolicyService to authorize non-Board caller."
            )
        ctx.policies.require_allowed(
            actor_id=ctx.actor_id,
            action=iam_action,
            resource=f"connector:{assertion.connector_name}",
            context=iam_ctx,
        )
        if ctx.pause_guard is not None and ctx.pause_guard.is_paused(
            connector_name=assertion.connector_name
        ):
            raise PausedError(f"Connector '{assertion.connector_name}' is paused.")
    if rec is None:
        raise NotFoundError(f"Connector '{assertion.connector_name}' not found.")
    if rec.status != "active":
        raise PreconditionFailedError(f"Connector '{rec.name}' is disabled.")
    if cfg.company.external_effect_policy.read == "deny":
        raise PolicyDeniedError(f"connector_probe refused: reads on '{rec.name}' denied by policy.")
    return rec, full_action


def resolve_human_gate_approvers(
    required_approver: str | None, cfg: RuntimeConfig
) -> tuple[str, ...] | None:
    if not required_approver:
        return None
    req_ap = required_approver.strip()
    if req_ap == "board":
        return tuple(cfg.company.admin_ids)
    c = clean_agent_id(req_ap)
    return tuple(dict.fromkeys(x for x in (req_ap, c, f"agent:{c}", *cfg.company.admin_ids) if x))


def matches_required_approver(
    decider: str, required_approver: str | None, cfg: RuntimeConfig
) -> bool:
    if not required_approver:
        return True
    req_ap = required_approver.strip()
    if req_ap == "board":
        return is_board_actor(decider, cfg)
    return (
        decider == req_ap
        or clean_agent_id(decider) == clean_agent_id(req_ap)
        or is_board_actor(decider, cfg)
    )


__all__ = [
    "AssertionCheckResult",
    "AssertionKind",
    "AssertionVerifier",
    "ConnectorProbeAssertion",
    "ConnectorProbePort",
    "ConnectorProbePredicate",
    "HumanGateAssertion",
    "LedgerInvariantAssertion",
    "PredicateOp",
    "RepoCheckAssertion",
    "RepoValidationSnapshot",
    "StateQueryAssertion",
    "ValidationAssertion",
    "ValidationEvalContext",
    "ValidationSpec",
    "assert_can_mutate_validation_spec",
    "assert_work_validation_satisfied",
    "canonical_validation_spec_json",
    "compute_oracle_tree_sha256",
    "compute_validation_spec_sha256",
    "evaluate_dot_path_predicate",
    "has_current_validation_receipt",
    "parse_validation_spec",
    "resolve_candidate_commit_sha",
    "resolve_candidate_commit_shas",
    "resolve_dot_path",
    "resolve_outbox_query_target",
    "snapshot_repo_for_validation",
]
