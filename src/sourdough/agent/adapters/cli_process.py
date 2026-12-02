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
# Kernel RLIMIT_FSIZE cap (2 MiB per file) + live process-group aggregate write watchdog
# preventing single-file or multi-file disk-exhaustion loops from filling the company store.
DEFAULT_CLI_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_CLI_MAX_SHIFT_DELTA_BYTES = 4 * 1024 * 1024
DEFAULT_CLI_MAX_SHIFT_DELTA_FILES = 256
DEFAULT_CLI_MAX_AGGREGATE_BYTES = 12 * 1024 * 1024
DEFAULT_CLI_MAX_AGGREGATE_FILES = 768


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
    quota_exceeded: bool = False
    spawn_error: str | None = None

    @property
    def stdout_text(self) -> str:
        return "".join(self.stdout_lines)


def _measure_watched_paths(
    paths: Sequence[Path],
    *,
    stop_bytes: int | None = None,
    stop_entries: int | None = None,
) -> tuple[int, int]:
    """Return (total_bytes, total_entries) across watched paths, counting EVERY dir, file, symlink, and hardlink."""
    total_bytes = 0
    total_entries = 0
    seen_data_inodes: set[tuple[int, int]] = set()
    seen_dir_inodes: set[tuple[int, int]] = set()
    stack: list[Path] = []

    def _hit_stop() -> bool:
        return (stop_bytes is not None and total_bytes > stop_bytes) or (
            stop_entries is not None and total_entries > stop_entries
        )

    for raw_p in paths:
        try:
            st = os.lstat(raw_p)
        except OSError:
            continue
        is_link = os.path.islink(raw_p)
        total_entries += 1
        key = (st.st_dev, st.st_ino)
        if not is_link and raw_p.is_dir():
            if key not in seen_dir_inodes:
                seen_dir_inodes.add(key)
                stack.append(raw_p)
        else:
            if key not in seen_data_inodes:
                seen_data_inodes.add(key)
                total_bytes += int(st.st_size)
        if _hit_stop():
            return total_bytes, total_entries

    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        is_link = entry.is_symlink()
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    # Count every directory entry (regular files, subdirs, symlinks, and hardlinks) against inode quota.
                    total_entries += 1
                    key = (st.st_dev, st.st_ino)
                    if not is_link and entry.is_dir(follow_symlinks=False):
                        if key not in seen_dir_inodes:
                            seen_dir_inodes.add(key)
                            stack.append(Path(entry.path))
                    else:
                        if key not in seen_data_inodes:
                            seen_data_inodes.add(key)
                            total_bytes += int(st.st_size)
                    if _hit_stop():
                        return total_bytes, total_entries
        except OSError:
            continue
    return total_bytes, total_entries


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
    quota_watch_dirs: Sequence[Path] = (),
    max_shift_delta_bytes: int | None = DEFAULT_CLI_MAX_SHIFT_DELTA_BYTES,
    max_shift_delta_files: int | None = DEFAULT_CLI_MAX_SHIFT_DELTA_FILES,
    max_aggregate_bytes: int | None = DEFAULT_CLI_MAX_AGGREGATE_BYTES,
    max_aggregate_files: int | None = DEFAULT_CLI_MAX_AGGREGATE_FILES,
) -> CliProcessResult:
    """Spawn a CLI subprocess in its own process group with RLIMIT_FSIZE, aggregate disk-quota watchdog, and clean teardown."""
    watched = tuple(p.resolve() for p in quota_watch_dirs)
    base_bytes, base_files = _measure_watched_paths(watched) if watched else (0, 0)

    byte_stop: int | None = None
    if max_shift_delta_bytes is not None:
        byte_stop = base_bytes + max_shift_delta_bytes
    if max_aggregate_bytes is not None:
        byte_stop = (
            max_aggregate_bytes
            if byte_stop is None
            else min(byte_stop, max_aggregate_bytes)
        )
    entry_stop: int | None = None
    if max_shift_delta_files is not None:
        entry_stop = base_files + max_shift_delta_files
    if max_aggregate_files is not None:
        entry_stop = (
            max_aggregate_files
            if entry_stop is None
            else min(entry_stop, max_aggregate_files)
        )

    def _is_quota_exceeded() -> bool:
        if not watched:
            return False
        cur_bytes, cur_files = _measure_watched_paths(
            watched, stop_bytes=byte_stop, stop_entries=entry_stop
        )
        if byte_stop is not None and cur_bytes > byte_stop:
            return True
        if entry_stop is not None and cur_files > entry_stop:
            return True
        return False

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

    step = 0.005 if watched else 0.05
    interrupted = False
    timed_out = False
    quota_exceeded = False
    while proc.poll() is None:
        if cancel_event.is_set():
            interrupted = True
            _signal_process_group(proc, signal.SIGTERM)
            break
        if _is_quota_exceeded():
            quota_exceeded = True
            _signal_process_group(proc, signal.SIGKILL)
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

    # Final post-exit aggregate quota check (catches ultra-fast loops that finish between watchdog ticks).
    if not quota_exceeded and _is_quota_exceeded():
        quota_exceeded = True
        _signal_process_group(proc, signal.SIGKILL)

    # Keep deadline & cancel enforcement active while draining pipes in case surviving
    # descendants inherited stdout/stderr after the direct CLI parent exited.
    if not interrupted and not timed_out and not quota_exceeded:
        while t_out.is_alive() or t_err.is_alive():
            if cancel_event.is_set():
                interrupted = True
                break
            if _is_quota_exceeded():
                quota_exceeded = True
                _signal_process_group(proc, signal.SIGKILL)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                timed_out = True
                break
            cancel_event.wait(min(step, remaining))

    if (
        interrupted
        or timed_out
        or quota_exceeded
        or t_out.is_alive()
        or t_err.is_alive()
    ):
        _signal_process_group(
            proc, signal.SIGKILL if quota_exceeded else signal.SIGTERM
        )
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
        quota_exceeded=quota_exceeded,
    )


__all__ = [
    "CliProcessResult",
    "DEFAULT_CLI_MAX_AGGREGATE_BYTES",
    "DEFAULT_CLI_MAX_AGGREGATE_FILES",
    "DEFAULT_CLI_MAX_FILE_BYTES",
    "DEFAULT_CLI_MAX_SHIFT_DELTA_BYTES",
    "DEFAULT_CLI_MAX_SHIFT_DELTA_FILES",
    "DEFAULT_SHIFT_TIMEOUT_SECONDS",
    "MAX_SHIFT_TIMEOUT_SECONDS",
    "MIN_SHIFT_TIMEOUT_SECONDS",
    "SHIFT_TIMEOUT_ENV_VAR",
    "resolve_shift_timeout_seconds",
    "run_sandboxed_cli_process",
]
