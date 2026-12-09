# D-07: Zero-Secret `external/` Connector SPI, SHA-256 Pinning, SSRF & Read-Through Views

- **Status:** Active
- **Owning Page:** [External Connectors](../../extend/connectors.md)

## Context & Forces
External services introduce tool-poisoning rug pulls, webhook forgery, DNS-rebinding SSRF, idempotency misuse, indirect prompt injection, and vertical schema bloat—yet third-party integrations must remain simple to add without compromising Core OS isolation.

## Chosen Boundary
1. **Zero-Secret, Zero-Raw-Network `external/` Package:** Connector plugins and channel drivers live strictly outside `src/sourdough/` (`entry_points("sourdough.connectors")`), depend only on `pydantic` and `foundation/contracts/connector.py`, and receive Plane 1's SSRF `HttpClient` and opaque `AuthContext`.
2. **Composable 3-Channel SPI + Two Lean Protocol Drivers:** `foundation/contracts/connector.py` separates `OutboundDriver` (`mcp`, `http_json`), `InboundDriver` (`webhook`, `sse_generic`, `mcp_sse`), and `ViewDriver` (`http_view`, `mcp_resource_view`) while remaining 100% backward-compatible with `v1` `ConnectorAdapter` configs. One `connectors` row composes all three channels under a single IAM scope, secret scope, and outbox namespace—demonstrated by the unified `v2` `github` preset (`outbound: mcp` + `inbound: webhook` + `views: http_view`), alongside generic `mcp` and `http_webhook` presets.
3. **Plane 1 Pooled SSRF Transport, Orthogonal Operating Boundaries & Resilience Guardrails:** `SsrfPooledTransport` wraps `httpcore.AsyncConnectionPool` with `SsrfPinningNetworkBackend` and unconditional `trust_env=False` (preserving DNS pinning, TLS SNI, X.509 verification, and Keep-Alive reuse), paired with four orthogonal operating boundaries (`target_binding`, OS-owned per-action `effect_class` + `company.external_effect_policy`, explicit `ledger_authority` Finance isolation, and Readiness `L5` irreversible-privilege gates), per-connector concurrency caps, RPM rate limiting, 3-state circuit breakers, outbox Pace Caps, `connector_outbox.request_hash` idempotency conflict rejection, `untrusted_external` framing, bounded Plane 1 LRU+TTL Read-Through view cache (`stale-while-error`, 6 neutral layouts), and Plane 1 `AppViewRegistry`.

## Rejected Alternatives
- **Importing `external/` or Third-Party HTTP/Webhook SDKs Holding Raw Secrets Inside Plugins:** Breaks zero-secret and SSRF guarantees (`tests/unit/test_architecture.py`).
- **Single Monolithic Driver Binding Per Connector Row:** Forces multi-channel services (like GitHub needing MCP actions + signed webhooks + REST table views) to split across fragmented connector identities and IAM policies.
- **Turing-Complete REST Templating DSLs or External Vertical Tables Inside Core DB:** Creates unmaintainable DSLs and couples Core OS to specific industries.

## Accepted Trade-Offs
- Benign upstream MCP tool schema updates fail closed until explicitly re-approved (`expected_pins`), while runtime `pin_verify_ttl_seconds` eliminates redundant per-call `tools/list` round-trips and invalidates immediately on `notifications/tools/list_changed` or Board `sync`.
- High-volume connector responses spill cleanly into `artifacts(kind='delivery_spill')` via the unified `:8000` Delivery Budget (`32 KiB`) with top-level `meta.provenance` preserved across success, error, and `artifact.read` paging (see [D-13](D-13-delivery-budget-and-retry.md)).

## Reconsideration Trigger
Introduction of new external channel protocols beyond Streamable HTTP MCP, signed HTTP webhooks, SSE streams, and read-through views that cannot compose cleanly under the 3-channel SPI.
