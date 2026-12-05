# Cohesive Domain Architecture, Canonical Codecs & Typed Internal Seams Specification (Wave 4)

Document Class: **Scoped Change Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Core OS Design](../core-os-design.md) · [Implementation Architecture](../implementation-architecture.md) · [Code Standards](../code-standards.md)

---

## 1. Intent & Scope

This specification defines the domain ownership, canonical Tier 0 codecs, strict internal boundary typing, durable `board_state` persistence, and cohesive service decomposition invariants for Wave 4 (`REQ-REF-13`..`REQ-REF-16`):

- `REQ-REF-13` (**Typed Admin DTOs, Single Tier 0 Codecs & Normalized SDK Seams**): Replace untyped `Mapping[str, Any]` returns across `foundation/contracts/proxy.py` with frozen dataclasses in `foundation/contracts/admin.py` serialized by a single `dataclass_to_json_response()` helper; unify inbox payload encoding/decoding (`foundation/inbox_payload.py`), `work/*` branch-alias normalization (`foundation/work_branches.py`), and `AGENT_ID_RE` (`foundation/contracts/types.py`) at Tier 0; type `PublishCoordinator.publish() -> PublishResult` and `ConfigResponseDto.backend_health: Mapping[str, BackendPortHealthDto]` (in `foundation/contracts/admin.py`; duplicate `ConfigSnapshot.backend_health` removed under `REQ-REF-20`); remove dead untyped `RuntimeConfig` fields (`ExecutionProfileConfig.resource_limits`, `SandboxPolicyConfig.allowed_endpoints`); and introduce typed frozen response models plus HTTP status-to-error mapping in stdlib-only `sdk/client.py`.
- `REQ-REF-14` (**Domain Service Ownership & Atomic Audits**): Eliminate direct `StateStore` domain bypasses in `company/handlers/{finance,scheduling,governance,company}.py` and `company/admin/bootstrap.py` by routing through `LedgerService` (folding `ledger/settlement.py`), `TimerScheduler` (`cancel_timer`, `upsert_subscription` with `validate_topic_filter`, `delete_subscription`), `AgentService.retire()`, and a Composition-Root-injected `PublishCoordinator`; delete the redundant `runtime/events/topic.py` shim; and record every DB-mutating audit event atomically via `audit.record_in_uow(uow, ...)` inside the same write transaction.
- `REQ-REF-15` (**Durable `board_state` in `StateStore` & Cohesive Admin Decomposition**): Move Board visit acknowledgements out of ad-hoc flat `board_ack.json` into a durable `board_state` table (`CORE_METADATA`, bringing the Core OS schema to 19 normalized tables) via idempotent, reversible Alembic migration `0005_board_ack.py` (down-revising cleanly to `0004_work_centric_os`); decompose `production_ops.py` and `production_recovery.py` along genuine domain boundaries into `BoardOverviewReadModel`, `BoardRecoveryOps`, and `ConnectorOAuthService`.
- `REQ-REF-16` (**Cohesive Connectors, Pure Dispatch Inputs, Collab Cleanup & Wiring**): Extract webhook/view ingress and fail-closed `is_read_only_action()` from `ConnectorService` (`company/connectors/ingress.py`); collapse `outbox.py` reconciliation into one pure disposition + one atomic write UoW; extract effectful consolidation loading/planning out of `dispatch_inputs.py` and `dispatcher.py` into `company/dispatch_consolidation.py` plus pure `compute_settlement_disposition()`; clean up `company/collab/` (`dataclasses.replace`, single `resolve_active_agent_target`, Tier 0 branch codec); extract Composition-Root admin stack assembly into `server_wiring.py`; and replace hardcoded `gateway.py` read-only action checks with `ActionSpec.is_read_only_fn`.

---

## 2. Authoritative Boundaries & Contracts

### 2.1 Typed Admin DTOs, Single Tier 0 Codecs & SDK Client (`REQ-REF-13`)
- `src/sourdough/foundation/contracts/admin.py` MUST define frozen `@dataclass(frozen=True, slots=True)` response DTOs for all 34 structured `:8080` Admin, AdminOps, ConnectorAdmin, AdminAudit, and AdminProduction handler return contracts in `foundation/contracts/proxy.py` (while the 3 dynamic schema/bundle routes — `fetch_connector_view`, `bootstrap`, and `export_bundle` — retain `Mapping[str, Any]`), preserving exact existing JSON field names for full wire compatibility with `apps/client/`.
- `src/sourdough/runtime/proxy/body.py` MUST provide `dataclass_to_json_response(payload, *, status_code=200)` recursively serializing frozen DTOs (and dynamic `Mapping`s) to JSON responses.
- `src/sourdough/foundation/inbox_payload.py` MUST be the single Tier 0 codec (`InboxPayloadEnvelope`, `encode_inbox_payload`, `decode_inbox_payload`, `extract_inbox_work_id`, `classify_inbox_bucket`) used by `stores_scheduler_rows.py`, `company/events/{router,causal}.py`, `company/admin/audit_ops.py` (`steer_agent`), `company/context_vm.py`, `company/wake_context.py`, and `company/dispatch_inputs.py`. `decode_inbox_payload()` MUST tolerate legacy flat JSON dicts gracefully while `EventRouter` and `steer_agent` MUST always write canonical envelopes.
- `src/sourdough/foundation/work_branches.py` MUST be the single Tier 0 normalizer (`normalize_work_branch`, `extract_work_branches`, `work_branch_aliases`, `resolve_work_branch`, `branch_matches_work_item`) used by `stores_collab.py`, `work_events.py`, `publish.py`, `board_overview.py`, and `board_recovery.py`, expanding aliases strictly directionally (`work/<slug>` + `assignee_id` -> `work/<assignee>/<slug>`) without stripping agent ownership from canonical `work/<agent>/<slug>` branches.
- `src/sourdough/foundation/contracts/types.py` MUST define canonical `AGENT_ID_PATTERN` and `AGENT_ID_RE`, consumed by `company/agents.py`, `company/admin/audit_ops.py`, `company/collab/work_entries_ops.py`, and `runtime/repos/skill_gate.py`.
- `PublishCoordinator.publish()` MUST return a frozen `PublishResult` dataclass (with `.to_action_data()` for `:8000` action responses).
- `ConfigResponseDto.backend_health` (`src/sourdough/foundation/contracts/admin.py`) MUST use `Mapping[str, BackendPortHealthDto]` (duplicate `ConfigSnapshot.backend_health` removed under `REQ-REF-20`), and dead untyped `RuntimeConfig` fields (`ExecutionProfileConfig.resource_limits`, `SandboxPolicyConfig.allowed_endpoints`) MUST be removed.
- `src/sourdough/sdk/client.py` MUST remain stdlib-only with zero Plane 1 imports, MUST expose frozen response DTOs (`ActionResponse`, `ActionListResponse`, `ActionDescribeResponse`, `ActionCallResponse`) subclassing `Mapping[str, Any]` with `.to_dict()` for `json.dumps()` serialization, and MUST normalize HTTP error codes (`401`->`unauthorized`, `403`->`policy_denied`, `404`->`not_found`, `409`->`precondition_failed`, `422`->`validation_error`, `429`->`rate_limited` retryable, `503`->`paused` retryable, `5xx`->`outcome_unknown` retryable) for both Plane 2 error envelopes and RFC 9457 `application/problem+json` payloads.

### 2.2 Domain Service Ownership & Atomic Audits (`REQ-REF-14`)
- `company/ledger/settlement.py` MUST be folded into `company/ledger/service.py` and deleted. `LedgerService` MUST own account creation/listing, transaction posting, pending transaction finalization/voiding, reversals, transaction listing, and trial-balance/income-statement reporting; `company/handlers/finance.py` MUST delegate to `LedgerService` with zero direct `StateStore` ledger mutations.
- `TimerScheduler` MUST own `cancel_timer()`, `upsert_subscription()` (enforcing `validate_topic_filter(pattern, allow_catch_all=False)`), and `delete_subscription()`; both `company/handlers/scheduling.py` and `company/admin/bootstrap.py` MUST route through `TimerScheduler`.
- `AgentService.retire()` MUST compute `orphaned_work_ids` and `ceo_active` inside its retirement write UoW and return a typed `RetireAgentResult`; `company/handlers/governance.py` MUST consume that result and use injected `Clock`/`IdGenerator` instances.
- `src/sourdough/runtime/events/topic.py` MUST be deleted; `runtime/events/{sql,nats,__init__}.py` MUST import topic helpers directly from `sourdough.foundation.topics`.
- One `PublishCoordinator` MUST be wired at the Composition Root (`server.py`/`server_wiring.py`) and injected into both `CoreCatalogDeps` and `BoardRecoveryOps`.
- Every DB-mutating audit write (`retry_inbox`, `cancel_inbox`, `resolve_outbox`, `ConnectorService.patch_connector`, `ack_board_visit`, `reconcile_outbox_record`, and `steer_agent` inbox enqueue) MUST use `audit.record_in_uow(uow, ...)` inside the mutating write transaction.

### 2.3 Durable `board_state` & Admin Decomposition (`REQ-REF-15`)
- `foundation/storage/schema.py` MUST define `board_state_table` (`scope` PK, `ack_at_ns INT64`, `ack_by`, `updated_at_ns INT64`, `sqlite_strict=True`) as the 19th Core OS table, exposed through `BoardStateStore` on `UnitOfWork` (`get_board_ack`, `upsert_board_ack`, `insert_board_ack_if_absent`). Control Plane startup MUST perform a one-time idempotent import of any legacy `<data_dir>/state/board_ack.json` via `import_legacy_board_ack()` without overwriting an existing database acknowledgement.
- Alembic migration `0005_board_ack.py` (`down_revision="0004_work_centric_os"`) MUST create `board_state` idempotently (`if "board_state" not in tables`) and drop it cleanly on `downgrade()`.
- `production_ops.py` and `production_recovery.py` MUST be decomposed into genuine domain services: `BoardOverviewReadModel` (`company/admin/board_overview.py`), `BoardRecoveryOps` (`company/admin/board_recovery.py`), and `ConnectorOAuthService` (`company/admin/connector_oauth.py`), composed by a thin `CompanyAdminProductionOps` facade (`company/admin/production_ops.py`); `production_recovery.py` MUST be deleted.

### 2.4 Cohesive Connectors, Pure Dispatch & Wiring (`REQ-REF-16`)
- `company/connectors/ingress.py` MUST own webhook ingress, read-through view orchestration, and fail-closed `is_read_only_action()` (raising `NotFoundError` when an invoked action spec is unknown), keeping `company/connectors/service.py` well within standard LOC caps.
- `company/connectors/outbox.py` reconciliation MUST use a single pure disposition helper + single write UoW with atomic `audit.record_in_uow()`.
- `company/dispatch_consolidation.py` MUST own effectful consolidation feedback/outcome DB & session loading, planning, and outcome finalization, keeping `company/dispatch_inputs.py` 100% pure; `company/dispatcher.py` MUST extract a pure `compute_settlement_disposition()` function.
- `company/collab/` MUST use `dataclasses.replace()` for record updates, a single `resolve_active_agent_target()` helper, and `foundation/work_branches.py`.
- `ActionSpec` MUST accept an optional `is_read_only_fn: Callable[[Mapping[str, Any]], bool] | None` predicate so `ActionGateway` never hardcodes action-name special cases (`"ledger.accounts"`).
- `server_wiring.py` MUST extract Composition-Root admin stack assembly (`build_admin_stack`), keeping `server.py` lean and sharing a single `InboxCoordinator`.

---

## 3. Prohibited Behavior

- MUST NOT silently break `:8080` JSON wire schemas expected by `apps/client/` or `cli.py`.
- MUST NOT write flat `board_ack.json` files on disk for new acknowledgements.
- MUST NOT bypass `LedgerService`, `TimerScheduler`, `AgentService.retire()`, or `validate_topic_filter()` with direct `StateStore` writes in handlers or bootstrap.
- MUST NOT record DB-mutating audit entries outside the mutating `begin_write()` UoW.
- MUST NOT add third-party or Plane 1 imports into `src/sourdough/sdk/`.

---

## 4. Verification & Acceptance Oracles

| Requirement | Acceptance Oracle | Suite |
|---|---|---|
| `REQ-REF-13` | All 34 structured admin handler methods return frozen DTOs (and all 37 routes serialize cleanly via `dataclass_to_json_response()`); `steer_agent` writes canonical `InboxPayloadEnvelope` decoded identically across scheduler/context_vm/wake_context/causal; single directional `work/*` branch normalizer passes all alias & ownership tests; `PublishCoordinator.publish()` returns `PublishResult`; `sdk/client.py` maps HTTP 401/403/404/409/422/429/503/500 & RFC 9457 error bodies accurately. | `tests/unit/test_wave4_cohesive_arch.py`, `tests/unit/test_sdk.py`, `tests/unit/test_config.py` |
| `REQ-REF-14` | `finance.py` routes through `LedgerService`; `scheduling.py` & `bootstrap.py` route through `TimerScheduler` enforcing `validate_topic_filter`; `governance.py` uses `AgentService.retire()` `RetireAgentResult`; `retry_inbox`, `cancel_inbox`, `resolve_outbox`, `patch_connector`, `ack_board_visit`, `reconcile_outbox`, and `steer_agent` commit audit rows atomically inside the mutating UoW; `runtime/events/topic.py` and `company/ledger/settlement.py` are deleted. | `tests/unit/test_wave4_cohesive_arch.py`, `tests/flows/test_work_centric_os_flow.py` |
| `REQ-REF-15` | Alembic `0005_board_ack` upgrades idempotently from `0004` and downgrades cleanly back to `0004` and `0001`; `ack_board_visit` persists in `StateStore` (`board_state`) without creating `board_ack.json`; `BoardOverviewReadModel`, `BoardRecoveryOps`, and `ConnectorOAuthService` operate cleanly behind `CompanyAdminProductionOps`. | `tests/unit/test_wave4_cohesive_arch.py`, `tests/contracts/test_state_store_contract.py`, `tests/flows/test_slice2a_production_extensions.py` |
| `REQ-REF-16` | Unknown connector action fails closed (`NotFoundError`); `outbox.py` reconcile writes state + audit in one UoW; `dispatch_inputs.py` contains zero `StateStore`/`SessionStore` I/O; `compute_settlement_disposition()` is pure and unit-tested; `ActionGateway` uses `ActionSpec.is_read_only_fn`; all modules pass `test_architecture.py` LOC & import caps. | `tests/unit/test_wave4_cohesive_arch.py`, `tests/unit/test_architecture.py` |
