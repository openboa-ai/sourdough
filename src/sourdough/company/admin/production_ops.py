"""Production :8080 facade composing BoardOverviewReadModel, BoardRecoveryOps & ConnectorOAuth."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sourdough.company.admin.board_overview import (
    BoardOverviewDeps,
    BoardOverviewReadModel,
    is_board_escalated_work,
)
from sourdough.company.admin.board_recovery import BoardRecoveryDeps, BoardRecoveryOps
from sourdough.company.admin.connector_oauth import ConnectorOAuthService
from sourdough.company.audit import AuditService
from sourdough.company.collab import PublishCoordinator, WorkBoardService
from sourdough.company.connectors import ConnectorService
from sourdough.company.pause import OperationalPauseService
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.admin import (
    BoardAckDto,
    BoardDigestDto,
    BoardOverviewDto,
    BriefingListDto,
    ConnectorPatchDto,
    InboxActionDto,
    InboxListDto,
    OAuthCallbackDto,
    OAuthStartDto,
    OutboxResolveDto,
    RepoBranchesDto,
    WorkApprovalDto,
)
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.types import Clock, IdGenerator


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
    alerts_provider: Callable[[], Sequence[Mapping[str, Any]]] | None = None
    budget_status_provider: Callable[[], Mapping[str, Any] | None] | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


class CompanyAdminProductionOps:
    """Implements AdminProductionHandler by composing 3 focused domain services (REQ-REF-15)."""

    def __init__(self, deps: AdminProductionDeps) -> None:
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
        self, name: str, payload: Mapping[str, Any], *, actor_id: str = "board:owner"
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


__all__ = [
    "AdminProductionDeps",
    "BoardOverviewReadModel",
    "BoardRecoveryOps",
    "CompanyAdminProductionOps",
    "ConnectorOAuthService",
    "is_board_escalated_work",
]
