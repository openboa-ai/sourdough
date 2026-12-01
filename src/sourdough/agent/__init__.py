"""Zone 1: Agent Zone — Desk, GatewayClient, Provider Adapters, and stateless AgentRunner."""

from .adapters import (
    AdapterRegistry,
    AdapterTurnOutput,
    CodexCliAdapter,
    CompanyProxyAdapter,
    GeminiCliAdapter,
    HostCliStatus,
    ProviderAdapter,
    ScriptedAdapter,
    build_default_adapter_registry,
    estimate_model_cost_minor,
    probe_host_cli_runtimes,
)
from .desk import (
    LocalDeskHandle,
    load_core_default_skills,
    project_desk_files,
    render_agents_markdown,
    validate_safe_name,
)
from .gateway_client import DirectGatewayClient, UdsGatewayBridgeServer
from .runner import AgentRunner, build_shift_user_prompt, runtime_binding_from_mapping

__all__ = [
    "AdapterRegistry",
    "AdapterTurnOutput",
    "AgentRunner",
    "CodexCliAdapter",
    "CompanyProxyAdapter",
    "DirectGatewayClient",
    "GeminiCliAdapter",
    "HostCliStatus",
    "LocalDeskHandle",
    "ProviderAdapter",
    "ScriptedAdapter",
    "UdsGatewayBridgeServer",
    "build_default_adapter_registry",
    "build_shift_user_prompt",
    "estimate_model_cost_minor",
    "load_core_default_skills",
    "probe_host_cli_runtimes",
    "project_desk_files",
    "render_agents_markdown",
    "runtime_binding_from_mapping",
    "validate_safe_name",
]
