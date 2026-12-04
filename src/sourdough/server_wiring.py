"""Tier 2 Composition Root wiring helpers for sourdough.server (LLM, Git, ports, security)."""

from __future__ import annotations

import contextlib
import os
import pathlib

from sourdough.agent.runner import GitPullResult, GitPushResult
from sourdough.foundation.config import ConfigManager, RuntimeConfig
from sourdough.foundation.contracts.events import EventTransport
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.sandbox import RepoMountSpec, SandboxHandle, SandboxRuntime
from sourdough.foundation.contracts.secrets import SecretStore
from sourdough.foundation.storage import SqlStateStore
from sourdough.foundation.telemetry import TelemetryConfig, configure_telemetry
from sourdough.runtime.events import create_event_transport
from sourdough.runtime.proxy import AdminSecurityConfig, ProviderEndpoint, parse_cors_origins
from sourdough.runtime.repos import (
    GitSyncContext,
    commit_and_push_safety_net,
    create_repo_store,
    sync_repo_in_sandbox,
)
from sourdough.runtime.sandbox import create_sandbox_runtime
from sourdough.runtime.secrets import create_secret_store

_DEFAULT_PROVIDER_META: dict[str, tuple[str, str, str]] = {
    "openai_codex": ("https://api.openai.com/v1", "Authorization", "Bearer "),
    "anthropic_claude": ("https://api.anthropic.com", "x-api-key", ""),
    "google_gemini": ("https://generativelanguage.googleapis.com", "x-goog-api-key", ""),
}

_CODEX_SUBSCRIPTION_BASE_URL = "https://chatgpt.com/backend-api/codex"


def resolve_llm_endpoint(cfg: RuntimeConfig, provider: str) -> ProviderEndpoint | None:
    """Resolve upstream ProviderEndpoint from explicit llm.providers or execution_profiles."""
    configured = cfg.llm.providers.get(provider)
    if configured is not None:
        return ProviderEndpoint(
            provider=provider,
            upstream_base_url=configured.upstream_base_url,
            secret_ref=configured.secret_ref,
            auth_header=configured.auth_header,
            auth_prefix=configured.auth_prefix,
            billing_mode=configured.billing_mode,
        )
    defaults = _DEFAULT_PROVIDER_META.get(provider)
    if defaults is None:
        return None
    for profile in cfg.execution_profiles.values():
        if profile.provider == provider:
            base_url = (
                _CODEX_SUBSCRIPTION_BASE_URL
                if provider == "openai_codex" and profile.auth_mode == "subscription_oauth"
                else defaults[0]
            )
            return ProviderEndpoint(
                provider=provider,
                upstream_base_url=base_url,
                secret_ref=profile.secret_ref,
                auth_header=defaults[1],
                auth_prefix=defaults[2],
                billing_mode=profile.billing_mode,
            )
    return None


def git_pull_adapter(
    rt: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    token: str,
    agent_id: str,
    shift_id: str,
) -> GitPullResult:
    conflicts: list[str] = []
    sha = sync_repo_in_sandbox(
        rt,
        handle,
        mount,
        shift_token=token,
        ctx=GitSyncContext(agent_id=agent_id, shift_id=shift_id, on_conflict=conflicts.append),
    )
    return GitPullResult(commit_sha=sha, conflict_branch=conflicts[0] if conflicts else None)


def git_push_adapter(
    rt: SandboxRuntime,
    handle: SandboxHandle,
    mount: RepoMountSpec,
    token: str,
    agent_id: str,
    shift_id: str,
) -> GitPushResult:
    res = commit_and_push_safety_net(
        rt, handle, mount, shift_token=token, agent_id=agent_id, shift_id=shift_id
    )
    return GitPushResult(
        status=res.status,
        commit_sha=res.commit_sha,
        conflict_branch=res.conflict_branch,
        detail=res.detail,
        changed_files=res.changed_files,
    )


def init_ports(
    data_dir: pathlib.Path,
    *,
    sandbox_override: SandboxRuntime | None,
    require_sandbox_available: bool,
) -> tuple[ConfigManager, SqlStateStore, SecretStore, RepoStore, SandboxRuntime, EventTransport]:
    """Instantiate all 5 Pluggable Ports inside data_dir."""
    config_mgr = ConfigManager(data_dir / "config.json")
    cfg: RuntimeConfig = config_mgr.get().config
    configure_telemetry(
        TelemetryConfig(
            service_name="sourdough-server",
            instance_id=cfg.instance_id,
            otlp_endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or None,
        )
    )
    db_url = os.environ.get("DATABASE_URL")
    state = SqlStateStore(db_url) if db_url else SqlStateStore.from_data_dir(data_dir)
    secrets = create_secret_store(cfg.secrets)
    repo = create_repo_store(cfg.repo, data_dir=data_dir, secret_store=secrets)
    sandbox = sandbox_override or create_sandbox_runtime(
        cfg.sandbox, require_available=require_sandbox_available
    )
    events = create_event_transport(cfg.events, data_dir=data_dir, database_url=db_url)
    return config_mgr, state, secrets, repo, sandbox, events


def resolve_admin_security(cfg: RuntimeConfig, secrets: SecretStore) -> AdminSecurityConfig:
    """Resolve optional admin bearer token, CORS allowlist, and bundled SPA dist dir."""
    token = (os.environ.get("SOURDOUGH_ADMIN_TOKEN") or "").strip() or None
    if token is None:
        with contextlib.suppress(Exception):
            resolved = secrets.resolve_secret(f"{cfg.secrets.backend}:admin_token").reveal().strip()
            token = resolved or None
    dist_raw = (os.environ.get("SOURDOUGH_CLIENT_DIST") or "").strip()
    dist_dir = pathlib.Path(dist_raw) if dist_raw else None
    return AdminSecurityConfig(
        admin_token=token,
        cors_origins=parse_cors_origins(os.environ.get("SOURDOUGH_CORS_ORIGINS")),
        client_dist_dir=dist_dir,
    )
