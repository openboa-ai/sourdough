# Observe all company and trading flows

Document Class: **Normative Change Specification** · Responsible Component: Board Client

[Feature intent](../intent.md) · [Client architecture](../../architecture.md) · [Client screens and navigation](../screens/spec.md) · [Trading Desk & Strategies](../investment-panel/spec.md) · [Agents & Activity](../office-floor-map/spec.md) · [Company Messages](../../governance/ceo-direct-line/spec.md) · [System map](../../../README.md) · [Development lifecycle](../../../engineering/lifecycle.md)

## Boundary and dependencies

Map all thirteen Sourdough operational flows (`01`–`13`) plus Core/Trading domain separation onto the `17` canonical Modular IA routes, Core Company OS vs `trading` `DomainPlugin` backend owners, the `14` implemented projection endpoints (`15` contract revisions), the `12` supported `POST /v1/commands` operations (`8` Core + `4` Trading plugin), `audit_event` + `notify_commit()` streams, Desk and blindness opacity rules, and honest `Unavailable` / `Missing` states.

Input contracts: [Base presentation](../present/spec.md) · [Trading Desk & Strategies](../investment-panel/spec.md) · [Agents & Activity](../office-floor-map/spec.md) · [Client screens and navigation](../screens/spec.md) · [Work packages](../../../engineering/work-packages.md). These are public service contracts, not imports of service implementations.

## Design decision and review

### 1. Live event streaming and projection refresh contract

- **Transport**: The client consumes `GET /v1/events?after_seq=<n>&limit=100&wait_ms=5000` (`application/x-ndjson`, 7-field redacted envelopes `{event_seq, company_id, domain, entity_type, entity_id, event_type, recorded_at_ns}`) via `fetch()` streaming (never `EventSource`), paired with conditional `GET /v1/projections/{name}` using `If-None-Match` (`ETag`) and `X-Sourdough-Event-Seq` for tear-free snapshot alignment.
- **Unified Control Plane wakeups**: The Control Plane (`sourdough-server`) coordinates Core Company OS, Shift Orchestration, and read projections under one `WriterLease`, invoking `notify_commit()` after every committed transaction so `/v1/events` pushes updates immediately across both Core Company OS and Trading domain mutations. Offline evaluation trials remain in a physically separate read-only evaluator SQLite store surfaced via `/v1/projections/system-evals`.

### 2. Complete observability matrix (Modular IA: Core OS + Dynamic Trading)

| Flow | Title | Canonical Modular IA Route(s) | Authoritative Backend Source | Projection & Command Surface | Live Events, Lineage, Opacity & Honesty Rules |
| --- | --- | --- | --- | --- | --- |
| **01** | Company founding | `/bootstrap`, `/agents`, `/messages`, `/audit` | `core.sql` (`principal`, `role`, `grant`, `artifact`), `company/access.py` | `GET /v1/meta`, `messages-v1`, `system-audit-v1`, `register_owner`, `send_ceo_message` | Core-only store installs `'core'` only (`/` -> `/agents`). Opacity: owner secrets stay outside DOM/logs; non-CEO 1:1 chat absent. |
| **02** | First Agent shift | `/agents`, `/agents/:agentId` (`Work Activity`), `/audit` | `company/inbox.py`, `agent/runner.py`, `runtime/repos/` (`/desk`), `agent/desk.py` (`AgentStateDir`) | `work-timeline` (`v1`/`v2`), `agents-graph-v1`, `agent-detail-v1` | Lineage: `Inbox -> Shift -> gateway_call`. **Desk privacy:** private `/desk` contents are never exposed without explicit RBAC authorization. |
| **03** | Trading order & books | `/` / `/trading/live`, `/trading/paper`, `/finance` | `trading` `DomainPlugin` schema (`trading_book_*`), `company/ledger.py` (`journal`) | `trading-desk-v1` (`?environment=live\|paper`), `finance-v1` (domain-gated) | Event: `domain="trading"` order/fill/fee events. Composite `(binding_id, environment)` FK isolates tiers. |
| **04** | Causal order trace & agent sandbox | `/orders/:orderId`, `/agents/:agentId` (`Trading Sandbox`) | `trading` `DomainPlugin` projections, `trading_book_{order,fill,position}`, `inbox`, `gateway_call` outbox | `order-trace-v1`, `agent-detail-v1`, `agents-graph-v1` | Missing nodes render `"Unavailable"`; `order-trace-v1` emits environment-aware `back_link` (`/trading/live`, `/trading/paper`, `/agents/:actor_id`). |
| **05** | Continuing operation & reconciliation | `/agents/:agentId`, `/audit`, `/trading/paper` | `inbox`, `timer`, `event`, `gateway_call` outbox, `Startup Reconciliation` | `work-timeline` (`v1`/`v2`), `agent-detail-v1`, `system-audit-v1`, `interrupt_run`, `cancel_work` | Honesty: `due_at_ns === null` renders `"Not scheduled"`; transient disconnect preserves Data State behind stale banner. |
| **06** | Hired-Agent continuity | `/approvals` (`:questionId`), `/reports`, `/agents` | `principal`, `role`, `grant`, `approval`, remote `/desk` provisioning | `approvals-v1`, `org-v1`, `agents-graph-v1`, `submit_decision_answer` | Honesty: approval `application_status` stays separate from employee onboarding completion state. |
| **07** | 3-Tier execution environments & live promotion | `/trading/live`, `/trading/paper`, `/approvals`, `/audit?tab=daemon` | `trading` `DomainPlugin` 3-tier isolation, venue qualification receipts, `IndependentProcessGuard` | `trading-desk-v1`, `approvals-v1`, `system-safety-v1`, `promote_execution_environment`, `demote_live_environment` | 3-tier isolation (`agent_sandbox`, `company_paper`, Board-gated `company_live`); `positions_copied = 0`; `promote_live` & `Shadow Benchmark`. |
| **08** | Initial company-net return | `/` / `/trading/live`, `/trading/paper`, `/finance` | `trading` `DomainPlugin` economics & `company/ledger.py` (`journal`) | `trading-desk-v1` (`kpis`, `pnl_reconciliation_bridge`), `finance-v1` (`retained_statements`, `funding_settlements`) | **Two-Layer P&L**: missing cost or funding coverage renders `"Unavailable"` / `"No reading"`, never `$0.00`; `PortfolioChart` frames on `0%`/`$0` baseline with `null`-gap breaks. |
| **09** | Candidate comparison & strategies | `/trading/strategies` | `trading` `DomainPlugin` strategy releases & paired trials | `strategies-v1`, `activate_strategy_release`, `rollback_strategy_deployment` | `INCONCLUSIVE`/`REJECT` block activation; non-self-activation; forward rollback preserves open `trading_book_*` rows and costs. |
| **10** | Employee lifecycle & custody | `/agents`, `/agents/:agentId`, `/messages`, `/reports` | `company/interactions.py` (`channel`, `message`, `artifact`), `company/access.py` | `agents-graph-v1`, `agent-detail-v1`, `messages-v1`, `org-v1` (`delegated_hr_custody`) | Opacity: private `/desk` files remain protected; internal channels read-only (`"Discussion only"`); `/reports` displays `"Managed by CEO · Board view is read-only"` with zero Board `retire_employee` writes. |
| **11** | Client, controls & restore | `/controls`, `/backups`, `/trading/*`, `/orders/:orderId` | `company/control_plane/`, `company/access.py` (`pause`), trading risk guard (`15s` quote check), checkpoint/restore | `restrictions-v1`, `system-safety-v1`, `pause_company`, `resume_company`, `cut_checkpoint` | Scoped `Pause` (`execution:*` gated on `"trading"`, `<= 15s` quote cut on resume); `cancel != flat`; 5-step **"Safe Custody Hold"** on `/backups`. |
| **12** | Company changes & review tools | `/audit?tab=evals` | 3-stage pre-commit gate (`pass^3`), lineage DAG quarantine rollback | `system-evals-v1` | Self-evaluation blocked; `blast_radius_descendants` DAG preview metadata surfaced read-only in `/audit?tab=evals`. |
| **13** | Judgment & offline learning | `/audit?tab=evals` | Physically isolated evaluator SQLite store (`BlindedTrial`, `(AB, BA)` swap, RSI transfer) | `system-evals-v1` (`qualifications`, `activations`, `offline_evaluator`) | Physically isolated evaluator SQLite DB; `BlindedTrial` strips treatment identifiers; `(AB, BA)` mismatch recorded as `tie_noise`; sealed suite definitions remain immutable. |

### 3. 3-tier execution boundary & Core-only isolation

All trading observability and operator controls across Flows `03`, `04`, `07`, `08`, `09`, and `11` are isolated inside `TradingDomainPlugin` (`domainKey: "trading"`):
- **Core-only stores (`installed_domains = {'core'}`):** `/trading/*` and `/orders/:orderId` are unmounted, `/` redirects to `/agents`, Trading projections return `404`, and Trading commands / `execution:*` restrictions return `422`.
- **Trading-enabled stores (`installed_domains = {'core', 'trading'}`):** trading execution-tier bindings + `trading_book_*` isolate `agent_sandbox`, `paper`, and Board-promoted `live` via composite `(binding_id, environment)` foreign keys with `positions_copied = 0`.

## Functional and quality requirements

- **FR.** Map every flow `01`–`13` to the `17` canonical Modular IA routes, Core vs `trading` `DomainPlugin` owners, `14` implemented projection endpoints (`15` contract revisions), `12` implemented commands, `audit_event` streams, opacity rules, and missing-data representations.
- **NFR.** Keep offline evaluator data physically isolated from operational `StateStore` databases, enforce private `/desk` draft opacity across all agent/org views, exclude Board `retire_employee` writes, and gate all Trading projections/commands cleanly on `"trading"`.

## Acceptance and independent evidence

| Case | Setup, action and expected observation |
| --- | --- |
| Full-flow coverage | Audit all 13 rows of the matrix against `docs/engineering/work-packages.md`, `src/sourdough/company/control_plane/`, `src/sourdough/external/domains/`, and `apps/client/src/`. Confirm zero unassigned flows and zero stale legacy route or table names. |
| Opacity, blindness & delegated HR | Inspect `/agents`, `/agents/:id`, `/reports`, and `/audit?tab=evals` during active Desk drafts, CEO-executed retirement, and offline evaluations. Confirm zero draft body leakage, zero Board `retire_employee` write paths, and zero `arm`/`slot_id`/`run_id` leakage. |
| Core-only vs Trading 3-tier boundary | Verify core-only stores return `404`/`422` on Trading projections/commands and land on `/agents`, while Trading stores isolate `agent_sandbox`, `paper`, and `live` across `trading-desk-v1`, `order-trace-v1`, and `agent-detail-v1`. |

**Oracle:** Cross-verify projection payloads, `/v1/events` stream records, and rendered screens against [Client screens and navigation](../screens/spec.md) and [Usage scenarios](../../scenarios.md).

## Operations and change review

Any new flow projection or command added to Core Company OS or a `DomainPlugin` MUST update the matrix above alongside [Meta and authorized read projections](../../control-plane/projections/spec.md) and [Event stream, runtime wakeups, and typed commands](../../control-plane/commands-and-events/spec.md).
