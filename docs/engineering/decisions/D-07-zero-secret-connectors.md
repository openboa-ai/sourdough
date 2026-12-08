# D-07: Zero-Secret `external/` Connector SPI, SHA-256 Pinning, SSRF & Read-Through Views

- **Status:** Active
- **Owning Page:** [External Connectors](../../extend/connectors.md)

## Context & Forces
External services introduce tool-poisoning rug pulls, webhook forgery, DNS-rebinding SSRF, idempotency misuse, indirect prompt injection, and vertical schema bloat—yet third-party integrations must remain simple to add without compromising Core OS isolation.

## Chosen Boundary
1. **Zero-Secret, Zero-Raw-Network `external/` Package:** Connector drivers live strictly outside `src/sourdough/` (`entry_points("sourdough.connectors")`), depend only on `pydantic` and `foundation/contracts/connector.py`, and receive Plane 1's SSRF `HttpClient` and opaque `AuthContext`.
2. **Two Lean Protocol Drivers + Declarative Presets:** `mcp` (Streamable HTTP with TOCTOU-safe two-step SHA-256 schema pinning) and `http_webhook` (raw-body HMAC verification, `<= 300s` replay window, multi-secret rotation), paired with starter presets (`github`, `mcp`, `http_webhook`).
3. **Plane 1 Guardrails:** Atomic resolve-and-pin SSRF client, `connector_outbox.request_hash` idempotency conflict rejection, `untrusted_external` framing, non-live connector Finance isolation, and bounded Plane 1 LRU+TTL Read-Through view cache (`stale-while-error`, 6 neutral layouts).

## Rejected Alternatives
- **Importing `external/` or Third-Party HTTP/Webhook SDKs Holding Raw Secrets Inside Plugins:** Breaks zero-secret and SSRF guarantees (`tests/unit/test_architecture.py`).
- **Turing-Complete REST Templating DSLs or External Vertical Tables Inside Core DB:** Creates unmaintainable DSLs and couples Core OS to specific industries.

## Accepted Trade-Offs
- Benign upstream MCP tool schema updates fail closed until explicitly re-approved (`expected_pins`).
- Single-driver binding per connector row is being generalized into a composable 3-channel SPI (`Outbound` / `Inbound` / `View`) in [RFC 02](../rfcs/02-composable-connectors-and-delivery-budget.md).

## Reconsideration Trigger
Multi-channel external apps needing simultaneous MCP tools, signed webhooks, and REST views under one connector identity (addressed in [RFC 02](../rfcs/02-composable-connectors-and-delivery-budget.md)).
