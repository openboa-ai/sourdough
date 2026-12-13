"""Black-box Ed25519 HTTP client and live `sourdough-server` harness (0 `sourdough` imports)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import BinaryIO


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _sha256_hex(data: bytes | str) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass(frozen=True, slots=True)
class BlackBoxIdentity:
    """Standalone Ed25519 identity used strictly over the public HTTP wire contract."""

    signer: ed25519.Ed25519PrivateKey
    public_key_b64u: str
    fingerprint_sha256: str

    @classmethod
    def generate(cls) -> BlackBoxIdentity:
        """Generate a fresh Ed25519 keypair."""
        priv = ed25519.Ed25519PrivateKey.generate()
        pub_raw = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        pub_b64u = _b64u_encode(pub_raw)
        return cls(
            signer=priv,
            public_key_b64u=pub_b64u,
            fingerprint_sha256=_sha256_hex(pub_b64u),
        )

    def sign_http(
        self,
        *,
        scope: str,
        method: str,
        path_and_query: str,
        body: bytes,
    ) -> dict[str, str]:
        """Produce canonical `sourdough-http-v1` signing headers."""
        ts = str(int(time.time()))
        nonce = _b64u_encode(secrets.token_bytes(16))
        frame = "\n".join(
            (
                "sourdough-http-v1",
                scope,
                method.upper(),
                path_and_query,
                ts,
                nonce,
                _sha256_hex(body),
            )
        ).encode("utf-8")
        sig = _b64u_encode(self.signer.sign(frame))
        return {
            "X-Sourdough-Key-Fingerprint": self.fingerprint_sha256,
            "X-Sourdough-Timestamp": ts,
            "X-Sourdough-Nonce": nonce,
            "X-Sourdough-Signature": sig,
        }


class BlackBoxNodeHarness:
    """Isolated live `sourdough-server` subprocess with Ed25519 wire client."""

    def __init__(
        self,
        *,
        llm_base_url: str = "",
        llm_api_key: str = "eval-loopback-fixture-key",
        cli_provider: str | None = None,
        cli_binary: str | None = None,
        extra_env: Mapping[str, str] | None = None,
        identity: BlackBoxIdentity | None = None,
    ) -> None:
        self._llm_base_url = llm_base_url
        self._llm_api_key = llm_api_key
        self._cli_provider = cli_provider
        self._cli_binary = cli_binary
        self._extra_env = dict(extra_env or {})
        self.identity = identity or BlackBoxIdentity.generate()
        self.step_up_identity = BlackBoxIdentity.generate()
        self.data_dir = pathlib.Path(tempfile.mkdtemp(prefix="sourdough-eval-"))
        self.port = _free_loopback_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._proc: subprocess.Popen[bytes] | None = None
        self._log_path = self.data_dir / "server.log"
        self._log_file: BinaryIO | None = None
        self._http = httpx.Client(base_url=self.base_url, timeout=15.0, trust_env=False)

    def _prepare_server_env(self, default_py_path: str) -> dict[str, str]:
        if self._cli_provider is None:
            return {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": os.environ.get("PYTHONPATH") or default_py_path,
                "HOME": str(self.data_dir),
                "OPENAI_API_KEY": self._llm_api_key,
                "OPENAI_BASE_URL": self._llm_base_url,
                "SOURDOUGH_ENV": "development",
                **self._extra_env,
            }
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": os.environ.get("PYTHONPATH") or default_py_path,
            "HOME": os.environ.get("HOME") or str(pathlib.Path.home()),
            "SOURDOUGH_ENV": "development",
        }
        for k in (
            "USER",
            "LOGNAME",
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "TERM",
            "TMPDIR",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "REQUESTS_CA_BUNDLE",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
            "GEMINI_CLI_HOME",
            "XDG_CONFIG_HOME",
            "XDG_CACHE_HOME",
            "XDG_DATA_HOME",
        ):
            if (val := os.environ.get(k)) is not None:
                env[k] = val
        env.update(self._extra_env)
        bind_cmd = [
            sys.executable,
            "-m",
            "sourdough.cli",
            "--data-dir",
            str(self.data_dir),
            "llm",
            "bind",
            self._cli_provider,
            "--method",
            "cli",
        ]
        if self._cli_binary:
            bind_cmd.extend(["--binary", self._cli_binary])
        try:
            subprocess.run(
                bind_cmd, env=env, check=True, capture_output=True, text=True, timeout=15
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            raise RuntimeError(
                f"Failed to bind CLI provider '{self._cli_provider}': {detail}"
            ) from exc
        return env

    def start(self) -> None:
        """Write `host.json` operator key, boot `sourdough-server`, and wait for `/healthz`."""
        host_json = self.data_dir / "host.json"
        host_json.write_text(
            json.dumps({"operator_public_keys": [self.identity.public_key_b64u]}, indent=2) + "\n",
            encoding="utf-8",
        )
        host_json.chmod(0o600)
        repo_root = pathlib.Path(__file__).resolve().parents[1]
        default_py_path = os.pathsep.join((str(repo_root / "src"), str(repo_root)))
        env = self._prepare_server_env(default_py_path)
        cmd = [
            sys.executable,
            "-m",
            "sourdough.server",
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--data-dir",
            str(self.data_dir),
            "--allow-local-dev-stepup",
        ]
        if self._cli_provider is not None:
            cmd.append("--allow-local-cli-llm")
        self._log_file = self._log_path.open("wb")
        self._proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                if self._log_file is not None:
                    self._log_file.flush()
                out = (
                    self._log_path.read_text(encoding="utf-8", errors="replace")
                    if self._log_path.is_file()
                    else ""
                )
                if self._llm_api_key:
                    out = out.replace(self._llm_api_key, "[REDACTED]")
                raise RuntimeError(f"sourdough-server exited prematurely: {out}")
            try:
                r = self._http.get("/healthz")
                if r.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        raise RuntimeError("Timed out waiting for sourdough-server /healthz")

    def stop(self) -> None:
        """Terminate `sourdough-server` cleanly and delete temporary data directory."""
        self._http.close()
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=8.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=3.0)
            self._proc = None
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def request(
        self,
        method: str,
        path_and_query: str,
        *,
        scope: str,
        json_body: Mapping[str, object] | None = None,
        raw_body: bytes | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Execute one signed HTTP request against the live `sourdough-server`."""
        if raw_body is not None:
            body_bytes = raw_body
        elif json_body is not None:
            body_bytes = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
        else:
            body_bytes = b""
        headers = self.identity.sign_http(
            scope=scope,
            method=method,
            path_and_query=path_and_query,
            body=body_bytes,
        )
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        return self._http.request(
            method.upper(),
            path_and_query,
            content=body_bytes if body_bytes else None,
            headers=headers,
        )

    def step_up_request(
        self,
        method: str,
        path_and_query: str,
        *,
        company_id: str,
        json_body: Mapping[str, object] | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Issue `/auth/challenge`, sign with distinct step-up key, and dispatch request."""
        body_bytes = (
            json.dumps(json_body, separators=(",", ":")).encode("utf-8")
            if json_body is not None
            else b""
        )
        confirm_slug = next(
            (v for k, v in (extra_headers or {}).items() if k.lower() == "x-confirm-company-slug"),
            "",
        )
        r_chal = self.request(
            "POST",
            f"/api/v1/companies/{company_id}/auth/challenge",
            scope=company_id,
            json_body={
                "method": method.upper(),
                "path_and_query": path_and_query,
                "body_sha256": _sha256_hex(body_bytes),
                "confirm_slug_header": confirm_slug,
            },
        )
        if r_chal.status_code != 200:
            raise AssertionError(f"auth/challenge failed ({r_chal.status_code}): {r_chal.text}")
        chal = r_chal.json()
        digest_hex = str(chal["canonical_digest_sha256"])
        sig = _b64u_encode(self.step_up_identity.signer.sign(digest_hex.encode("ascii")))
        merged = {
            **(dict(extra_headers) if extra_headers else {}),
            "X-Sourdough-Step-Up-Challenge": str(chal["challenge_id"]),
            "X-Sourdough-Step-Up-Assertion": sig,
        }
        return self.request(
            method,
            path_and_query,
            scope=company_id,
            raw_body=body_bytes,
            extra_headers={
                **merged,
                **({"Content-Type": "application/json"} if json_body is not None else {}),
            },
        )

    def create_company_and_agent(
        self,
        *,
        slug: str = "eval-co",
        name: str = "Eval Co",
        agent_slug: str = "ops-agent",
        model: str = "gpt-6-luna",
    ) -> tuple[str, str]:
        """Bootstrap one sovereign company and active agent over `/api/v1`."""
        r_comp = self.request(
            "POST",
            "/api/v1/companies",
            scope="host",
            json_body={
                "slug": slug,
                "name": name,
                "owner_display_name": "Eval Founder",
                "owner_device_name": "Eval Runner",
                "owner_device_kind": "cli",
                "step_up_credential_kind": "local_dev_key",
                "step_up_credential_id": "eval_stepup_key",
                "step_up_public_key_cose": self.step_up_identity.public_key_b64u,
            },
        )
        if r_comp.status_code != 201:
            raise AssertionError(f"create_company failed ({r_comp.status_code}): {r_comp.text}")
        comp_id = str(r_comp.json()["company"]["company_id"])

        r_agent = self.step_up_request(
            "POST",
            f"/api/v1/companies/{comp_id}/agents",
            company_id=comp_id,
            json_body={
                "slug": agent_slug,
                "name": "Ops Agent",
                "role_summary": "Autonomous operations agent for black-box evaluation.",
                "model_preference": model,
            },
        )
        if r_agent.status_code != 201:
            raise AssertionError(f"create_agent failed ({r_agent.status_code}): {r_agent.text}")
        agent_id = str(r_agent.json()["agent_id"])
        return comp_id, agent_id

    def put_workspace_file(
        self,
        company_id: str,
        *,
        path: str,
        content: str,
        message: str,
        expected_head_sha: str,
        step_up: bool = False,
    ) -> str:
        """Commit one workspace file directly onto `main` over `/api/v1` and return new SHA."""
        payload = {
            "path": path,
            "content": content,
            "message": message,
            "expected_head_sha": expected_head_sha,
        }
        route = f"/api/v1/companies/{company_id}/workspace/file"
        resp = (
            self.step_up_request("PUT", route, company_id=company_id, json_body=payload)
            if step_up
            else self.request("PUT", route, scope=company_id, json_body=payload)
        )
        if resp.status_code != 200:
            raise AssertionError(
                f"put_workspace_file({path}) failed ({resp.status_code}): {resp.text}"
            )
        return str(resp.json()["head_commit_sha"])

    def get_workspace_file(self, company_id: str, path: str, *, ref: str = "main") -> str:
        """Read UTF-8 content of a published workspace file over `/api/v1`."""
        q_path = urllib.parse.quote(path, safe="")
        q_ref = urllib.parse.quote(ref, safe="")
        resp = self.request(
            "GET",
            f"/api/v1/companies/{company_id}/workspace/file?path={q_path}&ref={q_ref}",
            scope=company_id,
        )
        if resp.status_code != 200:
            raise AssertionError(
                f"get_workspace_file({path}) failed ({resp.status_code}): {resp.text}"
            )
        return str(resp.json()["content"])

    def wait_for_task_status(
        self,
        company_id: str,
        task_id: str,
        expected: set[str],
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, object]:
        """Poll `GET /api/v1/companies/{id}/tasks/{task_id}` until status enters `expected`."""
        deadline = time.monotonic() + timeout_s
        last_task: dict[str, object] = {}
        while time.monotonic() < deadline:
            resp = self.request(
                "GET", f"/api/v1/companies/{company_id}/tasks/{task_id}", scope=company_id
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    last_task = data
                    if str(data.get("status", "")) in expected:
                        return data
            time.sleep(0.15)
        raise AssertionError(
            f"Timed out waiting for task {task_id} status in {sorted(expected)}; last={last_task}"
        )
