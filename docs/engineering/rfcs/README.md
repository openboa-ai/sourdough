# Proposed RFCs (`docs/engineering/rfcs/`)

This directory holds **ephemeral, pre-implementation architectural proposals** (`Status: Proposed`) that specify target contracts, module names, schemas, and acceptance oracles before code mutation begins.

## Mandatory Lifecycle Rule (Fold-and-Delete on Merge)

1. Every RFC file in this directory (other than this `README.md`) MUST declare `Status: Proposed` in its header.
2. When an RFC's implementation and tests land on `main`, the merging PR MUST:
   - Fold the final accepted contracts directly into the owning evergreen wiki pages (`docs/product/`, `capabilities/`, `platform/`, `extend/`, `security/`, `reference/`, `engineering/`);
   - Add or update a topic decision under `docs/engineering/decisions/` if shared state, security boundaries, or public contracts changed;
   - **Delete** the completed RFC file from `docs/engineering/rfcs/`.
3. `.github/scripts/check_docs.py` enforces this lifecycle mechanically on every PR.

## Active Target Company Factory RFCs

| RFC | Target Scope | Owning Wiki Pages to Update on Merge |
|---|---|---|
| **[RFC 05](05-witness-evals-and-loopback-harness.md)** | 4-Stage Witness Meta-Verification (`seed`/`after_edit`/`near_miss`/`after_reset`), 3-State `undecided` Grading, `$0` Loopback Real-Client (`acpx`/`sd`) CI Harness & Adaptive `3-or-5` Difficulty Banding | `engineering/testing-and-evals`, `decisions/D-11` |
