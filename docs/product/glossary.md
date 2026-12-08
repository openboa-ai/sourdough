# Glossary & Naming Canon

All documentation, wire contracts, database schemas, and source code MUST use consistent, domain-neutral terminology separated into **Domain Vocabulary** (organizational ownership) and **Systems Vocabulary** (standard distributed-systems, security, and AI-agent mechanisms).

---

## 1. Domain Vocabulary (Organizational Semantics)

| Term | Canonical Definition & Owner | Explicit Distinction |
|---|---|---|
| **Company** | Persistent institutional owner (`1 Instance = 1 Company = 1 Repo`) of `/repo/CHARTER.md`, `config.json`, shared `/repo` assets, accounting books, and external obligations. | Not a multi-tenant DB row, cloud account, container, or external service account. |
| **Board** | Human governance authority (`company.admin_ids`, actor `board:<id>`) owning purpose, top-level boundaries, protected approvals, and emergency pause. | Never stored in the AI `agents` table; HTTP endpoints use `/v1/admin/*`. |
| **Employee (`Agent`)** | Autonomous participant (`agents` table) with immutable `(adapter, provider)`, governed `mission`, dynamic `PolicyBinding`s, private `/repo/agents/<id>/` Desk, and Plane 1 `AgentStateDir`. | Not a hardcoded role enum or ephemeral container ID. |
| **ExecutionProfile** | Compute/model preset in `config.json` (`adapter`, `provider`, `model`, `reasoning_effort`, `auth_mode`, `secret_ref`, `billing_mode`, `context_window_tokens`, `session_rollover_ratio`, optional `sandbox_image`), snapshotted immutably onto every `Shift`. | Strictly infrastructure settings; never encodes business roles. |
| **Policy / PolicyBinding / Permissions Boundary** | Dynamic `Policy` with normalized `policy_statements` (`allow`/`deny`, `action_pattern`, `resource_pattern`, optional ABAC `condition_json`). `PolicyBinding` attaches `(subject_id, policy_id, resource_scope)` as `grant` (standing or time-bounded) or `boundary` (maximum ceiling). | Titles, prompts, comments, and UI controls never confer permission. |
| **WorkItem / WorkEntry / WorkRelation** | Unified 3-table collaboration graph (`work_items` with `kind IN ('initiative', 'work')`, 8 states, `health`, `outcome_status`, CAS `version`; typed `work_entries`; acyclic `work_relations`). | Comments never execute external side effects or mutate authority. |
| **Charter (`/repo/CHARTER.md`)** | Git-versioned founding mandate defining institutional purpose, hard rules, and objectives. | Mutable only via work branch + Board-approved `company.publish`. |
| **Ledger & AI Usage** | Append-only double-entry General Ledger (`ledger_accounts`, `ledger_transactions`, `ledger_entries`, integer minor units, `SUM(debit) == SUM(credit)`) paired with shift-settled `usage_records` (`api_usage` vs. `subscription`). | Never uses floating-point currency; never stores volatile mark-to-market balances. |
| **Connector** | Runtime-registered external system (`connectors` table) with non-secret `config_json`, `secret_ref`, `call_policy_json`, and `environment` (`sandbox`, `test`, `live`). | Never injects vertical tables into Core DB. |
| **Inbox & Shift** | Single idempotent actor mailbox (`inbox`) coalescing events into one bounded, leased activation (`shifts`) protected by `(shift_id, fencing_token)`. | Not an unbounded daemon loop or permanent container. |
| **Timer** | Pure time producer (`croniter` cron or one-shot) emitting `timer.due` events to `EventTransport` with downtime catch-up coalescing. | Never mutates `inbox` directly. |
| **Memory Consolidation (Dreaming)** | Scheduled Fresh Shift (`memory.consolidation_due`) distilling recent session digests into `/repo/agents/<id>/MEMORY.md` (`<= 200 lines / 16 KiB`, `> 50%` anti-wipeout branch diversion), skipping at `$0` when idle. | Not a vector DB or cross-provider memory editor. |

---

## 2. Systems & Infrastructure Vocabulary

| Term | Purpose | Mechanism & Boundary |
|---|---|---|
| **Three-Plane Architecture** | Identical security and failure domains from laptop to cloud. | **Plane 1** (`Control Plane`, single writer), **Plane 2** (`Execution Plane`, kernel-isolated sandbox), **Plane 3** (`Repository Plane`, single Git repo). |
| **Five Pluggable Ports** | Clean infrastructure portability behind Tier 0 Protocols. | Port 1 `SandboxRuntime`, Port 2 `RepoStore`, Port 3 `StateStore`, Port 4 `SecretStore`, Port 5 `EventTransport`. |
| **Dual-Listener Control Plane Proxy** | TCP-layer separation between untrusted sandboxes and operator/external ingress. | `:8000` `sandbox_proxy` (internal network only: `/v1/actions*`, `/v1/llm/*`, `/v1/git/repo.git/*`) vs. `:8080` `admin_ingress` (external/host: `/v1/admin/*`, `/v1/webhooks/*`, `/v1/connectors/*/views/*`, `/healthz`). |
| **Operational Pause (Kill Switch)** | Instant incident containment independent of IAM tables. | External file-backed pause (`company:all`, `connector:<name>`, `agent:<id>`) failing closed and revoking `ShiftToken`s in `0ms`. |
| **ShiftToken & Fencing Token** | Prevent stale callback replay across pauses, restarts, or crashes. | In-memory 256-bit CSPRNG `ShiftToken` (SHA-256 digest only) + monotonic `fencing_token`. |
| **ActionGateway** | Single admission pipeline for all internal and external actions. | Evaluates `ShiftToken` -> `Operational Pause` -> `fencing_token` -> Policy Engine -> Tool-Repeat Guard (`>= 3` identical consecutive calls -> `thrashing_detected`). |
| **Agent-Native CLI (`sd`) & `sourdough_client`** | Zero-MCP Plane 2 tool invocation and native Python batching. | Stdlib-only `sdk/` talking exclusively to `:8000 /v1/actions*`. |
| **Transactional Outbox** | Idempotent external side effects without holding DB locks over HTTP. | `Prepare` (`connector_outbox` + `request_hash`) -> `Dispatch` (outside UoW) -> `Finalize` / `Reconcile`. |
| **Atomic Resolve-and-Pin SSRF Client** | Defeat DNS rebinding and redirect-based SSRF. | Resolves DNS once, rejects private/loopback/metadata/IPv4-mapped ranges, connects directly to pinned IP. |
| **Dual-Plane Observability** | Separate high-frequency telemetry from lossless security accountability. | OpenTelemetry (`gen_ai.*`, W3C `traceparent`) + `structlog` JSONL vs. immutable append-only `audit_log` in SQL. |
| **AgentStateDir** | Keep harness state out of `/repo`. | Plane 1 `<data_dir>/state/agents/<id>/` holding JSONL transcripts, offloaded logs, and consolidation cursors. |

---

## 3. Clean-Slate Naming Canon

Source code, modules, tests, and documentation MUST name every symbol after its **bounded context and owned responsibility**—never after historical build milestones or temporary refactoring slices.

- **Prohibited Naming Patterns:**
  - Milestone or timeline prefixes/suffixes (`wave*`, `phase*`, `slice*`, `track*`, chronological build labels) in modules, functions, dataclasses, test filenames, or prose.
  - Requirement or ADR numbers embedded inside runtime prompts, error messages, or public API contracts.
  - Generic grab-bag shard suffixes (`*_ops.py`, `*_inputs.py`, `*_wiring.py`) created solely to satisfy arbitrary line counters instead of genuine domain seams.
- **Canonical Subsystem Alignment:** Wiki sections, code packages, and test suites share one consistent vocabulary (`governance`, `work`, `dispatch`, `gateway`, `connectors`, `ledger`, `budgets`, `intelligence`, `sandbox`, `repos`, `proxy`, `secrets`, `events`). See [Package Topology](../engineering/package-topology.md) and [RFC 01](../engineering/rfcs/01-core-hardening-and-clean-naming.md) for the consolidation plan.
