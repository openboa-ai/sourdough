# Feature Purpose, Ownership Boundaries & Observable Outcomes

Document Class: **Normative Boundary Inventory** · [System Specification (`SPEC.md`)](../SPEC.md) · [Documentation Index](../README.md#system-hierarchy) · [Capability Catalog](../capabilities.md) · [Design Conventions](../conventions.md)

This inventory maps each feature intent and runtime port to its authoritative owner, enforcement boundary, and observable outcome. Authoritative requirements reside in [SPEC.md](../SPEC.md) and each linked `intent.md` / `spec.md`. Rows in this table MUST NOT introduce parallel writers or override linked specifications.

---

## 1. Platform Infrastructure Ports (`SPEC.md §4, §6–§9`)

| Infrastructure Surface | Authoritative Boundary | Observable Outcome |
|---|---|---|
| [OCI Packaging & Externalized Binding](../SPEC.md#4-packaging-storage-layout--multi-instance-isolation) | Immutable `sourdough-server` & `sourdough-agent` OCI images; zero ambient host state. | Two co-located instances operate with disjoint `/data` volumes, secrets, ingress ports, repositories, and `instance_id` sandboxes; tearing down one produces zero effect on the sibling. |
| [RuntimeConfig & SecretStore](../SPEC.md#7-runtimeconfig-sourdough_data_dirconfigjson-specification) | Pydantic v2 `extra="forbid"`, `base_hash` CAS, RFC 7396 Merge Patch + `replace_paths`, `SecretRef`, and pluggable `SecretStore`. | Stale patches fail `409 Conflict`; unintended array shrinkages and `__SOURDOUGH_REDACTED__` literals fail closed; zero raw secrets persist outside `SecretStore`. |
| [`SandboxRuntime` (Port 1)](../SPEC.md#62-port-1-sandboxruntime-srcsourdoughruntimesandbox) | Kernel-isolated Plane 2 (`OpenShell` default, `Docker` OCI fallback, cloud sandboxes); explicit-`argv`, `no-stdin` `ExecRequest`. | Unavailable runtime fails closed; host DB, `SecretStore`, `AgentStateDir`, peer `/desk`, and unauthorized L7 egress are denied at the kernel boundary. |
| [`RepoStore` & Single-Writer `/desk` (Port 2)](../SPEC.md#63-port-2-repostore-srcsourdoughruntimerepos) | Remote Git hosting (`GitHub` default) as Single Source of Truth; env-only `GIT_CONFIG_*` auth; derived FTS5 `MemoryIndex`. | Empty repositories bootstrap deterministically; agent edits to `AGENTS.md`/`skills/**` are discarded on `sync_back`; merge conflicts push to `conflict/{agent_id}/{run_id}` without `--force`. |
| [Control Plane Proxy, Code Mode & Git Proxy (Port 3)](../SPEC.md#64-port-3-control-plane-proxy-srcsourdoughruntimegateway_httppy-codemodepy-git_proxypy-tokenspy) | Single per-instance ASGI server (`/v1/gateway/*`, `/mcp`, `/v1/llm/*`, `/v1/git/*`) authenticated by in-memory `ShiftTokenRegistry`. | Constant baseline prompt footprint via on-demand tool discovery; strictly one L7 egress rule for Plane 2; synchronous `401` revocation across RPC, MCP, LLM, and Git on `Pause`, timeout, retirement, or Control Plane restart. |

---

## 2. Core Company OS: Organization, Authority, Work & Custody

| Feature | Purpose & Boundary | Observable Outcome |
|---|---|---|
| [Found company](../company/systems/organization/found-company/intent.md) | Organization owns the durable `Company Charter`; governance mutations require explicit authorized commands. | One founded company retains a durable Charter; authorized amendments advance the effective revision. |
| [Staff work](../company/systems/organization/organize-work/intent.md) | Evaluate whether to execute, delegate, automate, hire, or defer; a role title confers no Grant. | A staffing decision records rationale and a bounded next action. |
| [Hire](../company/systems/organization/hire/intent.md) | Mint an `Agent` principal under a staffing Grant, bind its immutable profile, and provision `/desk`. | A distinct `Agent` accepts and completes its first shift strictly within granted scope. |
| [Offboard](../company/systems/organization/offboard/intent.md) | Revoke active `ShiftToken`s and `Grant`s while preserving custody and unresolved company obligations. | Obsolete runs are fenced immediately; duties, `/desk` history, and artifacts remain under company custody. |
| [Authorize](../company/systems/authority/authorize-actor/intent.md) | Authority owns principal bindings and single-grant RBAC (no combining permissions across separate grants). | Only authorized principals execute granted actions; cross-company, paused, or stale-fencing calls fail closed. |
| [Revoke](../company/systems/authority/revoke-access/intent.md) | Terminate future authority without erasing already-admitted external obligations. | Revoked Grants produce zero new mutations while in-flight effects retain an active reconciliation owner. |
| [Discover work](../company/systems/work/discover-work/intent.md) | Actor `Inbox` and `EventBus` wake employees; employee exercises judgment and records disposition. | Decisions or justified waits persist durably with armed follow-up `Timer`s. |
| [Resume work](../company/systems/work/resume-work/intent.md) | Control Plane restart fences expired leases (`fencing_token++`) and runs `reconcile_instance()`. | One current claimant resumes cleanly without Board Client intervention. |
| [Converse](../company/systems/work/conversations/intent.md) | Scoped `Channel` / `Message` stream (`channel.post` -> `message:posted`). | Delivery wakes addressed recipients without conferring Grants or transferring duty ownership. |
| [Handoff](../company/systems/work/collaborate/intent.md) | Explicit duty transfer distinct from messaging and asset sharing. | Original owner retains accountability until an eligible successor explicitly accepts. |
| [Company assets](../company/systems/resources/company-assets/intent.md) | Asset custody and `owner_epoch` CAS transfer distinct from private `/desk` visibility. | Authorized successors access shared `Artifact`s without exposing peer private `/desk` repositories. |
| [Provision resource](../company/systems/resources/provision-resource/intent.md) | Join authority, budget, and existing asset assignment without duplicating records. | Permitted Agents access scoped resources; denial or retirement revokes new access. |
| [External connection](../company/systems/connectors/connect-resource/intent.md) | Secret-less `Connector` adapters receiving one-shot `MaskedSecret` strictly during Boundary B dispatch. | Read-only sources never confer write authority; uncertain writes reconcile strictly by original idempotency identity. |

---

## 3. Core Company OS: Finance, Accounting & Operations

| Feature | Purpose & Boundary | Observable Outcome |
|---|---|---|
| [Budget](../company/systems/finance/capital-budget/intent.md) | Finance owns spending limits and atomic reservations, distinct from booked actuals. | Concurrent requests cannot double-spend available budget headroom. |
| [Treasury](../company/systems/finance/treasury/intent.md) | Forecast liquidity from commitments and ledger actuals without initiating transfers. | Projected shortfalls surface without double-counting obligations. |
| [General ledger](../company/systems/accounting/general-ledger/intent.md) | Double-entry corporate `journal` (`SUM(amount_minor) = 0` per `tx_id`). | Each economic source posts once cleanly; adjustments preserve full audit history. |
| [Accounting close](../company/systems/accounting/accounting-close/intent.md) | Reconcile corporate books independently against authoritative source evidence. | Discrepancies or missing sources block a falsely complete period close. |
| [Company change](../company/systems/operations/manage-change/intent.md) | Separate independent verification from authorized domain activation. | Verified company revisions activate under recorded lineage or remain safely inactive. |
| [Maintenance request](../company/systems/operations/request-maintenance/intent.md) | Track external product repair without delegating Control Plane authority externally. | Issue filing, release publication, local deployment, and defect retest retain distinct dispositions. |
| [Monitor company](../company/systems/operations/monitor-company/intent.md) | Detect and contain operational incidents without fabricating domain facts. | Affected scopes retain explicit owners, follow-ups, and evidence-backed closure. |
| [Restore company](../company/systems/operations/restore-company/intent.md) | Restore durable Control Plane state and verify repository commit alignment after store loss. | Verified restore fences obsolete writers and blocks dependent effects when source evidence is missing. |
| [Work timeline](../company/systems/operations/work-timeline/intent.md) | Read-only projection of authorized shift and event lineage. | Queries return `as_of_ns` projections with coverage indicators without triggering mutations or shifts. |

---

## 4. Employee / Agent Subsystem

| Feature | Purpose & Boundary | Observable Outcome |
|---|---|---|
| [Configure Agent](../employee/agent/configuration/intent.md) | Bind a new `Agent` to an immutable execution profile (`runtime`, `adapter`, `provider`, `model`, `SandboxRuntime` policy). | Restarts preserve the binding; changing profile fields produces a distinct `Agent` identity. |
| [Agent desk](../employee/agent/desk/intent.md) | Remote Git-backed personal `/desk` with Single-Writer shift discipline and explicit publication. | Shifts reopen committed `/desk` state cleanly and publish only explicitly selected artifacts. |
| [Runtime adapters](../employee/agent/harness/adapters/intent.md) | Thin CLI/HTTP protocol translators over `SandboxRuntime` and Control Plane Proxy. | Qualified adapters execute strictly for their bound `Agent`; unavailable or mismatched profiles fail closed. |
| [Agent execution](../employee/agent/harness/execute/intent.md) | 10-step Shift state machine enforcing token fencing, Code Mode / MCP mediation, and settlement. | Bounded shifts mediate all mutations through `CompanyGateway` and settle sessions, FTS5, and ledger atomically. |
| [Evaluate judgment](../employee/agent/learning/evaluate/intent.md) | Assess point-in-time decision quality rather than ex-post market luck. | Independent evaluations record available evidence, uncertainty, and observed choices. |
| [Improve methods](../employee/agent/learning/methods/intent.md) | Distill, benchmark, and adopt procedural changes within delegated audience Grants. | Tested revisions are promoted with rollback SHAs or rejected on held-out regression. |

---

## 5. Opt-In Trading Domain (`trading` `DomainPlugin`)

| Feature | Purpose & Boundary | Observable Outcome |
|---|---|---|
| [Market snapshot](../company/profiles/quant/investments/market-snapshot/intent.md) | Seal point-in-time observations with availability timestamps and missingness. | Retroactive corrections never contaminate earlier decision inputs. |
| [Research](../company/profiles/quant/investments/research/intent.md) | Conduct reproducible hypothesis testing without conferring trade authority. | Findings and negative results cite pinned inputs and full cost assumptions. |
| [Backtest](../company/profiles/quant/investments/backtest/replay/spec.md) | Replay pinned historical series under isolated simulated fill and cost models. | Pinned inputs reproduce deterministic metrics with explicit assumptions. |
| [Portfolio target](../company/profiles/quant/investments/portfolio-target/intent.md) | Represent target exposure separately from realized positions and reservations. | Target deltas reconcile existing holdings and in-flight orders accurately. |
| [Strategy program](../company/profiles/quant/investments/strategy/intent.md) | Register and activate deterministic strategy code under its own execution Grant. | Verified active revisions submit intents through identical risk admission and can be fenced independently. |
| [Paper account](../company/profiles/quant/trading/paper-account/intent.md) | Bind a scoped simulated account without granting external live authority. | Restarts rebind the same account with zero live venue reachability. |
| [Risk control](../company/profiles/quant/trading/board-control/intent.md) | Apply Board-authorized trading risk suspensions immediately. | New risk halts at the recorded revision while reconciliation of open obligations continues. |
| [Admit order](../company/profiles/quant/trading/admit-intent/intent.md) | Enforce risk limits and atomic headroom reservation prior to Boundary B dispatch. | Concurrent intents cannot oversubscribe headroom; retries preserve original order identity. |
| [Execution environment](../company/profiles/quant/trading/execution-environment/intent.md) | Enforce strict three-tier isolation (`agent_sandbox`, `company_paper`, Board-promoted `company_live`). | Tiers never commingle books; `company_live` promotion enforces `positions_copied = 0` and venue qualification. |
| [Live paper](../company/profiles/quant/trading/live-paper/intent.md) | Execute simulated orders against read-only current market feeds. | Live market reads operate without any reachable live order destination. |
| [Simulated venue](../company/profiles/quant/trading/simulated-venue/intent.md) | Provide an independently observable simulated order and fill record. | Committed fills survive abrupt Control Plane crashes for reconciliation verification. |
| [Cancel order](../company/profiles/quant/trading/cancel-order/intent.md) | Cancel remaining open quantity while awaiting full fill reconciliation. | Only proven unfilled reservations release after late fill coverage is verified. |
| [Recover order](../company/profiles/quant/trading/recover-order/intent.md) | Reconcile uncertain submissions strictly by original external order identity. | Confirmed fills post once; unknown states retain reservations and schedule follow-up checks. |
| [Qualify venue](../company/profiles/quant/trading/venue-qualification/intent.md) | Independently observe external testnet adapter behaviors before any live promotion. | Observed, unsupported, and unrun venue behaviors remain explicitly classified. |
| [Book fills](../company/profiles/quant/fund-books/book-fills/intent.md) | Post reconciled venue fills to trading subledger and corporate ledger exactly once. | Duplicate venue callbacks produce zero duplicate position or ledger mutations. |
| [Fund economics](../company/profiles/quant/fund-books/fund-economics/intent.md) | Combine trading P&L, corporate operating costs, valuation marks, and external cash flows. | Complete source coverage yields company-net return; missing sources explicitly report `unknown`. |
| [Decision trace](../company/profiles/quant/fund-books/decision-trace/intent.md) | Join decision lineage, fills, positions, and gaps read-only. | Readers inspect full as-of provenance without inducing side effects. |

---

## 6. Optional Board Client (`apps/client/` — Phase 3)

| Feature | Purpose & Boundary | Observable Outcome |
|---|---|---|
| [Client inspection](../client/inspect/intent.md) | Render authorized Core Company OS and dynamic `trading` projections without owning truth. | Closing the client leaves autonomous operations unaffected; reads emit zero commands. |
| [Client governance](../client/governance/intent.md) | Present Board approvals, risk controls, CEO dialogue, and read-only HR custody. | Board 1:1 messaging routes strictly to CEO; routine offboarding stays CEO-delegated. |
| [Client command](../client/commands/intent.md) | Submit explicit confirmed governance commands and `config.patch` mutations to the Control Plane. | Outbox distinguishes submitted, unknown, applied, and denied receipts across restarts. |
| [Control Plane API consumption](../client/control-plane/intent.md) | Consume versioned Control Plane projections, NDJSON event streams, `config.get`/`config.patch`, and `RepoStore` read APIs. | Enforcement remains strictly inside Plane 1 (`sourdough-server`); domain routes gate cleanly when plugins are absent. |
| [Client design system](../client/design-system/intent.md) | Bind UI components, layout grammar, and confirmation gates to `@openboa/yogurt` and `@ui-sdk/react`. | Visual rules remain isolated in `apps/client/` with zero backend coupling. |
