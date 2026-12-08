"""Company OS ConnectorService, pooled SSRF transport, CompositeAdapter & AppViewRegistry."""

from sourdough.company.connectors.app_views import (
    AppViewRegistry,
    AppViewRegistryDeps,
    clamp_widget_refresh_seconds,
    parse_company_widget_manifest,
)
from sourdough.company.connectors.auth import SecretStoreAuthContext
from sourdough.company.connectors.composite import (
    CompositeConnectorAdapter,
    CompositeConnectorConfig,
    is_v2_channel_config,
)
from sourdough.company.connectors.http_client import (
    DnsResolver,
    OutboxPaceCapConfig,
    PinnedSsrfHttpClient,
    SsrfPolicy,
    is_blocked_ip,
    validate_and_pin_target,
)
from sourdough.company.connectors.service import (
    ConnectorService,
    ConnectorServiceHooks,
    RegisterConnectorInput,
    compute_request_hash,
)
from sourdough.company.connectors.transport import (
    ConnectorCircuitBreaker,
    ConnectorResilienceGuard,
    ResilientHttpClient,
    SlidingWindowRateLimiter,
    SsrfPinningNetworkBackend,
    SsrfPooledTransport,
)
from sourdough.company.connectors.view_cache import BoundedViewCache, validate_view_layout

__all__ = [
    "AppViewRegistry",
    "AppViewRegistryDeps",
    "BoundedViewCache",
    "CompositeConnectorAdapter",
    "CompositeConnectorConfig",
    "ConnectorCircuitBreaker",
    "ConnectorResilienceGuard",
    "ConnectorService",
    "ConnectorServiceHooks",
    "DnsResolver",
    "OutboxPaceCapConfig",
    "PinnedSsrfHttpClient",
    "RegisterConnectorInput",
    "ResilientHttpClient",
    "SecretStoreAuthContext",
    "SlidingWindowRateLimiter",
    "SsrfPinningNetworkBackend",
    "SsrfPolicy",
    "SsrfPooledTransport",
    "clamp_widget_refresh_seconds",
    "compute_request_hash",
    "is_blocked_ip",
    "is_v2_channel_config",
    "parse_company_widget_manifest",
    "validate_and_pin_target",
    "validate_view_layout",
]
