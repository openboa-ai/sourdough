"""Company Readiness Engine: 8 pillars, 5 gated levels (L1-L5), L5 live gate & Assign Fix."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Protocol, TypedDict, Unpack

from sourdough.company.artifacts import ArtifactService
from sourdough.company.governance import (
    AuditEventInput,
    AuditService,
    is_board_actor,
    resolve_executive_from_provider,
)
from sourdough.company.intelligence.readiness_checks import (
    LEVEL_LABELS,
    LEVEL_ORDER,
    PILLAR_SPECS,
    CheckStatus,
    ReadinessCheckResult,
    ReadinessLevel,
    ReadinessProbeContext,
    build_semantic_check_templates,
    collect_probe_context,
    evaluate_custom_criteria,
    evaluate_deterministic_checks,
)
from sourdough.company.intelligence.readiness_probes import extract_custom_semantic_prompts
from sourdough.company.work import CreateWorkInput, WorkBoardService
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    AuditLogRecord,
    ConnectorRecord,
    OperationalSignalRecord,
    WorkItemRecord,
)
from sourdough.foundation.contracts.types import (
    Clock,
    IdGenerator,
    SystemClock,
    UuidIdGenerator,
    normalize_agent_id,
)
from sourdough.foundation.coverage import CoverageAccumulator
from sourdough.foundation.errors import (
    NotFoundError,
    PolicyDeniedError,
    PreconditionFailedError,
    SourdoughError,
    ValidationFailedError,
)
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    dump_json,
    parse_json_object,
)
from sourdough.foundation.scrubbing import scrub_text
from sourdough.foundation.telemetry import get_logger

_log = get_logger("sourdough.intelligence.readiness")
LEVEL_UNLOCK_THRESHOLD = 0.80
_PRIOR_REPORT_LIST_LIMIT = 20
_MIN_OVERRIDE_REASON_LEN = 5
_SEMANTIC_GRADER_ERRORS = (
    SourdoughError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    TypeError,
)


class ReadinessFixAssignment(TypedDict):
    """Idempotent remediation WorkItem summary returned by assign_readiness_fix."""

    check_id: str
    work_id: str
    title: str
    status: str
    assignee_id: str | None
    deduplicated: bool


class AuthoritativeConnectorGateOptions(TypedDict, total=False):
    """Optional prior-state, proposed connector, and Board override inputs for L5 gate."""

    previous_ledger_authority: str | None
    proposed_connector: ConnectorRecord | None
    override_readiness_gate: bool
    override_reason: str | None
    actor_id: str | None


class EffectPolicyGateOptions(TypedDict, total=False):
    """Optional proposed config and Board override inputs for autonomous effect policy gate."""

    proposed_config: RuntimeConfig | None
    override_readiness_gate: bool
    override_reason: str | None
    actor_id: str | None


class ReadinessSemanticGrader(Protocol):
    """Optional lightweight semantic grader grounded in the immediately preceding saved report."""

    def grade(
        self,
        *,
        checks: Sequence[ReadinessCheckResult],
        context: JsonMapping,
        prior_report: JsonMapping | None,
    ) -> Mapping[str, tuple[CheckStatus, str]]: ...


@dataclass(frozen=True, slots=True)
class ReadinessPillarSummary:
    """Aggregated readiness score for one of the 8 domain-neutral pillars."""

    pillar_id: str
    title: str
    passed: int
    failed: int
    skipped: int
    score: float


@dataclass(frozen=True, slots=True)
class ReadinessLevelSummary:
    """Per-level maturity gate score and unlock status."""

    level: ReadinessLevel
    label: str
    passed: int
    failed: int
    skipped: int
    danger_failures: int
    score: float
    unlocked: bool


@dataclass(frozen=True, slots=True)
class ReadinessCustomSummary:
    """Separate score summary for Board custom criteria (never alters L1-L5)."""

    total: int
    passed: int
    failed: int
    skipped: int
    score: float


@dataclass(frozen=True, slots=True)
class CompanyReadinessReport:
    """Complete evaluated Company Readiness snapshot across 8 pillars and 5 gated levels."""

    level: ReadinessLevel
    level_label: str
    overall_score: float
    live_gate_ready: bool
    evaluated_at_ns: int
    pillars: tuple[ReadinessPillarSummary, ...]
    levels: tuple[ReadinessLevelSummary, ...]
    checks: tuple[ReadinessCheckResult, ...]
    custom_criteria: tuple[ReadinessCheckResult, ...]
    custom_summary: ReadinessCustomSummary
    coverage: JsonMapping
    report_artifact_id: str | None = None
    prior_report_artifact_id: str | None = None

    def to_dict(self) -> JsonObject:
        """Serialize to canonical JSON-compatible dictionary."""
        return {
            "level": self.level,
            "level_label": self.level_label,
            "overall_score": self.overall_score,
            "live_gate_ready": self.live_gate_ready,
            "evaluated_at_ns": self.evaluated_at_ns,
            "pillars": [asdict(p) for p in self.pillars],
            "levels": [asdict(lv) for lv in self.levels],
            "checks": [asdict(c) for c in self.checks],
            "custom_criteria": [asdict(c) for c in self.custom_criteria],
            "custom_summary": asdict(self.custom_summary),
            "coverage": dict(self.coverage),
            "report_artifact_id": self.report_artifact_id,
            "prior_report_artifact_id": self.prior_report_artifact_id,
        }


def _score_ratio(passed: int, failed: int) -> float:
    denom = passed + failed
    return round(passed / denom, 4) if denom > 0 else 1.0


def compute_maturity_summaries(
    checks: Sequence[ReadinessCheckResult],
) -> tuple[
    ReadinessLevel,
    float,
    tuple[ReadinessPillarSummary, ...],
    tuple[ReadinessLevelSummary, ...],
]:
    """Compute pillar scores, strict gated L1..L5 progression, and overall maturity level."""
    pillars: list[ReadinessPillarSummary] = []
    for pid, title in PILLAR_SPECS:
        group = [c for c in checks if c.pillar_id == pid]
        passed = sum(1 for c in group if c.status == "passed")
        failed = sum(1 for c in group if c.status == "failed")
        skipped = sum(1 for c in group if c.status == "skipped")
        pillars.append(
            ReadinessPillarSummary(
                pillar_id=pid,
                title=title,
                passed=passed,
                failed=failed,
                skipped=skipped,
                score=_score_ratio(passed, failed),
            )
        )

    levels: list[ReadinessLevelSummary] = []
    total_danger_fail = sum(1 for c in checks if c.status == "failed" and c.severity == "danger")
    prev_unlocked = True
    current_level: ReadinessLevel = "L1"
    for lvl in LEVEL_ORDER:
        group = [c for c in checks if c.level == lvl]
        passed = sum(1 for c in group if c.status == "passed")
        failed = sum(1 for c in group if c.status == "failed")
        skipped = sum(1 for c in group if c.status == "skipped")
        danger_fail = sum(1 for c in group if c.status == "failed" and c.severity == "danger")
        score = _score_ratio(passed, failed)
        level_passes = score >= LEVEL_UNLOCK_THRESHOLD and (lvl != "L5" or total_danger_fail == 0)
        unlocked = prev_unlocked and level_passes
        levels.append(
            ReadinessLevelSummary(
                level=lvl,
                label=LEVEL_LABELS[lvl],
                passed=passed,
                failed=failed,
                skipped=skipped,
                danger_failures=danger_fail,
                score=score,
                unlocked=unlocked,
            )
        )
        if unlocked:
            current_level = lvl
        prev_unlocked = unlocked

    total_passed = sum(1 for c in checks if c.status == "passed")
    total_failed = sum(1 for c in checks if c.status == "failed")
    return current_level, _score_ratio(total_passed, total_failed), tuple(pillars), tuple(levels)


def _summarize_custom(custom: Sequence[ReadinessCheckResult]) -> ReadinessCustomSummary:
    passed = sum(1 for c in custom if c.status == "passed")
    failed = sum(1 for c in custom if c.status == "failed")
    skipped = sum(1 for c in custom if c.status == "skipped")
    return ReadinessCustomSummary(
        total=len(custom),
        passed=passed,
        failed=failed,
        skipped=skipped,
        score=_score_ratio(passed, failed),
    )


def _build_grader_context(ctx: ReadinessProbeContext) -> JsonObject:
    return {
        "company_name": ctx.config.company.name,
        "default_branch": ctx.default_branch,
        "active_agents": [a.agent_id for a in ctx.active_agents],
        "connectors": [
            {
                "name": c.name,
                "ledger_authority": c.ledger_authority,
                "status": c.status,
            }
            for c in ctx.connectors
        ],
        "charter_excerpt": scrub_text((ctx.repo_texts.get("CHARTER.md") or "")[:2000]),
        "file_count": len(ctx.repo_files),
        "custom_semantic_prompts": extract_custom_semantic_prompts(ctx),
    }


@dataclass(frozen=True, slots=True)
class ReadinessServiceHooks:
    """Optional collaborators for ReadinessService (work board, artifacts, audit, grader)."""

    work_board: WorkBoardService | None = None
    artifacts: ArtifactService | None = None
    audit: AuditService | None = None
    semantic_grader: ReadinessSemanticGrader | None = None
    sandbox_health_fn: Callable[[], tuple[bool, str | None]] | None = None
    active_pauses_fn: Callable[[], Sequence[str]] | None = None
    connector_requires_explicit_read_only_fn: Callable[[ConnectorRecord], bool] | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


@dataclass(frozen=True, slots=True)
class _L5GateSpec:
    subject_label: str
    audit_action: str
    resource: str
    dedupe_key: str
    proposed_connectors: tuple[ConnectorRecord, ...] = ()
    proposed_config: RuntimeConfig | None = None
    override_readiness_gate: bool = False
    override_reason: str | None = None
    actor_id: str | None = None


class ReadinessService:
    """Evaluates 8-pillar L1-L5 Company Readiness, enforces L5 live gate, and assigns fixes."""

    def __init__(
        self,
        *,
        state: StateStore,
        config_provider: Callable[[], RuntimeConfig],
        repo: RepoStore,
        hooks: ReadinessServiceHooks | None = None,
    ) -> None:
        h = hooks or ReadinessServiceHooks()
        self._state = state
        self._config_provider = config_provider
        self._repo = repo
        self._work_board = h.work_board
        self._artifacts = h.artifacts
        self._audit = h.audit
        self._semantic_grader = h.semantic_grader
        self._sandbox_health_fn = h.sandbox_health_fn
        self._active_pauses_fn = h.active_pauses_fn
        self._connector_req_ro_fn = h.connector_requires_explicit_read_only_fn
        self._clock: Clock = h.clock or SystemClock()
        self._ids: IdGenerator = h.ids or UuidIdGenerator()

    def _load_prior_report(self) -> tuple[str | None, JsonObject | None]:
        if self._artifacts is None:
            return None, None
        cov = CoverageAccumulator()
        rows = list(self._artifacts.list_artifacts(kind="report", limit=_PRIOR_REPORT_LIST_LIMIT))
        cov.observe_bounded_query(
            "prior_readiness_reports", returned=len(rows), limit=_PRIOR_REPORT_LIST_LIMIT
        )
        for rec in rows:
            try:
                meta = parse_json_object(rec.metadata_json or "{}", strict=True)
            except ValueError:
                continue
            if meta.get("report_type") != "company_readiness":
                continue
            blob_path = self._artifacts.blob_path_for(rec.sha256)
            if not blob_path.is_file():
                continue
            try:
                loaded = parse_json_object(blob_path.read_text(encoding="utf-8"), strict=True)
            except OSError, ValueError:
                continue
            return rec.artifact_id, loaded
        return None, None

    def _apply_semantic_grader(
        self,
        checks: list[ReadinessCheckResult],
        *,
        ctx: ReadinessProbeContext,
        prior_report: JsonMapping | None,
    ) -> list[ReadinessCheckResult]:
        if self._semantic_grader is None:
            return checks
        semantic_checks = [c for c in checks if c.mode == "semantic"]
        if not semantic_checks:
            return checks
        try:
            graded = self._semantic_grader.grade(
                checks=semantic_checks,
                context=_build_grader_context(ctx),
                prior_report=prior_report,
            )
        except _SEMANTIC_GRADER_ERRORS as exc:
            _log.warning("readiness_semantic_grader_failed", error=str(exc))
            return checks
        out: list[ReadinessCheckResult] = []
        for chk in checks:
            if chk.mode == "semantic" and chk.check_id in graded:
                status, detail = graded[chk.check_id]
                if status in {"passed", "failed", "skipped"}:
                    out.append(replace(chk, status=status, detail=scrub_text(str(detail))[:300]))
                    continue
            out.append(chk)
        return out

    def evaluate(
        self,
        *,
        include_custom: bool = True,
        persist_report: bool = False,
        actor_id: str = "system",
        proposed_connectors: Sequence[ConnectorRecord] = (),
        proposed_config: RuntimeConfig | None = None,
    ) -> CompanyReadinessReport:
        """Run deterministic ($0) + optional prior-grounded semantic Readiness evaluation."""
        now_ns = self._clock.now_ns()
        cfg = proposed_config if proposed_config is not None else self._config_provider()
        ctx = collect_probe_context(
            state=self._state,
            config=cfg,
            repo=self._repo,
            now_ns=now_ns,
            sandbox_health_fn=self._sandbox_health_fn,
            active_pauses_fn=self._active_pauses_fn,
            proposed_connectors=proposed_connectors,
            connector_requires_explicit_read_only_fn=self._connector_req_ro_fn,
        )
        prior_id, prior_report = (
            self._load_prior_report() if self._semantic_grader is not None else (None, None)
        )
        core_checks = [
            *evaluate_deterministic_checks(ctx),
            *build_semantic_check_templates(),
        ]
        core_checks = self._apply_semantic_grader(core_checks, ctx=ctx, prior_report=prior_report)
        custom_checks = evaluate_custom_criteria(ctx, repo=self._repo) if include_custom else []
        if custom_checks and self._semantic_grader is not None:
            custom_checks = self._apply_semantic_grader(
                custom_checks, ctx=ctx, prior_report=prior_report
            )

        level, overall, pillars, levels = compute_maturity_summaries(core_checks)
        report = CompanyReadinessReport(
            level=level,
            level_label=LEVEL_LABELS[level],
            overall_score=overall,
            live_gate_ready=(level == "L5"),
            evaluated_at_ns=now_ns,
            pillars=pillars,
            levels=levels,
            checks=tuple(core_checks),
            custom_criteria=tuple(custom_checks),
            custom_summary=_summarize_custom(custom_checks),
            coverage=ctx.coverage,
            prior_report_artifact_id=prior_id,
        )
        if persist_report and self._artifacts is not None:
            payload = dump_json(report.to_dict(), ensure_ascii=False).encode()
            art = self._artifacts.store_blob(
                payload,
                kind="report",
                title=f"Company Readiness {report.level} ({report.level_label})",
                created_by=actor_id,
                media_type="application/json",
                metadata={
                    "report_type": "company_readiness",
                    "level": report.level,
                    "overall_score": report.overall_score,
                },
            )
            report = replace(report, report_artifact_id=art.artifact_id)
        return report

    async def _create_or_dedupe_fix_work(
        self,
        *,
        target: ReadinessCheckResult,
        desc: str,
        actor_id: str,
        assignee_id: str | None,
    ) -> tuple[WorkItemRecord, bool]:
        if self._work_board is None:
            raise PreconditionFailedError("WorkBoardService is not configured for assign_fix.")
        base_key = f"readiness-fix:{target.check_id}"
        for gen in range(1, 1001):
            idem_key = base_key if gen == 1 else f"{base_key}:r{gen}"
            cand, deduped = await self._work_board.create_item(
                CreateWorkInput(
                    title=f"Readiness fix ({target.level}): {target.title}"[:160],
                    description=desc,
                    priority=1 if target.severity == "danger" else 2,
                    created_by=actor_id,
                    assignee_id=assignee_id,
                    idempotency_key=idem_key,
                )
            )
            if not deduped or cand.status not in {"done", "cancelled"}:
                return cand, deduped
        return await self._work_board.create_item(
            CreateWorkInput(
                title=f"Readiness fix ({target.level}): {target.title}"[:160],
                description=desc,
                priority=1 if target.severity == "danger" else 2,
                created_by=actor_id,
                assignee_id=assignee_id,
                idempotency_key=f"{base_key}:{self._ids.new_id('fix')}",
            )
        )

    async def assign_readiness_fix(
        self,
        check_id: str,
        *,
        actor_id: str = "board:owner",
        assignee_id: str | None = None,
    ) -> ReadinessFixAssignment:
        """Create an idempotent active remediation WorkItem for a currently failing check."""
        if self._work_board is None:
            raise PreconditionFailedError("WorkBoardService is not configured for assign_fix.")
        clean_id = check_id.strip()
        if not clean_id:
            raise ValidationFailedError("Field 'check_id' must be non-empty.")
        report = self.evaluate(include_custom=True, persist_report=False, actor_id=actor_id)
        all_checks = (*report.checks, *report.custom_criteria)
        target = next((c for c in all_checks if c.check_id == clean_id), None)
        if target is None:
            raise NotFoundError(f"Readiness check '{clean_id}' not found.")
        if target.status != "failed":
            raise PreconditionFailedError(
                f"Readiness check '{clean_id}' is currently '{target.status}', not 'failed'."
            )
        resolved_assignee: str | None = None
        if assignee_id and assignee_id.strip():
            resolved_assignee = normalize_agent_id(assignee_id)
        else:
            exec_id = resolve_executive_from_provider(self._config_provider)
            with self._state.begin_read() as ro:
                ag = ro.agents.get(exec_id)
            if ag is not None and ag.status == "active":
                resolved_assignee = exec_id
        desc = (
            f"Remediate failing Company Readiness check `{target.check_id}` "
            f"(pillar={target.pillar_id}, level={target.level}, severity={target.severity}).\n"
            f"- Current finding: {target.detail}\n"
            f"- Target path: {target.target_path or 'runtime/config'}\n"
            f"- Action: {target.remediation_prompt or target.title}"
        )
        work, deduped = await self._create_or_dedupe_fix_work(
            target=target,
            desc=desc,
            actor_id=actor_id,
            assignee_id=resolved_assignee,
        )
        if self._audit is not None:
            self._audit.record(
                AuditEventInput(
                    actor_id=actor_id,
                    action="readiness.assign_fix",
                    resource=f"readiness:{target.check_id}",
                    outcome="allowed",
                    reason_code="readiness_fix_assigned",
                    metadata={
                        "work_id": work.work_id,
                        "deduplicated": deduped,
                        "assignee_id": work.assignee_id,
                    },
                )
            )
        return {
            "check_id": target.check_id,
            "work_id": work.work_id,
            "title": work.title,
            "status": work.status,
            "assignee_id": work.assignee_id,
            "deduplicated": deduped,
        }

    def _enforce_l5_gate(self, spec: _L5GateSpec) -> None:
        report = self.evaluate(
            include_custom=False,
            persist_report=False,
            proposed_connectors=spec.proposed_connectors,
            proposed_config=spec.proposed_config,
        )
        if report.level == "L5":
            return
        failing_ids = [c.check_id for c in report.checks if c.status == "failed"]
        if not spec.override_readiness_gate:
            raise PreconditionFailedError(
                f"Cannot {spec.subject_label} at Readiness {report.level} ({report.level_label}); "
                "Readiness L5 (Live-Ready) is required. "
                f"Failing checks: {', '.join(failing_ids[:8])}.",
                hint=(
                    "Resolve failing Readiness checks to reach L5, or submit an explicit Board "
                    "request with override_readiness_gate=true and override_reason."
                ),
            )
        cfg = self._config_provider()
        actor_id = spec.actor_id
        if not actor_id or not is_board_actor(actor_id, cfg):
            raise PolicyDeniedError(
                f"Actor '{actor_id or 'unknown'}' is not authorized to override the "
                "Readiness L5 gate.",
                hint="Only an authorized Board principal may supply override_readiness_gate=true.",
            )
        clean_reason = scrub_text((spec.override_reason or "").strip())
        if len(clean_reason) < _MIN_OVERRIDE_REASON_LEN:
            raise ValidationFailedError(
                "Overriding the Readiness L5 gate requires a non-empty "
                f"'override_reason' (at least {_MIN_OVERRIDE_REASON_LEN} characters)."
            )
        now_ns = self._clock.now_ns()
        meta: JsonObject = {
            "readiness_level": report.level,
            "override_reason": clean_reason,
            "failing_check_ids": failing_ids,
        }
        with self._state.begin_write() as uow:
            if self._audit is not None:
                self._audit.record_in_uow(
                    uow,
                    AuditEventInput(
                        actor_id=actor_id,
                        action=spec.audit_action,
                        resource=spec.resource,
                        outcome="allowed",
                        reason_code="readiness_l5_override",
                        metadata=meta,
                    ),
                    now_ns=now_ns,
                )
            else:
                uow.audit.append(
                    AuditLogRecord(
                        audit_id=self._ids.new_id("aud"),
                        occurred_at_ns=now_ns,
                        actor_id=actor_id,
                        shift_id=None,
                        action=spec.audit_action,
                        resource=spec.resource,
                        outcome="allowed",
                        reason_code="readiness_l5_override",
                        trace_id="",
                        metadata_redacted_json=dump_json(meta, ensure_ascii=False),
                    )
                )
            uow.signals.upsert_active(
                OperationalSignalRecord(
                    signal_id=self._ids.new_id("sig"),
                    category="readiness",
                    severity="warning",
                    dedupe_key=spec.dedupe_key,
                    resource_ref=spec.resource,
                    status="open",
                    summary=(
                        f"Board ({actor_id}) overrode Readiness L5 gate to {spec.subject_label} "
                        f"at {report.level}: {clean_reason}"
                    ),
                    details_json=dump_json(meta, ensure_ascii=False),
                    detected_at_ns=now_ns,
                    updated_at_ns=now_ns,
                )
            )
            uow.commit()

    def enforce_authoritative_connector_gate(
        self,
        *,
        connector_name: str,
        target_ledger_authority: str,
        **opts: Unpack[AuthoritativeConnectorGateOptions],
    ) -> None:
        """Fail closed (409) on ledger_authority='authoritative' below L5 unless Board overrides."""
        previous_ledger_authority = opts.get("previous_ledger_authority")
        if (
            target_ledger_authority != "authoritative"
            or previous_ledger_authority == "authoritative"
        ):
            return
        proposed_connector = opts.get("proposed_connector")
        self._enforce_l5_gate(
            _L5GateSpec(
                subject_label=(
                    f"promote connector '{connector_name}' to ledger_authority='authoritative'"
                ),
                audit_action="connector.authoritative_readiness_override",
                resource=f"connector:{connector_name}",
                dedupe_key=f"readiness:authoritative_override:{connector_name}",
                proposed_connectors=(
                    (proposed_connector,) if proposed_connector is not None else ()
                ),
                override_readiness_gate=opts.get("override_readiness_gate", False),
                override_reason=opts.get("override_reason"),
                actor_id=opts.get("actor_id"),
            )
        )

    def enforce_autonomous_effect_policy_gate(
        self,
        *,
        previous_policy: Mapping[str, str],
        proposed_policy: Mapping[str, str],
        **opts: Unpack[EffectPolicyGateOptions],
    ) -> None:
        """Fail closed (409) when lifting external_commit/financial_commit to 'allow' below L5."""
        elevated = [
            key
            for key in ("external_commit", "financial_commit")
            if proposed_policy.get(key) == "allow" and previous_policy.get(key) != "allow"
        ]
        if not elevated:
            return
        elevated_desc = ", ".join(f"{k}=allow" for k in elevated)
        label = f"enable autonomous external_effect_policy ({elevated_desc})"
        self._enforce_l5_gate(
            _L5GateSpec(
                subject_label=label,
                audit_action="config.effect_policy_readiness_override",
                resource="config:company.external_effect_policy",
                dedupe_key="readiness:effect_policy_override:company",
                proposed_config=opts.get("proposed_config"),
                override_readiness_gate=opts.get("override_readiness_gate", False),
                override_reason=opts.get("override_reason"),
                actor_id=opts.get("actor_id"),
            )
        )


__all__ = [
    "LEVEL_UNLOCK_THRESHOLD",
    "CompanyReadinessReport",
    "ReadinessCustomSummary",
    "ReadinessLevelSummary",
    "ReadinessPillarSummary",
    "ReadinessSemanticGrader",
    "ReadinessService",
    "ReadinessServiceHooks",
    "compute_maturity_summaries",
]
