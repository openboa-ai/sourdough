"""`HarnessWorker` implementing `WorkerPort` over `HarnessRegistry` + `SandboxProvider`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import stat
import tempfile
import threading
from typing import TYPE_CHECKING, Final

from sourdough.domain.types import (
    CostBasis,
    GuestPaths,
    SandboxLaunchSpec,
    TokenUsage,
    WorkerRunResult,
    WorkerRunSpec,
)
from sourdough.platform.egress.pricing import calculate_cost_micros
from sourdough.platform.harnesses.acp import AcpHarnessDriver, run_acp_session
from sourdough.platform.harnesses.claude import ClaudeHarnessDriver
from sourdough.platform.harnesses.codex import CodexHarnessDriver
from sourdough.platform.harnesses.gemini import GeminiHarnessDriver
from sourdough.platform.harnesses.registry import HarnessDriver, HarnessInvocation, HarnessRegistry
from sourdough.platform.harnesses.scripted import ScriptedHarnessDriver, execute_scripted_run
from sourdough.platform.harnesses.usage import UsageAccumulator, build_genai_span_attributes
from sourdough.platform.host_files import (
    _open_dir_writable_nofollow,
    _rmtree_dir_fd_nofollow,
    rmtree_nofollow_force,
    write_relpath_nofollow,
)
from sourdough.platform.sandbox.env_policy import DIR_NOFOLLOW_FLAGS

_EPHEMERAL_HARNESS_CONFIG_FILES: Final[tuple[str, ...]] = (
    "config.toml",
    "auth.json",
    "mcp.json",
    "settings.json",
)


def scrub_harness_home_ephemeral_files(
    home_dir: pathlib.Path, extra_rel_names: tuple[str, ...] = ()
) -> None:
    """Restore `0700` on `home_dir` and purge ephemeral configs/auth without following links."""
    if not home_dir.exists() or home_dir.is_symlink():
        return
    try:
        parent_fd = os.open(str(home_dir.parent), DIR_NOFOLLOW_FLAGS)
    except OSError:
        return
    try:
        dir_fd = _open_dir_writable_nofollow(parent_fd, home_dir.name)
    except OSError:
        os.close(parent_fd)
        return
    os.close(parent_fd)
    try:
        targets = dict.fromkeys((*_EPHEMERAL_HARNESS_CONFIG_FILES, *extra_rel_names))
        for rel in targets:
            if not rel or "/" in rel or "\\" in rel or rel in {".", ".."}:
                continue
            try:
                st_res = os.lstat(rel, dir_fd=dir_fd)
            except OSError:
                continue
            if stat.S_ISDIR(st_res.st_mode):
                with contextlib.suppress(OSError):
                    _rmtree_dir_fd_nofollow(dir_fd, rel)
            else:
                with contextlib.suppress(OSError):
                    os.unlink(rel, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


if TYPE_CHECKING:
    from collections.abc import Callable

    from sourdough.domain.ports import SandboxProcess, SandboxProvider
    from sourdough.platform.egress.llm_proxy import LlmBudgetProxy
    from sourdough.platform.secrets import SecretScrubber


def build_default_registry() -> HarnessRegistry:
    """Create default open `HarnessRegistry` with `codex`, `claude`, `gemini`, `acp`, `scripted`."""
    reg = HarnessRegistry()
    reg.register(CodexHarnessDriver())
    reg.register(ClaudeHarnessDriver())
    reg.register(GeminiHarnessDriver())
    reg.register(AcpHarnessDriver())
    reg.register(ScriptedHarnessDriver())
    return reg


async def _pump_sandbox_process(
    *,
    proc: SandboxProcess,
    driver: HarnessDriver,
    inv: HarnessInvocation,
    spec: WorkerRunSpec,
    guest: GuestPaths,
    acc: UsageAccumulator,
    on_log: Callable[[str], None],
) -> int:
    async def _read_err() -> None:
        async for line in proc.iter_stderr_lines():
            on_log(f"[stderr] {line}")

    if inv.use_acp_stdio:
        err_task = asyncio.create_task(_read_err())
        try:
            await run_acp_session(proc=proc, spec=spec, guest_paths=guest, acc=acc, on_log=on_log)
        finally:
            try:
                await proc.kill()
            finally:
                try:
                    await asyncio.wait_for(err_task, timeout=2.0)
                except TimeoutError:
                    err_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await err_task
                except BaseException:
                    err_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await err_task
                    raise
        return 0
    await proc.write_stdin_and_close(inv.stdin_payload)

    async def _read_out() -> None:
        async for line in proc.iter_stdout_lines():
            driver.parse_output_line(line, acc)
            on_log(line)

    await asyncio.gather(_read_out(), _read_err())
    return await proc.wait()


async def _idle_watchdog(
    loop: asyncio.AbstractEventLoop,
    *,
    deadline_wall: float,
    idle_limit: float,
    get_pulse_count: Callable[[], int],
) -> None:
    last_active = loop.time()
    seen_count = get_pulse_count()
    poll_step = max(0.05, idle_limit / 4.0)
    while True:
        cur_count = get_pulse_count()
        now = loop.time()
        if cur_count != seen_count:
            seen_count = cur_count
            last_active = now
        remaining = min(deadline_wall - now, (last_active + idle_limit) - now)
        if remaining <= 0:
            return
        await asyncio.sleep(min(remaining, poll_step))


class HarnessWorker:
    """Portable `WorkerPort` delegating containment to `SandboxProvider -> SandboxProcess`."""

    def __init__(
        self,
        *,
        sandbox: SandboxProvider,
        scrubber: SecretScrubber,
        registry: HarnessRegistry | None = None,
        llm_proxy: LlmBudgetProxy | None = None,
    ) -> None:
        """Bind `WorkerPort` to swappable `SandboxProvider`, open registry, and scrubber."""
        self._sandbox = sandbox
        self._scrubber = scrubber
        self._registry = registry if registry is not None else build_default_registry()
        self._llm_proxy = llm_proxy
        self._lock = threading.RLock()
        self._active_procs: dict[str, SandboxProcess] = {}
        self._active_tasks: dict[str, asyncio.Task[object]] = {}
        self._done_events: dict[str, asyncio.Event] = {}
        self._killed_runs: set[str] = set()

    @property
    def registry(self) -> HarnessRegistry:
        """Return the open `HarnessRegistry`."""
        return self._registry

    def default_provider_for_harness(self, harness: str) -> str | None:
        """Look up default LLM provider directly from the open `HarnessRegistry`."""
        return self._registry.get(harness).default_provider

    def is_run_active(self, run_id: str) -> bool:
        """Return whether `run_id` is currently executing inside this worker."""
        with self._lock:
            return run_id in self._done_events

    async def kill_run(self, run_id: str) -> None:
        """Terminate one active run immediately (`0ms`)."""
        with self._lock:
            proc = self._active_procs.get(run_id)
            task = self._active_tasks.get(run_id)
            if proc is not None or task is not None:
                self._killed_runs.add(run_id)
        if proc is not None:
            await proc.kill()
        if task is not None:
            task.cancel()

    async def wait_or_kill_run(self, run_id: str, *, grace_seconds: float = 10.0) -> None:
        """Wait up to `grace_seconds` for a settled run to flush its closing turn, then kill."""
        with self._lock:
            done_evt = self._done_events.get(run_id)
        if done_evt is None:
            return
        try:
            await asyncio.wait_for(done_evt.wait(), timeout=max(0.0, grace_seconds))
        except TimeoutError:
            await self.kill_run(run_id)

    async def kill_all(self) -> None:
        """Terminate all active runs immediately (`0ms` Company Pause)."""
        with self._lock:
            self._killed_runs.update(self._active_procs.keys())
            self._killed_runs.update(self._active_tasks.keys())
            procs = tuple(self._active_procs.values())
            tasks = tuple(self._active_tasks.values())
        await asyncio.gather(*(p.kill() for p in procs), return_exceptions=True)
        for task in tasks:
            task.cancel()

    async def run(self, spec: WorkerRunSpec) -> WorkerRunResult:
        """Execute one isolated run with scrubbed JSONL logging and lossless token telemetry."""
        driver = self._registry.get(spec.harness)
        self._scrubber.register_run(spec.run_id)
        done_evt = asyncio.Event()
        current_task = asyncio.current_task()
        with self._lock:
            self._done_events[spec.run_id] = done_evt
            if current_task is not None:
                self._active_tasks[spec.run_id] = current_task
        try:
            if driver.driver_id == "scripted":
                return await self._run_scripted(spec)
            return await self._run_sandboxed(spec, driver)
        finally:
            with self._lock:
                self._active_tasks.pop(spec.run_id, None)
                self._active_procs.pop(spec.run_id, None)
                self._done_events.pop(spec.run_id, None)
                self._killed_runs.discard(spec.run_id)
            done_evt.set()
            self._scrubber.finish_run(spec.run_id)

    async def _run_scripted(self, spec: WorkerRunSpec) -> WorkerRunResult:
        try:
            async with asyncio.timeout(spec.timeout_seconds):
                return await execute_scripted_run(spec)
        except TimeoutError:
            return WorkerRunResult(
                exit_code=-9,
                usage=TokenUsage(),
                cost_micros=None,
                cost_basis="unknown_killed",
                timed_out=True,
                killed=True,
                error_message="Scripted run timed out.",
            )
        except asyncio.CancelledError:
            return WorkerRunResult(
                exit_code=-9,
                usage=TokenUsage(),
                cost_micros=None,
                cost_basis="unknown_killed",
                killed=True,
                error_message="Run cancelled.",
            )

    def _resolve_cost(
        self,
        spec: WorkerRunSpec,
        usage: TokenUsage,
        *,
        provider: str | None,
        killed: bool,
        saw_usage: bool,
        usage_priceable: bool = True,
        cache_write_tokens: int = 0,
    ) -> tuple[TokenUsage, int | None, CostBasis]:
        if self._llm_proxy is not None:
            p_usage, p_micros, p_unpriced = self._llm_proxy.get_run_telemetry(spec.run_id)
            if p_usage.input_tokens > 0 or p_usage.output_tokens > 0 or p_unpriced:
                if p_unpriced or p_micros is None:
                    return p_usage, None, ("unknown_killed" if killed else "unpriced_tokens")
                return p_usage, p_micros, ("partial_proxy" if killed else "exact_proxy")
        if killed and not saw_usage:
            return TokenUsage(), None, "unknown_killed"
        if not usage_priceable or (not saw_usage and usage == TokenUsage()):
            return usage, None, ("unknown_killed" if killed else "unpriced_tokens")
        try:
            cost_micros, basis = calculate_cost_micros(
                model=spec.model,
                provider=provider,
                usage=usage,
                cache_write_tokens=cache_write_tokens,
                exact_source=False,
            )
        except ValueError:
            return usage, None, ("unknown_killed" if killed else "unpriced_tokens")
        return usage, cost_micros, basis

    def _create_stage_dir(self, spec: WorkerRunSpec) -> pathlib.Path:
        if spec.harness_home_dir is not None:
            spec.harness_home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            return spec.harness_home_dir
        parent = spec.work_dir.parent
        if parent.name == spec.run_id and parent.is_dir() and not parent.is_symlink():
            stage_dir = parent / "harness-home"
            stage_dir.mkdir(mode=0o700, exist_ok=False)
            return stage_dir
        return pathlib.Path(tempfile.mkdtemp(prefix=f"sd-cfg-{spec.run_id[-8:]}-"))

    def _stage_invocation_files(self, stage_dir: pathlib.Path, inv: HarnessInvocation) -> None:
        scrub_harness_home_ephemeral_files(stage_dir, tuple(rel for rel, _ in inv.staged_files))
        for rel_name, content in inv.staged_files:
            write_relpath_nofollow(stage_dir, rel_name, content.encode("utf-8"), mode=0o600)

    async def _run_sandboxed(self, spec: WorkerRunSpec, driver: HarnessDriver) -> WorkerRunResult:
        stage_dir = self._create_stage_dir(spec)
        proc: SandboxProcess | None = None
        acc = UsageAccumulator()
        spec.log_path.parent.mkdir(parents=True, exist_ok=True)
        log_lines: list[str] = []
        ephemeral_ids: list[str] = []
        staged_rel_names: tuple[str, ...] = ()

        def _append_log(line: str) -> None:
            log_lines.append(self._scrubber.scrub_text(line))

        try:
            guest = self._sandbox.resolve_guest_paths(
                host_work_dir=spec.work_dir,
                company_clone_dir=spec.company_clone_dir,
                staged_config_dir=stage_dir,
                responses_dir=spec.response_spill_dir,
                agent_home_dir=spec.agent_home_dir,
            )
            inv = driver.prepare_invocation(spec, guest)
            all_ephemeral = (
                *inv.ephemeral_secrets,
                *((spec.mcp_token,) if spec.mcp_token else ()),
                *((spec.web_proxy_token,) if spec.web_proxy_token else ()),
            )
            for idx, secret_val in enumerate(all_ephemeral):
                sec_key = f"ephemeral:{spec.run_id}:{idx}"
                self._scrubber.register_secret(sec_key, secret_val)
                ephemeral_ids.append(sec_key)
            staged_rel_names = tuple(rel for rel, _ in inv.staged_files)
            self._stage_invocation_files(stage_dir, inv)
            mount_pair = ((stage_dir, guest.config_dir),) if guest.config_dir else ()
            resp_pair = (
                ((spec.response_spill_dir, guest.responses_dir),)
                if (spec.response_spill_dir is not None and guest.responses_dir is not None)
                else ()
            )
            extra_ro: tuple[tuple[pathlib.Path, str], ...] = (
                resp_pair if inv.writable_config_dir else (*mount_pair, *resp_pair)
            )
            extra_rw: tuple[tuple[pathlib.Path, str], ...] = (
                mount_pair if inv.writable_config_dir else ()
            )
            proc = await self._sandbox.spawn_worker(
                SandboxLaunchSpec(
                    run_id=spec.run_id,
                    work_id=spec.work_id,
                    work_dir=spec.work_dir,
                    command=inv.command,
                    env=inv.env,
                    writable=spec.writable,
                    internal_network=spec.internal_network,
                    company_clone_dir=spec.company_clone_dir,
                    company_clone_writable=spec.writable and spec.company_clone_dir is not None,
                    extra_ro_mounts=extra_ro,
                    extra_rw_mounts=extra_rw,
                    agent_home_dir=spec.agent_home_dir,
                    web_proxy_url=spec.web_proxy_url,
                    no_proxy=spec.no_proxy,
                )
            )
            with self._lock:
                self._active_procs[spec.run_id] = proc
            exit_code, killed, timed_out = await self._execute_with_timeout(
                proc=proc,
                driver=driver,
                inv=inv,
                spec=spec,
                guest=guest,
                acc=acc,
                on_log=_append_log,
            )
            if self._llm_proxy is not None:
                await self._llm_proxy.flush_run_streams(spec.run_id)
            provider = spec.llm_provider or driver.default_provider
            usage, cost_micros, basis = self._resolve_cost(
                spec,
                acc.to_usage(),
                provider=provider,
                killed=killed,
                saw_usage=acc.saw_usage_event,
                usage_priceable=acc.usage_priceable,
                cache_write_tokens=acc.cache_write_tokens,
            )
            span_attrs = build_genai_span_attributes(
                trace_id=spec.trace_id,
                run_id=spec.run_id,
                work_id=spec.work_id,
                agent_slug=spec.agent_slug,
                harness=spec.harness,
                model=spec.model,
                provider=provider,
                usage=usage,
            )
            _append_log(json.dumps({"event": "otel_genai_span", "attributes": span_attrs}))
            spec.log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
            return WorkerRunResult(
                exit_code=exit_code,
                usage=usage,
                cost_micros=cost_micros,
                cost_basis=basis,
                summary=self._scrubber.scrub_text(acc.last_summary) if acc.last_summary else None,
                sandbox_id=proc.sandbox_id,
                session_id=acc.session_id,
                killed=killed,
                timed_out=timed_out,
            )
        finally:
            if proc is not None:
                with contextlib.suppress(OSError):
                    await proc.cleanup()
            for sec_key in ephemeral_ids:
                self._scrubber.revoke_secret(sec_key)
            if spec.persistent_home:
                scrub_harness_home_ephemeral_files(stage_dir, staged_rel_names)
            else:
                rmtree_nofollow_force(stage_dir)

    async def _execute_with_timeout(
        self,
        *,
        proc: SandboxProcess,
        driver: HarnessDriver,
        inv: HarnessInvocation,
        spec: WorkerRunSpec,
        guest: GuestPaths,
        acc: UsageAccumulator,
        on_log: Callable[[str], None],
    ) -> tuple[int, bool, bool]:
        killed = False
        timed_out = False
        exit_code = -1
        loop = asyncio.get_running_loop()
        idle_limit = max(1.0, float(spec.timeout_seconds))
        wall_limit = (
            max(idle_limit, float(spec.max_wall_seconds))
            if spec.max_wall_seconds is not None
            else idle_limit
        )
        deadline_wall = loop.time() + wall_limit
        local_beats = [0]

        def _pulse_count() -> int:
            ext = spec.activity_pulse.count if spec.activity_pulse is not None else 0
            return local_beats[0] + ext

        def _wrapped_log(line: str) -> None:
            local_beats[0] += 1
            if spec.activity_pulse is not None:
                spec.activity_pulse.beat()
            on_log(line)

        pump_task = asyncio.create_task(
            _pump_sandbox_process(
                proc=proc,
                driver=driver,
                inv=inv,
                spec=spec,
                guest=guest,
                acc=acc,
                on_log=_wrapped_log,
            )
        )
        watch_task = asyncio.create_task(
            _idle_watchdog(
                loop,
                deadline_wall=deadline_wall,
                idle_limit=idle_limit,
                get_pulse_count=_pulse_count,
            )
        )
        try:
            done, _pending = await asyncio.wait(
                {pump_task, watch_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if pump_task in done:
                exit_code = pump_task.result()
            else:
                timed_out = True
                killed = True
                exit_code = -9
                await proc.kill()
        except asyncio.CancelledError:
            killed = True
            exit_code = -9
            await proc.kill()
        finally:
            for t in (watch_task, pump_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(watch_task, pump_task, return_exceptions=True)
        with self._lock:
            if spec.run_id in self._killed_runs:
                killed = True
        return exit_code, killed, timed_out
