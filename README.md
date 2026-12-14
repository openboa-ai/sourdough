# Sourdough

put the dough to work

Sourdough is a domain-independent operating system for running an autonomous AI-native company built for 99% human absence. Founders define purpose, strategy, and hard financial and security boundaries in plain files and policies (`COMPANY.md`, `.sourdough/checks.json`); frontier agent harnesses (`codex`, `claude`, `gemini`) execute natively inside isolated standalone Git clones and zero-secret containment, call external APIs strictly through an SSRF-pinned server gateway, clear deliverables through an air-gapped deterministic merge gate with 1-click undo, and interrupt humans only at the four irreducible sovereign stops and reality-backed findings. Every company runs as a physically isolated Sovereign Node (`state.db` SQLite WAL, bare `workspace.git`, AES-256-GCM `vault.enc`)—identical across a local laptop, a self-hosted VPS, or a dedicated single-tenant cloud box.

## Quickstart (Local)

```sh
sourdough up        # Start local Sovereign Node on http://127.0.0.1:4310
sourdough init --name "Acme"
sourdough briefing  # View $0-LLM presence, pending proposals, recent merges, and spend
```

## Governing Stack & Architecture Wiki

Every specification, code change, and review follows one top-down governing order:

1. **[TASTE.md](TASTE.md)** — Operating mental model
2. **[WHITEPAPER.md](WHITEPAPER.md)** — Purpose, five core laws, and explicit non-goals
3. **[PRINCIPLES.md](PRINCIPLES.md)** — Universal system and software design principles
4. **[Architecture & Specification Wiki](docs/README.md)** — Single authoritative index of all subsystem specs, API/CLI contracts, and deployment profiles (paired with contributor rules in **[AGENTS.md](AGENTS.md)**, [`src/AGENTS.md`](src/AGENTS.md), and [`apps/client/AGENTS.md`](apps/client/AGENTS.md))

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [Verification & Engineering Workflow](docs/reference/verification.md) for branch rules, spec-first RFC fold-and-delete workflow, and mechanical CI checks.
