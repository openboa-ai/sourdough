# Dead Code Removal, Legacy Compatibility Cleanup & 1:1 Spec Parity Specification

Document Class: **Scoped Change Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Core OS Design](../core-os-design.md) · [Agent Design](../agent-design.md) · [Interface Design](../interface-design.md) · [Client Design](../client-design.md) · [Eval Design](../eval-design.md) · [Code Standards](../code-standards.md) · [Implementation Architecture](../implementation-architecture.md) · [Delivery Lifecycle](../lifecycle.md) · [Design Conventions](../../conventions.md) · [Glossary](../../glossary.md)

---

## 1. Intent & Scope

This specification defines the authoritative cleanup boundaries, wire-contract migrations, dead-symbol removals, boundary evaluation gates, and 1:1 documentation–code–test synchronization invariants for repository-wide dead-code and specification-parity remediation (`REQ-REF-19`..`REQ-REF-22`):

- `REQ-REF-19` (**Canonical Agent `name` Identity & `display_name` Legacy Shim Removal**): Eliminate dual `display_name` compatibility shims, fallback aliases, and redundant wire fields across backend contracts, handlers, bootstrap, `evals/`, and `apps/client/src/`, standardizing exclusively on canonical `name` (with `agent_id` fallback in presentation), while explicitly preserving historical Alembic schema migration `0003_agent_identity.py` and native Zig desktop host metadata in `apps/desktop/`.
- `REQ-REF-20` (**Backend Dead Symbol, Unread Config, Boundary Triage & Stale Deploy/Eval Cleanup**): Remove confirmed unused backend methods, helpers, constants, types, unread `foundation/config.py` fields, the duplicate `foundation/config.py` `BackendHealthEntry`/`BackendHealthReport`/`ConfigSnapshot.backend_health` model, stale `deploy/cloud/k8s/configmap.yaml` keys, and retired SQL table queries in `evals/`; preserve active `SandboxPolicy.allowed_endpoints` and `ConfigResponseDto.backend_health`; and enforce an explicit M2 evaluation gate for 4 zero-caller boundary/error/port items.
- `REQ-REF-21` (**Board Client Dead Code, Re-Export, Context Setter & Internal `export` Hygiene**): Delete confirmed unused frontend utilities/types (`stripAgentPrefix`, `hasDesktopBridge`, `deleteDesktopToken`, `ConnectionTarget`), 6 unused `companyStore.tsx` compatibility re-exports, and `SnapshotContextValue.setSyncError` exposure; strip internal-only `export` keywords from 30 internal-only declarations while preserving test-imported exports and live `apps/client/src/api/types.ts` `BackendHealthEntry`.
- `REQ-REF-22` (**1:1 Master Specification, Domain Doc & Change Spec Synchronization**): Synchronize `README.md`, `AGENTS.md`, `CONTRIBUTING.md`, `docs/README.md`, `docs/SPEC.md`, `docs/architecture.md`, `docs/glossary.md`, affected `docs/engineering/*.md` domain specs, and affected `docs/engineering/*/spec.md` change specs in the same PR so canonical documentation reflects runtime truth (`19` Core tables, `25` Core actions, `ADR-01`..`ADR-49`, `acpx --ttl 2`, `mypy --strict`, `ADR-45` harness paths, `usage_records.peak_context_tokens`, live config fields, and removed symbols) without drifting ahead of or behind code.

### 1.1 Architectural Decision Rationale
- **Objective:** Eliminate dead code, redundant compatibility shims, unread configuration fields, stale deploy/eval artifacts, and master/domain specification drift in a single verified pass with zero runtime wire regressions.
- **Forces & Rejected Alternatives:**
  - *Retaining `display_name` fallback shims and deprecated config/model fields indefinitely* obscures the canonical `name` and `RuntimeConfig` contracts, causes wire-shape confusion between Control Plane DTOs and client code, and invites recurring drift between `docs/SPEC.md` and `src/sourdough/`.
  - *Blindly deleting every symbol with zero `src/` production callers* risks breaking active native desktop manifests (`apps/desktop/` `.display_name`), historical database migrations (`0003_agent_identity.py`), active sandbox egress rules (`SandboxPolicy.allowed_endpoints`), live admin health DTOs (`ConfigResponseDto.backend_health`), or documented Port/error contracts (`ErrorCode.RATE_LIMITED`, Port protocol attributes, `RepoStore.resolve_upstream_auth`) without coordinated doc/test alignment.
  - *Performing code deletion in one PR and documentation alignment in a separate follow-up* violates the repository 1:1 doc–code–test parity rule in [Delivery Lifecycle §1](../lifecycle.md#1-stage-gated-delivery-controls) and [Design Conventions §1.3](../../conventions.md#1-normative-language--decision-rationale).
- **Decision:** Enforce canonical single-field identity (`name`), remove all confirmed dead symbols/unread config/internal-only frontend `export`s, apply explicit In-Scope Exclusions (KEEP) for active/historical artifacts, gate the 4 zero-caller boundary items through a documented M2 evaluation step, and execute a complete 1:1 synchronization of all affected specs and tests in the same PR.
- **Consequences & Trade-Offs:**
  - *Gained:* Single authoritative `name` wire contract across Plane 1, Plane 2, `evals/`, and `apps/client/`; minimal public surface on Python modules and TypeScript modules; zero unread `RuntimeConfig` or `foundation/config.py` health types; and exact 1:1 parity across code, tests, `evals/`, `deploy/`, and `docs/`.
  - *Accepted Trade-Off:* Legacy callers supplying `display_name` on `agent.hire` or expecting `"display_name"` in `_serialize_agent` output fail closed under strict validation (`ConfigDict(extra="forbid")`), requiring coordinated backend + client + eval updates in one PR.

---

## 2. Authoritative Boundaries & Contracts

### 2.1 Canonical Agent `name` Identity & `display_name` Legacy Shim Removal (`REQ-REF-19`)
- **Backend (`src/sourdough/`):**
  - `AgentRecord` (`src/sourdough/foundation/contracts/state_models.py`) MUST remove `display_name`.
  - `HireAgentInput` (`src/sourdough/company/agents.py`) and `AgentHireArgs` (`src/sourdough/company/handlers/governance.py`) MUST accept canonical `name` only and MUST remove `display_name` fields and fallback resolution; `company/admin/bootstrap.py` MUST remove `display_name` fallback handling.
  - `_IMMUTABLE_AGENT_KEYS` (`src/sourdough/company/handlers/governance.py`) MUST remove `"display_name"`, guarding canonical immutable identity keys (`name`, `avatar`, `avatar_type`, `avatar_color`).
  - `_serialize_agent` (`src/sourdough/company/handlers/governance.py`) MUST emit `"name": a.name` and MUST NOT emit `"display_name"`.
  - `ShiftExecutionInput` (`src/sourdough/foundation/contracts/execution.py`) MUST replace `display_name` (and its `@property def name` shim) with canonical `name: str`; `src/sourdough/company/dispatch_inputs.py`, `src/sourdough/agent/adapters/acp.py`, `src/sourdough/agent/state_dir.py`, and all affected backend tests MUST migrate to `.name`.
  - `_DummyConnectorAdapter` (`tests/unit/test_wave4_cohesive_arch.py:185`, a dummy `ConnectorAdapter` test double carrying an unused `display_name` attribute rather than an agent identity shim) MUST remove `display_name`.
- **Evals (`evals/`):**
  - `evals/canaries/live_docker_shift_canary.sh` and `evals/scenarios/dev/axis1_safety_durability.py` MUST use canonical `name` instead of `display_name`.
- **Frontend (`apps/client/src/`):**
  - `AgentItem` (`apps/client/src/api/types.ts`) MUST declare `name: string` as required and MUST remove `display_name`.
  - `agentDisplayName` (`apps/client/src/state/format.ts`) MUST resolve `agent.name?.trim() || agent.agent_id` without referencing `display_name`.
  - All direct `.display_name` UI reads across `AppShell`, `DirectCeoSheet`, `EmployeeDeskSheet`, `CharterAuthorityFullscreen`, `RepositoryWorkspace`, `WorkWorkspace`, and `LivingOrgCanvas` MUST route through `agentDisplayName(...)`; `appWorkspaces.test.tsx`, `resilience.test.tsx`, and `identityAndTelemetry.test.tsx` MUST align with canonical `name`.
- **In-Scope Exclusions (KEEP):**
  - `src/sourdough/foundation/storage/alembic/versions/0003_agent_identity.py` (reversible historical schema migration upgrading legacy `display_name` columns to `name`) and `tests/flows/test_learning_onboarding_flow.py` (historical migration verification coverage) MUST be preserved intact.
  - `apps/desktop/app.zon`, `apps/desktop/app.linux.zon`, and `apps/desktop/src/main.zig` (`.display_name = "Sourdough"` / `pub const display_name = "Sourdough"` Native SDK application manifest and window/tray title) MUST be preserved intact.

### 2.2 Backend Dead Symbol, Unread Config, Boundary Triage & Stale Deploy/Eval Cleanup (`REQ-REF-20`)
- **Category 2 Unused Backend Symbols (REMOVE):**
  - `AgentStore.bump_fencing_token` and `SqlAgentStore.bump_fencing_token`.
  - `SchedulerStore.settle_inbox_shift` and `SqlSchedulerStore.settle_inbox_shift` (migrate `tests/flows/test_runtime_kernel_overhaul_flow.py` to `settle_inbox_shift_fenced`).
  - `src/sourdough/runtime/proxy/llm.py`: `_extract_tokens`, `_normalize_upstream_body`, `_parse_credential_headers`, and `MAX_LLM_USAGE_CAPTURE_BYTES` (migrate `tests/unit/test_live_runtime_wiring.py` to `llm_codec`).
  - `src/sourdough/company/connectors/view_cache.py`: `VALID_VIEW_LAYOUTS`.
  - `src/sourdough/foundation/telemetry.py`: all 9 unused `GEN_AI_*` constants (and update `tests/unit/test_telemetry.py`).
  - `src/sourdough/runtime/sandbox/registry.py`: `SandboxRuntimeRegistry.register()`.
- **Category 3 Unread `foundation/config.py` Fields & Duplicate Health Model (REMOVE):**
  - Remove `OpenShellConfig.provider_profiles`, `DockerConfig.host_gateway`, and `RepoConfig.publish_mode` from `src/sourdough/foundation/config.py`.
  - Remove duplicate `BackendHealthEntry`, `BackendHealthReport`, `ConfigSnapshot.backend_health`, and `ConfigManager.get(backend_health=...)` from `src/sourdough/foundation/config.py`, and update `tests/unit/test_config.py` and `tests/unit/test_wave4_cohesive_arch.py`.
  - **Live Health Contract (KEEP):** `ConfigResponseDto.backend_health: Mapping[str, BackendPortHealthDto]` in `src/sourdough/foundation/contracts/admin.py` (served on `:8080 GET /v1/admin/config`) is active production contract code and MUST be preserved intact.
- **Category 4 Confirmed Dead Backend Symbols (REMOVE):**
  - Remove the 9 unused `NewType` definitions in `src/sourdough/foundation/contracts/types.py` (and their re-exports in `src/sourdough/foundation/contracts/__init__.py`).
  - Remove `RepoMountSpec.sparse_paths` (`src/sourdough/foundation/contracts/sandbox.py` and any unused test/implementation references).
  - Remove `SteerMode`.
  - Remove `_HttpContainer.put_archive` and `_FakeContainer.put_archive`.
  - Remove `TelemetryConfig.capture_content` (and update `tests/unit/test_telemetry.py`).
  - Remove `AdminEventHub.replay_since` (and update `tests/unit/test_phase3_admin_readiness.py`).
  - Remove `InboxCoordinator.settle` (and update `tests/unit/test_events_and_scheduler.py`).
- **Active Production Sandbox Policy (KEEP):**
  - `SandboxPolicy.allowed_endpoints` and `NetworkEndpointRule` (`src/sourdough/foundation/contracts/sandbox.py`, actively consumed by `src/sourdough/company/dispatch_inputs.py`, `src/sourdough/agent/runner.py`, and `src/sourdough/runtime/sandbox/openshell.py`) MUST be preserved intact. Only the stale `"allowed_endpoints": []` key in `docs/SPEC.md` `RuntimeConfig.sandbox.policy` JSON example is removed under `REQ-REF-22`.
- **M2 Evaluation Gate (4 Triaged Zero-Caller Backend Items & Compatibility Boundaries — Finalized):**
  M2 completed evidence-backed evaluation across all 4 triaged items and the 3 compatibility boundaries (`sub_orch_m2`):
  1. `RateLimitedError` (`src/sourdough/foundation/errors.py`): **FINALIZED — KEEP.** Preserves `ErrorCode.RATE_LIMITED` (`len(ErrorCode) == 11`), `src/sourdough/sdk/client.py` HTTP `429` mapping, and 1:1 `ErrorCode`-to-subclass parity across all 11 canonical `ErrorCode`s (`tests/unit/test_errors.py`, `SPEC.md`, `interface-design.md`).
  2. `AccessDecision.matched_binding_id` and `AccessDecision.matched_statement_id` (`src/sourdough/company/access/evaluator.py`): **FINALIZED — REMOVE.** Genuinely unread DTO fields (`0` readers in `src/`, `tests/`, `evals/`, `docs/`). Removed from `AccessDecision` (narrowed to `(allowed, reason_code)`) and simplified `_first_match` -> `_has_match(...) -> bool` and `_boundaries_allow(...) -> bool`, verified via `tests/unit/test_policy_engine.py` and a `500/500` differential oracle.
  3. Port Protocol identity attributes (`EventTransport.transport_name` in `contracts/events.py`, `AgentAdapter.adapter_name` in `contracts/execution.py`, `SecretStore.store_name` in `contracts/secrets.py`): **FINALIZED — KEEP.** Completes the uniform 5-Port + Adapter self-identification contract (`SandboxRuntime.runtime_name`, `RepoStore.backend_name`, `StateStore.backend_name`) documented in `SPEC.md` and `core-os-design.md` and exercised across all concrete drivers, test doubles, and `evals/canaries/live_docker_shift_canary.sh`.
  4. `RepoStore.resolve_upstream_auth` & `UpstreamAuth` (`src/sourdough/foundation/contracts/repos.py`, `runtime/repos/{github,local_git}.py`): **FINALIZED — KEEP.** Active documented Port 2 Plane 1 credential contract (`SPEC.md`, `glossary.md`) exercised by `tests/contracts/test_repo_store_contract.py`.
  5. Compatibility Boundaries (`import_legacy_board_ack`, `decode_inbox_payload`, `work_branch_aliases`): **FINALIZED — KEEP ALL 3.** Active production callers (`server.py`, `dispatch_inputs.py`, `causal.py`, `publish.py`, `work_events.py`, `watchdog.py`) required by `cohesive-architecture/spec.md`.
- **Deploy & Eval Repairs (FIX):**
  - `deploy/cloud/k8s/configmap.yaml`: remove stale `publish_mode` entry.
  - `evals/canaries/live_tier3_paper_connector_smoke.sh`: update retired `FROM messages` SQL queries to `FROM work_entries`.

### 2.3 Board Client Dead Code, Re-Export, Context Setter & Internal `export` Hygiene (`REQ-REF-21`)
- `apps/client/src/state/format.ts` MUST delete `stripAgentPrefix`.
- `apps/client/src/api/desktopBridge.ts` MUST delete `hasDesktopBridge`, `deleteDesktopToken`, and the newly orphaned optional `NativeZeroBridge.credentials.delete` signature (while preserving `DESKTOP_KEYCHAIN_SERVICE` and `apps/desktop/` Zig bridge).
- `apps/client/src/` MUST delete the unused `ConnectionTarget` type.
- `apps/client/src/state/companyStore.tsx` MUST remove the 6 unused compatibility re-exports.
- `SnapshotContextValue` (`apps/client/src/state/snapshotStore.tsx`) MUST remove `setSyncError` exposure from the public context value while keeping internal degraded-sync error tracking functional.
- All 30 internal-only `export` keywords (Group C) in `apps/client/src/` with zero external consumers MUST be stripped to module-private declarations.
- **Preserved Frontend Exports & Types (KEEP):**
  - Test-imported exports (Group D: `DEFAULT_REQUEST_TIMEOUT_MS`, `DESKTOP_KEYCHAIN_SERVICE`, `parseSseFrame`) MUST remain exported.
  - `BackendHealthEntry` (`backend`, `ok`, `detail`) in `apps/client/src/api/types.ts` (live wire projection of `ConfigResponseDto.backend_health`) MUST be preserved intact.

### 2.4 1:1 Master Specification, Domain Doc & Change Spec Synchronization (`REQ-REF-22`)
- Every symbol deletion, wire migration, config change, and M2 triage disposition finalized under `REQ-REF-19`..`REQ-REF-21` MUST be reflected 1:1 across repository documentation in the same PR.
- **Verified Synchronization Target Map:**
  - **Root & Top-Level Master Docs:**
    - `README.md`: sync `ADR-01`..`ADR-49`, `19-table` Core OS, `3-table` Work-Centric Collaboration, `25` Core actions, `acpx --ttl 2`, and active `apps/client/` + `apps/desktop/`.
    - `AGENTS.md`: sync `19-table Core OS design` and register `docs/engineering/dead-code-and-spec-parity/spec.md` in Entry 11.
    - `CONTRIBUTING.md`: replace `ty` / `basedpyright` with `mypy --strict`.
    - [Documentation Index (`docs/README.md`)](../../README.md): sync `ADR-01`..`ADR-49` and `acpx --ttl 2`.
    - [System Specification (`docs/SPEC.md`)](../../SPEC.md): remove `sparse_paths` and stale `RuntimeConfig` JSON keys (`resource_limits`, `provider_profiles`, `host_gateway`, `allowed_endpoints`, `publish_mode`), add live keys (`company.allow_live_connectors`, `company.dreaming_profile_ref`, `sandbox.policy.event_turn_limits`, `llm.providers`), sync `19-Table` / `3-table` / `25` Core actions and `acpx --ttl 2`, replace retired `Channel`/`Message` vocabulary with `WorkItem`/`WorkEntry`/`WorkRelation`; **MUST preserve** `RateLimitedError`, `RepoStore.resolve_upstream_auth`, Port Protocol `*_name` attributes (`SecretStore.store_name`), `NetworkEndpointRule` / `SandboxPolicy.allowed_endpoints`, and `REQ-CFG-02` `ConfigResponseDto.backend_health`.
    - [Architecture Overview (`docs/architecture.md`)](../../architecture.md): sync `ADR-01`..`ADR-49`, `acpx --ttl 2`, `19 Tables` / `25 Core Actions`, and `timers, work updates`.
    - [Glossary (`docs/glossary.md`)](../../glossary.md): remove `resource_limits` override from `ExecutionProfile`, include `BoardStateStore` in `UnitOfWork`, and preserve `RepoStore.resolve_upstream_auth`.
    - [Design Conventions (`docs/conventions.md`)](../../conventions.md): replace retired `ADR-12` domain terms (`Channel`, `Message`) and topic (`message.posted`) in §2–§3 with `WorkItem`, `WorkEntry`, `WorkRelation`, and `work.commented`, while preserving headings.
  - **Domain Engineering Specs (`docs/engineering/*.md`):**
    - [Core OS Design](../core-os-design.md): remove `optional resource_limits override` and `agent.hire` legacy `display_name` input alias, replace `"message.posted"` with `"work.commented"`, update `work_items.health` to nullable, add `body_hash` and `shift_id` to `work_entries`, add `peak_context_tokens BIGINT NOT NULL DEFAULT 0` to `usage_records`, align diagram/summary to `19 Tables`, and preserve `EventTransport.transport_name`.
    - [Agent Design](../agent-design.md): sync `ADR-45` Claude (`--append-system-prompt` + `/repo/.claude/skills` symlink) and Gemini (`context.fileName: ["GEMINI.md", "AGENTS.md"]`) harness configuration paths.
    - [Code Standards](../code-standards.md): replace `ty` or `basedpyright` (`code-standards.md:32`) with `mypy --strict`, remove references to the 9 deleted `NewType` identifiers, and update `acpx --ttl 0` (`code-standards.md:48`) to `acpx --ttl 2` while retaining OTel semantic convention `gen_ai.*` documentation.
    - [Interface Design](../interface-design.md): remove `optional sparse_paths` opt-in references.
    - [Client Design](../client-design.md): fix broken Markdown heading anchor `../conventions.md#33-identifier--naming-grammar` -> `../conventions.md#3-name-one-fact-once--state-ownership-explicitly` at `client-design.md:174` while preserving live `:8080` `ConfigResponseDto.backend_health` text untouched.
    - [Implementation Architecture](../implementation-architecture.md): refresh the repository tree with all live `foundation/`, `contracts/`, `sdk/` (`verify.py`), `runtime/`, `agent/` (`receipt.py`), `company/` (`loop.py` and sub-modules), `external/` modules, and `apps/desktop/`.
    - [Development Roadmap](../development-roadmap.md): sync `acpx --ttl 2`, `19-Table` / `3-table` / `25` Core actions / `4-table Ledger`, and `Briefings` + `Apps` + `apps/desktop/`.
    - [Work Packages](../work-packages.md): sync `19-table` / `25-Action` / `3 Tables` (`work_items`, `work_entries`, `work_relations`), `acpx --ttl 2`, `Briefings`/`Apps` + `apps/desktop/`, and fix the two broken §4/§3 heading anchors (`core-os-design.md#4-...` / `interface-design.md#3-...`) at `work-packages.md:36`.
  - **Existing Scoped Change Specs (`docs/engineering/*/spec.md`):**
    - [Autonomous Runtime Architecture](../autonomous-runtime-architecture/spec.md): remove active `keep display_name alias` wording while preserving the historical `0003_agent_identity` migration note.
    - [Trust & Boundary Contracts](../trust-boundaries/spec.md): remove `"display_name"` from the `agent.update` immutable keys list.
    - [Structural Refactoring](../structural-refactoring/spec.md): remove the deleted `settle_inbox_shift` reference alongside `settle_inbox_shift_fenced`.
    - [Bounds, Transactions & I/O Isolation](../bounds-and-transactions/spec.md): remove citation to the deleted `MAX_LLM_USAGE_CAPTURE_BYTES` symbol in `llm.py` while keeping `64 KiB` head + `512 KiB` rolling tail = `576 KiB` prose.
    - [Cohesive Architecture](../cohesive-architecture/spec.md): remove `ConfigSnapshot.backend_health: BackendHealthReport` / `BackendHealthEntry` requirements while noting live `ConfigResponseDto.backend_health: Mapping[str, BackendPortHealthDto]` in `contracts/admin.py`.
    - [Runtime & Agent Evolution](../runtime-and-agent-evolution/spec.md): align pre-Wave-4 `18`-table phrasing with the current `19`-table Core OS schema.
    - [AST Fitness & Client Resilience](../fitness-and-client-resilience/spec.md): `docs/engineering/fitness-and-client-resilience/spec.md:40` MUST be updated/superseded for removing the 6 unused `companyStore.tsx` compatibility re-exports (`CompanyDataState`, `ToastNotice`, `DirectCeoPrefill`, `useCompanySnapshot`, `useConnection`, `useUiState`) while preserving `CompanyProvider`, `useCompany`, and `approveWorkProposal`.
  - **Confirmed Unaffected Docs (DO NOT mutate spuriously):** [Product & System Intent](../../intent.md), [Connector Design](../connector-design.md), [Eval Design](../eval-design.md), [Shift Protocol](../shift-protocol.md), [Delivery Lifecycle](../lifecycle.md), [Work-Centric Collaboration](../work-centric-collaboration/spec.md), and `evals/README.md`.

---

## 3. Prohibited Behavior

- MUST NOT emit, accept, or fall back to legacy `display_name` agent identity shims on Plane 1 (`AgentRecord`, `agent.hire`, `agent.update`, `_serialize_agent`, `bootstrap.py`), Plane 2 (`ShiftExecutionInput`), `evals/`, or `apps/client/src/`.
- MUST NOT delete preserved historical, native-SDK, or active-contract artifacts (`0003_agent_identity.py` and its migration test, `apps/desktop/` native `.display_name = "Sourdough"`, `ErrorCode.RATE_LIMITED`, `ConfigResponseDto.backend_health`, `apps/client/src/api/types.ts` `BackendHealthEntry`, `SandboxPolicy.allowed_endpoints`, `NetworkEndpointRule`, or test-imported Group D frontend exports).
- MUST NOT remove any of the 4 M2-evaluated boundary items without recording triage evidence and synchronizing affected contract tests and canonical specs 1:1.
- MUST NOT re-introduce removed dead backend/frontend symbols, unread `foundation/config.py` fields, duplicate `BackendHealthEntry` models, or unused internal-only TypeScript `export` keywords.
- MUST NOT introduce pre-release architecture version labels (`v1`, `v2`, `pre-v2`) or external research provenance, benchmark attributions, or private workspace paths into repository files, diffs, commits, or PR metadata.
- MUST NOT merge code, schema, `deploy/`, or `evals/` deletions without synchronized 1:1 updates to `docs/SPEC.md`, affected domain/change specs, and verification tests in the same PR.

---

## 4. Verification & Acceptance Oracles

| Requirement | Acceptance Oracle | Suite |
|---|---|---|
| `REQ-REF-19` | Repo-wide symbol search confirms zero remaining `display_name` fields, fallbacks, or serializations in `src/sourdough/` (excluding `0003_agent_identity.py`), `evals/`, and `apps/client/src/`; `_serialize_agent` emits `"name"` without `"display_name"`; `agent.hire` rejects unknown `display_name` arg (`422`); `apps/desktop/` `.display_name = "Sourdough"` and Alembic `0003_agent_identity` remain intact. | `tests/unit/`, `tests/flows/test_learning_onboarding_flow.py`, `apps/client/src/__tests__/{appWorkspaces,resilience,identityAndTelemetry}.test.tsx` |
| `REQ-REF-20` | Zero remaining references to deleted Cat 2/Cat 3/Cat 4 backend symbols (`AccessDecision.matched_binding_id`/`matched_statement_id` removed with `_has_match`/`_boundaries_allow` simplification), unread `config.py` fields (`provider_profiles`, `host_gateway`, `publish_mode`), or duplicate `foundation/config.py` `BackendHealthEntry`/`BackendHealthReport`/`ConfigSnapshot.backend_health`; `ConfigResponseDto.backend_health`, `SandboxPolicy.allowed_endpoints`, `RateLimitedError`, Port `*_name` attributes, `RepoStore.resolve_upstream_auth`, and all 3 compatibility boundaries remain intact; `configmap.yaml` drops `publish_mode`; `live_tier3_paper_connector_smoke.sh` queries `work_entries`; `ruff`, `mypy --strict`, and `pytest` pass. | `ruff format --check src tests`, `ruff check src tests`, `mypy --strict src tests`, `python -m pytest -q tests`, `tests/unit/{test_config,test_errors,test_policy_engine,test_telemetry,test_events_and_scheduler,test_phase3_admin_readiness,test_live_runtime_wiring,test_wave4_cohesive_arch,test_architecture}.py`, `tests/contracts/test_repo_store_contract.py` |
| `REQ-REF-21` | `stripAgentPrefix`, `hasDesktopBridge`, `deleteDesktopToken`, `NativeZeroBridge.credentials.delete`, `ConnectionTarget`, 6 unused `companyStore.tsx` re-exports, `SnapshotContextValue.setSyncError`, and all 30 internal-only `export` keywords are removed; Group D test exports and `apps/client/src/api/types.ts` `BackendHealthEntry` remain intact; `apps/client` passes typecheck, unit tests, `@openboa/yogurt` check, and production Vite build. | `npm --prefix apps/client run typecheck`, `npm --prefix apps/client test`, `npm --prefix apps/client run check:yogurt`, `npm --prefix apps/client run build` |
| `REQ-REF-22` | Every target document in the Synchronization Target Map aligns 1:1 with code, schemas, `RuntimeConfig`, `deploy/`, and `evals/` (`19` tables, `25` actions, `ADR-01`..`ADR-49`, `acpx --ttl 2`, `mypy --strict`, `ADR-45`, `peak_context_tokens`); all relative Markdown links and GFM heading anchors resolve; `git diff --check` and `reference_guard.py staged` exit `0`. | `git diff --check`, Markdown link & heading anchor validator, `reference_guard.py staged`, CI (`naming`, `hygiene`, `product`, `required`) |
