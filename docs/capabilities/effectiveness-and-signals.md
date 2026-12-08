# Effectiveness & Signals

**Purpose:** Measure whether an autonomous organization is actually converting budget and compute into verified, durable outcomes—and convert recurring operational friction into institutional learning and structural fixes rather than silent token burn.

---

## Implemented Baseline (`main`)

### 1. Execution Scorecard (`company.scorecard`)

`company.scorecard` (`src/sourdough/company/scorecard.py`) computes read-only operational metrics for the company or a single employee over a configurable lookback window (`days`, default `7`):

- **Shift Throughput & Health:** Total shifts, completed vs. failed shifts, `no_op` shift ratio (computed from permanent shift-wide `_ShiftActionRecorder` counters independent of the 128-entry trace ring buffer), and median/p90 shift duration.
- **AI Compute Cost & Token Volume:** Total settled USD minor units and input/output/cached tokens from `usage_records`.
- **Collaboration & Governance Friction:** Policy denial counts from `audit_log`, review feedback counts, escalations, and elicitation turnaround.
- **Work Completion & Outcomes:** Completed work items and `outcome_status` counts (`none`, `pending`, `exceeded`, `met`, `missed`, `mixed`).
- **Explicit Coverage Reporting (`foundation/coverage.py`):** Every bounded scorecard query reports epistemic coverage via `CoverageAccumulator` (`complete` / `partial` / `unknown`, with `0` observations finalizing to `unknown`) so query limits never masquerade as complete counts.

### 2. Three-Stage Adaptive Memory Consolidation (Dreaming)

`agent/consolidation.py` and `company/dispatch_consolidation.py` close the per-employee learning loop:

- **Idle `$0` Skip:** Scheduled `memory.consolidation_due` shifts skip immediately with zero LLM spend if the employee had no new activity since the last consolidation cursor.
- **Adaptive Triggering:** Elevated failure or outcome-miss signals can trigger consolidation earlier than the standing timer cadence.
- **Three Stages:**
  1. Distill recent `AgentStateDir` session digests into concise institutional notes under `/repo/agents/<id>/memory/`.
  2. Promote durable procedures into `/repo/agents/<id>/MEMORY.md` (`<= 200 lines / 16 KiB`) or reusable `.agents/skills/<name>/SKILL.md`.
  3. Enforce secret scrubbing (`Redaction Gate`) and anti-wipeout protection (`> 50%` deletion diverts automatically to a `consolidation-review/<id>/<shift>` branch instead of `main`), then reset the warm session.

---

## Target Evolution (Proposed RFCs)

- Full **Company Effectiveness v2** (Cycle Time, Autonomy Ratio, Cost per Verified Outcome, Deliverable Shelf Life, 8 domain-neutral **Company Intents**, `shift_id`-union anti-double-counting attribution, and `outcome.attribution` rollups) plus **Qualitative Friction & Delight Signals** (anomalous-shift classification and automated `operational_signals` -> remediation `WorkItem` clustering) are specified in **[RFC 04: Validation, Governance, Readiness & Signals](../engineering/rfcs/04-validation-governance-readiness-and-signals.md)**.
