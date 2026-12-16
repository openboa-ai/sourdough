<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="https://raw.githubusercontent.com/openboa-ai/yogurt/3d72c56677ba8bb56ac8f43e89e30013a9779bef/design/assets/projects/sourdough.svg">
  <img src="https://raw.githubusercontent.com/openboa-ai/yogurt/3d72c56677ba8bb56ac8f43e89e30013a9779bef/design/assets/projects/sourdough-sweep.svg" width="112" height="112" alt="Scored sourdough loaf">
</picture>

# sourdough

put the dough to work

Sourdough is an operating system for an agent-native company. As founder, you set the charter, the budget and the decisions that need your sign-off. Agents take on recurring work in isolated workspaces.

Your [briefing](docs/reference/api-and-cli.md) shows what changed, what it cost and what needs you.

## Quickstart (Local)

You’ll need Git, Python 3.14 and a local sandbox (`sandbox-exec` on macOS or `bwrap` from Bubblewrap on Linux). In a virtual environment with pip, run these commands from the repository root.

```sh
python -m pip install -e .
sourdough up
```

Leave the server running. In a second terminal, use the same directory and virtual environment to create a company and read its first briefing.

```sh
sourdough init --name "Acme"
sourdough briefing
```

See the [operating model](docs/company-os/operating-model.md) for how agents work and how Sourdough checks their submissions.

## Governing Stack & Architecture Wiki

Every specification, code change, and review follows one top-down governing order:

1. **[TASTE.md](TASTE.md)** — Operating mental model
2. **[WHITEPAPER.md](WHITEPAPER.md)** — Purpose, five core laws, and explicit non-goals
3. **[PRINCIPLES.md](PRINCIPLES.md)** — Universal system and software design principles
4. **[Architecture & Specification Wiki](docs/README.md)** — Single authoritative index of all subsystem specs, API/CLI contracts, and deployment profiles (paired with contributor rules in **[AGENTS.md](AGENTS.md)**, [`src/AGENTS.md`](src/AGENTS.md), and [`apps/client/AGENTS.md`](apps/client/AGENTS.md))

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [Verification & Engineering Workflow](docs/reference/verification.md) for branch rules, spec-first RFC fold-and-delete workflow, and mechanical CI checks.
