"""Pure-stdlib loopback Docker Engine HTTP API twin for zero-backdoor black-box evals.

Implements strictly the standard Docker Engine HTTP wire protocol consumed by
DockerSandboxRuntime / HttpDockerClient (0 imports from src/sourdough/) so evals exercise
real Plane 1 ShiftTokens, :8000 ActionGateway, :8000 Git Smart HTTP, native pre-receive
hooks, and ephemeral Plane 1 SandboxBranchVerifier containers without weakening :8080 auth.
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import pathlib
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

_API_VERSION_RE = re.compile(r"^/v\d+\.\d+")
_SHIFT_NONCE_RE = re.compile(r"eval-shift:([a-f0-9-]+)")


def _frame_docker_stream(stdout: bytes, stderr: bytes) -> bytes:
    """Encode stdout/stderr using Docker Engine 8-byte multiplexed stream frames."""
    parts: list[bytes] = []
    if stdout:
        parts.append(struct.pack(">BxxxI", 1, len(stdout)) + stdout)
    if stderr:
        parts.append(struct.pack(">BxxxI", 2, len(stderr)) + stderr)
    return b"".join(parts)


@dataclass
class AgentProxySession:
    """Live Plane 2 session holding a real Plane 1 ShiftToken & synced /repo clone."""

    agent_id: str
    gateway_url: str
    shift_token: str
    repo_dir: pathlib.Path
    agent_dir: pathlib.Path
    prompt_text: str
    env: dict[str, str]

    def http_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req_headers = {
            "Authorization": f"Bearer {self.shift_token}",
            "Content-Type": "application/json",
            **(headers or {}),
        }
        url = f"{self.gateway_url.rstrip('/')}{path}"
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def call_action(
        self,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        dry_run: bool = False,
        timeout: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        payload: dict[str, Any] = {"action": action, "args": args or {}, "dry_run": dry_run}
        if idempotency_key is not None:
            payload["idempotency_key"] = idempotency_key
        return self.http_json("POST", "/v1/actions/call", payload, timeout=timeout)

    def list_actions(
        self, *, query: str | None = None, namespace: str | None = None
    ) -> tuple[int, dict[str, Any]]:
        params: dict[str, str] = {}
        if query:
            params["q"] = query
        if namespace:
            params["namespace"] = namespace
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        return self.http_json("GET", f"/v1/actions{qs}")

    def describe_action(self, action: str) -> tuple[int, dict[str, Any]]:
        return self.http_json("GET", f"/v1/actions/{urllib.parse.quote(action, safe='')}")

    def git(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        """Run real git against the :8000 Git Smart HTTP proxy using this shift's Bearer token."""
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"),
            "GIT_TERMINAL_PROMPT": "0",
            **{k: v for k, v in self.env.items() if k.startswith(("GIT_", "HOME"))},
        }
        return subprocess.run(
            ["git", *args],
            cwd=self.repo_dir,
            env=env,
            capture_output=True,
            check=False,
        )

    def run_sd(
        self,
        *args: str,
        stdin_text: str | None = None,
        token_override: str | None = None,
        timeout: float = 20.0,
    ) -> tuple[int, dict[str, Any], str]:
        """Execute real `sd` CLI subprocess (`python -m sourdough.sdk.cli`) via Plane 1 token."""
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"),
            "HOME": str(self.agent_dir.parent),
            "SOURDOUGH_GATEWAY_URL": self.gateway_url,
            "SOURDOUGH_SHIFT_TOKEN": (
                token_override if token_override is not None else self.shift_token
            ),
            "SOURDOUGH_REPO_ROOT": str(self.repo_dir),
        }
        if "PYTHONPATH" in os.environ:
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]
        proc = subprocess.run(
            [sys.executable, "-m", "sourdough.sdk.cli", *args],
            cwd=self.repo_dir,
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        raw_out = proc.stdout.strip()
        raw_err = proc.stderr.strip()
        parsed: dict[str, Any] = {}
        for candidate in (raw_out, raw_err):
            if candidate:
                try:
                    loaded = json.loads(candidate)
                    if isinstance(loaded, dict):
                        parsed = loaded
                        break
                except json.JSONDecodeError:
                    continue
        return proc.returncode, parsed, raw_err


@dataclass
class _ContainerState:
    cid: str
    name: str
    image: str
    labels: dict[str, str]
    status: str
    root: pathlib.Path


@dataclass
class _ExecState:
    exec_id: str
    cid: str
    cmd: list[str]
    workdir: str | None
    env: dict[str, str]
    exit_code: int = 0
    pid: int = 1001


@dataclass
class _PendingShiftCallback:
    callback: Callable[[AgentProxySession], Any]
    done: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: BaseException | None = None


def _parse_env_list(raw_env: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in raw_env or []:
        key, sep, val = str(entry).partition("=")
        if sep:
            out[key] = val
    return out


def _matches_filters(container: _ContainerState, filters: dict[str, Any]) -> bool:
    for raw_label in filters.get("label") or []:
        k, sep, v = str(raw_label).partition("=")
        if sep:
            if container.labels.get(k) != v:
                return False
        elif k not in container.labels:
            return False
    return True


def _map_container_path(root: pathlib.Path, raw_path: str) -> pathlib.Path:
    """Map container paths (/repo, /tmp, /home/agent) strictly inside container root."""
    clean = raw_path.strip()
    if clean == "/repo" or clean.startswith("/repo/"):
        rel = clean[len("/repo") :].lstrip("/")
        base = root / "repo"
    elif clean == "/tmp" or clean.startswith("/tmp/"):
        rel = clean[len("/tmp") :].lstrip("/")
        base = root / "tmp"
    elif clean == "/home/agent" or clean.startswith("/home/agent/"):
        rel = clean[len("/home/agent") :].lstrip("/")
        base = root / "home" / "agent"
    else:
        rel = clean.lstrip("/")
        base = root / "fs"
    resolved = (base / rel).resolve()
    root_resolved = root.resolve()
    if root_resolved != resolved and root_resolved not in resolved.parents:
        raise ValueError(f"Container path '{raw_path}' escapes sandbox root.")
    return resolved


def _rewrite_arg(root: pathlib.Path, token: str) -> str:
    for prefix in ("/repo", "/tmp", "/home/agent"):
        if token == prefix or token.startswith(f"{prefix}/"):
            return str(_map_container_path(root, token))
    return token


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _signal_proc(proc: subprocess.Popen[bytes], sig: int) -> None:
    if os.name == "posix":
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        else:
            return
    try:
        if sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()
    except ProcessLookupError:
        return


def _terminate_proc(proc: subprocess.Popen[bytes], *, timeout: float = 1.5) -> bool:
    """Terminate a twin subprocess (and POSIX process group); return True once exited."""
    if proc.poll() is not None:
        return True
    _signal_proc(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _signal_proc(proc, signal.SIGKILL)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
    return proc.poll() is not None and not _pid_alive(proc.pid)


class DockerSandboxTwin:
    """Loopback Docker Engine HTTP server with isolated per-container sandboxes."""

    def __init__(self, root_dir: pathlib.Path) -> None:
        self._root_dir = root_dir / "docker-twin"
        self._root_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._containers: dict[str, _ContainerState] = {}
        self._execs: dict[str, _ExecState] = {}
        self._callbacks: dict[str, _PendingShiftCallback] = {}
        self._ambient_handlers: dict[str, Callable[[AgentProxySession], Any]] = {}
        self._active_procs: dict[subprocess.Popen[bytes], str] = {}
        self._leaked_pids: list[int] = []
        self._stopping: bool = False
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url: str = ""
        self.exec_history: list[tuple[str, list[str]]] = []
        self.ambient_errors: list[str] = []

    def _dispatch_get(self, path: str, qs: dict[str, list[str]]) -> tuple[int, bytes | Any, str]:
        if path == "/_ping":
            return 200, b"OK", "text/plain"
        if path == "/version":
            return 200, {"ApiVersion": "1.45", "Version": "27.0.0-twin"}, "application/json"
        if path == "/containers/json":
            filters_raw = (qs.get("filters") or [""])[0]
            filters = json.loads(filters_raw) if filters_raw else {}
            return 200, self._list_containers(filters), "application/json"
        m_cont = re.fullmatch(r"/containers/([^/]+)/json", path)
        if m_cont:
            info = self._inspect_container(m_cont.group(1))
            return (
                (200, info, "application/json")
                if info is not None
                else (404, {"message": "No such container"}, "application/json")
            )
        m_exec = re.fullmatch(r"/exec/([^/]+)/json", path)
        if m_exec:
            info = self._inspect_exec(m_exec.group(1))
            return (
                (200, info, "application/json")
                if info is not None
                else (404, {"message": "No such exec instance"}, "application/json")
            )
        return 404, {"message": f"Unsupported GET {path}"}, "application/json"

    def _dispatch_post(
        self, path: str, qs: dict[str, list[str]], body: dict[str, Any]
    ) -> tuple[int, bytes | Any, str]:
        if path == "/containers/create":
            name = (qs.get("name") or [""])[0]
            cid = self._create_container(name=name, body=body)
            return 201, {"Id": cid, "Warnings": []}, "application/json"
        m_start = re.fullmatch(r"/containers/([^/]+)/start", path)
        if m_start:
            if not self._start_container(m_start.group(1)):
                return 404, {"message": "No such container"}, "application/json"
            return 204, b"", "text/plain"
        m_ec = re.fullmatch(r"/containers/([^/]+)/exec", path)
        if m_ec:
            eid = self._create_exec(m_ec.group(1), body)
            return (
                (201, {"Id": eid}, "application/json")
                if eid is not None
                else (404, {"message": "No such container"}, "application/json")
            )
        m_es = re.fullmatch(r"/exec/([^/]+)/start", path)
        if m_es:
            framed = self._start_exec(m_es.group(1))
            return (
                (200, framed, "application/vnd.docker.multiplexed-stream")
                if framed is not None
                else (404, {"message": "No such exec instance"}, "application/json")
            )
        return 404, {"message": f"Unsupported POST {path}"}, "application/json"

    def _dispatch_delete(self, path: str) -> tuple[int, bytes | Any, str]:
        m_del = re.fullmatch(r"/containers/([^/]+)", path)
        if m_del:
            if not self._remove_container(m_del.group(1)):
                return 404, {"message": "No such container"}, "application/json"
            return 204, b"", "text/plain"
        return 404, {"message": f"Unsupported DELETE {path}"}, "application/json"

    def _build_handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        twin = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                return dict(json.loads(raw.decode("utf-8"))) if raw else {}

            def _respond(self, code: int, payload: bytes | Any, ctype: str) -> None:
                body = (
                    payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                )
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if body:
                        self.wfile.write(body)
                except BrokenPipeError, ConnectionResetError:
                    return

            def _route(self) -> tuple[str, dict[str, list[str]]]:
                parsed = urllib.parse.urlsplit(self.path)
                return _API_VERSION_RE.sub("", parsed.path), urllib.parse.parse_qs(parsed.query)

            def do_GET(self) -> None:
                path, qs = self._route()
                self._respond(*twin._dispatch_get(path, qs))

            def do_POST(self) -> None:
                path, qs = self._route()
                self._respond(*twin._dispatch_post(path, qs, self._read_json()))

            def do_DELETE(self) -> None:
                path, _ = self._route()
                self._respond(*twin._dispatch_delete(path))

        return _Handler

    def start(self) -> str:
        if self._server is not None:
            return self.url
        with self._lock:
            self._stopping = False
            self._leaked_pids.clear()
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._build_handler())
        server.daemon_threads = True
        server.block_on_close = False
        self._server = server
        port = server.server_address[1]
        self.url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    @property
    def active_container_count(self) -> int:
        with self._lock:
            return len(self._containers)

    @property
    def leaked_pids(self) -> tuple[int, ...]:
        with self._lock:
            candidates = set(self._leaked_pids)
            candidates.update(p.pid for p in self._active_procs if p.poll() is None)
        return tuple(sorted(pid for pid in candidates if _pid_alive(pid)))

    def _terminate_procs(self, procs: list[subprocess.Popen[bytes]]) -> None:
        for proc in procs:
            if not _terminate_proc(proc):
                with self._lock:
                    if proc.pid not in self._leaked_pids:
                        self._leaked_pids.append(proc.pid)

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
            running_procs = list(self._active_procs)
        self._terminate_procs(running_procs)
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        with self._lock:
            remaining_procs = list(self._active_procs)
        self._terminate_procs(remaining_procs)
        with self._lock:
            roots = [c.root for c in self._containers.values()]
            self._containers.clear()
            self._execs.clear()
            self._callbacks.clear()
            self._ambient_handlers.clear()
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)

    def register_shift_callback(
        self, callback: Callable[[AgentProxySession], Any]
    ) -> tuple[str, _PendingShiftCallback]:
        nonce = uuid.uuid4().hex
        pending = _PendingShiftCallback(callback=callback)
        with self._lock:
            self._callbacks[nonce] = pending
        return nonce, pending

    def set_ambient_handler(
        self, agent_id: str, handler: Callable[[AgentProxySession], Any] | None
    ) -> None:
        with self._lock:
            if handler is None:
                self._ambient_handlers.pop(agent_id, None)
            else:
                self._ambient_handlers[agent_id] = handler

    def _list_containers(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        with self._lock:
            rows = []
            for c in self._containers.values():
                if _matches_filters(c, filters):
                    rows.append(
                        {
                            "Id": c.cid,
                            "Names": [f"/{c.name}"] if c.name else [],
                            "Image": c.image,
                            "State": c.status,
                            "Labels": dict(c.labels),
                        }
                    )
            return rows

    def _inspect_container(self, cid: str) -> dict[str, Any] | None:
        with self._lock:
            c = self._containers.get(cid)
            if c is None:
                return None
            return {
                "Id": c.cid,
                "Name": f"/{c.name}" if c.name else "",
                "State": {"Status": c.status, "Running": c.status == "running"},
                "Config": {"Image": c.image, "Labels": dict(c.labels)},
            }

    def _create_container(self, *, name: str, body: dict[str, Any]) -> str:
        cid = uuid.uuid4().hex[:24]
        croot = self._root_dir / "containers" / cid
        (croot / "repo").mkdir(parents=True, exist_ok=True)
        (croot / "tmp").mkdir(parents=True, exist_ok=True)
        (croot / "home" / "agent").mkdir(parents=True, exist_ok=True)
        state = _ContainerState(
            cid=cid,
            name=name or f"twin-{cid[:8]}",
            image=str(body.get("Image") or "sourdough-agent:dev"),
            labels={str(k): str(v) for k, v in (body.get("Labels") or {}).items()},
            status="created",
            root=croot,
        )
        with self._lock:
            self._containers[cid] = state
        return cid

    def _start_container(self, cid: str) -> bool:
        with self._lock:
            c = self._containers.get(cid)
            if c is None:
                return False
            c.status = "running"
            return True

    def _remove_container(self, cid: str) -> bool:
        with self._lock:
            c = self._containers.pop(cid, None)
            procs = [p for p, owner in self._active_procs.items() if owner == cid]
        if c is None:
            return False
        self._terminate_procs(procs)
        shutil.rmtree(c.root, ignore_errors=True)
        return True

    def _create_exec(self, cid: str, body: dict[str, Any]) -> str | None:
        with self._lock:
            if cid not in self._containers:
                return None
            eid = uuid.uuid4().hex[:24]
            self._execs[eid] = _ExecState(
                exec_id=eid,
                cid=cid,
                cmd=[str(x) for x in (body.get("Cmd") or [])],
                workdir=str(body["WorkingDir"]) if body.get("WorkingDir") else None,
                env=_parse_env_list(body.get("Env")),
            )
            return eid

    def _inspect_exec(self, eid: str) -> dict[str, Any] | None:
        with self._lock:
            ex = self._execs.get(eid)
            if ex is None:
                return None
            return {"ID": ex.exec_id, "Running": False, "ExitCode": ex.exit_code, "Pid": ex.pid}

    def _start_exec(self, eid: str) -> bytes | None:
        with self._lock:
            ex = self._execs.get(eid)
            if ex is None:
                return None
            container = self._containers.get(ex.cid)
        if container is None:
            return None
        self.exec_history.append((container.labels.get("sourdough.agent_id", ""), list(ex.cmd)))
        rc, out, err = self._execute(container, ex)
        with self._lock:
            ex.exit_code = rc
        return _frame_docker_stream(out, err)

    def _handle_chunked_write(
        self, container: _ContainerState, cmd: list[str]
    ) -> tuple[int, bytes, bytes]:
        sandbox_path, is_append, b64_data, is_final = cmd[3], cmd[4], cmd[5], cmd[6]
        target = _map_container_path(container.root, sandbox_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".sd_tmp")
        mode = "wb" if is_append == "0" else "ab"
        with open(tmp, mode) as handle:
            handle.write(base64.b64decode(b64_data))
        os.chmod(tmp, 0o600)
        if is_final == "1":
            os.replace(tmp, target)
        return 0, b"", b""

    def _handle_acpx_prompt(
        self, container: _ContainerState, ex: _ExecState
    ) -> tuple[int, bytes, bytes]:
        prompt_path = "/tmp/shift_prompt.md"
        if "--file" in ex.cmd:
            idx = ex.cmd.index("--file")
            if idx + 1 < len(ex.cmd):
                prompt_path = ex.cmd[idx + 1]
        mapped_prompt = _map_container_path(container.root, prompt_path)
        prompt_text = (
            mapped_prompt.read_text(encoding="utf-8", errors="replace")
            if mapped_prompt.exists()
            else ""
        )
        agent_id = container.labels.get("sourdough.agent_id", "")
        repo_dir = container.root / "repo"
        raw_agent_dir = ex.env.get("SOURDOUGH_AGENT_DIR", f"/repo/agents/{agent_id}")
        agent_dir = _map_container_path(container.root, raw_agent_dir)
        session = AgentProxySession(
            agent_id=agent_id,
            gateway_url=ex.env.get("SOURDOUGH_GATEWAY_URL", ""),
            shift_token=ex.env.get("SOURDOUGH_SHIFT_TOKEN", ""),
            repo_dir=repo_dir,
            agent_dir=agent_dir,
            prompt_text=prompt_text,
            env=dict(ex.env),
        )

        nonces = _SHIFT_NONCE_RE.findall(prompt_text)
        matched_any = False
        for nonce in nonces:
            with self._lock:
                pending = self._callbacks.pop(nonce, None)
            if pending is None:
                continue
            matched_any = True
            try:
                pending.result = pending.callback(session)
            except BaseException as exc:
                pending.error = exc
            finally:
                pending.done.set()

        if not matched_any:
            with self._lock:
                ambient = self._ambient_handlers.get(agent_id)
            if ambient is not None:
                try:
                    ambient(session)
                except Exception as exc:
                    self.ambient_errors.append(str(exc))

        ndjson = (
            json.dumps(
                {
                    "type": "agent_message_chunk",
                    "text": f"Eval twin completed shift for {agent_id}.",
                }
            ).encode("utf-8")
            + b"\n"
        )
        return 0, ndjson, b""

    def _execute(self, container: _ContainerState, ex: _ExecState) -> tuple[int, bytes, bytes]:
        cmd = ex.cmd
        if not cmd:
            return 0, b"", b""
        if len(cmd) == 7 and cmd[0] == "python3" and cmd[1] == "-c" and "sd_tmp" in cmd[2]:
            return self._handle_chunked_write(container, cmd)
        if len(cmd) == 3 and cmd[0] == "python3" and cmd[1] == "-c" and ".acpx/queues" in cmd[2]:
            return 0, b"", b""
        if cmd[:2] == ["/bin/sh", "-c"] and ("pkill" in cmd[2] or "kill -TERM" in cmd[2]):
            return 0, b"", b""
        if cmd[0] == "acpx":
            if "prompt" in cmd:
                return self._handle_acpx_prompt(container, ex)
            return 0, b'{"ok":true}\n', b""

        mapped_cmd = [_rewrite_arg(container.root, arg) for arg in cmd]
        if mapped_cmd[0] == "python3":
            mapped_cmd[0] = sys.executable
        cwd = _map_container_path(container.root, ex.workdir or "/repo")
        cwd.mkdir(parents=True, exist_ok=True)
        host_path = os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin")
        py_bin = str(pathlib.Path(sys.executable).parent)
        env = {
            "PATH": f"{py_bin}:{host_path}",
            "HOME": str(container.root / "home" / "agent"),
            **{k: _rewrite_arg(container.root, v) for k, v in ex.env.items()},
        }
        with self._lock:
            if self._stopping:
                return 143, b"", b"sandbox twin stopping"
            proc = subprocess.Popen(
                mapped_cmd,
                cwd=cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=(os.name == "posix"),
            )
            self._active_procs[proc] = container.cid
        try:
            out, err = proc.communicate(timeout=60)
            return int(proc.returncode or 0), out, err
        except subprocess.TimeoutExpired:
            _terminate_proc(proc)
            out, err = proc.communicate()
            return 124, out, err
        finally:
            with self._lock:
                self._active_procs.pop(proc, None)
