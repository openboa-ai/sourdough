# AST Fitness Gates & Board Client SPA Resilience Specification (Wave 5)

Document Class: **Scoped Change Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Code Standards](../code-standards.md) · [Client Design](../client-design.md) · [Implementation Architecture](../implementation-architecture.md)

---

## 1. Intent & Scope

This specification defines the mechanical AST fitness gates, failure-mode contract coverage, and Board Client SPA resilience and structural decomposition invariants for Wave 5 (`REQ-REF-17`..`REQ-REF-18`):

- `REQ-REF-17` (**Mechanical AST Fitness Gates & Failure-Mode Contract Coverage**): Eliminate broad silent `contextlib.suppress(Exception)` / `contextlib.suppress(BaseException)` blocks across `src/sourdough/` (retaining narrow expected exception suppressions such as `asyncio.CancelledError`/`TimeoutError` and converting operational best-effort cleanups to `structlog` warnings); enforce `server_wiring.py` Tier 2 layer boundaries, zero broad exception suppression, mandatory explicit `timeout=` on `subprocess.{run,check_output,check_call}`, and mandatory `.limit(...)` on multi-row `sa.select(...)` queries in `foundation/storage/stores_*.py` inside `tests/unit/test_architecture.py`; and close remaining failure-mode test coverage gaps (`httpx.TimeoutException`/`ConnectError` on LLM proxy & connectors & Docker exec, truncated/malformed JSON on `:8000`/`:8080` & `sdk/client.py`, MCP non-terminal reconcile, multi-chunk `HttpDockerClient` streaming cap, process crash-restart recovery, and `AgentShiftRunner._finalize()` fault recovery).
- `REQ-REF-18` (**Board Client SPA Transport Resilience, Error-Preserving State & Cohesive Decomposition**): Harden `apps/client/src/api/client.ts` with default bounded request timeouts (`AbortSignal` timeout composition), caller `AbortSignal` composition, and fail-closed 2xx JSON parsing; harden `apps/client/src/api/sse.ts` with a 1 MiB frame buffer cap, immediate halt on HTTP `401`/`403`/`404`, abortable jittered backoff timers, reader cancellation, and `onEvent` fault isolation; preserve previously loaded company snapshot data on transient 5xx/network errors across both `fetchSnapshot` and `refreshTopics` (with a non-destructive degraded-sync notice and per-refresh abort/sequence fencing); and decompose `companyStore.tsx` into 3 cohesive slices (`connectionStore`, `snapshotStore`, `uiStateStore` behind the backwards-compatible `companyStore` facade) plus `CompanyWorkspace.tsx`, `FullscreenInspectors.tsx`, and `SystemWorkspace.tsx` into cohesive domain subviews while preserving 100% `@openboa/yogurt` visual craft and zero consumer regressions.

---

## 2. Authoritative Boundaries & Contracts

### 2.1 Backend AST Fitness Gates & Failure-Mode Hardening (`REQ-REF-17`)
- `src/sourdough/` MUST NOT contain `contextlib.suppress(Exception)` or `contextlib.suppress(BaseException)` (including imported `suppress(Exception)` / `suppress(BaseException)`). Legitimate narrow suppressions (`asyncio.CancelledError`, `TimeoutError`, `StopAsyncIteration`) remain permitted; best-effort cleanup/notification paths MUST use explicit `try...except Exception as exc:` with structured `structlog` warnings.
- `tests/unit/test_architecture.py` `check_source_violations()` MUST mechanically enforce four additional fitness gates with actionable remediation messages and negative self-tests:
  1. **Tier 2 `server_wiring.py` Layer Boundary:** Tier 0 (`foundation/`) and Tier 1 (`runtime/`, `agent/`, `company/`, `external/`) and `cli.py` MUST NOT import `sourdough.server_wiring`; `server_wiring.py` MUST NOT import `sourdough.server`, `sourdough.cli`, `sourdough.sdk`, `tests`, `evals`, or raw `DB_MODULES`.
  2. **No Broad Exception Suppression:** Forbid `contextlib.suppress(Exception)` / `suppress(Exception)` / `contextlib.suppress(BaseException)` / `suppress(BaseException)` anywhere in `src/sourdough/`.
  3. **Mandatory Subprocess Timeout:** Require an explicit `timeout=` keyword argument on every `subprocess.{run,check_output,check_call}` call in `src/sourdough/`.
  4. **Bounded Multi-Row Storage Selects:** Require an explicit `.limit(...)` call on every executed multi-row `sa.select(...)` query in `src/sourdough/foundation/storage/stores_*.py` (excluding single-row `.first()`/`.one()`/`.one_or_none()`/`.scalar*()` lookups, aggregate `COUNT`/`SUM` queries, and unexecuted subqueries passed to `.in_()`/`.not_in()`/`.subquery()`).
- `src/sourdough/foundation/storage/stores_scheduler.py` (`claim_next_batch`) MUST apply `.limit(len(actually_claimed))` on its follow-up `sa.select(inbox_table)` query.
- `src/sourdough/sdk/client.py` MUST normalize malformed/truncated 2xx JSON responses into `ActionClientError(code="outcome_unknown", retryable=False)` rather than leaking raw `json.JSONDecodeError`.
- `src/sourdough/runtime/proxy/llm.py` MUST map upstream `httpx.TimeoutException` and `httpx.ConnectError` cleanly to RFC 9457 / JSON `504` (`gateway_timeout`) or `502` (`bad_gateway`) responses instead of unhandled `500` tracebacks.

### 2.2 Board Client SPA Transport, State & Subviews (`REQ-REF-18`)
- `apps/client/src/api/client.ts`:
  - `request<T>()` MUST apply a default request timeout (`DEFAULT_REQUEST_TIMEOUT_MS = 15_000`) via `AbortSignal` composition alongside any caller-supplied `signal?: AbortSignal`, mapping timeouts and network transport errors cleanly to `AdminApiError`.
  - When `res.ok` is true and the response body is non-empty, `request<T>()` MUST fail closed with `AdminApiError` if `JSON.parse` fails (never silently returning `{ detail: text } as T`).
  - Public read methods MUST accept optional `RequestOptions` (`{ signal?: AbortSignal; timeoutMs?: number }`).
- `apps/client/src/api/sse.ts`:
  - `subscribeAdminEvents()` MUST cap its line/frame accumulation buffer at `MAX_SSE_BUFFER_CHARS = 1_048_576` (1 MiB), resetting/reconnecting cleanly if exceeded instead of growing unboundedly.
  - `subscribeAdminEvents()` MUST halt permanently without retrying on HTTP `401` (calling `onUnauthorized`), `403`, and `404`.
  - `subscribeAdminEvents()` MUST clear any pending reconnect backoff timer immediately on unsubscribe (`AbortSignal`) and cancel the active `ReadableStreamDefaultReader` in a `finally` block so unmounted components never fire stale state callbacks.
  - `subscribeAdminEvents()` MUST isolate synchronous exceptions thrown by `onEvent` so a consumer render error does not tear down the live SSE connection.
- `apps/client/src/state/`:
  - Decompose `companyStore.tsx` into 3 cohesive slices (`connectionStore.tsx`, `snapshotStore.tsx`, `uiStateStore.tsx`) composed behind the `companyStore.tsx` facade exporting `CompanyProvider`, `useCompany`, and `approveWorkProposal` (the 6 unused compatibility re-exports—`CompanyDataState`, `ToastNotice`, `DirectCeoPrefill`, `useCompanySnapshot`, `useConnection`, `useUiState`—were removed under `REQ-REF-21`).
  - `fetchSnapshot()` and `refreshTopics()` MUST NEVER overwrite previously loaded arrays or objects (`agents`, `workItems`, `briefings`, `shifts`, `inboxItems`, `policies`, `policyBindings`, `timers`, `accounts`, `transactions`, `trialBalance`, `incomeStatement`, `usageSummary`, `usageRecords`, `connectors`, `catalog`, `outbox`, `auditEntries`, `configSnapshot`, `repoFiles`, `repoCommits`, `repoBranches`) with empty defaults when a transient 5xx or network error occurs; instead, they MUST preserve prior state and surface a non-destructive `syncError` degraded-sync indicator cleared on the next clean refresh.
  - Both `fetchSnapshot()` and `refreshTopics()` MUST enforce monotonic sequence fencing and cancel stale in-flight requests via `AbortController` on disconnect, instance switch, or superseding refresh.
- Cohesive UI subviews (100% `@openboa/yogurt` token/component fidelity preserved):
  - Split `CompanyWorkspace.tsx` into `workspaces/company/{ContinuityStrip,LivingOrgCanvas,DecisionsExceptionsPanel,BriefingsMilestonesPanel}.tsx`.
  - Split `FullscreenInspectors.tsx` into `components/inspectors/{UnifiedDiffViewer,DiffReviewFullscreen,ShiftTraceFullscreen,CharterAuthorityFullscreen}.tsx`.
  - Split `SystemWorkspace.tsx` into `workspaces/system/{SystemSettingsTab,SystemAppsOutboxTab,SystemPoliciesRecoveryTab,SystemAuditTab,SystemBackupTab}.tsx`.

---

## 3. Prohibited Behavior

- MUST NOT add `contextlib.suppress(Exception)` or `contextlib.suppress(BaseException)` to `src/sourdough/`.
- MUST NOT add any `subprocess.{run,check_output,check_call}` without explicit `timeout=` in `src/sourdough/`.
- MUST NOT add unbounded multi-row `sa.select(...)` queries without `.limit(...)` in `foundation/storage/stores_*.py`.
- MUST NOT break any existing `useCompany()` consumer signature or `@openboa/yogurt` token/layer rule (`check:yogurt`).
- MUST NOT auto-retry mutating (`POST`/`PATCH`/`DELETE`) requests in `apps/client/src/api/client.ts`.
- MUST NOT overwrite loaded company snapshot arrays/objects with `[]`/`null` on transient 5xx/network errors.

---

## 4. Verification & Acceptance Oracles

| Requirement | Acceptance Oracle | Suite |
|---|---|---|
| `REQ-REF-17` | Zero broad `contextlib.suppress(Exception\|BaseException)` in `src/sourdough/`; `test_architecture.py` enforces `server_wiring.py` layer boundaries, no broad suppress, mandatory subprocess timeouts, and bounded storage multi-row selects with negative self-tests; all 6 failure-mode scenarios (`httpx` timeouts/connect errors, truncated JSON on `:8000`/`:8080`/`sdk`, MCP non-terminal reconcile, multi-chunk `HttpDockerClient` streaming cap, crash-restart recovery, `_finalize()` fault recovery) pass deterministically. | `tests/unit/test_architecture.py`, `tests/unit/test_wave5_fitness_and_failures.py` |
| `REQ-REF-18` | `apps/client` passes `npm run typecheck`, `npm run build`, `npm test`, and `npm run check:yogurt` with new Vitest suites proving: default 15s timeout & `AbortSignal` cancellation + fail-closed 2xx JSON parse in `client.ts`; 1 MiB SSE cap + 403/404 halt + immediate backoff timer cleanup on abort in `sse.ts`; 5xx/network error state preservation + `syncError` degraded-sync banner + out-of-order response fencing in `snapshotStore`; and zero regressions across all 14 existing `App` workspace tests. | `apps/client/src/__tests__/resilience.test.tsx`, `apps/client/src/__tests__/appWorkspaces.test.tsx`, `apps/client/src/__tests__/connection.test.ts` |
