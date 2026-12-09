"""Minimal httpx-backed Docker Engine HTTP client for restricted socket proxies."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict, Unpack
from urllib.parse import urlparse

import httpx

from sourdough.foundation.errors import ValidationFailedError
from sourdough.runtime.sandbox.docker_exec import demux_docker_stream

DEFAULT_MAX_EXEC_OUTPUT_BYTES = 4 * 1024 * 1024


class DockerExecCreateOptions(TypedDict, total=False):
    """Optional working directory, environment, and TTY flags for Docker exec_create."""

    workdir: str | None
    environment: Mapping[str, str] | None
    stdin: bool
    tty: bool


class DockerContainerRunOptions(TypedDict, total=False):
    """Hardened OCI container creation parameters accepted by HttpDockerClient.containers.run."""

    command: Sequence[str]
    name: str | None
    detach: bool
    init: bool
    network: str
    read_only: bool
    cap_drop: Sequence[str]
    security_opt: Sequence[str]
    pids_limit: int
    mem_limit: str | int
    nano_cpus: int
    tmpfs: Mapping[str, str]
    labels: Mapping[str, str]


def validate_socket_proxy_url(socket_proxy_url: str) -> str:
    """Ensure DockerSandboxRuntime talks only over http(s) restricted socket proxy."""
    cleaned = socket_proxy_url.strip()
    parsed = urlparse(cleaned)
    if (
        not cleaned
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or "docker.sock" in cleaned.lower()
    ):
        raise ValidationFailedError(
            "DockerSandboxRuntime requires an http(s):// restricted socket_proxy_url "
            "(direct docker.sock access is prohibited)."
        )
    return cleaned


def _parse_mem_limit(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    raw = str(value).strip().lower()
    if raw.endswith("m"):
        return int(raw[:-1]) * 1024 * 1024
    if raw.endswith("g"):
        return int(raw[:-1]) * 1024 * 1024 * 1024
    return int(raw)


def _normalize_filters(filters: Mapping[str, Any] | None) -> dict[str, list[str]]:
    if not filters:
        return {}
    out: dict[str, list[str]] = {}
    for key, val in filters.items():
        if isinstance(val, list | tuple):
            out[key] = [str(v) for v in val]
        else:
            out[key] = [str(val)]
    return out


class _HttpDockerApi:
    """Low-level Docker Engine HTTP exec adapter matching docker-py .api methods."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 300.0,
        max_output_bytes: int = DEFAULT_MAX_EXEC_OUTPUT_BYTES,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_output_bytes = max(1024, max_output_bytes)
        self._transport = transport
        self._exec_timeouts: dict[str, float] = {}

    def new_client(self, *, timeout: float) -> httpx.Client:
        """Create a bounded httpx.Client reusing any configured transport."""
        return httpx.Client(base_url=self._base_url, timeout=timeout, transport=self._transport)

    def set_exec_timeout(self, exec_id: str, timeout_seconds: float) -> None:
        """Bind a dynamic per-exec HTTP read timeout derived from ExecRequest.timeout_seconds."""
        self._exec_timeouts[exec_id] = max(30.0, timeout_seconds)

    def exec_create(
        self,
        cid: str,
        *,
        cmd: list[str],
        **options: Unpack[DockerExecCreateOptions],
    ) -> dict[str, Any]:
        workdir = options.get("workdir")
        environment = options.get("environment")
        stdin = options.get("stdin", False)
        tty = options.get("tty", False)
        env_list = [f"{k}={v}" for k, v in (environment or {}).items()]
        payload: dict[str, Any] = {
            "AttachStdout": True,
            "AttachStderr": True,
            "AttachStdin": stdin,
            "Tty": tty,
            "Cmd": list(cmd),
            "Env": env_list,
        }
        if workdir:
            payload["WorkingDir"] = workdir
        with httpx.Client(base_url=self._base_url, timeout=30.0) as client:
            resp = client.post(f"/containers/{cid}/exec", json=payload)
            resp.raise_for_status()
            return dict(resp.json())

    def exec_start(
        self,
        exec_id: str,
        *,
        demux: bool = True,
        stream: bool = False,
    ) -> tuple[bytes, bytes] | bytes:
        del stream
        effective_timeout = self._exec_timeouts.pop(exec_id, self._timeout)
        buf = bytearray()
        with (
            httpx.Client(
                base_url=self._base_url, timeout=effective_timeout, transport=self._transport
            ) as client,
            client.stream(
                "POST",
                f"/exec/{exec_id}/start",
                json={"Detach": False, "Tty": False},
                headers={"Connection": "close"},
            ) as resp,
        ):
            resp.raise_for_status()
            for chunk in resp.iter_bytes():
                if not chunk:
                    continue
                remaining = self._max_output_bytes - len(buf)
                if remaining > 0:
                    buf.extend(chunk[:remaining])
        raw = bytes(buf)
        if demux:
            return demux_docker_stream(raw)
        return raw

    def exec_inspect(self, exec_id: str) -> dict[str, Any]:
        with httpx.Client(base_url=self._base_url, timeout=15.0) as client:
            resp = client.get(f"/exec/{exec_id}/json")
            resp.raise_for_status()
            return dict(resp.json())


class _HttpContainer:
    """Container handle wrapping Docker Engine HTTP container endpoints."""

    def __init__(
        self,
        base_url: str,
        api: _HttpDockerApi,
        *,
        cid: str,
        status: str,
        labels: Mapping[str, str],
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api = api
        self.id = cid
        self.status = status
        self.labels = dict(labels)

    def remove(self, *, force: bool = False) -> None:
        with self._api.new_client(timeout=30.0) as client:
            resp = client.delete(
                f"/containers/{self.id}",
                params={"force": "true" if force else "false"},
            )
            if resp.status_code != 404:
                resp.raise_for_status()

    def exec_run(self, cmd: list[str]) -> tuple[int, bytes]:
        created = self._api.exec_create(self.id, cmd=cmd, stdin=False, tty=False)
        exec_id = str(created["Id"])
        out = self._api.exec_start(exec_id, demux=True, stream=False)
        inspect = self._api.exec_inspect(exec_id)
        exit_code = int(inspect.get("ExitCode", 0))
        if isinstance(out, tuple):
            return exit_code, out[0] + out[1]
        return exit_code, out


class _HttpContainers:
    """Collection adapter matching docker-py .containers.{list,run,get}."""

    def __init__(self, base_url: str, api: _HttpDockerApi) -> None:
        self._base_url = base_url.rstrip("/")
        self._api = api

    def list(
        self,
        *,
        all: bool = False,
        filters: Mapping[str, Any] | None = None,
    ) -> list[_HttpContainer]:
        params: dict[str, str] = {"all": "true" if all else "false"}
        norm = _normalize_filters(filters)
        if norm:
            params["filters"] = json.dumps(norm)
        with self._api.new_client(timeout=30.0) as client:
            resp = client.get("/containers/json", params=params)
            resp.raise_for_status()
            rows = resp.json()
        result: list[_HttpContainer] = []
        for row in rows:
            cid = str(row.get("Id", ""))
            state = str(row.get("State", "unknown"))
            labels = row.get("Labels") or {}
            result.append(
                _HttpContainer(self._base_url, self._api, cid=cid, status=state, labels=labels)
            )
        return result

    def get(self, cid: str) -> _HttpContainer:
        with self._api.new_client(timeout=15.0) as client:
            resp = client.get(f"/containers/{cid}/json")
            resp.raise_for_status()
            data = resp.json()
        state = str((data.get("State") or {}).get("Status", "unknown"))
        labels = (data.get("Config") or {}).get("Labels") or {}
        return _HttpContainer(
            self._base_url, self._api, cid=str(data.get("Id", cid)), status=state, labels=labels
        )

    def run(self, image: str, **kwargs: Unpack[DockerContainerRunOptions]) -> _HttpContainer:
        host_cfg: dict[str, Any] = {
            "NetworkMode": kwargs.get("network") or "bridge",
            "ReadonlyRootfs": bool(kwargs.get("read_only", True)),
            "Init": bool(kwargs.get("init", False)),
            "CapDrop": list(kwargs.get("cap_drop") or []),
            "SecurityOpt": list(kwargs.get("security_opt") or []),
            "PidsLimit": kwargs.get("pids_limit"),
            "NanoCpus": kwargs.get("nano_cpus"),
            "Tmpfs": dict(kwargs.get("tmpfs") or {}),
        }
        mem_bytes = _parse_mem_limit(kwargs.get("mem_limit"))
        if mem_bytes is not None:
            host_cfg["Memory"] = mem_bytes
        body: dict[str, Any] = {
            "Image": image,
            "Cmd": list(kwargs.get("command") or ["sleep", "infinity"]),
            "Labels": dict(kwargs.get("labels") or {}),
            "HostConfig": {k: v for k, v in host_cfg.items() if v is not None},
        }
        params: dict[str, str] = {}
        name = kwargs.get("name")
        if name:
            params["name"] = str(name)
        with self._api.new_client(timeout=60.0) as client:
            created = client.post("/containers/create", params=params, json=body)
            created.raise_for_status()
            cid = str(created.json()["Id"])
            started = client.post(f"/containers/{cid}/start")
            if started.status_code not in (204, 304):
                started.raise_for_status()
        return _HttpContainer(
            self._base_url,
            self._api,
            cid=cid,
            status="running",
            labels=body["Labels"],
        )


class HttpDockerClient:
    """Zero-extra-dependency Docker Engine HTTP client speaking over restricted socket proxy."""

    def __init__(
        self,
        *,
        base_url: str,
        max_output_bytes: int = DEFAULT_MAX_EXEC_OUTPUT_BYTES,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self.api = _HttpDockerApi(
            self._base_url, max_output_bytes=max_output_bytes, transport=transport
        )
        self.containers = _HttpContainers(self._base_url, self.api)

    def ping(self) -> bool:
        with self.api.new_client(timeout=5.0) as client:
            resp = client.get("/_ping")
            resp.raise_for_status()
        return True


__all__ = [
    "DEFAULT_MAX_EXEC_OUTPUT_BYTES",
    "DockerContainerRunOptions",
    "DockerExecCreateOptions",
    "HttpDockerClient",
    "demux_docker_stream",
    "validate_socket_proxy_url",
]
