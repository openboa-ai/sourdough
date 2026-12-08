"""Port 1 SandboxRuntime Contract Suite (Fake, Docker hardened flags, OpenShell, Registry)."""

from __future__ import annotations

import pathlib
from dataclasses import dataclass
from typing import Any

import pytest
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.foundation.config import SandboxConfig
from sourdough.foundation.contracts.sandbox import (
    ExecRequest,
    NetworkEndpointRule,
    SandboxPolicy,
    SandboxSpec,
)
from sourdough.foundation.errors import DomainRefused
from sourdough.runtime.sandbox import (
    DockerSandboxRuntime,
    OpenShellSandboxRuntime,
    SandboxRuntimeRegistry,
)
from sourdough.runtime.sandbox.docker_exec import DockerExecHandle
from sourdough.runtime.sandbox.openshell import build_openshell_policy_dict


def _spec(
    instance_id: str = "inst-a",
    agent_id: str = "ceo",
    policy_sha: str = "sha-1",
    *,
    ephemeral: bool = False,
) -> SandboxSpec:
    policy = SandboxPolicy(
        allowed_endpoints=(
            NetworkEndpointRule(name="proxy", host="control-plane", port=8000, protocol="http"),
        )
    )
    return SandboxSpec(
        instance_id=instance_id,
        agent_id=agent_id,
        image="sourdough-agent:dev",
        policy=policy,
        policy_sha=policy_sha,
        ephemeral=ephemeral,
    )


def test_fake_sandbox_warm_reuse_policy_divergence_and_instance_reconcile(
    tmp_path: pathlib.Path,
) -> None:
    rt = FakeSandboxRuntime(tmp_path)
    h1 = rt.acquire(_spec("inst-a", "ceo", "sha-1"))
    assert h1.reused is False
    h2 = rt.acquire(_spec("inst-a", "ceo", "sha-1"))
    assert h2.reused is True
    assert h2.sandbox_id == h1.sandbox_id

    # Policy divergence replaces sandbox cleanly.
    h3 = rt.acquire(_spec("inst-a", "ceo", "sha-2"))
    assert h3.reused is False
    assert h3.sandbox_id != h1.sandbox_id

    # write_file + explicit-argv no-stdin start_exec.
    rt.write_file(h3, "/tmp/shift_prompt.md", b"hello shift")
    res = rt.start_exec(h3, ExecRequest(argv=("cat", "/tmp/shift_prompt.md"), cwd="/tmp")).wait()
    assert res.exit_code == 0
    assert res.stdout == b"hello shift"

    # Reconciling inst-a destroys ephemeral inst-a sandboxes without touching inst-b.
    rt.acquire(_spec("inst-a", "temp", "sha-1", ephemeral=True))
    h_b = rt.acquire(_spec("inst-b", "ceo", "sha-1", ephemeral=True))
    report = rt.reconcile_instance("inst-a")
    assert report.destroyed_sandboxes == 1
    assert report.preserved_sandboxes == 1
    # inst-b sandbox still intact.
    rt.write_file(h_b, "/tmp/still_here.txt", b"ok")


class _FakeContainer:
    def __init__(self, cid: str, labels: dict[str, str]) -> None:
        self.id = cid
        self.status = "running"
        self.labels = labels
        self.removed = False

    def remove(self, *, force: bool = False) -> None:
        self.removed = True

    def exec_run(self, cmd: list[str]) -> tuple[int, bytes]:
        return 0, b""


class _FakeContainers:
    def __init__(self, captured_run: dict[str, Any]) -> None:
        self.items: list[_FakeContainer] = []
        self._captured_run = captured_run

    def list(self, **kwargs: Any) -> list[_FakeContainer]:
        return list(self.items)

    def run(self, image: str, **kwargs: Any) -> _FakeContainer:
        self._captured_run["image"] = image
        self._captured_run.update(kwargs)
        c = _FakeContainer("cid-1", dict(kwargs["labels"]))
        self.items.append(c)
        return c

    def get(self, cid: str) -> _FakeContainer:
        return self.items[0]


class _FakeDockerApi:
    def exec_create(self, cid: str, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["stdin"] is False
        assert kwargs["tty"] is False
        return {"Id": "exec-1"}

    def exec_start(self, exec_id: str, **kwargs: Any) -> tuple[bytes, bytes]:
        return b"ok", b""

    def exec_inspect(self, exec_id: str) -> dict[str, Any]:
        return {"ExitCode": 0, "Pid": 42}


class _FakeDockerClient:
    def __init__(self, captured_run: dict[str, Any]) -> None:
        self.containers = _FakeContainers(captured_run)
        self.api = _FakeDockerApi()

    def ping(self) -> bool:
        return True


def test_docker_sandbox_enforces_hardened_oci_flags_and_network() -> None:
    captured_run: dict[str, Any] = {}
    fake_client = _FakeDockerClient(captured_run)
    rt = DockerSandboxRuntime(
        socket_proxy_url="http://docker-proxy:2375",
        network_name="sourdough_sandbox_internal",
        client=fake_client,
    )
    assert rt.is_available() == (True, None)
    handle = rt.acquire(_spec())
    assert captured_run["init"] is True
    assert captured_run["read_only"] is True
    assert captured_run["cap_drop"] == ["ALL"]
    assert captured_run["security_opt"] == ["no-new-privileges:true"]
    assert captured_run["network"] == "sourdough_sandbox_internal"
    assert "size=512m" in captured_run["tmpfs"]["/home/agent"]
    assert captured_run["labels"]["sourdough.instance_id"] == "inst-a"
    rt.write_file(handle, "/tmp/test.txt", b"data")
    result = rt.start_exec(handle, ExecRequest(argv=("echo", "ok"), cwd="/repo")).wait()
    assert result.exit_code == 0
    assert result.stdout == b"ok"

    # Idle warm sandbox sweep destroys containers idle past idle_timeout_seconds (ADR-45).
    rt.release(handle, destroy=False)
    assert rt.sweep_idle(now_monotonic=0.0) == 0
    assert rt.sweep_idle(now_monotonic=10**12) == 1
    assert fake_client.containers.items[0].removed is True


class _FlakyContainer(_FakeContainer):
    def __init__(self, cid: str, labels: dict[str, str], *, fail_removes: int = 0) -> None:
        super().__init__(cid, labels)
        self.fail_removes = fail_removes
        self.exec_cmds: list[list[str]] = []

    def remove(self, *, force: bool = False) -> None:
        if self.fail_removes > 0:
            self.fail_removes -= 1
            raise RuntimeError("daemon busy")
        self.removed = True

    def exec_run(self, cmd: list[str]) -> tuple[int, bytes]:
        self.exec_cmds.append(cmd)
        return 0, b""


class _MultiContainers(_FakeContainers):
    def list(self, **kwargs: Any) -> list[_FakeContainer]:
        lbl_filter = (kwargs.get("filters") or {}).get("label")
        if not lbl_filter:
            return list(self.items)
        wanted = [lbl_filter] if isinstance(lbl_filter, str) else list(lbl_filter)
        return [
            item
            for item in self.items
            if all(item.labels.get(k) == v for w in wanted for k, v in [w.split("=", 1)])
        ]

    def get(self, cid: str) -> _FakeContainer:
        for item in self.items:
            if item.id == cid:
                return item
        raise KeyError(cid)


def test_docker_sandbox_reconcile_seeds_idle_in_use_guard_and_retry_on_remove_error() -> None:
    """REQ-REF-05: reconcile_instance seeds idle tracking; sweep_idle guards _in_use & retries."""
    captured_run: dict[str, Any] = {}
    fake_client = _FakeDockerClient(captured_run)
    fake_client.containers = _MultiContainers(captured_run)
    idle_only = _FlakyContainer(
        "cid-idle-only",
        {
            "sourdough.instance_id": "inst-a",
            "sourdough.agent_id": "idle-agent",
            "sourdough.policy_sha": "sha-1",
            "sourdough.ephemeral": "false",
        },
    )
    preserved = _FlakyContainer(
        "cid-preserved",
        {
            "sourdough.instance_id": "inst-a",
            "sourdough.agent_id": "ceo",
            "sourdough.policy_sha": "sha-1",
            "sourdough.ephemeral": "false",
        },
        fail_removes=1,
    )
    fake_client.containers.items.extend([idle_only, preserved])
    rt = DockerSandboxRuntime(socket_proxy_url="http://docker-proxy:2375", client=fake_client)

    # 1. reconcile_instance preserves running containers, kills stray procs, seeds _idle_since.
    report = rt.reconcile_instance("inst-a")
    assert report.preserved_sandboxes == 2
    assert preserved.exec_cmds and "pkill" in " ".join(preserved.exec_cmds[0])

    # 2. Acquire ceo -> _in_use blocks sweep on ceo while un-reacquired idle_only IS swept!
    handle = rt.acquire(_spec("inst-a", "ceo", "sha-1"))
    assert handle.reused is True and handle.sandbox_id == "cid-preserved"
    assert rt.sweep_idle(now_monotonic=10**12) == 1
    assert idle_only.removed is True
    assert preserved.removed is False

    # 3. Failed release(destroy=True) raises for caller cleanup tracking AND retains for retry.
    with pytest.raises(RuntimeError, match="Failed to destroy Docker sandbox"):
        rt.release(handle, destroy=True)
    assert preserved.removed is False
    assert rt.sweep_idle(now_monotonic=10**12) == 1
    assert preserved.removed is True


def test_docker_sweep_idle_client_failure_preserves_tracking() -> None:
    """REQ-REF-03: Transient _client() failure during sweep_idle preserves _idle_since."""
    recovered = _FakeContainer("cid-recover", {"sourdough.instance_id": "inst-a"})
    cli2 = _FakeDockerClient({})
    cli2.containers.items.append(recovered)
    rt2: Any = DockerSandboxRuntime(socket_proxy_url="http://docker-proxy:2375", client=cli2)
    rt2._idle_since["cid-recover"] = (0.0, 10)
    orig_client = rt2._client

    def _boom() -> Any:
        raise RuntimeError("socket proxy temporarily down")

    rt2._client = _boom
    with pytest.raises(RuntimeError, match="socket proxy"):
        rt2.sweep_idle(now_monotonic=100.0)
    assert "cid-recover" in rt2._idle_since
    assert "cid-recover" not in rt2._sweeping
    rt2._client = orig_client
    assert rt2.sweep_idle(now_monotonic=100.0) == 1
    assert recovered.removed is True


def test_docker_exec_handle_sets_transport_error_on_api_failure() -> None:
    """REQ-REF-04: DockerExecHandle distinguishes daemon transport failure from agent exit."""

    class _BrokenApi:
        def exec_start(self, exec_id: str, **kwargs: Any) -> tuple[bytes, bytes]:
            raise RuntimeError("socket proxy dropped connection")

        def exec_inspect(self, exec_id: str) -> dict[str, Any]:
            return {"ExitCode": 0, "Pid": 0}

    class _BrokenClient:
        api = _BrokenApi()

    handle = DockerExecHandle(_BrokenClient(), _FakeContainer("cid-x", {}), "exec-x", 10.0)
    res = handle.wait(timeout_seconds=5.0)
    assert res.transport_error is True
    assert b"socket proxy dropped connection" in res.stderr


def test_openshell_policy_mapping_and_wait_deleted_replacement() -> None:
    deleted_waits: list[str] = []

    @dataclass
    class _Sess:
        sandbox_id: str
        state: str
        labels: dict[str, str]

    class _FakeOpenShellClient:
        def __init__(self) -> None:
            self.session: _Sess | None = _Sess("old-1", "running", {"sourdough.policy_sha": "old"})

        def health(self) -> bool:
            return True

        def get_session(self, **kwargs: Any) -> _Sess | None:
            return self.session

        def delete_session(self, sandbox_id: str) -> None:
            self.session = None

        def wait_deleted(self, *, expected_sandbox_id: str) -> None:
            deleted_waits.append(expected_sandbox_id)

        def create_session(self, **kwargs: Any) -> _Sess:
            self.session = _Sess("new-2", "running", dict(kwargs["labels"]))
            return self.session

    rt = OpenShellSandboxRuntime(workspace="sd-inst-a", client=_FakeOpenShellClient())
    handle = rt.acquire(_spec(policy_sha="new-sha"))
    assert handle.sandbox_id == "new-2"
    assert deleted_waits == ["old-1"]

    pol_dict = build_openshell_policy_dict(_spec().policy)
    assert pol_dict["network"]["allow_network"] is False
    assert pol_dict["network"]["allowed_endpoints"][0]["port"] == 8000


def test_registry_fails_closed_when_backend_unavailable() -> None:
    reg = SandboxRuntimeRegistry()
    # Neither openshell nor docker extra is installed in minimal unit CI -> must fail closed.
    with pytest.raises(DomainRefused, match="unavailable"):
        reg.resolve(SandboxConfig(runtime="openshell"), require_available=True)
