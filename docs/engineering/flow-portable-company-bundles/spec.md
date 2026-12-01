# Portable Company & Team Bundle Export/Import (`flow-portable-company-bundles`)

## 1. Intent

Enable operators to export a Sourdough company's portable organizational template—company profile, Charter, custom roles, Board-approved company-wide shared skills, active employee roster templates, and optional company-scoped curated operational memory—into a deterministic, integrity-checked `.zip` bundle and import it cleanly into a brand-new company store on the same or another machine.

## 2. Authority & Data Boundaries

- **Included by default (`include_curated_memory=False`):**
  - Company display name and Company Charter (`charter.md`).
  - Custom non-built-in roles (`role` rows excluding `board`, `founder`, `employee`), restricted to non-Board action patterns within `FOUNDER_ROLE_ACTIONS`.
  - Active company-wide shared skills (`kind='skill'`, `visibility='company'`, `published_from_desk_hash != 'deprecated'`) stored as `skills/<slug>/SKILL.md`.
  - Active employee roster templates (`principal_id`, `display_name`, `title`, `is_founder`, `manager_id`, role assignments, and sanitized 4-field `runtime_binding` without host paths or credentials).
- **Opt-in curated memory (`include_curated_memory=True`):**
  - Only `MEMORY.md` and `memory/{topics,procedures}/*.md` per active employee Desk.
  - Every candidate file is read under `desk_lock`, checked against `.harness/scope_manifest.json`, verified as a regular non-symlink, non-hardlinked UTF-8 file, and validated against host absolute paths, `.harness`/daily-log references, and credential patterns. Any finding fails closed (`DomainRefused`).
- **Strictly excluded (`NEVER_EXPORT`):**
  - Members-only scoped files listed in `.harness/scope_manifest.json`.
  - Project-scoped or deprecated shared skills (`visibility != 'company'` or deprecated).
  - Ephemeral task notes (`memory/tasks/*.md`), daily episodic logs (`memory/YYYY-MM-DD.md`), `.harness/**` (sessions, offloaded logs, version snapshots, runtime scratch), Desk projections (`AGENTS.md`, `skills/**`, which are regenerated on import), SQLite operational history (`inbox`, `event`, `message`, `approval`, `ledger_entry`, `gateway_call`), and Vault secrets.
- **Untrusted bundle import defenses:**
  - Rejects symlinks, non-regular archive files, oversized archives (`> 8 MiB`), excessive file counts (`> 512`), per-file (`> 1 MiB`) and cumulative uncompressed (`> 16 MiB`) streaming limits (zip-bomb defense even with spoofed headers), encrypted entries, duplicate members, directory/symlink zip entries, path traversal (`..`, leading `/`, backslashes, drive letters), non-allowlisted paths, and `manifest.json` file-set or SHA-256 mismatches.
  - Re-runs host-path, private-reference, and secret-pattern validation on all imported text and manifest metadata.
  - Prevents privilege escalation by rejecting built-in role overrides, `"board"` role assignments on agents, wildcard or Board-only actions in custom roles, unknown/cyclic `manager_id` graphs, and overwriting an existing store.

## 3. Architecture & 3-Zone Compliance

- **Tier 0 (`src/sourdough/foundation/portability.py`):** Pure archive path allowlisting, portable text validation, deterministic atomic ZIP writing (`write_portable_bundle_zip`), and bounded streaming verification (`read_and_verify_portable_bundle_zip`). Zero `company`, `agent`, `external`, or `sqlite3` imports.
- **Zone 2 (`src/sourdough/company/bundles.py`):** SQLite export (`export_company_bundle`) and transactional store hydration (`hydrate_company_from_bundle`), zero `agent`/`external` imports.
- **Tier 2 (`src/sourdough/resident.py`, `src/sourdough/cli.py`):** `export_company_bundle_store`, `import_company_bundle_store` (holding `WriterLease`, hydrating SQLite, writing verified curated memory, projecting every Desk's `AGENTS.md` and `skills/`, rebuilding FTS5 indexes, and checkpointing WAL), and `sourdough export-bundle` / `sourdough import-bundle` CLI commands.

## 4. Acceptance Criteria & Verification

- Unit suite (`tests/unit/test_portable_company_bundles.py`):
  - Clean default export excludes curated memory; opt-in export includes `MEMORY.md` and company-scoped `topics`/`procedures` while strictly excluding `members`-scoped notes, `memory/tasks/`, daily logs, `.harness/**`, project skills, and deprecated skills.
  - Fail-closed export when a candidate curated file contains a secret, host path, private `.harness` reference, or symlink.
  - Fail-closed import on zip-slip traversal, symlink entry, tampered SHA-256, undeclared extra file, zip-bomb size limit, Board/wildcard role escalation, cyclic managers, and existing target store.
  - Full export -> import round-trip rebuilds Desk projections (`AGENTS.md`, `skills/<slug>/SKILL.md`), company roles/roster, and FTS5 curated memory search.
- Connected flow (`tests/flows/flow-portable-company-bundles/test_flow.py`):
  - End-to-end founding, skill approval, employee hiring, curated + members-only memory seeding, CLI `export-bundle` -> CLI `import-bundle` into a clean store, and verification via a live `ResidentCompanyService` and `ControlPlaneClient` projection check.
