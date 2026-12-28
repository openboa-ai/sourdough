# Language Coding Contract Templates

Canonical, project- and framework-agnostic coding contracts and copy-ready native floor tool configs derived from root [`PRINCIPLES.md`](../../PRINCIPLES.md).

## Available Contracts & Native Floor Configs

- **[Python](python.md)** (`<!-- coding:python:managed:start/end -->`)
  - Starter Ruff / Mypy / Pytest / `import-linter` / `deptry` config: [`python-pyproject.toml`](python-pyproject.toml)
- **[TypeScript](typescript.md)** (`<!-- coding:typescript:managed:start/end -->`)
  - Starter strict compiler config: [`typescript-tsconfig.json`](typescript-tsconfig.json)
  - Starter Biome 2.x linter/formatter config: [`typescript-biome.json`](typescript-biome.json)
- **[Swift](swift.md)** (`<!-- coding:swift:managed:start/end -->`)
  - Starter SwiftLint config: [`swift-swiftlint.yml`](swift-swiftlint.yml)
- **[Rust](rust.md)** (`<!-- coding:rust:managed:start/end -->`)
  - Starter workspace manifest & lint floor: [`rust-Cargo.toml`](rust-Cargo.toml)
  - Starter Clippy config: [`rust-clippy.toml`](rust-clippy.toml)
  - Starter rustfmt config: [`rust-rustfmt.toml`](rust-rustfmt.toml)

Repository-specific structural/AST fitness tests belong inside each product repository where its domain layout and invariants live. For SHA-pinned CI and security workflow snippets, see [`templates/workflows/`](../workflows/README.md); for local polyglot Git hooks, see [`templates/hooks/lefthook.yml`](../hooks/lefthook.yml).

Use `--dry-run` with all target languages first. Inspect each contract's scope,
operation and native command examples. Verify the commands against the component's
manifest and runner before use. The preview runs no language checks. For each file,
compare the planned SHA-256 digest with the installed bytes. When appending,
`retains_original_prefix` verifies every existing byte. On a managed refresh the
prefix can change. Review that diff before applying.

## Placement Rule (Deterministic Auto-Loading)

Materialize each contract into the directory-scoped `AGENTS.md` that owns that language so agents load the exact rules deterministically with zero cross-language token waste:

- **Multi-language repositories:** Place each contract at its language subtree root (for example, `src/AGENTS.md` for Python and `apps/client/AGENTS.md` for TypeScript), appending repository-specific verification commands below `<!-- coding:<lang>:managed:end -->`.
- **Single-language repositories:** Place the contract at `src/AGENTS.md` (when all source lives under `src/`), or embed the managed block in the repository root `AGENTS.md` when source spans multiple top-level directories (`packages/`, `apps/`, `tests/`).

## Initializing with `tools/initialize.py`

Pass one or more `--lang <language>[=<target-dir>]` flags during repository initialization:

```sh
# Single language under src/AGENTS.md (default target directory: src)
python3 tools/initialize.py --repo example-org/my-service --description "A job scheduler" --reviewer @maintainer --lang python

# Multi-language repository
python3 tools/initialize.py --repo example-org/my-app --description "A full-stack app" --reviewer @maintainer --lang python=src --lang typescript=apps/client

# Swift package or Apple app
python3 tools/initialize.py --repo example-org/my-ios-app --description "A native app" --reviewer @maintainer --lang swift=Sources

# Rust workspace (crates/) or root-embedded single-language repo
python3 tools/initialize.py --repo example-org/my-engine --description "A deterministic engine" --reviewer @maintainer --lang rust=crates
```

Keep each contract inside its `<!-- coding:<lang>:managed:start/end -->` markers untouched so future updates from `repo-template` sync cleanly while preserving repository-specific verification commands outside the markers.
