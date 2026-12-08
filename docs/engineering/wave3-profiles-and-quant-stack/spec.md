# Role-Tiered Execution Profiles & Integrated Quant Hill-Climbing Stack (Wave 3)

Document Class: **Scoped Change Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Agent Design](../agent-design.md) · [Connector Design](../connector-design.md) · [Code Standards](../code-standards.md)

---

## 1. Intent & Scope

This specification defines two cohesive capabilities while preserving Core OS (`src/sourdough/`) 100% industry-neutral:

- **`REQ-W3-01` (Role-Tiered Default Execution Profiles — `ceo` & `default`):** Configure Sourdough's out-of-the-box `RuntimeConfig.execution_profiles` with distinct executive (`ceo` -> `gpt-6.2-sol`) and standard employee (`default` -> `gpt-6.1-terra`) profiles, bind founding templates and Board Client `FoundingWizard` accordingly, keep K8s manifests synchronized, and surface configured pre-shift model labels in the Board Client before first observed usage records.
- **`REQ-W3-02` (1-Command Integrated Sourdough + Doughnut Docker Compose Stack):** Provide an optional Compose overlay (`deploy/docker-compose.doughnut.yml`) attaching the paper-only `nautilus-arena` service strictly to `sourdough_egress` (unreachable from Plane 2 `sourdough_sandbox_internal`), paired with an idempotent stdlib Admin API bootstrapper (`deploy/scripts/bootstrap_quant_stack.py`).
- **`REQ-W3-03` (Autonomous Quant Hill-Climbing Template Bundle — Zero Core Domain Code):** Ship `templates/quant-hillclimb/` as a pure external company bundle (`ceo`, `quant-researcher`, `risk-reviewer`, `finance`), with strict Separation of Duties, event-driven webhook subscriptions, `.sourdough/protected_paths.json` (`company/live/**` Board-only), shared `quant-hillclimb-protocol` skill, and a declarative company custom widget (`company/widgets/hillclimb-brief.json`) binding all 5 live read-through views.
- **`REQ-W3-04` (Unattended Multi-Agent Real-Model Verification):** Verify end-to-end unattended execution across Plane 1/2/3 containers and live `nautilus-arena` with `ceo` running `gpt-6.2-sol` and specialist/review/finance roles running `gpt-6.1-terra`, confirming Plane 2 isolation, signed webhook wakeups, paper-vs-corporate `Finance` zero contamination, and live Board Client rendering.

---

## 2. Authoritative Boundaries & Contracts

### 2.1 Role-Tiered Default Execution Profiles (`REQ-W3-01`)
- `ExecutionProfileConfig.model` in `src/sourdough/foundation/config.py` MUST default to `"gpt-6.1-terra"`.
- `RuntimeConfig.execution_profiles` MUST default to two admitted OpenAI Codex subscription OAuth profiles:
  - `"default"`: `ExecutionProfileConfig(model="gpt-6.1-terra")` — default profile for `finance`, hired specialists, independent reviewers, and any `agent.hire` omitting `execution_profile_ref`.
  - `"ceo"`: `ExecutionProfileConfig(model="gpt-6.2-sol")` — executive profile bound to `ceo`.
- Both default profiles share immutable `(adapter="acp", provider="openai_codex")`, preserving live `agent.update` switching between `"ceo"` and `"default"` under `REQ-AGT-03`.
- `templates/founding/team.yaml`, `templates/quant-hillclimb/team.yaml`, and `apps/client/src/components/FoundingWizard.tsx` MUST bind `ceo` to `execution_profile_ref: "ceo"` and non-executive roles (`finance`, specialists, reviewers) to `execution_profile_ref: "default"`. For backwards compatibility with pre-Wave-3 persisted configs that contain only `"default"`, Day-0 `run_bootstrap` and `FoundingWizard` MUST fall back `"ceo"` cleanly to `"default"` when `"ceo"` is absent while continuing to fail closed on any unknown profile reference.
- `deploy/cloud/k8s/configmap.yaml` MUST declare matching `"default"` (`gpt-6.1-terra`) and `"ceo"` (`gpt-6.2-sol`) profiles inside its embedded `config.json`.
- `apps/client/src/state/format.ts` (`resolveAgentModelProfile`) MUST continue preferring observed `usage_records`, and MAY accept an optional `executionProfiles` map to project the configured `model` and `billing_mode` before an employee's first shift records usage.
- Routine smoke scripts (`evals/canaries/live_tier3_luna_smoke.sh`, `live_tier3_paper_connector_smoke.sh`, `live_north_star_luna_rehearsal.sh`) MUST override BOTH `default` and `ceo` profiles to `${MODEL}` (`gpt-6-luna`) so routine functional checks stay on the lightweight tier.

### 2.2 Integrated Docker Compose Overlay & Bootstrapper (`REQ-W3-02`)
- `deploy/docker-compose.doughnut.yml` MUST be an additive Compose overlay applied alongside `deploy/docker-compose.yml` (`docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.doughnut.yml up -d --build`).
- `nautilus-arena` MUST enforce:
  - `DOUGHNUT_EXECUTION_MODE=paper`
  - `read_only: true`, `no-new-privileges:true`, `cap_drop: [ALL]`
  - Network attachment strictly on `sourdough_egress` (NEVER `sourdough_sandbox_internal` and NEVER `sourdough_docker_ctl`)
  - No host port publication required for Plane 1 communication (optional loopback-only `${DOUGHNUT_HOST_BIND:-127.0.0.1}:${DOUGHNUT_HOST_PORT:-8090}:8090` for operator inspection)
  - Webhook target `http://control-plane-admin:8080/v1/webhooks/nautilus_trader` signed with `${DOUGHNUT_WEBHOOK_SECRET}` stored in Plane 1 `SecretStore` via write-only Admin API.
- `deploy/scripts/bootstrap_quant_stack.py` MUST use only Python stdlib + `:8080` Admin HTTP endpoints (zero `src/sourdough/` imports), MUST require an explicit shared webhook signing secret (`--webhook-secret` / `DOUGHNUT_WEBHOOK_SECRET`, never auto-generating a mismatched receiver-only secret), MUST normalize existing `nautilus_trader` registrations to `environment="sandbox"`, MUST be strictly idempotent across re-runs, and MUST enforce least-privilege role grants:
  - `quant-researcher`: `submit_batch_backtest`, `get_diagnostics`, `get_job_status`, `deploy_paper`, `retire_paper` (NO `promote_champion`, NO `ledger.post`, NO `agent.*`).
  - `risk-reviewer`: `get_diagnostics`, `get_job_status` only (read-only audit; NO mutation on arena).
  - `ceo`: sandbox `nautilus_trader` actions (`connector.nautilus_trader.*` scoped strictly to `env == "sandbox"`; NO `ledger.post`).
  - `finance`: ZERO `nautilus_trader` connector grants (`connector.list` only; strictly Corporate AI usage/cost ledger).

### 2.3 Autonomous Quant Hill-Climbing Template Bundle (`REQ-W3-03`)
- Core OS (`src/sourdough/`) MUST contain zero trading/quant domain logic.
- `templates/quant-hillclimb/` MUST include:
  - `team.yaml` with `ceo` (`ceo` profile), `quant-researcher` (`default` profile), `risk-reviewer` (`default` profile), and `finance` (`default` profile), plus event subscriptions routing `connector.nautilus_trader.tournament.batch_completed` to `quant-researcher` and `connector.nautilus_trader.paper.window_evaluated` to `ceo` and `risk-reviewer`.
  - `.sourdough/protected_paths.json` locking `CHARTER.md`, `.sourdough/**`, and `company/live/**` to Board-only merge (`board_only_merge`), while allowing peer-reviewed atomic publishing to `company/strategies/**` and `company/widgets/**`.
  - `.agents/skills/quant-hillclimb-protocol/SKILL.md` defining the Batch-of-K (`3–5` variants) mutation cycle, Stage 1 DSR/CPCV/2x-cost-stress gating, Stage 2 isolated live paper arena competition, custom widget update cadence, and SoD promotion to `/repo/company/strategies/`.
  - `company/widgets/hillclimb-brief.json` + `company/widgets/hillclimb-notes.md` validated against `repoWidgets.ts` (`version: 1`, `refresh_seconds`, `connector_view` blocks for `arena_kpis`, `equity_curves`, `strategy_leaderboard`, `live_positions_fills`, `hillclimb_lineage`, plus `repo_file` markdown block for `company/widgets/hillclimb-notes.md`).

---

## 3. Prohibited Behavior

- MUST NOT add quant, trading, or market-data domain code inside `src/sourdough/`.
- MUST NOT attach `nautilus-arena` to `sourdough_sandbox_internal` or `sourdough_docker_ctl`, nor expose `:8000` on host ports.
- MUST NOT enable `allow_live_connectors` or allow paper arena activity to enter Corporate `Finance` (`ledger_transactions`).
- MUST NOT hardcode real OAuth tokens or webhook secrets in tracked repository files, Compose YAML, or templates.

---

## 4. Verification & Acceptance Oracles

| Requirement | Acceptance Oracle | Suite |
|---|---|---|
| `REQ-W3-01` | Default `RuntimeConfig` exposes `ceo` (`gpt-6.2-sol`) and `default` (`gpt-6.1-terra`); `templates/founding/team.yaml`, `FoundingWizard.tsx`, and `deploy/cloud/k8s/configmap.yaml` match; Board Client renders configured profile model before shift #1 and observed model after shift #1. | `tests/unit/test_wave3_profiles_and_quant_stack.py`, `tests/unit/test_connector_wave1_governance.py`, `tests/unit/test_deploy_packs.py`, `apps/client/src/__tests__/redesignAndZeroDrawer.test.tsx` |
| `REQ-W3-02` | `deploy/docker-compose.doughnut.yml` enforces paper-only, read-only rootfs, `cap_drop: ALL`, `sourdough_egress`-only attachment, and zero `:8000` host port exposure; `bootstrap_quant_stack.py` is idempotent and enforces least-privilege role grants (`quant-researcher`, `risk-reviewer`, `ceo`, `finance`). | `tests/unit/test_wave3_profiles_and_quant_stack.py`, `tests/unit/test_deploy_packs.py` |
| `REQ-W3-03` | `templates/quant-hillclimb/` bootstraps cleanly via `run_bootstrap`, preserves SoD (`ceo` cannot `ledger.post`, `quant-researcher` cannot `promote_champion`, `risk-reviewer` read-only on arena, `finance` zero paper grants), enforces `company/live/**` Board-only protection, and `company/widgets/hillclimb-brief.json` parses cleanly in Client `parseCompanyWidgetManifest`. | `tests/unit/test_wave3_profiles_and_quant_stack.py`, `apps/client/src/__tests__/externalWidgets.test.tsx` |
| `REQ-W3-04` | Live Docker stack (`evals/canaries/live_wave3_quant_hillclimb_proof.sh`) proves Plane 2 network isolation, real `gpt-6.2-sol` (CEO) + `gpt-6.1-terra` (`quant-researcher`/`risk-reviewer`) unattended Hill-Climbing batch -> signed webhook wakeup -> live paper deploy -> custom widget update, 0 paper rows in `ledger_transactions`, and live Chrome Board Client visual verification. | `evals/canaries/live_wave3_quant_hillclimb_proof.sh` + live browser QA |
