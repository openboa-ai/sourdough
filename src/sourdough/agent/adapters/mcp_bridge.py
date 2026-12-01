"""Standalone stdlib-only JSON-RPC 2.0 MCP stdio-to-UDS bridge for local CLI adapters.

Launched with ``python -I <abs-path> --mcp-bridge <sock_path> <manifest_path>`` so
the bridge never imports from an Agent's writable Desk directory or user site-packages.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any


def _run_mcp_stdio_bridge(sock_path: Path, manifest_path: Path) -> int:
    """Serve JSON-RPC 2.0 MCP over stdio forwarding tools/call requests to the UDS gateway bridge."""
    tools = json.loads(manifest_path.read_text(encoding="utf-8"))
    for raw_line in sys.stdin:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            message = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict) or "id" not in message:
            continue
        msg_id = message["id"]
        method = message.get("method")
        if method == "initialize":
            params = message.get("params")
            proto = (
                params.get("protocolVersion", "2024-11-05")
                if isinstance(params, dict)
                else "2024-11-05"
            )
            result: dict[str, Any] = {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "sourdough-gateway", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": tools}
        elif method == "tools/call":
            params = message.get("params")
            if not isinstance(params, dict):
                result = {
                    "isError": True,
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "ok": False,
                                    "code": "invalid_args",
                                    "error_message": "MCP tools/call params must be an object",
                                }
                            ),
                        }
                    ],
                }
            else:
                name = str(params.get("name") or "")
                args = params.get("arguments")
                if args is None:
                    args = {}
                call_id = f"mcp-{msg_id}"
                req_bytes = (
                    json.dumps(
                        {"call_id": call_id, "tool": name, "arguments": args},
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    + "\n"
                ).encode("utf-8")
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                        client.settimeout(30.0)
                        client.connect(str(sock_path))
                        client.sendall(req_bytes)
                        buf = b""
                        while b"\n" not in buf and len(buf) < 1_048_576:
                            chunk = client.recv(4096)
                            if not chunk:
                                break
                            buf += chunk
                    reply = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                except (OSError, ValueError) as exc:
                    result = {
                        "isError": True,
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "ok": False,
                                        "code": "internal_error",
                                        "error_message": str(exc),
                                    },
                                    sort_keys=True,
                                ),
                            }
                        ],
                    }
                else:
                    if not isinstance(reply, dict) or not reply.get("ok"):
                        err_payload = {
                            "ok": False,
                            "code": "internal_error",
                            "error_message": (
                                reply.get("error", "Tool call refused")
                                if isinstance(reply, dict)
                                else "Invalid gateway bridge reply"
                            ),
                        }
                        result = {
                            "isError": True,
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(err_payload, sort_keys=True),
                                }
                            ],
                        }
                    else:
                        tool_res = reply.get("result", {})
                        is_err = (
                            isinstance(tool_res, dict) and tool_res.get("ok") is False
                        )
                        result = {
                            "isError": is_err,
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(tool_res, sort_keys=True),
                                }
                            ],
                        }
        else:
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {"code": -32601, "message": "Unknown method"},
                    }
                ),
                flush=True,
            )
            continue
        print(
            json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}),
            flush=True,
        )
    return 0


def _pump_bidirectional(a: socket.socket, b: socket.socket) -> None:
    def _pipe(src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                chunk = src.recv(16384)
                if not chunk:
                    break
                dst.sendall(chunk)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    t1 = threading.Thread(target=_pipe, args=(a, b), daemon=True)
    t2 = threading.Thread(target=_pipe, args=(b, a), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    for sock in (a, b):
        try:
            sock.close()
        except OSError:
            pass


def _run_uds_http_relay(uds_path: Path, path_prefix: str, child_cmd: list[str]) -> int:
    """Bind an in-namespace loopback TCP port forwarding exclusively to the host proxy UDS socket."""
    if not child_cmd:
        return 2
    stop_event = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    local_port = int(srv.getsockname()[1])
    srv.listen(32)
    srv.settimeout(0.25)

    def _serve() -> None:
        while not stop_event.is_set():
            try:
                client, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                upstream.connect(str(uds_path))
            except OSError:
                client.close()
                continue
            threading.Thread(
                target=_pump_bidirectional,
                args=(client, upstream),
                daemon=True,
            ).start()

    relay_thread = threading.Thread(target=_serve, daemon=True)
    relay_thread.start()

    env = dict(os.environ)
    clean_prefix = path_prefix if path_prefix.startswith("/") else f"/{path_prefix}"
    base_url = f"http://127.0.0.1:{local_port}{clean_prefix}"
    env["GOOGLE_GEMINI_BASE_URL"] = base_url
    env["GEMINI_API_BASE_URL"] = base_url

    proc = subprocess.Popen(child_cmd, env=env)

    def _forward_term(signum: int, _frame: Any) -> None:
        try:
            proc.send_signal(signum)
        except OSError:
            pass

    signal.signal(signal.SIGTERM, _forward_term)
    try:
        return int(proc.wait())
    finally:
        stop_event.set()
        try:
            srv.close()
        except OSError:
            pass
        relay_thread.join(timeout=1.0)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--mcp-bridge":
        raise SystemExit(_run_mcp_stdio_bridge(Path(sys.argv[2]), Path(sys.argv[3])))
    if len(sys.argv) >= 6 and sys.argv[1] == "--uds-http-relay" and sys.argv[4] == "--":
        raise SystemExit(
            _run_uds_http_relay(Path(sys.argv[2]), sys.argv[3], sys.argv[5:])
        )
    raise SystemExit(2)
