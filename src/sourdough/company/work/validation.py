"""Domain-agnostic 5-kind Plane 1 AssertionVerifier & WorkValidationService."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from sourdough.company.governance.audit import AuditEventInput, AuditService
from sourdough.company.governance.policy_service import PolicyService, is_board_actor
from sourdough.company.work.events import clean_agent_id
from sourdough.company.work.validation_spec import (
    AssertionCheckResult,
    AssertionKind,
    AssertionVerifier,
    ConnectorProbeAssertion,
    ConnectorProbePort,
    HumanGateAssertion,
    LedgerInvariantAssertion,
    RepoCheckAssertion,
    StateQueryAssertion,
    ValidationAssertion,
    ValidationEvalContext,
    authorize_connector_probe,
    compute_oracle_tree_sha256,
    compute_validation_spec_sha256,
    evaluate_dot_path_predicate,
    filter_checks_manifest,
    parse_or_cluster_oracle,
    parse_validation_spec,
    resolve_outbox_query_target,
)
from sourdough.foundation.checks_config import (
    CHECKS_MANIFEST_FILE,
    parse_checks_manifest,
)
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.proxy import ActionCallRequest, PauseGuard
from sourdough.foundation.contracts.repos import BranchVerifier, PublishRequest, RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import WorkEntryRecord, WorkItemRecord
from sourdough.foundation.contracts.types import Clock, SystemClock
from sourdough.foundation.errors import (
    NotFoundError,
    PolicyDeniedError,
    ValidationFailedError,
    VersionConflictError,
)
from sourdough.foundation.scrubbing import scrub_value
from sourdough.foundation.work_branches import resolve_work_branch


class RepoCheckVerifier:
    """Wraps SandboxBranchVerifier bound to (commit_sha, checks_manifest_sha256) + oracle wall."""

    kind: AssertionKind = "repo_check"

    async def verify(
        self,
        work: WorkItemRecord,
        assertion: ValidationAssertion,
        ctx: ValidationEvalContext,
    ) -> AssertionCheckResult:
        assert isinstance(assertion, RepoCheckAssertion)
        if ctx.repo is None or ctx.branch_verifier is None:
            return AssertionCheckResult(
                "repo_check", False, "RepoStore or Plane 1 BranchVerifier is not configured."
            )
        default_branch = ctx.config_provider().repo.default_branch
        branches = [b.name for b in ctx.repo.list_branches(prefix="work/")]
        branch = assertion.branch or resolve_work_branch(
            work.links_json, work.assignee_id, branches
        )
        if not branch:
            return AssertionCheckResult(
                "repo_check", False, f"No candidate branch linked to work '{work.work_id}'."
            )
        try:
            raw_checks = ctx.repo.read_file(CHECKS_MANIFEST_FILE, ref=default_branch)
        except NotFoundError:
            return AssertionCheckResult(
                "repo_check",
                False,
                f"Missing trusted '{CHECKS_MANIFEST_FILE}' on '{default_branch}'.",
            )
        manifest = parse_checks_manifest(raw_checks)
        effective_raw, missing = filter_checks_manifest(raw_checks, assertion.check_names)
        if missing:
            return AssertionCheckResult(
                "repo_check",
                False,
                f"Requested check(s) not declared in {CHECKS_MANIFEST_FILE}: {', '.join(missing)}.",
            )
        manifest_sha = hashlib.sha256(effective_raw).hexdigest()
        oracle_tree_sha = compute_oracle_tree_sha256(ctx.repo, default_branch=default_branch)
        if branch.startswith("work/"):
            preview = ctx.repo.publish_change(
                PublishRequest(
                    mode="propose",
                    branch=branch,
                    actor_id="system",
                    dry_run=True,
                    is_board_actor=True,
                )
            )
            commit_sha = (preview.commit_sha or "").strip()
            changed_files = tuple(preview.changed_files)
            if not commit_sha:
                commits = ctx.repo.log(ref=branch, limit=1)
                commit_sha = commits[0].sha if commits else ""
        else:
            all_branches = {b.name: b.sha for b in ctx.repo.list_branches() if b.sha}
            commit_sha = all_branches.get(branch, "")
            if not commit_sha and branch == default_branch:
                try:
                    commits = ctx.repo.log(ref=branch, limit=1)
                except NotFoundError, RuntimeError:
                    commits = ()
                commit_sha = commits[0].sha if commits else ""
            if not commit_sha:
                return AssertionCheckResult(
                    "repo_check", False, f"Branch '{branch}' not found in repository."
                )
            tracked = [f.path for f in ctx.repo.list_files(ref=branch) if f.kind == "file"]
            changed_files = tuple(tracked) if tracked else ("**",)
        report = await asyncio.to_thread(
            ctx.branch_verifier.verify_branch,
            branch=branch,
            commit_sha=commit_sha,
            checks_manifest_raw=effective_raw,
            changed_files=changed_files,
        )
        oracle_names = {c.name for c in manifest.checks if c.oracle}
        checks_out = [
            (
                {
                    "name": o.name,
                    "passed": o.passed,
                    **parse_or_cluster_oracle(
                        o.output_tail, passed=o.passed, exit_code=o.exit_code, timed_out=o.timed_out
                    ),
                }
                if (assertion.oracle or o.name in oracle_names)
                else {
                    "name": o.name,
                    "passed": o.passed,
                    "exit_code": o.exit_code,
                    "timed_out": o.timed_out,
                    "duration_ms": o.duration_ms,
                }
            )
            for o in report.checks
        ]
        return AssertionCheckResult(
            kind="repo_check",
            passed=report.passed,
            summary=report.summary,
            details={
                "branch": branch,
                "commit_sha": commit_sha,
                "checks_manifest_sha256": manifest_sha,
                "oracle_tree_sha256": oracle_tree_sha,
                "oracle": assertion.oracle or bool(oracle_names),
                "checks": checks_out,
            },
        )


class StateQueryVerifier:
    """Typed read-model DSL verifier (zero arbitrary SQL)."""

    kind: AssertionKind = "state_query"

    async def verify(
        self,
        work: WorkItemRecord,
        assertion: ValidationAssertion,
        ctx: ValidationEvalContext,
    ) -> AssertionCheckResult:
        assert isinstance(assertion, StateQueryAssertion)
        with ctx.state.begin_read() as ro:
            if assertion.query == "children_all_done":
                children = list(ro.collab.list_children(work.work_id))
                pending = [c.work_id for c in children if c.status != "done"]
                ok = bool(children) and not pending
                return AssertionCheckResult(
                    "state_query",
                    ok,
                    f"children_all_done: {len(children) - len(pending)}/{len(children)} done.",
                    {"query": assertion.query, "total": len(children), "pending": pending[:20]},
                )
            if assertion.query == "artifact_present":
                rows = list(
                    ro.artifacts.list(
                        kind=assertion.artifact_kind,
                        work_id=work.work_id,
                        limit=max(assertion.min_count, 50),
                    )
                )
                return AssertionCheckResult(
                    "state_query",
                    len(rows) >= assertion.min_count,
                    f"artifact_present: found {len(rows)} (min {assertion.min_count}).",
                    {
                        "query": assertion.query,
                        "artifact_kind": assertion.artifact_kind,
                        "count": len(rows),
                        "min_count": assertion.min_count,
                    },
                )
            assert assertion.action is not None
            try:
                eff_conn, short_act, full_act = resolve_outbox_query_target(
                    assertion.action, assertion.connector_name
                )
            except ValidationFailedError as exc:
                return AssertionCheckResult("state_query", False, exc.message)
            conn_id: str | None = None
            if eff_conn:
                rec = ro.connectors.get_connector(eff_conn)
                if rec is None:
                    return AssertionCheckResult(
                        "state_query", False, f"outbox_confirmed: connector '{eff_conn}' not found."
                    )
                conn_id = rec.connector_id
            action_names = [short_act] + ([full_act] if full_act is not None else [])
            matched = list(
                ro.connectors.find_succeeded_outbox_ids(
                    connector_id=conn_id,
                    action_names=action_names,
                    action_suffix=short_act if full_act is None else None,
                    limit=10,
                )
            )
            label = full_act or short_act
            return AssertionCheckResult(
                "state_query",
                bool(matched),
                f"outbox_confirmed({label}): {len(matched)} succeeded record(s).",
                {"query": assertion.query, "matched_outbox_ids": matched[:10]},
            )


class LedgerInvariantVerifier:
    """Double-entry accounting invariant verifier over LedgerStore."""

    kind: AssertionKind = "ledger_invariant"

    async def verify(
        self,
        work: WorkItemRecord,
        assertion: ValidationAssertion,
        ctx: ValidationEvalContext,
    ) -> AssertionCheckResult:
        del work
        assert isinstance(assertion, LedgerInvariantAssertion)
        cfg = ctx.config_provider()
        if not (ctx.actor_id == "system" or is_board_actor(ctx.actor_id, cfg)):
            if ctx.policies is None:
                raise PolicyDeniedError(
                    "ledger_invariant requires PolicyService to authorize non-Board caller."
                )
            iam_action = (
                "ledger.transactions" if assertion.check == "tx_posted" else "ledger.accounts"
            )
            ctx.policies.require_allowed(
                actor_id=ctx.actor_id, action=iam_action, resource="ledger:*"
            )
        with ctx.state.begin_read() as ro:
            if assertion.check == "trial_balance_zero":
                totals: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
                for b in ro.ledger.compute_balances():
                    totals[b.currency][0] += b.posted_debit_minor
                    totals[b.currency][1] += b.posted_credit_minor
                    totals[b.currency][2] += b.pending_debit_minor
                    totals[b.currency][3] += b.pending_credit_minor
                balanced = all(v[0] == v[1] and v[2] == v[3] for v in totals.values())
                return AssertionCheckResult(
                    "ledger_invariant",
                    balanced,
                    "trial_balance_zero: balanced."
                    if balanced
                    else "trial_balance_zero: unbalanced.",
                    {"check": assertion.check, "currencies": sorted(totals.keys())},
                )
            if assertion.check == "tx_posted":
                assert assertion.source_ref is not None
                ref = assertion.source_ref.strip()
                hit = ro.ledger.find_posted_tx_by_source_ref(ref)
                return AssertionCheckResult(
                    "ledger_invariant",
                    hit is not None,
                    f"tx_posted({ref}): {'found ' + hit if hit else 'not found'}.",
                    {"check": assertion.check, "source_ref": ref, "tx_id": hit},
                )
            assert assertion.account_code is not None and assertion.min_balance_minor is not None
            acct = ro.ledger.get_account_by_code(assertion.account_code)
            if acct is None:
                return AssertionCheckResult(
                    "ledger_invariant",
                    False,
                    f"account_balance_gte: account '{assertion.account_code}' not found.",
                )
            bal = next((b for b in ro.ledger.compute_balances() if b.code == acct.code), None)
            debit = bal.posted_debit_minor if bal else 0
            credit = bal.posted_credit_minor if bal else 0
            net = (
                (debit - credit) if acct.account_type in {"asset", "expense"} else (credit - debit)
            )
            return AssertionCheckResult(
                "ledger_invariant",
                net >= assertion.min_balance_minor,
                f"account_balance_gte({acct.code}): {net} vs min={assertion.min_balance_minor}.",
                {
                    "check": assertion.check,
                    "account_code": acct.code,
                    "balance_minor": net,
                    "min_balance_minor": assertion.min_balance_minor,
                },
            )


class ConnectorProbeVerifier:
    """Strictly OS-owned read_only=True connector probe + bounded O(N) dot-path predicate."""

    kind: AssertionKind = "connector_probe"

    async def verify(
        self,
        work: WorkItemRecord,
        assertion: ValidationAssertion,
        ctx: ValidationEvalContext,
    ) -> AssertionCheckResult:
        del work
        assert isinstance(assertion, ConnectorProbeAssertion)
        if ctx.connectors is None:
            return AssertionCheckResult(
                "connector_probe", False, "ConnectorService is not configured for probes."
            )
        rec, full_action = authorize_connector_probe(assertion, ctx)
        if assertion.view_id is not None:
            raw_view = await ctx.connectors.fetch_view(
                rec.name, assertion.view_id, params=dict(assertion.args), refresh=True
            )
            view_data = raw_view.get("data")
            payload: Any = (
                view_data
                if "view_id" in raw_view and isinstance(view_data, (Mapping, list))
                else raw_view
            )
        else:
            assert full_action is not None
            resolved = ctx.connectors.resolve_connector_action(full_action, args=assertion.args)
            if resolved is None:
                raise NotFoundError(f"Connector action '{full_action}' is not registered.")
            if resolved[0].mutating:
                raise PolicyDeniedError(
                    f"connector_probe refused: '{full_action}' is not OS-owned read_only=True.",
                    hint="Probes may only invoke explicitly read-only connector actions or views.",
                )
            raw_act = await ctx.connectors.invoke_connector_action(
                ActionCallRequest(
                    actor_id=ctx.actor_id, action=full_action, args=dict(assertion.args)
                )
            )
            act_res = raw_act.get("result")
            payload = (
                act_res if "trust" in raw_act and isinstance(act_res, (Mapping, list)) else raw_act
            )
        evals: list[dict[str, Any]] = []
        all_ok = True
        for pred in assertion.resolved_predicates():
            ok, actual = evaluate_dot_path_predicate(payload, pred)
            all_ok = all_ok and ok
            evals.append(
                {"path": pred.path, "op": pred.op, "passed": ok, "actual": scrub_value(actual)}
            )
        return AssertionCheckResult(
            "connector_probe",
            all_ok,
            f"connector_probe({rec.name}): {'passed' if all_ok else 'failed'}.",
            {"connector": rec.name, "predicates": evals},
        )


def _matches_required_approver(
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


class HumanGateVerifier:
    """Verifies an approved/executed approval_requests row linked to work_id with strict SoD."""

    kind: AssertionKind = "human_gate"

    async def verify(
        self,
        work: WorkItemRecord,
        assertion: ValidationAssertion,
        ctx: ValidationEvalContext,
    ) -> AssertionCheckResult:
        assert isinstance(assertion, HumanGateAssertion)
        cfg = ctx.config_provider()
        assignee_norm = clean_agent_id(work.assignee_id)
        with ctx.state.begin_read() as ro:
            rows = ro.approvals.list(work_id=work.work_id, limit=200)
        for row in rows:
            if row.status not in {"approved", "executed"} or not row.decided_by:
                continue
            if assertion.action and row.action != assertion.action:
                continue
            decider = row.decided_by.strip()
            if assignee_norm and (
                decider in {assignee_norm, f"agent:{assignee_norm}"}
                or clean_agent_id(decider) == assignee_norm
            ):
                continue
            if not _matches_required_approver(decider, assertion.required_approver, cfg):
                continue
            return AssertionCheckResult(
                "human_gate",
                True,
                f"human_gate satisfied by approval '{row.approval_id}' ({decider}).",
                {"approval_id": row.approval_id, "decided_by": decider, "status": row.status},
            )
        return AssertionCheckResult(
            "human_gate",
            False,
            f"human_gate unsatisfied for work '{work.work_id}' (no SoD-compliant approval found).",
            {"required_approver": assertion.required_approver, "action": assertion.action},
        )


DEFAULT_ASSERTION_VERIFIERS: Mapping[AssertionKind, AssertionVerifier] = {
    "repo_check": RepoCheckVerifier(),
    "state_query": StateQueryVerifier(),
    "ledger_invariant": LedgerInvariantVerifier(),
    "connector_probe": ConnectorProbeVerifier(),
    "human_gate": HumanGateVerifier(),
}


@dataclass(frozen=True, slots=True)
class WorkValidationResult:
    """Authoritative Plane 1 evaluation outcome persisted on work_entries & work_items."""

    work_id: str
    passed: bool
    validation_status: Literal["passed", "failed"] | None
    spec_sha256: str
    entry_id: int | None
    results: tuple[AssertionCheckResult, ...]
    commit_sha: str | None = None
    checks_manifest_sha256: str | None = None
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_id": self.work_id,
            "passed": self.passed,
            "validation_status": self.validation_status,
            "spec_sha256": self.spec_sha256,
            "entry_id": self.entry_id,
            "commit_sha": self.commit_sha,
            "checks_manifest_sha256": self.checks_manifest_sha256,
            "dry_run": self.dry_run,
            "results": [
                {
                    "kind": r.kind,
                    "passed": r.passed,
                    "summary": r.summary,
                    "details": dict(r.details),
                }
                for r in self.results
            ],
        }


@dataclass(frozen=True, slots=True)
class _ReceiptWrite:
    work_id: str
    actor_id: str
    val_status: Literal["passed", "failed"]
    spec_sha: str
    commit_sha: str | None
    branch_commits: Mapping[str, str]
    manifest_sha: str | None
    results: Sequence[AssertionCheckResult]
    now_ns: int


@dataclass(frozen=True, slots=True)
class WorkValidationDeps:
    """Dependencies wired into WorkValidationService."""

    state: StateStore
    config_provider: Callable[[], RuntimeConfig]
    repo: RepoStore | None = None
    branch_verifier: BranchVerifier | None = None
    connectors: ConnectorProbePort | None = None
    policies: PolicyService | None = None
    pause_guard: PauseGuard | None = None
    audit: AuditService | None = None
    clock: Clock | None = None


class WorkValidationService:
    """Plane 1 evaluator executing validation_spec_json and stamping unforgeable receipts."""

    def __init__(
        self,
        deps: WorkValidationDeps,
        *,
        verifiers: Mapping[AssertionKind, AssertionVerifier] | None = None,
    ) -> None:
        self._deps = deps
        self._clock: Clock = deps.clock or SystemClock()
        self._verifiers: dict[AssertionKind, AssertionVerifier] = dict(
            verifiers if verifiers is not None else DEFAULT_ASSERTION_VERIFIERS
        )

    async def validate_work(
        self, work_id: str, *, actor_id: str, dry_run: bool = False
    ) -> WorkValidationResult:
        """Evaluate all declared assertions on Plane 1 and persist unforgeable system receipt."""
        with self._deps.state.begin_read() as ro:
            work = ro.collab.get_work_item(work_id)
        if work is None:
            raise NotFoundError(f"Work item '{work_id}' not found.")
        if work.validation_spec_json is None:
            return WorkValidationResult(work_id, True, None, "", None, (), dry_run=dry_run)
        spec = parse_validation_spec(work.validation_spec_json)
        spec_sha = compute_validation_spec_sha256(work.validation_spec_json)
        ctx = ValidationEvalContext(
            state=self._deps.state,
            config_provider=self._deps.config_provider,
            actor_id=actor_id,
            repo=self._deps.repo,
            branch_verifier=self._deps.branch_verifier,
            connectors=self._deps.connectors,
            policies=self._deps.policies,
            pause_guard=self._deps.pause_guard,
        )
        results: list[AssertionCheckResult] = []
        commit_sha: str | None = None
        branch_commits: dict[str, str] = {}
        manifest_sha: str | None = None
        for assertion in spec.assertions:
            res = await self._verifiers[assertion.kind].verify(work, assertion, ctx)
            results.append(res)
            if assertion.kind == "repo_check":
                raw_sha = res.details.get("commit_sha")
                raw_br = res.details.get("branch")
                if isinstance(raw_sha, str) and raw_sha:
                    commit_sha = commit_sha or raw_sha
                    if isinstance(raw_br, str) and raw_br:
                        branch_commits[raw_br] = raw_sha
                raw_msha = res.details.get("checks_manifest_sha256")
                if isinstance(raw_msha, str) and raw_msha:
                    manifest_sha = raw_msha
        passed = all(r.passed for r in results)
        val_status: Literal["passed", "failed"] = "passed" if passed else "failed"
        now_ns = self._clock.now_ns()
        entry_id = (
            None
            if dry_run
            else self._persist_receipt(
                _ReceiptWrite(
                    work_id=work_id,
                    actor_id=actor_id,
                    val_status=val_status,
                    spec_sha=spec_sha,
                    commit_sha=commit_sha,
                    branch_commits=branch_commits,
                    manifest_sha=manifest_sha,
                    results=results,
                    now_ns=now_ns,
                )
            )
        )
        return WorkValidationResult(
            work_id=work_id,
            passed=passed,
            validation_status=val_status,
            spec_sha256=spec_sha,
            entry_id=entry_id,
            results=tuple(results),
            commit_sha=commit_sha,
            checks_manifest_sha256=manifest_sha,
            dry_run=dry_run,
        )

    def _persist_receipt(self, rec: _ReceiptWrite) -> int:
        passed = rec.val_status == "passed"
        meta: dict[str, Any] = {
            "verified_by": "plane1",
            "passed": passed,
            "spec_sha256": rec.spec_sha,
            "commit_sha": rec.commit_sha,
            "commit_shas_by_branch": dict(rec.branch_commits),
            "checks_manifest_sha256": rec.manifest_sha,
            "triggered_by": rec.actor_id,
            "results": [
                {
                    "kind": r.kind,
                    "passed": r.passed,
                    "summary": r.summary,
                    "details": dict(r.details),
                }
                for r in rec.results
            ],
        }
        passed_cnt = sum(1 for r in rec.results if r.passed)
        body = (
            f"Plane 1 validation {'PASSED' if passed else 'FAILED'} "
            f"({passed_cnt}/{len(rec.results)} assertions passed, spec={rec.spec_sha[:12]})."
        )
        with self._deps.state.begin_write() as uow:
            cur = uow.collab.get_work_item(rec.work_id)
            if cur is None:
                raise NotFoundError(f"Work item '{rec.work_id}' not found.")
            if (
                cur.validation_spec_json is None
                or compute_validation_spec_sha256(cur.validation_spec_json) != rec.spec_sha
            ):
                raise VersionConflictError(
                    f"Work '{rec.work_id}' validation_spec_json changed during validation."
                )
            uow.collab.update_work_item_cas(
                replace(cur, validation_status=rec.val_status, updated_at_ns=rec.now_ns),
                expected_version=cur.version,
            )
            entry, _ = uow.collab.add_work_entry(
                WorkEntryRecord(
                    entry_id=0,
                    work_id=rec.work_id,
                    author_id="system",
                    kind="verification",
                    body=body,
                    links_json=json.dumps([f"commit:{rec.commit_sha}"] if rec.commit_sha else []),
                    meta_json=json.dumps(meta, sort_keys=True),
                    created_at_ns=rec.now_ns,
                )
            )
            if self._deps.audit is not None:
                self._deps.audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=rec.actor_id,
                        action="work.validate",
                        resource=f"work:{rec.work_id}",
                        outcome="allowed",
                        reason_code=f"validation_{rec.val_status}",
                        metadata={
                            "passed": passed,
                            "spec_sha256": rec.spec_sha,
                            "entry_id": entry.entry_id,
                        },
                    ),
                    now_ns=rec.now_ns,
                )
            uow.commit()
            return entry.entry_id


__all__ = [
    "DEFAULT_ASSERTION_VERIFIERS",
    "AssertionCheckResult",
    "AssertionVerifier",
    "ConnectorProbeVerifier",
    "HumanGateVerifier",
    "LedgerInvariantVerifier",
    "RepoCheckVerifier",
    "StateQueryVerifier",
    "ValidationEvalContext",
    "WorkValidationDeps",
    "WorkValidationResult",
    "WorkValidationService",
]
