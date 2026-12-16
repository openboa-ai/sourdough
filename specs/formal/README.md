# Formal Protocol Specifications (`specs/formal/`)

Single-source, machine-checked protocol specifications for Sourdough's Tier-3 high-consequence state machines (`PRINCIPLES.md` #7 and the 2-of-4 Formal Model Gate).

## Architecture (Single Source of Truth — Design + Live Code Locked Together)

Each protocol has **one** authoritative statically typed **Quint** model (`specs/formal/<protocol>.qnt`) and **zero** committed static trace fixtures:

1. **Design Verification:** `scripts/verify_formal.py` runs Quint's Rust evaluator (`--seed=42`, `50,000` simulation traces) to typecheck the model, verify every safety invariant, prove reachability of every corner-case milestone `--observation`, and confirm every deliberate broken mutant (`--step=<mutant>`) fails strictly with `error: Invariant violated`.
2. **Live Code Verification (Zero Stale-Trace Drift):** Immediately after the spec passes, `scripts/verify_formal.py` exports deterministic random and milestone ITF traces from the live `*.qnt` file into an ephemeral temp directory and replays every step against Sourdough's real SQLite WAL / Git / service runtime via `pytest -m formal_mbt` (enforcing `0` skipped tests). Changing either the design (`*.qnt`) or the implementation (`src/sourdough/**`) without keeping the other in sync breaks the pipeline immediately.

## Specifications

| Protocol | Live Implementation | Single-Source Quint Spec | Live MBT Harness |
|---|---|---|---|
| **OutboundGateway** (financial reservation, cross-month rollover, `UNKNOWN` circuit stop, `0ms` Pause, crash recovery, founder reconciliation) | `src/sourdough/company/outbound.py`, `src/sourdough/company/proposals.py` | `outbound_gateway.qnt` | `tests/company/test_outbound_formal_mbt.py` |
| **MergeGate** (3-phase SQLite + bare Git publish, `expected_update_seq` freshness, `gated_merge` SHA pinning, `start == recover` convergence, `0ms` Pause barrier, idempotent 1-click `[Undo]`) | `src/sourdough/company/merge_gate.py`, `src/sourdough/company/proposals.py`, `src/sourdough/company/scheduler.py` | `merge_gate.qnt` | `tests/company/test_merge_gate_formal_mbt.py` |
| **CommonsQuota** (shared connector window cap, per-agent fairness cap, P1 emergency capacity reservation, window rollover, idempotent retry & failure non-refund conservation, founder override accounting) | `src/sourdough/domain/policy.py`, `src/sourdough/company/outbound.py`, `src/sourdough/company/proposals.py` | `commons_quota.qnt` | `tests/company/test_commons_quota_formal_mbt.py` |
| **TaskClaim** (active `claim_key` deduplication, non-ancestor `owned_paths` prefix disjointness, parent-to-child sub-lease delegation, `MergeGate` scope & foreign-lease protection, terminal auto-release) | `src/sourdough/domain/policy.py`, `src/sourdough/company/tasks.py`, `src/sourdough/company/merge_gate.py` | `task_claim.qnt` | `tests/company/test_task_claim_formal_mbt.py` |

## Running Locally

```bash
# Run formal design verification + ephemeral ITF export + live MBT
python scripts/verify_formal.py --all

# Also included in full local pre-flight verification
python scripts/verify.py --all
```
