"""Hardened loopback-only tool-less CLI `LlmGateway` (`codex-cli`, `claude-cli`, `gemini-cli`)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import shutil
import signal
import sys
import tempfile
from typing import TYPE_CHECKING, Final

from sourdough.adapters.llm_cli_protocol import (
    CLI_TURN_OUTPUT_SCHEMA_JSON,
    GEMINI_LOCKED_SETTINGS_JSON,
    CliStreamAccumulator,
    build_cli_argv,
    build_cli_clean_env,
    parse_cli_structured_turn,
    serialize_cli_turn_prompt,
)
from sourdough.adapters.llm_gateway import (
    DEFAULT_RATE_CARDS,
    ModelRateCard,
    calculate_exact_cost_micros,
)
from sourdough.foundation.errors import (
    CliToolEscapeError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.ports import LlmGateway, LlmRequest, LlmResponse, StreamDeltaCallback
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.foundation.types import is_cli_adapter_kind

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sourdough.foundation.types import CancellationToken

_CLI_CANCEL_SIGTERM_GRACE_SECONDS: Final[float] = 0.5
_CLI_STDERR_DRAIN_GRACE_SECONDS: Final[float] = 1.0
_CLI_SYSTEM_PROMPT_TOKEN_RESERVE: Final[int] = 16_384
_MAX_STDERR_BYTES: Final[int] = 64 * 1024


def _cli_err(
    code: str, msg: str, *, retryable: bool = False, unknown: bool = False
) -> ServiceUnavailableError:
    return ServiceUnavailableError(
        code, msg, retryable=retryable, details={"usage_unknown": True} if unknown else {}
    )


def _aborted(in_t: int = 0, out_t: int = 0, cost: int = 0) -> LlmResponse:
    return LlmResponse("", (), in_t, out_t, cost, aborted=True, cost_basis="cli_subscription")


def _write_0600(path: pathlib.Path, content: str) -> None:
    with os.fdopen(
        os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8"
    ) as fh:
        fh.write(content)


def _escape_sbpl_path(path: pathlib.Path) -> str:
    resolved = str(path.resolve())
    if any(ch in resolved for ch in ("\n", "\r", "\x00")):
        raise ValidationError("invalid_containment_path", "Path contains control characters.")
    return resolved.replace("\\", "\\\\").replace('"', '\\"')


def _build_denied_paths(data_dir: pathlib.Path | None) -> tuple[pathlib.Path, ...]:
    home = pathlib.Path.home()
    return (
        *([data_dir] if data_dir is not None else []),
        *(home / r for r in (".ssh", ".aws", ".gnupg")),
    )


def _wrap_os_containment(
    argv: list[str], *, denied_paths: tuple[pathlib.Path, ...], use_os_sandbox: bool
) -> list[str]:
    if not use_os_sandbox:
        return argv
    if sys.platform == "darwin" and pathlib.Path("/usr/bin/sandbox-exec").is_file():
        rules = ["(version 1)", "(allow default)"]
        for p in denied_paths:
            esc = _escape_sbpl_path(p)
            rules.extend(
                (f'(deny file-read* (subpath "{esc}"))', f'(deny file-write* (subpath "{esc}"))')
            )
        return ["/usr/bin/sandbox-exec", "-p", "\n".join(rules), "--", *argv]
    if sys.platform.startswith("linux") and (bwrap := shutil.which("bwrap")) is not None:
        prefix = [bwrap, "--bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
        for p in denied_paths:
            if (resolved := p.resolve()).is_dir():
                prefix.extend(["--tmpfs", str(resolved)])
        return [*prefix, "--", *argv]
    raise _cli_err(
        "cli_os_containment_unavailable",
        "OS containment requested (`use_os_sandbox=True`) but neither `/usr/bin/sandbox-exec` "
        "(macOS) nor `bwrap` (Linux) is available.",
    )


def _kill_pgid(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pid, sig)


async def _wait_for_exit(proc: asyncio.subprocess.Process) -> int:
    while proc.returncode is None:
        await asyncio.sleep(0.025)
    return proc.returncode


async def _terminate_process_group(proc: asyncio.subprocess.Process, *, graceful: bool) -> None:
    if proc.returncode is None and graceful:
        _kill_pgid(proc.pid, signal.SIGTERM)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_wait_for_exit(proc), timeout=_CLI_CANCEL_SIGTERM_GRACE_SECONDS)
    _kill_pgid(proc.pid, signal.SIGKILL)
    with contextlib.suppress(TimeoutError, OSError, ProcessLookupError, asyncio.CancelledError):
        await asyncio.wait_for(proc.wait(), timeout=1.0)


async def _write_stdin_safe(stdin: asyncio.StreamWriter | None, prompt_bytes: bytes) -> None:
    if stdin is None:
        return
    try:
        stdin.write(prompt_bytes)
        await stdin.drain()
    except BrokenPipeError, ConnectionResetError, OSError:
        return
    finally:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            stdin.close()


async def _drain_stderr_bounded(stream: asyncio.StreamReader | None) -> bytes:
    if stream is None:
        return b""
    buf = bytearray()
    while chunk := await stream.read(4096):
        if len(buf) < _MAX_STDERR_BYTES:
            buf.extend(chunk[: _MAX_STDERR_BYTES - len(buf)])
    return bytes(buf)


async def _read_stdout_jsonl(
    stream: asyncio.StreamReader | None, *, acc: CliStreamAccumulator, max_response_bytes: int
) -> None:
    if stream is None:
        return
    total = 0
    while True:
        try:
            raw = await stream.readline()
        except ValueError as exc:
            raise PayloadTooLargeError(
                "llm_response_too_large", f"CLI line too large: {exc}"
            ) from exc
        if not raw:
            break
        total += len(raw)
        if total > max_response_bytes:
            raise PayloadTooLargeError(
                "llm_response_too_large", f"CLI stdout > {max_response_bytes}B."
            )
        acc.feed_line(raw.decode("utf-8", errors="replace"))


class CliSubprocessLlmGateway:
    """Hardened loopback-only single-turn CLI `LlmGateway` with shadow API-equivalent costing."""

    def __init__(
        self,
        *,
        data_dir: pathlib.Path | None,
        allow_local_cli_llm: bool,
        rate_cards: Mapping[str, ModelRateCard] | None = None,
        timeout_seconds: float = 120.0,
        max_response_bytes: int = 10 * 1024 * 1024,
        use_os_sandbox: bool = True,
    ) -> None:
        """Initialize tool-less CLI gateway (refuses calls unless `allow_local_cli_llm=True`)."""
        self._data_dir = data_dir
        self._allow_local_cli_llm = allow_local_cli_llm
        self._rates: dict[str, ModelRateCard] = dict(DEFAULT_RATE_CARDS)
        if rate_cards is not None:
            self._rates.update(rate_cards)
        self._timeout = timeout_seconds
        self._max_response_bytes = max(1024, max_response_bytes)
        self._use_os_sandbox = use_os_sandbox

    def _rate_for(self, model: str) -> ModelRateCard:
        if (rate := self._rates.get(model)) is None:
            raise ValidationError(
                "unknown_model_rate_card",
                f"No rate card configured for model '{model}'; refusing to record $0 cost.",
            )
        return rate

    def estimate_max_cost_micros(self, request: LlmRequest) -> int:
        """Compute conservative API-equivalent shadow `call_max_micros` using output ceiling."""
        rate = self._rate_for(request.model)
        prompt_bytes = len(serialize_cli_turn_prompt(request, nonce="0" * 16).encode("utf-8"))
        est_in = max(1, prompt_bytes + _CLI_SYSTEM_PROMPT_TOKEN_RESERVE)
        est_out = max(request.max_output_tokens, rate.max_output_tokens_ceiling)
        cache_write = est_in if request.adapter_kind == "claude-cli" else 0
        return calculate_exact_cost_micros(
            rate=rate,
            input_tokens=est_in,
            output_tokens=est_out,
            cache_creation_input_tokens=cache_write,
        )

    def _resolve_binary(self, request: LlmRequest) -> str:
        raw_bin = (request.cli_binary or "").strip()
        if not raw_bin:
            raise _cli_err("cli_binary_not_configured", "No CLI binary configured.")
        if (resolved := shutil.which(raw_bin)) is None:
            raise _cli_err("cli_binary_not_found", f"CLI binary {raw_bin!r} not found.")
        return resolved

    async def complete(
        self,
        request: LlmRequest,
        *,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LlmResponse:
        """Execute one contained tool-less CLI inference turn with live watchdog and shadow cost."""
        if not self._allow_local_cli_llm:
            raise ValidationError("local_cli_llm_disabled", "Local CLI LLM inference is disabled.")
        if not is_cli_adapter_kind(request.adapter_kind):
            raise ValidationError("unsupported_cli_adapter", f"Not CLI: {request.adapter_kind!r}.")
        rate = self._rate_for(request.model)
        if cancel_token is not None and cancel_token.is_cancelled:
            return _aborted()

        binary_path = self._resolve_binary(request)
        turn_dir = pathlib.Path(tempfile.mkdtemp(prefix="sourdough-cli-")).resolve()
        try:
            turn_dir.chmod(0o700)
            empty_cwd, tmp_dir = turn_dir / "cwd", turn_dir / "tmp"
            empty_cwd.mkdir(mode=0o700)
            tmp_dir.mkdir(mode=0o700)
            schema_path = turn_dir / "schema.json"
            _write_0600(schema_path, CLI_TURN_OUTPUT_SCHEMA_JSON)
            gemini_cfg = (
                turn_dir / "gemini_settings.json" if request.adapter_kind == "gemini-cli" else None
            )
            if gemini_cfg is not None:
                _write_0600(gemini_cfg, GEMINI_LOCKED_SETTINGS_JSON)
            wrapped = _wrap_os_containment(
                build_cli_argv(
                    request, binary_path=binary_path, empty_cwd=empty_cwd, schema_path=schema_path
                ),
                denied_paths=_build_denied_paths(self._data_dir),
                use_os_sandbox=self._use_os_sandbox,
            )
            return await self._run_contained_process(
                wrapped_argv=wrapped,
                cwd=empty_cwd,
                env=build_cli_clean_env(request.adapter_kind, tmp_dir, gemini_cfg),
                prompt_bytes=serialize_cli_turn_prompt(request).encode("utf-8"),
                request=request,
                rate=rate,
                cancel_token=cancel_token,
                on_delta=on_delta,
            )
        finally:
            shutil.rmtree(turn_dir, ignore_errors=True)

    async def _cleanup_process(
        self, proc: asyncio.subprocess.Process, tasks: tuple[asyncio.Task[object] | None, ...]
    ) -> None:
        if proc.stdin is not None:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                proc.stdin.close()
        _kill_pgid(proc.pid, signal.SIGKILL)
        with contextlib.suppress(TimeoutError, OSError, ProcessLookupError, asyncio.CancelledError):
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        for task in tasks:
            if task is None:
                continue
            if not task.done():
                task.cancel()
            with contextlib.suppress(
                asyncio.CancelledError, CliToolEscapeError, PayloadTooLargeError, OSError
            ):
                await task

    async def _finish_after_stdout_or_exit(
        self,
        proc: asyncio.subprocess.Process,
        *,
        stdout_task: asyncio.Task[None],
        wait_task: asyncio.Task[int],
        cancel_task: asyncio.Task[str] | None,
        stderr_task: asyncio.Task[bytes],
    ) -> tuple[int | None, bytes]:
        if wait_task.done() and not stdout_task.done():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(stdout_task), timeout=0.2)
            _kill_pgid(proc.pid, signal.SIGKILL)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(stdout_task), timeout=1.0)
        if stdout_task.done():
            try:
                stdout_task.result()
            except CliToolEscapeError, PayloadTooLargeError:
                await _terminate_process_group(proc, graceful=False)
                raise
        if not wait_task.done():
            waiters: set[asyncio.Task[object]] = {wait_task} | (
                {cancel_task} if cancel_task is not None else set()
            )
            done, _ = await asyncio.wait(waiters, timeout=5.0, return_when=asyncio.FIRST_COMPLETED)
            if cancel_task is not None and cancel_task in done:
                await _terminate_process_group(proc, graceful=True)
                return None, b""
            if wait_task not in done:
                await _terminate_process_group(proc, graceful=False)
        rc = wait_task.result() if wait_task.done() else (proc.returncode or -signal.SIGKILL)
        _kill_pgid(proc.pid, signal.SIGKILL)
        try:
            stderr_bytes = await asyncio.wait_for(
                asyncio.shield(stderr_task), timeout=_CLI_STDERR_DRAIN_GRACE_SECONDS
            )
        except TimeoutError:
            stderr_bytes = b""
        return rc, stderr_bytes

    async def _run_contained_process(
        self,
        *,
        wrapped_argv: list[str],
        cwd: pathlib.Path,
        env: dict[str, str],
        prompt_bytes: bytes,
        request: LlmRequest,
        rate: ModelRateCard,
        cancel_token: CancellationToken | None,
        on_delta: StreamDeltaCallback | None,
    ) -> LlmResponse:
        proc = await asyncio.create_subprocess_exec(
            *wrapped_argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            env=env,
            start_new_session=True,
            limit=1024 * 1024,
        )
        acc = CliStreamAccumulator(adapter_kind=request.adapter_kind)
        stdin_task = asyncio.create_task(_write_stdin_safe(proc.stdin, prompt_bytes))
        stderr_task = asyncio.create_task(_drain_stderr_bounded(proc.stderr))
        stdout_task = asyncio.create_task(
            _read_stdout_jsonl(proc.stdout, acc=acc, max_response_bytes=self._max_response_bytes)
        )
        wait_task = asyncio.create_task(_wait_for_exit(proc))
        cancel_task = asyncio.create_task(cancel_token.wait()) if cancel_token is not None else None
        try:
            waiters: set[asyncio.Task[object]] = {stdout_task, wait_task} | (
                {cancel_task} if cancel_task is not None else set()
            )
            done, _ = await asyncio.wait(
                waiters, timeout=self._timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if cancel_task is not None and cancel_task in done:
                await _terminate_process_group(proc, graceful=True)
                return self._aborted_with_acc_usage(acc, rate)
            if not (done & {stdout_task, wait_task}):
                await _terminate_process_group(proc, graceful=False)
                msg = f"CLI '{request.adapter_kind}' exceeded {self._timeout}s timeout."
                raise _cli_err("cli_llm_timeout", msg, retryable=True, unknown=True)
            rc, stderr_bytes = await self._finish_after_stdout_or_exit(
                proc,
                stdout_task=stdout_task,
                wait_task=wait_task,
                cancel_task=cancel_task,
                stderr_task=stderr_task,
            )
            if rc is None:
                return self._aborted_with_acc_usage(acc, rate)
        finally:
            await self._cleanup_process(
                proc, (cancel_task, wait_task, stdin_task, stdout_task, stderr_task)
            )
        return await self._finalize_response(
            rc, acc, stderr_bytes, request, rate, cancel_token, on_delta
        )

    def _cost_for_acc(
        self, acc: CliStreamAccumulator, rate: ModelRateCard, *, in_t: int, out_t: int
    ) -> int:
        return calculate_exact_cost_micros(
            rate=rate,
            input_tokens=in_t,
            output_tokens=out_t,
            cached_input_tokens=acc.cached_input_tokens,
            cache_creation_input_tokens=acc.cache_creation_input_tokens,
        )

    def _aborted_with_acc_usage(
        self, acc: CliStreamAccumulator, rate: ModelRateCard
    ) -> LlmResponse:
        if acc.input_tokens is not None and acc.output_tokens is not None:
            return _aborted(
                acc.input_tokens,
                acc.output_tokens,
                self._cost_for_acc(acc, rate, in_t=acc.input_tokens, out_t=acc.output_tokens),
            )
        return _aborted()

    async def _finalize_response(
        self,
        rc: int,
        acc: CliStreamAccumulator,
        stderr_bytes: bytes,
        request: LlmRequest,
        rate: ModelRateCard,
        cancel_token: CancellationToken | None,
        on_delta: StreamDeltaCallback | None,
    ) -> LlmResponse:
        if cancel_token is not None and cancel_token.is_cancelled:
            return self._aborted_with_acc_usage(acc, rate)
        if rc != 0 or acc.error_message is not None:
            raw_hint = acc.error_message or stderr_bytes.decode("utf-8", errors="replace").strip()
            clean = SecretScrubber().scrub_text(raw_hint)[:400]
            msg = f"CLI '{request.adapter_kind}' failed (exit={rc}): {clean}"
            raise _cli_err("cli_llm_failed", msg, unknown=True)
        if (raw_payload := acc.resolved_payload()) is None:
            msg = f"CLI '{request.adapter_kind}' exited without output."
            raise _cli_err("llm_invalid_json", msg, unknown=True)
        if acc.input_tokens is None or acc.output_tokens is None:
            msg = f"CLI '{request.adapter_kind}' omitted token usage."
            raise _cli_err("llm_usage_missing", msg, unknown=True)
        text, tool_calls = parse_cli_structured_turn(raw_payload, request.tools)
        cost = self._cost_for_acc(acc, rate, in_t=acc.input_tokens, out_t=acc.output_tokens)
        if (
            on_delta is not None
            and text
            and (cancel_token is None or not cancel_token.is_cancelled)
        ):
            await on_delta(text)
            if cancel_token is not None and cancel_token.is_cancelled:
                return _aborted(acc.input_tokens, acc.output_tokens, cost)
        return LlmResponse(
            text,
            tool_calls,
            acc.input_tokens,
            acc.output_tokens,
            cost,
            provider_opaque_json=None,
            cost_basis="cli_subscription",
        )


class CompositeLlmGateway:
    """Routes HTTP-native requests to `http_gateway` and local CLI requests to `cli_gateway`."""

    def __init__(self, *, http_gateway: LlmGateway, cli_gateway: LlmGateway) -> None:
        """Bind both HTTP and explicit local CLI gateways behind Port 6 (`LlmGateway`)."""
        self._http, self._cli = http_gateway, cli_gateway

    def _delegate(self, adapter_kind: str) -> LlmGateway:
        return self._cli if is_cli_adapter_kind(adapter_kind) else self._http

    def estimate_max_cost_micros(self, request: LlmRequest) -> int:
        """Delegate pre-call budget estimation to the matching HTTP or CLI gateway."""
        return self._delegate(request.adapter_kind).estimate_max_cost_micros(request)

    async def complete(
        self,
        request: LlmRequest,
        *,
        cancel_token: CancellationToken | None = None,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LlmResponse:
        """Delegate model invocation to the matching HTTP or CLI gateway."""
        return await self._delegate(request.adapter_kind).complete(
            request, cancel_token=cancel_token, on_delta=on_delta
        )
