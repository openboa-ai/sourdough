# Sourdough Web Client (`apps/client`)

Domain-neutral presentation tier for supervising an autonomous Sourdough Server over the headless `/api/v1` HTTP and `/api/v1/events` SSE contract. See [PRINCIPLES.md](../../PRINCIPLES.md), [TypeScript Contract](AGENTS.md), and [Operating Model & Calm Briefing](../../docs/company-os/operating-model.md#6-crash-convergence-start--recover--calm-briefing) for the 99%-absence `Briefing`, 3-state `Presence`, and `0ms` Company Pause model.

## Surfaces Included

- **In-Memory Loopback Connect:** Authenticates directly to the loopback Control Plane using the operator `host.token` held strictly in browser memory (never persisted to browser storage, cookies, URLs, or proxy headers).
- **Calm `$0`-LLM Briefing:** Live 3-state `Presence`, exact integer micro-USD spend (`daily_spent_micros`, `monthly_spent_micros`, `financial_committed_micros`), active work counts, and `HonestRealityTray` disclosure whenever paused or degraded.
- **Pending Human Stops (`ApprovalFolio`):** Strict `expected_payload_sha256` CAS resolution (`approve`, `steer`, `reject`, `reconcile`) with verified host `Receipt` records and raw payload inspection.
- **Work Board & Live Control Plane Log:** Founder work direction (`POST /api/v1/work`), steering, cancellation, recent verified completions, and authenticated `fetch()` SSE event streaming (zero tokens in URLs).
- **`0ms` Company Pause / Resume:** Immediate token revocation and scheduled-dispatch halt with confirmation dialog.

## UI development with Yogurt

This app uses Yogurt's shared components, tokens, and composition rules. Its [Yogurt configuration][config] declares the UI surfaces.

[config]: ./yogurt.config.json

### Install the UI SDK

For Web, the dependency lock pins `@openboa/yogurt` to `https://github.com/openboa-ai/yogurt/releases/download/v2.0.0/openboa-yogurt-2.0.0.tgz`.

```sh
cd apps/client
npm ci
npx --no-install yogurt check
```

### Local Development & Verification

Start a Sourdough Control Plane (`sourdough up --company-dir <dir> --port 4310`), then launch the local Vite client bound strictly to loopback `127.0.0.1` (`cors: false`) and paste `<company_dir>/host.token` in the browser connect screen:

```sh
cd apps/client
npm run dev
```

Run the full client verification suite (Biome lint/format, strict TypeScript, Yogurt SDK check, lockfile vulnerability scan, structural DAG tests, unit tests, production Vite bundle, and live headless Chrome public-boundary/a11y verification):

```sh
cd apps/client
npm run verify
```

Regenerate or check drift of `src/api/schema.generated.ts` from canonical server Pydantic models (`src/sourdough/api/schemas.py`):

```sh
python scripts/generate_client_schema.py --check
```
