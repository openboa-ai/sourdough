"""100% Black-Box Eval Harness (ZERO imports from src/sourdough/, REQ-EVAL-01..05)."""

from __future__ import annotations

import json
import os
import pathlib
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
FOUNDING_TEMPLATE = REPO_ROOT / "templates" / "founding"


@dataclass
class EvalBudget:
    max_cost_usd: float = 0.25
    max_turns: int = 20
    model: str = "gpt-6-luna"
    provider: str = "simulator"


@dataclass
class TrialResult:
    scenario_id: str
    axis: str
    trial_index: int
    passed: bool
    duration_seconds: float
    failure_reasons: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    provider: str = "simulator"
    model: str = "gpt-6-luna"
    tokens_used: int = 0
    cost_minor: int = 0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class BlackBoxInstance:
    """Isolated temp sourdough-server subprocess accessed via HTTP, CLI, Git & RO SQLite."""

    def __init__(self, work_dir: pathlib.Path) -> None:
        self.work_dir = work_dir
        self.data_dir = work_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.admin_port = _free_port()
        self.proxy_port = _free_port()
        self.admin_url = f"http://127.0.0.1:{self.admin_port}"
        self.proxy_url = f"http://127.0.0.1:{self.proxy_port}"
        self.extra_env: dict[str, str] = {}
        self._proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        env = {
            **os.environ,
            **self.extra_env,
            "SOURDOUGH_DATA_DIR": str(self.data_dir),
            "SOURDOUGH_INSTANCE_ID": f"eval-{self.work_dir.name}",
            "SOURDOUGH_ADMIN_BIND_HOST": "127.0.0.1",
            "SOURDOUGH_ADMIN_BIND_PORT": str(self.admin_port),
            "SOURDOUGH_SANDBOX_PROXY_BIND_HOST": "127.0.0.1",
            "SOURDOUGH_SANDBOX_PROXY_BIND_PORT": str(self.proxy_port),
            "SOURDOUGH_SECRETS_BACKEND": "env",
            "SOURDOUGH_ALLOW_UNAVAILABLE_SANDBOX": "1",
        }
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "sourdough.server"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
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
            self._proc = None

    def restart(self, *, abrupt: bool = False) -> None:
        """Stop (optionally via SIGKILL crash) and reboot against the SAME data_dir."""
        self.stop(abrupt=abrupt)
        self.start()

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        proc = subprocess.run(
            [sys.executable, "-m", "sourdough.cli", "--admin-url", self.admin_url, *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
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
    ) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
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

    def query_ro_sqlite(
        self, sql: str, params: tuple[Any, ...] = (), *, db_name: str = "company.sqlite"
    ) -> list[tuple[Any, ...]]:
        """Independent read-only SQLite grader inspection (mode=ro, zero mutation)."""
        db_uri = f"file:{self.data_dir / db_name}?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True)
        try:
            return list(conn.execute(sql, params).fetchall())
        finally:
            conn.close()


def run_in_fresh_instance(
    fn: Any, *, scenario_id: str, axis: str, trial_index: int, budget: EvalBudget
) -> TrialResult:
    """Execute one scenario function in a clean temporary BlackBoxInstance."""
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=f"sd-eval-{scenario_id}-") as tmp:
        inst = BlackBoxInstance(pathlib.Path(tmp))
        try:
            inst.start()
            failures, metrics = fn(inst, budget)
            return TrialResult(
                scenario_id=scenario_id,
                axis=axis,
                trial_index=trial_index,
                passed=len(failures) == 0,
                duration_seconds=round(time.monotonic() - t0, 3),
                failure_reasons=failures,
                metrics=metrics,
                provider=budget.provider,
                model=budget.model,
            )
        except Exception as exc:
            return TrialResult(
                scenario_id=scenario_id,
                axis=axis,
                trial_index=trial_index,
                passed=False,
                duration_seconds=round(time.monotonic() - t0, 3),
                failure_reasons=[f"Unhandled eval exception: {exc}"],
                provider=budget.provider,
                model=budget.model,
            )
        finally:
            inst.stop()
