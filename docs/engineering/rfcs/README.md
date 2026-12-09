# Proposed RFCs (`docs/engineering/rfcs/`)

This directory holds **ephemeral, pre-implementation architectural proposals** (`Status: Proposed`) that specify target contracts, module names, schemas, and acceptance oracles before code mutation begins.

## Mandatory Lifecycle Rule (Fold-and-Delete on Merge)

1. Every RFC file in this directory (other than this `README.md`) MUST declare `Status: Proposed` in its header.
2. When an RFC's implementation and tests land on `main`, the merging PR MUST:
   - Fold the final accepted contracts directly into the owning evergreen wiki pages (`docs/product/`, `capabilities/`, `platform/`, `extend/`, `security/`, `reference/`, `engineering/`);
   - Add or update a topic decision under `docs/engineering/decisions/` if shared state, security boundaries, or public contracts changed;
   - **Delete** the completed RFC file from `docs/engineering/rfcs/`.
3. `.github/scripts/check_docs.py` enforces this lifecycle mechanically on every PR.

## Active Proposed RFCs

| RFC | Scope | Target Schema Impact |
|---|---|---|
| **[RFC 06](06-connector-operating-boundaries.md)** | Orthogonal Connector Operating Boundaries (`target_binding`, OS-owned `effect_class` + `company.external_effect_policy`, explicit `ledger_authority`, Readiness `L5` irreversible-privilege gate, Board Client parity) | 0 new tables (Alembic `0012` alters `connectors`) |
| **[RFC 07](07-workload-identity-and-credential-brokering.md)** | Plane 1 Workload Identity Provider (WIdP), IETF WAG (`oauth-wag+jwt`), OIDC Cloud Federation, shared `GitHubAppTokenBroker`, principal-partitioned caches & `allowed_auth_hosts` | 0 new tables (Alembic `0013` alters `agents` & `connectors`) |
| **[RFC 08](08-execution-and-security-hardening.md)** | Full-repo `pre-receive` secret blocking, URL scrubbing, SSE stream-silence guard, 2-stage loop guard, 5-failure timer auto-pause, shift-start quota cushion, `/v1/actions/batch`, stemmed discovery & two-stage Skill Curator | 0 new tables (Alembic `0014` alters `timers`) |
