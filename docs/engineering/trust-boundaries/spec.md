# Trust & Boundary Contracts Specification (Wave 2)

Document Class: **Scoped Change Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Interface Design](../interface-design.md) · [Connector Design](../connector-design.md) · [Code Standards](../code-standards.md)

---

## 1. Intent & Scope

This specification locks the architectural boundaries, typing invariants, failure semantics, and acceptance oracles for Wave 2 (Trust & Boundary Contracts):

- `REQ-REF-06` (**Single-Source Core Action Models**): Replace hand-written `company/handlers/schemas.py` and manual `req.args` parsing with strict Pydantic v2 models (`ConfigDict(extra="forbid")`, `StrictBool`, `StrictInt`, typed `Literal` modes) per Core action. Derive `ActionDescriptor.input_schema` directly from `Model.model_json_schema()`, eliminate all 8 schema-vs-handler drifts and unsafe `bool("false")` coercions, and make `work.create` fail closed on disallowed initial statuses.
- `REQ-REF-07` (**Connector Outbox, SSRF Transport & Policy Safety**): Normalize `httpx.TimeoutException` (`TimeoutError`) and `httpx.TransportError` (`ExternalTransportError`) at `PinnedSsrfHttpClient`; transition post-prepare transport/parsing failures in `invoke_via_outbox()` fail-closed to `outcome_unknown` with dedicated `SchemaDriftError` separation and non-terminal `update_outbox_state()` SQL guard; convert `McpConnectorAdapter.reconcile()` to a strict status allowlist; validate connector `call_policy` via strict `ConnectorCallPolicyConfig`; convert Pydantic `ValidationError` to `ValidationFailedError` across `ConnectorService` and `LedgerService`; and execute `ConnectorService.patch_connector()` atomically inside a single `UnitOfWork` with `_cached_actions` invalidation.
- `REQ-REF-08` (**Board Identity, `:8080` Security, CLI Auth, OAuth & Export Hygiene**): Centralize `is_board_actor(actor_id, config)` and `normalize_agent_id()` across all Core OS modules; validate `X-Sourdough-Actor` consistently on `:8080` routes; audit `patch_config` with the real `actor_id`; fail closed on non-`NotFoundError` `admin_token` resolution errors in `server_wiring.py`; send `SOURDOUGH_ADMIN_TOKEN` Bearer auth and parse RFC 9457 errors in `cli.py`; enforce 600s PKCE state TTL and fail-closed token-exchange posture in `finish_oauth_callback()`; and inject `Clock` into `build_portable_export()` using `list_timers(status="active")` and `list_active_bindings(now_ns=clock.now_ns())`.

---

## 2. Authoritative Boundaries & Contracts

### 2.1 Single-Source Core Action Models (`REQ-REF-06`)
- `company/handlers/schemas.py` MUST be deleted. Every one of the 25 Core actions MUST bind a strict `ActionArgsModel` subclass (`ConfigDict(extra="forbid")`) through `typed_action()` in `company/handlers/common.py`.
- `typed_action()` MUST derive `ActionDescriptor.input_schema` directly via `model_cls.model_json_schema()`, validate `req.args` via `model_cls.model_validate()`, and translate `pydantic.ValidationError` into `ValidationFailedError` (`422`) with a self-correcting `sd describe <action>` hint while allowing explicit domain exceptions (such as `DomainRefused` on immutable agent identity fields) to propagate unchanged.
- All boolean action fields MUST use `StrictBool` and all integer action fields MUST use `StrictInt`, so `"false"` is rejected with `422 ValidationFailedError` rather than coerced to `True`.
- The following 8 drifts and silent fallthroughs MUST be resolved identically in schema and runtime:
  1. `agent.update`: canonical `mode: Literal["update", "retire"] = "update"`, rejecting immutable identity keys (`name`, `display_name`, `avatar`, `avatar_type`, `avatar_color`) with `DomainRefused`.
  2. `timer.set`: canonical `mode: Literal["once", "recurring", "cancel"]`, `interval_ns`, requiring `timer_id` on `cancel` and `label` on `once`/`recurring`.
  3. `timer.list`: honors `status: Literal["active", "done", "cancelled"] = "active"`.
  4. `ledger.accounts`: strict `mode: Literal["list", "create"] = "list"` plus `owner_id`, requiring `code`/`name`/`account_type` on `create`.
  5. `ledger.post`: exposes `reversal_of_tx_id`, `metadata`, `outbox_id`, and requires `currency` on every entry leg.
  6. `policy.list`: strict `mode: Literal["list", "get", "bindings"] = "list"` plus `policy_id`, `name`, `subject_id`, `binding_kind`, `include_statements`.
  7. `usage.report`, `outbox.list`, `audit.list`: strict `mode` on `usage.report`; `outbox.list` supports `"dispatching"` and `connector_name`/`connector_id` filtering; `audit.list` supports `trace_id` and `action` filtering.
  8. `work.create`: `status: Literal["open", "triage"] = "open"` in both `WorkCreateArgs` and `WorkBoardService.create_item()` (MUST NOT silently rewrite invalid statuses like `"done"` to `"open"`).

### 2.2 Connector Outbox, SSRF Transport & Policy Validation (`REQ-REF-07`)
- `foundation/errors.py` defines `SchemaDriftError(PreconditionFailedError)` and `ExternalTransportError(OutcomeUnknownError)`.
- `PinnedSsrfHttpClient.request()` MUST normalize `httpx.TimeoutException` to `TimeoutError` and any other `httpx.TransportError` to `ExternalTransportError`.
- `McpConnectorAdapter._verify_pin()` MUST raise `SchemaDriftError` on pin violation or missing pin.
- `McpConnectorAdapter.reconcile()` MUST classify responses via explicit allowlists: confirmed succeeded (`succeeded`, `success`, `completed`, `settled`, `confirmed`), confirmed failed (`failed`, `error`, `rejected`, `cancelled`, `voided`), not found (`not_found`, `unknown`, `missing`); any other or absent status (including `pending`, `queued`, `processing`) MUST return `ReconcileStillPending()`.
- `HttpWebhookAdapter.invoke()` and `McpConnectorAdapter.invoke()` MUST map `(TimeoutError, ExternalTransportError)` and malformed/non-object 2xx JSON responses to `InvokeUnknown` (and map them to `ReconcileStillPending()` during `reconcile()`).
- `invoke_via_outbox()` MUST distinguish:
  - `SchemaDriftError`: mark outbox `failed` (`error_code="schema_drift"`), then invoke `on_schema_drift()`, and re-raise.
  - Other `PreconditionFailedError` / pre-send `ValidationFailedError` / `UnauthorizedError`: mark outbox `failed` with the error's own `code.value` (never `"schema_drift"`), re-raise.
  - Post-prepare transport, timeout, redirect-block, or unexpected adapter exceptions: transition outbox fail-closed to `outcome_unknown`, emit `connector.<name>.outcome_unknown`, and raise `OutcomeUnknownError`.
- `SqlConnectorStore.update_outbox_state()` MUST guard `WHERE outbox_id = ? AND state NOT IN ('succeeded', 'failed')` and return whether a row transitioned so terminal outbox receipts are immutable, concurrent reconcilers return the authoritative persisted terminal state, `reconcile_outbox_record()` rejects live in-flight dispatches (`409 PreconditionFailedError`), and `_finalize_outbox()` fails closed (`OutcomeUnknownError`) if a successful dispatch cannot persist its receipt because another writer already finalized the row.
- `ConnectorCallPolicyConfig(BaseModel)` (`extra="forbid"`, `StrictBool`, bounded `max_response_bytes`) MUST validate `call_policy` at registration and patch time; `ConnectorService` and `LedgerService.post_external_settlement()` MUST translate `pydantic.ValidationError` to `ValidationFailedError`.
- `ConnectorService.patch_connector()` MUST perform config/policy/status updates atomically inside a single `begin_write()` UoW, reject unknown patch keys, and invalidate both `_cached_actions` and `_view_cache` for that connector.

### 2.3 Board Auth, `:8080` Security, CLI Auth, OAuth & Export (`REQ-REF-08`)
- `foundation/contracts/types.py` defines `normalize_agent_id()` and `is_board_principal()`; `company/access/service.py` owns `is_board_actor(actor_id, config)` and exposes `PolicyService.is_board_actor(actor_id)`. Hardcoded `startswith("board:")` authorization checks in `gateway.py`, `publish.py`, `work_*`, `router.py`, `watchdog.py`, `production_recovery.py`, `production_ops.py`, and `causal.py` MUST delegate to the canonical predicate.
- `:8080` ingress MUST enforce `X-Sourdough-Actor` validation uniformly across all `/v1/admin/*` routes via `AdminActorGuardMiddleware` + `validate_admin_actor()` (live-reading `company.admin_ids` through `admin_ids_provider`, failing closed with `403 PolicyDeniedError` if `company.admin_ids` is empty or the actor is unauthorized, and `422 ValidationFailedError` if malformed).
- `CompanyAdminHandler.patch_config()` MUST record an append-only `AuditService` entry with the verified `actor_id` and patched top-level keys.
- `resolve_admin_security()` in `server_wiring.py` MUST map `secrets.backend == "env"` to the `"envref:admin_token"` secret ref, treat only `NotFoundError` as an optional unconfigured token, and fail closed on any backend I/O, permission, or corruption error.
- `cli.py` MUST attach `Authorization: Bearer <SOURDOUGH_ADMIN_TOKEN>` (when set via env or `--admin-token`) to all `:8080` requests and format RFC 9457 `application/problem+json` error responses cleanly to `stderr`.
- `finish_oauth_callback()` MUST verify connector ownership before consuming the one-time state token, enforce a `600`-second TTL against `created_at_ns`, audit `oauth_state_verified` with the real `actor_id`, and fail closed (`PreconditionFailedError`) rather than returning `connected: True` when server-side PKCE token exchange is not configured.
- `build_portable_export()` MUST accept an injected `Clock` (defaulting to `SystemClock()`), read active timers via `ro.scheduler.list_timers(status="active", limit=5000)`, and filter active policy bindings via `ro.policies.list_active_bindings(..., now_ns=now_ns)` so expired bindings are never exported.

---

## 3. Prohibited Behavior

- MUST NOT maintain a parallel hand-written `schemas.py` separate from runtime action argument validation.
- MUST NOT coerce non-boolean strings such as `"false"` to `True` on Core actions or connector `call_policy`.
- MUST NOT leave a `connector_outbox` row stuck in `"pending"` after an unhandled transport error or overwrite a terminal `"succeeded"`/`"failed"` outbox row.
- MUST NOT report `"connected": true` from OAuth callback without completing token exchange and credential storage, nor export expired policy bindings.
- MUST NOT swallow non-`NotFoundError` secret-store failures during `admin_token` resolution.

---

## 4. Verification & Acceptance Oracles

| Requirement | Acceptance Oracle | Suite |
|---|---|---|
| `REQ-REF-06` | `schemas.py` absent; all 25 Core action descriptors expose `additionalProperties: false` from Pydantic models; `"false"` on boolean args returns `422 ValidationFailedError` on both `:8000` and `:8080`; unknown extra keys return `422`; all 8 drifted actions match schema & handler; `work.create(status="done")` raises `ValidationFailedError`; `agent.update` immutable fields still raise `DomainRefused`. | `tests/unit/test_collab_and_gateway.py`, `tests/flows/test_learning_onboarding_flow.py`, `tests/unit/test_phase3_admin_readiness.py` |
| `REQ-REF-07` | `httpx.TimeoutException` and `httpx.ConnectError` normalize and transition outbox to `outcome_unknown` + emit event; `SchemaDriftError` vs generic `PreconditionFailedError` record distinct `error_code`s; terminal outbox row rejects state overwrite; `McpConnectorAdapter.reconcile()` returns `ReconcileStillPending` on `"pending"`/`"queued"`; invalid `call_policy` raises `ValidationFailedError`; `patch_connector` is single-UoW & invalidates cache; invalid `FinancialSettledEvent` raises `ValidationFailedError`. | `tests/unit/test_connectors_ssrf_outbox_views.py`, `tests/contracts/test_connector_adapter_contract.py`, `tests/unit/test_ledger_and_hypothesis.py` |
| `REQ-REF-08` | Non-configured `board:spoof` rejected by `ActionGateway` pause bypass & `:8080` actor validation; `patch_config` writes `audit_log` with real `actor_id`; corrupted secret backend fails closed on `resolve_admin_security()`; `cli.py` sends `SOURDOUGH_ADMIN_TOKEN` Bearer header; expired OAuth state (`> 600s`) returns `422` and valid state fails closed instead of `connected: True`; `build_portable_export()` excludes expired policy bindings. | `tests/unit/test_phase3_admin_readiness.py`, `tests/flows/test_slice2a_production_extensions.py`, `tests/flows/test_founding_init_export_flow.py` |
