# D-03: Dual-Listener Proxy (`:8000`/`:8080`) & Zero-MCP Plane 2 `sd` SDK

- **Status:** Active
- **Owning Page:** [Tools & Gateway](../../platform/tools-and-gateway.md)

## Context & Forces
Untrusted Plane 2 sandboxes need narrow access to company actions, LLM inference, and Git—while human Board operators and external webhooks need administrative and ingress endpoints. Meanwhile, mounting dozens of MCP servers inside Plane 2 inflates every LLM turn with permanent JSON schema tokens and expands the sandbox attack surface.

## Chosen Boundary
1. **Dual-Listener Control Plane Proxy:** One `sourdough-server` process binds two isolated listeners: `:8000` (`sandbox_proxy`, internal sandbox network only, `Bearer ShiftToken`) and `:8080` (`admin_ingress`, operator/external network only, RFC 9457 + SSE).
2. **Zero-MCP Plane 2 Execution:** Plane 2 mounts zero `--mcp-config` servers. Employees invoke all Core and external connector actions via stdlib-only `sd` CLI (`sd actions`, `sd describe`, `sd call`, `sd verify`) or `sourdough_client` (Native Python Code Mode) against `:8000 /v1/actions*`, guided by compact Layer 1 playbooks.
3. **Single `ActionGateway` Pipeline:** Both `:8000` employee calls and `:8080 /v1/admin/actions/call` reuse the exact same admission and handler pipeline.

## Rejected Alternatives
- **Single Shared HTTP Port for Sandbox and Admin:** Places operator routes, secret writes, and webhooks on the same TCP listener reachable from untrusted sandboxes.
- **In-Sandbox MCP Servers:** Burns thousands of prompt tokens per turn on static tool schemas, weakens credential isolation, and ties Sourdough to client-specific MCP JSON Schema quirks.

## Accepted Trade-Offs
- Agents discover detailed action input schemas on demand via `sd describe <action>` or `connector.list(detail=true)` (requiring clean progressive discovery and teaching refusals).

## Reconsideration Trigger
Need to expose Sourdough itself as an external MCP server for third-party non-Sourdough clients (handled strictly on an external ingress surface, never weakening Plane 2 isolation).
