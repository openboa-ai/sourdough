# Charter & Employee Desks

**Purpose:** Configure an autonomous organization's mandate, shared procedures, verification rules, and per-employee desks entirely as versioned files inside the single company Git repository (`/repo`), using standard open agent-harness conventions.

---

## Single-Repository Layout (`/repo`)

```text
/repo/
├── CHARTER.md                           # Institutional purpose, hard rules & strategic objectives (Board-protected)
├── AGENTS.md                            # Shared company operating instructions (work-branch + SoD merge)
├── .agents/
│   └── skills/
│       └── <skill-name>/SKILL.md        # Shared institutional procedures & playbooks
├── .sourdough/
│   ├── checks.json                      # Deterministic repo checks executed by Plane 1 SandboxBranchVerifier (Board-protected)
│   └── protected_paths.json             # Additional Board-only protected merge paths (Board-protected)
├── company/
│   ├── widgets/*.json                   # Declarative company dashboard layouts
│   └── ...                              # Shared company deliverables, specs, reports & assets
└── agents/
    └── <agent_id>/                      # 100% employee-owned Desk (direct push to main allowed by pre-receive)
        ├── AGENTS.md                    # Employee's personal operating checklist
        ├── MEMORY.md                    # Curated durable memory (<= 200 lines / 16 KiB; > 50% deletion -> review branch)
        ├── memory/                      # Detailed episodic notes & logs
        └── .agents/skills/              # Employee-local draft or personal skills
```

---

## Governance & Guardrails

- **Board-Protected Governance Files:** `CHARTER.md`, `.sourdough/checks.json`, `.sourdough/protected_paths.json`, and any glob declared in `.sourdough/protected_paths.json` can only be merged into `default_branch` by a Board actor (`company.publish` + `LocalGitRepoStore` `repo_write_lock`).
- **Employee Desk Autonomy:** Inside `/repo/agents/<id>/`, the owning employee can commit and run `git push origin main` directly via `/v1/git/repo.git/*`. `pre-receive` enforces:
  1. 100% of touched paths belong to the authenticated `ShiftToken`'s own `agents/<id>/**`;
  2. Zero matches against `foundation/scrubbing.py` secret patterns;
  3. `MEMORY.md` stays within `200 lines / 16 KiB` and does not delete `> 50%` of lines (anti-wipeout diverts to `consolidation-review/<id>/<shift>`).
- **Zero Duplicate Live State:** `team.yaml` is used strictly as a Day-0 bootstrap / portable template export format (`sourdough init` / `sourdough export`). Live employee identities, policies, and bindings live exclusively in Core DB (`StateStore`).

## Check Manifest Format (`.sourdough/checks.json`)

```json
{
  "schema_version": 1,
  "require_verification_for_merge": true,
  "checks": [
    {
      "name": "policy-sanity",
      "argv": ["python3", "-c", "print('ok')"],
      "paths_glob": ["company/**"],
      "timeout_seconds": 60
    }
  ]
}
```

Set top-level `"require_verification_for_merge": true` in `default_branch:.sourdough/checks.json` to enforce Plane 1 branch verification before merges (defaults to `false`). Plane 1 always reads `.sourdough/checks.json` from `default_branch`, never from the unverified candidate branch, and executes matching checks inside an ephemeral read-only Plane 2 sandbox.
