# RFC v2-02: 100% GitHub Custody, Bidirectional Governance & Five-Invariant Memory

- **Status:** Proposed
- **Target Delivery:** Milestone 2 (GitHub Custody & Governance) + Milestone 3 (Dreaming Loop)
- **Depends On:** [v2-01](v2-01-platform-tenancy-and-repo-architecture.md)
- **Owning Wiki Pages (on merge):** `docs/architecture/github-custody.md`, `docs/security/governance-and-safety.md`

---

## 1. Purpose & Design Principles

An autonomous company requires a durable, auditable, human-readable home for its institutional knowledge, operating blueprints, reusable skills, and product code—without rebuilding a miniature version control host inside the Control Plane. Sourdough v2 establishes **GitHub as the sole institutional repository backbone** while keeping **hard security/budget controls and high-churn operational memory cleanly in PostgreSQL**.

Four principles govern this layer:
1. **100% GitHub-Native Custody:** Zero local bare Git repositories and zero custom Git Smart HTTP servers. Every connected repository lives on GitHub and is accessed exclusively via a GitHub App installation and per-actor short-lived downscoped tokens.
2. **Bidirectional Two-Tier Settings Algebra:** Hard controls flow strictly top-down from PostgreSQL (non-weakening, `0ms` enforcement); institutional intent and declarative operating blueprints flow bottom-up from GitHub HQ files and are always clamped inside PostgreSQL ceilings.
3. **Dual-Layer GitHub Write Defense:** Agents never receive static personal access tokens and never push directly to protected default branches. Outgoing agent pushes pass through a Plane 1 pre-push secret and skill gate before GitHub Rulesets and GitHub Actions CI enforce repository-level merge invariants.
4. **Zero-Noise, Prompt-Cache-Safe Memory:** High-frequency operational memory never spams commits or causes merge conflicts on GitHub. Live bounded memory blocks persist atomically in PostgreSQL, project as a frozen read-only `MEMORY.md` snapshot at session start, and only promote proven procedural patterns into `.agents/skills/` PRs via dual-gate Dreaming.

---

## 2. 100% GitHub Multi-Repo Custody & Flexible HQ Layout

### 2.1 Multi-Repository Company Model
A single Company connects `1..N` GitHub repositories under one or more GitHub App installations (`github_installations` + `github_repos`):

- **Repository Roles:**
  - `hq`: Holds institutional files (`COMPANY.md`, `.sourdough/company.yaml`, org-wide `AGENTS.md`, `.agents/skills/*/SKILL.md`, and optional `ledger.bean`).
  - `product`: Holds application code, services, infrastructure, or research artifacts worked on by Workstreams, Missions, and Automations.
  - `both`: A single repository serving as both product code and Company HQ (default for single-repository companies).
- **Flexible HQ Binding (`companies.hq_repo_id`, `companies.hq_root_path`):**
  - **Single-Repo Startup Default:** `hq_repo_id = <primary_repo>`, `hq_root_path = ".sourdough"` → institutional files live cleanly at `.sourdough/COMPANY.md`, `.sourdough/company.yaml`, root `AGENTS.md`, and `.agents/skills/*/SKILL.md` with zero extra repository creation friction during 30-second onboarding.
  - **Dedicated HQ Repo Mode (Multi-Repo & Non-Software Companies):** `hq_repo_id = <company-hq-repo>`, `hq_root_path = "."` → institutional files live at repository root (`COMPANY.md`, `company.yaml`, `AGENTS.md`, `.agents/skills/*/SKILL.md`, `ledger.bean`), cleanly separating company governance from `1..N` product repositories.

### 2.2 Canonical Institutional File Triad
Every company uses a self-explanatory, open-standard file structure legible to both humans and any agent harness:

```text
<hq_root>/
├── COMPANY.md                       # Pure Markdown: mission, thesis, operating principles, escalation philosophy
├── company.yaml                     # Declarative operating blueprint (clamped by PostgreSQL Hard Controls)
├── AGENTS.md                        # Org-wide working rules, repo map, verification commands (open standard)
├── .agents/
│   └── skills/
│       ├── <skill-name>/
│       │   └── SKILL.md             # YAML frontmatter + procedural runbook (open standard)
│       └── .archive/                # Reversible 30-day curated archive
└── ledger.bean                      # Optional: plain-text double-entry ledger (when GitHub accounting preset enabled)
```

### 2.3 Synchronization & Optimistic Concurrency (`blob_sha` CAS)
- **Inbound Sync:** GitHub `push` and `pull_request` webhooks targeting the HQ repository's default branch trigger immediate deterministic re-parsing of `COMPANY.md`, `company.yaml`, `AGENTS.md`, and `.agents/skills/` into cached Control Plane metadata, tagged by `last_synced_sha`.
- **Human UI Edits to `COMPANY.md`:**
  - Loading `COMPANY.md` in the `Company` UI pins the GitHub `blob_sha` in the editor draft (`draftBaseSha`).
  - Saving calls the GitHub Contents API with `sha = draftBaseSha` (failing cleanly with `409 Conflict` and diff merge prompt if updated externally).
  - By default, `owner` edits commit directly to the HQ default branch (`blob_sha` CAS); governed organizations may toggle `require_pr_for_company_md = true` in Hard Controls to open a GitHub PR instead.
  - **Agents may NEVER directly commit to `COMPANY.md` on the default branch.** Any agent-proposed change to `COMPANY.md` MUST open a GitHub PR and surface as an irreducible human approval exception.

---

## 3. Bidirectional Two-Tier Settings Algebra

Sourdough separates **Hard Security & Risk Controls** (which require `0ms` enforcement and immunity against agent self-escalation) from **Declarative Operating Blueprints** (which benefit from Git version history, diffs, and cloning across companies).

| Direction | Source of Truth | Contents | Precedence & Merge Rule |
|---|---|---|---|
| **Top-Down Hard Controls** | **PostgreSQL (`companies.hard_controls_json`, `policies`, `connectors`)** | `operational_pause`, Dynamic IAM & Permissions Boundaries, daily/monthly AI budget ceilings, financial single/daily notional limits, allowed LLM providers/models, allowed connector hosts/auth hosts, `allow_unsafe_host_compute`, maximum autonomy tier, human RBAC, WIdP keys & encrypted secrets | **Absolute Precedence (`0ms`).** Lower layers (`company.yaml`, employee overrides, run parameters) can NEVER relax, remove, or bypass a Hard Control. Deny/Block arrays combine via strict union (`block > ask > allow`). |
| **Bottom-Up Blueprint & Defaults** | **GitHub HQ (`COMPANY.md`, `company.yaml`, `AGENTS.md`, `skills/`)** | Mission & prose principles (`COMPANY.md`), Workstream definitions, Automation trigger/cron specs, Employee role rosters & avatar metadata, default model tier hints, verification oracle presets, repo-specific build/test commands | **Clamped Extension-Only.** Parsed on GitHub webhook sync and clamped strictly inside active PostgreSQL Hard Controls. If `company.yaml` requests a model, budget, or autonomy level exceeding a Hard Control, the Control Plane clamps to the ceiling and emits a structured governance warning signal. |

### Declarative `.sourdough/company.yaml` Contract (Schema v2)
```yaml
schema_version: 2
autonomy:
  default_tier: tiered_auto_merge   # Clamped by DB Hard Control max_autonomy_tier
  auto_merge_low_risk: true
employees:
  - slug: eng-lead
    display_name: "Engineering Lead"
    role_title: "Workstream Lead"
    model_tier: orchestrator
    avatar: { style: editorial, palette: slate, seed: "eng-lead" }
  - slug: independent-validator
    display_name: "Quality Validator"
    role_title: "Cross-Family Verifier"
    model_tier: validator_cross_family
    avatar: { style: editorial, palette: emerald, seed: "validator" }
workstreams:
  - slug: product-engineering
    name: "Product Engineering"
    lead: eng-lead
    repos: ["owner/product-repo"]
automations:
  - slug: github-issue-triage
    trigger: { type: github_event, events: ["issues.opened", "issue_comment.created"] }
    owner: eng-lead
    pace_cap: { max_per_hour: 10, max_open_outcomes: 15 }
```

---

## 4. Dual-Layer GitHub Write Defense

Eliminating local bare Git removes ~2,500 LOC of server scaffolding while **strengthening** security through two independent enforcement layers:

### Layer 1: Plane 1 GitHub Auth Broker & Pre-Push Gate
- **Zero Static PATs:** Neither Compute sandboxes nor Control Plane config store personal GitHub tokens. The shared Tier 0 **`GitHubAppTokenBroker`** mints an RS256 GitHub App JWT and exchanges it for a **1-hour GitHub App Installation Access Token** downscoped strictly to the intersection of:
  1. Repositories connected to the active `company_id`;
  2. Repositories and permissions permitted in the acting employee's `identity_claims_json` and IAM Permissions Boundary.
- **Pre-Push Secret, Skill & Protected-Path Gate (`/git-broker/v1/*`):**
  - Compute sandboxes push through the Plane 1 Git broker proxy authenticated solely by `run_token` (or via a Plane 1 verified git push handshake before token release).
  - Before forwarding refs to GitHub, Plane 1 inspects all added/modified text blobs (`MAX_SECRET_SCAN_FILES = 256`, `MAX_SECRET_SCAN_BLOB_BYTES = 512 KiB`, binary null-byte skip):
    - **Branch Fence:** Rejects (`403`) any agent push targeting the repository's default branch (`main`/`master`) or non-`sourdough/*` protected branches.
    - **Full-Repo Secret Blocking:** Runs hardened `foundation/scrubbing.py` (credential patterns, private keys, URL `user:pass@` userinfo, and sensitive query params `?api_key=`, `?token=`, `?X-Amz-Signature=`) across **every** modified text file, failing closed with file path and rule hint without echoing secret bytes.
    - **Skill & Protected-Path Gate:** Validates any `.agents/skills/*/SKILL.md` frontmatter and rejects unauthorized edits to governance/protected paths unless staged as a governed PR.
    - **Audit & Attribution:** Records commit SHA, branch, repository, `workload_sub`, and `run_id` in `audit_log` and `work_artifacts`.

### Layer 2: GitHub Native Enforcement
- **GitHub Rulesets / Branch Protection:** Protects `main` against force-push and direct push; requires passing GitHub Actions CI checks and configured review policy.
- **GitHub Webhooks:** Streams `push`, `pull_request`, `pull_request_review`, `check_suite`, `issues`, `issue_comment`, and `dependabot_alert` events directly into the `$0` Sensory Mesh (`HMAC-SHA256` verified per installation).

---

## 5. Five-Invariant Frontier Memory & Dual-Gate Dreaming

To provide long-horizon institutional continuity without Git commit spam, merge conflicts, memory rot, or prompt-cache invalidation, Sourdough v2 enforces five architectural invariants:

### Invariant 1: Clean Git vs. Operational Memory Split
- **GitHub HQ** holds only low-churn curated artifacts (`COMPANY.md`, `company.yaml`, `AGENTS.md`, `.agents/skills/`).
- **PostgreSQL `memory_blocks`** holds mutable operational memory scoped strictly by `company_id` RLS across three scopes:
  - `company`: Shared institutional facts, architectural decisions, active constraints.
  - `employee`: Private desk notes owned exclusively by one persistent employee (`owner_id = employee_id`).
  - `workstream`: Anchored iterative summary (`Session Intent`, `Active Context`, `Decisions Made`, `Next Steps`) maintained per Workstream.

### Invariant 2: Hard Bounded Memory Caps & Atomic Mutation
- Every `memory_block` enforces a hard ceiling (`MAX_LINES = 200`, `MAX_CHARS = 12_000` / `~2,000` tokens) to prevent context window bloat.
- Agents mutate memory exclusively through structured atomic operations (`memory.add`, `memory.replace`, `memory.remove`) backed by PostgreSQL optimistic locking (`version`) and pre-write scanning against raw secrets, prompt-injection patterns, and hidden control characters.

### Invariant 3: Frozen-Snapshot Prompt Cache Preservation
- At the start of every compute session/run, the harness materializes the actor's authorized `memory_blocks` as read-only Markdown (`MEMORY.md`, `COMPANY_MEMORY.md`) into the static session prefix.
- Mid-session `memory.*` writes persist immediately to PostgreSQL for future runs but **NEVER mutate the live session's system prompt prefix**, preserving append-only prompt cache hit rates (`>95%`).

### Invariant 4: Native PostgreSQL FTS Recall & Deterministic Artifact Trail
- Every completed run writes structured summaries and searchable transcript chunks into `session_index` indexed with a PostgreSQL `tsvector` GIN index, enabling fast on-demand `session.search(query)` recall without a separate vector database.
- Because LLM narrative summaries lose precision on exact file/PR/transaction trails, every PR, commit, external write, report, and verification receipt is recorded deterministically in `work_artifacts` and injected compactly as an explicit **Artifact Trail**.
- External memory providers may attach optionally through standard capability connectors (`v2-03`).

### Invariant 5: Dual-Gate Background Dreaming & Two-Stage Skill Curator
Background consolidation runs asynchronously ONLY when dual gates pass (`>= 24 hours` since last consolidation **AND** `>= 5` completed runs in the scope), guaranteeing zero idle token burn:
1. **Targeted Signal Extraction:** Inspects explicit human corrections (from Exception Decision `Steer` notes), recurring friction signals, and high-leverage recoveries rather than re-reading entire raw transcripts.
2. **Memory Pruning & Temporal Normalization:** Converts relative date references into absolute ISO-8601 dates, resolves contradictory facts, deduplicates entries, and compacts every `memory_block` well below its 200-line ceiling.
3. **Skill Promotion & Two-Stage Curation:**
   - Promotes recurring validated procedures into a clean `.agents/skills/<name>/SKILL.md` GitHub PR subject to `skill_gate` and independent verification.
   - **Stage 1 (`>= 14` days unused):** Marks stale skills in consolidation telemetry.
   - **Stage 2 (`>= 30` days unused, not `pinned: true`, not referenced by active Automations or `AGENTS.md`):** Opens a reversible GitHub PR moving the skill into `.agents/skills/.archive/<name>/`.

---

## 6. Acceptance Oracles (Milestone 2 / 3 Gate)

1. **Flexible HQ & `COMPANY.md` CAS:** Onboarding both a 1-repo company (`.sourdough/COMPANY.md`) and a multi-repo company (dedicated HQ repo) syncs cleanly via loopback GitHub Twin; stale `blob_sha` UI saves return `409 Conflict`; agent direct pushes to `main` or `COMPANY.md` fail closed (`403`).
2. **Bidirectional Clamping:** A `company.yaml` push requesting an autonomy tier or budget above PostgreSQL `hard_controls_json` is deterministically clamped to the PostgreSQL ceiling and emits a governance warning signal.
3. **Full-Repo Pre-Push Secret Blocking:** Pushing any source, config, or markdown file containing an API key, private key, URL `user:pass@`, or `?api_key=` fails closed (`403`) without echoing raw secret bytes.
4. **Memory Bounds, Cache Freeze & Dual-Gate Dreaming:** Attempting to exceed 200 lines or inject secrets into `memory_blocks` fails cleanly; mid-session memory writes do not mutate the active session prompt prefix; `session.search` returns exact PG FTS matches; Dreaming stays dormant below `(24h AND 5 runs)` and promotes/archives skills via GitHub PR once triggered.
