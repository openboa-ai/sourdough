# Sourdough

put the dough to work

Sourdough is a domain-independent operating system for running an autonomous AI-native company built for 99% human absence. Founders set purpose, strategy, taste anchors, and hard financial and security boundaries in plain files and policies; persistent AI agents execute and exercise operational taste continuously for days at a time on isolated branches and air-gapped sandboxes, verify work through independent review and a deterministic merge gate, and interrupt humans strictly for the four irreducible sovereign stops and reality-backed findings. The exact same open-source Core runs locally on your machine, self-hosted on your own infrastructure, or inside a hosted cloud service.

## Quickstart (Local)

```sh
sourdough dev       # Boot local PostgreSQL 16+, migrate, and start Server + Web UI on http://127.0.0.1:4310
sourdough login     # Authenticate via standard OIDC Device Flow
sourdough company create --name "Acme"
```

## Governing Stack & Architecture Wiki

Every specification, code change, and review follows one top-down governing order:

1. **[TASTE.md](TASTE.md)** — Operating mental model
2. **[WHITEPAPER.md](WHITEPAPER.md)** — Purpose, five core laws, and explicit non-goals
3. **[PRINCIPLES.md](PRINCIPLES.md)** — Universal system and software design principles
4. **[Architecture & Specification Wiki](docs/README.md)** — Single authoritative index of all subsystem specs, API/CLI contracts, and deployment profiles (paired with contributor rules in **[AGENTS.md](AGENTS.md)**, [`src/AGENTS.md`](src/AGENTS.md), and [`apps/client/AGENTS.md`](apps/client/AGENTS.md))

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [Verification & Engineering Workflow](docs/reference/verification.md) for branch rules, spec-first RFC fold-and-delete workflow, and mechanical CI checks.
