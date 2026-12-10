# Sourdough Board Client (`apps/client`)

Domain-neutral presentation tier for supervising an autonomous always-on Sourdough Control Plane over `:8080`. See [PRINCIPLES.md](../../PRINCIPLES.md), [TypeScript Contract](AGENTS.md), and [Board Client & Desktop Host](../../docs/platform/board-client.md) for the 6-Workspace Company Factory IA, generated OpenAPI typed client (`openapi-typescript` + `openapi-fetch`), `@tanstack/react-query` SSE projection, and desktop host architecture.

## Design System

Built strictly on `@openboa/yogurt` (`1.0.0`) + `@ui-sdk/react` with semantic neutral surface tokens and automated Yogurt compliance (`npm run check:yogurt`).

## Development

```sh
npm --prefix apps/client ci
npm --prefix apps/client run generate:api
npm --prefix apps/client run typecheck
npm --prefix apps/client run check:yogurt
npm --prefix apps/client test
npm --prefix apps/client run build
```
