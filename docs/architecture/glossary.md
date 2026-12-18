# Glossary & Naming Canon

Sourdough separates its vocabulary into **two clean layers**:

1. **AI-Native Company OS** — organizational primitives founders and autonomous companies operate in (`Company`, `Charter`, `Agent`, `Work`, `Run`, `Trigger`, `Workspace`, `Changeset`, `Verification Gate`, `Finding`, `Proposal`, `Policy` & `Budget`).
2. **External World, Memory & Portable Runtime** — standard boundary and containment primitives (`Connector`, `Secret`, `Action`, `Signal`, `Gateway`, `Company Memory`, `Agent Memory`, `Skill`, `Sandbox`, `Harness`, `Sub-Agent`, `Audit`).

Every term below is the single canonical name across docs, schemas, code, REST `/api/v1`, CLI, `/mcp` tools, and `specs/formal/*.qnt`.

---

## 1. AI-Native Company OS Vocabulary

| Term | Meaning | Authoritative Owner |
|---|---|---|
| **`Company`** | One physically isolated autonomous organization running as a self-contained **Sovereign Node** (`state.db`, `company.git/`, `vault.enc`, `logs/`, `node.lock`). | [`platform/storage.md`](../platform/storage.md) |
| **`Charter`** | The Company's living operating charter (`COMPANY.md` inside `company.git`): purpose, strategy, taste priorities, risk posture, and non-goals—owned exclusively by the founder (`authority_expansion` `Proposal` required for edits). | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Agent`** | A living persistent member of a `Company` with an immutable identifier, `slug`, standing `mandate`, open `harness` + `harness_options` binding, `writable_paths` (`[]` deny-all by default; `<workspace>:<glob>` or `*:**` opt-in), `allowed_connectors`, `daily_budget_micros`, and `max_concurrent_runs`. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Work`** | The single unified durable workstream and partitioned priority queue entry on the Company's shared Work Board (`open \| queued \| running \| waiting \| blocked \| done \| no_op \| failed \| cancelled`; `mode: execute \| audit \| isolated_research`). Covers founder directives, unclaimed board items, peer requests, trigger checks, and routed external stimuli; the `Agent` decides completion, silent `no_op`, `$0` `waiting`, or continued execution. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Run`** | One ephemeral isolated compute execution of a `Work` entry by an `Agent` inside a disposable `Sandbox` + `Harness`, owning ephemeral `/mcp` and `/llm-proxy` tokens, JSONL logs, and lossless raw token + exact-integer cost accounting. Torn down immediately on exit (`$0` idle). | [`runtime/workers-and-mcp.md`](../runtime/workers-and-mcp.md) |
| **`Trigger`** | A `$0`-idle wake and routing rule (`cron \| timer \| signal`). Time rules run optional air-gapped `$0` prechecks and enqueue `claim_key`-deduplicated `Work`; `signal` rules route unmatched inbound `Signals` into `Work`. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Workspace`** | A Git repository surface the Company works on: one built-in `company` workspace (`company.git`: `Charter`, `.sourdough/`, `Memory`, `Skills`) plus `0..N` external `attached_git` workspaces. | [`platform/storage.md`](../platform/storage.md) |
| **`Changeset`** | One immutable, host-staged, verified, independently 1-click `[Undo]`-able commit/merge onto a `Workspace` (`0..N` per `Work`; `0` for pure external, research, or `no_op` work). | [`platform/storage.md`](../platform/storage.md) |
| **`Verification Gate`** | Unified three-tier server gate clearing Worker Plane `git push` commits and natural `exit 0` settlement: Tier 0 `$0` isolated bare-staged deterministic checks -> Tier 1 high-risk clean-room `audit` (with SHA-pinned auto-convergence on `approved`) -> Tier 2 4 Human Stops `Proposals`. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Finding`** | A persisted, verbatim-evidence-backed observation, OS anomaly, or clean-room `audit` verdict (`audited_changeset_id`, `outcome: approved \| changes_requested`, `observations[]`) on the Shared Evidence Board. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Proposal`** | A server-persisted sovereign decision surfaced strictly at the **4 Irreducible Human Stops** (`financial_threshold`, `authority_expansion`, `irreversible_external`, `unresolvable_deadlock`) pinned by `payload_sha256` (`approve \| steer \| reject \| reconcile`); non-empty `resolution_note` auto-mirrors into `Company Memory`. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |
| **`Policy` & `Budget`** | Deterministic server-side hard ceilings and stops—9 `CompanyPolicy` limits (`company_daily_limit_micros`, `company_monthly_limit_micros`, `financial_auto_approve_micros`, `financial_monthly_limit_micros`, `max_concurrent_runs`, `default_lease_seconds`, `max_tree_cost_micros`, `require_owner_approval_paths`, `audit_required_paths`), composable `RunCapabilities`, connector rate limits, and `0ms` `Company Pause`. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |

*(Supporting Company OS terms: **`Presence`** = three honest live states `waiting_on_you > working > quiet`; **`Briefing`** = `$0`-LLM compressed summary omitting `no_op` silence while exposing pending proposals, landed `Changesets` with `[Undo]` IDs, open `Findings`, and exact spend.)*

---

## 2. External World, Memory & Portable Runtime Vocabulary

| Term | Standard Engineering Role | Authoritative Owner |
|---|---|---|
| **`Connector`** | A registered external HTTP or MCP capability with allowlists, server-owned risk rules, optional Query-First reconcile rules, connector rate-limit policy, and optional server-side `Secret`. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |
| **`Secret`** | An encrypted credential stored server-side via `SecretStore` (`scope: connector \| llm_provider`) and injected strictly inside `Gateway`—never mounted in worker compute. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |
| **`Action`** | An outbound mediated external call (`external_actions`) executed through `OutboundGateway` (`read \| external_write \| financial`) with idempotency, SSRF DNS-pinning, and Query-First reconciliation. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |
| **`Signal`** | An inbound untrusted external event (`external_signals`) ingested via `POST /api/v1/signals` with `UNIQUE(connector_id, external_event_id)` deduplication and 4-step `Signal-Before-Wait` routing. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Gateway`** | Single server-side zero-secret chokepoint (`OutboundGateway` + `LlmBudgetProxy`) mediating every external `Action` and BYOK model call. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |
| **`Company Memory`** | Shared institutional Markdown under `company:memory/company/`, including protected immutable Founder Taste Anchors auto-mirrored on every `Proposal` resolution note (`memory/company/founder-decisions.md`). | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Agent Memory`** | Optional per-agent workspace Markdown notes under `company:memory/agents/<slug>/`, organized natively by agents via standard file and Git tools. | [`company-os/operating-model.md`](../company-os/operating-model.md) |
| **`Skill`** | A reusable procedure following the `agentskills.io` open standard (`company:skills/<slug>/SKILL.md`), created and evolved natively by agents without artificial OS schema gates. | [`runtime/workers-and-mcp.md`](../runtime/workers-and-mcp.md) |
| **`Sandbox`** | Disposable isolated compute provided by `SandboxProvider -> SandboxProcess` (OCI container, fail-closed host OS sandbox, or MicroVM; air-gapped for standing checks and prechecks). | [`runtime/workers-and-mcp.md`](../runtime/workers-and-mcp.md) |
| **`Harness`** | A pluggable native agent runtime registered in `HarnessRegistry` via a thin `HarnessDriver` (`codex`, `claude`, `gemini`, generic `acp`, or `$0` `scripted`) supporting declarative `harness_options`. | [`runtime/workers-and-mcp.md`](../runtime/workers-and-mcp.md) |
| **`Sub-Agent`** | **Not an OS entity.** Ephemeral internal parallelism spawned natively by a `Harness` strictly inside a `Run`'s `Sandbox`, inheriting containment, `/mcp` token, budget proxy, and `0ms` Pause automatically. | [`runtime/workers-and-mcp.md`](../runtime/workers-and-mcp.md) |
| **`Audit`** | Immutable, scrubbed append-only SQLite record (`audit_log`) protected by `BEFORE UPDATE` and `BEFORE DELETE` abort triggers. | [`security/boundaries-and-gateway.md`](../security/boundaries-and-gateway.md) |

- **Three Swappable Infrastructure Ports:** `WorkerPort` · `SandboxProvider` · `SecretStore` (see [`system.md`](system.md#4-open-core-boundary--three-swappable-infrastructure-ports)).

---

## 3. Identifier, Unit & Event Naming Canon

### 3.1 Canonical Identifiers & Foreign Keys (14 Prefixed Entities)

| Concept | Field / Foreign Key | Prefixed ID (`prefix_<uuidv7>`) |
|---|---|---|
| `Company` | `company_id` | `cmp_<uuidv7>` |
| `Agent` | `agent_id` | `agt_<uuidv7>` |
| `Workspace` | `workspace_id` | `wsp_<uuidv7>` |
| `Trigger` | `trigger_id` | `trg_<uuidv7>` |
| `Work` | `work_id` (`parent_work_id`, `root_work_id`) | `wrk_<uuidv7>` |
| `Run` | `run_id` | `run_<uuidv7>` |
| `Changeset` | `changeset_id` | `chg_<uuidv7>` |
| `Finding` | `finding_id` | `fnd_<uuidv7>` |
| `Proposal` | `proposal_id` | `prp_<uuidv7>` |
| `Connector` | `connector_id` | `con_<uuidv7>` |
| `Secret` | `secret_id` | `sec_<uuidv7>` |
| `Action` | `external_action_id` | `act_<uuidv7>` |
| `Signal` | `external_signal_id` | `sig_<uuidv7>` |
| `Audit` Entry | `audit_id` | `aud_<uuidv7>` |

### 3.2 Units, Provenance, Risk Classes & Events
- **Money & Ratios (`*_micros`, `*_bps`):** Exact 64-bit integer USD micro-units (`1 USD = 1_000_000 micros`) and basis points (`100% = 10_000 bps`). Never use floating-point numbers for money, budgets, or ratios.
- **Explicit Units:** Suffix durations (`*_seconds`, `*_ms`), sizes (`*_bytes`), UTC RFC 3339 timestamps (`*_at`, fixed 27-char `YYYY-MM-DDTHH:MM:SS.ffffffZ`), and hex hashes (`*_sha256`).
- **Actor Kind (`actor_type`):** Strictly `founder | agent | system`.
- **Work Origin & Trust (`origin` × `trust_level`):** `origin` is `founder | agent | peer | trigger | signal`; `trust_level` is `founder | system | internal_peer | untrusted_external`. SQLite `CHECK` guarantees `origin = 'signal'` iff `trust_level = 'untrusted_external'`.
- **Action Risk (`action_risk`):** Strictly `read | external_write | financial`. Unclassified mutating calls fail closed to `external_write` + `Proposal` on allowlisted connectors and deny on non-allowlisted hosts.
- **Event Names:** `<resource>.<past_tense_verb>` (e.g., `work.created`, `work.claimed`, `work.waiting`, `run.started`, `changeset.merged`, `changeset.reverted`, `signal.received`, `proposal.resolved`, `finding.recorded`, `company.paused`).

---

## 4. Synonym Lock (Use This, Not That)

| Use (Canonical) | Do Not Use (Retired Legacy & Drift Traps) |
|---|---|
| `company` / `company_id` | `org`, `org_id`, `organization`, `tenant`, `tenant_id` |
| `charter` (`COMPANY.md`) | `constitution`, `manifest`, `system_prompt` |
| `agent` / `agent_id` | `employee`, `employee_id`, `bot`, `persona`, `sub_agent_hand` |
| `work` / `work_id` | `task`, `task_id`, `work_item`, `work_item_id`, `ticket`, `job`, `inbox_item` |
| `run` / `run_id` | `session`, `session_id`, `turn`, `conversation`, `thread` |
| `trigger` / `trigger_id` | `schedule`, `cron_job`, `routine`, `automation`, `heartbeat` |
| `workspace` / `workspace_id` | `workspace.git`, `desk`, `project_dir`, `custody_repo` |
| `changeset` / `changeset_id` | `merge`, `pr`, `commit`, `patch` |
| `Verification Gate` | `Merge Gate` |
| `waiting` / `blocked` | `waiting_children`, `waiting_external`, `blocked_proposal` |
| `proposal` / `proposal_id` | `approval`, `approval_id`, `decision_id`, `escalation_ticket` |
| `signal` / `external_signal_id` | `webhook`, `inbound_event`, `notification`, `inbox_message` |
| `gateway` | `egress_router`, `proxy_service` |
| `connector` | `plugin`, `integration` |
| `secret` | `credential`, `vault_item` |

**Domain Neutrality Rule:** Never introduce single-industry terms into Core abstractions, schemas, APIs, or docs.
