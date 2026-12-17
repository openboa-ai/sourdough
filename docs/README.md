# Sourdough Architecture & Specification Wiki

Welcome to the canonical evergreen specification for **Sourdough** (*put the dough to work*) — **AI Native Company OS**.

Every document here obeys one strict top-down governing order:
**[`TASTE.md`](../TASTE.md)** *(Operating Mental Model)* -> **[`WHITEPAPER.md`](../WHITEPAPER.md)** *(Purpose, Five Core Laws & Non-Goals)* -> **[`PRINCIPLES.md`](../PRINCIPLES.md)** *(Universal Design Principles)* -> **this Wiki, Formal Protocol Specifications & Executable Verification Gates**.

---

## Architectural Map

Sourdough owns strictly the **agent-native Company OS seam** and its **external structural containment boundaries**. Pluggable native agent harnesses (`codex`, `claude`, `gemini`, generic `acp`, and `$0` `scripted`), standard `git`, embedded SQLite 3.45+ WAL, and disposable sandboxes do the heavy lifting underneath—swappable without touching company truth.

| Domain | Owning Layer | Authoritative Specification |
|---|---|---|
| **Architecture & Vocabulary** | `domain/` (L0) | [System Architecture](architecture/system.md) · [Glossary & Naming Canon](architecture/glossary.md) · [Borrow-vs-Build & Module Blueprint](architecture/borrow-vs-build.md) |
| **Storage & Dual-Plane Workspaces** | `platform/` (L1) | [Sovereign Node, SQLite WAL Schema & Workspaces](platform/storage.md) |
| **Runtime, Harnesses, Sandbox & MCP** | `platform/` · `company/` | [Portable Harnesses, Sandbox Containment, LLM Proxy & MCP Tools](runtime/workers-and-mcp.md) |
| **Security, External World & Policy** | `platform/` · `company/` | [Trust Boundaries, Secrets, External Gateway & Policy](security/boundaries-and-gateway.md) |
| **Company OS** *(Unique 0->1)* | `company/` (L2) | [Operating Model, Verification Gate, Memory & Autonomy](company-os/operating-model.md) |
| **Interface & Verification** | `api/` (L3) · CI | [Headless API, CLI & Deployment Profiles](reference/api-and-cli.md) · [Verification, Measurement & Engineering Workflow](reference/verification.md) |
| **Formal Protocol Specs** | `specs/formal/` | [Formal Protocol Specifications](../specs/formal/README.md) |
| **Active RFCs** | Pre-merge only | [Proposed RFCs](rfcs/README.md) |

---

## Reading Paths

- **Founder / Operator:** [Whitepaper](../WHITEPAPER.md) -> [Operating Model](company-os/operating-model.md) -> [Security & Human Stops](security/boundaries-and-gateway.md) -> [API & CLI](reference/api-and-cli.md)
- **Core Engineer:** [System Architecture](architecture/system.md) -> [Glossary](architecture/glossary.md) -> [Storage & Workspaces](platform/storage.md) -> [Runtime & MCP](runtime/workers-and-mcp.md) -> [Formal Specs](../specs/formal/README.md) -> [Verification](reference/verification.md)
- **Adapter / Host Engineer:** [Three Swappable Ports](architecture/system.md#4-open-core-boundary--three-swappable-infrastructure-ports) -> [Boundaries & Gateway](security/boundaries-and-gateway.md) -> [Deployment Profiles](reference/api-and-cli.md#3-deployment-profiles--open-core-boundary)
