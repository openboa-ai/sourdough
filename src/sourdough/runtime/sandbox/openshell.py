"""OpenShellSandboxRuntime default Port 1 driver (lazy openshell SDK, fail-closed)."""

from __future__ import annotations

import contextlib
import importlib
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Protocol, TypedDict, Unpack, cast

import httpx

from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    ExecResult,
    ReconcileReport,
    SandboxCapabilities,
    SandboxHandle,
    SandboxPolicy,
    SandboxSpec,
)
from sourdough.foundation.errors import (
    DomainRefused,
    ExternalTransportError,
    SourdoughError,
    ValidationFailedError,
)
from sourdough.foundation.telemetry import get_logger

_OPENSHELL_BOUNDARY_ERRORS = (
    SourdoughError,
    httpx.HTTPError,
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    KeyError,
)


@contextlib.contextmanager
def _translate_openshell_errors(operation: str) -> Iterator[None]:
    """Translate raw httpx/gRPC/OpenShell SDK failures at the OpenShellSandboxRuntime boundary."""
    try:
        yield
    except SourdoughError:
        raise
    except httpx.TimeoutException as exc:
        raise TimeoutError(f"OpenShell sandbox {operation} timed out: {exc}") from exc
    except httpx.HTTPError as exc:
        raise ExternalTransportError(
            f"OpenShell sandbox {operation} transport error: {exc}"
        ) from exc
    except Exception as exc:
        mod = type(exc).__module__
        if mod.startswith(("openshell", "grpc")):
            raise ExternalTransportError(f"OpenShell sandbox {operation} failed: {exc}") from exc
        raise


class _OpenShellExecResultProto(Protocol):
    @property
    def exit_code(self) -> int: ...

    @property
    def stdout(self) -> bytes: ...

    @property
    def stderr(self) -> bytes: ...


class _OpenShellSessionProto(Protocol):
    @property
    def sandbox_id(self) -> str: ...

    @property
    def state(self) -> str: ...

    @property
    def labels(self) -> Mapping[str, str]: ...


class _OpenShellCreateSessionOptions(TypedDict):
    name: str | None
    workspace: str
    image: str
    request_id: str
    policy: Mapping[str, Any]
    landlock_compatibility: str
    labels: Mapping[str, str]


class OpenShellClientProto(Protocol):
    """OpenShell SDK client surface required by OpenShellSandboxRuntime."""

    def health(self) -> object: ...

    def list_sessions(
        self, *, workspace: str, labels: Mapping[str, str]
    ) -> Sequence[_OpenShellSessionProto]: ...

    def cancel_orphaned_execs(self, sandbox_id: str) -> int: ...

    def delete_session(self, sandbox_id: str) -> object: ...

    def wait_deleted(self, *, expected_sandbox_id: str) -> object: ...

    def get_session(self, *, name: str, workspace: str) -> _OpenShellSessionProto | None: ...

    def create_session(
        self, **kwargs: Unpack[_OpenShellCreateSessionOptions]
    ) -> _OpenShellSessionProto: ...

    def write_file(self, sandbox_id: str, sandbox_path: str, content: bytes) -> object: ...

    def start_exec(
        self,
        sandbox_id: str,
        *,
        argv: list[str],
        cwd: str,
        env: dict[str, str],
        stdin: bool,
    ) -> str: ...

    def kill_exec(self, sandbox_id: str, exec_id: str) -> object: ...

    def wait_exec(
        self, sandbox_id: str, exec_id: str, *, timeout_seconds: float
    ) -> _OpenShellExecResultProto: ...


def build_openshell_policy_dict(policy: SandboxPolicy) -> dict[str, Any]:
    """Translate Sourdough SandboxPolicy into OpenShell typed policy payload."""
    return {
        "filesystem": {
            "read_only_root": policy.read_only_root,
            "writable_paths": list(policy.writable_paths),
            "read_only_paths": list(policy.read_only_paths),
        },
        "network": {
            "allow_network": policy.allow_network,
            "allowed_endpoints": [
                {
                    "name": rule.name,
                    "host": rule.host,
                    "port": rule.port,
                    "protocol": rule.protocol,
                    "access": rule.access,
                    "binaries": list(rule.binaries),
                }
                for rule in policy.allowed_endpoints
            ],
        },
        "limits": {
            "memory_mb": policy.limits.memory_mb,
            "cpu_cores": policy.limits.cpu_cores,
            "pids_limit": policy.limits.pids_limit,
            "disk_mb": policy.limits.disk_mb,
        },
        "frozen": policy.frozen,
    }


class _OpenShellExecHandle:
    """Handle wrapping an OpenShell remote exec invocation."""

    def __init__(
        self, client: OpenShellClientProto, sandbox_id: str, exec_id: str, timeout_seconds: float
    ) -> None:
        self._client = client
        self._sandbox_id = sandbox_id
        self.exec_id = exec_id
        self._timeout = timeout_seconds
        self._cancelled = threading.Event()

    def kill(self) -> None:
        self._cancelled.set()
        self._client.kill_exec(self._sandbox_id, self.exec_id)

    def wait(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float | None = None,
    ) -> ExecResult:
        started = time.monotonic()
        effective = self._timeout if timeout_seconds is None else timeout_seconds
        if cancel_event is not None and cancel_event.is_set():
            self.kill()
        with _translate_openshell_errors("wait_exec"):
            raw = self._client.wait_exec(self._sandbox_id, self.exec_id, timeout_seconds=effective)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return ExecResult(
            exit_code=int(raw.exit_code),
            stdout=bytes(raw.stdout),
            stderr=bytes(raw.stderr),
            timed_out=bool(getattr(raw, "timed_out", False)),
            cancelled=self._cancelled.is_set(),
            duration_ms=elapsed_ms,
        )


class OpenShellSandboxRuntime:
    """Port 1 default kernel-isolated OpenShell runtime."""

    runtime_name = "openshell"

    def __init__(
        self,
        *,
        workspace: str,
        cluster: str | None = None,
        landlock_compatibility: str = "hard_requirement",
        client: object | None = None,
    ) -> None:
        self._workspace = workspace
        self._cluster = cluster
        self._landlock = landlock_compatibility
        self._injected_client = client
        self._logger = get_logger("sourdough.sandbox.openshell")

    def _client(self) -> OpenShellClientProto:
        if self._injected_client is not None:
            return cast(OpenShellClientProto, self._injected_client)
        try:
            sdk = importlib.import_module("openshell")
        except ModuleNotFoundError as exc:
            raise DomainRefused(
                "OpenShell extra is not installed.",
                hint="Install optional extra: pip install 'sourdough[openshell]' "
                "or select sandbox.runtime='docker' in config.json.",
            ) from exc
        return cast(
            OpenShellClientProto,
            sdk.SandboxClient(cluster=self._cluster, workspace=self._workspace),
        )

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            kernel_isolated=True,
            supports_l7_egress_policy=True,
            supports_warm_reuse=True,
            supports_write_file=True,
        )

    def is_available(self) -> tuple[bool, str | None]:
        try:
            cli = self._client()
            cli.health()
        except _OPENSHELL_BOUNDARY_ERRORS as exc:
            return False, f"OpenShellSandboxRuntime unavailable: {exc}"
        return True, None

    def reconcile_instance(self, instance_id: str) -> ReconcileReport:
        cli = self._client()
        sessions = cli.list_sessions(
            workspace=self._workspace,
            labels={"sourdough.instance_id": instance_id},
        )
        cancelled = 0
        destroyed = 0
        preserved = 0
        for sess in sessions:
            cancelled += int(cli.cancel_orphaned_execs(sess.sandbox_id))
            labels = getattr(sess, "labels", {}) or {}
            if labels.get("sourdough.ephemeral") == "true" or sess.state != "running":
                cli.delete_session(sess.sandbox_id)
                cli.wait_deleted(expected_sandbox_id=sess.sandbox_id)
                destroyed += 1
            else:
                preserved += 1
        return ReconcileReport(
            instance_id=instance_id,
            cancelled_execs=cancelled,
            destroyed_sandboxes=destroyed,
            preserved_sandboxes=preserved,
        )

    def reconcile_orphans(self, *, instance_id: str, active_run_token: str) -> list[str]:
        """Remove ONLY sessions matching instance_id whose run_token != active_run_token."""
        if not instance_id or not active_run_token:
            return []
        cli = self._client()
        sessions = cli.list_sessions(
            workspace=self._workspace,
            labels={"sourdough.instance_id": instance_id},
        )
        removed: list[str] = []
        for sess in sessions:
            labels = getattr(sess, "labels", {}) or {}
            if labels.get("sourdough.instance_id") != instance_id:
                continue
            if labels.get("sourdough.run_token") == active_run_token:
                continue
            sid = str(sess.sandbox_id)
            try:
                cli.delete_session(sid)
                cli.wait_deleted(expected_sandbox_id=sid)
            except _OPENSHELL_BOUNDARY_ERRORS as exc:
                self._logger.warning(
                    "reconcile_orphan_remove_failed", sandbox_id=sid, error=str(exc)
                )
                continue
            removed.append(sid)
        return removed

    def acquire(self, spec: SandboxSpec) -> SandboxHandle:
        with _translate_openshell_errors("acquire"):
            return self._acquire_inner(spec)

    def _acquire_inner(self, spec: SandboxSpec) -> SandboxHandle:
        cli = self._client()
        name = f"sd-{spec.instance_id}-{spec.agent_id}"
        existing = None if spec.ephemeral else cli.get_session(name=name, workspace=self._workspace)
        if existing is not None:
            labels = getattr(existing, "labels", {}) or {}
            if (
                existing.state == "running"
                and labels.get("sourdough.policy_sha") == spec.policy_sha
                and (not spec.run_token or labels.get("sourdough.run_token") == spec.run_token)
            ):
                return SandboxHandle(
                    sandbox_id=str(existing.sandbox_id),
                    runtime_name=self.runtime_name,
                    instance_id=spec.instance_id,
                    agent_id=spec.agent_id,
                    policy_sha=spec.policy_sha,
                    reused=True,
                )
            cli.delete_session(existing.sandbox_id)
            cli.wait_deleted(expected_sandbox_id=existing.sandbox_id)

        created = cli.create_session(
            name=None if spec.ephemeral else name,
            workspace=spec.workspace or self._workspace,
            image=spec.image,
            request_id=spec.request_id,
            policy=build_openshell_policy_dict(spec.policy),
            landlock_compatibility=self._landlock,
            labels={
                **dict(spec.labels),
                "sourdough.instance_id": spec.instance_id,
                "sourdough.agent_id": spec.agent_id,
                "sourdough.run_token": spec.run_token,
                "sourdough.policy_sha": spec.policy_sha,
                "sourdough.ephemeral": "true" if spec.ephemeral else "false",
            },
        )
        return SandboxHandle(
            sandbox_id=str(created.sandbox_id),
            runtime_name=self.runtime_name,
            instance_id=spec.instance_id,
            agent_id=spec.agent_id,
            policy_sha=spec.policy_sha,
            reused=False,
        )

    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None:
        if not sandbox_path.startswith("/"):
            raise ValidationFailedError("sandbox_path must be an absolute path inside the sandbox.")
        with _translate_openshell_errors("write_file"):
            self._client().write_file(handle.sandbox_id, sandbox_path, content)

    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> _OpenShellExecHandle:
        with _translate_openshell_errors("start_exec"):
            exec_id = self._client().start_exec(
                handle.sandbox_id,
                argv=list(request.argv),
                cwd=request.cwd,
                env=dict(request.env),
                stdin=False,
            )
        return _OpenShellExecHandle(
            self._client(), handle.sandbox_id, str(exec_id), request.timeout_seconds
        )

    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None:
        if not destroy:
            return
        with _translate_openshell_errors("release"):
            cli = self._client()
            cli.delete_session(handle.sandbox_id)
            cli.wait_deleted(expected_sandbox_id=handle.sandbox_id)
