"""Zone 2 Persistent Asynchronous Worker Pool & Live Shift Telemetry (CompanyDispatcher).

Decouples shift execution from the resident tick loop:
- Maintains a persistent ThreadPoolExecutor sized to ``max_parallel_agents``.
- ``dispatch_async()`` reaps finished futures and submits newly claimed distinct-agent shifts
  into free slots without blocking on slow running shifts.
- Rings ``on_worker_finished`` immediately on worker completion so ResidentCompanyService routes
  new messages/events and wakes idle teammates in milliseconds even while other agents work.
- Tracks live in-memory ``ActiveShiftState`` telemetry per active run for Control Plane projections.
- Performs zero direct SQL writes to ``inbox`` (delegates all mutations to ``company/inbox.py``).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time_ns
from typing import Any, Literal

from ..errors import DomainRefused, RunFenced
from ..foundation import desk_fs
from ..foundation.contracts import (
    CallerPrincipal,
    CapabilityCatalog,
    DeskHandle,
    Gateway,
    GatewayClient,
    GatewayResponse,
    InboxItem,
    Runner,
    RunOutcome,
    RuntimeBinding,
)
from ..foundation.logging_utils import get_logger, log_scrubbed
from ..foundation.storage.db import store_dir_from_connection, write_tx
from . import interactions
from .access import activate_pause, get_principal, is_paused
from .inbox import (
    DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
    DEFAULT_BASE_BACKOFF_NS,
    DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
    DEFAULT_LEASE_DURATION_NS,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_PARALLEL_AGENTS,
    claim_next_inbox_item,
    complete_inbox_item,
    has_active_foreground_work,
    interrupt_running_items,
    reclaim_expired_runs,
    renew_active_run_lease,
    revert_claimed_run,
    validate_max_parallel_agents,
    verify_active_run,
)
from .ledger import company_cash_balance, inference_spend_minor, settle_provider_cost
from .memory_index import (
    MemoryIndexStore,
    append_shift_episode,
    resolve_item_channel_scope,
)
from .vault import CompanyVault

_LOGGER = get_logger("company.dispatcher")
_INFERENCE_QUOTA_WINDOW_NS = 86_400 * 1_000_000_000

ShiftPhase = Literal["starting", "thinking", "tool_call", "settling"]
DeskOpener = Callable[[Path, str], DeskHandle]


@dataclass
class ActiveShiftState:
    """Thread-safe live execution telemetry for one currently active agent shift."""

    run_id: str
    agent_id: str
    item_id: str
    event_id: str
    topic: str
    priority_tier: int
    fencing_token: int
    started_at_ns: int
    last_activity_at_ns: int
    current_phase: ShiftPhase = "starting"
    last_tool_action: str | None = None
    last_tool_ok: bool | None = None
    tool_calls_count: int = 0

    def to_dict(self, *, now_ns: int | None = None) -> dict[str, Any]:
        ts = now_ns if now_ns is not None else time_ns()
        elapsed_ms = max(0, (ts - self.started_at_ns) // 1_000_000)
        return {
            "run_id": self.run_id,
            "agent_id": self.agent_id,
            "item_id": self.item_id,
            "event_id": self.event_id,
            "topic": self.topic,
            "priority_tier": self.priority_tier,
            "fencing_token": self.fencing_token,
            "started_at_ns": self.started_at_ns,
            "last_activity_at_ns": self.last_activity_at_ns,
            "elapsed_ms": elapsed_ms,
            "current_phase": self.current_phase,
            "last_tool_action": self.last_tool_action,
            "last_tool_ok": self.last_tool_ok,
            "tool_calls_count": self.tool_calls_count,
        }


class _BoundGatewayClient:
    """GatewayClient binding one verified CallerPrincipal and recording live tool telemetry."""

    def __init__(
        self,
        gateway: Gateway,
        actor: CallerPrincipal,
        *,
        on_tool_start: Callable[[str], None] | None = None,
        on_tool_end: Callable[[str, bool], None] | None = None,
    ) -> None:
        self._gateway = gateway
        self._actor = actor
        self._on_tool_start = on_tool_start
        self._on_tool_end = on_tool_end

    def list_capabilities(self) -> CapabilityCatalog:
        return self._gateway.list_capabilities(self._actor)

    def call(
        self,
        action: str,
        args: Mapping[str, Any],
        *,
        call_id: str,
        idempotency_key: str | None = None,
    ) -> GatewayResponse:
        if self._on_tool_start is not None:
            self._on_tool_start(action)
        resp = self._gateway.call(
            self._actor,
            action,
            args,
            call_id=call_id,
            idempotency_key=idempotency_key,
        )
        if self._on_tool_end is not None:
            self._on_tool_end(action, bool(resp.ok))
        return resp


@dataclass(frozen=True)
class _ClaimedShiftContext:
    item: InboxItem
    binding: RuntimeBinding
    is_paid_binding: bool
    raw_desk_path: str
    desk_path: Path | None
    resolved_store_dir: Path | None
    display_name: str = ""
    excluded_desk_paths: tuple[str, ...] = ()
    memory_md_readonly: bool = False
    restricted_scope_thread_key: str | None = None


class CompanyDispatcher:
    """Claims due Inbox items, executes Runner shifts on a persistent async pool, and settles Ledger."""

    def __init__(
        self,
        *,
        conn: sqlite3.Connection,
        company_id: str,
        gateway: Gateway,
        runner: Runner,
        desk_opener: DeskOpener,
        lease_duration_ns: int = DEFAULT_LEASE_DURATION_NS,
        lease_renew_interval_s: float | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_backoff_ns: int = DEFAULT_BASE_BACKOFF_NS,
        max_agent_daily_inference_minor: int
        | None = DEFAULT_AGENT_DAILY_INFERENCE_QUOTA_MINOR,
        max_company_daily_inference_minor: int
        | None = DEFAULT_COMPANY_DAILY_INFERENCE_QUOTA_MINOR,
        max_parallel_agents: int = DEFAULT_MAX_PARALLEL_AGENTS,
        db_lock: threading.RLock | None = None,
        vault: CompanyVault | None = None,
        store_dir: Path | None = None,
        on_worker_finished: Callable[[], None] | None = None,
    ) -> None:
        self._conn = conn
        self._company_id = company_id
        self._gateway = gateway
        self._runner = runner
        self._desk_opener = desk_opener
        self._lease_duration_ns = max(1_000_000_000, int(lease_duration_ns))
        if lease_renew_interval_s is not None:
            self._lease_renew_interval_s = max(0.05, float(lease_renew_interval_s))
        else:
            self._lease_renew_interval_s = min(
                30.0, max(0.05, (self._lease_duration_ns / 1_000_000_000.0) / 3.0)
            )
        self._max_attempts = max_attempts
        self._base_backoff_ns = base_backoff_ns
        self._max_agent_daily_inference_minor = max_agent_daily_inference_minor
        self._max_company_daily_inference_minor = max_company_daily_inference_minor
        self._max_parallel_agents = validate_max_parallel_agents(max_parallel_agents)
        self._db_lock = db_lock or threading.RLock()
        self._vault = vault
        self._store_dir = store_dir.absolute() if store_dir is not None else None
        self._on_worker_finished = on_worker_finished
        self._stats_lock = threading.Lock()
        self._memory_finalizer_error_count = 0

        self._active_lock = threading.Lock()
        self._active_workers: dict[
            str, tuple[Future[tuple[InboxItem, RunOutcome]], ActiveShiftState]
        ] = {}
        self._pool: ThreadPoolExecutor | None = None
        self._pool_max_workers: int = self._max_parallel_agents
        self._closed = False

    @property
    def max_parallel_agents(self) -> int:
        return self._max_parallel_agents

    @property
    def active_worker_count(self) -> int:
        with self._active_lock:
            return len(self._active_workers)

    @property
    def memory_finalizer_error_count(self) -> int:
        with self._stats_lock:
            return self._memory_finalizer_error_count

    def snapshot_active_shifts(
        self, *, now_ns: int | None = None
    ) -> list[dict[str, Any]]:
        """Return a thread-safe snapshot of all currently executing shifts."""
        ts = now_ns if now_ns is not None else time_ns()
        with self._active_lock:
            return [
                state.to_dict(now_ns=ts)
                for _fut, state in self._active_workers.values()
            ]

    def _inc_finalizer_errors(self) -> None:
        with self._stats_lock:
            self._memory_finalizer_error_count += 1

    def _ensure_pool_locked(self, required_workers: int) -> ThreadPoolExecutor:
        if self._closed:
            raise RuntimeError("CompanyDispatcher has been shut down")
        target = max(self._pool_max_workers, required_workers)
        if self._pool is None:
            self._pool_max_workers = target
            self._pool = ThreadPoolExecutor(
                max_workers=target,
                thread_name_prefix="sourdough-worker",
            )
        elif target > self._pool_max_workers and not self._active_workers:
            self._pool.shutdown(wait=False)
            self._pool_max_workers = target
            self._pool = ThreadPoolExecutor(
                max_workers=target,
                thread_name_prefix="sourdough-worker",
            )
        return self._pool

    def _notify_worker_done(self, _fut: Future[tuple[InboxItem, RunOutcome]]) -> None:
        cb = self._on_worker_finished
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    def _signal_runner_interrupt(self, run_id: str) -> None:
        cancel_fn = getattr(self._runner, "cancel_run", None) or getattr(
            self._runner, "request_interrupt", None
        )
        if callable(cancel_fn):
            try:
                cancel_fn(run_id)
            except Exception:  # noqa: BLE001
                pass

    def _update_shift_state(
        self,
        run_id: str,
        *,
        phase: ShiftPhase | None = None,
        tool_action: str | None = None,
        tool_ok: bool | None = None,
        inc_tools: bool = False,
    ) -> None:
        now = time_ns()
        with self._active_lock:
            entry = self._active_workers.get(run_id)
            if entry is None:
                return
            state = entry[1]
            state.last_activity_at_ns = now
            if phase is not None:
                state.current_phase = phase
            if tool_action is not None:
                state.last_tool_action = tool_action
            if tool_ok is not None:
                state.last_tool_ok = tool_ok
            if inc_tools:
                state.tool_calls_count += 1

    def _finalize_shift_memory_best_effort(
        self,
        *,
        item: InboxItem,
        outcome: RunOutcome,
        committed_done: bool,
        raw_desk_path: str,
        desk_path: Path,
        resolved_store_dir: Path | None,
        occurred_at_ns: int,
        restricted_scope_thread_key: str | None = None,
        display_name: str = "",
        pre_shift_digests: Mapping[str, str] | None = None,
    ) -> None:
        """Fault-isolated Zone 2 post-shift finalizer: episode append, native Desk scrub/cap/Git commit, FTS5 sync, Dream counter."""
        if not raw_desk_path:
            return
        effective_store_dir = resolved_store_dir or desk_path.parent.parent
        vault = self._vault
        if vault is None:
            gw_vault = getattr(self._gateway, "vault", None)
            vault = (
                gw_vault
                if isinstance(gw_vault, CompanyVault)
                else CompanyVault(use_keychain=False)
            )

        if item.topic == "system:dream_due":
            if outcome.status == "completed" and committed_done:
                try:
                    MemoryIndexStore(effective_store_dir).rebuild_agent_index(
                        self._company_id, item.agent_id, desk_path
                    )
                except Exception as exc:  # noqa: BLE001
                    self._inc_finalizer_errors()
                    log_scrubbed(
                        _LOGGER,
                        logging.WARNING,
                        "dream_post_commit_fts_rebuild_failed",
                        company_id=self._company_id,
                        agent_id=item.agent_id,
                        run_id=item.run_id,
                        error=str(exc),
                    )
            return

        episode_relpath: str | None = None
        try:
            episode_relpath, _res = append_shift_episode(
                desk_root=desk_path,
                item=item,
                outcome=outcome,
                vault=vault,
                occurred_at_ns=occurred_at_ns,
                restricted_scope_thread_key=restricted_scope_thread_key,
            )
        except Exception as exc:  # noqa: BLE001
            self._inc_finalizer_errors()
            log_scrubbed(
                _LOGGER,
                logging.WARNING,
                "shift_episode_append_failed",
                company_id=self._company_id,
                agent_id=item.agent_id,
                run_id=item.run_id,
                error=str(exc),
            )

        native_res: dict[str, Any] = {}
        try:
            native_res = desk_fs.finalize_native_desk_writes(
                desk_path,
                scrub_fn=vault.scrub_text,
                agent_id=item.agent_id,
                display_name=display_name or item.agent_id,
                shift_label=f"shift: {item.topic} ({item.run_id})",
                pre_shift_digests=pre_shift_digests,
                restricted_scope_thread_key=restricted_scope_thread_key,
            )
        except Exception as exc:  # noqa: BLE001
            self._inc_finalizer_errors()
            log_scrubbed(
                _LOGGER,
                logging.WARNING,
                "shift_native_desk_finalize_failed",
                company_id=self._company_id,
                agent_id=item.agent_id,
                run_id=item.run_id,
                error=str(exc),
            )

        try:
            if native_res.get("changed"):
                MemoryIndexStore(effective_store_dir).rebuild_agent_index(
                    self._company_id, item.agent_id, desk_path
                )
            elif episode_relpath is not None:
                MemoryIndexStore(effective_store_dir).sync_file(
                    self._company_id, item.agent_id, desk_path, episode_relpath
                )
        except Exception as exc:  # noqa: BLE001
            self._inc_finalizer_errors()
            log_scrubbed(
                _LOGGER,
                logging.WARNING,
                "shift_episode_fts_sync_failed",
                company_id=self._company_id,
                agent_id=item.agent_id,
                run_id=item.run_id,
                relpath=episode_relpath,
                error=str(exc),
            )

        if outcome.status == "completed" and committed_done:
            try:
                desk_fs.increment_completed_shifts_since_dream(desk_path)
            except Exception as exc:  # noqa: BLE001
                self._inc_finalizer_errors()
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "shift_dream_counter_increment_failed",
                    company_id=self._company_id,
                    agent_id=item.agent_id,
                    run_id=item.run_id,
                    error=str(exc),
                )

    def _check_budget_violation_locked(
        self,
        *,
        agent_id: str,
        is_paid_binding: bool,
        now_ns: int,
    ) -> tuple[str, str] | None:
        """Return (pause_scope_ref, reason) when cash or inference-spend quotas are exhausted."""
        cash_bal = company_cash_balance(self._conn, self._company_id)
        if cash_bal < 0:
            return ("company:all", "company_cash_overdrawn")
        total_spend = inference_spend_minor(self._conn, self._company_id)
        if (is_paid_binding or total_spend > 0) and cash_bal <= 0:
            return ("company:all", "company_cash_exhausted")
        window_start = now_ns - _INFERENCE_QUOTA_WINDOW_NS
        if self._max_company_daily_inference_minor is not None:
            company_24h = inference_spend_minor(
                self._conn, self._company_id, since_ns=window_start
            )
            if company_24h >= self._max_company_daily_inference_minor:
                return ("company:all", "company_inference_quota_exceeded")
        if self._max_agent_daily_inference_minor is not None:
            agent_24h = inference_spend_minor(
                self._conn,
                self._company_id,
                actor_id=agent_id,
                since_ns=window_start,
            )
            if agent_24h >= self._max_agent_daily_inference_minor:
                return (f"agent:{agent_id}", "agent_inference_quota_exceeded")
        return None

    def _claim_shifts_locked(
        self,
        *,
        max_workers: int,
        agent_id: str | None,
        exclude_agent_ids: Sequence[str] = (),
        allow_tier4: bool = True,
        ts: int,
    ) -> list[_ClaimedShiftContext]:
        """Claim up to max_workers due shifts for distinct active agents inside the caller's write_tx."""
        reclaim_expired_runs(
            self._conn,
            self._company_id,
            max_attempts=self._max_attempts,
            base_backoff_ns=self._base_backoff_ns,
            now_ns=ts,
        )
        if is_paused(self._conn, self._company_id, "company:all"):
            return []

        effective_store_dir = self._store_dir or store_dir_from_connection(self._conn)
        claimed_contexts: list[_ClaimedShiftContext] = []

        while len(claimed_contexts) < max_workers:
            tier_cap = 3 if (claimed_contexts or not allow_tier4) else None
            claimed = claim_next_inbox_item(
                self._conn,
                self._company_id,
                agent_id=agent_id,
                exclude_agent_ids=exclude_agent_ids,
                max_priority_tier=tier_cap,
                lease_duration_ns=self._lease_duration_ns,
                now_ns=ts,
            )
            if claimed is None:
                break
            item, _row = claimed
            principal = get_principal(self._conn, self._company_id, item.agent_id)
            raw_binding = principal.get("runtime_binding") or {}
            binding = RuntimeBinding(
                provider=str(raw_binding.get("provider") or "scripted"),
                model=str(raw_binding.get("model") or "gpt-6.2-sol"),
                adapter=str(raw_binding.get("adapter") or "scripted"),
            )
            is_paid_binding = (
                binding.adapter != "scripted" and binding.provider != "scripted"
            )
            violation = self._check_budget_violation_locked(
                agent_id=item.agent_id,
                is_paid_binding=is_paid_binding,
                now_ns=ts,
            )
            if violation is not None:
                pause_scope, reason = violation
                revert_claimed_run(
                    self._conn, self._company_id, item.run_id, reason=reason, now_ns=ts
                )
                if not is_paused(self._conn, self._company_id, pause_scope):
                    activate_pause(
                        self._conn,
                        self._company_id,
                        triggered_by=self._company_id,
                        reason=reason,
                        scope_ref=pause_scope,
                        cause_category="safety_hold",
                        now_ns=ts,
                    )
                if pause_scope == "company:all":
                    for prev in claimed_contexts:
                        revert_claimed_run(
                            self._conn,
                            self._company_id,
                            prev.item.run_id,
                            reason=reason,
                            now_ns=ts,
                        )
                    return []
                if agent_id is not None:
                    break
                continue

            raw_desk_path = str(principal.get("desk_path") or "").strip()
            desk_path: Path | None = None
            excluded_desk_paths: tuple[str, ...] = ()
            memory_md_readonly = False
            restricted_scope_tk_claim: str | None = None
            if raw_desk_path:
                try:
                    desk_path = desk_fs.resolve_desk_root(
                        effective_store_dir,
                        raw_desk_path,
                        principal_id=item.agent_id,
                    )
                except DomainRefused:
                    desk_path = None
            if desk_path is not None:
                # Recover & scrub any unfinalized restricted shift guard from a prior crash BEFORE computing exclusions!
                gw_vault = self._vault or getattr(self._gateway, "vault", None)
                scrub_cb = (
                    gw_vault.scrub_text if isinstance(gw_vault, CompanyVault) else None
                )
                desk_fs.recover_stale_restricted_shift_guard(
                    desk_path, scrub_fn=scrub_cb
                )
                sc_kind, sc_tk, _sc_ref = resolve_item_channel_scope(
                    self._conn,
                    self._company_id,
                    topic=item.topic,
                    resource_ref=item.resource_ref,
                    payload=item.payload,
                    bundled_events=item.bundled_events,
                )
                memory_md_readonly = sc_kind == "members"
                restricted_scope_tk_claim = sc_tk if sc_kind == "members" else None
                manifest = desk_fs.read_scope_manifest(desk_path)
                excluded_set = {
                    rel
                    for rel, owner_tk in manifest.items()
                    if not (sc_kind == "members" and sc_tk == owner_tk)
                }
                # Also deny raw OS filesystem reads of daily logs containing restricted episodes unauthorized for this shift.
                restricted_refs: set[str] = set()
                restricted_tks: set[str] = set()
                for ch in interactions.list_channels(self._conn, self._company_id):
                    if str(ch.get("visibility") or "company") == "members":
                        cid_ch = str(ch["channel_id"])
                        restricted_refs.add(f"channel:{cid_ch}")
                        restricted_tks.add(
                            desk_fs.derive_thread_key(
                                topic="message:posted",
                                resource_ref=f"channel:{cid_ch}",
                                payload={"channel_id": cid_ch},
                                run_id="",
                            )
                        )
                allowed_daily_tk = sc_tk if sc_kind == "members" else None
                for rel_d, dpath, _dst in desk_fs.iter_episode_files(desk_path):
                    try:
                        dtext = desk_fs.read_text_strict(desk_path, dpath, label=rel_d)
                    except DomainRefused:
                        excluded_set.add(rel_d)
                        continue
                    if any(
                        desk_fs.is_restricted_daily_section(
                            sec,
                            restricted_resource_refs=frozenset(restricted_refs),
                            restricted_thread_keys=frozenset(restricted_tks),
                            allowed_thread_key=allowed_daily_tk,
                        )
                        for _s, _e, sec in desk_fs.split_daily_log_sections(dtext)
                    ):
                        excluded_set.add(rel_d)
                excluded_desk_paths = tuple(sorted(excluded_set))

            claimed_contexts.append(
                _ClaimedShiftContext(
                    item=item,
                    binding=binding,
                    is_paid_binding=is_paid_binding,
                    raw_desk_path=raw_desk_path,
                    desk_path=desk_path,
                    resolved_store_dir=effective_store_dir,
                    display_name=str(principal.get("display_name") or item.agent_id),
                    excluded_desk_paths=excluded_desk_paths,
                    memory_md_readonly=memory_md_readonly,
                    restricted_scope_thread_key=restricted_scope_tk_claim,
                )
            )
            if item.priority_tier == 4:
                break

        return claimed_contexts

    def _execute_claimed_shift(
        self,
        ctx: _ClaimedShiftContext,
        *,
        now_ns: int | None = None,
    ) -> tuple[InboxItem, RunOutcome]:
        """Execute one already-claimed shift strictly outside db_lock, then settle Ledger & memory."""
        item = ctx.item
        binding = ctx.binding
        is_paid_binding = ctx.is_paid_binding
        raw_desk_path = ctx.raw_desk_path
        desk_path = ctx.desk_path

        actor = CallerPrincipal(
            company_id=self._company_id,
            principal_id=item.agent_id,
            kind="agent",
            run_id=item.run_id,
            fencing_token=item.fencing_token,
        )
        gw_client: GatewayClient = _BoundGatewayClient(
            self._gateway,
            actor,
            on_tool_start=lambda act: self._update_shift_state(
                item.run_id, phase="tool_call", tool_action=act
            ),
            on_tool_end=lambda act, ok: self._update_shift_state(
                item.run_id,
                phase="thinking",
                tool_action=act,
                tool_ok=ok,
                inc_tools=True,
            ),
        )

        renew_stop = threading.Event()
        renew_thread: threading.Thread | None = None
        if now_ns is None:

            def _renew_lease_loop() -> None:
                while not renew_stop.wait(self._lease_renew_interval_s):
                    if renew_stop.is_set():
                        return
                    try:
                        with self._db_lock, write_tx(self._conn):
                            renewed = renew_active_run_lease(
                                self._conn,
                                self._company_id,
                                run_id=item.run_id,
                                fencing_token=item.fencing_token,
                                lease_duration_ns=self._lease_duration_ns,
                            )
                        if not renewed:
                            return
                    except Exception as exc:  # noqa: BLE001
                        log_scrubbed(
                            _LOGGER,
                            logging.WARNING,
                            "run_lease_renewal_failed",
                            company_id=self._company_id,
                            agent_id=item.agent_id,
                            run_id=item.run_id,
                            error=str(exc),
                        )
                        return

            renew_thread = threading.Thread(
                target=_renew_lease_loop,
                name=f"sourdough-lease-{item.run_id}",
                daemon=True,
            )
            renew_thread.start()

        dream_preempt_thread: threading.Thread | None = None
        dream_preempt_check: Callable[[], bool] | None = None
        if item.topic == "system:dream_due":

            def _has_dream_preemption() -> bool:
                with self._db_lock:
                    if is_paused(self._conn, self._company_id, "company:all"):
                        return True
                    if is_paused(
                        self._conn, self._company_id, f"agent:{item.agent_id}"
                    ):
                        return True
                    return has_active_foreground_work(self._conn, self._company_id)

            dream_preempt_check = _has_dream_preemption

            def _dream_preempt_watch_loop() -> None:
                while not renew_stop.wait(0.1):
                    if renew_stop.is_set():
                        return
                    try:
                        if _has_dream_preemption():
                            self._signal_runner_interrupt(item.run_id)
                            return
                    except Exception:  # noqa: BLE001
                        return

            dream_preempt_thread = threading.Thread(
                target=_dream_preempt_watch_loop,
                name=f"sourdough-dream-preempt-{item.run_id}",
                daemon=True,
            )
            dream_preempt_thread.start()

        outcome: RunOutcome | None = None
        desk: DeskHandle | None = None
        pre_shift_digests: dict[str, str] | None = (
            desk_fs.snapshot_memory_digests(desk_path)
            if desk_path is not None and item.topic != "system:dream_due"
            else None
        )
        restricted_live_marked = False
        if (
            desk_path is not None
            and ctx.restricted_scope_thread_key
            and pre_shift_digests is not None
        ):
            desk_fs.begin_restricted_shift_guard(
                desk_path,
                run_id=item.run_id,
                scope_thread_key=ctx.restricted_scope_thread_key,
                pre_shift_digests=pre_shift_digests,
            )
            desk_fs.mark_restricted_shift_live(desk_path, item.run_id)
            restricted_live_marked = True
        try:
            self._update_shift_state(item.run_id, phase="thinking")
            if desk_path is None:
                outcome = RunOutcome(
                    status="fatal_error",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                    error_code="missing_desk_path",
                )
            else:
                with self._db_lock:
                    still_active = not is_paused(
                        self._conn, self._company_id, "company:all"
                    ) and not is_paused(
                        self._conn, self._company_id, f"agent:{item.agent_id}"
                    )
                    if still_active:
                        try:
                            verify_active_run(
                                self._conn,
                                self._company_id,
                                principal_id=item.agent_id,
                                run_id=item.run_id,
                                fencing_token=item.fencing_token,
                                now_ns=now_ns,
                            )
                        except RunFenced:
                            still_active = False
                if not still_active:
                    outcome = RunOutcome(
                        status="interrupted",
                        input_tokens=0,
                        cached_input_tokens=0,
                        output_tokens=0,
                        cost_minor=0,
                        error_code="paused",
                    )
                else:
                    try:
                        desk = self._desk_opener(  # type: ignore[call-arg]
                            desk_path,
                            item.run_id,
                            excluded_paths=ctx.excluded_desk_paths,
                            memory_md_readonly=ctx.memory_md_readonly,
                            agent_id=item.agent_id,
                            display_name=ctx.display_name,
                        )
                    except TypeError:
                        desk = self._desk_opener(desk_path, item.run_id)
                    if dream_preempt_check is not None:
                        outcome = self._runner.run_item(
                            item,
                            gw_client,
                            desk,
                            binding,
                            preempt_check=dream_preempt_check,
                        )
                    else:
                        outcome = self._runner.run_item(item, gw_client, desk, binding)
        except Exception as exc:  # noqa: BLE001
            log_scrubbed(
                _LOGGER,
                logging.WARNING,
                "shift_runner_exception",
                company_id=self._company_id,
                agent_id=item.agent_id,
                run_id=item.run_id,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            outcome = RunOutcome(
                status="transient_error",
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                cost_minor=0,
                error_code=f"runner_exception:{type(exc).__name__}",
            )
        finally:
            self._update_shift_state(item.run_id, phase="settling")
            renew_stop.set()
            if renew_thread is not None:
                renew_thread.join(timeout=2.0)
            if dream_preempt_thread is not None:
                dream_preempt_thread.join(timeout=2.0)
            if outcome is None:
                outcome = RunOutcome(
                    status="interrupted",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                    error_code="interrupted",
                )
            # Reclaim any runaway/oversized/over-quota native writes BEFORE SQLite settlement so disk stays free.
            if desk_path is not None and item.topic != "system:dream_due":
                try:
                    desk_fs.reclaim_excess_native_writes(
                        desk_path,
                        pre_shift_digests=pre_shift_digests,
                        scratch_dir=getattr(desk, "scratch_dir", None)
                        if desk is not None
                        else None,
                    )
                except Exception as exc:  # noqa: BLE001
                    log_scrubbed(
                        _LOGGER,
                        logging.WARNING,
                        "shift_pre_settlement_reclaim_failed",
                        company_id=self._company_id,
                        agent_id=item.agent_id,
                        run_id=item.run_id,
                        error=str(exc),
                    )
            settle_ts = now_ns if now_ns is not None else time_ns()
            sibling_interrupted_runs: list[str] = []
            with self._db_lock, write_tx(self._conn):
                settle_provider_cost(
                    self._conn,
                    self._company_id,
                    actor_id=item.agent_id,
                    run_id=item.run_id,
                    cost_minor=outcome.cost_minor,
                    currency=outcome.currency,
                    input_tokens=outcome.input_tokens,
                    cached_input_tokens=outcome.cached_input_tokens,
                    output_tokens=outcome.output_tokens,
                    model=outcome.actual_model or binding.model,
                    provider=outcome.actual_provider or binding.provider,
                    occurred_at_ns=settle_ts,
                )
                settled_row = complete_inbox_item(
                    self._conn,
                    self._company_id,
                    item_id=item.item_id,
                    run_id=item.run_id,
                    outcome=outcome,
                    max_attempts=self._max_attempts,
                    base_backoff_ns=self._base_backoff_ns,
                    now_ns=settle_ts,
                )
                committed_done = str(settled_row.get("state") or "") == "done"
                if outcome.cost_minor > 0:
                    post_violation = self._check_budget_violation_locked(
                        agent_id=item.agent_id,
                        is_paid_binding=is_paid_binding,
                        now_ns=settle_ts,
                    )
                    if post_violation is not None:
                        pause_scope, reason = post_violation
                        if not is_paused(self._conn, self._company_id, pause_scope):
                            activate_pause(
                                self._conn,
                                self._company_id,
                                triggered_by=self._company_id,
                                reason=reason,
                                scope_ref=pause_scope,
                                cause_category="safety_hold",
                                now_ns=settle_ts,
                            )
                        if pause_scope == "company:all":
                            sibling_interrupted_runs = interrupt_running_items(
                                self._conn,
                                self._company_id,
                                cause_category="safety_hold",
                                agent_id=None,
                                now_ns=settle_ts,
                            )
                shift_scope_kind, shift_scope_tk, _shift_ch_ref = (
                    resolve_item_channel_scope(
                        self._conn,
                        self._company_id,
                        topic=item.topic,
                        resource_ref=item.resource_ref,
                        payload=item.payload,
                        bundled_events=item.bundled_events,
                    )
                )
                restricted_scope_tk = (
                    shift_scope_tk if shift_scope_kind == "members" else None
                )
            for sibling_rid in sibling_interrupted_runs:
                self._signal_runner_interrupt(sibling_rid)
            if desk_path is not None:
                try:
                    self._finalize_shift_memory_best_effort(
                        item=item,
                        outcome=outcome,
                        committed_done=committed_done,
                        raw_desk_path=raw_desk_path,
                        desk_path=desk_path,
                        resolved_store_dir=ctx.resolved_store_dir,
                        occurred_at_ns=settle_ts,
                        restricted_scope_thread_key=restricted_scope_tk,
                        display_name=ctx.display_name,
                        pre_shift_digests=pre_shift_digests,
                    )
                finally:
                    if restricted_live_marked:
                        desk_fs.unmark_restricted_shift_live(desk_path, item.run_id)
        return item, outcome

    def reap_completed(self) -> list[tuple[InboxItem, RunOutcome]]:
        """Collect all finished worker futures without blocking on active workers."""
        done_entries: list[tuple[str, Future[tuple[InboxItem, RunOutcome]]]] = []
        with self._active_lock:
            for rid, (fut, _state) in list(self._active_workers.items()):
                if fut.done():
                    self._active_workers.pop(rid, None)
                    done_entries.append((rid, fut))

        results: list[tuple[InboxItem, RunOutcome]] = []
        for rid, fut in done_entries:
            try:
                results.append(fut.result())
            except Exception as exc:  # noqa: BLE001
                log_scrubbed(
                    _LOGGER,
                    logging.WARNING,
                    "dispatcher_worker_future_failed",
                    company_id=self._company_id,
                    run_id=rid,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
        return results

    def dispatch_async(
        self,
        *,
        max_workers: int | None = None,
        agent_id: str | None = None,
        now_ns: int | None = None,
    ) -> tuple[list[tuple[InboxItem, RunOutcome]], int]:
        """Reap completed shifts and launch up to free worker slots without blocking."""
        target_workers = (
            self._max_parallel_agents
            if max_workers is None
            else validate_max_parallel_agents(max_workers)
        )
        completed = self.reap_completed()

        with self._active_lock:
            if self._closed:
                return completed, 0
            active_count = len(self._active_workers)
            active_agent_ids = tuple(
                {st.agent_id for _fut, st in self._active_workers.values()}
            )
            dream_active = any(
                st.priority_tier == 4 for _fut, st in self._active_workers.values()
            )
            free_slots = 0 if dream_active else max(0, target_workers - active_count)
            allow_tier4 = active_count == 0

        if free_slots <= 0:
            return completed, 0

        ts = now_ns if now_ns is not None else time_ns()
        with self._db_lock, write_tx(self._conn):
            claimed = self._claim_shifts_locked(
                max_workers=free_slots,
                agent_id=agent_id,
                exclude_agent_ids=active_agent_ids,
                allow_tier4=allow_tier4,
                ts=ts,
            )
        if not claimed:
            return completed, 0

        launched = 0
        with self._active_lock:
            if self._closed:
                # Roll back newly claimed items if shutdown raced between claim and submit.
                with self._db_lock, write_tx(self._conn):
                    for ctx in claimed:
                        revert_claimed_run(
                            self._conn,
                            self._company_id,
                            ctx.item.run_id,
                            reason="dispatcher_shutting_down",
                            now_ns=ts,
                        )
                return completed, 0
            pool = self._ensure_pool_locked(target_workers)
            now_real = time_ns()
            for ctx in claimed:
                state = ActiveShiftState(
                    run_id=ctx.item.run_id,
                    agent_id=ctx.item.agent_id,
                    item_id=ctx.item.item_id,
                    event_id=ctx.item.event_id,
                    topic=ctx.item.topic,
                    priority_tier=ctx.item.priority_tier,
                    fencing_token=ctx.item.fencing_token,
                    started_at_ns=now_real,
                    last_activity_at_ns=now_real,
                )
                fut = pool.submit(self._execute_claimed_shift, ctx, now_ns=now_ns)
                self._active_workers[ctx.item.run_id] = (fut, state)
                fut.add_done_callback(self._notify_worker_done)
                launched += 1

        return completed, launched

    def wait_for_active(
        self, *, timeout_seconds: float | None = None
    ) -> list[tuple[InboxItem, RunOutcome]]:
        """Wait for all currently active workers to settle and return their outcomes."""
        deadline = (
            monotonic() + max(0.0, float(timeout_seconds))
            if timeout_seconds is not None
            else None
        )
        results: list[tuple[InboxItem, RunOutcome]] = []
        while True:
            with self._active_lock:
                futs = [fut for fut, _st in self._active_workers.values()]
            if not futs:
                break
            remaining = None if deadline is None else max(0.0, deadline - monotonic())
            if remaining is not None and remaining <= 0.0:
                results.extend(self.reap_completed())
                break
            wait(futs, timeout=remaining, return_when=FIRST_COMPLETED)
            results.extend(self.reap_completed())
        return results

    def step_parallel(
        self,
        *,
        max_workers: int | None = None,
        agent_id: str | None = None,
        now_ns: int | None = None,
    ) -> list[tuple[InboxItem, RunOutcome]]:
        """Deterministic synchronous wrapper: claim up to max_workers shifts and wait for this wave."""
        workers = (
            self._max_parallel_agents
            if max_workers is None
            else validate_max_parallel_agents(max_workers)
        )
        ts = now_ns if now_ns is not None else time_ns()
        with self._active_lock:
            active_agent_ids = tuple(
                {st.agent_id for _fut, st in self._active_workers.values()}
            )
        with self._db_lock, write_tx(self._conn):
            claimed = self._claim_shifts_locked(
                max_workers=workers,
                agent_id=agent_id,
                exclude_agent_ids=active_agent_ids,
                allow_tier4=(len(active_agent_ids) == 0),
                ts=ts,
            )
        if not claimed:
            return []
        if len(claimed) == 1:
            ctx = claimed[0]
            now_real = time_ns()
            state = ActiveShiftState(
                run_id=ctx.item.run_id,
                agent_id=ctx.item.agent_id,
                item_id=ctx.item.item_id,
                event_id=ctx.item.event_id,
                topic=ctx.item.topic,
                priority_tier=ctx.item.priority_tier,
                fencing_token=ctx.item.fencing_token,
                started_at_ns=now_real,
                last_activity_at_ns=now_real,
            )
            placeholder: Future[tuple[InboxItem, RunOutcome]] = Future()
            with self._active_lock:
                self._active_workers[ctx.item.run_id] = (placeholder, state)
            try:
                result = self._execute_claimed_shift(ctx, now_ns=now_ns)
            except BaseException as exc:
                with self._active_lock:
                    self._active_workers.pop(ctx.item.run_id, None)
                if not placeholder.done():
                    placeholder.set_exception(exc)
                raise
            else:
                with self._active_lock:
                    self._active_workers.pop(ctx.item.run_id, None)
                if not placeholder.done():
                    placeholder.set_result(result)
                return [result]

        with self._active_lock:
            pool = self._ensure_pool_locked(max(workers, len(claimed)))
            now_real = time_ns()
            wave_futs: list[tuple[str, Future[tuple[InboxItem, RunOutcome]]]] = []
            for ctx in claimed:
                state = ActiveShiftState(
                    run_id=ctx.item.run_id,
                    agent_id=ctx.item.agent_id,
                    item_id=ctx.item.item_id,
                    event_id=ctx.item.event_id,
                    topic=ctx.item.topic,
                    priority_tier=ctx.item.priority_tier,
                    fencing_token=ctx.item.fencing_token,
                    started_at_ns=now_real,
                    last_activity_at_ns=now_real,
                )
                fut = pool.submit(self._execute_claimed_shift, ctx, now_ns=now_ns)
                self._active_workers[ctx.item.run_id] = (fut, state)
                wave_futs.append((ctx.item.run_id, fut))

        results: list[tuple[InboxItem, RunOutcome]] = []
        first_exc: BaseException | None = None
        for rid, fut in wave_futs:
            try:
                results.append(fut.result())
            except BaseException as exc:  # noqa: BLE001
                if first_exc is None:
                    first_exc = exc
            finally:
                with self._active_lock:
                    self._active_workers.pop(rid, None)
        if first_exc is not None:
            raise first_exc
        return results

    def step(
        self,
        *,
        agent_id: str | None = None,
        now_ns: int | None = None,
    ) -> tuple[InboxItem, RunOutcome] | None:
        """Reclaim expired leases, then claim and run at most one eligible Inbox shift synchronously."""
        results = self.step_parallel(max_workers=1, agent_id=agent_id, now_ns=now_ns)
        return results[0] if results else None

    def shutdown(
        self,
        *,
        interrupt_active: bool = True,
        timeout_seconds: float | None = None,
    ) -> list[tuple[InboxItem, RunOutcome]]:
        """Stop accepting new shifts, optionally interrupt running workers, and drain the pool cleanly."""
        with self._active_lock:
            self._closed = True
            active_run_ids = list(self._active_workers.keys())
        if interrupt_active:
            for rid in active_run_ids:
                self._signal_runner_interrupt(rid)
        drained = self.wait_for_active(timeout_seconds=timeout_seconds)
        with self._active_lock:
            still_running = len(self._active_workers)
            pool = self._pool
            if still_running == 0:
                self._pool = None
        if still_running > 0:
            raise RuntimeError(
                f"CompanyDispatcher still has {still_running} active shift(s) after shutdown timeout"
            )
        if pool is not None:
            pool.shutdown(wait=True)
        return drained


__all__ = [
    "ActiveShiftState",
    "CompanyDispatcher",
    "DeskOpener",
    "ShiftPhase",
]
