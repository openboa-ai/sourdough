"""Board :8080 production operations facade (overview, recovery, approvals, validation, views)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from sourdough.company.admin.oauth import ConnectorOAuthService
from sourdough.company.admin.overview import BoardOverviewDeps, BoardOverviewReadModel
from sourdough.company.admin.recovery import BoardRecoveryDeps, BoardRecoveryOps
from sourdough.company.connectors import AppViewRegistry, AppViewRegistryDeps, ConnectorService
from sourdough.company.governance import (
    ApprovalService,
    AuditService,
    OperationalPauseService,
    serialize_approval_record,
)
from sourdough.company.intelligence import (
    CompanyReadinessReport,
    ReadinessService,
    ReadinessServiceHooks,
    SignalService,
    SignalServiceHooks,
    serialize_signal_record,
)
from sourdough.company.work import PublishCoordinator, WorkBoardService, WorkValidationService
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.admin import (
    ApprovalDecideDto,
    ApprovalItemDto,
    ApprovalListDto,
    AppViewListDto,
    AppViewRenderDto,
    AssignReadinessFixDto,
    BoardAckDto,
    BoardDigestDto,
    BoardOverviewDto,
    BriefingListDto,
    CompanyReadinessDto,
    ConnectorPatchDto,
    InboxActionDto,
    InboxListDto,
    OAuthCallbackDto,
    OAuthStartDto,
    OperationalSignalDto,
    OperationalSignalListDto,
    OutboxResolveDto,
    ReadinessCheckDto,
    ReadinessCustomSummaryDto,
    ReadinessLevelSummaryDto,
    ReadinessPillarDto,
    RepoBranchesDto,
    WorkApprovalDto,
    WorkValidationAssertionDto,
    WorkValidationDto,
)
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    ApprovalRequestRecord,
    ApprovalStatus,
    OperationalSignalRecord,
    SignalCategory,
    SignalSeverity,
    SignalStatus,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError
from sourdough.foundation.json_codec import JsonMapping


@dataclass(frozen=True, slots=True)
class AdminProductionDeps:
    """Dependencies injected into CompanyAdminProductionOps."""

    state: StateStore
    repo: RepoStore
    config_mgr: ConfigManager
    pause: OperationalPauseService
    work_board: WorkBoardService
    connectors: ConnectorService
    publish_coordinator: PublishCoordinator | None = None
    transport: EventTransport | None = None
    audit: AuditService | None = None
    alerts_provider: Callable[[], Sequence[JsonMapping]] | None = None
    budget_status_provider: Callable[[], JsonMapping | None] | None = None
    approvals: ApprovalService | None = None
    validation: WorkValidationService | None = None
    readiness: ReadinessService | None = None
    signals: SignalService | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


def _approval_to_dto(rec: ApprovalRequestRecord) -> ApprovalItemDto:
    return ApprovalItemDto(**serialize_approval_record(rec))


def _signal_to_dto(rec: OperationalSignalRecord) -> OperationalSignalDto:
    return OperationalSignalDto(**serialize_signal_record(rec))


def _readiness_to_dto(report: CompanyReadinessReport) -> CompanyReadinessDto:
    return CompanyReadinessDto(
        level=report.level,
        level_label=report.level_label,
        overall_score=report.overall_score,
        live_gate_ready=report.live_gate_ready,
        evaluated_at_ns=report.evaluated_at_ns,
        pillars=tuple(
            ReadinessPillarDto(
                pillar_id=p.pillar_id,
                title=p.title,
                passed=p.passed,
                failed=p.failed,
                skipped=p.skipped,
                score=p.score,
            )
            for p in report.pillars
        ),
        levels=tuple(
            ReadinessLevelSummaryDto(
                level=lv.level,
                label=lv.label,
                passed=lv.passed,
                failed=lv.failed,
                skipped=lv.skipped,
                danger_failures=lv.danger_failures,
                score=lv.score,
                unlocked=lv.unlocked,
            )
            for lv in report.levels
        ),
        checks=tuple(
            ReadinessCheckDto(
                check_id=c.check_id,
                pillar_id=c.pillar_id,
                level=c.level,
                scope=c.scope,
                mode=c.mode,
                status=c.status,
                severity=c.severity,
                title=c.title,
                detail=c.detail,
                target_path=c.target_path,
                remediation_prompt=c.remediation_prompt,
            )
            for c in report.checks
        ),
        custom_criteria=tuple(
            ReadinessCheckDto(
                check_id=c.check_id,
                pillar_id=c.pillar_id,
                level=c.level,
                scope=c.scope,
                mode=c.mode,
                status=c.status,
                severity=c.severity,
                title=c.title,
                detail=c.detail,
                target_path=c.target_path,
                remediation_prompt=c.remediation_prompt,
            )
            for c in report.custom_criteria
        ),
        custom_summary=ReadinessCustomSummaryDto(
            total=report.custom_summary.total,
            passed=report.custom_summary.passed,
            failed=report.custom_summary.failed,
            skipped=report.custom_summary.skipped,
            score=report.custom_summary.score,
        ),
        coverage=dict(report.coverage),
        report_artifact_id=report.report_artifact_id,
        prior_report_artifact_id=report.prior_report_artifact_id,
    )


class CompanyAdminProductionOps:
    """Implements AdminProductionHandler by composing overview, recovery, approvals & validation."""

    def __init__(self, deps: AdminProductionDeps) -> None:
        self._approvals = deps.approvals
        self._validation = deps.validation
        self._readiness: ReadinessService = deps.readiness or ReadinessService(
            state=deps.state,
            config_provider=deps.config_mgr.current_config,
            repo=deps.repo,
            hooks=ReadinessServiceHooks(
                work_board=deps.work_board,
                audit=deps.audit,
                active_pauses_fn=lambda: tuple(sorted(deps.pause.list_active().keys())),
                clock=deps.clock,
                ids=deps.ids,
            ),
        )
        self._signals: SignalService = deps.signals or SignalService(
            state=deps.state,
            hooks=SignalServiceHooks(
                work_board=deps.work_board,
                config_provider=deps.config_mgr.current_config,
                audit=deps.audit,
                transport=deps.transport,
                clock=deps.clock,
                ids=deps.ids,
            ),
        )
        self._overview = BoardOverviewReadModel(
            BoardOverviewDeps(
                state=deps.state,
                repo=deps.repo,
                config_mgr=deps.config_mgr,
                pause=deps.pause,
                audit=deps.audit,
                alerts_provider=deps.alerts_provider,
                budget_status_provider=deps.budget_status_provider,
                clock=deps.clock,
            )
        )
        self._recovery = BoardRecoveryOps(
            BoardRecoveryDeps(
                state=deps.state,
                repo=deps.repo,
                config_mgr=deps.config_mgr,
                work_board=deps.work_board,
                connectors=deps.connectors,
                publish_coordinator=deps.publish_coordinator,
                transport=deps.transport,
                audit=deps.audit,
                clock=deps.clock,
                ids=deps.ids,
            )
        )
        self._oauth = ConnectorOAuthService(
            connectors=deps.connectors,
            audit=deps.audit,
            clock=deps.clock,
            state_dir=deps.config_mgr.config_path.parent / "state" / "oauth_pkce",
        )
        self._app_views: AppViewRegistry = deps.connectors.app_views or AppViewRegistry(
            AppViewRegistryDeps(
                repo=deps.repo,
                state=deps.state,
                config_provider=deps.config_mgr.current_config,
                get_connector=deps.connectors.get_connector,
                fetch_connector_view=deps.connectors.fetch_view,
                pause_guard=deps.pause,
                budget_status_provider=deps.budget_status_provider,
                clock=deps.clock,
            )
        )

    async def get_overview(self) -> BoardOverviewDto:
        return await self._overview.get_overview()

    async def get_digest(self, *, since_ns: int | None = None) -> BoardDigestDto:
        return await self._overview.get_digest(since_ns=since_ns)

    async def ack_board_visit(
        self, *, ack_at_ns: int | None = None, actor_id: str = "board:owner"
    ) -> BoardAckDto:
        return await self._overview.ack_board_visit(ack_at_ns=ack_at_ns, actor_id=actor_id)

    async def approve_work(
        self,
        work_id: str,
        *,
        expected_version: int,
        title: str = "",
        actor_id: str = "board:owner",
    ) -> WorkApprovalDto:
        return await self._recovery.approve_work(
            work_id, expected_version=expected_version, title=title, actor_id=actor_id
        )

    async def list_repo_branches(self, *, prefix: str = "") -> RepoBranchesDto:
        return await self._overview.list_repo_branches(prefix=prefix)

    async def list_briefings(
        self, *, cursor: str | None = None, limit: int = 20, since_ns: int | None = None
    ) -> BriefingListDto:
        return await self._overview.list_briefings(cursor=cursor, limit=limit, since_ns=since_ns)

    async def list_inbox(
        self, *, agent_id: str | None = None, state: str | None = None, limit: int = 100
    ) -> InboxListDto:
        return await self._recovery.list_inbox(agent_id=agent_id, state=state, limit=limit)

    async def retry_inbox(self, item_id: str, *, actor_id: str = "board:owner") -> InboxActionDto:
        return await self._recovery.retry_inbox(item_id, actor_id=actor_id)

    async def cancel_inbox(self, item_id: str, *, actor_id: str = "board:owner") -> InboxActionDto:
        return await self._recovery.cancel_inbox(item_id, actor_id=actor_id)

    async def resolve_outbox(
        self,
        outbox_id: str,
        *,
        outcome: str,
        reason: str = "",
        actor_id: str = "board:owner",
    ) -> OutboxResolveDto:
        return await self._recovery.resolve_outbox(
            outbox_id, outcome=outcome, reason=reason, actor_id=actor_id
        )

    async def patch_connector(
        self, name: str, payload: JsonMapping, *, actor_id: str = "board:owner"
    ) -> ConnectorPatchDto:
        return await self._recovery.patch_connector(name, payload, actor_id=actor_id)

    async def start_connector_oauth(
        self, name: str, *, redirect_uri: str | None = None
    ) -> OAuthStartDto:
        return await self._oauth.start_oauth(name, redirect_uri=redirect_uri)

    async def callback_connector_oauth(
        self,
        name: str | None,
        *,
        code: str,
        state: str,
        redirect_uri: str | None = None,
        actor_id: str = "board:owner",
    ) -> OAuthCallbackDto:
        return await self._oauth.finish_callback(
            name, code=code, state_param=state, redirect_uri=redirect_uri, actor_id=actor_id
        )

    async def list_app_views(self) -> AppViewListDto:
        return self._app_views.list_views()

    async def render_app_view(
        self,
        view_id: str,
        *,
        actor_id: str = "board:owner",
        refresh: bool = False,
    ) -> AppViewRenderDto:
        return await self._app_views.render_view(view_id, actor_id=actor_id, refresh=refresh)

    async def list_approvals(
        self,
        *,
        status: str | None = None,
        requester_id: str | None = None,
        work_id: str | None = None,
        limit: int = 100,
        actor_id: str = "board:owner",
    ) -> ApprovalListDto:
        if self._approvals is None:
            raise PreconditionFailedError("ApprovalService is not configured.")
        eff_status: ApprovalStatus | None = None
        if status:
            if status not in {"pending", "approved", "rejected", "expired", "executed", "failed"}:
                raise ValidationFailedError(f"Invalid approval status '{status}'.")
            eff_status = status  # type: ignore[assignment]
        rows = self._approvals.list_approvals(
            actor_id=actor_id,
            status=eff_status,
            requester_id=requester_id,
            work_id=work_id,
            limit=limit,
        )
        return ApprovalListDto(items=tuple(_approval_to_dto(r) for r in rows))

    async def decide_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        note: str = "",
        actor_id: str = "board:owner",
    ) -> ApprovalDecideDto:
        if self._approvals is None:
            raise PreconditionFailedError("ApprovalService is not configured.")
        if decision not in {"approve", "reject"}:
            raise ValidationFailedError("Decision must be 'approve' or 'reject'.")
        dec_lit: Literal["approve", "reject"] = decision  # type: ignore[assignment]
        res = await self._approvals.decide_approval(
            approval_id, decision=dec_lit, actor_id=actor_id, note=note
        )
        return ApprovalDecideDto(
            approval=_approval_to_dto(res.record),
            execution_result=res.execution_result,
            execution_error=res.execution_error,
        )

    async def validate_work(
        self,
        work_id: str,
        *,
        dry_run: bool = False,
        actor_id: str = "board:owner",
    ) -> WorkValidationDto:
        if self._validation is None:
            raise PreconditionFailedError("WorkValidationService is not configured.")
        res = await self._validation.validate_work(work_id, actor_id=actor_id, dry_run=dry_run)
        return WorkValidationDto(
            work_id=res.work_id,
            passed=res.passed,
            validation_status=res.validation_status or ("passed" if res.passed else "failed"),
            spec_sha256=res.spec_sha256,
            commit_sha=res.commit_sha,
            entry_id=res.entry_id,
            dry_run=res.dry_run,
            results=tuple(
                WorkValidationAssertionDto(
                    kind=r.kind, passed=r.passed, summary=r.summary, details=dict(r.details)
                )
                for r in res.results
            ),
        )

    async def get_readiness(
        self,
        *,
        include_custom: bool = True,
        persist_report: bool = False,
        actor_id: str = "board:owner",
    ) -> CompanyReadinessDto:
        report = self._readiness.evaluate(
            include_custom=include_custom,
            persist_report=persist_report,
            actor_id=actor_id,
        )
        return _readiness_to_dto(report)

    async def assign_readiness_fix(
        self,
        *,
        check_id: str,
        assignee_id: str | None = None,
        actor_id: str = "board:owner",
    ) -> AssignReadinessFixDto:
        res = await self._readiness.assign_readiness_fix(
            check_id, actor_id=actor_id, assignee_id=assignee_id
        )
        return AssignReadinessFixDto(
            check_id=str(res["check_id"]),
            work_id=str(res["work_id"]),
            title=str(res["title"]),
            status=str(res["status"]),
            assignee_id=res.get("assignee_id"),
            deduplicated=bool(res.get("deduplicated", False)),
        )

    async def list_signals(
        self,
        *,
        status: str | None = None,
        category: str | None = None,
        severity: str | None = None,
        limit: int = 100,
    ) -> OperationalSignalListDto:
        eff_status: SignalStatus | None = None
        if status:
            if status not in {"open", "acked", "resolved"}:
                raise ValidationFailedError(f"Invalid signal status '{status}'.")
            eff_status = status  # type: ignore[assignment]
        eff_cat: SignalCategory | None = None
        if category:
            if category not in {"alert", "readiness", "budget", "connector", "friction", "delight"}:
                raise ValidationFailedError(f"Invalid signal category '{category}'.")
            eff_cat = category  # type: ignore[assignment]
        eff_sev: SignalSeverity | None = None
        if severity:
            if severity not in {"info", "warning", "danger"}:
                raise ValidationFailedError(f"Invalid signal severity '{severity}'.")
            eff_sev = severity  # type: ignore[assignment]
        rows, coverage = self._signals.list_signals(
            status=eff_status, category=eff_cat, severity=eff_sev, limit=limit
        )
        return OperationalSignalListDto(
            items=tuple(_signal_to_dto(r) for r in rows),
            coverage=coverage,
        )

    async def ack_signal(
        self, signal_id: str, *, actor_id: str = "board:owner"
    ) -> OperationalSignalDto:
        return _signal_to_dto(self._signals.ack_signal(signal_id, actor_id=actor_id))

    async def resolve_signal(
        self, signal_id: str, *, note: str = "", actor_id: str = "board:owner"
    ) -> OperationalSignalDto:
        return _signal_to_dto(self._signals.resolve_signal(signal_id, actor_id=actor_id, note=note))


__all__ = ["AdminProductionDeps", "CompanyAdminProductionOps"]
