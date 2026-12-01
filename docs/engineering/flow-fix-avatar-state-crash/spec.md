# Avatar State Normalization & Board Client Render Guard (`flow-fix-avatar-state-crash`)

## 1. Intent

Eliminate the Board Client white-screen crash triggered whenever an agent avatar transitions between presence states (notably clicking Send on `/messages`, which toggled `AgentAvatar.state` between invalid `"idle"` and `"working"` and threw `TypeError: Cannot read properties of undefined (reading 'frames')` inside React's commit phase).

## 2. Root Cause & Invariants

- **Canonical projection states (`src/sourdough/company/control_plane/projections.py`):**
  - `_agent_live_status` and `build_messages_projection` MUST emit strictly valid presence states (`"ready"`, `"thinking"`, `"working"`, `"waiting"`, `"blocked"`, `"done"`), never legacy `"idle"` or `"sleeping"`.
  - Mapping:
    - `retired` -> `("archived", "done")`
    - `company_paused` or `agent_paused` -> `("paused", "blocked")`
    - active `running` inbox item -> `("working", "working")`
    - active `waiting` inbox item -> `("waiting", "waiting")`
    - idle / ready -> `("ready", "ready")`
  - `build_messages_projection` derives `ceo_live_status` and `ceo_avatar_state` live from pauses and the Founder's inbox rows instead of hardcoding `"idle"`.
- **Client defensive normalization (`apps/client/src/api/avatar.ts`):**
  - `normalizeAvatarState(raw)` validates against `@openboa/yogurt`'s `agentPresenceLabels` keys and maps legacy/unknown strings safely (`"idle"` -> `"ready"`, `"sleeping"`/`"paused"` -> `"blocked"`, `"archived"` -> `"done"`, `"running"` -> `"working"`, unknown -> `"ready"`).
  - Every `AgentAvatar` and `AgentRow` surface normalizes both `agent` variant and `state` presence.
- **Render recovery (`apps/client/src/components/AppErrorBoundary.tsx`):**
  - Wraps the Board Client route tree with a Yogurt `<Result>` fallback and Reload/Reset action (resetting automatically on navigation) so unexpected runtime errors never leave an unrecoverable blank white screen.

## 3. Acceptance Criteria & Verification

- Python unit tests (`tests/unit/test_projection_avatar_states.py`):
  - Every state emitted by `_agent_live_status`, `build_agents_graph_projection`, `build_agent_detail_projection`, and `build_messages_projection` belongs strictly to `{"ready", "thinking", "working", "waiting", "blocked", "done"}`.
  - `build_messages_projection` reflects live CEO status (`ready` -> `working` -> `paused`).
- Connected flow (`tests/flows/flow-fix-avatar-state-crash/test_flow.py`):
  - End-to-end `ResidentCompanyService` + `ControlPlaneClient` flow verifying `messages`, `agents-graph`, and `agent-detail` projections across `ready`, `channel.post`, `working`, and `paused` states.
- Client Vitest suite (`apps/client/src/api/avatar.test.ts` + full `npm test` + `npm run build` + `yogurt check`):
  - Verifies `normalizeAvatarState`, live `AgentAvatar` state transitions (`"idle"` -> `"working"` -> `"sleeping"` -> `"ready"`), `MessagesView` send flow with legacy `"idle"` projection data, and `AppErrorBoundary` fallback rendering.
- Headless Chrome CDP verification against built `apps/client/dist` proving zero uncaught exceptions and intact DOM on `/messages` send.
