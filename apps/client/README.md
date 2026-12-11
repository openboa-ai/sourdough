# Sourdough Web Client (`apps/client`)

Domain-neutral presentation tier for supervising an autonomous Sourdough Server over the headless `/api/v1` HTTP/SSE API. See [PRINCIPLES.md](../../PRINCIPLES.md), [TypeScript Contract](AGENTS.md), and [Calm 99%-Absence Human Experience](../../docs/company-os/experience.md) for the 99%-absence `Briefing` & `Company` primary surfaces, on-demand `Work` / `Audit` / `Settings` surfaces, 3-state `Presence` model, single-active-company switch, generated OpenAPI typed client (`schema.d.ts`), and live SSE architecture.

## Design System

Built strictly on `@openboa/yogurt` + `@ui-sdk/react` with semantic neutral surface tokens and automated Yogurt compliance (`npm run check:yogurt`).

## Development

```sh
npm --prefix apps/client ci
npm --prefix apps/client run generate:api
npm --prefix apps/client run typecheck
npm --prefix apps/client run check:yogurt
npm --prefix apps/client test
npm --prefix apps/client run build
```
