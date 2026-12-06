# Sourdough Board Client (`apps/client/`)

Domain-neutral presentation tier for supervising an autonomous Always-On Sourdough Control Plane over `:8080` (`docs/engineering/client-design.md`, `ADR-31`..`ADR-34`).

## UI development with Yogurt

This app uses `@openboa/yogurt` (`0.3.0-local.1`) shared components, tokens, and composition rules. Its [Yogurt configuration](yogurt.config.json) declares the web presentation surface.

### Install the local UI SDK

Binary `.tgz` archives stay out of this text-only repository (`vendor/*.tgz` is gitignored). Before installing dependencies from a fresh checkout, pack the reviewed local `@openboa/yogurt` checkout into `apps/client/vendor/`:

```sh
mkdir -p apps/client/vendor
(cd /path/to/yogurt && npm ci && npm run build && npm pack --pack-destination /path/to/sourdough/apps/client/vendor)
cd apps/client
npm install
npx --no-install yogurt check
```

### Run & verify

```sh
npm run dev          # Vite HMR dev server on http://127.0.0.1:5173
npm run typecheck    # TypeScript strict check
npm run test         # Vitest unit & component suite
npm run build        # Production bundle -> apps/client/dist/
npm run check:yogurt # Yogurt token, layer & import hygiene check
```

To serve the built SPA directly from the Control Plane `:8080` listener:

```sh
SOURDOUGH_CLIENT_DIST=/path/to/sourdough/apps/client/dist sourdough-server
```
