"""Docker API exec handle, process-group kill, and atomic chunked container file writes."""

from __future__ import annotations

import base64
import struct
import threading
import time
from collections.abc import Mapping
from typing import Any, Protocol

import httpx

from sourdough.foundation.contracts.sandbox import ExecResult
from sourdough.foundation.errors import DomainRefused, SourdoughError, ValidationFailedError
from sourdough.foundation.telemetry import get_logger

_DEMUX_HEADER_LEN = 8
_DOCKER_EXEC_ERRORS = (
    SourdoughError,
    httpx.HTTPError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    KeyError,
)


class DockerExecApiProto(Protocol):
    """Minimal Docker Engine exec API surface used by DockerExecHandle."""

    def exec_start(
        self, exec_id: str, *, demux: bool = True, stream: bool = False
    ) -> tuple[bytes, bytes] | bytes: ...

    def exec_inspect(self, exec_id: str) -> Mapping[str, Any]: ...


class DockerExecClientProto(Protocol):
    """Docker client subset exposing `.api` for exec streaming and inspection."""

    @property
    def api(self) -> DockerExecApiProto: ...


class DockerContainerExecProto(Protocol):
    """Docker container subset supporting synchronous `exec_run`."""

    def exec_run(self, cmd: list[str]) -> tuple[int, bytes]: ...


def demux_docker_stream(raw: bytes) -> tuple[bytes, bytes]:
    """Demultiplex Docker Engine 8-byte framed stdout/stderr streams cleanly."""
    if not raw:
        return b"", b""
    stdout_parts: list[bytes] = []
    stderr_parts: list[bytes] = []
    pos = 0
    total = len(raw)
    while pos + _DEMUX_HEADER_LEN <= total:
        stream_type = raw[pos]
        if stream_type not in (1, 2) or raw[pos + 1 : pos + 4] != b"\x00\x00\x00":
            stdout_parts.append(raw[pos:])
            return b"".join(stdout_parts), b"".join(stderr_parts)
        frame_len = int(struct.unpack(">I", raw[pos + 4 : pos + 8])[0])
        end = pos + _DEMUX_HEADER_LEN + frame_len
        if end > total:
            chunk = raw[pos + _DEMUX_HEADER_LEN :]
            (stdout_parts if stream_type == 1 else stderr_parts).append(chunk)
            return b"".join(stdout_parts), b"".join(stderr_parts)
        chunk = raw[pos + _DEMUX_HEADER_LEN : end]
        if stream_type == 1:
            stdout_parts.append(chunk)
        else:
            stderr_parts.append(chunk)
        pos = end
    if pos < total:
        stdout_parts.append(raw[pos:])
    return b"".join(stdout_parts), b"".join(stderr_parts)


_WRITE_CHUNK_BYTES = 48 * 1024
_WRITE_CHUNK_PY = (
    "import base64,os,pathlib,sys;"
    "p=pathlib.Path(sys.argv[1]);"
    "p.parent.mkdir(parents=True,exist_ok=True);"
    "mode='wb' if sys.argv[2]=='0' else 'ab';"
    "tmp=p.with_name(p.name+'.sd_tmp');"
    "open(tmp,mode).write(base64.b64decode(sys.argv[3]));"
    "os.chmod(tmp,0o600);"
    "(os.replace(tmp,p) if sys.argv[4]=='1' else None)"
)


def write_container_file(
    container: DockerContainerExecProto, sandbox_path: str, content: bytes
) -> None:
    """Atomically write bytes to an absolute path inside a running container via chunked exec."""
    if not sandbox_path.startswith("/"):
        raise ValidationFailedError("sandbox_path must be an absolute path inside the sandbox.")
    chunks = [
        content[i : i + _WRITE_CHUNK_BYTES] for i in range(0, len(content), _WRITE_CHUNK_BYTES)
    ] or [b""]
    last_idx = len(chunks) - 1
    for idx, chunk in enumerate(chunks):
        b64 = base64.b64encode(chunk).decode("ascii")
        rc, out = container.exec_run(
            [
                "python3",
                "-c",
                _WRITE_CHUNK_PY,
                sandbox_path,
                "0" if idx == 0 else "1",
                b64,
                "1" if idx == last_idx else "0",
            ]
        )
        if rc != 0:
            detail = out.decode("utf-8", errors="replace") if isinstance(out, bytes) else ""
            raise DomainRefused(
                f"Sandbox write_file failed for '{sandbox_path}' (rc={rc}): {detail}"
            )


class DockerExecHandle:
    """Handle wrapping a Docker API exec instance with real process-group kill semantics."""

    def __init__(
        self,
        client: DockerExecClientProto,
        container: DockerContainerExecProto,
        exec_id: str,
        timeout_seconds: float,
    ) -> None:
        self._client = client
        self._container = container
        self.exec_id = exec_id
        self._timeout = timeout_seconds
        self._cancelled = threading.Event()
        self._done = threading.Event()
        self._result_lock = threading.Lock()
        self._stdout = b""
        self._stderr = b""
        self._exit_code = -1
        self._transport_error = False
        self._logger = get_logger("sourdough.sandbox.docker")
        set_timeout = getattr(self._client.api, "set_exec_timeout", None)
        if callable(set_timeout):
            set_timeout(self.exec_id, max(30.0, timeout_seconds + 30.0))
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        stdout = b""
        stderr = b""
        exit_code = -1
        transport_error = False
        try:
            output = self._client.api.exec_start(self.exec_id, demux=True, stream=False)
            if isinstance(output, tuple) and len(output) == 2:
                stdout = output[0] or b""
                stderr = output[1] or b""
            elif isinstance(output, bytes):
                stdout = output
            inspect = self._client.api.exec_inspect(self.exec_id)
            exit_code = int(inspect.get("ExitCode", 0))
        except _DOCKER_EXEC_ERRORS as exc:
            stderr = f"docker exec error: {exc}".encode()
            cancelled = self._cancelled.is_set()
            exit_code = 137 if cancelled else 1
            transport_error = not cancelled
        finally:
            with self._result_lock:
                self._stdout = stdout
                self._stderr = stderr
                self._exit_code = exit_code
                self._transport_error = transport_error
            self._done.set()

    def kill(self) -> None:
        """Terminate the running process group inside the container."""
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
        except _DOCKER_EXEC_ERRORS as exc:
            self._logger.warning("docker_exec_kill_failed", exec_id=self.exec_id, error=str(exc))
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
        with self._result_lock:
            stdout = self._stdout
            stderr = self._stderr
            exit_code = self._exit_code
            transport_error = self._transport_error
        return ExecResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            cancelled=self._cancelled.is_set() and not timed_out,
            duration_ms=elapsed_ms,
            transport_error=transport_error,
        )
