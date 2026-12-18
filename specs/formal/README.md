# Formal Protocol Specifications (`specs/formal/`)

Single-source, machine-checked protocol specifications covering every high-consequence concurrent, crash-recoverable, financial, and containment state machine across Sourdough (`PRINCIPLES.md` #7 and the 2-of-4 Formal Model Gate).

## Architecture (Single Source of Truth — Design + Live Code Locked Together)

Each protocol has **one** authoritative statically typed **Quint** model (`specs/formal/<protocol>.qnt`) and **zero** committed static trace fixtures:

1. **Design Verification:** `scripts/verify_formal.py` runs Quint's Rust evaluator (`--seed=42`, `50,000` simulation traces per model = `200,000` total) to typecheck every model, verify every safety invariant, prove reachability of all `41` corner-case milestone `--observation` predicates, and confirm all `16` deliberate broken negative mutants (`--step=<mutant>`) fail strictly with `error: Invariant violated`.
2. **Live Code Verification (Zero Stale-Trace Drift):** Immediately after the design specs pass, `scripts/verify_formal.py --all` exports deterministic random and milestone ITF traces from the live `*.qnt` files into an ephemeral temp directory and replays every step against Sourdough's real SQLite WAL / Git / service runtime via `pytest -m formal_mbt` (enforcing `0` skipped tests).

## Four Canonical System Protocol Specifications

| Protocol | Covered System Surface & Verified Invariants | Single-Source Quint Spec | Live MBT Harness |
|---|---|---|---|
| **WorkQueue** | Unified 9-state `Work`, `partition_key = 1`, per-agent & global concurrency caps, `open -> claim`, raw-body HMAC + `±5m` replay webhook rejection, 4-step `Signal` routing & `Signal-Before-Wait` + idempotent `external_event_id`, `Trigger` precheck exit `1` skip vs `>= 2` circuit breaker, `depends_on` failure immediate wake, cascading cancel, `max_tree_cost_micros`, `lease_until` crash recovery, `0ms` Pause | `work_queue.qnt` (`13` obs, `5` mutants) | `tests/formal_mbt/test_work_queue_mbt.py` |
| **VerificationGate** | Dual-Plane `Workspaces` (`company` + `attached_git`), multi-`Changeset` (`0..N` per `Work`) via Worker Plane Git Smart-HTTP, server-enforced `submitted_update_seq` freshness (`stale_context`), 3-step CAS merge & crash convergence, clean-room `audit` (capability-scoped `read`-only external checks, write denial, SHA-pinned auto-convergence, bounded `3` rounds), Tier-2 `Proposal` `payload_sha256` pinning & stale-SHA refusal, natural `exit 0` completion, idempotent per-`Changeset` `[Undo]`, `0ms` Pause | `verification_gate.qnt` (`11` obs, `3` mutants) | `tests/formal_mbt/test_verification_gate_mbt.py` |
| **ExternalGateway** | `read` vs `external_write`/`financial` separation (`read` timeout retries cleanly without `unknown` or founder deadlock), MCP `pinned_tools_sha256` rug-pull fail-closed drift detection + re-pin recovery, Query-First deterministic read reconciliation before founder `Proposal`, cross-month exact integer budget conservation, write circuit breaker, idempotent retries, `0ms` Pause, crash recovery | `external_gateway.qnt` (`9` obs, `4` mutants) | `tests/formal_mbt/test_external_gateway_mbt.py` |
| **RuntimeContainment** | `SandboxProvider -> SandboxProcess` parallel lifecycle, ephemeral `mcp_token` / `llm_proxy_token` `0ms` revocation on exit/kill/pause/crash, `Secret` scope separation (`connector` vs `llm_provider`), drain-safe `SecretScrubber` retention across rotation, lossless raw token preservation (`unpriced_tokens` vs `unknown_killed`, never synthetic `$0`), `start == recover` orphan sandbox reaping | `runtime_containment.qnt` (`8` obs, `4` mutants) | `tests/formal_mbt/test_runtime_containment_mbt.py` |

## Running Locally

```sh
# Run all 4 Quint formal design checks (200,000 samples, 41 observations, 16 mutants)
python scripts/verify_formal.py --quint-only

# Run formal design verification + ephemeral ITF export + live MBT
python scripts/verify_formal.py --all
```
