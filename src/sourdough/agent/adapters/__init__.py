"""Agent-zone provider adapters (local isolated CLIs and Zone-2 proxy HTTP)."""

from .codex_cli import CodexCliAdapter
from .gemini_cli import GeminiCliAdapter
from .host_config import (
    HostCliStatus,
    default_codex_home,
    default_gemini_home,
    ensure_isolated_cli_home,
    find_cli_executable,
    probe_host_cli_runtimes,
)
from .protocol import AdapterTurnOutput, ProviderAdapter, estimate_model_cost_minor
from .proxy_http import CompanyProxyAdapter
from .registry import (
    AdapterRegistry,
    ScriptedAdapter,
    ScriptedHandler,
    build_default_adapter_registry,
)

__all__ = [
    "AdapterRegistry",
    "AdapterTurnOutput",
    "CodexCliAdapter",
    "CompanyProxyAdapter",
    "GeminiCliAdapter",
    "HostCliStatus",
    "ProviderAdapter",
    "ScriptedAdapter",
    "ScriptedHandler",
    "build_default_adapter_registry",
    "default_codex_home",
    "default_gemini_home",
    "ensure_isolated_cli_home",
    "estimate_model_cost_minor",
    "find_cli_executable",
    "probe_host_cli_runtimes",
]
