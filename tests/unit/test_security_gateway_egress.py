"""Unit tests for L2 Zero-Trust Gateway egress pinning, projection, HTTP binding, and guard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sourdough.foundation.clock import FixedClock
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import (
    AuthorizationError,
    RateLimitError,
    ServiceUnavailableError,
)
from sourdough.security.gateway_egress import (
    ConnectorRecord,
    OutboundTrafficGuard,
    bind_http_connector_operation,
    is_globally_routable_ip,
    project_workspace_blind_output,
    validate_and_resolve_outbound_url,
)


def test_ssrf_pinning_projection_and_deterministic_traffic_guard() -> None:
    """Verify SSRF IP blocks, workspace-blind projection, and FixedClock traffic guard."""
    assert is_globally_routable_ip("93.184.216.34") is True
    for blocked_ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1", "::1"):
        assert is_globally_routable_ip(blocked_ip) is False

    cfg = RuntimeConfig(env="development")
    pinned = validate_and_resolve_outbound_url(
        "https://api.example.com/v1/items",
        config=cfg,
        resolver=lambda _h, _p: ["93.184.216.34"],
    )
    assert pinned.pinned_ip == "93.184.216.34"

    with pytest.raises(AuthorizationError):
        validate_and_resolve_outbound_url(
            "https://internal.example.com/v1",
            config=cfg,
            resolver=lambda _h, _p: ["10.0.0.5"],
        )

    projected = project_workspace_blind_output(
        {"citations": [{"title": "Doc\x00", "url": "https://example.com", "snippet": "Hello"}]},
        output_schema=None,
    )
    assert isinstance(projected["citations"], list)
    assert len(projected["citations"]) == 1

    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    guard = OutboundTrafficGuard(failure_threshold=2, cooldown_seconds=30.0, clock=clock)
    guard.check_circuit("con_1")
    guard.record_transport_failure("con_1")
    guard.check_circuit("con_1")
    guard.record_transport_failure("con_1")
    with pytest.raises(ServiceUnavailableError):
        guard.check_circuit("con_1")
    clock.advance(timedelta(seconds=31))
    guard.check_circuit("con_1")

    guard.check_agent_rate_limit(agent_id="agt_1", connector_key="con_1", max_per_minute=1)
    with pytest.raises(RateLimitError):
        guard.check_agent_rate_limit(agent_id="agt_1", connector_key="con_1", max_per_minute=1)


def test_http_operation_binding_enforces_prefix_and_method() -> None:
    """Verify HTTP method/path binding accepts valid prefixes and rejects escapes."""
    http_connector = ConnectorRecord(
        connector_id="con_http_1",
        slug="crm-http",
        kind="http",
        config={
            "endpoint": "https://api.crm.example",
            "operations": {
                "create_lead": {
                    "method": "POST",
                    "path_prefix": "/v1/leads",
                    "risk": "external_write",
                    "allow_body": True,
                }
            },
        },
        status="active",
        version=1,
        created_at="2026-12-01T12:00:00Z",
        updated_at="2026-12-01T12:00:00Z",
    )
    bound = bind_http_connector_operation(
        connector=http_connector,
        action_name="create_lead",
        arguments={"method": "POST", "path": "/v1/leads", "body": {"name": "Acme"}},
    )
    assert bound.method == "POST"
    assert bound.canonical_url == "https://api.crm.example/v1/leads"
    assert bound.risk == "external_write"

    with pytest.raises(AuthorizationError):
        bind_http_connector_operation(
            connector=http_connector,
            action_name="create_lead",
            arguments={"method": "POST", "path": "/v2/admin"},
        )
