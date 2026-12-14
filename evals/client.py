"""Black-box HTTP client & subprocess harness for `sourdough-server` (`0` `sourdough.*` imports)."""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    import pathlib
    from types import TracebackType


def pick_free_ports(count: int = 2) -> tuple[int, ...]:
    """Allocate `count` distinct ephemeral unused local TCP ports on `127.0.0.1`."""
    sockets: list[socket.socket] = []
    try:
        ports: list[int] = []
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sockets.append(sock)
            ports.append(int(sock.getsockname()[1]))
        return tuple(ports)
    finally:
        for sock in sockets:
            sock.close()


def read_host_token(company_dir: pathlib.Path, *, timeout_seconds: float = 10.0) -> str:
    """Wait for `<company_dir>/host.token` to appear and return the trimmed bearer token."""
    tok_path = company_dir / "host.token"
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if tok_path.is_file():
            raw = tok_path.read_text(encoding="utf-8").strip()
            if len(raw) >= 32:
                return raw
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for host.token at {tok_path}")


class BlackBoxNode:
    """Manages one isolated `sourdough-server` subprocess and its loopback Control Plane client."""

    def __init__(
        self,
        company_dir: pathlib.Path,
        *,
        sandbox: str = "host",
        allow_dev_loopback: bool = True,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self.company_dir = company_dir.resolve()
        self.sandbox = sandbox
        self.allow_dev_loopback = allow_dev_loopback
        self.extra_env = dict(extra_env or {})
        self.control_port, self.worker_port = pick_free_ports(2)
        self.control_url = f"http://127.0.0.1:{self.control_port}"
        self.worker_url = f"http://127.0.0.1:{self.worker_port}"
        self.host_token = ""
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_path = self.company_dir / ".eval-server-stderr.log"
        self._http = httpx.Client(timeout=30.0, trust_env=False)

    def _read_stderr(self) -> str:
        if not self._stderr_path.is_file():
            return ""
        return self._stderr_path.read_text(encoding="utf-8", errors="replace")

    def _wait_until_ready(self, *, ready_timeout: float) -> None:
        proc = self._proc
        if proc is None:
            raise RuntimeError("sourdough-server process was not started")
        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                code = proc.returncode
                err = self._read_stderr()
                raise RuntimeError(f"sourdough-server exited early ({code}): {err}")
            try:
                resp = self._http.get(f"{self.control_url}/healthz")
                if resp.status_code == 200:
                    self.host_token = read_host_token(self.company_dir)
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.05)
        raise TimeoutError(f"sourdough-server did not become healthy on {self.control_url}")

    def start(self, *, ready_timeout: float = 15.0) -> None:
        """Spawn `sourdough-server` as an external subprocess and wait for `/healthz`."""
        self.company_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            sys.executable,
            "-m",
            "sourdough.interface.server",
            "--company-dir",
            str(self.company_dir),
            "--port",
            str(self.control_port),
            "--worker-host",
            "127.0.0.1",
            "--worker-port",
            str(self.worker_port),
            "--sandbox",
            self.sandbox,
            "--log-level",
            "error",
        ]
        if self.allow_dev_loopback:
            cmd.append("--allow-dev-loopback")
        env = dict(os.environ)
        env.update(self.extra_env)
        try:
            with self._stderr_path.open("wb") as err_handle:
                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=err_handle,
                    env=env,
                    start_new_session=True,
                )
            self._wait_until_ready(ready_timeout=ready_timeout)
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        """Gracefully stop the subprocess via SIGTERM (fallback SIGKILL) and remove temp log."""
        try:
            if self._proc is not None:
                if self._proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(self._proc.pid, signal.SIGTERM)
                    try:
                        self._proc.wait(timeout=10.0)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                            os.killpg(self._proc.pid, signal.SIGKILL)
                        with contextlib.suppress(subprocess.TimeoutExpired):
                            self._proc.wait(timeout=5.0)
                self._proc = None
        finally:
            with contextlib.suppress(OSError):
                self._stderr_path.unlink(missing_ok=True)

    def close(self) -> None:
        """Stop server and release HTTP client."""
        try:
            self.stop()
        finally:
            self._http.close()

    def __enter__(self) -> BlackBoxNode:
        try:
            self.start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        self.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, object] | None = None,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        worker_plane: bool = False,
        authenticated: bool = True,
    ) -> httpx.Response:
        """Issue one raw HTTP request against Control Plane or Worker Plane."""
        base = self.worker_url if worker_plane else self.control_url
        hdrs: dict[str, str] = {}
        if authenticated and not worker_plane and self.host_token:
            hdrs["Authorization"] = f"Bearer {self.host_token}"
        if headers:
            hdrs.update(headers)
        return self._http.request(
            method, f"{base}{path}", json=json_body, params=params, headers=hdrs
        )

    def api_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, object] | None = None,
        params: dict[str, str] | None = None,
        expected_status: int | None = None,
    ) -> dict[str, object]:
        """Issue authenticated Control Plane request and assert JSON object response."""
        resp = self.request(method, path, json_body=json_body, params=params)
        if expected_status is not None and resp.status_code != expected_status:
            raise AssertionError(
                f"{method} {path} expected {expected_status}, got {resp.status_code}: {resp.text}"
            )
        if expected_status is None and resp.status_code >= 400:
            raise AssertionError(f"{method} {path} failed {resp.status_code}: {resp.text}")
        parsed = resp.json()
        if not isinstance(parsed, dict):
            raise TypeError(f"{method} {path} returned non-object JSON: {parsed!r}")
        return parsed
