# Spec: Isolated Agent Runtimes, Provider Settings, Model-Aware Compute Accounting, and Skill-Read IFC Precision

## Intent

Make Sourdough self-contained, accurate, and ready for real autonomous multi-provider operation directly from the Settings screen:
1. **Strict Sourdough-Isolated CLI Runtimes:** Run local CLI providers (`codex_cli` and `gemini_cli`) strictly inside Sourdough's own private application directories (`~/Library/Application Support/Sourdough/Codex` and `~/Library/Application Support/Sourdough/Gemini`) with **fresh Sourdough-only authentication**—never silently inheriting or copying personal host `~/.codex` or `~/.gemini` credentials—and automatically prefer the newest installed compatible CLI binary instead of stale older binaries on PATH.
2. **Unified Settings Provider & Auth Management:** Expose a first-class **Agent Runtimes & Providers** section in `Settings` (`/settings`) to inspect/configure and authenticate `Codex CLI`, `Google Gemini CLI`, `OpenAI API`, `Google Gemini API`, and `Anthropic API`, store API keys strictly in the host SecretVault (macOS Keychain / injected vault, never SQLite or client localStorage), and bind agents to configured providers/models via an audited `board_control` command.
3. **Model-Tier & Cache-Aware GL Compute Accounting:** Price LLM shifts accurately by model family/tier and apply `cached_input_tokens` discounts across all adapters instead of applying a flat flagship rate to lightweight tiers.
4. **Skill-Read IFC Precision on External Write Shifts:** Stop false-tainting trading/external-write shifts (such as `quant.paper_decision`) when an agent calls `skill_list_active` returning zero agent-private skills or reads a company-wide (`audience_scope == "company"`) skill, while preserving strict fail-closed tainting for every private Desk draft, episode, and `one_agent`/`project` skill.

## Authority and Data Boundaries

- **Core SQLite (`company.sqlite`):** Authoritative store for `agent`, `agent_runtime_binding` (opaque `credential_handle_ref` only—never raw secrets), `command_receipt`, `audit_event`, `journal_entry`, `journal_line`, and `tool_call_receipt`.
  - Table ownership (`storage/ownership.py`): `agent.execution_profile` updates stay inside `company/staffing.py` (invoked atomically by `company/governance/access.py`), and `agent_runtime_binding` mutations stay inside `company/governance/access.py`.
- **Host Runtime State (`~/Library/Application Support/Sourdough/`):**
  - `Codex/` (`0700`): Sourdough-isolated `CODEX_HOME` for `codex_cli`. Fresh login/logout operates strictly inside this directory; never reads or copies `~/.codex`.
  - `Gemini/` (`0700`): Sourdough-isolated `HOME` / `GEMINI_CLI_HOME` for `gemini_cli`. Fresh login/logout operates strictly inside this directory; never reads or copies `~/.gemini`.
  - `runtime/providers.json` (`0600`): Non-secret host runtime config (configured CLI executable override, default model per provider, opaque `keychain:` handle ref, masked last-4 hint, updated timestamp). Raw API keys are **never** written to `providers.json`, SQLite, Desk files, or logs.
- **Host SecretVault (`security/vault.py`):** Reads/writes/deletes API secrets strictly via macOS Keychain (`/usr/bin/security`) or an injected `SecretVault` backend in tests. No GET endpoint ever returns raw secret material.
- **RBAC & CSRF Boundaries:**
  - Host runtime endpoints (`/api/host-runtime/*`) on `ClientWebBridge` require authenticated loopback session (`SameSite=Strict` cookie or Bearer token + Host/Origin/Sec-Fetch-Site validation) AND verify `board_control` role via the local `CompanyDaemon` for every mutating operation (`PUT`/`POST`/`DELETE`); `board_viewer` and unbound principals fail closed (`403`).
  - Rebinding an agent's runtime (`update_agent_runtime_binding`, `runtime-binding-command-v1`) runs via idempotent Board command on `CompanyDaemon` under `WriterLease` and requires `board_control` authority plus matching `charter_revision`.

## Requirements

### R1: Non-Private Skill Read Precision in Shift Information-Flow Control
- In `sourdough.runtime.shift.flow_guard.ShiftFlowGuard`:
  - Add `_is_non_private_skill_read(name, out)`:
    - Returns `True` for `skill_list_active` only when `out` is a mapping whose `"skills"` value is a `list` where every entry has `audience_scope == "company"` (including the empty list `[]`).
    - Returns `True` for `skill_read` only when `out` is a mapping with `audience_scope == "company"`.
    - Returns `False` (fail-closed) whenever any `"one_agent"` or `"project"` skill is returned, or when the payload shape is unexpected.
  - In `record_after_call`, do not set `self.read_private_desk = True` when `_is_non_private_skill_read(name, out)` is `True`.
  - Keep `desk_read_draft`, `desk_list_drafts`, `desk_run_command`, `memory_search_episodes`, `memory_read_episode`, and any `one_agent`/`project` skill read strictly setting `self.read_private_desk = True` (preserving all existing private-Desk-to-external-sink isolation tests).
- In `sourdough.runtime.shift.hydration`, apply the same check when hydrating prior run receipts so an earlier empty/company-only `skill_list_active` or `skill_read` receipt does not falsely taint a resumed shift.

### R2: Strict Sourdough-Isolated CLI Runtimes (`codex_cli` & `gemini_cli`)
- **Strict Isolation (Zero Host Personal Fallback):**
  - `_resolve_codex_home` in `codex_cli.py` ALWAYS resolves to an explicit override, `SOURDOUGH_CODEX_HOME`, or `~/Library/Application Support/Sourdough/Codex` (creating it `0700` if needed) and NEVER falls back to `~/.codex`.
  - Add `PROVIDER_GEMINI_CLI = "gemini_cli"` in `agent_runtime/protocol.py` and `GeminiCliAdapter` in `agent_runtime/gemini_cli.py`, registered in `build_default_adapter_registry()`.
  - `_resolve_gemini_home` ALWAYS resolves to an explicit override, `SOURDOUGH_GEMINI_HOME`, or `~/Library/Application Support/Sourdough/Gemini` (`0700`) and NEVER falls back to `~/.gemini`.
- **Newest Compatible Binary Discovery:**
  - Resolve `codex` executable in order: explicit adapter path → `SOURDOUGH_CODEX_EXECUTABLE` → configured override in Sourdough host runtime config → auto-discovery comparing semantic versions across `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`, `/Applications/Codex.app/Contents/Resources/codex`, `shutil.which("codex")`, `/opt/homebrew/bin/codex`, and `/usr/local/bin/codex`, preferring the highest semantic version.
  - Resolve `gemini` executable similarly across explicit path → `SOURDOUGH_GEMINI_EXECUTABLE` → configured override → `PATH` / Homebrew / npm-global locations.
- **Managed Fresh Sign-In & Sign-Out (`agent_runtime/host_config.py`):**
  - Provide host runtime management for both CLI providers (`codex_cli`, `gemini_cli`):
    - Status inspection: installed binary path & detected version, isolated home path, isolated authentication state (`signed_in` / `signed_out` / `login_pending` / `not_installed`), active device-auth verification URL & one-time code if a fresh sign-in is in progress.
    - Fresh Sign-In (`start_cli_login`): launches `codex -c cli_auth_credentials_store="file" login --device-auth` (for `codex_cli`) or `gemini` login flow strictly inside Sourdough's isolated home directory (with sanitized env, never copying `~/.codex` or `~/.gemini`), captures the verification URL and user code cleanly in memory, and updates state to `signed_in` once completed.
    - Sign-Out (`logout_cli`): runs CLI logout inside Sourdough's isolated home and removes Sourdough-owned auth files strictly inside Sourdough's isolated directory.

### R3: Model-Tier & Cache-Aware GL Compute Accounting
- Extend `ModelPricing` in `sourdough.agent_runtime.cost_accounting` with optional `cached_input_micro_per_1k: int | None = None` (defaulting to `input_micro_per_1k` when omitted).
- Extend `resolve_model_pricing(provider, *, model=None, usage=None, explicit=None)` to resolve model-specific tiers (exact match then longest normalized prefix match) before falling back to `DEFAULT_MODEL_PRICING[provider]`:
  - Luna lightweight tier (`gpt-6-luna`, `gpt-5.6-luna`): `100` / `10` cached / `500` output micro-cents per 1K tokens (`$0.10` / `$0.01` / `$0.50` per 1M).
  - Sol / Astra / Terra flagship tier (`gpt-6.2-sol`, `gpt-6.1-sol`, `gpt-6-sol`, `gpt-6.2-astra`, `gpt-6-astra`, `gpt-6.1-terra`, `gpt-5.6-sol`, `gpt-5.6-terra`): `2_000` / `200` cached / `10_000` output.
  - OpenAI mini (`gpt-5-mini`, `gpt-4o-mini`): `150` / `15` cached / `600` output.
  - Gemini Flash (`gemini-2.5-flash`, `gemini-2.0-flash`, `gemini-3-flash`): `150` / `38` cached / `600` output; Gemini Pro (`gemini-2.5-pro`, `gemini-3-pro`): `1_250` / `313` cached / `10_000` output.
  - Anthropic Haiku (`claude-haiku`, `claude-4-5-haiku`, `claude-3-5-haiku`): `800` / `80` cached / `4_000` output; Sonnet (`claude-sonnet`, `claude-4-5-sonnet`, `claude-4-sonnet`, `claude-3-7-sonnet`): `3_000` / `300` cached / `15_000` output; Opus (`claude-opus`, `claude-4-5-opus`, `claude-4-opus`): `15_000` / `1_500` cached / `75_000` output.
  - Register `PROVIDER_GEMINI_CLI` default pricing (`150` / `38` cached / `600`).
- Update `compute_usage_cost_minor_units` to split `input_tokens` into uncached (`input_tokens - min(cached_input_tokens, input_tokens)`) and cached (`min(cached_input_tokens, input_tokens)`), charging cached tokens at `cached_input_micro_per_1k`.
- Pass `model=profile.model` from `settle_shift_cost_to_ledger`, and populate `cached_input_tokens` cleanly across `openai_api.py`, `anthropic_api.py`, and `gemini_api.py` (using `cached_tokens`, `cache_read_input_tokens`, and `cachedContentTokenCount` respectively).

### R4: Host SecretVault Write/Delete & Host Runtime Bridge API
- Add `write_macos_keychain_secret(service, account, value)` and `delete_macos_keychain_secret(service, account)` in `sourdough.security.vault` plus `put_secret` / `delete_secret` / `has_secret` on `HostSecretVault` and `InMemorySecretVault`.
- Expose authenticated host runtime management endpoints on `ClientWebBridge`:
  - `GET /api/host-runtime/providers`: returns sanitized status for all 5 providers (`codex_cli`, `gemini_cli`, `openai`, `gemini`, `anthropic`) including isolated home paths, binary path & version, auth state, pending device-auth challenge (URL + user code if active), configured flag, masked last-4 key hint, default model, and suggested model catalog. Never exposes raw API keys.
  - `PUT /api/host-runtime/providers/<provider>`: updates non-secret settings (`default_model`, `executable_path`) and/or stores a new API key into the host `SecretVault` (updating only masked metadata in `providers.json`). Requires `board_control`.
  - `DELETE /api/host-runtime/providers/<provider>/secret`: removes the stored API key from the host `SecretVault`. Requires `board_control`.
  - `POST /api/host-runtime/providers/<provider>/login`: starts fresh isolated CLI login (`codex_cli` or `gemini_cli`). Requires `board_control`.
  - `POST /api/host-runtime/providers/<provider>/logout`: signs out and clears isolated CLI session strictly inside Sourdough's dedicated directory. Requires `board_control`.

### R5: Audited `update_agent_runtime_binding` Board Command (`runtime-binding-command-v1`)
- Add `RUNTIME_BINDING_COMMAND = "runtime-binding-command-v1"` and `UPDATE_AGENT_RUNTIME_BINDING = "update_agent_runtime_binding"` in `company/governance/access.py` and register in `CompanyDaemon`.
- Preconditions: `{"charter_revision", "agent_id"}`.
- Payload: `{"provider", "model", "revision", "sandbox_backend", "credential_handle_ref"}` (where `credential_handle_ref` is `None` for local CLI providers and validated opaque `keychain:...` / `envref:...` handle for remote API providers—raw secrets refused fail-closed).
- Atomically computes `AgentProfileBinding.profile_id()`, updates `agent.execution_profile` (via `company/staffing.py`) and `agent_runtime_binding`, and appends `governance.agent_runtime_binding_updated` audit event.

### R6: Settings UI (`/settings`) — Agent Runtimes & Providers
- Add a Yogurt-native **Agent Runtimes & Providers** workspace inside `SettingsView.tsx` (strictly adhering to Yogurt `0.2.0` tokens, zero custom color fallbacks, zero gradients/static card shadows):
  - **Local CLI Runtimes (`Codex CLI`, `Google Gemini CLI`):**
    - Shows isolated Sourdough home directory (`~/Library/Application Support/Sourdough/Codex` / `Gemini`), detected CLI version & path, fresh-login status badge (`Signed In` / `Sign-In Required` / `Login Pending` / `Not Installed`), inline **Sign In (Fresh)** button displaying live verification URL & copyable one-time code when pending, **Sign Out** button, and editable executable path override.
  - **API Providers (`OpenAI API`, `Google Gemini API`, `Anthropic API`):**
    - Masked password field to save API key to macOS Keychain (`Save Key` / `Remove Key`), masked last-4 hint badge when configured, default model selector/input, and opaque handle indicator.
  - **Agent Runtime Assignment:**
    - Lists active company agents (`Founder`, `Quant Analyst`, etc.) with their current `provider / model` and lets a `board_control` user apply any configured provider + model directly to an agent via `update_agent_runtime_binding` (disabled fail-closed for `board_viewer`).

## Lifecycle Failures and Compatibility

- If a CLI runtime is not authenticated inside Sourdough's isolated directory, execution fails cleanly with `AgentRuntimeRefused` / `AgentTransportInterrupted` instructing the Board to complete fresh sign-in in Settings—never silently falling back to `~/.codex` or `~/.gemini`.
- If `gemini` CLI is not installed on the host, Settings clearly surfaces `Not Installed` with install guidance and disables login fail-closed.
- All existing tests using `CodexCliAdapter(codex_home=...)`, `ModelPricing(input, output)` without `cached_input_micro_per_1k`, and `HostSecretVault` remain 100% backwards-compatible.
- No raw secret ever appears in `company.sqlite`, `providers.json`, HTTP GET responses, or audit events.

## Acceptance Evidence

- Unit tests (`tests/unit/test_runtime_providers_and_ifc.py` + existing suites):
  - R1: `skill_list_active` returning empty `[]` or `company`-only skills followed by `submit_company_paper_order` succeeds; `skill_read` of a `one_agent` skill or `desk_read_draft` followed by `submit_company_paper_order` is still refused fail-closed.
  - R2: `CodexCliAdapter` and `GeminiCliAdapter` strictly isolate `CODEX_HOME`/`HOME` inside Sourdough's directory (zero fallback to host `~/.codex`/`~/.gemini`), prefer newest binary version, and execute fresh login/logout strictly inside the isolated home.
  - R3: `cost_accounting` charges model-tier rates and applies `cached_input_tokens` discount accurately (including `gpt-6-luna` 90% cache hit case) while keeping legacy default fallback intact.
  - R4 & R5: `ClientWebBridge` `/api/host-runtime/providers` endpoints enforce `board_control` RBAC, store secrets solely in the injected `SecretVault` (never in JSON/SQLite/GET responses), and `update_agent_runtime_binding` atomically updates `agent` + `agent_runtime_binding` + audit trail.
- Frontend tests (`apps/client`): Vitest tests covering `SettingsView` provider cards (CLI fresh sign-in code display, Sign Out, API key save/remove masking, agent model assignment, and `board_viewer` fail-closed disablement), `npm run check:yogurt`, `tsc --noEmit && vite build`.
- Connected Flow E2E (`tests/flows/flow-runtime-providers-settings/test_flow.py`): proves isolated runtime config + API key vault storage + `update_agent_runtime_binding` + `skill_list_active` -> `read_market_quote` -> `submit_company_paper_order` end-to-end over `ClientWebBridge` + `CompanyDaemon`.
- Live real-agent E2E (`gpt-6-luna` on live Binance spot quotes inside open `Sourdough.app`): verifies `Quant Analyst` executes `skill_list_active` -> `read_trading_books` -> `read_market_quote("ETH-USDT")` -> `submit_company_paper_order` producing a real filled order, position, valuation, and accurate Luna-tier GL compute settlement.
