"""Swappable `WorkerPort` adapters (`SubprocessHarnessWorker` and `$0` `ScriptedWorker`)."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import os
import pathlib
import shutil
import signal
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Final, Protocol

from sourdough.domain.errors import InvariantError, ValidationError
from sourdough.domain.types import CostBasis, WorkerSessionRequest, WorkerSessionResult
from sourdough.platform.harness_cli import (
    UsageAccumulator,
    build_harness_argv,
    build_worker_env,
    collect_host_codex_auth_env,
    validate_codex_config_overrides,
    validate_request_fields,
)
from sourdough.platform.llm_codec import DEFAULT_MODEL_RATES
from sourdough.platform.secrets import PemStreamScrubber, SecretScrubber

if TYPE_CHECKING:
    from sourdough.domain.ports import SandboxProvider
    from sourdough.platform.llm_codec import ModelRate

type ScriptedHandler = Callable[[WorkerSessionRequest], Awaitable[WorkerSessionResult]]
_MAX_LINE_BYTES: Final[int] = 2 * 1024 * 1024
_MAX_LOG_BYTES: Final[int] = 16 * 1024 * 1024
_MAX_KILLED_TRACKED: Final[int] = 1024


def _ephemeral_session_scrubber(
    request: WorkerSessionRequest, extra_secrets: Sequence[str] = ()
) -> SecretScrubber:
    tokens = [request.mcp_token, *extra_secrets]
    if request.llm_proxy_token:
        tokens.append(request.llm_proxy_token)
    return SecretScrubber(tokens)


def _session_scrubbers(
    base: SecretScrubber, request: WorkerSessionRequest, extra_secrets: Sequence[str] = ()
) -> tuple[Callable[[str], str], Callable[[str], str]]:
    ephemeral = _ephemeral_session_scrubber(request, extra_secrets)

    def _scrub_single(text: str) -> str:
        return base.scrub_text(ephemeral.scrub_text(text))

    return _scrub_single, PemStreamScrubber(ephemeral, base).scrub_line


def _session_scrubber(base: SecretScrubber, request: WorkerSessionRequest) -> Callable[[str], str]:
    return _session_scrubbers(base, request)[0]


def _record_bounded_kill(killed: collections.OrderedDict[str, None], session_id: str) -> None:
    killed[session_id] = None
    killed.move_to_end(session_id)
    while len(killed) > _MAX_KILLED_TRACKED:
        killed.popitem(last=False)


def _open_log_0600(log_path: pathlib.Path) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(log_path), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _cleanup_temp_paths(
    temp_files: Sequence[pathlib.Path], temp_dirs: Sequence[pathlib.Path]
) -> None:
    for tmp in temp_files:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
    for tdir in temp_dirs:
        shutil.rmtree(tdir, ignore_errors=True)


class _TextWriter(Protocol):
    def write(self, s: str) -> int: ...
    def flush(self) -> None: ...


def _append_bounded_line(buf: bytearray, part: bytes, *, dropping: bool) -> bool:
    if dropping:
        return True
    if len(buf) + len(part) > _MAX_LINE_BYTES:
        buf.extend(part[: _MAX_LINE_BYTES - len(buf)])
        return True
    buf.extend(part)
    return False


async def _stream_process_output(
    stream: asyncio.StreamReader | None,
    *,
    log_fh: _TextWriter,
    scrub: Callable[[str], str],
    acc: UsageAccumulator,
) -> None:
    if stream is None:
        return
    buf = bytearray()
    dropping = False
    written = 0

    def _emit_line(raw: bytes) -> None:
        nonlocal written
        decoded = raw.decode("utf-8", errors="replace")
        # Parse structured usage/cost from the raw line so cross-line PEM log redaction
        # never swallows subsequent usage JSON events; summary is scrubbed on finalization.
        acc.ingest_line(decoded)
        clean = scrub(decoded)
        if written < _MAX_LOG_BYTES:
            line_bytes = (clean + "\n").encode("utf-8")
            rem = _MAX_LOG_BYTES - written
            if len(line_bytes) > rem:
                line_bytes = line_bytes[:rem]
            chunk_str = line_bytes.decode("utf-8", errors="ignore")
            log_fh.write(chunk_str)
            log_fh.flush()
            written += len(line_bytes)

    while chunk := await stream.read(65536):
        start = 0
        while (nl := chunk.find(b"\n", start)) != -1:
            _append_bounded_line(buf, chunk[start:nl], dropping=dropping)
            _emit_line(bytes(buf))
            buf.clear()
            dropping = False
            start = nl + 1
        dropping = _append_bounded_line(buf, chunk[start:], dropping=dropping)
    if buf:
        _emit_line(bytes(buf))


async def _write_stdin_safe(stdin: asyncio.StreamWriter | None, data: bytes) -> None:
    if stdin is None:
        return
    try:
        stdin.write(data)
        with contextlib.suppress(OSError):
            await stdin.drain()
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            stdin.close()
        with contextlib.suppress(OSError):
            await stdin.wait_closed()


class SubprocessHarnessWorker:
    """Native CLI `WorkerPort` delegating execution to `codex`, `claude`, or `gemini`."""

    def __init__(
        self,
        *,
        scrubber: SecretScrubber,
        sandbox: SandboxProvider,
        internal_network: str = "none",
        rate_cards: Mapping[str, ModelRate] | None = None,
        codex_config_overrides: Sequence[tuple[str, str]] = (),
        allow_host_api_keys: bool = False,
        clear_auth_env_vars: Sequence[str] = (),
        force_read_only: bool = False,
    ) -> None:
        """Bind `SecretScrubber`, `SandboxProvider`, rate cards, and optional host overrides."""
        self._scrubber = scrubber
        self._sandbox = sandbox
        self._internal_network = internal_network
        self._rate_cards = dict(rate_cards) if rate_cards is not None else dict(DEFAULT_MODEL_RATES)
        self._codex_config_overrides = validate_codex_config_overrides(codex_config_overrides)
        self._allow_host_api_keys = allow_host_api_keys
        self._clear_auth_env_vars = tuple(clear_auth_env_vars)
        self._force_read_only = force_read_only
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._active_containers: dict[str, str] = {}
        self._killed_sessions: collections.OrderedDict[str, None] = collections.OrderedDict()

    def _resolve_host_auth(self, request: WorkerSessionRequest) -> tuple[dict[str, str], list[str]]:
        if (
            self._allow_host_api_keys
            and not self._sandbox.is_oci
            and request.llm_proxy_url is None
            and request.harness == "codex"
        ):
            return collect_host_codex_auth_env(clear_auth_env_vars=self._clear_auth_env_vars)
        return {}, []

    def _prepare_launch(
        self,
        request: WorkerSessionRequest,
        temp_files: list[pathlib.Path],
        temp_dirs: list[pathlib.Path],
        host_auth_env: Mapping[str, str],
    ) -> tuple[list[str], dict[str, str], str | None]:
        for_oci = self._sandbox.is_oci
        extra_cfg_env: dict[str, str] = {}
        ro_mounts: list[tuple[pathlib.Path, str]] = []
        has_api_key = any(k in host_auth_env for k in ("OPENAI_API_KEY", "CODEX_API_KEY"))
        cli_argv = build_harness_argv(
            request,
            for_oci=for_oci,
            temp_files=temp_files,
            extra_env_out=extra_cfg_env,
            temp_dirs=temp_dirs,
            ro_mounts_out=ro_mounts,
            codex_config_overrides=self._codex_config_overrides,
            allow_host_auth_override=(False if has_api_key else None),
        )
        worker_env = build_worker_env(request, for_oci=for_oci)
        if host_auth_env:
            worker_env.update(host_auth_env)
            worker_env["SOURDOUGH_MCP_TOKEN"] = request.mcp_token
        worker_env.update(extra_cfg_env)
        writable = (not self._force_read_only) and request.mode in {"standard", "blind_research"}
        return self._sandbox.prepare_worker_launch(
            session_id=request.session_id,
            work_dir=pathlib.Path(request.clone_dir),
            command=cli_argv,
            worker_env=worker_env,
            writable=writable,
            internal_network=self._internal_network,
            extra_ro_mounts=tuple(ro_mounts),
            extra_rw_paths=tuple(temp_dirs),
        )

    async def _terminate_resources(
        self, proc: asyncio.subprocess.Process | None, cname: str | None
    ) -> None:
        if cname is not None:
            with contextlib.suppress(OSError, TimeoutError, ValidationError, InvariantError):
                await self._sandbox.kill_worker(cname)
        if proc is not None:
            if cname is None or proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
            if proc.returncode is None:
                with contextlib.suppress(TimeoutError, OSError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)

    async def _verify_and_check_prestart_kill(self, session_id: str) -> WorkerSessionResult | None:
        if session_id in self._killed_sessions:
            self._killed_sessions.pop(session_id, None)
            return WorkerSessionResult(
                exit_code=-9, summary="Session killed before launch.", killed=True
            )
        await self._sandbox.verify_network(self._internal_network)
        if session_id in self._killed_sessions:
            self._killed_sessions.pop(session_id, None)
            return WorkerSessionResult(
                exit_code=-9, summary="Session killed before launch.", killed=True
            )
        return None

    async def run_session(self, request: WorkerSessionRequest) -> WorkerSessionResult:
        """Spawn native harness with stdin prompt, stream scrubbed logs, enforce timeout & reap."""
        validate_request_fields(request)
        host_auth_env, host_auth_secrets = self._resolve_host_auth(request)
        scrub, stream_scrub = _session_scrubbers(self._scrubber, request, host_auth_secrets)
        if (pre := await self._verify_and_check_prestart_kill(request.session_id)) is not None:
            return pre
        temp_files: list[pathlib.Path] = []
        temp_dirs: list[pathlib.Path] = []
        acc = UsageAccumulator(
            request.harness,
            model=request.model,
            rate_cards=self._rate_cards,
            summary_scrub=scrub,
        )
        proc: asyncio.subprocess.Process | None = None
        cname: str | None = None
        timed_out = False
        killed = False
        terminated = False
        try:
            argv, proc_env, cname = self._prepare_launch(
                request, temp_files, temp_dirs, host_auth_env
            )
            log_fd = _open_log_0600(pathlib.Path(request.log_path))
            with os.fdopen(log_fd, "w", encoding="utf-8") as log_fh:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=request.clone_dir,
                    env=proc_env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
                self._active_procs[request.session_id] = proc
                if cname is not None:
                    self._active_containers[request.session_id] = cname
                if request.session_id in self._killed_sessions:
                    killed = True
                    await self._terminate_resources(proc, cname)
                    terminated = True
                else:
                    try:
                        async with asyncio.timeout(request.timeout_seconds):
                            await asyncio.gather(
                                _write_stdin_safe(proc.stdin, request.prompt.encode("utf-8")),
                                _stream_process_output(
                                    proc.stdout, log_fh=log_fh, scrub=stream_scrub, acc=acc
                                ),
                            )
                            await proc.wait()
                            if cname is not None and proc.returncode == 0:
                                # OCI `--rm --init` already reaped the container PID namespace.
                                terminated = True
                    except TimeoutError:
                        timed_out = True
                        killed = True
                        await self._terminate_resources(proc, cname)
                        terminated = True
                    if request.session_id in self._killed_sessions:
                        killed = True
        except BaseException:
            if not terminated:
                terminated = True
                await asyncio.shield(self._terminate_resources(proc, cname))
            raise
        finally:
            if not terminated and (proc is not None or cname is not None):
                terminated = True
                await asyncio.shield(self._terminate_resources(proc, cname))
            self._active_procs.pop(request.session_id, None)
            self._active_containers.pop(request.session_id, None)
            self._killed_sessions.pop(request.session_id, None)
            _cleanup_temp_paths(temp_files, temp_dirs)
        return self._finalize_result(
            proc=proc,
            acc=acc,
            scrub=scrub,
            timed_out=timed_out,
            killed=killed,
            cname=cname,
        )

    def _finalize_result(
        self,
        *,
        proc: asyncio.subprocess.Process | None,
        acc: UsageAccumulator,
        scrub: Callable[[str], str],
        timed_out: bool,
        killed: bool,
        cname: str | None,
    ) -> WorkerSessionResult:
        cost: int | None = None
        basis: CostBasis = "unknown_killed"
        if acc.reported_cost_micros is not None:
            cost, basis = acc.reported_cost_micros, "harness_reported"
        elif acc.saw_usage and not acc.cost_unknown:
            cost, basis = acc.cost_micros, "harness_reported"
        exit_code = (
            -9 if killed else (proc.returncode if proc and proc.returncode is not None else -1)
        )
        return WorkerSessionResult(
            exit_code=exit_code,
            summary=scrub(acc.last_summary),
            input_tokens=acc.input_tokens if acc.saw_usage else None,
            cached_input_tokens=acc.cached_tokens if acc.saw_usage else None,
            output_tokens=acc.output_tokens if acc.saw_usage else None,
            cost_micros=cost,
            cost_basis=basis,
            timed_out=timed_out,
            killed=killed,
            sandbox_id=cname,
        )

    async def kill_session(self, session_id: str) -> None:
        """Immediately kill OCI container (first) and `SIGKILL` live process group."""
        _record_bounded_kill(self._killed_sessions, session_id)
        cname = self._active_containers.get(session_id)
        if cname is not None:
            with contextlib.suppress(OSError, TimeoutError, ValidationError, InvariantError):
                await self._sandbox.kill_worker(cname)
        proc = self._active_procs.get(session_id)
        if proc is not None:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)


class ScriptedWorker:
    """Deterministic `$0` `WorkerPort` for CI contracts and offline black-box evals."""

    def __init__(self, handler: ScriptedHandler, *, scrubber: SecretScrubber | None = None) -> None:
        """Bind async scripted handler and `SecretScrubber`."""
        self._handler = handler
        self._scrubber = scrubber if scrubber is not None else SecretScrubber()
        self._tasks: dict[str, asyncio.Task[WorkerSessionResult]] = {}
        self._killed: collections.OrderedDict[str, None] = collections.OrderedDict()

    async def run_session(self, request: WorkerSessionRequest) -> WorkerSessionResult:
        """Execute scripted handler with timeout, explicit kill vs outer cancel, and scrubbing."""
        scrub = _session_scrubber(self._scrubber, request)
        if request.session_id in self._killed:
            self._killed.pop(request.session_id, None)
            return WorkerSessionResult(
                exit_code=-9,
                summary="Scripted session killed.",
                cost_micros=None,
                cost_basis="unknown_killed",
                killed=True,
            )

        async def _invoke() -> WorkerSessionResult:
            return await self._handler(request)

        task: asyncio.Task[WorkerSessionResult] = asyncio.create_task(_invoke())
        self._tasks[request.session_id] = task
        try:
            async with asyncio.timeout(request.timeout_seconds):
                result = await task
        except TimeoutError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            result = WorkerSessionResult(
                exit_code=-9,
                summary="Scripted session timed out.",
                cost_micros=None,
                cost_basis="unknown_killed",
                timed_out=True,
                killed=True,
            )
        except asyncio.CancelledError:
            if request.session_id in self._killed:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                result = WorkerSessionResult(
                    exit_code=-9,
                    summary="Scripted session killed.",
                    cost_micros=None,
                    cost_basis="unknown_killed",
                    killed=True,
                )
            else:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                raise
        finally:
            self._tasks.pop(request.session_id, None)
            self._killed.pop(request.session_id, None)
        safe_result = replace(result, summary=scrub(result.summary))
        log_fd = _open_log_0600(pathlib.Path(request.log_path))
        with os.fdopen(log_fd, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps({"event": "scripted.completed", "summary": safe_result.summary}) + "\n"
            )
        return safe_result

    async def kill_session(self, session_id: str) -> None:
        """Cancel an active scripted session immediately."""
        _record_bounded_kill(self._killed, session_id)
        task = self._tasks.get(session_id)
        if task is not None and not task.done():
            task.cancel()
