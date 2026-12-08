# Core Wave 1: IAM Hardening, Domain Decontamination, 2-Tier Plugin Loader & 24/7 Survival Runtime

Document Class: **Scoped Change Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Connector Design](../connector-design.md) · [Code Standards](../code-standards.md)

---

## 1. Intent & Scope

This specification hardens Sourdough Core (`src/sourdough/`, `external/`, `templates/founding/`, `deploy/`, `apps/client/`) as a **100% domain-agnostic, 24/7 survivable agent-native company OS** without adding database tables or bloated abstractions:

- **`REQ-CW1-01` (Hardened Non-Escalating IAM & Founding Manual Parity):** Close self-boundary revocation and Board-policy overwrite holes in `PolicyService`, and fix the `templates/founding/agents/ceo/AGENTS.md` specialist boundary bug.
- **`REQ-CW1-02` (100% Domain-Agnostic Core & Fault-Isolated 2-Tier External Plugin Loader):** Remove all vertical-domain artifacts from `sourdough` (relocating external vertical bundles to their owning external repositories), add a CI domain-neutrality guard, and support both Python `entry_points` (Tier A) and zero-code drop-in declarative manifest directories (Tier B) with strict schema validation, symlink/size bounds, fault isolation, and collision rejection.
- **`REQ-CW1-03` (Cold-Sandbox Memory & Progress Hydration):** Ensure every cold sandbox (`handle.reused == False`) or reset/fresh session hydrates both `MEMORY.md` and `state/progress.json` without breaking `agent/ ⊥ runtime/` DIP or warm-session KV prompt-cache stability.
- **`REQ-CW1-04` (Plane 1 Single-Flight LLM OAuth Refresh, SSE-Preserving 401 Retry & SecretStore Persistence):** Wire `LlmCredentialManager` in Plane 1 with canonical secret-key locking, proactive refresh with resilient fallback, stampede-proof CAS `401` retry (including live SSE streams), atomic `SecretStore` write-back, permanent-error circuit breaking + `company.health_alert`, and `ShiftPrincipal.profile_ref` routing.
- **`REQ-CW1-05` (24/7 Recovery, Error-Class Backoff & Bounded Retention):** Reconcile crashed `connector_outbox` `pending`/`outcome_unknown` rows on startup, separate transient multi-minute inbox retry backoff from fast-failing permanent errors, bound `JsonlSessionStore` retention and O(1) lookup, run periodic SQLite WAL checkpoints, and configure Compose log rotation.

---

## 2. Authoritative Boundaries & Requirements

### 2.1 Hardened Non-Escalating IAM (`REQ-CW1-01`)
- `PolicyStore` MUST expose `get_binding(binding_id) -> PolicyBindingRecord | None` and `list_bindings_for_policy(policy_id) -> Sequence[PolicyBindingRecord]`.
- `PolicyService.revoke_binding(binding_id, *, actor_id)`:
  - Board actors (`is_board_actor(actor_id, cfg)`) MAY revoke any active binding.
  - Non-Board actors MUST fail closed with `PolicyDeniedError` if:
    1. `binding.binding_kind == "boundary"` and `binding.subject_id == actor_id` (self-boundary revocation forbidden), OR
    2. `is_board_actor(binding.granted_by, cfg)` (revoking Board-granted bindings forbidden), OR
    3. `binding.granted_by != actor_id` and the bound policy's statements are not a strict subset of the caller's delegated authority (`verify_non_escalating_delegation`).
- `PolicyService.upsert_policy(...)`:
  - Non-Board actors MUST fail closed with `PolicyDeniedError` when updating an existing policy if:
    1. `is_board_actor(existing.created_by, cfg)` (mutating Board-authored policies forbidden), OR
    2. Any active binding attaches `existing.policy_id` with `binding_kind == "boundary"` to `actor_id` or to a subject via a Board-granted binding.
- `templates/founding/agents/ceo/AGENTS.md` MUST instruct `ceo` to pass `specialist-contributor-boundary` / `independent-reviewer-boundary` for `boundary_policy_ids` and `specialist-contributor-policy` / `independent-reviewer-policy` for `grant_policy_ids`.

### 2.2 Domain Decontamination & 2-Tier Plugin Loader (`REQ-CW1-02`)
- Sourdough MUST NOT ship vertical-domain templates, connector manifests, Compose overlays, bootstrap scripts, canary scripts, or UI placeholders inside `src/sourdough/`, `external/`, `templates/`, `deploy/`, or `apps/client/src/`.
- `tests/unit/test_architecture.py` MUST enforce an automated domain-neutrality guard across `src/sourdough/`, `templates/founding/`, `deploy/`, `external/`, and `apps/client/src/`.
- Tier 0 `src/sourdough/foundation/contracts/connector_manifest.py` MUST define `DeclarativePresetFile` (`extra="forbid"`, `manifest_schema_version: Literal[1] = 1`) and `parse_connector_preset_manifest(raw)` shared by both Core `plugin_loader.py` and `external/connectors/loader.py`.
- `load_connector_plugins(*, group=CONNECTOR_ENTRY_POINT_GROUP, manifest_dirs=())` MUST return `(adapters, presets, issues)` (keeping a clean helper or typed `LoadedConnectorPlugins` / backward-compatible access):
  - **Tier A (`entry_points`):** Isolate every entry point in `try/except Exception`, verify optional `plugin_api_version == 1`, and reject colliding duplicate `adapter_type` or `preset_id` (recording `PluginLoadIssue` instead of overwriting or crashing boot).
  - **Tier B (Drop-In Manifest Directories):** Scan `SOURDOUGH_CONNECTOR_MANIFESTS_DIRS` (`os.pathsep`-delimited) and `<data_dir>/plugins/connectors` for `*/manifest.json`. MUST reject symlinks, path escapes outside the scan root, files `> 256 KiB`, schema errors, unregistered `adapter_type`, and colliding `preset_id`, recording a `PluginLoadIssue` for each failure.
  - `backend_health["connector_plugins"]` MUST surface loaded counts and any `PluginLoadIssue` diagnostics.

### 2.3 Cold-Sandbox Memory & Progress Hydration (`REQ-CW1-03`)
- `ShiftExecutionInput` (`src/sourdough/foundation/contracts/execution.py`) MUST carry additive `cold_start_hydration_md: str = ""`.
- `CompanyDispatcher._provision_shift_input()` MUST populate `cold_start_hydration_md` for non-consolidation shifts from `RepoStore` (`agents/<id>/MEMORY.md` capped at `4 KiB` + `agents/<id>/state/progress.json` capped at `1 KiB`, omitting empty/default placeholders cleanly).
- `AgentShiftRunner._stage_shift_inputs()` MUST pass `warm_sandbox=handle.reused` to `render_shift_prompt(shift, warm_sandbox=handle.reused)` so cold sandboxes (`handle.reused == False`) or reset/fresh shifts inject `cold_start_hydration_md` while warm reused sandboxes omit it to preserve KV prompt-cache prefix stability.
- `build_rollover_handoff_md()` (`src/sourdough/company/context_vm.py`) MUST reference `/repo/{clean_dir}/memory/daily/YYYY-MM-DD.md` matching `_default_agent_scaffold()`.

### 2.4 Plane 1 Single-Flight LLM OAuth Refresh & SSE Streaming (`REQ-CW1-04`)
- Tier 0 `src/sourdough/foundation/contracts/oauth.py` MUST host pure `OAuthTokenEnvelope`, `parse_oauth_envelope`, `extract_jwt_claims`, and `normalize_secret_key` (re-exported by `company/connectors/oauth_tokens.py` so `runtime/` and `company/` share zero sibling imports).
- `ShiftPrincipal` (`foundation/contracts/proxy.py`) MUST include additive `profile_ref: str = ""` populated by `CompanyDispatcher`. `LlmProviderEndpointConfig` (`foundation/config.py`) MUST support optional `oauth: LlmOAuthConfig | None = None`. `resolve_llm_endpoint(cfg, provider, profile_ref=...)` MUST resolve the shift's exact `ExecutionProfileConfig` first and use `Authorization: Bearer ` when OAuth applies.
- `LlmCredentialManager` (`src/sourdough/runtime/proxy/llm_auth.py`, `<= 300 LOC`) MUST:
  - Key caches, locks, and circuit breakers by `normalize_secret_key(endpoint.secret_ref)`.
  - Support proactive refresh before expiry with resilient fallback to the still-unexpired token on transient refresh errors.
  - Perform stampede-proof CAS `refresh_after_401(endpoint, failed_secret=...)`, checking cache and `SecretStore` under the per-key lock before calling the upstream refresh endpoint.
  - Persist rotated credentials immediately via `SecretStore.put_secret(secret_key, serialized)` (warning when `store_name == "env"` or persistence raises `SourdoughError`).
  - Trip a per-key circuit breaker and emit deduplicated `company.health_alert` (`kind="llm_auth_relogin_required"`) on permanent errors (`invalid_grant`, `refresh_token_expired`, `refresh_token_reused`, `refresh_token_invalidated`), cleared automatically when `invalidate(key_or_ref)` fires from `PUT`/`DELETE /v1/admin/secrets/{key}`.
  - Provide `OpenAICodexOAuthRefresher` (3-field JSON `{client_id, grant_type, refresh_token}` without `scope`, preserving `account_id` and updating `last_refresh`) and `StandardOAuth2LlmRefresher` (config-driven via `endpoint.oauth`).
- `LlmProxyService` (`src/sourdough/runtime/proxy/llm.py`, `<= 300 LOC`) MUST preserve live SSE streaming when `LlmCredentialManager` / `oauth_refresher` is configured, performing pre-stream `401` refresh + single retry cleanly inside a socket-safe `try/except BaseException` wrapper.

### 2.5 24/7 Crash Recovery, Error-Class Backoff & Bounded Retention (`REQ-CW1-05`)
- `ConnectorService.reconcile_pending_on_startup()` MUST drain all crashed `connector_outbox` `pending` rows in bounded pages (preventing starvation by historical `outcome_unknown` rows) and reconcile `outcome_unknown` rows on Control Plane startup: invoke `adapter.reconcile()` when available, or transition orphaned crashed `pending` rows to `outcome_unknown` and emit `connector.<name>.outcome_unknown`. `server.py` MUST invoke it during startup recovery.
- `compute_settlement_disposition()` and `retry_backoff_seconds()` (`company/dispatch_inputs.py`) MUST classify permanent shift errors (`thrashing_detected`, `policy_denied`, `validation_failed`, `llm_auth_permanent`) to dead-letter immediately without burning retry slots, while retrying transient errors (`llm_429`, `llm_5xx`, `llm_auth_transient`, `exec_transport_error`, `provisioning_error`, `timed_out`, `runner_error`, `git_sync_error`, `prepare_failed`) along a multi-minute schedule (`15s, 60s, 300s, 900s, 1800s`). `AgentShiftRunner` MUST preserve `shift_timeout` and `exec_transport_error` classifications when preparation times out or hits transport faults.
- `JsonlSessionStore` (`agent/sessions.py`) MUST maintain a bounded rolling retention ceiling per agent (`max_files = 500` default) and an ordered shift-file index avoiding repeated `O(N)` `glob+stat` scans across thousands of shifts.
- `ControlPlaneOrchestrator` periodic maintenance MUST invoke an optional `checkpoint_state` hook running SQLite `PRAGMA wal_checkpoint(PASSIVE)` safely.
- `deploy/docker-compose.yml` MUST configure bounded `json-file` log rotation (`max-size: "10m"`, `max-file: "5"`) on long-running services.

---

## 3. Prohibited Behavior

- MUST NOT add new SQLite tables in Wave 1 (19 tables unchanged).
- MUST NOT violate `test_architecture.py` DIP rules (`runtime/ ⊥ company/`, `agent/ ⊥ runtime/`, `runtime/ <= 300 LOC`, `company/ <= 500 LOC`).
- MUST NOT hardcode consumer OAuth client bypasses violating provider Terms of Service or log/leak raw secret/token values.
- MUST NOT leave any vertical-domain templates, presets, Compose overlays, or UI placeholders inside `sourdough`.

---

## 4. Verification & Acceptance Oracles

| Requirement | Acceptance Oracle | Suite |
|---|---|---|
| `REQ-CW1-01` | Non-Board self-boundary revocation, Board-binding revocation, and Board-policy overwrite fail closed with `PolicyDeniedError`; Board can still manage all bindings/policies; `founding/agents/ceo/AGENTS.md` binds `*-boundary`. | `tests/unit/test_core_wave1_hardening_survival.py` |
| `REQ-CW1-02` | Domain-neutrality CI guard passes with 0 hits; Tier-A broken entry point does not crash boot; duplicate `adapter_type`/`preset_id` fails closed into `PluginLoadIssue`; Tier-B drop-in manifest dir loads valid presets and rejects symlinks, `>256 KiB` files, and unknown `adapter_type`. | `tests/unit/test_architecture.py`, `tests/unit/test_core_wave1_hardening_survival.py`, `apps/client` Vitest |
| `REQ-CW1-03` | Cold sandbox (`handle.reused=False`) on an already-seen scope injects both `MEMORY.md` and `state/progress.json`; warm sandbox (`handle.reused=True`) on a continued scope omits them. | `tests/unit/test_core_wave1_hardening_survival.py` |
| `REQ-CW1-04` | Concurrent `401`s trigger exactly 1 upstream refresh; rotated Codex JSON envelope persists to `SecretStore` and preserves `ChatGPT-Account-Id`; live SSE streaming retries `401` cleanly without buffering; permanent `refresh_token_reused` trips breaker + emits `llm_auth_relogin_required`, cleared on `PUT /v1/admin/secrets/{key}`. | `tests/unit/test_core_wave1_hardening_survival.py` |
| `REQ-CW1-05` | Startup reconciles orphaned `pending` outbox rows (via `reconcile` or transition to `outcome_unknown` + event); permanent errors dead-letter immediately while transient errors back off `15s..1800s`; `JsonlSessionStore` prunes past `max_files` and reads recent shifts cleanly; `wal_checkpoint` runs safely. | `tests/unit/test_core_wave1_hardening_survival.py`, `tests/unit/test_deploy_packs.py` |
