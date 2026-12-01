"""Company Control Plane (0o600 UDS daemon, typed client, read-only projections, loopback WebBridge)."""

from .client import ControlPlaneClient
from .projections import (
    build_agent_detail_projection,
    build_agents_graph_projection,
    build_approvals_projection,
    build_audit_projection,
    build_extension_projection,
    build_finance_projection,
    build_messages_projection,
    build_meta_payload,
    build_org_projection,
    build_pauses_projection,
)
from .protocol import (
    CONTROL_PLANE_VERSION,
    HttpRequest,
    HttpResponse,
    IpcRefused,
    PeerCredentials,
    default_socket_dir,
    default_socket_path,
)
from .server import CompanyDaemon
from .web_bridge import ClientWebBridge, WebBridgeInfo, default_static_dir

__all__ = [
    "CONTROL_PLANE_VERSION",
    "ClientWebBridge",
    "CompanyDaemon",
    "ControlPlaneClient",
    "HttpRequest",
    "HttpResponse",
    "IpcRefused",
    "PeerCredentials",
    "WebBridgeInfo",
    "build_agent_detail_projection",
    "build_agents_graph_projection",
    "build_approvals_projection",
    "build_audit_projection",
    "build_extension_projection",
    "build_finance_projection",
    "build_messages_projection",
    "build_meta_payload",
    "build_org_projection",
    "build_pauses_projection",
    "default_socket_dir",
    "default_socket_path",
    "default_static_dir",
]
