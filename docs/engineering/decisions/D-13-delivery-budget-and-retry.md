# D-13: Non-Refusing `:8000` Delivery Budget, 4-Way `retry_class`, `O(1)` Prompt & Two-Phase Deadlines

- **Status:** Active
- **Owning Page:** [Tools & Gateway](../../platform/tools-and-gateway.md)

## Context & Forces
As companies attach dozens of external connectors and run long autonomous shifts, four scaling failures emerge at the Plane 1 / Plane 2 boundary:
1. Destructive `24 KiB` connector truncation discards operational data irreversibly while unbounded Core responses hit `4 MiB` hard client refusals.
2. Binary `retryable: bool` misclassifies optimistic concurrency conflicts (`VERSION_CONFLICT`) and drifts between server `errors.py` and `sdk/client.py`, while connector error payloads lack top-level `untrusted_external` provenance.
3. Listing every `connector.<name>.<tool>` inside Layer 1 system prompts causes `O(N x M)` prompt bloat and invalidates KV prompt caches whenever connectors change.
4. Stacked per-step shutdown timeouts without a shared monotonic budget allow cleanup overruns and silently swallow `sandbox.release()` failures, risking orphaned containers.

## Chosen Boundary
1. **Non-Refusing `:8000` Delivery Budget (`32 KiB`, `company/delivery.py`) & Core Table `#21: artifacts`:**
   - Every `:8000` action response is measured in exact UTF-8 JSON bytes. Responses exceeding `32 KiB` (`DEFAULT_DELIVERY_BUDGET_BYTES`) are scrubbed via `foundation/scrubbing.py`, persisted into content-addressed `0o600` blobs under `<data_dir>/artifacts/<sha256[:2]>/<sha256>` (`16 MiB` per-file cap, `256 MiB` company quota with automatic expired-spill sweeping, `O_NOFOLLOW` reads, 7-day TTL sweep, excluded from portable exports), indexed in Core table `artifacts` (`kind='delivery_spill'`), and replaced inline with a bounded preview plus `delivery: {budget_bytes, complete_bytes, artifact_id, sha256, overflow_recovery, next}`. If quota remains exhausted after sweeping expired spills, delivery degrades non-refusingly with `spill_unavailable: true` instead of failing a committed response.
   - `overflow_recovery` is `"committed"` for effectively mutating actions (`descriptor.mutating`, not `dry_run`, and not read-only via `is_read_only_fn`) so employees never re-invoke already-committed writes, and `"retained"` for read-only actions.
   - Built-in read-only action **`artifact.read`** pages retained artifacts with `max_bytes` clamped to `1..24576` so paged reads never re-spill, enforces owner isolation (`Board` or `created_by == actor_id`) on `delivery_spill` rows, and preserves original `meta.provenance` so untrusted external content cannot launder its provenance.
   - Oversized error envelopes pack `error.details` entries smallest-first and record dropped keys in `error.omitted_details`, strictly preserving `code`, `retry_class`, `retryable`, `recovery`, and `meta.provenance`.
2. **4-Way `retry_class`, Teaching Refusals & Top-Level `meta.provenance`:**
   - `SourdoughError` (`foundation/errors.py`) and `ActionClientError` (`sdk/client.py`) share one canonical 4-way `retry_class` (`same_call | change_first | never | unknown_outcome`) with the strict invariant `retryable == (retry_class == "same_call")` (`VERSION_CONFLICT` -> `change_first`, `CircuitBreakerOpenError` `503` -> `same_call`, `PAUSED` `503` -> `never`, `OUTCOME_UNKNOWN` -> `unknown_outcome`).
   - Validation failures emit concise 1-sentence **Teaching Refusals** (`teaching_refusal(...)`) naming field path, violated rule, and expected format without ever echoing caller values.
   - External connector invocations (`connector.<name>.*`, `connector.view`, `view.render` with `connector_view` blocks, and `artifact.read` on connector-origin spills) stamp top-level `meta.provenance = {"trust": "untrusted_external", "source": "connector:<name>"}` on **both success and error** envelopes.
3. **`O(1)` Layer 1 Prompt, Paginated `connector.list` & Append-Only Deferred Context:**
   - `agent/state_dir.py` renders constant-size Core capability categories and a single O(1) external connector summary line so Layer 1 prompt byte size stays constant across 1 to 50+ connectors.
   - `connector.list` accepts `{name?, detail?, limit?, cursor?}` returning `action_prefix`, `action_count`, and deterministic cursor pagination; dynamic mid-shift discoveries append strictly at the tail of `/tmp/shift_prompt.md` (`deferred_context_md`) to preserve KV-cache prefix stability.
4. **Two-Phase Monotonic `Deadline`, `cleanup_incomplete`, Orphan Reconciliation & 4-Section Anchored Compression:**
   - `foundation/deadline.py` provides `Deadline(work_s, finalize_s)` backed exclusively by `time.monotonic()` with idempotent `begin_finalize()`, shared across execution, cancel, `_git_push`, queue drain, and `sandbox.release()`.
   - Any `sandbox.release()` failure logs a structured warning and sets `ShiftExecutionResult.cleanup_incomplete = True`.
   - `SandboxRuntime.reconcile_orphans(instance_id, active_run_token)` reconciles containers on startup strictly matching `sourdough.instance_id == instance_id` and `sourdough.run_token != active_run_token` across Docker and OpenShell while preserving strict Tier 1 DIP.
   - `company/dispatch/context_vm.py` emits and iteratively merges 4 fixed rollover headings (`### Intent`, `### Artifact & File Trail`, `### Decisions & Constraints`, `### Next Steps`) within a bounded byte budget.

## Rejected Alternatives
- **Hard-Refusing Large Responses or Truncating Silently at `24 KiB`:** Forces ad-hoc caller workarounds, breaks valid large reads, and loses auditability on mutating responses.
- **Keep Binary `retryable` Without `retry_class`:** Conflates "retry the exact same request" (`rate_limited`) with "re-read and change arguments first" (`version_conflict`) and "reconcile ambiguous remote state" (`outcome_unknown`).
- **Inline Dynamic Tool Lists Inside Layer 1 System Markdown:** Grows linearly with installed connectors and breaks prompt-cache prefixes across shifts.
- **Unscoped Container Sweeps on Startup:** Risks terminating containers belonging to sibling Sourdough instances sharing a Docker host.

## Accepted Trade-Offs
- Oversized responses require one extra `artifact.read` round-trip (or `sourdough_client` loop) to inspect pages beyond the inline preview, trading a single cheap local `:8000` read for deterministic context-window safety.
- Extremely large payloads exceeding the `16 MiB` per-artifact storage cap persist a scrubbed `16 MiB` prefix flagged with `truncated_at_storage_cap: true` rather than failing the response or exhausting disk quota.

## Reconsideration Trigger
Multi-host distributed blob storage requirements exceeding single-writer local disk capacity, or native transport-level streaming protocols replacing JSON `:8000` action envelopes.
