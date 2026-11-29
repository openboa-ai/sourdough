# Flow Client UX Overhaul Specification

## 1. Intent

Upgrade Sourdough's Board Client (`apps/client`) to consume the fail-closed projections and host-persisted preferences introduced in `flow-ui-data-integrity`, eliminate verified UX/UI and state-machine defects across all screens, establish a high-density desktop layout tuned for persistent financial and company oversight, and split routes into smaller lazy-loaded bundles.

## 2. Authority & Data Boundaries

- **Read-only projections vs. governed commands:** Every Board Client read screen consumes read-only IPC projections from the single-writer company daemon. All mutations pass through `OutboxContext` with pre-wire local pending intent persistence (`/api/local/pending`), server-enforced optimistic preconditions, and RBAC `board_control` checks (`meta.supported_commands` + `canWrite`).
- **Host-persisted UI preferences:** Appearance (`auto | light | dark`), surface material (`neutral | paper | mist`), `lastSeenSeq`, `lastMessagesSeq`, `sinceLastVisitDismissedSeq`, and `notificationsEnabled` persist via `/api/local/preferences` so settings survive ephemeral loopback bridge port changes, with `localStorage` retained only as a non-authoritative instant fallback.
- **Native desktop bridge boundary:** When hosted inside the macOS desktop shell, the client exposes only `window.__sdLockScreen()` (to activate the local `PrivacyShield` on OS screen lock or sleep) and posts Tier-0 interrupt notifications (`decision_question.opened`, `restriction.applied`, daemon scheduler error) through `window.webkit?.messageHandlers?.sdNotify` when `notificationsEnabled` is enabled. No credentials or write authority cross the host bridge.
- **Core OS purity:** Smart landing resolution on `/` inspects active domains and live book availability strictly inside the client trading module (`trading-desk?environment=live`) without coupling core IPC server code to trading tables.

## 3. Requirements

### R1. Host-Persisted Preferences, Since Last Visit & Tier-0 Notifications
- Hydrate preferences once per authenticated `(company_id, principal_id)` session from `GET /api/local/preferences` and persist explicit user updates via `PUT /api/local/preferences` without blocking startup if the endpoint is unavailable.
- Present a compact, collapsible "Since Last Visit" summary banner when new audit events occurred after the persisted `lastSeenSeq`, breaking down new pending approvals, trading fills, operational restrictions, and CEO replies, with a dismiss action persisted via `sinceLastVisitDismissedSeq`.
- Emit Tier-0 host notifications via `window.webkit?.messageHandlers?.sdNotify` only when `notificationsEnabled` is true and a live Tier-0 interrupt arrives (new approval question, new restriction cause, or new daemon scheduler error).

### R2. Outbox `accepted` Lifecycle Recovery
- When a submitted command enters `accepted`, automatically poll `GET /api/v1/commands/:id` with bounded backoff until it resolves to `applied`, `denied`, or `not_found_retry_choice`, instead of leaving mutating controls permanently locked.
- Expose manual `Check status` lookup during both `unknown` and `accepted`, and provide a safe recovery `Discard draft` control if an `accepted` command stalls without a daemon receipt.

### R3. Viewport-Locked Slim Shell, Flattened System IA, Smart Desk Landing & Route Splitting
- Lock the desktop shell to `100dvh` with a slim `208px` (`13rem`) sidebar so `<SidebarFooter>` remains permanently visible while `.sd-main-wrap` scrolls independently and resets `scrollTop = 0` on route transitions.
- Support macOS unified titlebar top inset when `document.documentElement.dataset.desktopHost === "macos"`, sync `document.title` with the active screen and company display name, expose `window.__sdLockScreen()`, and bind `Cmd+Shift+L` / `Ctrl+Shift+L` to activate `PrivacyShield`.
- Hide the topbar `Approvals (N)` button while the full sidebar is open (`[data-panel="full"]`) and reveal it automatically when the sidebar is collapsed or on compact viewports.
- Remove duplicate in-page cross-navigation buttons (`Live Trading`, `Paper Trading`, `Strategies`, `Controls`) from page headers.
- Route `/` on trading-enabled companies to `/trading/live` when an active live book exists, and to `/trading/paper` while in paper-only stage.
- Flatten the `System` sidebar section into `Controls` (`/controls`), `Backups` (`/backups`), `Audit Log` (`/audit`), `Learning & Evals` (`/evals`), `Daemon` (`/daemon`), and `Settings` (`/settings`), preserving backward-compatible redirects for `/audit?tab=evals` and `/audit?tab=daemon`.
- Match `/orders/:id?env=live` to `Live Trading` and `/orders/:id?env=paper` (or unset) to `Paper Trading` in sidebar navigation.
- Code-split route views via `React.lazy` and `<Suspense>` so Vite production build produces no chunk warning above `500 kB`.

### R4. High-Density Pro Desktop Craft & Yogurt Parity
- Tighten topbar height (`40px`), page padding, inter-panel spacing (`12px`), table row heights (`34-36px`), and default card density (`compact`) so `1440x900` fits KPIs, full `PortfolioChart` (including X-axis and scrubber), Two-Layer P&L Bridge, and the start of positions above the fold.
- Strip redundant outer borders and duplicate visually repeated `<caption>` blocks on tables embedded inside titled `<Card>` containers while preserving accessibility captions for screen readers.
- Ensure disabled `SegmentedControl` buttons remain legible in dark appearance without double-dimming.
- Maintain strict Yogurt `0.2.0` compliance: bare official `--yg-*` tokens only, zero gradients, zero static card shadows, even corner radii (`var(--yg-radius-pill)` for legend strokes), `@container` layout rules, and `yogurt check` pass.

### R5. Trading Desk Strict Fail-Closed Two-Layer P&L, Compact Switcher & Order Trace
- Render a compact 1-row clickable Paper Book switcher without brand-filled no-op `Selected` buttons.
- Display `Agent LLM & Compute Opex` as `Unavailable` whenever `status === "unavailable"` or `value_minor === null` (never `$0.00`).
- Display `Company Net P&L` strictly as `Unavailable` with an amber `Close Issue` badge linking directly to `/finance` whenever `blocked_by_close_issues` is true or `open_close_issues` is non-empty, both in KPI Card 4 and in the grouped Two-Layer P&L Reconciliation Bridge.
- Render contextual paper/budget/limit approvals on `Paper Trading` and live/promotion approvals on `Live Trading`.
- In `OrderTraceView`, collapse stacked `<Navbar>` and `<SpaBreadcrumb>` into one bar, URL-encode `order_id` in breadcrumb links, and never render an active `"working"` spinner for `"unavailable"` or `"pending"` causal steps.

### R6. Agents Graph & Agent Detail Accuracy
- Collapse the duplicate status badge strip and filter toolbar on `Agents` into one compact single-row toolbar, dynamically surfacing `Blocked` and `Archived` filter options when present.
- Widen desktop agent graph cards (`292px`) and horizontal gaps (`96px`) to eliminate role badge clipping, and ensure edge pill placement rejects any leader segment that crosses a node card or exceeds maximum displacement, routing crowded labels cleanly to the bottom interaction rail.
- Unify live status labels (`Working`, `Waiting on <Peer>`, `Needs Board`, `Ready`, `Blocked`, `Archived`) across graph cards, list rows, detail header, and roster, and remove permanent unread dots from read-only inter-agent channels.
- Replace `<RuntimePanel>` on `AgentDetailView` with `<Card variant="raised" density="compact" title="Desk & Isolated Harness">`, preserve the founder's real `display_name` (fixing both `AgentDetailView` and `OrgReportsView`), display clickable peer/Board blocker links for `waiting_on`, label null `allocated_turns` cleanly (`Mandate-governed`), format future wake `due_at_ns` with `formatDeadlineNs`, and map completed runs and accepted handoffs to `"done"`.

### R7. Approvals Ergonomics & High-Impact Confirmation Friction
- Render structured `impact` diff items directly on each pending approval card and inside `whatChanges`.
- Keep approval confirmation drawers collapsed by default (even when only 1 approval is pending), auto-expanding only on explicit `/approvals/:id` deep links.
- Require an explicit user-entered rationale (`defaultReason: ""`) on high-impact capital, budget, exposure, limit, live promotion, and destructive approvals.

### R8. Human-First Finance, Messages, Controls, Backups, Audit & Evals
- In `FinanceView`, render human-first GL account names alongside raw account codes, display formatted period/scope/status/issue labels, and apply currency-aware `units_per_whole` formatting across balances, journals, and funding settlements.
- In `MessagesView`, bind CEO avatar state to `ceo_avatar_state`, guard all `toISOString()` calls with `safeIsoFromNs`, omit `Delivered` badges on incoming CEO messages, and replace the heavy advisory notice box with a single-line advisory caption.
- In `RestrictionsView` and `SystemSafetyView`, enforce `meta.supported_commands` capability checks across all mutating actions (`pause_company`, `resume_company`, `cut_checkpoint`) and present honest checkpoint coverage counts/timestamps.
- In `SystemAuditView`, use composite `${principal_id}:${binding_revision}` row keys for Board principal bindings, label `Work Conditions` honestly with armed/total counts, and format future condition deadlines accurately.
- In `SystemEvalsView`, use underline tabs synchronized with `?tab=`, auto-select the first non-empty evaluation tab on initial load, and tuck CLI flag hints into collapsible `Technical details`.

## 4. Verification & Acceptance Evidence

- TypeScript typecheck (`npm run typecheck`), Vitest suite (`npm test`), Yogurt linter (`npm run check:yogurt`), and Vite production build (`npm run build` confirming zero JS chunks > 500 kB) must all pass cleanly.
- Dedicated unit tests covering: multi-currency & `safeIsoFromNs` formatting, Outbox `accepted` polling & stale-lookup invalidation, preference-hydrated notifications & paginated `sinceLastVisit` summaries, fail-closed `Company Net P&L`, approval diff display + collapsed default + blank high-impact rationale, cold-load `AgentsActivityView` render & graph edge pill non-occlusion, and system safety/evals/audit edge cases.
- End-to-end Python flow test `tests/flows/flow-client-ux-overhaul/test_flow.py` verifying live `CompanyDaemon` + `ClientWebBridge` SPA HTML & chunked static asset serving, dotted SPA route fallback (`/orders/ord.v1.2026?env=paper`, `/evals`, `/daemon`), `/api/v1/meta` (`company_name`, `supported_commands`), `/api/local/preferences` round-trip, and fail-closed `company_net_pnl` / `agent_llm_opex` projection payloads unconditionally in Python CI.
