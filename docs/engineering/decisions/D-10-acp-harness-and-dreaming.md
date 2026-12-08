# D-10: Unified ACP Harness (`acpx --ttl 2`), Warm Sessions, Context VM & 3-Stage Dreaming

- **Status:** Active
- **Owning Page:** [Agent Harness & Memory](../../platform/agent-harness.md)

## Context & Forces
Building custom vendor-specific coding loops duplicates frontier agent harnesses and lags behind upstream improvements, while unbounded background daemons risk holding stale `ShiftToken`s or corrupting session state across tasks.

## Chosen Boundary
1. **Unified ACP Execution (`acpx --ttl 2 --format json --max-turns <N>`):** Drives ACP-compliant coding harnesses (`codex`, `claude`, `gemini`) through one explicit-`argv`, `no-stdin` adapter with zero `--mcp-config`, shift-end queue drain, and bounded 2-second TTL (preventing immortal socket daemons).
2. **Immutable `(adapter, provider)` Employee Identity:** Switching an employee's underlying provider requires `retire` + `hire`, preserving clean session/memory continuity.
3. **Durable Context VM & Boundary `ShiftReceipt`:** Manages `resume -> load -> fresh` warm sessions, clean rollover on context-window pressure or scope/taint/`done`/`cancelled` changes (persisted atomically in `<data_dir>/state/agents/<id>/scope_state.json`), 3-mode Steer (`follow_up`, `interrupt`, `emergency_pause`), and boundary-parsed NDJSON `ShiftReceipt`s.
4. **3-Stage Git-Native Dreaming (`agent/consolidation.py`):** `$0` idle skip, bounded `MEMORY.md` (`<= 200 lines / 16 KiB`), Redaction Gate, and `> 50%` anti-wipeout branch diversion.

## Rejected Alternatives
- **Bespoke In-House Tool Loop Per LLM Vendor:** High maintenance cost and poorer tool-use competence than native harnesses.
- **`acpx --ttl 0` Permanent Daemons:** Retains revoked tokens and leaks state across unrelated shifts.
- **Vector Database Memory Mirror:** Adds external stateful infrastructure when Git-native Markdown + native filesystem search already preserves versioned auditability.

## Accepted Trade-Offs
- Warm session continuity relies on `acpx` session storage inside the sandbox container; cross-rollover continuity uses 4-section anchored iterative compression (`Intent`, `Artifact & File Trail`, `Decisions & Constraints`, `Next Steps`) bounded within `context_vm.py` alongside two-phase monotonic `Deadline` enforcement and `(instance_id, run_token)` orphan reconciliation (see [D-13](D-13-delivery-budget-and-retry.md)).

## Reconsideration Trigger
Emergence of a superior open agent-harness protocol superseding ACP, or non-coding specialist runtimes requiring an additional `AgentAdapter` implementation.
