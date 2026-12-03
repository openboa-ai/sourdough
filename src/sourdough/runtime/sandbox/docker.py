"""Hardened OCI DockerSandboxRuntime connecting exclusively through restricted socket proxy."""

from __future__ import annotations

import base64
import importlib
import threading
import time
from typing import Any

from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    ExecResult,
    ReconcileReport,
    SandboxCapabilities,
    SandboxHandle,
    SandboxSpec,
)
from sourdough.foundation.errors import DomainRefused, ValidationFailedError
from sourdough.runtime.sandbox.docker_http import HttpDockerClient

_AGENT_UID = 1000
_AGENT_GID = 1000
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


class _DockerExecHandle:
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


class DockerSandboxRuntime:
    """Port 1 hardened OCI container runtime (socket proxy + internal network, REQ-SBX-04)."""

    runtime_name = "docker"

    def __init__(
        self,
        *,
        socket_proxy_url: str,
        network_name: str = "sourdough_sandbox_internal",
        client: Any | None = None,
    ) -> None:
        if not socket_proxy_url:
            raise ValidationFailedError("DockerSandboxRuntime requires socket_proxy_url.")
        self._socket_proxy_url = socket_proxy_url
        self._network_name = network_name
        self._injected_client = client

    def _client(self) -> Any:
        if self._injected_client is not None:
            return self._injected_client
        try:
            docker_mod = importlib.import_module("docker")
        except ModuleNotFoundError:
            return HttpDockerClient(base_url=self._socket_proxy_url)
        return docker_mod.DockerClient(base_url=self._socket_proxy_url)

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            kernel_isolated=True,
            supports_l7_egress_policy=False,
            supports_warm_reuse=True,
            supports_write_file=True,
        )

    def is_available(self) -> tuple[bool, str | None]:
        try:
            cli = self._client()
            cli.ping()
        except Exception as exc:
            return False, f"DockerSandboxRuntime unavailable at {self._socket_proxy_url}: {exc}"
        return True, None

    def reconcile_instance(self, instance_id: str) -> ReconcileReport:
        cli = self._client()
        containers = cli.containers.list(
            all=True, filters={"label": f"sourdough.instance_id={instance_id}"}
        )
        destroyed = 0
        preserved = 0
        for container in containers:
            labels = getattr(container, "labels", {}) or {}
            if labels.get("sourdough.ephemeral") == "true" or container.status != "running":
                container.remove(force=True)
                destroyed += 1
            else:
                preserved += 1
        return ReconcileReport(
            instance_id=instance_id,
            destroyed_sandboxes=destroyed,
            preserved_sandboxes=preserved,
        )

    def acquire(self, spec: SandboxSpec) -> SandboxHandle:
        cli = self._client()
        name = f"sd-{spec.instance_id}-{spec.agent_id}"
        if not spec.ephemeral:
            existing = cli.containers.list(
                all=True,
                filters={
                    "label": [
                        f"sourdough.instance_id={spec.instance_id}",
                        f"sourdough.agent_id={spec.agent_id}",
                    ]
                },
            )
            for container in existing:
                labels = getattr(container, "labels", {}) or {}
                if (
                    container.status == "running"
                    and labels.get("sourdough.policy_sha") == spec.policy_sha
                ):
                    return SandboxHandle(
                        sandbox_id=str(container.id),
                        runtime_name=self.runtime_name,
                        instance_id=spec.instance_id,
                        agent_id=spec.agent_id,
                        policy_sha=spec.policy_sha,
                        reused=True,
                    )
                container.remove(force=True)

        limits = spec.policy.limits
        labels = {
            **dict(spec.labels),
            "sourdough.instance_id": spec.instance_id,
            "sourdough.agent_id": spec.agent_id,
            "sourdough.policy_sha": spec.policy_sha,
            "sourdough.ephemeral": "true" if spec.ephemeral else "false",
        }
        container = cli.containers.run(
            spec.image,
            command=["sleep", "infinity"],
            name=None if spec.ephemeral else name,
            detach=True,
            network=self._network_name,
            read_only=spec.policy.read_only_root,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            pids_limit=limits.pids_limit,
            mem_limit=f"{limits.memory_mb}m",
            nano_cpus=int(limits.cpu_cores * 1_000_000_000),
            tmpfs={
                "/tmp": f"rw,noexec,nosuid,nodev,mode=1777,size={limits.disk_mb}m",
                "/repo": (
                    f"rw,nosuid,nodev,uid={_AGENT_UID},gid={_AGENT_GID},size={limits.disk_mb}m"
                ),
                "/home/agent": f"rw,nosuid,nodev,uid={_AGENT_UID},gid={_AGENT_GID},size=256m",
            },
            labels=labels,
        )
        return SandboxHandle(
            sandbox_id=str(container.id),
            runtime_name=self.runtime_name,
            instance_id=spec.instance_id,
            agent_id=spec.agent_id,
            policy_sha=spec.policy_sha,
            reused=False,
        )

    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None:
        if not sandbox_path.startswith("/"):
            raise ValidationFailedError("sandbox_path must be an absolute path inside the sandbox.")
        cli = self._client()
        container = cli.containers.get(handle.sandbox_id)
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

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> _DockerExecHandle:
        cli = self._client()
        container = cli.containers.get(handle.sandbox_id)
        created = cli.api.exec_create(
            container.id,
            cmd=list(request.argv),
            workdir=request.cwd,
            environment=dict(request.env),
            stdin=False,
            tty=False,
        )
        return _DockerExecHandle(cli, container, str(created["Id"]), request.timeout_seconds)

    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
        if not destroy:
            return
        cli = self._client()
        container = cli.containers.get(handle.sandbox_id)
        container.remove(force=True)
