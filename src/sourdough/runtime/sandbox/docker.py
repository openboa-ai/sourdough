"""Hardened OCI DockerSandboxRuntime connecting exclusively through restricted socket proxy."""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Protocol, Unpack, cast

import httpx

from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    ReconcileReport,
    SandboxCapabilities,
    SandboxHandle,
    SandboxSpec,
)
from sourdough.foundation.errors import ExternalTransportError, SourdoughError
from sourdough.foundation.telemetry import get_logger
from sourdough.runtime.sandbox.docker_exec import (
    DockerContainerExecProto,
    DockerExecApiProto,
    DockerExecClientProto,
    DockerExecHandle,
    write_container_file,
)
from sourdough.runtime.sandbox.docker_http import (
    DockerContainerRunOptions,
    DockerExecCreateOptions,
    HttpDockerClient,
    validate_socket_proxy_url,
)

_AGENT_UID = 1000
_AGENT_GID = 1000
_DEFAULT_IDLE_TIMEOUT_SECONDS = 600
_DOCKER_BOUNDARY_ERRORS = (
    SourdoughError,
    httpx.HTTPError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    KeyError,
)


@contextlib.contextmanager
def _translate_docker_http_errors(operation: str) -> Iterator[None]:
    """Translate raw httpx transport failures at the DockerSandboxRuntime Port boundary."""
    try:
        yield
    except httpx.TimeoutException as exc:
        raise TimeoutError(f"Docker sandbox {operation} timed out: {exc}") from exc
    except httpx.HTTPError as exc:
        raise ExternalTransportError(f"Docker sandbox {operation} transport error: {exc}") from exc


class DockerContainerProto(DockerContainerExecProto, Protocol):
    """Docker container handle returned by socket-proxy client."""

    @property
    def id(self) -> str: ...

    @property
    def status(self) -> str: ...

    @property
    def labels(self) -> Mapping[str, str]: ...

    def remove(self, *, force: bool = False) -> None: ...


class DockerApiProto(DockerExecApiProto, Protocol):
    """Low-level Docker Engine API supporting exec creation, start & inspect."""

    def exec_create(
        self,
        cid: str,
        *,
        cmd: list[str],
        **options: Unpack[DockerExecCreateOptions],
    ) -> Mapping[str, Any]: ...


class DockerContainersProto(Protocol):
    """Docker container collection supporting list, get & run."""

    def list(
        self, *, all: bool = False, filters: Mapping[str, Any] | None = None
    ) -> Sequence[DockerContainerProto]: ...

    def get(self, cid: str) -> DockerContainerProto: ...

    def run(
        self, image: str, **kwargs: Unpack[DockerContainerRunOptions]
    ) -> DockerContainerProto: ...


class DockerClientProto(DockerExecClientProto, Protocol):
    """Docker Engine client surface required by DockerSandboxRuntime."""

    @property
    def api(self) -> DockerApiProto: ...

    @property
    def containers(self) -> DockerContainersProto: ...

    def ping(self) -> object: ...


class DockerSandboxRuntime:
    """Port 1 hardened OCI container runtime (socket proxy + internal network)."""

    runtime_name = "docker"

    def __init__(
        self,
        *,
        socket_proxy_url: str,
        network_name: str = "sourdough_sandbox_internal",
        client: object | None = None,
    ) -> None:
        self._socket_proxy_url = validate_socket_proxy_url(socket_proxy_url)
        self._network_name = network_name
        self._injected_client = client
        self._idle_lock = threading.Lock()
        self._idle_since: dict[str, tuple[float, int]] = {}
        self._idle_timeouts: dict[str, int] = {}
        self._in_use: set[str] = set()
        self._sweeping: set[str] = set()
        self._logger = get_logger("sourdough.sandbox.docker")

    def _try_mark_acquired(self, cid: str, timeout_s: int) -> bool:
        with self._idle_lock:
            if cid in self._sweeping:
                return False
            self._idle_since.pop(cid, None)
            self._idle_timeouts[cid] = timeout_s
            self._in_use.add(cid)
            return True

    def _clear_tracking(self, cid: str) -> None:
        with self._idle_lock:
            self._in_use.discard(cid)
            self._sweeping.discard(cid)
            self._idle_since.pop(cid, None)
            self._idle_timeouts.pop(cid, None)

    def _remove_tracked(
        self,
        cli: DockerClientProto,
        cid: str,
        *,
        fallback_at: float,
        timeout_s: int,
        log_event: str,
    ) -> bool:
        try:
            cli.containers.get(cid).remove(force=True)
        except _DOCKER_BOUNDARY_ERRORS as exc:
            self._logger.warning(log_event, sandbox_id=cid, error=str(exc))
            with self._idle_lock:
                self._sweeping.discard(cid)
                if cid not in self._in_use:
                    self._idle_since[cid] = (fallback_at, timeout_s)
                    self._idle_timeouts[cid] = timeout_s
            return False
        self._clear_tracking(cid)
        return True

    def _client(self) -> DockerClientProto:
        if self._injected_client is not None:
            return cast(DockerClientProto, self._injected_client)
        return HttpDockerClient(base_url=self._socket_proxy_url)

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
        except _DOCKER_BOUNDARY_ERRORS as exc:
            return False, f"DockerSandboxRuntime unavailable at {self._socket_proxy_url}: {exc}"
        return True, None

    def reconcile_instance(self, instance_id: str) -> ReconcileReport:
        with _translate_docker_http_errors("reconcile_instance"):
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
                    cid = str(container.id)
                    cmd = ["/bin/sh", "-c", "pkill -9 -f 'acpx|codex|claude|gemini' || true"]
                    try:
                        container.exec_run(cmd)
                    except _DOCKER_BOUNDARY_ERRORS as exc:
                        self._logger.warning(
                            "reconcile_pkill_failed", sandbox_id=cid, error=str(exc)
                        )
                    with self._idle_lock:
                        if cid not in self._in_use:
                            timeout_s = self._idle_timeouts.get(cid, _DEFAULT_IDLE_TIMEOUT_SECONDS)
                            self._idle_since[cid] = (time.monotonic(), timeout_s)
                    preserved += 1
            return ReconcileReport(
                instance_id=instance_id,
                destroyed_sandboxes=destroyed,
                preserved_sandboxes=preserved,
            )

    def reconcile_orphans(self, *, instance_id: str, active_run_token: str) -> list[str]:
        """Remove ONLY containers matching instance_id whose run_token != active_run_token."""
        if not instance_id or not active_run_token:
            return []
        with _translate_docker_http_errors("reconcile_orphans"):
            cli = self._client()
            containers = cli.containers.list(
                all=True, filters={"label": f"sourdough.instance_id={instance_id}"}
            )
        removed: list[str] = []
        for container in containers:
            labels = getattr(container, "labels", {}) or {}
            if labels.get("sourdough.instance_id") != instance_id:
                continue
            if labels.get("sourdough.run_token") == active_run_token:
                continue
            cid = str(container.id)
            try:
                container.remove(force=True)
            except _DOCKER_BOUNDARY_ERRORS as exc:
                self._logger.warning(
                    "reconcile_orphan_remove_failed", sandbox_id=cid, error=str(exc)
                )
                continue
            self._clear_tracking(cid)
            removed.append(cid)
        return removed

    def _agent_filters(self, instance_id: str, agent_id: str) -> dict[str, list[str]]:
        return {"label": [f"sourdough.instance_id={instance_id}", f"sourdough.agent_id={agent_id}"]}

    def acquire(self, spec: SandboxSpec) -> SandboxHandle:
        with _translate_docker_http_errors("acquire"):
            return self._acquire_inner(spec)

    def _acquire_inner(self, spec: SandboxSpec) -> SandboxHandle:
        cli = self._client()
        name = f"sd-{spec.instance_id}-{spec.agent_id}"
        limits = spec.policy.limits
        if not spec.ephemeral:
            existing = cli.containers.list(
                all=True, filters=self._agent_filters(spec.instance_id, spec.agent_id)
            )
            for container in existing:
                cid = str(container.id)
                labels = getattr(container, "labels", {}) or {}
                if (
                    container.status == "running"
                    and labels.get("sourdough.policy_sha") == spec.policy_sha
                    and (not spec.run_token or labels.get("sourdough.run_token") == spec.run_token)
                ):
                    if not self._try_mark_acquired(cid, limits.idle_timeout_seconds):
                        continue
                    return SandboxHandle(
                        sandbox_id=cid,
                        runtime_name=self.runtime_name,
                        instance_id=spec.instance_id,
                        agent_id=spec.agent_id,
                        policy_sha=spec.policy_sha,
                        reused=True,
                    )
                self._clear_tracking(cid)
                container.remove(force=True)

        labels = {
            **dict(spec.labels),
            "sourdough.instance_id": spec.instance_id,
            "sourdough.agent_id": spec.agent_id,
            "sourdough.run_token": spec.run_token,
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
        self._try_mark_acquired(cid, limits.idle_timeout_seconds)
        return SandboxHandle(
            sandbox_id=cid,
            runtime_name=self.runtime_name,
            instance_id=spec.instance_id,
            agent_id=spec.agent_id,
            policy_sha=spec.policy_sha,
            reused=False,
        )

    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None:
        with _translate_docker_http_errors("write_file"):
            container = self._client().containers.get(handle.sandbox_id)
            write_container_file(container, sandbox_path, content)

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> DockerExecHandle:
        with _translate_docker_http_errors("start_exec"):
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
        cid = handle.sandbox_id
        with self._idle_lock:
            self._in_use.discard(cid)
            idle_s = self._idle_timeouts.get(cid, _DEFAULT_IDLE_TIMEOUT_SECONDS)
            if not destroy:
                self._idle_since[cid] = (time.monotonic(), idle_s)
                return
            self._idle_since[cid] = (0.0, max(1, idle_s))
        cli = self._client()
        with self._idle_lock:
            self._idle_since.pop(cid, None)
            self._sweeping.add(cid)
        removed = self._remove_tracked(
            cli,
            cid,
            fallback_at=0.0,
            timeout_s=idle_s,
            log_event="sandbox_destroy_failed",
        )
        if not removed:
            raise RuntimeError(
                f"Failed to destroy Docker sandbox '{cid}'; retained for sweep_idle retry."
            )

    def sweep_idle(self, *, now_monotonic: float | None = None) -> int:
        """Destroy warm sandboxes that have exceeded their configured idle_timeout_seconds."""
        now = time.monotonic() if now_monotonic is None else now_monotonic
        with self._idle_lock:
            has_expired = any(
                cid not in self._in_use
                and cid not in self._sweeping
                and timeout_s > 0
                and (now - released_at) >= timeout_s
                for cid, (released_at, timeout_s) in self._idle_since.items()
            )
        if not has_expired:
            return 0
        cli = self._client()
        expired: list[tuple[str, float, int]] = []
        with self._idle_lock:
            for cid, (released_at, timeout_s) in list(self._idle_since.items()):
                if cid in self._in_use or cid in self._sweeping:
                    self._idle_since.pop(cid, None)
                elif timeout_s > 0 and (now - released_at) >= timeout_s:
                    expired.append((cid, released_at, timeout_s))
                    self._idle_since.pop(cid, None)
                    self._sweeping.add(cid)
        return sum(
            1
            for cid, released_at, timeout_s in expired
            if self._remove_tracked(
                cli,
                cid,
                fallback_at=released_at,
                timeout_s=timeout_s,
                log_event="sweep_idle_remove_failed",
            )
        )

    def destroy_agent_sandbox(self, instance_id: str, agent_id: str) -> int:
        """Force-remove all warm/stopped sandboxes owned by one agent (e.g. on retire)."""
        with _translate_docker_http_errors("destroy_agent_sandbox"):
            cli = self._client()
            existing = cli.containers.list(
                all=True, filters=self._agent_filters(instance_id, agent_id)
            )
        destroyed = 0
        for container in existing:
            cid = str(container.id)
            with self._idle_lock:
                self._in_use.discard(cid)
                self._idle_since.pop(cid, None)
                self._sweeping.add(cid)
            if self._remove_tracked(
                cli, cid, fallback_at=0.0, timeout_s=1, log_event="destroy_agent_sandbox_failed"
            ):
                destroyed += 1
        return destroyed
