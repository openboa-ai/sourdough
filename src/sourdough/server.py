"""Tier 2 Composition Root wiring all Tier 1 packages and DualListenerServer (sourdough-server)."""

from __future__ import annotations

import asyncio
import inspect
import os
import pathlib
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

import httpx

from sourdough.agent.adapters.acp import AcpAdapter
from sourdough.agent.consolidation import ConsolidationPlanner
from sourdough.agent.runner import AgentShiftRunner, ShiftRunnerHooks
from sourdough.agent.sessions import JsonlSessionStore
from sourdough.company import (
    ActionGateway,
    ActionGatewayHooks,
    ActionSpec,
    AdminEventHub,
    AgentService,
    AgentServiceHooks,
    ApprovalService,
    ApprovalServiceHooks,
    ArtifactService,
    AuditService,
    CompanyDeliveryBudget,
    CompanyDispatcher,
    ConnectorService,
    ConnectorServiceHooks,
    ControlPlaneOrchestrator,
    CoreCatalogDeps,
    DispatcherHooks,
    EventRouter,
    EventRouterHooks,
    HealthWatchdog,
    InboxCoordinator,
    LedgerService,
    OperationalPauseService,
    OrchestratorDeps,
    PauseHooks,
    PolicyService,
    PolicyServiceHooks,
    PublishCoordinator,
    ReadinessService,
    SessionLifecycleTracker,
    SignalService,
    TimerScheduler,
    WatchdogConfig,
    WorkBoardHooks,
    WorkBoardService,
    WorkValidationDeps,
    WorkValidationService,
    build_core_action_catalog,
    build_shift_budget_notice,
    import_legacy_board_ack,
)
from sourdough.company.connectors.plugin_loader import (
    LoadedConnectorPlugins,
    discover_connector_plugins,
    resolve_manifest_dirs,
)
from sourdough.composition import (
    AdminStackInput,
    IntelligenceBuildInput,
    LlmProxyBuildInput,
    RuntimeGuardsInput,
    build_active_alerts_provider,
    build_admin_stack,
    build_intelligence_services,
    build_llm_proxy,
    build_runtime_guards,
    generate_run_token,
    git_pull_adapter,
    git_push_adapter,
    init_ports,
    make_shift_action_observer,
    make_turn_usage_observer,
    resolve_admin_security,
)
from sourdough.foundation.config import ConfigManager
from sourdough.foundation.contracts.admin import BackendPortHealthDto
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.proxy import ActionCallRequest
from sourdough.foundation.contracts.repos import BranchVerifier, RepoStore
from sourdough.foundation.contracts.sandbox import SandboxRuntime
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.contracts.state_models import ConnectorRecord
from sourdough.foundation.errors import NotFoundError, SourdoughError
from sourdough.foundation.storage import SqlStateStore
from sourdough.foundation.telemetry import get_logger
from sourdough.runtime.proxy import (
    AdminIngressDeps,
    DualListenerServer,
    GitPushTracker,
    SandboxProxyDeps,
    ShiftTokenRegistry,
    ShiftUsageTracker,
    create_admin_ingress_app,
    create_sandbox_proxy_app,
)


@dataclass
class ControlPlaneRuntime:
    """Assembled Control Plane runtime wired strictly at the Composition Root."""

    config_manager: ConfigManager
    state: SqlStateStore
    secrets: SecretStore
    repo: RepoStore
    sandbox: SandboxRuntime
    events: EventTransport
    tokens: ShiftTokenRegistry
    audit: AuditService
    pause: OperationalPauseService
    policies: PolicyService
    agents: AgentService
    work_board: WorkBoardService
    connectors: ConnectorService
    ledger: LedgerService
    artifacts: ArtifactService
    gateway: ActionGateway
    event_router: EventRouter
    timer_scheduler: TimerScheduler
    dispatcher: CompanyDispatcher
    orchestrator: ControlPlaneOrchestrator
    event_hub: AdminEventHub
    server: DualListenerServer
    run_token: str = ""
    approvals: ApprovalService | None = None
    work_validation: WorkValidationService | None = None
    readiness: ReadinessService | None = None
    signals: SignalService | None = None


def _build_governance_and_catalog(
    *,
    deps: CoreCatalogDeps,
    config_mgr: ConfigManager,
    audit: AuditService,
    branch_verifier: BranchVerifier,
    connectors: ConnectorService,
) -> tuple[ApprovalService, WorkValidationService, dict[str, ActionSpec]]:
    """Wire ApprovalService (with local action executor), WorkValidationService & Core catalog."""
    catalog_ref: dict[str, ActionSpec] = {}

    async def _exec_local(
        action: str, args: Mapping[str, Any], approver_id: str, requester_id: str
    ) -> Mapping[str, Any]:
        del requester_id
        spec = catalog_ref.get(action)
        if spec is None:
            raise NotFoundError(f"Approved local action '{action}' is not registered.")
        return await spec.handler(
            ActionCallRequest(actor_id=approver_id, action=action, args=dict(args))
        )

    def _resolve_conn_ctx(
        action: str, args: Mapping[str, Any] | None = None
    ) -> Mapping[str, Any] | None:
        resolved = connectors.resolve_connector_action(action, args=args)
        return resolved[2] if resolved is not None else None

    approvals = ApprovalService(
        state=deps.state,
        policies=deps.policies,
        hooks=ApprovalServiceHooks(
            config_mgr=config_mgr,
            transport=deps.transport,
            audit=audit,
            local_executor=_exec_local,
            autonomous_effect_policy_gate=(
                deps.readiness.enforce_autonomous_effect_policy_gate
                if deps.readiness is not None
                else None
            ),
            resolve_connector_action_context=_resolve_conn_ctx,
        ),
    )
    validation = WorkValidationService(
        WorkValidationDeps(
            state=deps.state,
            config_provider=deps.config_provider,
            repo=deps.repo,
            branch_verifier=branch_verifier,
            connectors=connectors,
            policies=deps.policies,
            pause_guard=deps.pause,
            audit=audit,
        )
    )
    catalog = build_core_action_catalog(replace(deps, approvals=approvals, validation=validation))
    catalog_ref.update(catalog)
    return approvals, validation, catalog


def _make_connector_req_ro_fn(loaded: LoadedConnectorPlugins) -> Callable[[ConnectorRecord], bool]:
    from sourdough.company.connectors.catalog import requires_explicit_read_only_for_record
    from sourdough.company.connectors.composite import CompositeConnectorAdapter

    adapter_map = dict(loaded.adapters)
    if "composite" not in adapter_map and (
        loaded.outbound_drivers or loaded.inbound_drivers or loaded.view_drivers
    ):
        adapter_map["composite"] = CompositeConnectorAdapter(
            outbound_drivers=loaded.outbound_drivers,
            inbound_drivers=loaded.inbound_drivers,
            view_drivers=loaded.view_drivers,
        )
    return lambda rec: requires_explicit_read_only_for_record(adapter_map, rec)


def _build_connectors_service(
    loaded: LoadedConnectorPlugins,
    state: SqlStateStore,
    secrets: SecretStore,
    events: EventTransport,
    hooks: ConnectorServiceHooks,
) -> tuple[ConnectorService, BackendPortHealthDto]:
    if loaded.issues:
        log = get_logger("sourdough.server")
        for issue in loaded.issues:
            log.warning(
                "connector_plugin_load_issue",
                source=issue.source,
                name=issue.name,
                error=issue.error,
            )
    detail = "; ".join(f"{i.source}:{i.name} ({i.error})" for i in loaded.issues) or None
    health = BackendPortHealthDto(
        backend=f"2-tier(adapters={len(loaded.adapters)},presets={len(loaded.presets)})",
        ok=not loaded.issues,
        detail=detail,
    )
    svc = ConnectorService(
        state=state,
        secrets=secrets,
        transport=events,
        adapters=loaded.adapters,
        hooks=replace(
            hooks,
            presets=loaded.presets,
            outbound_drivers=loaded.outbound_drivers,
            inbound_drivers=loaded.inbound_drivers,
            view_drivers=loaded.view_drivers,
        ),
    )
    return svc, health


@dataclass(frozen=True, slots=True)
class _CorePlatformStage:
    """Stage 1 platform primitives wired before domain and proxy assembly."""

    config_mgr: ConfigManager
    state: SqlStateStore
    secrets: SecretStore
    repo: RepoStore
    sandbox: SandboxRuntime
    events: EventTransport
    tokens: ShiftTokenRegistry
    audit: AuditService
    event_hub: AdminEventHub
    sessions: JsonlSessionStore
    context_vm: SessionLifecycleTracker
    pause: OperationalPauseService
    policies: PolicyService


def _init_core_platform(
    data_dir: pathlib.Path,
    *,
    sandbox_override: SandboxRuntime | None,
    require_sandbox_available: bool,
) -> _CorePlatformStage:
    config_mgr, state, secrets, repo, sandbox, events = init_ports(
        data_dir,
        sandbox_override=sandbox_override,
        require_sandbox_available=require_sandbox_available,
    )
    import_legacy_board_ack(state, data_dir)
    tokens = ShiftTokenRegistry()
    audit = AuditService(state)
    event_hub = AdminEventHub(events)
    sessions = JsonlSessionStore(data_dir)
    context_vm = SessionLifecycleTracker(sessions=sessions, data_dir=data_dir)
    pause = OperationalPauseService(
        state_path=data_dir / "state" / "pause_state.json",
        hooks=PauseHooks(
            revoke_all_tokens=tokens.revoke_all,
            revoke_agent_tokens=tokens.revoke_agent,
            audit=audit,
        ),
    )
    policies = PolicyService(
        state=state,
        config_provider=config_mgr.current_config,
        hooks=PolicyServiceHooks(audit=audit),
    )
    return _CorePlatformStage(
        config_mgr=config_mgr,
        state=state,
        secrets=secrets,
        repo=repo,
        sandbox=sandbox,
        events=events,
        tokens=tokens,
        audit=audit,
        event_hub=event_hub,
        sessions=sessions,
        context_vm=context_vm,
        pause=pause,
        policies=policies,
    )


def build_control_plane(
    data_dir: pathlib.Path,
    *,
    sandbox_override: SandboxRuntime | None = None,
    require_sandbox_available: bool = True,
) -> ControlPlaneRuntime:
    """Assemble the complete Sourdough Control Plane via staged constructor injection."""
    # Stage 1: Ports, telemetry, event hub, sessions, context VM, pause, audit & policies.
    core = _init_core_platform(
        data_dir,
        sandbox_override=sandbox_override,
        require_sandbox_available=require_sandbox_available,
    )
    cfg = core.config_mgr.current_config()
    _cfg_provider = core.config_mgr.current_config
    (
        config_mgr,
        state,
        secrets,
        repo,
        sandbox,
        events,
        tokens,
        audit,
        event_hub,
        sessions,
        context_vm,
        pause,
        policies,
    ) = (
        core.config_mgr,
        core.state,
        core.secrets,
        core.repo,
        core.sandbox,
        core.events,
        core.tokens,
        core.audit,
        core.event_hub,
        core.sessions,
        core.context_vm,
        core.pause,
        core.policies,
    )

    # Stage 2: Usage tracker, runtime guards (budget + branch verifier), ledger & LLM proxy.
    usage_tracker = ShiftUsageTracker(on_turn_usage=make_turn_usage_observer(event_hub))
    budget_guard, branch_verifier = build_runtime_guards(
        RuntimeGuardsInput(
            state=state,
            config_mgr=config_mgr,
            pause=pause,
            events=events,
            audit=audit,
            sandbox=sandbox,
            tokens=tokens,
            usage_tracker=usage_tracker,
        )
    )
    ledger = LedgerService(
        state=state,
        config_provider=_cfg_provider,
        on_usage_recorded=lambda aid, usd, tok, ts: budget_guard.record_settled_usage(
            aid, usd_micro=usd, tokens=tok, recorded_at_ns=ts
        ),
    )
    llm_proxy, llm_credentials = build_llm_proxy(
        LlmProxyBuildInput(
            secrets=secrets,
            events=events,
            ledger=ledger,
            cfg_provider=_cfg_provider,
            usage_tracker=usage_tracker,
            budget_guard=budget_guard,
        )
    )

    # Stage 3: Domain services wired with complete immutable dependencies (zero setters).
    destroy_fn = getattr(sandbox, "destroy_agent_sandbox", None)
    agents = AgentService(
        state=state,
        config_provider=_cfg_provider,
        hooks=AgentServiceHooks(
            repo=repo,
            revoke_agent_tokens=tokens.revoke_agent,
            destroy_agent_sandbox=(
                (lambda aid: destroy_fn(_cfg_provider().instance_id, aid))
                if callable(destroy_fn)
                else None
            ),
            audit=audit,
            budget_guard=budget_guard,
        ),
    )
    event_router = EventRouter(
        state=state,
        hooks=EventRouterHooks(config_provider=_cfg_provider, transport=events, audit=audit),
    )
    timer_scheduler = TimerScheduler(state=state, transport=events, pause_guard=pause)
    work_board = WorkBoardService(
        state=state,
        transport=events,
        hooks=WorkBoardHooks(
            config_provider=_cfg_provider,
            repo=repo,
            audit=audit,
            policies=policies,
            on_work_closed=context_vm.mark_work_closed,
        ),
    )
    publish_coordinator = PublishCoordinator(
        state=state,
        config_provider=_cfg_provider,
        repo=repo,
        work_board=work_board,
        transport=events,
        branch_verifier=branch_verifier,
    )
    artifacts = ArtifactService(state=state, data_dir=data_dir)
    loaded_plugins = discover_connector_plugins(manifest_dirs=resolve_manifest_dirs(data_dir))
    readiness, signals = build_intelligence_services(
        IntelligenceBuildInput(
            state=state,
            config_provider=_cfg_provider,
            repo=repo,
            work_board=work_board,
            artifacts=artifacts,
            audit=audit,
            pause=pause,
            sandbox=sandbox,
            transport=events,
            connector_requires_explicit_read_only_fn=_make_connector_req_ro_fn(loaded_plugins),
        )
    )
    connectors, plugin_health = _build_connectors_service(
        loaded_plugins,
        state,
        secrets,
        events,
        ConnectorServiceHooks(
            audit=audit,
            pause_guard=pause,
            policies=policies,
            repo=repo,
            config_provider=_cfg_provider,
            budget_status_provider=budget_guard.snapshot,
            authoritative_readiness_gate=readiness.enforce_authoritative_connector_gate,
        ),
    )
    delivery_budget = CompanyDeliveryBudget(artifacts=artifacts)
    approvals, work_validation, catalog = _build_governance_and_catalog(
        deps=CoreCatalogDeps(
            state=state,
            config_provider=_cfg_provider,
            repo=repo,
            pause=pause,
            policies=policies,
            agents=agents,
            work_board=work_board,
            timers=timer_scheduler,
            ledger=ledger,
            publish_coordinator=publish_coordinator,
            transport=events,
            artifacts=artifacts,
            readiness=readiness,
        ),
        config_mgr=config_mgr,
        audit=audit,
        branch_verifier=branch_verifier,
        connectors=connectors,
    )
    inbox_coordinator = InboxCoordinator(state)
    gateway = ActionGateway(
        catalog=catalog,
        policies=policies,
        pause=pause,
        connector_bridge=connectors,
        fencing_validator=inbox_coordinator.assert_current_fencing,
        hooks=ActionGatewayHooks(
            audit=audit,
            on_shift_action=make_shift_action_observer(event_hub),
            approvals=approvals,
            budget_notice_provider=lambda aid, sid: build_shift_budget_notice(
                state, budget_guard, actor_id=aid, shift_id=sid, emit_signal=True
            ),
        ),
    )

    # Stage 4: Shift runner, dispatcher, orchestrator, admin stacks & dual-listener server.
    git_push_tracker = GitPushTracker()
    runner = AgentShiftRunner(
        sandbox=sandbox,
        adapter=AcpAdapter(),
        sessions=sessions,
        git_pull=git_pull_adapter,
        git_push=git_push_adapter,
        hooks=ShiftRunnerHooks(
            get_shift_actions=gateway.get_shift_action_summary,
            get_shift_usage=llm_proxy.snapshot_shift_usage,
            get_shift_pushed_branches=git_push_tracker.get_shift_branches,
        ),
    )

    def _on_shift_settled(shift_id: str) -> None:
        llm_proxy.flush_shift_usage(shift_id)
        gateway.clear_shift(shift_id)
        git_push_tracker.clear_shift(shift_id)

    sandbox_ok, _ = sandbox.is_available()
    run_token = generate_run_token()
    consolidation_planner = ConsolidationPlanner(data_dir)
    company_dispatcher = CompanyDispatcher(
        state=state,
        config_provider=_cfg_provider,
        runner=runner,
        tokens=tokens,
        context_vm=context_vm,
        hooks=DispatcherHooks(
            pause_guard=pause,
            budget_guard=budget_guard,
            transport=events,
            sessions=sessions,
            repo=repo,
            consolidation=consolidation_planner,
            inbox=inbox_coordinator,
            on_shift_settled=_on_shift_settled,
            on_shift_settled_async=signals.record_shift_signals_and_cluster,
            reconcile_sandboxes=sandbox.reconcile_instance if sandbox_ok else None,
            reconcile_orphans=(
                (
                    lambda inst, tok: sandbox.reconcile_orphans(
                        instance_id=inst, active_run_token=tok
                    )
                )
                if sandbox_ok
                else None
            ),
            destroy_agent_sandbox=(destroy_fn if sandbox_ok and callable(destroy_fn) else None),
            run_token=run_token,
            data_dir=data_dir,
        ),
    )
    watchdog = HealthWatchdog(
        state=state,
        transport=events,
        repo=repo,
        config=WatchdogConfig(config_provider=_cfg_provider),
    )
    orchestrator = ControlPlaneOrchestrator(
        OrchestratorDeps(
            state=state,
            config_provider=_cfg_provider,
            events=events,
            event_router=event_router,
            timers=timer_scheduler,
            dispatcher=company_dispatcher,
            gateway=gateway,
            watchdog=watchdog,
            sweep_idle_sandboxes=getattr(sandbox, "sweep_idle", None),
            sweep_expired_artifacts=artifacts.sweep_expired_spills,
            checkpoint_state=state.checkpoint_wal,
            resume_expired_pauses=pause.resume_expired,
            reconcile_due_outbox=connectors.reconcile_due_outbox,
        )
    )
    write_lock = getattr(repo, "repo_write_lock", None) or threading.Lock()
    admin_handler, admin_audit, admin_prod = build_admin_stack(
        AdminStackInput(
            cfg=cfg,
            config_mgr=config_mgr,
            state=state,
            repo=repo,
            sandbox=sandbox,
            events=events,
            event_hub=event_hub,
            tokens=tokens,
            audit=audit,
            pause=pause,
            policies=policies,
            agents=agents,
            work_board=work_board,
            publish_coordinator=publish_coordinator,
            timers=timer_scheduler,
            connectors=connectors,
            sessions=sessions,
            interrupt_shift=runner.interrupt_shift,
            plugin_health=plugin_health,
            on_secret_mutated=llm_credentials.invalidate,
            has_secret_fn=secrets.has_secret,
            alerts_provider=build_active_alerts_provider(
                watchdog=watchdog, llm_credentials=llm_credentials, plugin_health=plugin_health
            ),
            budget_status_provider=budget_guard.snapshot,
            approvals=approvals,
            validation=work_validation,
            readiness=readiness,
            signals=signals,
        )
    )
    sandbox_app = create_sandbox_proxy_app(
        SandboxProxyDeps(
            tokens=tokens,
            dispatcher=gateway,
            bare_repo_path=data_dir / "repo.git",
            repo_write_lock=write_lock,
            pause_guard=pause,
            llm_proxy=llm_proxy,
            default_branch=cfg.repo.default_branch,
            git_push_tracker=git_push_tracker,
            delivery_budget=delivery_budget,
        )
    )
    admin_app = create_admin_ingress_app(
        AdminIngressDeps(
            admin=admin_handler,
            admin_ops=admin_handler,
            admin_audit=admin_audit,
            admin_prod=admin_prod,
            connector_admin=admin_handler,
            dispatcher=gateway,
            webhook_ingress=connectors,
            security=resolve_admin_security(
                cfg,
                secrets,
                admin_ids_provider=lambda: config_mgr.current_config().company.admin_ids,
            ),
        )
    )
    server = DualListenerServer(
        sandbox_app=sandbox_app,
        admin_app=admin_app,
        sandbox_bind=(cfg.sandbox_proxy.bind_host, cfg.sandbox_proxy.bind_port),
        admin_bind=(cfg.admin_ingress.bind_host, cfg.admin_ingress.bind_port),
    )
    return ControlPlaneRuntime(
        config_manager=config_mgr,
        state=state,
        secrets=secrets,
        repo=repo,
        sandbox=sandbox,
        events=events,
        tokens=tokens,
        audit=audit,
        pause=pause,
        policies=policies,
        agents=agents,
        work_board=work_board,
        connectors=connectors,
        ledger=ledger,
        artifacts=artifacts,
        gateway=gateway,
        event_router=event_router,
        timer_scheduler=timer_scheduler,
        dispatcher=company_dispatcher,
        orchestrator=orchestrator,
        event_hub=event_hub,
        server=server,
        run_token=run_token,
        approvals=approvals,
        work_validation=work_validation,
        readiness=readiness,
        signals=signals,
    )


_LIFECYCLE_BOUNDARY_ERRORS = (
    SourdoughError,
    httpx.HTTPError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
)


async def _close_event_transport(events: object) -> None:
    close_fn = getattr(events, "close", None)
    if not callable(close_fn):
        return
    try:
        res = close_fn()
        if inspect.isawaitable(res):
            await res
    except _LIFECYCLE_BOUNDARY_ERRORS as exc:
        get_logger("sourdough.server").warning("event_transport_close_failed", error=str(exc))


async def _serve_with_orchestrator(runtime: ControlPlaneRuntime, *, run_loop: bool) -> None:
    logger = get_logger("sourdough.server")
    try:
        outbox_report = await runtime.connectors.reconcile_pending_on_startup()
        if outbox_report.checked:
            logger.info(
                "startup_outbox_reconciled",
                checked=outbox_report.checked,
                reconciled=outbox_report.reconciled,
                transitioned_unknown=outbox_report.transitioned_unknown,
                errors=outbox_report.errors,
            )
    except _LIFECYCLE_BOUNDARY_ERRORS as exc:
        logger.warning("startup_outbox_reconcile_error", error=str(exc))
    await runtime.event_hub.start()
    await runtime.connectors.stream_manager.start()
    stop_event = asyncio.Event()
    loop_task = (
        asyncio.create_task(runtime.orchestrator.run(stop_event), name="sourdough-loop")
        if run_loop
        else None
    )
    try:
        await runtime.server.serve()
    finally:
        if loop_task is not None:
            stop_event.set()
            try:
                await loop_task
            except asyncio.CancelledError:
                pass
            except _LIFECYCLE_BOUNDARY_ERRORS as exc:
                logger.warning("orchestrator_stop_failed", error=str(exc))
        try:
            await runtime.connectors.stream_manager.stop()
        except _LIFECYCLE_BOUNDARY_ERRORS as exc:
            logger.warning("connector_stream_stop_failed", error=str(exc))
        try:
            await runtime.connectors.aclose()
        except _LIFECYCLE_BOUNDARY_ERRORS as exc:
            logger.warning("connector_pool_close_failed", error=str(exc))
        try:
            await runtime.event_hub.stop()
        except _LIFECYCLE_BOUNDARY_ERRORS as exc:
            logger.warning("event_hub_stop_failed", error=str(exc))
        await _close_event_transport(runtime.events)


def main() -> int:
    """Entry point for `sourdough-server` / `python -m sourdough.server`."""
    data_dir = pathlib.Path(os.environ.get("SOURDOUGH_DATA_DIR", "/data"))
    require_sbx = os.environ.get("SOURDOUGH_ALLOW_UNAVAILABLE_SANDBOX", "0") != "1"
    run_loop = os.environ.get("SOURDOUGH_DISABLE_ORCHESTRATOR", "0") != "1"
    runtime = build_control_plane(data_dir, require_sandbox_available=require_sbx)
    logger = get_logger("sourdough.server")
    loop_entered = False
    try:
        reclaimed, report = runtime.dispatcher.startup_reconcile()
        logger.info(
            "control_plane_ready",
            reclaimed_shifts=len(reclaimed),
            destroyed_sandboxes=report.destroyed_sandboxes if report else 0,
            orchestrator_enabled=run_loop,
        )
        loop_entered = True
        asyncio.run(_serve_with_orchestrator(runtime, run_loop=run_loop))
    finally:
        if not loop_entered:
            close_fn = getattr(runtime.events, "close", None)
            if callable(close_fn) and not inspect.iscoroutinefunction(close_fn):
                try:
                    close_fn()
                except _LIFECYCLE_BOUNDARY_ERRORS as exc:
                    logger.warning("event_transport_close_failed", error=str(exc))
        runtime.state.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
