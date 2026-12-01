# Flow Spec: CLI Adapter Unification for Tier 4 Dreaming (`flow-cli-dream-bridge`)

## Intent

Allow CLI-bound employees (`codex_cli`, `gemini_cli`) to execute Priority Tier 4 idle-time Dream
consolidation using their own configured CLI runtime and model over the isolated
`UdsGatewayBridgeServer` (`stage.*` MCP tools), removing the requirement that OAuth-only
`codex_cli` employees configure a separate Vault API key solely for Dreaming.

## Authority & Data Boundaries

- **Zone 1 (`agent/`):**
  - `DreamRunner` prepares an isolated `.harness/dream_staging/<run_id>/` snapshot containing only
    company-scoped curated memory, redacted daily episodic logs, and explicitly allowlisted
    `visibility='company'` channel sessions (plus `shift_*.jsonl`).
  - `_StagingGatewayClient` exposes strictly `stage.read`, `stage.write`, `stage.list`, and
    `stage.delete` against `dream_staging`.
  - When `DreamRunner` resolves a CLI-bound employee (`codex_cli`, `gemini_cli`) whose adapter is
    registered and runtime-available, it invokes that CLI adapter with `gateway=staging_gw`.
  - Both CLI adapters serve `staging_gw` through `UdsGatewayBridgeServer` (0o600 UDS, peer-UID
    checked) so the CLI subprocess sees ONLY `stage__read`, `stage__write`, `stage__list`, and
    `stage__delete` — zero live `desk.*`, `channel.*`, `approval.*`, or domain tools.
  - Existing OS sandbox rules (`confinement_arguments()` denying `memory/` and `.harness/`,
    Seatbelt SBPL denying `file-read* file-write*` on `memory/` and `.harness/*` plus
    `file-write*` on `MEMORY.md`/`AGENTS.md`/`skills/`, and Linux `bwrap` `--tmpfs` overlays on
    `.harness` and `memory`) remain strictly enforced during Dreaming.
- **Zone 2 (`company/` & `resident.py`):**
  - `dreaming._check_agent_non_sql_gates` accepts an optional `cli_adapter_ready_fn(adapter_name, desk_root) -> bool`.
  - `codex_cli` employees are eligible for Dreaming when `cli_adapter_ready_fn("codex_cli", desk_root)`
    is `True`, even with zero Vault API keys. If the CLI runtime is unavailable, eligibility falls
    back to `company_proxy` when a Vault provider key exists, or skips cleanly with
    `cli_runtime_unavailable` (or `missing_vault_provider_key` when no CLI readiness probe is
    provided).
  - `gemini_cli` employees continue to require a Vault `gemini` key because Gemini CLI runs inside a
    network-isolated OS sandbox and proxies inference exclusively through `CompanyLLMProxy`.
  - All existing 3-zone AST isolation, 16-table schema, channel audience isolation, Pre-Commit
    Validation Gate, journaled rollback, and Tier 0–3 Dream preemption invariants remain unchanged.

## Allowed & Prohibited Behavior

- **Allowed:**
  - OAuth-authenticated `codex_cli` employees run Dream shifts on their configured model via
    `UdsGatewayBridgeServer` (`stage.*`) with zero Vault API keys.
  - `gemini_cli` employees with a configured Vault `gemini` key and available CLI executable run
    Dream shifts via `UdsGatewayBridgeServer` (`stage.*`).
  - Graceful fallback to `company_proxy` when a CLI binary/auth is unavailable but a Vault key is
    present.
- **Prohibited:**
  - Enqueueing a `codex_cli` Dream shift when neither CLI runtime+auth nor a Vault key is available.
  - Exposing any non-staging tool (`desk.*`, `channel.*`, `approval.*`, external connectors) to a
    CLI Dream subprocess.
  - Bypassing OS sandbox restrictions, channel audience redaction, Pre-Commit Validation Gate, or
    Tier 0–3 preemption during CLI Dreaming.

## Failure Modes & Recovery

- Missing CLI binary or unauthenticated production `codex_cli` home: `is_runtime_available()`
  returns `False`; `dreaming.py` falls back to Vault key check or skips with
  `cli_runtime_unavailable` without creating failed inbox items.
- Tier 0–3 work or pause arriving mid-Dream: `CompanyDispatcher` signals `cancel_run`, killing the
  CLI subprocess group and triggering `_StagingGatewayClient` / pre-commit `preempt_check`;
  `dream_staging` is discarded and the live Desk remains untouched.
- Subprocess crash, timeout, or Pre-Commit Validation Gate rejection: `dream_staging` is removed in
  `finally` and live Desk memory is untouched.

## Acceptance Evidence

- Unit suite (`tests/unit/test_cli_dream_bridge.py`): verifies OAuth-only `codex_cli` Dreaming via
  real `UdsGatewayBridgeServer` with zero Vault keys, manifest tool restriction to `stage.*`,
  unauthorized tool denial, missing auth/binary skip (`cli_runtime_unavailable`), `company_proxy`
  fallback, `gemini_cli` readiness + proxy key gating, and Tier 0–3 preemption of active CLI Dream.
- Connected flow (`tests/flows/flow-cli-dream-bridge/test_flow.py`): exercises full
  `ResidentCompanyService` tick-driven Dream eligibility, enqueueing, CLI subprocess staging
  consolidation over UDS bridge, atomic commit, channel-scope preservation, and ledger settlement.
