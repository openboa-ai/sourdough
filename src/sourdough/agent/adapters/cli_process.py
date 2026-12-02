"""Shared isolated subprocess runner for local CLI adapters (process-group isolation & monotonic timeouts)."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

try:
    import resource
except ImportError:  # pragma: no cover - non-POSIX fallback
    resource = None  # type: ignore[assignment]

DEFAULT_SHIFT_TIMEOUT_SECONDS = 300.0
MIN_SHIFT_TIMEOUT_SECONDS = 10.0
MAX_SHIFT_TIMEOUT_SECONDS = 900.0
SHIFT_TIMEOUT_ENV_VAR = "SOURDOUGH_SHIFT_TIMEOUT_SECONDS"
# Kernel RLIMIT_FSIZE cap (16 MiB) preventing size-amplifying commands (fallocate/truncate/dd) from exhausting disk.
DEFAULT_CLI_MAX_FILE_BYTES = 16 * 1024 * 1024


def resolve_shift_timeout_seconds(explicit: float | None = None) -> float:
    """Resolve CLI shift timeout: explicit arg (if set), else bounded env override, else 300s."""
    if explicit is not None:
        return max(0.05, float(explicit))
    raw = os.environ.get(SHIFT_TIMEOUT_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_SHIFT_TIMEOUT_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return DEFAULT_SHIFT_TIMEOUT_SECONDS
    if parsed != parsed:  # NaN guard
        return DEFAULT_SHIFT_TIMEOUT_SECONDS
    return max(MIN_SHIFT_TIMEOUT_SECONDS, min(MAX_SHIFT_TIMEOUT_SECONDS, parsed))


@dataclass(frozen=True)
class CliProcessResult:
    returncode: int | None
    stdout_lines: tuple[str, ...]
    stderr_text: str
    interrupted: bool = False
    timed_out: bool = False
    spawn_error: str | None = None

    @property
    def stdout_text(self) -> str:
        return "".join(self.stdout_lines)


def _signal_process_group(proc: subprocess.Popen[str], sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            if sig == signal.SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except OSError:
            pass


def _build_fsize_preexec(max_file_bytes: int | None) -> Callable[[], None] | None:
    if (
        resource is None
        or max_file_bytes is None
        or max_file_bytes <= 0
        or not hasattr(resource, "RLIMIT_FSIZE")
    ):
        return None
    cap = int(max_file_bytes)

    def _apply_rlimit() -> None:
        try:
            _cur_soft, cur_hard = resource.getrlimit(resource.RLIMIT_FSIZE)
            if cur_hard == resource.RLIM_INFINITY or cap < cur_hard:
                target_hard = cap
            else:
                target_hard = cur_hard
            resource.setrlimit(resource.RLIMIT_FSIZE, (target_hard, target_hard))
        except (OSError, ValueError):
            pass

    return _apply_rlimit


def run_sandboxed_cli_process(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    cancel_event: threading.Event,
    timeout_seconds: float,
    stdin_text: str | None = None,
    max_file_bytes: int | None = DEFAULT_CLI_MAX_FILE_BYTES,
) -> CliProcessResult:
    """Spawn a CLI subprocess in its own process group with RLIMIT_FSIZE cap, monotonic deadline, and clean teardown."""
    preexec_fn = _build_fsize_preexec(max_file_bytes)
    try:
        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.PIPE if stdin_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
            env=dict(env),
            text=True,
            encoding="utf-8",
            start_new_session=True,
            preexec_fn=preexec_fn,
        )
    except OSError as exc:
        return CliProcessResult(
            returncode=None,
            stdout_lines=(),
            stderr_text="",
            spawn_error=f"cli_spawn_failed:{exc.errno or type(exc).__name__}",
        )

    deadline = time.monotonic() + max(0.05, float(timeout_seconds))

    stdout_lines: list[str] = []
    stderr_chunks: list[str] = []

    def _feed_stdin() -> None:
        if stdin_text is None or proc.stdin is None:
            return
        try:
            chunk_size = 16_384
            for offset in range(0, len(stdin_text), chunk_size):
                if cancel_event.is_set() or time.monotonic() >= deadline:
                    break
                proc.stdin.write(stdin_text[offset : offset + chunk_size])
                proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

    def _drain_stdout() -> None:
        if proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                stdout_lines.append(line)
        except (OSError, ValueError):
            pass

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        try:
            stderr_chunks.append(proc.stderr.read())
        except (OSError, ValueError):
            pass

    t_in: threading.Thread | None = None
    if stdin_text is not None and proc.stdin is not None:
        t_in = threading.Thread(target=_feed_stdin, daemon=True)
        t_in.start()
    t_out = threading.Thread(target=_drain_stdout, daemon=True)
    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_out.start()
    t_err.start()

    step = 0.05
    interrupted = False
    timed_out = False
    while proc.poll() is None:
        if cancel_event.is_set():
            interrupted = True
            _signal_process_group(proc, signal.SIGTERM)
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            timed_out = True
            _signal_process_group(proc, signal.SIGTERM)
            break
        cancel_event.wait(min(step, remaining))

    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        _signal_process_group(proc, signal.SIGKILL)
        proc.wait(timeout=2.0)

    # Keep deadline & cancel enforcement active while draining pipes in case surviving
    # descendants inherited stdout/stderr after the direct CLI parent exited.
    if not interrupted and not timed_out:
        while t_out.is_alive() or t_err.is_alive():
            if cancel_event.is_set():
                interrupted = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                timed_out = True
                break
            cancel_event.wait(min(step, remaining))

    if interrupted or timed_out or t_out.is_alive() or t_err.is_alive():
        _signal_process_group(proc, signal.SIGTERM)
        grace_until = time.monotonic() + 0.25
        while (t_out.is_alive() or t_err.is_alive()) and time.monotonic() < grace_until:
            time.sleep(0.02)
        if t_out.is_alive() or t_err.is_alive():
            _signal_process_group(proc, signal.SIGKILL)

    if t_in is not None:
        t_in.join(timeout=1.0)
    t_out.join(timeout=1.0)
    t_err.join(timeout=1.0)
    if proc.stdout is not None and not t_out.is_alive():
        proc.stdout.close()
    if proc.stderr is not None and not t_err.is_alive():
        proc.stderr.close()

    return CliProcessResult(
        returncode=proc.returncode,
        stdout_lines=tuple(stdout_lines),
        stderr_text="".join(stderr_chunks),
        interrupted=interrupted,
        timed_out=timed_out,
    )


__all__ = [
    "CliProcessResult",
    "DEFAULT_SHIFT_TIMEOUT_SECONDS",
    "MAX_SHIFT_TIMEOUT_SECONDS",
    "MIN_SHIFT_TIMEOUT_SECONDS",
    "SHIFT_TIMEOUT_ENV_VAR",
    "resolve_shift_timeout_seconds",
    "run_sandboxed_cli_process",
]
