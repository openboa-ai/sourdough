"""Hardened OCI DockerSandboxRuntime connecting exclusively through restricted socket proxy."""

from __future__ import annotations

import base64
import contextlib
import importlib
import threading
import time
from typing import Any

from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    ReconcileReport,
    SandboxCapabilities,
    SandboxHandle,
    SandboxSpec,
)
from sourdough.foundation.errors import DomainRefused, ValidationFailedError
from sourdough.runtime.sandbox.docker_exec import DockerExecHandle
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
        self._idle_lock = threading.Lock()
        self._idle_since: dict[str, tuple[float, int]] = {}
        self._idle_timeouts: dict[str, int] = {}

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
        limits = spec.policy.limits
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
                    cid = str(container.id)
                    with self._idle_lock:
                        self._idle_since.pop(cid, None)
                        self._idle_timeouts[cid] = limits.idle_timeout_seconds
                    return SandboxHandle(
                        sandbox_id=cid,
                        runtime_name=self.runtime_name,
                        instance_id=spec.instance_id,
                        agent_id=spec.agent_id,
                        policy_sha=spec.policy_sha,
                        reused=True,
                    )
                with self._idle_lock:
                    self._idle_since.pop(str(container.id), None)
                    self._idle_timeouts.pop(str(container.id), None)
                container.remove(force=True)

        labels = {
            **dict(spec.labels),
            "sourdough.instance_id": spec.instance_id,
            "sourdough.agent_id": spec.agent_id,
            "sourdough.policy_sha": spec.policy_sha,
            "sourdough.ephemeral": "true" if spec.ephemeral else "false",
        }
        home_mb = min(512, limits.disk_mb)
        container = cli.containers.run(
            spec.image,
            command=["sleep", "infinity"],
            name=None if spec.ephemeral else name,
            detach=True,
            init=True,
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
                "/home/agent": (
                    f"rw,nosuid,nodev,uid={_AGENT_UID},gid={_AGENT_GID},size={home_mb}m"
                ),
            },
            labels=labels,
        )
        cid = str(container.id)
        with self._idle_lock:
            self._idle_since.pop(cid, None)
            self._idle_timeouts[cid] = limits.idle_timeout_seconds
        return SandboxHandle(
            sandbox_id=cid,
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

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> DockerExecHandle:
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
        return DockerExecHandle(cli, container, str(created["Id"]), request.timeout_seconds)

    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
        if not destroy:
            with self._idle_lock:
                timeout_s = self._idle_timeouts.get(handle.sandbox_id, 600)
                self._idle_since[handle.sandbox_id] = (time.monotonic(), timeout_s)
            return
        with self._idle_lock:
            self._idle_since.pop(handle.sandbox_id, None)
            self._idle_timeouts.pop(handle.sandbox_id, None)
        cli = self._client()
        container = cli.containers.get(handle.sandbox_id)
        container.remove(force=True)

    def sweep_idle(self, *, now_monotonic: float | None = None) -> int:
        """Destroy warm sandboxes that have exceeded their configured idle_timeout_seconds."""
        now = time.monotonic() if now_monotonic is None else now_monotonic
        expired: list[str] = []
        with self._idle_lock:
            for cid, (released_at, timeout_s) in list(self._idle_since.items()):
                if timeout_s > 0 and (now - released_at) >= timeout_s:
                    expired.append(cid)
                    self._idle_since.pop(cid, None)
                    self._idle_timeouts.pop(cid, None)
        if not expired:
            return 0
        cli = self._client()
        destroyed = 0
        for cid in expired:
            with contextlib.suppress(Exception):
                cli.containers.get(cid).remove(force=True)
                destroyed += 1
        return destroyed

    def destroy_agent_sandbox(self, instance_id: str, agent_id: str) -> int:
        """Force-remove all warm/stopped sandboxes owned by one agent (e.g. on retire)."""
        cli = self._client()
        existing = cli.containers.list(
            all=True,
            filters={
                "label": [
                    f"sourdough.instance_id={instance_id}",
                    f"sourdough.agent_id={agent_id}",
                ]
            },
        )
        destroyed = 0
        for container in existing:
            cid = str(container.id)
            with self._idle_lock:
                self._idle_since.pop(cid, None)
                self._idle_timeouts.pop(cid, None)
            with contextlib.suppress(Exception):
                container.remove(force=True)
                destroyed += 1
        return destroyed
