"""Thin Harbor `BaseAgent` adapter delegating execution to a genuine Sourdough Company OS.

Compatible with Harbor's Python 3.12 runtime with zero imports from `sourdough.*`.
Reuses Harbor's built-in `Codex` installation (`setup()`), auth staging, TOML serializer,
and benchmark MCP server forwarding, keeping credentials strictly in memory behind an
authenticated loopback container bridge.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import secrets
import shlex
import tempfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar

import toml
from aiohttp import web
from harbor.agents.installed.base import with_prompt_template
from harbor.agents.installed.codex import Codex, CodexOptions
from pydantic import Field

if TYPE_CHECKING:
    from harbor.environments.base import BaseEnvironment
    from harbor.models.agent.context import AgentContext

CLEANUP_TIMEOUT_SEC = 30.0
DEFAULT_WALL_SECONDS = 1500
_MAX_BRIDGE_BYTES = 64 * 1024 * 1024
_MAX_DOWNLOAD_BYTES = 512 * 1024
_NON_SECRET_ENV_KEYS = frozenset(
    {"CODEX_HOME", "OPENAI_BASE_URL", "PATH", "HOME", "LANG", "LC_ALL", "TERM", "USER"}
)


class SourdoughHarborOptions(CodexOptions):
    """Codex-compatible Harbor agent options extended with Sourdough peer-review controls."""

    max_review_rounds: int = Field(default=2, ge=0, le=5)
    session_timeout_seconds: int = Field(default=480, ge=30, le=3600)


def _validate_filename(raw: object) -> str:
    name = str(raw or "").strip()
    if not name or any(bad in name for bad in ("/", "\\", "\x00", "..")) or name == ".":
        raise web.HTTPBadRequest(text="Invalid upload filename.")
    return name


def _validate_remote_posix_path(raw: object) -> PurePosixPath:
    text = str(raw or "").strip()
    if not text or "\x00" in text or not text.startswith("/"):
        raise web.HTTPBadRequest(text="remote_path must be a non-empty absolute POSIX path.")
    path = PurePosixPath(text)
    if ".." in path.parts:
        raise web.HTTPBadRequest(text="Path traversal rejected in remote_path.")
    return path


def _scrub_secret_values(text: str, secrets_to_scrub: tuple[str, ...]) -> str:
    cleaned = text
    for secret in secrets_to_scrub:
        if secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


class _LoopbackContainerBridge:
    """Authenticated loopback-only HTTP bridge wrapping Harbor `BaseEnvironment` calls."""

    def __init__(
        self,
        *,
        environment: BaseEnvironment,
        base_env: dict[str, str],
        agent_uid: str | None = None,
        agent_gid: str | None = None,
    ) -> None:
        self._environment = environment
        self._base_env = dict(base_env)
        vals = [
            v
            for k, v in self._base_env.items()
            if k not in _NON_SECRET_ENV_KEYS and isinstance(v, str) and len(v) >= 6
        ]
        self._secrets = tuple(sorted(set(vals), key=len, reverse=True))
        self._agent_uid, self._agent_gid = agent_uid, agent_gid
        self._token = secrets.token_urlsafe(32)
        self._runner: web.AppRunner | None = None
        self.url: str = ""

    @property
    def token(self) -> str:
        """Return CSPRNG Bearer token protecting loopback bridge endpoints."""
        return self._token

    def _check_auth(self, request: web.Request) -> None:
        if not hmac.compare_digest(
            request.headers.get("Authorization", ""), f"Bearer {self._token}"
        ):
            raise web.HTTPUnauthorized(text="Unauthorized bridge call.")

    async def _upload_private(
        self, content: str, remote_posix: PurePosixPath, filename: str
    ) -> None:
        remote_str = remote_posix.as_posix()
        parent = remote_posix.parent.as_posix()
        if parent and parent != "/":
            await self._environment.exec(command=f"mkdir -p {shlex.quote(parent)}")
        with tempfile.TemporaryDirectory(prefix="sd-harbor-ul-") as temp_dir:
            local_path = Path(temp_dir) / filename
            local_path.write_text(content, encoding="utf-8", newline="")
            await self._environment.upload_file(local_path, remote_str)
        quoted = shlex.quote(remote_str)
        if self._agent_uid is not None and self._agent_gid is not None:
            cmd = f"chown {self._agent_uid}:{self._agent_gid} {quoted} && chmod 600 {quoted}"
        elif self._environment.default_user is not None:
            owner = shlex.quote(str(self._environment.default_user))
            cmd = f"chown {owner} {quoted} && chmod 600 {quoted}"
        else:
            cmd = f"chmod 600 {quoted}"
        await self._environment.exec(command=cmd, user="root")

    async def _handle_exec(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        payload = await request.json()
        merged_env = dict(self._base_env)
        if isinstance(payload.get("env"), dict):
            merged_env.update({str(k): str(v) for k, v in payload["env"].items()})
        raw_to = payload.get("timeout_sec")
        timeout_sec = (
            raw_to
            if isinstance(raw_to, int) and not isinstance(raw_to, bool) and raw_to > 0
            else None
        )
        user = "root" if payload.get("as_root") is True else None
        try:
            res = await self._environment.exec(
                command=str(payload.get("command") or ""),
                user=user,
                env=merged_env,
                timeout_sec=timeout_sec,
            )
            return web.json_response(
                {
                    "return_code": int(res.return_code),
                    "stdout": _scrub_secret_values(res.stdout or "", self._secrets),
                    "stderr": _scrub_secret_values(res.stderr or "", self._secrets),
                }
            )
        except TimeoutError as exc:
            return web.json_response(
                {
                    "return_code": 124,
                    "stdout": "",
                    "stderr": _scrub_secret_values(str(exc), self._secrets),
                }
            )
        except RuntimeError as exc:
            msg = str(exc)
            return web.json_response(
                {
                    "return_code": 124 if "timed out" in msg.lower() else 1,
                    "stdout": "",
                    "stderr": _scrub_secret_values(msg, self._secrets),
                }
            )

    async def _handle_upload_text(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        payload = await request.json()
        await self._upload_private(
            str(payload.get("content") or ""),
            _validate_remote_posix_path(payload.get("remote_path")),
            _validate_filename(payload.get("filename") or "payload.txt"),
        )
        return web.json_response({"ok": True})

    async def _handle_upload_toml(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        payload = await request.json()
        cfg = payload.get("config")
        if not isinstance(cfg, dict):
            raise web.HTTPBadRequest(text="config must be a JSON object.")
        await self._upload_private(
            toml.dumps(cfg),
            _validate_remote_posix_path(payload.get("remote_path")),
            "config.toml",
        )
        return web.json_response({"ok": True})

    async def _handle_download_text(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        payload = await request.json()
        remote_posix = _validate_remote_posix_path(payload.get("remote_path"))
        with tempfile.TemporaryDirectory(prefix="sd-harbor-dl-") as tmp_dir:
            local_path = Path(tmp_dir) / "file.txt"
            try:
                await self._environment.download_file(remote_posix.as_posix(), local_path)
            except (OSError, RuntimeError):
                return web.json_response({"exists": False})
            if not local_path.is_file():
                return web.json_response({"exists": False})
            with local_path.open("rb") as fh:
                raw = fh.read(_MAX_DOWNLOAD_BYTES).decode("utf-8", errors="replace")
            return web.json_response(
                {"exists": True, "content": _scrub_secret_values(raw, self._secrets)}
            )

    async def start(self) -> None:
        """Start loopback-only aiohttp bridge server on an OS-assigned ephemeral port."""
        app = web.Application(client_max_size=_MAX_BRIDGE_BYTES)
        app.router.add_post("/exec", self._handle_exec)
        app.router.add_post("/upload_text", self._handle_upload_text)
        app.router.add_post("/upload_toml", self._handle_upload_toml)
        app.router.add_post("/download_text", self._handle_download_text)
        self._runner = web.AppRunner(app, shutdown_timeout=2.0)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host="127.0.0.1", port=0)
        await site.start()
        sockets = site._server.sockets if site._server is not None else ()  # noqa: SLF001
        if not sockets:
            raise RuntimeError("Failed to bind loopback Harbor bridge socket.")
        self.url = f"http://127.0.0.1:{int(sockets[0].getsockname()[1])}"

    async def close(self) -> None:
        """Shut down loopback bridge cleanly."""
        if self._runner is not None:
            runner, self._runner = self._runner, None
            await runner.cleanup()


def _resolve_sourdough_python(repo_root: Path) -> Path:
    override = os.environ.get("SOURDOUGH_PYTHON", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    venv_py = repo_root / ".venv" / "bin" / "python"
    if venv_py.is_file():
        return venv_py
    raise FileNotFoundError(
        f"Sourdough Python 3.14 virtualenv not found at {venv_py}; set SOURDOUGH_PYTHON."
    )


class SourdoughHarborAgent(Codex):
    """Harbor `BaseAgent` running a real Sourdough Sovereign Company OS per trial."""

    options_model: ClassVar[type[SourdoughHarborOptions]] = SourdoughHarborOptions

    @staticmethod
    def name() -> str:
        """Return canonical Harbor agent name."""
        return "sourdough"

    @property
    def _summary_path(self) -> Path:
        return self.logs_dir / "sourdough_summary.json"

    async def _stage_container_auth(
        self, environment: BaseEnvironment
    ) -> tuple[dict[str, str], list[str], str, str, str, str]:
        auth_json_path = self._resolve_auth_json_path()
        access = self.model_connection
        if (
            auth_json_path
            and not self.skip_model_parsing
            and access.provider not in ("openai", "openai-responses")
        ):
            raise ValueError("External model provider conflicts with Codex auth.json authentication")
        remote_home = self._REMOTE_CODEX_HOME.as_posix()
        remote_secrets = self._REMOTE_CODEX_SECRETS_DIR.as_posix()
        remote_auth = (self._REMOTE_CODEX_SECRETS_DIR / "auth.json").as_posix()
        env: dict[str, str] = {"CODEX_HOME": remote_home, **self.mcp_header_env.env}
        uid, gid = await self._ensure_agent_owned_dir(environment, self._REMOTE_CODEX_HOME)
        q_sec = shlex.quote(remote_secrets)
        await self.exec_as_root(
            environment,
            command=f"mkdir -p {q_sec} && chown {uid}:{gid} {q_sec} && chmod 700 {q_sec}",
        )
        await self.exec_as_agent(
            environment,
            command=(
                f'mkdir -p "$CODEX_HOME" {shlex.quote(self.environment_logs_dir.as_posix())} '
                "/tmp/sourdough-deliverable /tmp/sourdough-review"
            ),
            env=env,
        )
        q_auth = shlex.quote(remote_auth)
        if auth_json_path:
            env["OPENAI_API_KEY"] = env["CODEX_API_KEY"] = ""
            await environment.upload_file(auth_json_path, remote_auth)
            await self.exec_as_root(
                environment, command=f"chown {uid}:{gid} {q_auth} && chmod 600 {q_auth}"
            )
            setup_cmd = f'ln -sf {q_auth} "$CODEX_HOME/auth.json"'
        else:
            env.update(access.env)
            if access.api_key_destination_name != "OPENAI_API_KEY":
                env["OPENAI_API_KEY"] = ""
            if access.api_key_destination_name != "CODEX_API_KEY":
                env["CODEX_API_KEY"] = ""
            setup_cmd = (
                f"umask 077 && cat >{q_auth} <<EOF\n"
                '{\n  "OPENAI_API_KEY": "${OPENAI_API_KEY}"\n}\nEOF\n'
                f'chmod 600 {q_auth} && ln -sf {q_auth} "$CODEX_HOME/auth.json"'
            )
        if base_url := self._resolved_base_url():
            env["OPENAI_BASE_URL"] = base_url
        if skills_cmd := self._build_register_skills_command():
            setup_cmd = f"{setup_cmd}\n{skills_cmd}"
        await self.exec_as_agent(environment, command=setup_cmd, env=env)
        clear_vars = [
            *(["CODEX_API_KEY"] if access.api_key_destination_name != "CODEX_API_KEY" else []),
            *(["OPENAI_API_KEY"] if auth_json_path else []),
        ]
        return env, clear_vars, remote_home, remote_secrets, uid, gid

    @with_prompt_template
    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        """Execute one Harbor benchmark trial via Sourdough Company OS."""
        if not self.model_name:
            raise ValueError("Model name is required")
        model = self._resolved_model_name()
        repo_root = Path(__file__).resolve().parents[2]
        sourdough_py = _resolve_sourdough_python(repo_root)
        remote_home = self._REMOTE_CODEX_HOME.as_posix()
        remote_secrets = self._REMOTE_CODEX_SECRETS_DIR.as_posix()
        bridge: _LoopbackContainerBridge | None = None
        runner_proc: asyncio.subprocess.Process | None = None
        cfg_file_path: Path | None = None
        try:
            base_env, clear_vars, remote_home, remote_secrets, uid, gid = (
                await self._stage_container_auth(environment)
            )
            effective_cfg: dict[str, Any] = self._build_effective_config(self._resolved_base_url())
            bridge = _LoopbackContainerBridge(
                environment=environment, base_env=base_env, agent_uid=uid, agent_gid=gid
            )
            await bridge.start()
            opts = self.options
            runner_cfg: dict[str, Any] = {
                "instruction": instruction,
                "model": model,
                "bridge_url": bridge.url,
                "worker_bind_host": (
                    os.environ.get("SOURDOUGH_HARBOR_BIND_HOST", "0.0.0.0").strip() or "0.0.0.0"
                ),
                "worker_advertise_host": (
                    os.environ.get("SOURDOUGH_HARBOR_WORKER_HOST", "host.docker.internal").strip()
                    or "host.docker.internal"
                ),
                "remote_codex_home": remote_home,
                "logs_dir": (self.logs_dir / "sourdough").as_posix(),
                "summary_path": self._summary_path.as_posix(),
                "base_codex_config": effective_cfg,
                "clear_auth_env_vars": clear_vars,
                "reasoning_effort": getattr(opts, "reasoning_effort", None),
                "reasoning_summary": getattr(opts, "reasoning_summary", None),
                "dangerously_bypass_hook_trust": bool(
                    getattr(opts, "dangerously_bypass_hook_trust", False)
                ),
                "max_review_rounds": int(getattr(opts, "max_review_rounds", 2)),
                "session_timeout_seconds": int(getattr(opts, "session_timeout_seconds", 480)),
                "max_wall_seconds": int(
                    os.environ.get("SOURDOUGH_HARBOR_MAX_WALL_SECONDS", str(DEFAULT_WALL_SECONDS))
                ),
            }
            fd, tmp_cfg = tempfile.mkstemp(prefix="sd-harbor-cfg-", suffix=".json")
            cfg_file_path = Path(tmp_cfg)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(runner_cfg, fh)
            cfg_file_path.chmod(0o600)
            child_env = {**os.environ, "SOURDOUGH_HARBOR_BRIDGE_TOKEN": bridge.token}
            runner_log = self.logs_dir / "sourdough_runner.log"
            runner_log.parent.mkdir(parents=True, exist_ok=True)
            with runner_log.open("w", encoding="utf-8") as log_fh:
                runner_proc = await asyncio.create_subprocess_exec(
                    str(sourdough_py),
                    str(repo_root / "scripts" / "harbor_company_runner.py"),
                    "--config-json",
                    str(cfg_file_path),
                    cwd=str(repo_root),
                    env=child_env,
                    stdout=log_fh,
                    stderr=asyncio.subprocess.STDOUT,
                )
                rc = await runner_proc.wait()
            if rc != 0:
                tail = runner_log.read_text(encoding="utf-8", errors="replace")[-1200:]
                raise RuntimeError(f"Sourdough company runner exited with code {rc}: {tail}")
            self._apply_summary_to_context(context)
        finally:
            if runner_proc is not None and runner_proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    runner_proc.terminate()
                with contextlib.suppress(TimeoutError, ProcessLookupError):
                    await asyncio.wait_for(runner_proc.wait(), timeout=5.0)
                if runner_proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        runner_proc.kill()
                    with contextlib.suppress(TimeoutError, ProcessLookupError):
                        await asyncio.wait_for(runner_proc.wait(), timeout=3.0)
            if cfg_file_path is not None:
                with contextlib.suppress(OSError):
                    cfg_file_path.unlink(missing_ok=True)
            if bridge is not None:
                with contextlib.suppress(OSError, RuntimeError, TimeoutError):
                    await asyncio.wait_for(bridge.close(), timeout=5.0)
            with contextlib.suppress(OSError, RuntimeError, TimeoutError):
                async with asyncio.timeout(CLEANUP_TIMEOUT_SEC):
                    await environment.exec(
                        command=(
                            f"rm -rf {shlex.quote(remote_secrets)} {shlex.quote(remote_home)} "
                            "/tmp/sourdough-deliverable /tmp/sourdough-review "
                            "/tmp/sourdough-prompt-*.txt"
                        ),
                        user="root",
                        timeout_sec=30,
                    )

    def _apply_summary_to_context(self, context: AgentContext) -> None:
        if not self._summary_path.is_file():
            return
        try:
            summary = json.loads(self._summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(summary, dict):
            return
        if isinstance(summary.get("input_tokens"), int):
            context.n_input_tokens = summary["input_tokens"]
        if isinstance(summary.get("cached_input_tokens"), int):
            context.n_cache_tokens = summary["cached_input_tokens"]
        if isinstance(summary.get("output_tokens"), int):
            context.n_output_tokens = summary["output_tokens"]
        raw_cost = summary.get("cost_usd")
        context.cost_usd = (
            float(raw_cost)
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool)
            else None
        )
        context.metadata = {
            "sourdough_root_task_status": summary.get("root_task_status"),
            "sourdough_session_count": summary.get("session_count"),
            "sourdough_builder_sessions": summary.get("builder_sessions"),
            "sourdough_review_sessions": summary.get("review_sessions"),
            "sourdough_findings_count": len(summary.get("findings") or []),
            "sourdough_rollback_sha": summary.get("rollback_sha"),
        }

    def populate_context_post_run(self, context: AgentContext) -> None:
        """Populate Harbor AgentContext from Sourdough's durable multi-session summary."""
        self._apply_summary_to_context(context)
