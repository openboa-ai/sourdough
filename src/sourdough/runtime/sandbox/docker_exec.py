"""Docker API exec handle with process-group kill and dynamic timeout propagation."""

from __future__ import annotations

import threading
import time
from typing import Any

from sourdough.foundation.contracts.sandbox import ExecResult


class DockerExecHandle:
    """Handle wrapping a Docker API exec instance with real process-group kill semantics."""

    def __init__(self, client: Any, container: Any, exec_id: str, timeout_seconds: float) -> None:
        self._client = client
        self._container = container
        self.exec_id = exec_id
        self._timeout = timeout_seconds
        self._cancelled = threading.Event()
        self._done = threading.Event()
        self._stdout = b""
        self._stderr = b""
        self._exit_code = -1
        set_timeout = getattr(self._client.api, "set_exec_timeout", None)
        if callable(set_timeout):
            set_timeout(self.exec_id, max(30.0, timeout_seconds + 30.0))
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            output = self._client.api.exec_start(self.exec_id, demux=True, stream=False)
            if isinstance(output, tuple) and len(output) == 2:
                self._stdout = output[0] or b""
                self._stderr = output[1] or b""
            elif isinstance(output, bytes):
                self._stdout = output
            inspect = self._client.api.exec_inspect(self.exec_id)
            self._exit_code = int(inspect.get("ExitCode", 0))
        except Exception as exc:
            self._stderr = f"docker exec error: {exc}".encode()
            self._exit_code = 137 if self._cancelled.is_set() else 1
        finally:
            self._done.set()

    def kill(self) -> None:
        """Terminate the running process group inside the container (REQ-SBX-05)."""
        self._cancelled.set()
        try:
            inspect = self._client.api.exec_inspect(self.exec_id)
            pid = inspect.get("Pid")
            if isinstance(pid, int) and pid > 1:
                kill_cmd = (
                    f"kill -TERM -{pid} 2>/dev/null; "
                    f"kill -KILL -{pid} 2>/dev/null || kill -KILL {pid} 2>/dev/null || true"
                )
                self._container.exec_run(["/bin/sh", "-c", kill_cmd])
        except Exception:
            return

    def wait(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float | None = None,
    ) -> ExecResult:
        started = time.monotonic()
        deadline = started + (self._timeout if timeout_seconds is None else timeout_seconds)
        timed_out = False
        while not self._done.wait(timeout=0.05):
            if cancel_event is not None and cancel_event.is_set():
                self.kill()
                break
            if time.monotonic() >= deadline:
                timed_out = True
                self.kill()
                break
        self._done.wait(timeout=2.0)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return ExecResult(
            exit_code=self._exit_code,
            stdout=self._stdout,
            stderr=self._stderr,
            timed_out=timed_out,
            cancelled=self._cancelled.is_set() and not timed_out,
            duration_ms=elapsed_ms,
        )
