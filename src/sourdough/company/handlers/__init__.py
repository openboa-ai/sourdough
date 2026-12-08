"""Focused domain action handler catalog assembling all 25 Core Company OS actions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sourdough.company.access import PolicyService
from sourdough.company.agents import AgentService
from sourdough.company.collab import PublishCoordinator, WorkBoardService
from sourdough.company.handlers.common import ActionSpec, paginate_items
from sourdough.company.handlers.company import build_company_actions
from sourdough.company.handlers.finance import build_finance_and_oversight_actions
from sourdough.company.handlers.governance import build_governance_actions
from sourdough.company.handlers.scheduling import build_scheduling_actions
from sourdough.company.handlers.work import build_work_actions
from sourdough.company.ledger import LedgerService
from sourdough.company.pause import OperationalPauseService
from sourdough.company.scheduler import TimerScheduler
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.types import Clock, IdGenerator


@dataclass(frozen=True, slots=True)
class CoreCatalogDeps:
    """Bounded-context services wired into the 25-action Core catalog."""

    state: StateStore
    config_provider: Callable[[], RuntimeConfig]
    repo: RepoStore
    pause: OperationalPauseService
    policies: PolicyService
    agents: AgentService
    work_board: WorkBoardService
    timers: TimerScheduler
    ledger: LedgerService | None = None
    publish_coordinator: PublishCoordinator | None = None
    transport: EventTransport | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


def build_core_action_catalog(deps: CoreCatalogDeps) -> dict[str, ActionSpec]:
    """Assemble the exact 25 workflow-consolidated Core actions (ADR-24, ADR-41)."""
    specs: list[ActionSpec] = [
        *build_work_actions(deps.work_board),
        *build_scheduling_actions(
            state=deps.state, timers=deps.timers, clock=deps.clock, ids=deps.ids
        ),
        *build_governance_actions(
            state=deps.state,
            agents=deps.agents,
            policies=deps.policies,
            transport=deps.transport,
            clock=deps.clock,
            ids=deps.ids,
        ),
        *build_finance_and_oversight_actions(
            state=deps.state,
            ledger=deps.ledger,
            transport=deps.transport,
            clock=deps.clock,
            ids=deps.ids,
        ),
        *build_company_actions(
            state=deps.state,
            config_provider=deps.config_provider,
            repo=deps.repo,
            pause=deps.pause,
            publish_coordinator=deps.publish_coordinator
            or PublishCoordinator(
                state=deps.state,
                config_provider=deps.config_provider,
                repo=deps.repo,
                work_board=deps.work_board,
                transport=deps.transport,
                clock=deps.clock,
            ),
            clock=deps.clock,
        ),
    ]
    return {spec.descriptor.name: spec for spec in specs}


__all__ = ["ActionSpec", "CoreCatalogDeps", "build_core_action_catalog", "paginate_items"]
