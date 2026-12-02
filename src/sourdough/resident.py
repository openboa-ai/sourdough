"""Tier 2 Composition Root: wires Zone 1 (Agent), Zone 2 (Company), and Zone 3 (External)."""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time_ns
from typing import Any

from .agent import (
    AdapterRegistry,
    AgentRunner,
    LocalDeskHandle,
    build_default_adapter_registry,
    probe_host_cli_runtimes,
    project_desk_files,
)
from .company import (
    ClientWebBridge,
    CompanyDaemon,
    CompanyGateway,
    CompanyLLMProxy,
    CompanyVault,
    WebBridgeInfo,
    access,
    bundles,
    default_socket_path,
    dispatcher,
    dreaming,
    events,
    inbox,
    ledger,
    llm_proxy,
    timers,
    workplace,
)
from .company.memory_index import MemoryIndexStore
from .errors import DomainRefused
from .external import (
    HttpConnector,
    MarketQuoteProvider,
    SandboxVenueConnector,
    TradingDomain,
    build_quote_provider_from_spec,
)
from .foundation import desk_fs, portability
from .foundation.contracts import Connector, Domain
from .foundation.logging_utils import get_logger, log_scrubbed, scrub_log_text
from .foundation.storage import (
    WriterLease,
    configure_writer_connection,
    connect_sqlite,
    hold_company_writer,
    initialize_core_schema,
    scoped_reader,
    store_identity_key,
    write_tx,
)


_LOGGER = get_logger("resident")
DEFAULT_RESIDENT_MAX_PARALLEL_AGENTS = 4


@dataclass
class ResidentRuntimeInfo:
    company_id: str
    store_path: str
    socket_path: str
    web_url: str | None
    proxy_url: str
    operational_status: str
    active_domains: tuple[str, ...]


class ResidentCompanyService:
    """Single-writer resident Company OS service owning DB lease, Gateway, TimerScheduler, EventBus, Inbox Dispatcher, and Control Plane."""

    def __init__(
        self,
        *,
        store_path: Path,
        company_id: str,
        vault: CompanyVault | None = None,
        adapter_registry: AdapterRegistry | None = None,
        domains: Sequence[Domain] = (),
        connectors: Sequence[tuple[Connector, str, Sequence[str], str | None]] = (),
        enable_trading_domain: bool = False,
        quote_provider: MarketQuoteProvider | None = None,
        socket_dir: Path | None = None,
        lease_dir: Path | None = None,
        static_dir: Path | None = None,
        principal: str | None = None,
        web_port: int | None = None,
        tick_interval_seconds: float = 1.0,
        start_control_plane: bool = True,
        start_llm_proxy: bool = True,
        proxy_max_turns: int | None = None,
        max_parallel_agents: int = DEFAULT_RESIDENT_MAX_PARALLEL_AGENTS,
    ) -> None:
        self._store_path = store_path.absolute()
        self._store_dir = self._store_path.parent
        self._company_id = company_id
        self._vault = vault or CompanyVault()
        self._lease_dir = lease_dir
        self._socket_dir = socket_dir
        self._static_dir = static_dir
        self._principal = principal
        self._web_port = web_port
        self._tick_interval = max(0.05, float(tick_interval_seconds))
        self._start_control_plane = start_control_plane
        self._start_llm_proxy = start_llm_proxy
        self._proxy_max_turns = proxy_max_turns
        self._max_parallel_agents = inbox.validate_max_parallel_agents(
            max_parallel_agents
        )
        self._enable_trading_domain = enable_trading_domain
        self._quote_provider = quote_provider
        self._extra_domains = tuple(domains)
        self._extra_connectors = tuple(connectors)
        self._provided_registry = adapter_registry
        self._adapter_registry: AdapterRegistry | None = None

        self._lease: WriterLease | None = None
        self._conn: sqlite3.Connection | None = None
        self._gateway: CompanyGateway | None = None
        self._llm_proxy: CompanyLLMProxy | None = None
        self._runner: AgentRunner | None = None
        self._scheduler = timers.TimerScheduler()
        self._event_bus = events.EventBus()
        self._dispatcher: dispatcher.CompanyDispatcher | None = None
        self._daemon: CompanyDaemon | None = None
        self._web_bridge: ClientWebBridge | None = None
        self._web_info: WebBridgeInfo | None = None
        self._stop = threading.Event()
        self._wake_event = threading.Event()
        self._loop_thread: threading.Thread | None = None
        self._lock = threading.RLock()

        self._ticks_completed = 0
        self._runs_executed = 0
        self._timers_fired = 0
        self._events_routed = 0
        self._recovered_runs_count = 0
        self._last_tick_at_ns: int | None = None
        self._last_good_tick_at_ns: int | None = None
        self._last_error: str | None = None
        self._wake_count = 0
        self._last_wake_reason: str | None = None
        self._last_dream_skip_reason: str | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise DomainRefused("ResidentCompanyService is not started")
        return self._conn

    @property
    def gateway(self) -> CompanyGateway:
        if self._gateway is None:
            raise DomainRefused("ResidentCompanyService is not started")
        return self._gateway

    @property
    def runner(self) -> AgentRunner:
        if self._runner is None:
            raise DomainRefused("ResidentCompanyService is not started")
        return self._runner

    @property
    def dispatcher(self) -> dispatcher.CompanyDispatcher:
        if self._dispatcher is None:
            raise DomainRefused("ResidentCompanyService is not started")
        return self._dispatcher

    def wake_loop(self) -> None:
        """Ring the resident wakeup bell so pending events or freed worker slots dispatch immediately."""
        self._wake_event.set()

    def _snapshot_active_shifts(self) -> list[dict[str, Any]]:
        if self._dispatcher is None:
            return []
        return self._dispatcher.snapshot_active_shifts()

    @property
    def daemon(self) -> CompanyDaemon | None:
        return self._daemon

    @property
    def web_info(self) -> WebBridgeInfo | None:
        return self._web_info

    @property
    def stop_event(self) -> threading.Event:
        return self._stop

    def health_snapshot(self) -> dict[str, Any]:
        paused = False
        if self._gateway is not None:
            try:
                paused = self._gateway.is_paused(self._company_id, "company:all")
            except Exception as exc:  # noqa: BLE001
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "health_snapshot_pause_check_failed",
                    company_id=self._company_id,
                    error=str(exc),
                )
                paused = False
        return {
            "running": not self._stop.is_set() and self._conn is not None,
            "ticks_completed": self._ticks_completed,
            "runs_executed": self._runs_executed,
            "timers_fired": self._timers_fired,
            "events_routed": self._events_routed,
            "last_tick_at_ns": self._last_tick_at_ns,
            "last_error": self._last_error,
            "sleep_state": "paused" if paused else "awake",
            "wake_count": self._wake_count,
            "last_wake_reason": self._last_wake_reason,
            "last_good_tick_at_ns": self._last_good_tick_at_ns,
            "recovered_runs_count": self._recovered_runs_count,
            "active_workers": (
                self._dispatcher.active_worker_count
                if self._dispatcher is not None
                else 0
            ),
            "last_dream_skip_reason": self._last_dream_skip_reason,
            "memory_finalizer_error_count": (
                self._dispatcher.memory_finalizer_error_count
                if self._dispatcher is not None
                else 0
            ),
            "max_parallel_agents": self._max_parallel_agents,
        }

    def sync_agent_desk(self, company_id: str, principal_id: str) -> Path:
        """Post-commit projection of read-only AGENTS.md and skills/ into an Agent Desk."""
        with self._lock:
            installed_domains = sorted(self.gateway.domains.keys())
            domain_skills = self.gateway.collect_domain_skills()
            spec = workplace.build_desk_projection_spec(
                self.conn,
                company_id,
                principal_id,
                installed_domains=installed_domains,
                domain_skills=domain_skills,
                store_dir=self._store_dir,
            )
        return project_desk_files(
            spec["desk_root"],
            company_name=spec["company_name"],
            agent_id=spec["agent_id"],
            display_name=spec["display_name"],
            title=spec["title"],
            role_names=spec["role_names"],
            installed_domains=spec["installed_domains"],
            domain_skills=spec["domain_skills"],
            company_charter=spec["company_charter"],
        )

    def sync_all_agent_desks(self) -> None:
        with self._lock:
            agents = access.list_principals(
                self.conn, self._company_id, kind="agent", status="active"
            )
        for agent in agents:
            if agent.get("desk_path"):
                self.sync_agent_desk(self._company_id, str(agent["principal_id"]))

    def _on_pause_interrupt(
        self, company_id: str, interrupted_run_ids: list[str], cause: str
    ) -> None:
        _ = (company_id, cause)
        if self._runner is None:
            return
        if interrupted_run_ids:
            for rid in interrupted_run_ids:
                self._runner.request_interrupt(rid)
        else:
            self._runner.request_interrupt(None)

    def start(self, *, run_background_loop: bool = True) -> ResidentRuntimeInfo:
        try:
            return self._start_internal(run_background_loop=run_background_loop)
        except BaseException as exc:
            log_scrubbed(
                _LOGGER,
                logging.WARNING,
                "resident_start_failed_cleaning_up",
                company_id=self._company_id,
                error=str(exc),
            )
            try:
                self.stop()
            except Exception as stop_exc:  # noqa: BLE001
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "resident_start_cleanup_stop_failed",
                    company_id=self._company_id,
                    error=str(stop_exc),
                )
            raise

    def _start_internal(
        self, *, run_background_loop: bool = True
    ) -> ResidentRuntimeInfo:
        self._store_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lease = WriterLease(
            self._store_path,
            self._company_id,
            lease_directory=self._lease_dir,
        ).acquire()
        conn = connect_sqlite(self._store_path)
        configure_writer_connection(conn)
        initialize_core_schema(conn)
        self._conn = conn

        self._gateway = CompanyGateway(
            conn=conn,
            store_dir=self._store_dir,
            vault=self._vault,
            on_pause_interrupt=self._on_pause_interrupt,
            on_desk_sync=self.sync_agent_desk,
            db_lock=self._lock,
        )

        # Register built-in secret-less generic HTTP connector.
        self._gateway.register_connector(
            HttpConnector(),
            company_id=self._company_id,
            environment="sandbox",
            endpoint_allowlist=("127.0.0.1", "localhost"),
        )

        # Auto-enable Trading domain if requested or already persisted in domain_plugin.
        persisted_domains = {
            str(r["domain_name"])
            for r in conn.execute(
                "SELECT domain_name FROM domain_plugin WHERE company_id = ? AND status = 'active'",
                (self._company_id,),
            ).fetchall()
        }
        if self._enable_trading_domain or "trading" in persisted_domains:
            q_spec = os.environ.get("SOURDOUGH_TRADING_QUOTE_SOURCE", "")
            q_provider = self._quote_provider or build_quote_provider_from_spec(q_spec)

            def _lookup_price(inst: str) -> int:
                quote = q_provider.latest_quote(inst)
                return quote.price_minor_units if quote is not None else 5_000_000

            self._gateway.register_connector(
                SandboxVenueConnector(
                    price_lookup=_lookup_price,
                    receipts_path=self._store_dir
                    / f"sandbox_venue_receipts_{self._company_id}.json",
                ),
                company_id=self._company_id,
                environment="sandbox",
            )
            self._gateway.register_domain(
                TradingDomain(store_path=self._store_path, quote_provider=q_provider),
                company_id=self._company_id,
            )

        for connector, env, allowlist, vault_ref in self._extra_connectors:
            self._gateway.register_connector(
                connector,
                company_id=self._company_id,
                environment=env,
                endpoint_allowlist=allowlist,
                vault_key_ref=vault_ref,
            )
        for domain in self._extra_domains:
            self._gateway.register_domain(domain, company_id=self._company_id)

        proxy_url = ""
        proxy_auth_token: str | None = None
        if self._start_llm_proxy:

            def _verify_proxy_run(
                cid: str, agent_id: str, run_id: str, fencing_token: int
            ) -> dict[str, Any] | bool:
                if cid != self._company_id or self._conn is None:
                    return False
                with self._lock:
                    try:
                        active_run = inbox.verify_active_run(
                            self._conn,
                            cid,
                            principal_id=agent_id,
                            run_id=run_id,
                            fencing_token=fencing_token,
                        )
                        principal = access.get_principal(self._conn, cid, agent_id)
                        raw_binding = principal.get("runtime_binding")
                        if not isinstance(raw_binding, Mapping):
                            return False
                        binding_dict = dict(raw_binding)
                        if (
                            not str(binding_dict.get("provider") or "").strip()
                            or not str(binding_dict.get("model") or "").strip()
                        ):
                            return False
                        if (
                            str(active_run.get("topic") or "") == dreaming.DREAM_TOPIC
                            and int(active_run.get("priority_tier") or 0) == 4
                        ):
                            binding_dict["dream_adapter"] = "company_proxy"
                        return binding_dict
                    except Exception as exc:  # noqa: BLE001
                        log_scrubbed(
                            _LOGGER,
                            logging.WARNING,
                            "proxy_run_verification_failed",
                            company_id=cid,
                            agent_id=agent_id,
                            run_id=run_id,
                            error=str(exc),
                        )
                        return False

            def _check_proxy_budget(cid: str, agent_id: str) -> str | None:
                if cid != self._company_id or self._conn is None:
                    return "unknown_company"
                with self._lock:
                    if ledger.company_cash_balance(self._conn, cid) <= 0:
                        return "company_cash_exhausted"
                    window_start = time_ns() - 86_400 * 1_000_000_000
                    if (
                        ledger.inference_spend_minor(
                            self._conn, cid, since_ns=window_start
                        )
                        >= inbox.DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR
                    ):
                        return "company_inference_quota_exceeded"
                    if (
                        ledger.inference_spend_minor(
                            self._conn, cid, actor_id=agent_id, since_ns=window_start
                        )
                        >= inbox.DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR
                    ):
                        return "agent_inference_quota_exceeded"
                    return None

            self._llm_proxy = CompanyLLMProxy(
                vault=self._vault,
                is_paused_fn=lambda cid: self._gateway is not None
                and self._gateway.is_paused(cid, "company:all"),
                is_agent_paused_fn=lambda cid, aid: self._gateway is not None
                and self._gateway.is_paused(cid, f"agent:{aid}"),
                verify_run_fn=_verify_proxy_run,
                check_budget_fn=_check_proxy_budget,
            )
            proxy_url = self._llm_proxy.start()
            proxy_auth_token = self._llm_proxy.auth_token

        registry = self._provided_registry or build_default_adapter_registry(
            proxy_base_url=proxy_url or None,
            proxy_auth_token=proxy_auth_token,
            proxy_max_turns=self._proxy_max_turns,
        )
        self._adapter_registry = registry
        self._runner = AgentRunner(registry=registry)
        self._dispatcher = dispatcher.CompanyDispatcher(
            conn=conn,
            company_id=self._company_id,
            gateway=self._gateway,
            runner=self._runner,
            desk_opener=LocalDeskHandle.open_for_run,
            max_parallel_agents=self._max_parallel_agents,
            db_lock=self._lock,
            vault=self._vault,
            store_dir=self._store_dir,
            on_worker_finished=self.wake_loop,
        )

        self.sync_all_agent_desks()

        store_key_tuple = store_identity_key(self._store_path)
        store_key_str = f"{store_key_tuple[0]}:{store_key_tuple[1]}"
        sock_path = default_socket_path(
            self._company_id, store_key_tuple, socket_dir=self._socket_dir
        )

        if self._start_control_plane:
            self._daemon = CompanyDaemon(
                store_path=self._store_path,
                company_id=self._company_id,
                socket_path=sock_path,
                gateway=self._gateway,
                store_key=store_key_str,
                health_provider=self.health_snapshot,
                active_shifts_provider=self._snapshot_active_shifts,
                on_command_applied=self.wake_loop,
                on_emergency_shutdown=self.request_stop,
            )
            self._daemon.start()
            if self._web_port is not None:
                self._web_bridge = ClientWebBridge(
                    sock_path,
                    port=self._web_port,
                    static_dir=self._static_dir,
                    principal=self._principal,
                    vault=self._vault,
                    host_runtime_probe=lambda: [
                        s.to_dict() for s in probe_host_cli_runtimes()
                    ],
                )
                self._web_info = self._web_bridge.start()

        self._stop.clear()
        if run_background_loop:
            self._loop_thread = threading.Thread(
                target=self._run_loop,
                name="sourdough-resident-loop",
                daemon=True,
            )
            self._loop_thread.start()

        paused = self._gateway.is_paused(self._company_id, "company:all")
        return ResidentRuntimeInfo(
            company_id=self._company_id,
            store_path=str(self._store_path),
            socket_path=str(sock_path),
            web_url=self._web_info.bootstrap_url
            if self._web_info is not None
            else None,
            proxy_url=proxy_url,
            operational_status="paused" if paused else "live",
            active_domains=tuple(sorted(self._gateway.domains.keys())),
        )

    def _is_cli_adapter_ready(self, adapter_name: str, desk_root: Path) -> bool:
        """Return True if the named CLI adapter is registered and its host runtime is available."""
        if self._adapter_registry is None:
            return False
        try:
            adapter = self._adapter_registry.resolve(adapter_name)
        except DomainRefused:
            return False
        check_fn = getattr(adapter, "is_runtime_available", None)
        if callable(check_fn):
            return bool(check_fn(desk_root))
        return True

    def tick_once(
        self,
        *,
        now_ns: int | None = None,
        wait_for_shifts: bool = True,
    ) -> dict[str, int]:
        """Execute one resident tick: reconcile outbox, fire Timers, route Events, and dispatch shifts."""
        ts = now_ns if now_ns is not None else time_ns()
        timers_fired = 0
        enqueued = 0
        executed = 0
        launched = 0
        reconciled = 0
        # Reconcile pending external outbox calls OUTSIDE self._lock so slow or hung
        # connector I/O never blocks Board Pause or emergency-shutdown commands, and isolate
        # per-connector failures so unrelated timers, events, and agents keep running.
        reconcile_error: str | None = None
        try:
            rec_list = self.gateway.reconcile_outbox(self._company_id)
            reconciled = len(rec_list)
        except Exception as exc:  # noqa: BLE001
            reconcile_error = scrub_log_text(str(exc))
            self._last_error = reconcile_error
            log_scrubbed(
                _LOGGER,
                logging.WARNING,
                "tick_outbox_reconcile_failed",
                company_id=self._company_id,
                error=reconcile_error,
            )

        dream_candidates: list[dict[str, Any]] = []
        with self._lock:
            try:
                with write_tx(self.conn):
                    reclaimed = inbox.reclaim_expired_runs(
                        self.conn, self._company_id, now_ns=ts
                    )
                    self._recovered_runs_count += reclaimed
                    timers_fired = self._scheduler.tick(
                        self.conn,
                        self._company_id,
                        now_ns=ts,
                    )
                    self._timers_fired += timers_fired
                    enqueued = self._event_bus.route(
                        self.conn,
                        self._company_id,
                        enqueue_fn=inbox.enqueue_inbox_item,
                        now_ns=ts,
                    )
                    self._events_routed += enqueued
                    dream_candidates, dream_reason = (
                        dreaming.list_dream_candidate_agents(
                            self.conn,
                            self._company_id,
                            store_dir=self._store_dir,
                            now_ns=ts,
                        )
                    )
                    if not dream_candidates:
                        self._last_dream_skip_reason = dream_reason
            except Exception as exc:  # noqa: BLE001
                safe_err = scrub_log_text(str(exc))
                self._last_error = safe_err
                self._last_tick_at_ns = ts
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "tick_write_tx_failed",
                    company_id=self._company_id,
                    error=safe_err,
                )
                return {
                    "timers_fired": 0,
                    "enqueued": 0,
                    "executed": 0,
                    "reconciled": reconciled,
                }

        # Evaluate Desk FS dream_state.json and Vault key readiness strictly OUTSIDE self._lock,
        # then commit the top eligible Tier 4 Dream event inside a short write_tx.
        if dream_candidates:
            filtered_dream, filter_reason = (
                dreaming.filter_dream_candidates_outside_lock(
                    dream_candidates,
                    now_ns=ts,
                    has_vault_key_fn=lambda prov: llm_proxy.vault_has_provider_key(
                        self._vault, prov
                    ),
                    cli_adapter_ready_fn=self._is_cli_adapter_ready,
                )
            )
            if not filtered_dream:
                self._last_dream_skip_reason = filter_reason
            else:
                with self._lock:
                    try:
                        with write_tx(self.conn):
                            dream_agent, commit_reason = (
                                dreaming.commit_first_eligible_dream(
                                    self.conn,
                                    self._company_id,
                                    filtered_dream,
                                    now_ns=ts,
                                )
                            )
                            if dream_agent is not None:
                                enqueued += 1
                                self._events_routed += 1
                                self._last_dream_skip_reason = None
                            else:
                                self._last_dream_skip_reason = commit_reason
                    except Exception as exc:  # noqa: BLE001
                        safe_err = scrub_log_text(str(exc))
                        self._last_error = safe_err
                        log_scrubbed(
                            _LOGGER,
                            logging.WARNING,
                            "tick_dream_commit_failed",
                            company_id=self._company_id,
                            error=safe_err,
                        )

        # Run shifts OUTSIDE self._lock (persistent non-blocking async pool in resident loop,
        # or deterministic synchronous wave when wait_for_shifts=True) so Control Plane,
        # Timers, EventBus, and idle agents are never stalled by a slow running shift.
        if wait_for_shifts:
            stepped_list = self.dispatcher.step_parallel(now_ns=now_ns)
            if stepped_list:
                executed = len(stepped_list)
                launched = executed
                self._runs_executed += executed
                self._wake_count += executed
                self._last_wake_reason = stepped_list[-1][0].topic
        else:
            completed_list, launched = self.dispatcher.dispatch_async(now_ns=now_ns)
            if launched:
                self._wake_count += launched
            if completed_list:
                executed = len(completed_list)
                self._runs_executed += executed
                self._last_wake_reason = completed_list[-1][0].topic

        self._ticks_completed += 1
        self._last_tick_at_ns = ts
        self._last_good_tick_at_ns = ts
        self._last_error = reconcile_error
        return {
            "timers_fired": timers_fired,
            "enqueued": enqueued,
            "executed": executed,
            "launched": launched,
            "reconciled": reconciled,
        }

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            # Clear before ticking so any wakeup arriving mid-tick (e.g. fast worker finish
            # or Control Plane command) triggers an immediate follow-up tick instead of waiting.
            self._wake_event.clear()
            try:
                self.tick_once(wait_for_shifts=False)
            except Exception as exc:  # noqa: BLE001
                safe_err = scrub_log_text(str(exc))
                self._last_error = safe_err
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "resident_loop_tick_exception",
                    company_id=self._company_id,
                    error=safe_err,
                )
            if self._stop.is_set():
                break
            self._wake_event.wait(self._tick_interval)

    def request_stop(self) -> None:
        self._stop.set()
        self._wake_event.set()
        if self._runner is not None:
            self._runner.request_interrupt(None)

    def stop(self, *, join_timeout_seconds: float | None = None) -> None:
        deadline = (
            monotonic() + max(0.0, float(join_timeout_seconds))
            if join_timeout_seconds is not None
            else None
        )
        self.request_stop()
        # Shut down external ingress and the loopback LLM proxy first so any active shift
        # waiting on local proxy I/O unwinds promptly, while keeping SQLite and WriterLease
        # open until the worker loop and persistent async pool finish settling.
        if self._web_bridge is not None:
            self._web_bridge.stop()
            self._web_bridge = None
            self._web_info = None
        if self._daemon is not None:
            self._daemon.stop()
            self._daemon = None
        if self._llm_proxy is not None:
            self._llm_proxy.stop()
            self._llm_proxy = None
        if self._loop_thread is not None:
            if deadline is None:
                self._loop_thread.join()
            else:
                self._loop_thread.join(timeout=max(0.0, deadline - monotonic()))
            if self._loop_thread.is_alive():
                raise RuntimeError(
                    "Resident worker loop is still executing; refusing to close SQLite connection or release writer lease"
                )
            self._loop_thread = None
        if self._dispatcher is not None:
            remaining = None if deadline is None else max(0.0, deadline - monotonic())
            drained = self._dispatcher.shutdown(
                interrupt_active=True,
                timeout_seconds=remaining,
            )
            if drained:
                self._runs_executed += len(drained)
                self._last_wake_reason = drained[-1][0].topic
            self._dispatcher = None
        if self._conn is not None:
            with self._lock:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except Exception as exc:  # noqa: BLE001
                    log_scrubbed(
                        _LOGGER,
                        logging.WARNING,
                        "resident_stop_wal_checkpoint_failed",
                        company_id=self._company_id,
                        error=str(exc),
                    )
                self._conn.close()
                self._conn = None
        if self._lease is not None:
            self._lease.release()
            self._lease = None

    def __enter__(self) -> ResidentCompanyService:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def found_company_store(
    *,
    store_path: Path,
    company_name: str,
    founder_runtime_binding: Mapping[str, Any],
    board_display_name: str = "Board",
    founder_display_name: str = "Founder",
    founder_title: str = "Founder & CEO",
    company_id: str | None = None,
    initial_capital_minor: int = 0,
    company_mandate: str | None = None,
    timer_interval_seconds: int = workplace.DEFAULT_TIMER_INTERVAL_SECONDS,
    enable_trading_domain: bool = False,
    grant_founder_trading: bool = False,
    lease_dir: Path | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Initialize a brand-new 16-table company store, found the company, and project Founder's Desk."""
    resolved = store_path.absolute()
    resolved.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with hold_company_writer(
        resolved, company_id or "founding", lease_directory=lease_dir
    ):
        conn = connect_sqlite(resolved)
        configure_writer_connection(conn)
        try:
            initialize_core_schema(conn)
            with write_tx(conn):
                founded = workplace.found_company(
                    conn,
                    company_name=company_name,
                    store_dir=resolved.parent,
                    founder_runtime_binding=founder_runtime_binding,
                    board_display_name=board_display_name,
                    founder_display_name=founder_display_name,
                    founder_title=founder_title,
                    company_id=company_id,
                    initial_capital_minor=initial_capital_minor,
                    company_mandate=company_mandate,
                    timer_interval_seconds=timer_interval_seconds,
                    now_ns=now_ns,
                )
            cid = str(founded["company"]["principal_id"])
            founder_id = str(founded["founder"]["principal_id"])
            board_id = str(founded["board"]["principal_id"])

            installed_domains: list[str] = []
            domain_skills: dict[str, str] = {}
            if enable_trading_domain:
                gw = CompanyGateway(
                    conn=conn, store_dir=resolved.parent, vault=CompanyVault()
                )
                trading = TradingDomain(store_path=resolved)
                gw.register_domain(
                    trading, company_id=cid, emit_event=False, now_ns=now_ns
                )
                installed_domains.append("trading")
                domain_skills.update(trading.skills())
                if grant_founder_trading:
                    with write_tx(conn):
                        access.issue_grant(
                            conn,
                            cid,
                            principal_id=founder_id,
                            granted_by=board_id,
                            action_pattern="trading.*",
                            resource_pattern="*",
                            enforce_attenuation=False,
                            now_ns=now_ns,
                        )

            spec = workplace.build_desk_projection_spec(
                conn,
                cid,
                founder_id,
                installed_domains=installed_domains,
                domain_skills=domain_skills,
                store_dir=resolved.parent,
            )
            project_desk_files(
                spec["desk_root"],
                company_name=spec["company_name"],
                agent_id=spec["agent_id"],
                display_name=spec["display_name"],
                title=spec["title"],
                role_names=spec["role_names"],
                installed_domains=spec["installed_domains"],
                domain_skills=spec["domain_skills"],
                company_charter=spec["company_charter"],
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return founded
        finally:
            conn.close()


def export_company_bundle_store(
    *,
    store_path: Path,
    company_id: str,
    output_path: Path,
    include_curated_memory: bool = False,
    lease_dir: Path | None = None,
    vault: CompanyVault | None = None,
) -> dict[str, Any]:
    """Cross-process serialized export of a company's portable template bundle from an existing store."""
    resolved = store_path.absolute()
    if not resolved.exists() or resolved.is_symlink() or not resolved.is_file():
        raise DomainRefused(f"Company store SQLite file not found: {resolved}")
    out_target = output_path.absolute()
    if out_target.is_symlink():
        raise DomainRefused(
            f"Refusing to write portable bundle to symlink: {out_target}"
        )
    store_real = resolved.resolve()
    store_dir_real = store_real.parent
    out_real = out_target.parent.resolve() / out_target.name
    if out_real == store_dir_real or store_dir_real in out_real.parents:
        raise DomainRefused(
            f"Bundle output path must lie outside the source store directory: {out_target}"
        )
    effective_vault = vault or CompanyVault(use_keychain=False)
    # Acquire the exclusive cross-process WriterLease before snapshotting SQLite, artifacts,
    # and Desk scope manifests so no concurrent resident writer can interleave private notes.
    with hold_company_writer(resolved, company_id, lease_directory=lease_dir):
        with scoped_reader(resolved) as conn:
            return bundles.export_company_bundle(
                conn,
                company_id,
                store_dir=resolved.parent,
                output_path=out_target,
                include_curated_memory=include_curated_memory,
                vault=effective_vault,
            )


def import_company_bundle_store(
    *,
    bundle_path: Path,
    store_path: Path,
    company_name: str | None = None,
    company_id: str | None = None,
    initial_capital_minor: int = 0,
    runtime_binding_override: Mapping[str, Any] | None = None,
    import_curated_memory: bool = True,
    timer_interval_seconds: int = workplace.DEFAULT_TIMER_INTERVAL_SECONDS,
    lease_dir: Path | None = None,
    vault: CompanyVault | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Verify an untrusted portable bundle ZIP and hydrate a brand-new company store with Desks & FTS5."""
    effective_vault = vault or CompanyVault(use_keychain=False)
    manifest, decoded_files = portability.read_and_verify_portable_bundle_zip(
        bundle_path, scrub_fn=effective_vault.scrub_text
    )

    resolved = store_path.absolute()
    if resolved.exists() or resolved.is_symlink():
        raise DomainRefused(
            f"Target store already exists; refusing to overwrite: {resolved}"
        )
    store_dir = resolved.parent
    if store_dir.is_symlink():
        raise DomainRefused(
            f"Target store directory must not be a symlink: {store_dir}"
        )
    store_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    with hold_company_writer(
        resolved, company_id or "bundle-import", lease_directory=lease_dir
    ):
        # Recheck destination store state strictly under the acquired writer lease so
        # concurrent invocations never clean up or overwrite another owner's store.
        if resolved.exists() or resolved.is_symlink():
            raise DomainRefused(
                f"Target store already exists; refusing to overwrite: {resolved}"
            )
        for sub in ("desks", "artifacts"):
            sub_path = store_dir / sub
            if sub_path.is_symlink() or (sub_path.exists() and any(sub_path.iterdir())):
                raise DomainRefused(
                    f"Target store directory already contains non-empty {sub}/; use a clean directory"
                )

        had_desks = (store_dir / "desks").exists()
        had_artifacts = (store_dir / "artifacts").exists()
        indexes_root = store_dir / ".sourdough-indexes"
        had_indexes_root = indexes_root.exists()
        index_cleanup: dict[str, Any] = {
            "db_path": None,
            "had_company_dir": True,
            "had_db_file": True,
        }

        def _cleanup_partial() -> None:
            for suffix in ("", "-wal", "-shm"):
                p = Path(f"{resolved}{suffix}")
                try:
                    if p.exists() and not p.is_symlink():
                        p.unlink()
                except OSError:
                    pass
            idx_db = index_cleanup["db_path"]
            if idx_db is not None and not index_cleanup["had_db_file"]:
                for suffix in ("", "-wal", "-shm"):
                    p = Path(f"{idx_db}{suffix}")
                    try:
                        if p.exists() and not p.is_symlink():
                            p.unlink()
                    except OSError:
                        pass
                company_dir = idx_db.parent
                if (
                    not index_cleanup["had_company_dir"]
                    and company_dir.exists()
                    and not company_dir.is_symlink()
                ):
                    shutil.rmtree(company_dir, ignore_errors=True)
                if (
                    not had_indexes_root
                    and indexes_root.exists()
                    and not indexes_root.is_symlink()
                ):
                    try:
                        if not any(indexes_root.iterdir()):
                            indexes_root.rmdir()
                    except OSError:
                        pass
            for subdir_name, existed_empty in (
                ("desks", had_desks),
                ("artifacts", had_artifacts),
            ):
                sub_dir = store_dir / subdir_name
                if not sub_dir.exists() or sub_dir.is_symlink():
                    continue
                if not existed_empty:
                    shutil.rmtree(sub_dir, ignore_errors=True)
                else:
                    for child in list(sub_dir.iterdir()):
                        try:
                            if child.is_symlink() or child.is_file():
                                child.unlink()
                            elif child.is_dir():
                                shutil.rmtree(child, ignore_errors=True)
                        except OSError:
                            pass

        conn: sqlite3.Connection | None = None
        try:
            conn = connect_sqlite(resolved)
            configure_writer_connection(conn)
            initialize_core_schema(conn)
            with write_tx(conn):
                hydrated = bundles.hydrate_company_from_bundle(
                    conn,
                    manifest=manifest,
                    decoded_files=decoded_files,
                    store_dir=store_dir,
                    company_name_override=company_name,
                    company_id=company_id,
                    initial_capital_minor=initial_capital_minor,
                    runtime_binding_override=runtime_binding_override,
                    timer_interval_seconds=timer_interval_seconds,
                    now_ns=now_ns,
                )

            cid = str(hydrated["company_id"])
            curated_map = hydrated["curated_memory_by_agent"]
            imported_memory_files = 0
            mem_store = MemoryIndexStore(store_dir)
            projected_desks: list[tuple[str, Path]] = []

            for pid in hydrated["agent_ids"]:
                spec = workplace.build_desk_projection_spec(
                    conn,
                    cid,
                    pid,
                    installed_domains=(),
                    domain_skills={},
                    store_dir=store_dir,
                )
                desk_root = spec["desk_root"]
                project_desk_files(
                    desk_root,
                    company_name=spec["company_name"],
                    agent_id=spec["agent_id"],
                    display_name=spec["display_name"],
                    title=spec["title"],
                    role_names=spec["role_names"],
                    installed_domains=spec["installed_domains"],
                    domain_skills=spec["domain_skills"],
                    company_charter=spec["company_charter"],
                )
                if import_curated_memory:
                    agent_files = curated_map.get(pid) or {}
                    for relpath, content in sorted(agent_files.items()):
                        desk_fs.write_private_file(
                            desk_root,
                            relpath,
                            content,
                            mode="replace",
                            scrub_fn=effective_vault.scrub_text_with_count,
                        )
                        imported_memory_files += 1
                projected_desks.append((pid, desk_root))

            clean_cid = desk_fs.validate_safe_name(cid, "company_id")
            company_idx_dir = indexes_root / clean_cid
            company_idx_db = company_idx_dir / "memory_fts.sqlite"
            index_cleanup["had_company_dir"] = company_idx_dir.exists()
            index_cleanup["had_db_file"] = company_idx_db.exists()
            index_cleanup["db_path"] = company_idx_db
            for pid, desk_root in projected_desks:
                mem_store.rebuild_agent_index(cid, pid, desk_root)

            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return {
                "company_id": cid,
                "company_name": hydrated["company_name"],
                "board_id": hydrated["board_id"],
                "founder_id": hydrated["founder_id"],
                "agent_ids": list(hydrated["agent_ids"]),
                "custom_roles": list(hydrated["custom_roles"]),
                "installed_skills": list(hydrated["installed_skills"]),
                "imported_curated_memory_files": imported_memory_files,
                "store": str(resolved),
            }
        except BaseException:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                conn = None
            _cleanup_partial()
            raise
        finally:
            if conn is not None:
                conn.close()


__all__ = [
    "ResidentCompanyService",
    "ResidentRuntimeInfo",
    "export_company_bundle_store",
    "found_company_store",
    "import_company_bundle_store",
]
