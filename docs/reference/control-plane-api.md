# Control Plane API Reference

This page is the single authoritative wire reference for Sourdough's Dual-Listener Control Plane Proxy (`src/sourdough/runtime/proxy/server.py`).

- **`:8080` Admin Ingress & non-action proxy errors** serialize as RFC 9457 `application/problem+json` carrying `type`, `title`, `status`, `detail`, `code`, `retryable`, `instance`, and `trace_id`.
- **`:8000 /v1/actions*` action endpoints** (`runtime/proxy/actions.py`) serialize `SourdoughError` failures as `application/json` envelopes: `{"ok": false, "error": {"code", "message", "hint", "retryable"}, "meta": {"trace_id"}}` so `sd` CLI and `sourdough_client` receive uniform structured action responses.

---

## 1. `:8000` Sandbox Proxy (`sandbox_proxy`)

Bound strictly to the internal sandbox network. Authenticated exclusively via `Authorization: Bearer <ShiftToken>` (zero admin, secret, or webhook routes).

| Method(s) | Route | Purpose |
|---|---|---|
| `GET` | `/v1/actions` | List authorized action descriptors for the active shift |
| `GET` | `/v1/actions/{action}` | Describe input schema and metadata for one authorized action |
| `POST` | `/v1/actions/call` | Invoke a Core or connector action through `ActionGateway` (supports optional `approval_id`; attaches `meta.budget_notice` at `>= 80%` utilization) |
| `GET`, `POST`, `PUT`, `DELETE` | `/v1/llm/{provider}/{path:path}` | Authenticated, budget-checked, metered LLM upstream proxy |
| `GET`, `POST` | `/v1/git/repo.git/{path:path}` | Git Smart HTTP proxy behind native `pre-receive` path/redaction gate |

---

## 2. `:8080` Admin Ingress (`admin_ingress`)

Implemented on **FastAPI** with typed Pydantic v2 request/response schemas (`src/sourdough/runtime/proxy/admin*.py`) while `:8000` `sandbox_proxy` stays on thin **Starlette** with zero schema exposure to Plane 2. Bound strictly to the operator/external network, enforces pre-parse request body byte caps, converts FastAPI/Pydantic validation errors into canonical RFC 9457 `application/problem+json` without echoing caller values, validates `X-Sourdough-Actor` against `company.admin_ids` (plus optional bearer auth when configured), and serves the optional Board Client SPA when built.

- **OpenAPI 3.1 Schema:** Served live at `GET /v1/admin/openapi.json` (protected by the same `/v1/admin/*` bearer-auth and actor-guard middleware; `/docs` and `/redoc` are disabled so nothing collides with the mounted Board Client SPA).
- **Deterministic Export & Typed Client Drift Checks:** Committed at `apps/client/src/api/openapi.json` and generated offline via `python3 scripts/export_openapi.py` (`--check` fails non-zero if committed JSON drifts from the live FastAPI schema). The Board Client generates `apps/client/src/api/schema.d.ts` via `npm --prefix apps/client run generate:api` (`openapi-typescript`), drives calls through `openapi-fetch` + `@tanstack/react-query`, and asserts zero schema drift in Vitest.

### Health, Overview, Config & Lifecycle
| Method | Route | Purpose |
|---|---|---|
| `GET` | `/healthz` | Control Plane liveness probe |
| `GET` | `/v1/admin/openapi.json` | Protected OpenAPI 3.1 specification for all `:8080` Admin Ingress routes |
| `GET` | `/v1/admin/status` | Instance status, pause state, agent/work/connector counts |
| `GET` | `/v1/admin/overview` | Board oversight projection (alerts, escalations, active work) |
| `GET` | `/v1/admin/digest` | Executive summary digest |
| `GET` | `/v1/admin/readiness` | Evaluate 8-pillar `L1`–`L5` Company Readiness report (`?include_custom`, `?persist_report`) |
| `POST` | `/v1/admin/readiness/assign-fix` | Create an idempotent remediation `WorkItem` for a failing readiness `check_id` |
| `GET` | `/v1/admin/signals` | List `operational_signals` filtered by `status`, `category`, `severity`, and `limit` |
| `POST` | `/v1/admin/signals/{signal_id}/ack` | Acknowledge an open operational signal (audited) |
| `POST` | `/v1/admin/signals/{signal_id}/resolve` | Resolve an operational signal with optional note (audited) |
| `POST` | `/v1/admin/board/ack` | Persist Board acknowledgement state (`board_state`) |
| `GET` | `/v1/admin/config` | Read redacted `RuntimeConfig`, `base_hash`, and JSON schema |
| `PATCH` | `/v1/admin/config` | CAS (`base_hash`) RFC 7396 Merge Patch + `replace_paths` (elevating `company.external_effect_policy.{external_commit, financial_commit}` to `"allow"` enforces Readiness `L5` gate unless Board supplies `override_readiness_gate=true` + `override_reason`) |
| `POST` | `/v1/admin/bootstrap` | Idempotent Day-0 founding company initialization (`sourdough init`) |
| `POST` | `/v1/admin/export` | Secret-free portable company template export (`sourdough export`) |
| `POST` | `/v1/admin/pause` | Engage `Operational Pause` (`company:all`, `agent:<id>`, `connector:<name>`) |
| `DELETE` | `/v1/admin/pause/{scope:path}` | Resume a paused scope |
| `POST` | `/v1/admin/actions/call` | Execute any Core or connector action as a Board actor |
| `GET` | `/v1/admin/events/stream` | Live Server-Sent Events (SSE) stream with 15s heartbeats |

### Connectors, Secrets & OAuth 2.1
| Method | Route | Purpose |
|---|---|---|
| `GET` | `/v1/admin/connectors/catalog` | List installed Tier-A drivers and Tier-B declarative presets |
| `GET` | `/v1/admin/connectors` | List registered company connectors |
| `POST` | `/v1/admin/connectors` | Register a new connector instance (`ledger_authority="authoritative"` enforces Readiness `L5` gate unless Board supplies `override_readiness_gate=true` + `override_reason`) |
| `PATCH` | `/v1/admin/connectors/{name}` | Update connector configuration, policy, status, `target_binding`, or `ledger_authority` (promoting to `"authoritative"` enforces Readiness `L5` gate unless Board overrides) |
| `DELETE` | `/v1/admin/connectors/{name}` | Remove a connector instance |
| `POST` | `/v1/admin/connectors/{name}/sync` | Preview or approve (`expected_pins`) connector tool schemas |
| `POST` | `/v1/admin/connectors/{name}/test` | Execute connector health check |
| `POST` | `/v1/admin/connectors/{name}/reconcile` | Reconcile `outcome_unknown` outbox entries for connector |
| `POST` | `/v1/admin/connectors/{name}/oauth/start` | Start OAuth 2.1 PKCE authorization flow |
| `GET`, `POST` | `/v1/admin/connectors/oauth/callback` | Fixed state-mapped OAuth callback completion |
| `GET`, `POST` | `/v1/admin/connectors/{name}/oauth/callback` | Connector-scoped OAuth callback completion |
| `PUT` | `/v1/admin/secrets/{key}` | Write-only secret storage in `SecretStore` (rejects blank values) |
| `DELETE` | `/v1/admin/secrets/{key}` | Delete a secret from `SecretStore` |

### Repository, Shifts, Steer, Work & Recovery
| Method | Route | Purpose |
|---|---|---|
| `GET` | `/v1/admin/repos/files` | List files in `/repo` |
| `GET` | `/v1/admin/repos/file` | Read a file from `/repo` |
| `PUT` | `/v1/admin/repos/file` | Board direct file write to `/repo` |
| `GET` | `/v1/admin/repos/log` | Git commit history |
| `GET` | `/v1/admin/repos/diff` | Git diff inspection |
| `GET` | `/v1/admin/repos/branches` | List repository branches |
| `POST` | `/v1/admin/repos/agents/{agent_id}/rollback` | Roll back an employee's desk commit |
| `GET` | `/v1/admin/shifts` | List recent shifts |
| `GET` | `/v1/admin/shifts/{shift_id}/transcript` | Inspect scrubbed shift NDJSON transcript |
| `POST` | `/v1/admin/agents/{agent_id}/steer` | 3-mode steer (`follow_up`, `interrupt`, `emergency_pause`) |
| `POST` | `/v1/admin/work/{work_id}/approve` | Board approval / merge sign-off on a work item |
| `POST` | `/v1/admin/work/{work_id}/validate` | Evaluate `validation_spec_json` on Plane 1 and stamp an unforgeable `system` verification receipt |
| `GET` | `/v1/admin/approvals` | List dual-control `approval_requests` filtered by status, requester, or work item |
| `POST` | `/v1/admin/approvals/{approval_id}/decide` | Approve or reject a pending request (executes local Core actions atomically under CAS; wakes requester for external actions) |
| `GET` | `/v1/admin/briefings` | List executive briefings |
| `GET` | `/v1/admin/inbox` | Inspect queued/dead-letter inbox items |
| `POST` | `/v1/admin/inbox/{item_id}/retry` | Retry a failed/dead-letter inbox item |
| `POST` | `/v1/admin/inbox/{item_id}/cancel` | Cancel an inbox item |
| `POST` | `/v1/admin/outbox/{outbox_id}/resolve` | Manually resolve an `outcome_unknown` outbox entry |

### Company App Views, Read-Through Views & Inbound Webhooks
| Method | Route | Purpose |
|---|---|---|
| `GET` | `/v1/admin/views` | List Plane 1 Company App Views parsed from `/repo/company/widgets/*.json` on `cfg.repo.default_branch` |
| `GET` | `/v1/admin/views/{view_id}/render` | Render one Company App View on Plane 1 (`?refresh=true` opt-in, IAM-checked per `connector_view` block) |
| `GET` | `/v1/connectors/{name}/views/{view_id}` | Fetch cached read-through connector view (`?refresh=true` opt-in) |
| `POST` | `/v1/webhooks/{name}` | Signed raw-body webhook ingress (`202 Accepted` on publish) |
