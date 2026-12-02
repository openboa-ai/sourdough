# Three-Tier Trading Execution Boundary

Document Class: **Normative Change Specification (v2)** · Conventions: RFC 2119 · Responsible Component: `Trading DomainPlugin & Control Plane Boundary`

[Feature Intent](../intent.md) · [System Specification (`SPEC.md §5, ADR-01`)](../../../SPEC.md) · [Projections](../projections/spec.md) · [Commands & Events](../commands-and-events/spec.md) · [Development Lifecycle](../../../engineering/lifecycle.md)

---

## 1. Objective & Architectural Rationale
- **Objective:** Guarantee that Core Company OS operates with zero trading dependencies while enforcing kernel-level schema and API isolation across all three Trading execution tiers (`agent_sandbox`, `company_paper`, and Board-promoted `company_live`).
- **Forces & Rejected Alternatives:** Embedding trading tables or routes directly inside Core Company OS breaks industry neutrality and risks exposing paper/live order endpoints on non-trading instances. Allowing `company_paper` and `company_live` to share mutable book rows or copy positions during live promotion risks cross-tier capital contamination and unverified exposure.
- **Decision:** Keep Core Company OS strictly scoped to **16 `STRICT` Core tables** (`src/sourdough/foundation/storage/core.sql`) and mount Trading strictly as an opt-in declarative `DomainPlugin` (`installed_domains` includes `"trading"`). Enforce composite `(binding_id, environment)` foreign keys across `agent_sandbox`, `paper`, and `live` books, fail closed (`404` projections / `422` commands) on core-only instances, require `positions_copied = 0` plus venue qualification and explicit Board promotion for `company_live`, and preserve server-side `<= 15s` quote-freshness and `cancel != flat` invariants.
- **Consequences & Trade-Offs:** Core-only instances remain clean and decoupled; paper, sandbox, and live capital cannot commingle at either the SQLite or Control Plane API layer.

---

## 2. Normative Requirements

### 2.1 Core-Only Exclusion & Fail-Closed Domain Gating
- `REQ-TRD-BND-01`: Founding a company installs Core Company OS exclusively (`16` `STRICT` tables in `core.sql`). Core Python modules MUST contain zero Trading imports, zero Trading table queries, and zero trading assumptions.
- `REQ-TRD-BND-02`: When `"trading"` is absent from `active_domains`, the Control Plane (`sourdough-server`) MUST omit Trading projections and commands from `GET /v1/meta`, return `404` on `/v1/projections/trading-desk`, `/v1/projections/orders/*`, and `/v1/projections/strategies`, and reject Trading commands and `execution:*` risk controls with `422`.

### 2.2 Three-Tier Isolation Matrix

| Execution Tier | `tier` | `environment` | Normative Isolation Invariant |
|---|---|---|---|
| **Tier 1 · Agent Sandbox** | `agent_sandbox` | `agent_sandbox` | Per-Agent virtual sandbox scoped to `owner_agent_id`; surfaced strictly under `/agents/:agentId` (`Trading Sandbox` tab) and `order-trace-v1`; zero writes to company paper/live books or corporate ledger trading postings. |
| **Tier 2 · Company Paper** | `company_paper` | `paper` | Supports `N >= 1` concurrent company paper books (`active`, `nominated`, `shadow`, `retired`) backed by isolated simulated or deterministic replay venues. |
| **Tier 3 · Company Live** | `company_live` | `live` | At most one `active` `company_live` binding per company; activates ONLY via fail-closed Board promotion requiring passing venue qualification receipt, soak evidence, zero open orders or unresolved external actions, and `positions_copied = 0`. |

- `REQ-TRD-BND-03`: Every order, fill, position, and valuation row MUST enforce composite `(binding_id, environment)` foreign-key integrity at the `StateStore` level so cross-tier inserts fail closed.
- `REQ-TRD-BND-04`: Venue journals MUST remain physically independent from `company.sqlite` (`IndependentProcessGuard`, exclusive `sender_lease` lock). Resuming `execution:live` risk suspensions MUST verify zero open orders, zero unresolved external actions, and `<= 15s` quote freshness inside an atomic write transaction.
- `REQ-TRD-BND-05`: Partial-fill cancellations MUST release only proven unfilled reservations (`cancel != flat`), preserving remaining open position quantity; missing cost or close data MUST serialize as `null` (`"Unavailable"`), never `$0.00`.

---

## 3. Falsifiable Acceptance Criteria

| Case | Setup, Action & Expected Verification Oracle |
|---|---|
| **Core-Only Exclusion** | Query `/v1/projections/trading-desk?environment=live` or submit Trading commands on an instance with `installed_domains = {'core'}`. Verify `404` / `422` prior to any domain table access. |
| **Composite Tier Isolation** | Attempt to insert a `paper` order against a `live` or `agent_sandbox` `binding_id`. Verify `StateStore` foreign-key rejection. |
| **Zero-Position-Copy Promotion** | Promote a qualified `company_paper` book to `company_live`. Verify `positions_copied == 0`, live book opens flat at `0.0%`, and source paper book transitions cleanly to `shadow` or `retired`. |
| **`15s` Freshness Cut** | Attempt `resume_company` on `execution:live` with an open order, unresolved external action, or `> 15s` stale quote. Verify fail-closed refusal preserving the active suspension. |

**Independent Oracle:** Inspect Core `core.sql`, declarative `trading` `DomainPlugin` schema and risk enforcement tests, and Control Plane API `404`/`422` contract assertions.
