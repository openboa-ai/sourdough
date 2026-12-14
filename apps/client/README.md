# Sourdough Web Client (`apps/client`)

Domain-neutral presentation tier for supervising an autonomous Sourdough Server over the headless `/api/v1` HTTP/SSE API. See [PRINCIPLES.md](../../PRINCIPLES.md), [TypeScript Contract](AGENTS.md), and [Operating Model & Human Experience](../../docs/company-os/operating-model.md#5-calm-99-absence-human-experience-briefing--presence) for the 99%-absence `Briefing` and 3-state `Presence` model.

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
