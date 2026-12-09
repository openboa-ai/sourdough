# Company Model

Sourdough models an autonomous organization using real corporate ownership boundaries paired with standard AI-agent execution mechanisms.

## Organizational Entities

| Entity | Authority & Ownership | Key Invariants |
|---|---|---|
| **Company** | Institutional owner of `/repo/CHARTER.md`, operational guardrails (`config.json`), shared `/repo` assets, double-entry General Ledger books, and external connector obligations. | `1 Instance = 1 Company = 1 Repo`. Company assets always outlive individual employees. |
| **Board** | Human governance authority declared in `config.json` (`company.admin_ids`, actor identity `board:<id>`). Sets founding purpose, grants top-level boundaries, approves protected changes, and holds the `Operational Pause` kill switch. | Never stored in the AI `agents` table; interacts strictly over `:8080` Admin API, `sourdough` CLI, or optional Board Client. |
| **Employee (`Agent`)** | Persistent AI worker persisted in `agents` with immutable `(adapter, provider)` identity, Control-Plane-governed `mission`, dynamic `PolicyBinding` grants/boundaries, private `/repo/agents/<id>/` Desk, and isolated Plane 1 `AgentStateDir`. | No fixed role enums in Core. Switching providers requires `retire` + `hire` rather than mutating provider identity in place. |
| **Charter (`/repo/CHARTER.md`)** | Git-versioned mandate governing institutional purpose, non-negotiable constraints, and strategic objectives. | Protected path: mutable only via work branch + Board-approved `company.publish`, never via informal messages or direct `main` push. |
| **WorkItem & Outcome** | Unified unit of company work (`initiative` or `work`) tracked in an 8-state DAG (`triage`, `open`, `blocked`, `in_progress`, `needs_input`, `in_review`, `done`, `cancelled`) with typed `WorkEntry` records and post-completion `WorkOutcome` feedback. | A message or comment never confers authority or assigns work; authoritative state transitions govern execution. |
| **Connector** | Runtime-registered external system (GitHub, Remote MCP server, HTTP/Webhook service, or typed plugin) governed by explicit `ledger_authority` (`none`/`simulated`/`authoritative`), per-action `effect_class` + company `external_effect_policy`, and structured `target_binding` with isolated credentials and transactional outbox. | Never injects vertical tables into Core DB; non-`authoritative` connectors are mathematically isolated from Corporate Finance Ledger postings. |

## Separation of Duties & Non-Escalating Authority

- **Independent Review Before Merge:** Shared repository changes (`company/**`, root `AGENTS.md`, root `.agents/skills/**`) require a work branch (`work/<id>/<slug>`), an independent reviewer (`reviewer_id != assignee_id`), and Plane 1 branch verification (`company.publish`).
- **Protected Paths:** Paths declared in `.sourdough/protected_paths.json` (plus mandatory defaults `CHARTER.md`, `.sourdough/checks.json`, `.sourdough/protected_paths.json`) require explicit Board authority to merge.
- **No Self-Escalation:** Every employee's delegated grants are intersected against their `Permissions Boundary` and company-wide `denied_actions`. An employee can never grant a subordinate any action, resource scope, or `authoritative` ledger-authority connector access they do not themselves hold.

## Founding Starter Kit (`templates/founding/`)

Running `sourdough init` (`POST /v1/admin/bootstrap`) idempotently initializes a domain-neutral starting organization with zero vertical assumptions:

- **Starter Agents:** A configurable executive lead (default `ceo`, `company.executive_agent_id`) and a `finance` specialist, both provisioned with separated standing policies and `Permissions Boundary` ceilings (`authoritative` ledger connectors and high-impact `external_effect_policy` dispositions remain Board-gated by default).
- **Starter Repository Files:** `/repo/CHARTER.md`, root `AGENTS.md`, `.sourdough/checks.json`, per-agent starter `AGENTS.md` and `MEMORY.md`, and six domain-neutral shared skills under `.agents/skills/`:
  - `work-execution-protocol` — Standard work pickup, branch workflow, review, and outcome recording.
  - `code-mode-batching` — Using `sourdough_client` inside Plane 2 for multi-call batching and analysis.
  - `financial-reconciliation` — Three-bucket reconciliation against double-entry books.
  - `org-architecture` — Designing teams, non-escalating policies, and delegation scopes.
  - `org-retro` — Post-outcome retrospectives and systemic process improvements.
  - `proactive-operations` — Routine check-ins, timers, and subscription-driven operations.
- **Universal Two-Rhythm Schedule:** Every hired employee receives two default recurring timers—`work-checkin` (picking up due work/reviews) and `dreaming` (scheduled memory consolidation, skipping cleanly at `$0` when idle).

## Related Pages

- [Glossary & Naming Canon](glossary.md)
- [Charter & Employee Desks](../extend/charter-and-desks.md)
- [Governance & Policy](../security/governance-and-policy.md)
