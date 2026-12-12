"""Unit tests for L2 Zero-Trust Gateway egress pinning, projection, HTTP binding, and guard."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from sourdough.foundation.clock import FixedClock
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.errors import (
    AuthorizationError,
    RateLimitError,
    ServiceUnavailableError,
    ValidationError,
)
from sourdough.foundation.scrubbing import SecretScrubber
from sourdough.security.gateway_egress import (
    ConnectorRecord,
    OutboundTrafficGuard,
    bind_http_connector_operation,
    derive_financial_amount_micros,
    is_globally_routable_ip,
    project_workspace_blind_output,
    resolve_canonical_http_connector_target,
    validate_and_resolve_outbound_url,
)

if TYPE_CHECKING:
    from sourdough.foundation.types import JsonObject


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

    # Percent-encoded '#' must remain '%23' on the wire so it cannot become a fragment!
    encoded = bind_http_connector_operation(
        connector=http_connector,
        action_name="create_lead",
        arguments={"method": "POST", "path": "/v1/leads/a%23b"},
    )
    assert encoded.canonical_url == "https://api.crm.example/v1/leads/a%23b"


def test_dns_timeout_ipv6_loopback_null_projection_scrub_order_and_half_open_probe() -> None:
    """Verify DNS timeout, IPv6 loopback pin, strict null check, scrub-before-truncate, probe."""
    cfg = RuntimeConfig(env="development", allow_plain_http_loopback_connectors=True)

    # 1. IPv6 loopback preserves '::1' instead of rewriting to IPv4.
    ipv6_pin = validate_and_resolve_outbound_url(
        "http://[::1]:8080/health",
        config=cfg,
        allow_loopback_http=True,
    )
    assert ipv6_pin.pinned_ip == "::1"

    # 2. Stalled DNS lookup fails fast with ServiceUnavailableError on explicit timeout.
    gate = threading.Event()
    try:
        with pytest.raises(ServiceUnavailableError) as timeout_err:
            validate_and_resolve_outbound_url(
                "https://slow.example.com/v1",
                config=cfg,
                resolver=lambda _h, _p: ["93.184.216.34"] if gate.wait(5.0) else [],
                dns_timeout_seconds=0.05,
            )
        assert timeout_err.value.code == "dns_resolution_timeout"
    finally:
        gate.set()

    # 3. Non-nullable schema fields reject null; nullable fields accept null.
    schema: JsonObject = {
        "properties": {
            "count": {"type": "integer"},
            "note": {"type": "string", "nullable": True, "maxLength": 10},
        },
        "required": ["count"],
    }
    with pytest.raises(ValidationError):
        project_workspace_blind_output({"count": None}, output_schema=schema)
    ok_null = project_workspace_blind_output({"count": 3, "note": None}, output_schema=schema)
    assert ok_null == {"count": 3, "note": None}

    # 4. Secrets crossing truncation boundary are scrubbed BEFORE truncating!
    scrubber = SecretScrubber(["supersecret_token_999999"])
    proj_str = project_workspace_blind_output(
        {"count": 1, "note": "xx_supersecret_token_999999"},
        output_schema=schema,
        scrubber=scrubber,
    )
    assert "supersec" not in str(proj_str["note"])
    proj_cit = project_workspace_blind_output(
        {
            "citations": [
                {
                    "title": "T",
                    "url": "https://example.com",
                    "snippet": "prefix_supersecret_token_999999",
                }
            ]
        },
        max_snippet_chars=15,
        scrubber=scrubber,
    )
    assert "supersec" not in str(proj_cit["citations"])

    # 5. Half-open circuit reserves strictly ONE probe after cooldown until settled.
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))
    guard = OutboundTrafficGuard(failure_threshold=1, cooldown_seconds=30.0, clock=clock)
    guard.record_transport_failure("con_probe")
    clock.advance(timedelta(seconds=31))
    guard.check_circuit("con_probe")  # Probe #1 reserved!
    with pytest.raises(ServiceUnavailableError) as busy_err:
        guard.check_circuit("con_probe")  # Concurrent caller #2 blocked!
    assert busy_err.value.code == "connector_circuit_half_open_busy"
    guard.record_success("con_probe")
    guard.check_circuit("con_probe")  # Closed cleanly after success!

    # 6. Numeric constraints (minimum/maximum/enum) & unsupported constraints fail closed.
    num_schema: JsonObject = {
        "properties": {
            "qty": {"type": "integer", "minimum": 1, "maximum": 10, "enum": [1, 2, 5]},
            "big": {"type": "number", "maximum": 9007199254740992},
        }
    }
    assert project_workspace_blind_output(
        {"qty": 2, "big": 9007199254740992},
        output_schema=num_schema,
    ) == {"qty": 2, "big": 9007199254740992}
    with pytest.raises(ValidationError):
        project_workspace_blind_output(
            {"qty": 2, "big": 9007199254740993}, output_schema=num_schema
        )
    with pytest.raises(ValidationError):
        project_workspace_blind_output({"qty": -1}, output_schema=num_schema)
    with pytest.raises(ValidationError):
        project_workspace_blind_output({"qty": 3}, output_schema=num_schema)
    with pytest.raises(ValidationError):
        project_workspace_blind_output(
            {"qty": 2},
            output_schema={"properties": {"qty": {"type": "integer", "multipleOf": 2}}},
        )

    # 7. Trailing slashes preserved and double-decoding avoided on base-path + suffix join.
    url_slash, path_slash, _ = resolve_canonical_http_connector_target(
        {"endpoint": "https://api.example.com/v1"},
        {"path": "/items/"},
    )
    assert url_slash == "https://api.example.com/v1/items/"
    assert path_slash == "/v1/items/"
    url_pct, _, _ = resolve_canonical_http_connector_target(
        {"endpoint": "https://api.example.com/v1"},
        {"path": "/items/a%2520b"},
    )
    assert url_pct == "https://api.example.com/v1/items/a%2520b"

    # 8. High-precision decimal amounts preserve exact ceiling before rounding to micros.
    fin_con = ConnectorRecord(
        connector_id="con_pay",
        slug="pay",
        kind="http",
        config={"endpoint": "https://pay.example", "amount_field": "amount", "amount_unit": "usd"},
        status="active",
        version=1,
        created_at="2026-12-01T12:00:00Z",
        updated_at="2026-12-01T12:00:00Z",
    )
    assert (
        derive_financial_amount_micros(
            connector=fin_con,
            arguments={"body": {"amount": "1.00000000000000000000000000001"}},
        )
        == 1_000_001
    )

    # 9. Root schema constraints, Unicode format/C1 stripping, and '@' / '://' in query params.
    with pytest.raises(ValidationError):
        project_workspace_blind_output(
            {"qty": 1},
            output_schema={"properties": {"qty": {"type": "integer"}}, "oneOf": []},
        )
    stripped = project_workspace_blind_output(
        {"text": "hi\u200b\u202e\u0085there\tok\n"},
        output_schema={"properties": {"text": {"type": "string"}}},
    )
    assert stripped == {"text": "hithere\tok\n"}
    q_url, _, _ = resolve_canonical_http_connector_target(
        {"endpoint": "https://api.example.com/v1"},
        {"path": "/contacts?email=alice@example.com&cb=https://cb.example/hook"},
    )
    assert (
        q_url
        == "https://api.example.com/v1/contacts?email=alice@example.com&cb=https://cb.example/hook"
    )
    # Nullable field with enum excluding null MUST reject None!
    with pytest.raises(ValidationError):
        project_workspace_blind_output(
            {"state": None},
            output_schema={
                "properties": {"state": {"type": ["string", "null"], "enum": ["ready", "done"]}}
            },
        )
    # Required fields outside properties, unsupported type unions, and invalid UTF-8 paths.
    with pytest.raises(ValidationError, match="missing from projected schema properties"):
        project_workspace_blind_output(
            {},
            output_schema={"type": "object", "properties": {}, "required": ["count"]},
        )
    with pytest.raises(ValidationError, match="Unsupported projected field type"):
        project_workspace_blind_output(
            {"x": "hello"},
            output_schema={"properties": {"x": {"type": ["string", "integer"]}}},
        )
    with pytest.raises(ValidationError, match="invalid UTF-8"):
        resolve_canonical_http_connector_target(
            {"endpoint": "https://api.example.com/v1"},
            {"path": "/files/caf%E9.txt"},
        )
    # Boolean enum must reject numeric 1/0 entries (JSON Schema distinguishes bool vs int).
    with pytest.raises(ValidationError, match="allowed enum"):
        project_workspace_blind_output(
            {"ok": True},
            output_schema={"properties": {"ok": {"type": "boolean", "enum": [1]}}},
        )
    # Control chars (\r, \n, \t) MUST be rejected before urlsplit strips them!
    with pytest.raises(AuthorizationError, match="forbidden control characters"):
        resolve_canonical_http_connector_target(
            {"endpoint": "https://api.example.com/v1"},
            {"path": "/files/a\nb"},
        )
    with pytest.raises(AuthorizationError, match="forbidden control characters"):
        resolve_canonical_http_connector_target(
            {"endpoint": "https://api.example.com/v1"},
            {"url": "https://api.example.com/v1/files/a\rb"},
        )
