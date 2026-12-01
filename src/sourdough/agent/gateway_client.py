"""Agent-zone GatewayClient implementations (in-process and 0o600 UDS bridge)."""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..errors import DomainRefused
from ..foundation.contracts import (
    CallerPrincipal,
    CapabilityCatalog,
    DeskHandle,
    Gateway,
    GatewayClient,
    GatewayResponse,
)

_SOL_LOCAL = 0
_LOCAL_PEERCRED = 0x001
_XUCRED_SIZE = 76
_SO_PEERCRED = 17
_SOCKET_PATH_LIMIT = 103
_MAX_LINE_BYTES = 1_048_576


class DirectGatewayClient:
    """In-process GatewayClient bound to one verified CallerPrincipal."""

    def __init__(self, gateway: Gateway, actor: CallerPrincipal) -> None:
        self._gateway = gateway
        self._actor = actor

    @property
    def actor(self) -> CallerPrincipal:
        return self._actor

    def list_capabilities(self) -> CapabilityCatalog:
        return self._gateway.list_capabilities(self._actor)

    def call(
        self,
        action: str,
        args: Mapping[str, Any],
        *,
        call_id: str,
        idempotency_key: str | None = None,
    ) -> GatewayResponse:
        return self._gateway.call(
            self._actor,
            action,
            args,
            call_id=call_id,
            idempotency_key=idempotency_key,
        )


def _peer_uid(conn: socket.socket) -> int:
    if sys.platform == "darwin":
        raw = conn.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, _XUCRED_SIZE)
        version, uid, _ngroups = struct.unpack_from("=IIh", raw, 0)
        if version != 0:
            raise OSError("Unsupported Darwin peer credential version")
        return int(uid)
    if sys.platform.startswith("linux"):
        raw = conn.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, 12)
        _pid, uid, _gid = struct.unpack("=iII", raw)
        return int(uid)
    raise OSError(f"Peer credential check unsupported on {sys.platform}")


def _response_to_dict(resp: GatewayResponse) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": resp.ok,
        "call_id": resp.call_id,
        "code": resp.code,
    }
    if resp.data is not None:
        out["data"] = dict(resp.data)
    if resp.missing_action is not None:
        out["missing_action"] = resp.missing_action
    if resp.resource_ref is not None:
        out["resource_ref"] = resp.resource_ref
    if resp.requestable:
        out["requestable"] = True
    if resp.error_message is not None:
        out["error_message"] = resp.error_message
    return out


class UdsGatewayBridgeServer:
    """Per-run private 0o600 UDS tool bridge forwarding CLI MCP calls to GatewayClient.

    Never exposes SQLite paths, Vault handles, or direct external network egress.
    All tool invocations (including ``desk.read`` for skills and operational memory)
    forward exclusively to ``GatewayClient.call(...)``.
    """

    def __init__(
        self,
        gateway_client: GatewayClient,
        desk: DeskHandle,
        *,
        socket_dir: Path | None = None,
    ) -> None:
        _ = desk
        self._gateway_client = gateway_client
        self._owns_dir = socket_dir is None
        if socket_dir is None:
            tmp_base = "/tmp" if Path("/tmp").is_dir() else None
            self._dir = Path(tempfile.mkdtemp(prefix="sd-gw-", dir=tmp_base))
        else:
            self._dir = socket_dir.absolute()
            self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)
        self._sock_path = self._dir / f"{uuid4().hex[:12]}.sock"
        if len(os.fsencode(self._sock_path)) > _SOCKET_PATH_LIMIT:
            raise DomainRefused("Gateway UDS path exceeds platform 103-byte limit")
        self._manifest_path = self._dir / f"{uuid4().hex[:12]}.tools.json"
        self._session_id = uuid4().hex[:12]
        self._server_sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._tool_calls_made = 0
        self._mcp_to_action: dict[str, str] = {}
        self._tool_names: list[str] = []
        self._lock = threading.Lock()
        self._conn_sem = threading.BoundedSemaphore(16)

    @property
    def socket_path(self) -> Path:
        return self._sock_path

    @property
    def manifest_path(self) -> Path:
        return self._manifest_path

    @property
    def tool_names(self) -> tuple[str, ...]:
        return tuple(self._tool_names)

    @property
    def tool_calls_made(self) -> int:
        with self._lock:
            return self._tool_calls_made

    @staticmethod
    def mcp_tool_name(action: str) -> str:
        """Encode canonical dot-separated action names into OpenAI/MCP-safe identifiers."""
        return action.replace(".", "__")

    def _build_tool_manifest(self) -> list[dict[str, Any]]:
        catalog = self._gateway_client.list_capabilities()
        self._mcp_to_action.clear()
        self._tool_names.clear()
        tools: list[dict[str, Any]] = []
        for cap in catalog.authorized:
            mcp_name = self.mcp_tool_name(cap.action)
            self._mcp_to_action[mcp_name] = cap.action
            self._tool_names.append(mcp_name)
            tools.append(
                {
                    "name": mcp_name,
                    "description": f"Sourdough Gateway action {cap.action}: {cap.description}",
                    "inputSchema": dict(cap.input_schema)
                    if cap.input_schema
                    else {"type": "object"},
                }
            )
        return tools

    def start(self) -> None:
        tools = self._build_tool_manifest()
        self._manifest_path.write_text(
            json.dumps(tools, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        os.chmod(self._manifest_path, 0o600)

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(self._sock_path))
        os.chmod(self._sock_path, 0o600)
        sock.listen(16)
        sock.settimeout(0.25)
        self._server_sock = sock
        self._thread = threading.Thread(
            target=self._serve_loop,
            name="sourdough-uds-gateway-bridge",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        for target in (self._sock_path, self._manifest_path):
            try:
                if target.exists():
                    target.unlink()
            except OSError:
                pass
        if self._owns_dir:
            try:
                self._dir.rmdir()
            except OSError:
                pass

    def __enter__(self) -> UdsGatewayBridgeServer:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def _serve_loop(self) -> None:
        sock = self._server_sock
        if sock is None:
            return
        expected_uid = os.geteuid()
        while not self._stop.is_set():
            try:
                conn, _ = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not self._conn_sem.acquire(timeout=1.0):
                with conn:
                    self._send_reply(
                        conn,
                        {
                            "ok": False,
                            "error_type": "Overloaded",
                            "error": "Bridge connection capacity exceeded",
                        },
                    )
                continue
            try:
                worker = threading.Thread(
                    target=self._handle_connection,
                    args=(conn, expected_uid),
                    daemon=True,
                )
                worker.start()
            except BaseException:
                self._conn_sem.release()
                try:
                    conn.close()
                except OSError:
                    pass
                raise

    def _handle_connection(self, conn: socket.socket, expected_uid: int) -> None:
        try:
            with conn:
                conn.settimeout(15.0)
                try:
                    if _peer_uid(conn) != expected_uid:
                        self._send_reply(
                            conn,
                            {
                                "ok": False,
                                "error_type": "AuthorizationRefused",
                                "error": "Peer UID mismatch",
                            },
                        )
                        return
                    raw = self._read_line(conn)
                    if not raw:
                        return
                    request = json.loads(raw.decode("utf-8"))
                    reply = self._dispatch(request)
                except Exception as exc:  # noqa: BLE001
                    reply = {
                        "ok": False,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    }
                self._send_reply(conn, reply)
        finally:
            self._conn_sem.release()

    def _read_line(self, conn: socket.socket) -> bytes:
        buf = bytearray()
        while True:
            nl_idx = buf.find(b"\n")
            if nl_idx != -1:
                if nl_idx > _MAX_LINE_BYTES:
                    raise ValueError(
                        f"Bridge frame exceeds {_MAX_LINE_BYTES}-byte limit"
                    )
                return bytes(buf[:nl_idx])
            if len(buf) > _MAX_LINE_BYTES:
                raise ValueError(f"Bridge frame exceeds {_MAX_LINE_BYTES}-byte limit")
            remaining = (_MAX_LINE_BYTES + 1) - len(buf)
            chunk = conn.recv(min(4096, remaining))
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) > _MAX_LINE_BYTES:
            raise ValueError(f"Bridge frame exceeds {_MAX_LINE_BYTES}-byte limit")
        return bytes(buf)

    def _send_reply(self, conn: socket.socket, payload: Mapping[str, Any]) -> None:
        encoded = (
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        try:
            conn.sendall(encoded)
        except OSError:
            pass

    def _dispatch(self, request: Any) -> dict[str, Any]:
        if not isinstance(request, dict):
            return {
                "ok": False,
                "error_type": "InvalidRequest",
                "error": "Bridge request must be a JSON object",
            }
        raw_tool = str(request.get("tool") or "").strip()
        tool = self._mcp_to_action.get(raw_tool, raw_tool.replace("__", "."))
        raw_call_id = str(request.get("call_id") or "").strip()
        call_id = (
            f"uds:{self._session_id}:{raw_call_id}"
            if raw_call_id
            else f"uds:{self._session_id}:{uuid4().hex[:12]}"
        )
        raw_args = request.get("arguments")
        args = raw_args if isinstance(raw_args, dict) else {}
        if not tool:
            return {
                "ok": False,
                "error_type": "InvalidRequest",
                "error": "Missing tool name",
            }
        with self._lock:
            self._tool_calls_made += 1

        if tool == "gateway.list_capabilities":
            catalog = self._gateway_client.list_capabilities()
            return {
                "ok": True,
                "result": {
                    "ok": True,
                    "call_id": call_id,
                    "code": "ok",
                    "data": {
                        "authorized": [asdict(item) for item in catalog.authorized],
                        "requestable_actions": list(catalog.requestable_actions),
                    },
                },
            }

        idempotency_key = request.get("idempotency_key")
        resp = self._gateway_client.call(
            tool,
            args,
            call_id=call_id,
            idempotency_key=str(idempotency_key)
            if isinstance(idempotency_key, str) and idempotency_key
            else None,
        )
        return {"ok": True, "result": _response_to_dict(resp)}


__all__ = ["DirectGatewayClient", "UdsGatewayBridgeServer"]
