"""Port 1: SandboxRuntime compute-containment contract (7 methods, zero VCS logic)."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol


@dataclass(frozen=True, slots=True)
class NetworkEndpointRule:
    """Allowlisted L7 egress endpoint for a sandbox (strictly Plane 1 sandbox_proxy)."""

    name: str
    host: str
    port: int
    protocol: Literal["http", "https", "rest", "tcp"] = "rest"
    access: Literal["read-only", "read-write"] = "read-write"
    binaries: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SandboxResourceLimits:
    """Kernel-enforced cgroup and scratch disk limits."""

    memory_mb: int = 2048
    cpu_cores: float = 2.0
    pids_limit: int = 256
    disk_mb: int = 2048
    idle_timeout_seconds: int = 600


@dataclass(frozen=True, slots=True)
class SandboxPolicy:
    """Immutable sandbox isolation policy mapped to OpenShell or OCI container controls."""

    read_only_root: bool = True
    writable_paths: tuple[str, ...] = ("/repo", "/tmp")
    read_only_paths: tuple[str, ...] = ("/usr", "/lib", "/etc")
    allow_network: bool = False
    allowed_endpoints: tuple[NetworkEndpointRule, ...] = ()
    limits: SandboxResourceLimits = field(default_factory=SandboxResourceLimits)
    frozen: bool = True


@dataclass(frozen=True, slots=True)
class RepoMountSpec:
    """Proxy-mediated single-repo Git descriptor (zero host paths or upstream secrets)."""

    mount_path: str = "/repo"
    agent_dir: str = ""
    proxy_url: str = ""
    branch: str = "main"
    access: Literal["ro", "rw"] = "rw"
    git_author_name: str = ""
    git_author_email: str = ""


@dataclass(frozen=True, slots=True)
class SandboxSpec:
    """Declarative request for acquiring or reusing an isolated employee sandbox."""

    instance_id: str
    agent_id: str
    image: str
    policy: SandboxPolicy
    policy_sha: str
    workspace: str = ""
    request_id: str = ""
    ephemeral: bool = False
    run_token: str = ""
    labels: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SandboxHandle:
    """Opaque reference to an active isolated sandbox."""

    sandbox_id: str
    runtime_name: str
    instance_id: str
    agent_id: str
    policy_sha: str
    reused: bool = False


@dataclass(frozen=True, slots=True)
class SandboxCapabilities:
    """Advertised kernel isolation capabilities of a SandboxRuntime implementation."""

    kernel_isolated: bool = True
    supports_l7_egress_policy: bool = False
    supports_warm_reuse: bool = True
    supports_write_file: bool = True


@dataclass(frozen=True, slots=True)
class ExecRequest:
    """Explicit-argv, stdin-less command contract portable across OCI and cloud sandboxes."""

    argv: tuple[str, ...]
    cwd: str
    env: Mapping[str, str] = field(default_factory=dict)
    timeout_seconds: float = 300.0


@dataclass(frozen=True, slots=True)
class ExecResult:
    """Completed execution result captured from an isolated sandbox command."""

    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    cancelled: bool = False
    duration_ms: int = 0
    transport_error: bool = False


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    """Summary of startup reconciliation scoped strictly to one instance_id."""

    instance_id: str
    cancelled_execs: int = 0
    destroyed_sandboxes: int = 0
    preserved_sandboxes: int = 0
    errors: tuple[str, ...] = ()


class ExecHandle(Protocol):
    """Handle to a running remote/containerized sandbox execution."""

    exec_id: str

    def wait(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float | None = None,
    ) -> ExecResult: ...

    def kill(self) -> None: ...


class SandboxRuntime(Protocol):
    """Port 1: Pure compute-containment contract (7 methods; zero Git/VCS logic)."""

    runtime_name: str

    def capabilities(self) -> SandboxCapabilities: ...

    def is_available(self) -> tuple[bool, str | None]: ...

    def reconcile_instance(self, instance_id: str) -> ReconcileReport: ...

    def reconcile_orphans(self, *, instance_id: str, active_run_token: str) -> Sequence[str]: ...

    def acquire(self, spec: SandboxSpec) -> SandboxHandle: ...

    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None: ...

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> ExecHandle: ...

    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None: ...
