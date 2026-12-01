"""Shared isolated subprocess runner for local CLI adapters (process-group isolation & monotonic timeouts)."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path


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


def run_sandboxed_cli_process(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    cancel_event: threading.Event,
    timeout_seconds: float,
    stdin_text: str | None = None,
) -> CliProcessResult:
    """Spawn a CLI subprocess in its own process group with monotonic deadline and clean teardown."""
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


__all__ = ["CliProcessResult", "run_sandboxed_cli_process"]
