"""Canonical CompanyRuntime worker for bounded managed paper-window segments."""

from __future__ import annotations

import json
import os
import stat
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import sleep, time_ns

from ..agent_runtime import (
    AgentAdapterRegistry,
    AgentProfileBinding,
    build_default_adapter_registry,
)
from ..work.claims import count_company_runs
from ..runtime.domains import DomainPlugin, load_domain_plugins
from ..runtime.engine import CompanyRuntime
from ..runtime.handlers import (
    build_production_duty_registry,
    build_store_profile_lookup,
)
from ..runtime.registry import RuntimeRefused
from ..ops.supervisor import announce_ready
from ..storage.lease import hold_company_writer
from .engine import VERSION
from .execution import PaperExecution
from .ledger import reconcile_managed_paper_orders
from .nautilus_runtime import paper_venue
from .quotes import MarketJournalQuoteProvider, MarketQuoteProvider
from .window import WindowRefused
from .window_run import register_window_duties
from .window_sampler import WindowSampler


@dataclass(frozen=True)
class PaperWindowSegmentResult:
    """Summary of one bounded canonical paper-window worker segment."""

    window_revision: str
    executed_runs: tuple[str, ...]
    ticks_completed: int
    runs_at_start: int
    runs_at_end: int


def _validate_ready_fd(ready_fd: int | None) -> None:
    if ready_fd is None:
        return
    if ready_fd < 3:
        raise WindowRefused("ready-fd must be an inherited descriptor >= 3")
    try:
        fd_info = os.fstat(ready_fd)
    except OSError as error:
        raise WindowRefused("ready-fd is not an open file descriptor") from error
    if not (stat.S_ISFIFO(fd_info.st_mode) or stat.S_ISREG(fd_info.st_mode)):
        raise WindowRefused("ready-fd must refer to a pipe or regular file")


def _load_profile_overrides(
    profiles_json: Path | None,
) -> dict[str, AgentProfileBinding]:
    if profiles_json is None:
        return {}
    try:
        raw_profiles = json.loads(profiles_json.read_text(encoding="utf-8"))
        if not isinstance(raw_profiles, dict):
            raise RuntimeRefused("profiles-json must be a JSON object")
        overrides: dict[str, AgentProfileBinding] = {}
        for agent_id, spec in raw_profiles.items():
            if not isinstance(spec, dict):
                raise RuntimeRefused(f"Invalid profile binding for agent '{agent_id}'")
            overrides[str(agent_id)] = AgentProfileBinding(**spec)
        return overrides
    except (OSError, ValueError, TypeError, RuntimeRefused) as err:
        raise WindowRefused(f"Invalid profiles-json: {err}") from err


def _resolve_journal_quote_provider(directory: Path) -> MarketQuoteProvider | None:
    resolved = directory.resolve()
    for candidate in (
        resolved / f"nautilus-{VERSION}" / "market.sqlite",
        resolved / "market.sqlite",
    ):
        if candidate.is_file():
            return MarketJournalQuoteProvider(candidate)
    return None


def _resolve_plugins(
    quote_provider: MarketQuoteProvider | None,
    managed_paper_venue: PaperExecution,
    *,
    domain_plugins: Sequence[DomainPlugin] | None,
    plugin_factory: Callable[
        [MarketQuoteProvider | None, PaperExecution | None], DomainPlugin
    ]
    | None,
) -> tuple[DomainPlugin, ...]:
    if domain_plugins is not None:
        resolved_explicit: list[DomainPlugin] = []
        for plugin in domain_plugins:
            binder = getattr(plugin, "with_window_context", None)
            if callable(binder):
                resolved_explicit.append(
                    binder(
                        quote_provider=quote_provider,
                        managed_paper_venue=managed_paper_venue,
                    )
                )
            else:
                resolved_explicit.append(plugin)
        return tuple(resolved_explicit)
    if plugin_factory is not None:
        return (plugin_factory(quote_provider, managed_paper_venue),)
    loaded = load_domain_plugins()
    resolved: list[DomainPlugin] = []
    for plugin in loaded:
        binder = getattr(plugin, "with_window_context", None)
        if callable(binder):
            resolved.append(
                binder(
                    quote_provider=quote_provider,
                    managed_paper_venue=managed_paper_venue,
                )
            )
        else:
            resolved.append(plugin)
    return tuple(resolved)


def run_paper_window_segment(
    store: Path,
    company_id: str,
    directory: Path,
    window_id: str,
    *,
    observe_through_ns: int,
    start_work_before_ns: int,
    budget_from: int,
    turn_budget: int,
    idle_seconds: int,
    profiles_json: Path | None = None,
    ready_fd: int | None = None,
    expected_store_key: tuple[int, int] | None = None,
    lease_directory: Path | None = None,
    adapter_registry: AgentAdapterRegistry | None = None,
    domain_plugins: Sequence[DomainPlugin] | None = None,
    plugin_factory: Callable[
        [MarketQuoteProvider | None, PaperExecution | None], DomainPlugin
    ]
    | None = None,
    clock: Callable[[], int] | None = None,
    poll_interval_seconds: float = 0.25,
    sampler_factory: Callable[[Path, str, int], WindowSampler] = WindowSampler,
) -> PaperWindowSegmentResult:
    """Run one bounded paper-window segment on CompanyRuntime + WindowSampler under one WriterLease."""
    if type(observe_through_ns) is not int or observe_through_ns <= 0:
        raise WindowRefused("observe_through_ns must be a positive integer")
    if type(start_work_before_ns) is not int or start_work_before_ns < 0:
        raise WindowRefused("start_work_before_ns must be a non-negative integer")
    if type(budget_from) is not int or budget_from < 0:
        raise WindowRefused("budget_from must be a non-negative integer")
    if type(turn_budget) is not int or turn_budget < 1:
        raise WindowRefused("turn_budget must be a positive integer")
    if type(idle_seconds) is not int or idle_seconds < 0:
        raise WindowRefused("idle_seconds must be a non-negative integer")
    if poll_interval_seconds <= 0:
        raise WindowRefused("poll_interval_seconds must be positive")
    _validate_ready_fd(ready_fd)

    read_clock = clock or time_ns
    overrides = _load_profile_overrides(profiles_json)
    quote_provider = _resolve_journal_quote_provider(directory)
    venue = paper_venue(store, directory)
    plugins = _resolve_plugins(
        quote_provider,
        venue,
        domain_plugins=domain_plugins,
        plugin_factory=plugin_factory,
    )
    adapters = (
        adapter_registry
        if adapter_registry is not None
        else build_default_adapter_registry()
    )
    profile_lookup = build_store_profile_lookup(store, company_id, overrides=overrides)
    duty_registry = build_production_duty_registry(
        adapter_registry=adapters,
        profile_bindings=profile_lookup,
        domain_plugins=plugins,
    )
    register_window_duties(duty_registry, engine_directory=directory)

    tx_lock = threading.RLock()
    executed: list[str] = []
    ticks = 0

    with hold_company_writer(
        store,
        company_id,
        lease_directory=lease_directory,
        expected_store_key=expected_store_key,
    ) as writer:
        sampler = sampler_factory(directory, window_id, observe_through_ns)
        with sampler.activate(writer, venue, tx_lock=tx_lock) as window:
            if ready_fd is not None:
                announce_ready(ready_fd, writer)

            segment_ceiling = budget_from + turn_budget
            if (
                window.plan.agent_turn_limit is not None
                and window.run_count_at_seal is not None
            ):
                total_ceiling = min(
                    segment_ceiling,
                    window.run_count_at_seal + window.plan.agent_turn_limit,
                )
            else:
                total_ceiling = segment_ceiling

            runtime = CompanyRuntime(
                store,
                company_id,
                duty_registry,
                lease_directory=lease_directory,
                expected_store_key=expected_store_key,
                clock=read_clock,
            )
            started_ns = read_clock()
            idle_deadline_ns = started_ns + idle_seconds * 10**9

            while True:
                now_ns = read_clock()
                current_runs = count_company_runs(store, company_id)
                remaining_budget = max(0, total_ceiling - current_runs)
                can_start_work = now_ns < start_work_before_ns and remaining_budget > 0
                max_dispatches = 1 if can_start_work else 0

                summary = runtime.step_with_writer(
                    writer,
                    max_dispatches=max_dispatches,
                    tx_lock=tx_lock,
                )
                reconcile_managed_paper_orders(
                    writer,
                    venue,
                    now_ns=read_clock(),
                    tx_lock=tx_lock,
                )
                ticks += 1
                executed.extend(summary.executed_runs)

                after_ns = read_clock()
                if after_ns >= observe_through_ns:
                    break
                if (
                    not can_start_work
                    and not summary.executed_runs
                    and after_ns >= idle_deadline_ns
                ):
                    break
                if (
                    summary.executed_runs
                    or summary.woken_items
                    or summary.admitted_items
                ):
                    continue
                remaining_ns = observe_through_ns - after_ns
                sleep(min(poll_interval_seconds, max(0.01, remaining_ns / 10**9)))

            runs_at_end = count_company_runs(store, company_id)
            return PaperWindowSegmentResult(
                window_revision=window.revision,
                executed_runs=tuple(executed),
                ticks_completed=ticks,
                runs_at_start=budget_from,
                runs_at_end=runs_at_end,
            )
