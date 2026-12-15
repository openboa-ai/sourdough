# Formal Protocol Specifications (`specs/formal/`)

Lightweight, machine-checked protocol specifications for Sourdough's Tier-3 high-consequence state machines (Principle #7 in `PRINCIPLES.md` and the 2-of-4 Formal Model Gate).

Each specification pairs:
1. **Pure TLA+ (`*.tla` + `*.cfg` + deliberate negative mutants)** — exhaustive small-scope BFS via `TLC` with `-coverage 1` (zero dead actions) and strict invariant-violation checks (`exit=12`) on broken mutants.
2. **Quint (`*.qnt`)** — statically typed sibling spec with `>= 10,000` Rust simulation traces, explicit milestone reachability `--observation` predicates, negative mutant steps, and **ITF JSON trace export** replayed directly against Sourdough's live Python core in `pytest`.

## Specifications

| Protocol | Live Implementation | TLA+ Spec | Quint Spec | Live MBT Harness |
|---|---|---|---|---|
| **OutboundGateway** (financial reservation, cross-month rollover, `UNKNOWN` circuit stop, `0ms` Pause, crash recovery, founder reconciliation) | `src/sourdough/company/outbound.py`, `src/sourdough/company/proposals.py` | `OutboundGateway.tla` | `outbound_gateway.qnt` | `tests/company/test_outbound_formal_mbt.py` |

## Running Verification Locally

```bash
python3 scripts/verify_formal.py --all
```
