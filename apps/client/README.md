# Sourdough Web Client (`apps/client`)

Domain-neutral presentation tier for supervising an autonomous Sourdough Server over the headless `/api/v1` HTTP/SSE API. See [PRINCIPLES.md](../../PRINCIPLES.md), [TypeScript Contract](AGENTS.md), and [Operating Model & Calm Briefing](../../docs/company-os/operating-model.md#6-crash-convergence-start--recover--calm-briefing) for the 99%-absence `Briefing` and 3-state `Presence` model.

## Design System

Built strictly on `@openboa/yogurt` + `@ui-sdk/react` with semantic neutral surface tokens and automated Yogurt compliance (`npm run check:yogurt`).

## Status

Reserved for the `@openboa/yogurt` presentation client targeting the headless `/api/v1` HTTP and `/api/v1/events` SSE contract. Follow [AGENTS.md](AGENTS.md) when rebuilding the client package.
