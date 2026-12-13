"""L6 `sourdough-server` daemon entrypoint with graceful SIGTERM drain and SPA serving."""

from __future__ import annotations

import argparse
import contextlib
import os
import pathlib
from typing import TYPE_CHECKING

import uvicorn

from sourdough.api.app import create_app
from sourdough.composition import SourdoughNode
from sourdough.foundation.config import EnvKind, RuntimeConfig, SandboxRuntimeKind

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Sequence
    from types import FrameType

    from fastapi import FastAPI


def build_server_app(
    config: RuntimeConfig,
    *,
    static_client_dir: pathlib.Path | None = None,
) -> tuple[FastAPI, SourdoughNode]:
    """Build wired `SourdoughNode` and FastAPI app with lifecycle supervisor management."""
    node = SourdoughNode(config)

    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        node.start_background_loop()
        try:
            yield
        finally:
            await node.graceful_shutdown()

    app = create_app(node, static_client_dir=static_client_dir)
    node.set_asgi_app(app)
    app.router.lifespan_context = _lifespan
    return app, node


def _resolve_default_client_dist() -> pathlib.Path | None:
    repo_dist = pathlib.Path(__file__).resolve().parents[2] / "apps" / "client" / "dist"
    return repo_dist if repo_dist.is_dir() else None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sourdough-server",
        description="Run the Sourdough Sovereign Node HTTP/SSE daemon.",
    )
    parser.add_argument(
        "--host", default=None, help="Bind host (defaults to SOURDOUGH_HOST or 127.0.0.1)."
    )
    parser.add_argument(
        "--port", type=int, default=None, help="Bind port (defaults to SOURDOUGH_PORT or 4310)."
    )
    parser.add_argument(
        "--data-dir",
        type=pathlib.Path,
        default=None,
        help="Sovereign data root directory (defaults to SOURDOUGH_DATA_DIR or ~/.sourdough).",
    )
    parser.add_argument(
        "--single-company",
        action="store_true",
        help="Restrict this Sovereign Node to strictly one mounted company.",
    )
    parser.add_argument(
        "--execution-suspended",
        action="store_true",
        help="Boot in maintenance/export-only mode without mutating company.paused.",
    )
    parser.add_argument(
        "--allow-local-dev-stepup",
        action="store_true",
        help="Allow loopback-only local_dev_key step-up outside ENV=production.",
    )
    parser.add_argument(
        "--allow-local-cli-llm",
        action="store_true",
        help=(
            "Allow loopback-only non-production tool-less CLI LLM adapters for providers "
            "explicitly bound to method='cli' in <data_dir>/llm.json."
        ),
    )
    parser.add_argument(
        "--tls-certfile",
        type=pathlib.Path,
        default=None,
        help="Path to PEM TLS certificate for direct HTTPS binds.",
    )
    parser.add_argument(
        "--tls-keyfile",
        type=pathlib.Path,
        default=None,
        help="Path to PEM TLS private key for direct HTTPS binds.",
    )
    parser.add_argument(
        "--trusted-tls-proxy",
        action="append",
        default=[],
        help="Explicit reverse-proxy IP or CIDR trusted to terminate TLS.",
    )
    parser.add_argument(
        "--env",
        choices=("development", "test", "production"),
        default=None,
        help="Deployment environment (defaults to ENV or SOURDOUGH_ENV or 'development').",
    )
    parser.add_argument(
        "--sandbox-runtime-kind",
        choices=("local_oci", "microvm", "gvisor", "in_memory_test"),
        default=None,
        help="Sandbox isolation backend kind (ENV=production requires microvm or gvisor).",
    )
    parser.add_argument(
        "--default-sandbox-image",
        default=None,
        help="Default sandbox OCI image reference (digest-pinned required in ENV=production).",
    )
    parser.add_argument(
        "--webauthn-rp-id",
        default=None,
        help="Authoritative WebAuthn RP ID for step-up verification.",
    )
    parser.add_argument(
        "--webauthn-allowed-origin",
        action="append",
        default=[],
        help="Explicit allowed WebAuthn origin (repeatable).",
    )
    parser.add_argument(
        "--host-operator-pubkey",
        action="append",
        default=[],
        help="Seeded host operator Ed25519 public key (repeatable).",
    )
    parser.add_argument(
        "--host-bootstrap-relay-url",
        default=None,
        help="Outbound Blind Relay WSS URL for empty-host provisioning.",
    )
    parser.add_argument(
        "--default-relay-url",
        default=None,
        help="Default outbound Blind Relay WSS URL assigned to created/imported companies.",
    )
    parser.add_argument(
        "--static-dir",
        type=pathlib.Path,
        default=None,
        help="Optional built apps/client/dist directory to serve static Web UI.",
    )
    return parser


def _parse_env_kind(raw: str | None) -> EnvKind:
    val = (raw or os.environ.get("ENV") or os.environ.get("SOURDOUGH_ENV") or "development").strip()
    if val == "production":
        return "production"
    if val == "test":
        return "test"
    if val == "development":
        return "development"
    raise ValueError(f"Unsupported ENV value: {val!r}")


def _parse_sandbox_kind(raw: str | None) -> SandboxRuntimeKind:
    val = (raw or "local_oci").strip()
    if val == "local_oci":
        return "local_oci"
    if val == "microvm":
        return "microvm"
    if val == "gvisor":
        return "gvisor"
    if val == "in_memory_test":
        return "in_memory_test"
    raise ValueError(f"Unsupported sandbox runtime kind: {val!r}")


class _SourdoughUvicornServer(uvicorn.Server):
    """Uvicorn server that halts supervisor admission immediately on SIGTERM/SIGINT."""

    def __init__(
        self,
        config: uvicorn.Config,
        *,
        on_exit_signal: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(config)
        self._on_exit_signal = on_exit_signal

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if self._on_exit_signal is not None:
            self._on_exit_signal()
        super().handle_exit(sig, frame)


def build_uvicorn_config(app: FastAPI, cfg: RuntimeConfig) -> uvicorn.Config:
    """Build Uvicorn configuration with explicit proxy policy and bounded HTTP/SSE shutdown."""
    http_drain_s = max(1, min(cfg.graceful_drain_seconds, 5))
    return uvicorn.Config(
        app,
        host=cfg.host,
        port=cfg.port,
        ssl_certfile=str(cfg.tls_certfile) if cfg.tls_certfile is not None else None,
        ssl_keyfile=str(cfg.tls_keyfile) if cfg.tls_keyfile is not None else None,
        proxy_headers=False,
        limit_concurrency=cfg.max_server_concurrent_connections,
        timeout_graceful_shutdown=http_drain_s,
        log_level="info",
    )


def run_uvicorn_server(
    app: FastAPI,
    cfg: RuntimeConfig,
    *,
    on_exit_signal: Callable[[], None] | None = None,
) -> None:
    """Run Uvicorn with bounded HTTP shutdown and immediate signal-to-node notification."""
    uv_cfg = build_uvicorn_config(app, cfg)
    _SourdoughUvicornServer(uv_cfg, on_exit_signal=on_exit_signal).run()


def _parse_port(raw: int | None) -> int:
    if raw is not None:
        return raw
    env_raw = (os.environ.get("SOURDOUGH_PORT") or "").strip()
    return int(env_raw) if env_raw else 4310


def _resolve_optional_env_str(cli_val: str | None, env_var: str) -> str | None:
    if cli_val is not None:
        return cli_val.strip() or None
    return (os.environ.get(env_var) or "").strip() or None


def build_runtime_config_from_argv(
    argv: Sequence[str] | None = None,
) -> tuple[RuntimeConfig, pathlib.Path | None]:
    """Parse CLI args + deployment environment variables into a validated `RuntimeConfig`."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    env_kind = _parse_env_kind(args.env)
    sandbox_kind = _parse_sandbox_kind(args.sandbox_runtime_kind)
    default_image = args.default_sandbox_image or "sourdough-sandbox:local"
    host = (args.host or os.environ.get("SOURDOUGH_HOST") or "127.0.0.1").strip()
    port = _parse_port(args.port)
    env_data_dir = (os.environ.get("SOURDOUGH_DATA_DIR") or "").strip()
    data_dir = (
        args.data_dir
        if args.data_dir is not None
        else (pathlib.Path(env_data_dir) if env_data_dir else pathlib.Path.home() / ".sourdough")
    )
    cfg = RuntimeConfig(
        env=env_kind,
        data_dir=data_dir,
        host=host,
        port=port,
        single_company=bool(args.single_company),
        execution_suspended=bool(args.execution_suspended),
        host_operator_public_keys=tuple(
            str(k).strip() for k in args.host_operator_pubkey if str(k).strip()
        ),
        host_bootstrap_relay_url=_resolve_optional_env_str(
            args.host_bootstrap_relay_url, "SOURDOUGH_HOST_BOOTSTRAP_RELAY_URL"
        ),
        default_relay_url=_resolve_optional_env_str(
            args.default_relay_url, "SOURDOUGH_DEFAULT_RELAY_URL"
        ),
        allow_local_dev_stepup=bool(args.allow_local_dev_stepup),
        allow_local_cli_llm=bool(args.allow_local_cli_llm),
        sandbox_runtime_kind=sandbox_kind,
        default_sandbox_image=default_image,
        webauthn_rp_id=args.webauthn_rp_id,
        webauthn_allowed_origins=tuple(
            str(o).strip() for o in args.webauthn_allowed_origin if str(o).strip()
        ),
        tls_certfile=args.tls_certfile,
        tls_keyfile=args.tls_keyfile,
        trusted_tls_proxy_ips=tuple(
            str(ip).strip() for ip in args.trusted_tls_proxy if str(ip).strip()
        ),
    )
    static_dir = args.static_dir or _resolve_default_client_dist()
    return cfg, static_dir


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments, validate `RuntimeConfig`, and start Uvicorn."""
    cfg, static_dir = build_runtime_config_from_argv(argv)
    app, node = build_server_app(cfg, static_client_dir=static_dir)
    run_uvicorn_server(app, cfg, on_exit_signal=node.request_shutdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
