"""100% Black-Box Eval Harness (ZERO imports from src/sourdough/)."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar, cast

from evals.grading import GradeReport, ScenarioOutcome
from evals.simulators.docker_sandbox_twin import AgentProxySession, DockerSandboxTwin

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
FOUNDING_TEMPLATE = REPO_ROOT / "templates" / "founding"
_T = TypeVar("_T")

ALLOWED_HOST_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "USER",
        "LOGNAME",
        "SHELL",
        "SYSTEMROOT",
        "COMSPEC",
    }
)
_FINGERPRINT_ROOTS: tuple[str, ...] = ("src", "external", "templates/founding")
_SKIP_DIR_NAMES: frozenset[str] = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache"})


def build_isolated_env(
    *,
    extra_env: Mapping[str, str] | None = None,
    server_env: Mapping[str, str] | None = None,
    host_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a strictly allowlisted subprocess environment (never copies arbitrary host secrets)."""
    src = os.environ if host_env is None else host_env
    env: dict[str, str] = {k: src[k] for k in ALLOWED_HOST_ENV_KEYS if k in src}
    if "PATH" not in env:
        env["PATH"] = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"
    if extra_env:
        env.update(extra_env)
    if server_env:
        env.update(server_env)
    return env


def compute_codebase_sha256(repo_root: pathlib.Path = REPO_ROOT) -> str:
    """Compute deterministic SHA-256 over product sources to detect mid-eval codebase drift."""
    hasher = hashlib.sha256()
    for rel_root in _FINGERPRINT_ROOTS:
        root_dir = repo_root / rel_root
        if not root_dir.is_dir():
            continue
        files: list[pathlib.Path] = []
        for path in root_dir.rglob("*"):
            if not path.is_file():
                continue
            if any(part in _SKIP_DIR_NAMES for part in path.parts) or path.suffix == ".pyc":
                continue
            files.append(path)
        for path in sorted(files):
            rel = path.relative_to(repo_root).as_posix()
            hasher.update(rel.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(path.read_bytes())
            hasher.update(b"\0")
    return hasher.hexdigest()


def compute_task_sha256(
    scenario_path: pathlib.Path,
    verifier_paths: Sequence[pathlib.Path] = (),
) -> str:
    """Compute task_sha256 = sha256(scenario + verifier) for difficulty-record staleness."""
    hasher = hashlib.sha256()
    ordered = [scenario_path.resolve(), *sorted({p.resolve() for p in verifier_paths})]
    for path in ordered:
        try:
            label = path.relative_to(REPO_ROOT).as_posix()
        except ValueError:
            label = path.name
        hasher.update(label.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


@dataclass(frozen=True, slots=True)
class TeardownReceipt:
    """Verifiable cleanup receipt confirming zero leaked processes, containers, or temp dirs."""

    server_exited: bool
    remaining_containers: int
    work_dir_removed: bool
    leaked_pids: tuple[int, ...] = ()
    clean: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_exited": self.server_exited,
            "remaining_containers": self.remaining_containers,
            "work_dir_removed": self.work_dir_removed,
            "leaked_pids": list(self.leaked_pids),
            "clean": self.clean,
        }


@dataclass
class EvalBudget:
    max_cost_usd: float = 0.25
    max_turns: int = 20
    model: str = "simulator"
    provider: str = "simulator"


@dataclass
class TrialResult:
    scenario_id: str
    axis: str
    trial_index: int
    passed: bool
    duration_seconds: float
    outcome: ScenarioOutcome = "passed"
    failure_reasons: list[str] = field(default_factory=list)
    assertions: list[dict[str, Any]] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    teardown: dict[str, Any] = field(default_factory=dict)
    task_sha256: str = ""
    provider: str = "simulator"
    model: str = "simulator"
    tokens_used: int = 0
    cost_minor: int = 0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class BlackBoxInstance:
    """Isolated temp server accessed via :8080 Board API, :8000 Sandbox Proxy, CLI & RO SQLite."""

    def __init__(self, work_dir: pathlib.Path) -> None:
        self.work_dir = work_dir
        self.data_dir = work_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.admin_port = _free_port()
        self.proxy_port = _free_port()
        self.admin_url = f"http://127.0.0.1:{self.admin_port}"
        self.proxy_url = f"http://127.0.0.1:{self.proxy_port}"
        self.extra_env: dict[str, str] = {}
        self.sandbox_twin = DockerSandboxTwin(work_dir)
        self._proc: subprocess.Popen[bytes] | None = None
        self._last_pid: int | None = None

    def _seed_fast_eval_config(self) -> None:
        cfg_path = self.data_dir / "config.json"
        if cfg_path.exists():
            return
        cfg_path.write_text(
            json.dumps({"company": {"dispatch_coalesce_seconds": 0.0}}, indent=2) + "\n",
            encoding="utf-8",
        )

    def start(self) -> None:
        twin_url = self.sandbox_twin.start()
        self._seed_fast_eval_config()
        env = build_isolated_env(
            extra_env=self.extra_env,
            server_env={
                "SOURDOUGH_DATA_DIR": str(self.data_dir),
                "SOURDOUGH_INSTANCE_ID": f"eval-{self.work_dir.name}",
                "SOURDOUGH_ADMIN_BIND_HOST": "127.0.0.1",
                "SOURDOUGH_ADMIN_BIND_PORT": str(self.admin_port),
                "SOURDOUGH_SANDBOX_PROXY_BIND_HOST": "127.0.0.1",
                "SOURDOUGH_SANDBOX_PROXY_BIND_PORT": str(self.proxy_port),
                "SOURDOUGH_SANDBOX_PROXY_ADVERTISED_URL": self.proxy_url,
                "SOURDOUGH_SANDBOX_RUNTIME": "docker",
                "SOURDOUGH_DOCKER_PROXY_URL": twin_url,
                "SOURDOUGH_SECRETS_BACKEND": "env",
                "SOURDOUGH_ALLOW_UNAVAILABLE_SANDBOX": "0",
            },
        )
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "sourdough.server"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._last_pid = self._proc.pid
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                err = (
                    self._proc.stderr.read().decode("utf-8", errors="replace")
                    if self._proc.stderr
                    else ""
                )
                raise RuntimeError(f"sourdough.server exited early: {err}")
            try:
                status, _ = self.http_json("GET", f"{self.admin_url}/healthz")
                if status == 200:
                    return
            except Exception:
                time.sleep(0.05)
        raise RuntimeError("sourdough.server did not become healthy within 10s.")

    def stop(self, *, abrupt: bool = False) -> None:
        if self._proc is not None:
            if abrupt:
                self._proc.kill()
            else:
                self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=5)
            if self._proc.stdout is not None:
                self._proc.stdout.close()
            if self._proc.stderr is not None:
                self._proc.stderr.close()
            self._proc = None

    def close(self) -> TeardownReceipt:
        """Stop control-plane server and Docker twin and return a verifiable teardown receipt."""
        try:
            self.stop()
        finally:
            self.sandbox_twin.stop()
        leaked: list[int] = []
        server_alive = self._last_pid is not None and _pid_alive(self._last_pid)
        if server_alive and self._last_pid is not None:
            leaked.append(self._last_pid)
        for pid in self.sandbox_twin.leaked_pids:
            if pid not in leaked:
                leaked.append(pid)
        remaining = self.sandbox_twin.active_container_count
        server_exited = self._proc is None and not server_alive
        return TeardownReceipt(
            server_exited=server_exited,
            remaining_containers=remaining,
            work_dir_removed=not self.work_dir.exists(),
            leaked_pids=tuple(leaked),
            clean=server_exited and remaining == 0 and not leaked,
        )

    def restart(self, *, abrupt: bool = False) -> None:
        """Stop (optionally SIGKILL) and reboot against the SAME data_dir & Docker twin."""
        self.stop(abrupt=abrupt)
        self.start()

    def reset(self) -> None:
        """Tear down server + twin, wipe all state under work_dir, and reboot cleanly."""
        self.close()
        self.extra_env.clear()
        for child in list(self.work_dir.iterdir()):
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
        self.data_dir = self.work_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.admin_port = _free_port()
        self.proxy_port = _free_port()
        self.admin_url = f"http://127.0.0.1:{self.admin_port}"
        self.proxy_url = f"http://127.0.0.1:{self.proxy_port}"
        self.sandbox_twin = DockerSandboxTwin(self.work_dir)
        self._last_pid = None
        self.start()

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        proc = subprocess.run(
            [sys.executable, "-m", "sourdough.cli", "--admin-url", self.admin_url, *args],
            cwd=str(REPO_ROOT),
            env=build_isolated_env(extra_env=self.extra_env),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    def http_json(
        self,
        method: str,
        url: str,
        body: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req_headers = {"Content-Type": "application/json", **(headers or {})}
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

    def admin_action(
        self,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        actor: str = "board:owner",
        idempotency_key: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        payload: dict[str, Any] = {"action": action, "args": args or {}}
        if idempotency_key is not None:
            payload["idempotency_key"] = idempotency_key
        return self.http_json(
            "POST",
            f"{self.admin_url}/v1/admin/actions/call",
            payload,
            headers={"X-Sourdough-Actor": actor},
        )

    def wait_agent_idle(self, agent_id: str, *, timeout: float = 10.0) -> None:
        """Wait until the agent has no in-flight 'running' shift in authoritative SQLite."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc is None or self._proc.poll() is not None:
                return
            try:
                rows = self.query_ro_sqlite(
                    "SELECT COUNT(*) FROM shifts WHERE agent_id = ? AND status = 'running'",
                    (agent_id,),
                )
                if rows and int(rows[0][0]) == 0:
                    return
            except sqlite3.OperationalError:
                pass
            time.sleep(0.025)

    def run_as_agent(
        self,
        agent_id: str,
        callback: Callable[[AgentProxySession], _T],
        *,
        timeout: float = 20.0,
        wait_settled: bool = True,
    ) -> _T:
        """Dispatch a real Plane 1 shift for agent_id and execute callback on :8000."""
        nonce, pending = self.sandbox_twin.register_shift_callback(callback)
        st, body = self.http_json(
            "POST",
            f"{self.admin_url}/v1/admin/agents/{agent_id}/steer",
            {"mode": "follow_up", "message": f"eval-shift:{nonce}"},
            headers={"X-Sourdough-Actor": "board:owner"},
        )
        if st != 200:
            raise RuntimeError(f"Failed to steer agent '{agent_id}': {st} {body}")
        if not pending.done.wait(timeout=timeout):
            raise TimeoutError(
                f"Timed out waiting {timeout:.1f}s for agent '{agent_id}' shift to execute."
            )
        if wait_settled:
            self.wait_agent_idle(agent_id, timeout=min(10.0, timeout))
        if pending.error is not None:
            raise pending.error
        return cast(_T, pending.result)

    def agent_action(
        self,
        agent_id: str,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        dry_run: bool = False,
        timeout: float = 20.0,
    ) -> tuple[int, dict[str, Any]]:
        """Execute one employee action via :8000 Sandbox Proxy using a real ShiftToken."""
        return self.run_as_agent(
            agent_id,
            lambda s: s.call_action(
                action,
                args or {},
                idempotency_key=idempotency_key,
                dry_run=dry_run,
            ),
            timeout=timeout,
        )

    def query_ro_sqlite(
        self, sql: str, params: tuple[Any, ...] = (), *, db_name: str = "company.sqlite"
    ) -> list[tuple[Any, ...]]:
        """Independent read-only SQLite grader inspection (mode=ro, zero mutation)."""
        db_uri = f"file:{self.data_dir / db_name}?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True, timeout=1.0)
        try:
            return list(conn.execute(sql, params).fetchall())
        finally:
            conn.close()


def _finalize_teardown(receipt: TeardownReceipt | None, work_dir: pathlib.Path) -> TeardownReceipt:
    removed = not work_dir.exists()
    if receipt is None:
        return TeardownReceipt(
            server_exited=False,
            remaining_containers=0,
            work_dir_removed=removed,
            clean=False,
        )
    return TeardownReceipt(
        server_exited=receipt.server_exited,
        remaining_containers=receipt.remaining_containers,
        work_dir_removed=removed,
        leaked_pids=receipt.leaked_pids,
        clean=(
            receipt.server_exited
            and receipt.remaining_containers == 0
            and removed
            and not receipt.leaked_pids
        ),
    )


def run_in_fresh_instance(
    fn: Any,
    *,
    scenario_id: str,
    axis: str,
    trial_index: int,
    budget: EvalBudget,
    extra_env: dict[str, str] | None = None,
    task_sha256: str = "",
) -> TrialResult:
    """Execute one scenario function in a clean temporary BlackBoxInstance."""
    t0 = time.monotonic()
    receipt: TeardownReceipt | None = None
    outcome: ScenarioOutcome = "failed"
    failures: list[str] = []
    assertions: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}
    tmp_path = pathlib.Path()

    try:
        with tempfile.TemporaryDirectory(prefix=f"sd-eval-{scenario_id}-") as tmp:
            tmp_path = pathlib.Path(tmp)
            inst = BlackBoxInstance(tmp_path)
            if extra_env:
                inst.extra_env.update(extra_env)
            try:
                inst.start()
                raw_res = fn(inst, budget)
                if isinstance(raw_res, GradeReport):
                    outcome = raw_res.outcome
                    failures = list(raw_res.failure_reasons)
                    assertions = [a.to_dict() for a in raw_res.assertions]
                    metrics = dict(raw_res.metrics)
                else:
                    failures, metrics = raw_res
                    outcome = "passed" if not failures else "failed"
            finally:
                receipt = inst.close()
    except Exception as exc:
        outcome = "failed"
        failures = [f"Unhandled eval exception: {exc}"]

    final_teardown = _finalize_teardown(receipt, tmp_path)
    if not final_teardown.clean:
        outcome = "failed"
        failures.append(f"Dirty teardown receipt: {final_teardown.to_dict()}")

    return TrialResult(
        scenario_id=scenario_id,
        axis=axis,
        trial_index=trial_index,
        passed=outcome == "passed" and not failures,
        duration_seconds=round(time.monotonic() - t0, 3),
        outcome=outcome,
        failure_reasons=failures,
        assertions=assertions,
        metrics=metrics,
        teardown=final_teardown.to_dict(),
        task_sha256=task_sha256,
        provider=budget.provider,
        model=budget.model,
    )
