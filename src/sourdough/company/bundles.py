"""Zone 2 portable company & team bundle export and transactional store hydration.

Exports a company's portable organizational template (profile, Charter, custom non-Board
roles, active company-wide shared skills, active employee roster templates, and opt-in
company-scoped curated operational memory) into an integrity-checked ZIP bundle, and
hydrates verified bundles into a fresh 16-table SQLite company store without touching
Zone 1 or Zone 3 directly.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from time import time_ns
from typing import Any

from ..errors import DomainRefused
from ..foundation import desk_fs
from ..foundation.fs_guard import read_regular_bytes_nolock
from ..foundation.portability import (
    MAX_BUNDLE_AGENTS,
    MAX_BUNDLE_PROJECTED_BYTES,
    MAX_BUNDLE_ROLES,
    MAX_BUNDLE_SINGLE_FILE_BYTES,
    MAX_BUNDLE_SKILLS,
    validate_bundle_member_path,
    validate_portable_text,
    write_portable_bundle_zip,
)
from . import access, interactions, workplace
from .vault import CompanyVault

_BUILTIN_ROLE_NAMES = frozenset({"board", "founder", "employee"})
_SAFE_ROLE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_ALLOWED_CUSTOM_ROLE_ACTIONS = frozenset(workplace.FOUNDER_ROLE_ACTIONS)
_CURATED_EXPORT_BUCKETS = ("topics", "procedures")
_SAFE_MD_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\.md$")


def _clean_single_line(value: Any, *, field_name: str, max_len: int = 160) -> str:
    if not isinstance(value, str):
        raise DomainRefused(f"Bundle field {field_name!r} must be a string")
    clean = value.strip()
    if (
        not clean
        or len(clean) > max_len
        or "\n" in clean
        or "\r" in clean
        or "\x00" in clean
    ):
        raise DomainRefused(
            f"Bundle field {field_name!r} must be a non-empty single-line string (<= {max_len} chars)"
        )
    return clean


def _sanitize_runtime_binding(raw: Any, *, label: str) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        raise DomainRefused(f"Bundle runtime_binding for {label!r} must be an object")
    provider = _clean_single_line(
        raw.get("provider"), field_name=f"{label}.provider", max_len=128
    )
    model = _clean_single_line(
        raw.get("model"), field_name=f"{label}.model", max_len=128
    )
    adapter = _clean_single_line(
        raw.get("adapter"), field_name=f"{label}.adapter", max_len=128
    )
    raw_profile = raw.get("profile_id")
    profile_id = (
        _clean_single_line(raw_profile, field_name=f"{label}.profile_id", max_len=128)
        if raw_profile is not None and str(raw_profile).strip()
        else "default"
    )
    return {
        "provider": provider,
        "model": model,
        "adapter": adapter,
        "profile_id": profile_id,
    }


def _collect_host_prefixes(*paths: Path | None) -> tuple[str, ...]:
    prefixes: list[str] = []
    for base in paths:
        if base is None:
            continue
        for variant in (str(base.resolve()), str(base.absolute())):
            clean = variant.rstrip("/")
            if clean and clean not in prefixes:
                prefixes.append(clean)
    prefixes.sort(key=len, reverse=True)
    return tuple(prefixes)


def _read_scope_manifest_strict(abs_root: Path) -> dict[str, str]:
    """Fail-closed read of .harness/scope_manifest.json under an already-held desk_lock."""
    harness_dir = abs_root / ".harness"
    if harness_dir.is_symlink():
        raise DomainRefused(
            "Symlinked .harness directory cannot be audited for curated memory export"
        )
    manifest_path = harness_dir / "scope_manifest.json"
    if manifest_path.is_symlink():
        raise DomainRefused(
            "Symlinked .harness/scope_manifest.json cannot be trusted for curated memory export"
        )
    if not manifest_path.exists():
        return {}
    if not manifest_path.is_file():
        raise DomainRefused(
            ".harness/scope_manifest.json must be a regular file for curated memory export"
        )
    try:
        raw = desk_fs.read_text_strict(
            abs_root, manifest_path, label=".harness/scope_manifest.json"
        )
        parsed = json.loads(raw)
    except (DomainRefused, OSError, json.JSONDecodeError) as exc:
        raise DomainRefused(
            "Malformed or unreadable .harness/scope_manifest.json; refusing curated memory export"
        ) from exc
    if not isinstance(parsed, Mapping):
        raise DomainRefused(
            "Invalid .harness/scope_manifest.json structure; refusing curated memory export"
        )
    out: dict[str, str] = {}
    for k, v in parsed.items():
        if (
            not isinstance(k, str)
            or not isinstance(v, str)
            or not k.strip()
            or not v.strip()
        ):
            raise DomainRefused(
                "Invalid entry in .harness/scope_manifest.json; refusing curated memory export"
            )
        out[k] = v
    return out


def _collect_agent_curated_memory(
    desk_root: Path,
    *,
    agent_id: str,
    store_dir: Path,
    scrub_fn: Any,
) -> dict[str, bytes]:
    """Read company-scoped curated memory (MEMORY.md, memory/{topics,procedures}/*.md) fail-closed."""
    abs_root = desk_root.absolute()
    if not abs_root.exists():
        return {}
    root_info = os.lstat(abs_root)
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise DomainRefused(
            f"Employee Desk root for {agent_id!r} must be a non-symlink directory"
        )

    host_prefixes = _collect_host_prefixes(abs_root, store_dir)
    exported: dict[str, bytes] = {}

    with desk_fs.desk_lock(abs_root):
        scope_manifest = _read_scope_manifest_strict(abs_root)
        candidates: list[tuple[str, Path]] = []

        memory_md = abs_root / "MEMORY.md"
        if memory_md.exists() or memory_md.is_symlink():
            if "MEMORY.md" not in scope_manifest:
                candidates.append(("MEMORY.md", memory_md))

        mem_dir = abs_root / "memory"
        if mem_dir.is_symlink():
            raise DomainRefused(
                f"Symlinked memory directory in Desk for {agent_id!r} cannot be exported"
            )
        if mem_dir.exists() and mem_dir.is_dir():
            for bucket in _CURATED_EXPORT_BUCKETS:
                bdir = mem_dir / bucket
                if bdir.is_symlink():
                    raise DomainRefused(
                        f"Symlinked curated bucket memory/{bucket} for {agent_id!r} cannot be exported"
                    )
                if not bdir.exists() or not bdir.is_dir():
                    continue
                for entry in sorted(bdir.iterdir(), key=lambda p: p.name):
                    if _SAFE_MD_NAME_RE.fullmatch(entry.name) is None:
                        continue
                    rel = f"memory/{bucket}/{entry.name}"
                    if rel in scope_manifest:
                        # Members-only private channel notes are NEVER exported.
                        continue
                    candidates.append((rel, entry))

        for rel, fpath in candidates:
            linfo = os.lstat(fpath)
            if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
                raise DomainRefused(
                    f"Curated memory entry {rel!r} for {agent_id!r} must be a regular non-symlink file"
                )
            if linfo.st_nlink > 1:
                raise DomainRefused(
                    f"Hard-linked curated memory file {rel!r} for {agent_id!r} cannot be exported"
                )
            raw_bytes, _st = read_regular_bytes_nolock(
                fpath, label=rel, max_bytes=MAX_BUNDLE_SINGLE_FILE_BYTES
            )
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise DomainRefused(
                    f"Curated memory file {rel!r} for {agent_id!r} is not valid UTF-8"
                ) from exc
            validate_portable_text(
                text,
                label=f"{agent_id}/{rel}",
                host_prefixes=host_prefixes,
                scrub_fn=scrub_fn,
            )
            exported[rel] = text.encode("utf-8")

        post_manifest = _read_scope_manifest_strict(abs_root)
        if post_manifest != scope_manifest:
            raise DomainRefused(
                f"Desk scope manifest for {agent_id!r} changed concurrently during curated memory export"
            )

    return exported


def export_company_bundle(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    store_dir: Path,
    output_path: Path,
    include_curated_memory: bool = False,
    vault: CompanyVault | None = None,
) -> dict[str, Any]:
    """Export a company's portable template into a deterministic integrity-checked ZIP bundle."""
    resolved_store_dir = store_dir.absolute()
    scrub_fn = vault.scrub_text if vault is not None else None
    host_prefixes = _collect_host_prefixes(resolved_store_dir)

    company = access.get_principal(conn, company_id, company_id)
    if company["kind"] != "company":
        raise DomainRefused(f"Principal {company_id!r} is not a company")
    company_name = _clean_single_line(
        company["display_name"], field_name="company.name", max_len=160
    )
    validate_portable_text(
        company_name,
        label="company.name",
        host_prefixes=host_prefixes,
        scrub_fn=scrub_fn,
    )

    artifact_dir = resolved_store_dir / "artifacts"
    charter_text = interactions.read_company_charter(
        conn, company_id, artifact_dir=artifact_dir
    ).strip()
    if not charter_text:
        raise DomainRefused("Company Charter is empty and cannot be exported")
    validate_portable_text(
        charter_text,
        label="charter.md",
        host_prefixes=host_prefixes,
        scrub_fn=scrub_fn,
    )

    files: dict[str, bytes] = {"charter.md": (charter_text + "\n").encode("utf-8")}

    # 1. Export custom non-built-in roles with actions bounded to FOUNDER_ROLE_ACTIONS.
    role_rows = conn.execute(
        """SELECT role_id, name, action_patterns_json
             FROM role
            WHERE company_id = ?
            ORDER BY name ASC""",
        (company_id,),
    ).fetchall()
    exported_roles: list[dict[str, Any]] = []
    exported_custom_role_names: set[str] = set()
    for rrow in role_rows:
        rname = str(rrow["name"]).strip()
        if rname in _BUILTIN_ROLE_NAMES:
            continue
        if _SAFE_ROLE_NAME_RE.fullmatch(rname) is None:
            raise DomainRefused(f"Custom role name {rname!r} is not portable")
        raw_pats = json.loads(str(rrow["action_patterns_json"] or "[]"))
        if not isinstance(raw_pats, list) or not raw_pats:
            raise DomainRefused(f"Custom role {rname!r} has empty action_patterns")
        clean_pats: list[str] = []
        for pat in raw_pats:
            if isinstance(pat, Mapping):
                res_pat = str(pat.get("resource_pattern") or "*").strip() or "*"
                if res_pat != "*":
                    raise DomainRefused(
                        f"Custom role {rname!r} uses non-portable resource_pattern {res_pat!r}"
                    )
                raw_act = pat.get("action_pattern") or pat.get("action")
            else:
                raw_act = pat
            clean_pat = _clean_single_line(
                raw_act, field_name=f"role.{rname}.action", max_len=128
            )
            if clean_pat not in _ALLOWED_CUSTOM_ROLE_ACTIONS:
                raise DomainRefused(
                    f"Custom role {rname!r} action {clean_pat!r} is outside portable role bounds"
                )
            if clean_pat not in clean_pats:
                clean_pats.append(clean_pat)
        clean_pats.sort()
        exported_roles.append({"name": rname, "action_patterns": clean_pats})
        exported_custom_role_names.add(rname)

    # 2. Export ONLY active company-wide shared skills (exclude project-scoped & deprecated).
    skill_summaries = interactions.list_shared_skills_summary(conn, company_id)
    active_skill_blobs = interactions.list_active_skill_artifacts(
        conn, company_id, artifact_dir=artifact_dir, principal_id=None
    )
    exported_skills: list[dict[str, str]] = []
    for item in sorted(skill_summaries, key=lambda s: str(s["slug"])):
        if (
            item.get("status") != "active"
            or item.get("scope_kind") != "company"
            or item.get("visibility") != "company"
        ):
            continue
        slug = desk_fs.validate_slug(str(item["slug"]), "skill_slug")
        skill_md = active_skill_blobs.get(slug)
        if not skill_md:
            raise DomainRefused(
                f"Active company shared skill {slug!r} content is missing"
            )
        title = _clean_single_line(
            item.get("title") or slug, field_name=f"skills.{slug}.title", max_len=160
        )
        validate_portable_text(
            title,
            label=f"skills.{slug}.title",
            host_prefixes=host_prefixes,
            scrub_fn=scrub_fn,
        )
        validate_portable_text(
            skill_md,
            label=f"skills/{slug}/SKILL.md",
            host_prefixes=host_prefixes,
            scrub_fn=scrub_fn,
        )
        rel = f"skills/{slug}/SKILL.md"
        files[rel] = skill_md.encode("utf-8")
        exported_skills.append({"slug": slug, "title": title, "path": rel})

    # 3. Export active employee roster templates and opt-in company-scoped curated memory.
    agents = access.list_principals(conn, company_id, kind="agent", status="active")
    if not agents:
        raise DomainRefused("Company has no active employees to export")

    now = time_ns()
    active_agent_ids_for_grants = {str(a["principal_id"]) for a in agents}
    grant_rows = conn.execute(
        """SELECT g.principal_id, r.name AS role_name, g.resource_pattern, g.expires_at_ns
             FROM "grant" g
             JOIN role r
               ON r.company_id = g.company_id AND r.role_id = g.role_id
            WHERE g.company_id = ?
              AND g.revoked_at_ns IS NULL
              AND (g.expires_at_ns IS NULL OR g.expires_at_ns > ?)
            ORDER BY g.principal_id ASC, r.name ASC""",
        (company_id, now),
    ).fetchall()
    direct_grant_rows = conn.execute(
        """SELECT principal_id, action_pattern
             FROM "grant"
            WHERE company_id = ?
              AND role_id IS NULL
              AND action_pattern IS NOT NULL
              AND revoked_at_ns IS NULL
              AND (expires_at_ns IS NULL OR expires_at_ns > ?)""",
        (company_id, now),
    ).fetchall()
    for dgrow in direct_grant_rows:
        dg_pid = str(dgrow["principal_id"])
        if dg_pid in active_agent_ids_for_grants:
            raise DomainRefused(
                f"Active employee {dg_pid!r} holds non-portable direct grant {dgrow['action_pattern']!r}"
            )

    roles_by_principal: dict[str, list[str]] = {}
    for grow in grant_rows:
        pid = str(grow["principal_id"])
        rname = str(grow["role_name"]).strip()
        if pid not in active_agent_ids_for_grants:
            continue
        if rname == "board":
            raise DomainRefused(
                f"Active employee {pid!r} holds non-portable 'board' role grant"
            )
        res_pat = str(grow["resource_pattern"] or "*").strip() or "*"
        if res_pat != "*":
            raise DomainRefused(
                f"Active role grant {rname!r} for {pid!r} uses non-portable resource_pattern {res_pat!r}"
            )
        if grow["expires_at_ns"] is not None:
            raise DomainRefused(
                f"Active role grant {rname!r} for {pid!r} is time-limited and non-portable"
            )
        if rname in ("founder", "employee") or rname in exported_custom_role_names:
            roles_by_principal.setdefault(pid, [])
            if rname not in roles_by_principal[pid]:
                roles_by_principal[pid].append(rname)

    founder_agents = [
        a
        for a in agents
        if "founder" in roles_by_principal.get(str(a["principal_id"]), [])
    ]
    if len(founder_agents) != 1:
        raise DomainRefused(
            f"Portable export requires exactly one active founder agent, found {len(founder_agents)}"
        )
    founder_pid = str(founder_agents[0]["principal_id"])
    active_agent_ids = {str(a["principal_id"]) for a in agents}
    ordered_agents = [founder_agents[0]] + sorted(
        (a for a in agents if str(a["principal_id"]) != founder_pid),
        key=lambda a: str(a["principal_id"]),
    )

    exported_agents: list[dict[str, Any]] = []
    exported_pids_ci: set[str] = set()
    curated_memory_count = 0
    for agent in ordered_agents:
        pid = access.validate_principal_id(str(agent["principal_id"]), "principal_id")
        pid_ci = pid.casefold()
        if pid_ci in exported_pids_ci:
            raise DomainRefused(
                f"Cannot export case-colliding employee principal_id: {pid!r}"
            )
        exported_pids_ci.add(pid_ci)
        is_founder = pid == founder_pid
        display_name = _clean_single_line(
            agent["display_name"], field_name=f"agents.{pid}.display_name"
        )
        title = _clean_single_line(
            agent.get("title") or ("Founder & CEO" if is_founder else "Employee"),
            field_name=f"agents.{pid}.title",
        )
        validate_portable_text(
            display_name,
            label=f"agents.{pid}.display_name",
            host_prefixes=host_prefixes,
            scrub_fn=scrub_fn,
        )
        validate_portable_text(
            title,
            label=f"agents.{pid}.title",
            host_prefixes=host_prefixes,
            scrub_fn=scrub_fn,
        )
        binding = _sanitize_runtime_binding(
            agent.get("runtime_binding") or {}, label=f"agents.{pid}"
        )
        for bk, bv in binding.items():
            validate_portable_text(
                bv,
                label=f"agents.{pid}.runtime_binding.{bk}",
                host_prefixes=host_prefixes,
                scrub_fn=scrub_fn,
            )

        raw_roles = list(roles_by_principal.get(pid, []))
        if is_founder:
            if "founder" not in raw_roles:
                raise DomainRefused(
                    f"Founder agent {pid!r} is missing required 'founder' role grant"
                )
        else:
            raw_roles = [r for r in raw_roles if r != "founder"]
            if not raw_roles:
                raise DomainRefused(
                    f"Active employee {pid!r} has no portable role grants to export"
                )

        raw_mgr = str(agent.get("manager_id") or "").strip()
        if (
            is_founder
            or not raw_mgr
            or raw_mgr not in active_agent_ids
            or raw_mgr == pid
        ):
            norm_mgr = "board"
        else:
            norm_mgr = raw_mgr

        curated_paths: list[str] = []
        if include_curated_memory:
            raw_desk = str(agent.get("desk_path") or "").strip()
            if raw_desk:
                desk_root = desk_fs.resolve_desk_root(
                    resolved_store_dir, raw_desk, principal_id=pid
                )
                curated_blobs = _collect_agent_curated_memory(
                    desk_root,
                    agent_id=pid,
                    store_dir=resolved_store_dir,
                    scrub_fn=scrub_fn,
                )
                for desk_rel, blob in sorted(curated_blobs.items()):
                    bundle_rel = f"agents/{pid}/{desk_rel}"
                    validate_bundle_member_path(bundle_rel, allow_manifest=False)
                    files[bundle_rel] = blob
                    curated_paths.append(desk_rel)
                    curated_memory_count += 1

        exported_agents.append(
            {
                "principal_id": pid,
                "display_name": display_name,
                "title": title,
                "is_founder": is_founder,
                "manager_id": norm_mgr,
                "role_names": raw_roles,
                "runtime_binding": binding,
                "curated_memory_paths": curated_paths,
            }
        )

    if len(exported_roles) > MAX_BUNDLE_ROLES:
        raise DomainRefused(
            f"Exported custom role count ({len(exported_roles)}) exceeds maximum ({MAX_BUNDLE_ROLES})"
        )
    if len(exported_skills) > MAX_BUNDLE_SKILLS:
        raise DomainRefused(
            f"Exported shared skill count ({len(exported_skills)}) exceeds maximum ({MAX_BUNDLE_SKILLS})"
        )
    if len(exported_agents) > MAX_BUNDLE_AGENTS:
        raise DomainRefused(
            f"Exported active agent count ({len(exported_agents)}) exceeds maximum ({MAX_BUNDLE_AGENTS})"
        )
    per_agent_shared_bytes = (
        len(files["charter.md"])
        + sum(len(files[s["path"]]) for s in exported_skills)
        + 4096
    )
    total_curated_bytes = sum(
        len(v) for k, v in files.items() if k.startswith("agents/")
    )
    if (
        len(exported_agents) * per_agent_shared_bytes + total_curated_bytes
        > MAX_BUNDLE_PROJECTED_BYTES
    ):
        raise DomainRefused(
            f"Projected Desk footprint exceeds maximum ({MAX_BUNDLE_PROJECTED_BYTES} bytes)"
        )

    manifest: dict[str, Any] = {
        "company": {
            "name": company_name,
            "charter_path": "charter.md",
        },
        "curated_memory_included": bool(include_curated_memory),
        "roles": exported_roles,
        "skills": exported_skills,
        "agents": exported_agents,
    }
    written = write_portable_bundle_zip(output_path, manifest=manifest, files=files)
    return {
        "output_path": written["output_path"],
        "bundle_sha256": written["bundle_sha256"],
        "company_name": company_name,
        "exported_roles": [r["name"] for r in exported_roles],
        "exported_skills": [s["slug"] for s in exported_skills],
        "exported_agents": [a["principal_id"] for a in exported_agents],
        "curated_memory_included": bool(include_curated_memory),
        "curated_memory_files_count": curated_memory_count,
    }


def _toposort_employees(
    employees: list[dict[str, Any]], *, founder_pid: str
) -> list[dict[str, Any]]:
    """Order non-founder employees so every manager is hired before their reports; reject cycles."""
    by_pid = {str(e["principal_id"]): e for e in employees}
    known_ids = set(by_pid.keys()) | {founder_pid, "board"}
    indegree: dict[str, int] = {}
    children: dict[str, list[str]] = {pid: [] for pid in by_pid}

    for pid, emp in by_pid.items():
        mgr = str(emp["manager_id"])
        if mgr not in known_ids or mgr == pid:
            raise DomainRefused(
                f"Invalid manager_id {mgr!r} for imported employee {pid!r}"
            )
        if mgr in by_pid:
            indegree[pid] = 1
            children[mgr].append(pid)
        else:
            indegree[pid] = 0

    queue: deque[str] = deque(sorted(pid for pid, deg in indegree.items() if deg == 0))
    ordered: list[dict[str, Any]] = []
    while queue:
        cur = queue.popleft()
        ordered.append(by_pid[cur])
        for child in sorted(children[cur]):
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)

    if len(ordered) != len(by_pid):
        raise DomainRefused("Imported employee manager hierarchy contains a cycle")
    return ordered


def hydrate_company_from_bundle(
    conn: sqlite3.Connection,
    *,
    manifest: Mapping[str, Any],
    decoded_files: Mapping[str, str],
    store_dir: Path,
    company_name_override: str | None = None,
    company_id: str | None = None,
    initial_capital_minor: int = 0,
    runtime_binding_override: Mapping[str, Any] | None = None,
    timer_interval_seconds: int = workplace.DEFAULT_TIMER_INTERVAL_SECONDS,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Validate a verified bundle manifest and hydrate a fresh company inside the caller's write_tx."""
    ts = now_ns if now_ns is not None else time_ns()
    resolved_store_dir = store_dir.absolute()

    comp_meta = manifest.get("company")
    if not isinstance(comp_meta, Mapping):
        raise DomainRefused("Bundle manifest is missing 'company' section")
    raw_company_name = (
        company_name_override
        if company_name_override is not None and company_name_override.strip()
        else comp_meta.get("name")
    )
    company_name = _clean_single_line(
        raw_company_name, field_name="company.name", max_len=160
    )
    if str(comp_meta.get("charter_path") or "") != "charter.md":
        raise DomainRefused("Bundle manifest company.charter_path must be 'charter.md'")
    charter_text = (decoded_files.get("charter.md") or "").strip()
    if not charter_text:
        raise DomainRefused("Bundle archive is missing non-empty charter.md")

    # Validate custom roles.
    raw_roles = manifest.get("roles")
    if not isinstance(raw_roles, list):
        raise DomainRefused("Bundle manifest 'roles' must be a list")
    if len(raw_roles) > MAX_BUNDLE_ROLES:
        raise DomainRefused(
            f"Bundle declares {len(raw_roles)} roles, exceeding maximum ({MAX_BUNDLE_ROLES})"
        )
    validated_roles: list[tuple[str, list[str]]] = []
    custom_role_names: set[str] = set()
    custom_role_names_ci: set[str] = set()
    for ritem in raw_roles:
        if not isinstance(ritem, Mapping):
            raise DomainRefused("Each bundle role entry must be an object")
        rname = _clean_single_line(
            ritem.get("name"), field_name="role.name", max_len=64
        )
        rname_ci = rname.casefold()
        if (
            rname_ci in _BUILTIN_ROLE_NAMES
            or _SAFE_ROLE_NAME_RE.fullmatch(rname) is None
        ):
            raise DomainRefused(f"Disallowed or invalid custom role name: {rname!r}")
        if rname_ci in custom_role_names_ci:
            raise DomainRefused(f"Duplicate custom role name in bundle: {rname!r}")
        pats = ritem.get("action_patterns")
        if not isinstance(pats, list) or not pats:
            raise DomainRefused(f"Bundle role {rname!r} must declare action_patterns")
        clean_pats: list[str] = []
        for pat in pats:
            clean_pat = _clean_single_line(
                pat, field_name=f"role.{rname}.action", max_len=128
            )
            if clean_pat not in _ALLOWED_CUSTOM_ROLE_ACTIONS:
                raise DomainRefused(
                    f"Bundle role {rname!r} requests disallowed action {clean_pat!r}"
                )
            if clean_pat not in clean_pats:
                clean_pats.append(clean_pat)
        validated_roles.append((rname, clean_pats))
        custom_role_names.add(rname)
        custom_role_names_ci.add(rname_ci)

    # Validate shared skills and exact match with skills/* archive files.
    raw_skills = manifest.get("skills")
    if not isinstance(raw_skills, list):
        raise DomainRefused("Bundle manifest 'skills' must be a list")
    if len(raw_skills) > MAX_BUNDLE_SKILLS:
        raise DomainRefused(
            f"Bundle declares {len(raw_skills)} skills, exceeding maximum ({MAX_BUNDLE_SKILLS})"
        )
    validated_skills: list[tuple[str, str, str]] = []
    declared_skill_paths: set[str] = set()
    seen_slugs: set[str] = set()
    for sitem in raw_skills:
        if not isinstance(sitem, Mapping):
            raise DomainRefused("Each bundle skill entry must be an object")
        slug = desk_fs.validate_slug(str(sitem.get("slug") or ""), "skill_slug")
        if slug in seen_slugs:
            raise DomainRefused(f"Duplicate skill slug in bundle: {slug!r}")
        title = _clean_single_line(
            sitem.get("title") or slug, field_name=f"skills.{slug}.title", max_len=160
        )
        expected_path = f"skills/{slug}/SKILL.md"
        if str(sitem.get("path") or "") != expected_path:
            raise DomainRefused(f"Bundle skill {slug!r} path must be {expected_path!r}")
        skill_md = decoded_files.get(expected_path)
        if not skill_md or not skill_md.strip():
            raise DomainRefused(
                f"Bundle missing non-empty skill content {expected_path!r}"
            )
        seen_slugs.add(slug)
        declared_skill_paths.add(expected_path)
        validated_skills.append((slug, title, skill_md))

    actual_skill_paths = {k for k in decoded_files if k.startswith("skills/")}
    if actual_skill_paths != declared_skill_paths:
        raise DomainRefused("Bundle archive skill files do not match manifest 'skills'")

    # Validate agents, role assignments, manager DAG, and exact match with agents/* archive files.
    curated_included_flag = manifest.get("curated_memory_included")
    if type(curated_included_flag) is not bool:
        raise DomainRefused(
            "Bundle manifest 'curated_memory_included' must be a boolean"
        )
    raw_agents = manifest.get("agents")
    if not isinstance(raw_agents, list) or not raw_agents:
        raise DomainRefused("Bundle manifest 'agents' must be a non-empty list")
    if len(raw_agents) > MAX_BUNDLE_AGENTS:
        raise DomainRefused(
            f"Bundle declares {len(raw_agents)} agents, exceeding maximum ({MAX_BUNDLE_AGENTS})"
        )
    per_agent_shared_bytes = (
        len(charter_text.encode("utf-8"))
        + sum(len(md.encode("utf-8")) for _slug, _title, md in validated_skills)
        + 4096
    )
    total_curated_bytes = sum(
        len(v.encode("utf-8"))
        for k, v in decoded_files.items()
        if k.startswith("agents/")
    )
    projected_footprint = len(raw_agents) * per_agent_shared_bytes + total_curated_bytes
    if projected_footprint > MAX_BUNDLE_PROJECTED_BYTES:
        raise DomainRefused(
            f"Bundle projected Desk footprint ({projected_footprint} bytes) exceeds maximum ({MAX_BUNDLE_PROJECTED_BYTES} bytes)"
        )

    binding_override = (
        _sanitize_runtime_binding(runtime_binding_override, label="override")
        if runtime_binding_override is not None
        else None
    )
    allowed_non_founder_roles = {"employee"} | custom_role_names
    allowed_founder_roles = {"founder", "employee"} | custom_role_names

    seen_pids: set[str] = set()
    seen_pids_ci: set[str] = set()
    reserved_pids_ci = {"board", "board-owner", "service-system"}
    if company_id is not None and company_id.strip():
        reserved_pids_ci.add(company_id.strip().casefold())
    founder_entry: dict[str, Any] | None = None
    non_founders: list[dict[str, Any]] = []
    declared_agent_files: set[str] = set()
    curated_memory_by_agent: dict[str, dict[str, str]] = {}

    for aitem in raw_agents:
        if not isinstance(aitem, Mapping):
            raise DomainRefused("Each bundle agent entry must be an object")
        pid = access.validate_principal_id(
            str(aitem.get("principal_id") or ""), "principal_id"
        )
        pid_ci = pid.casefold()
        if pid_ci in reserved_pids_ci:
            raise DomainRefused(f"Bundle agent uses reserved principal_id: {pid!r}")
        if pid in seen_pids or pid_ci in seen_pids_ci:
            raise DomainRefused(
                f"Duplicate or case-colliding principal_id in bundle: {pid!r}"
            )
        seen_pids.add(pid)
        seen_pids_ci.add(pid_ci)
        is_founder = bool(aitem.get("is_founder"))
        if type(aitem.get("is_founder")) is not bool:
            raise DomainRefused(f"Bundle agent {pid!r} is_founder must be a boolean")
        display_name = _clean_single_line(
            aitem.get("display_name"), field_name=f"agents.{pid}.display_name"
        )
        title = _clean_single_line(aitem.get("title"), field_name=f"agents.{pid}.title")
        mgr_id = _clean_single_line(
            aitem.get("manager_id") or "board",
            field_name=f"agents.{pid}.manager_id",
            max_len=64,
        )
        raw_role_names = aitem.get("role_names")
        if not isinstance(raw_role_names, list) or not raw_role_names:
            raise DomainRefused(f"Bundle agent {pid!r} must declare role_names")
        clean_roles: list[str] = []
        allowed_set = allowed_founder_roles if is_founder else allowed_non_founder_roles
        for rn in raw_role_names:
            clean_rn = _clean_single_line(
                rn, field_name=f"agents.{pid}.role", max_len=64
            )
            if clean_rn not in allowed_set:
                raise DomainRefused(
                    f"Bundle agent {pid!r} declares disallowed or unknown role {clean_rn!r}"
                )
            if clean_rn not in clean_roles:
                clean_roles.append(clean_rn)
        if is_founder and "founder" not in clean_roles:
            raise DomainRefused(f"Bundle founder {pid!r} must hold 'founder' role")

        binding = (
            dict(binding_override)
            if binding_override is not None
            else _sanitize_runtime_binding(
                aitem.get("runtime_binding"), label=f"agents.{pid}"
            )
        )

        raw_curated = aitem.get("curated_memory_paths")
        if not isinstance(raw_curated, list):
            raise DomainRefused(
                f"Bundle agent {pid!r} curated_memory_paths must be a list"
            )
        if not curated_included_flag and raw_curated:
            raise DomainRefused(
                f"Bundle agent {pid!r} declares curated_memory_paths while curated_memory_included is false"
            )
        agent_mem: dict[str, str] = {}
        seen_agent_rel_ci: set[str] = set()
        for rel in raw_curated:
            if not isinstance(rel, str):
                raise DomainRefused(
                    f"Bundle agent {pid!r} curated_memory_paths entries must be strings"
                )
            rel_ci = rel.casefold()
            if rel_ci in seen_agent_rel_ci:
                raise DomainRefused(
                    f"Bundle agent {pid!r} declares duplicate or case-colliding memory path {rel!r}"
                )
            seen_agent_rel_ci.add(rel_ci)
            bundle_rel = f"agents/{pid}/{rel}"
            validate_bundle_member_path(bundle_rel, allow_manifest=False)
            if bundle_rel not in decoded_files:
                raise DomainRefused(
                    f"Bundle missing curated memory file declared for {pid!r}: {bundle_rel!r}"
                )
            declared_agent_files.add(bundle_rel)
            agent_mem[rel] = decoded_files[bundle_rel]
        curated_memory_by_agent[pid] = agent_mem

        normalized_agent = {
            "principal_id": pid,
            "display_name": display_name,
            "title": title,
            "is_founder": is_founder,
            "manager_id": mgr_id,
            "role_names": clean_roles,
            "runtime_binding": binding,
        }
        if is_founder:
            if founder_entry is not None:
                raise DomainRefused("Bundle cannot declare multiple founder agents")
            if mgr_id != "board":
                raise DomainRefused("Bundle founder manager_id must be 'board'")
            founder_entry = normalized_agent
        else:
            non_founders.append(normalized_agent)

    if founder_entry is None:
        raise DomainRefused("Bundle must declare exactly one founder agent")

    actual_agent_files = {k for k in decoded_files if k.startswith("agents/")}
    if actual_agent_files != declared_agent_files:
        raise DomainRefused(
            "Bundle archive agent memory files do not match manifest 'agents'"
        )

    founder_pid = str(founder_entry["principal_id"])
    ordered_employees = _toposort_employees(non_founders, founder_pid=founder_pid)

    # All validation passed -> hydrate SQLite company store atomically inside caller's write_tx.
    founded = workplace.found_company(
        conn,
        company_name=company_name,
        store_dir=resolved_store_dir,
        founder_runtime_binding=founder_entry["runtime_binding"],
        founder_display_name=founder_entry["display_name"],
        founder_title=founder_entry["title"],
        company_id=company_id,
        founder_id=founder_pid,
        initial_capital_minor=initial_capital_minor,
        company_mandate=charter_text,
        timer_interval_seconds=timer_interval_seconds,
        now_ns=ts,
    )
    cid = str(founded["company"]["principal_id"])
    board_id = str(founded["board"]["principal_id"])

    # Create custom roles and grant any extra custom roles declared on the founder.
    created_role_ids: dict[str, str] = {}
    for rname, pats in validated_roles:
        role_rec = access.create_role(
            conn,
            cid,
            name=rname,
            action_patterns=pats,
            created_by=board_id,
            now_ns=ts,
        )
        created_role_ids[rname] = str(role_rec["role_id"])

    for rname in founder_entry["role_names"]:
        if rname in created_role_ids:
            access.issue_grant(
                conn,
                cid,
                principal_id=founder_pid,
                granted_by=board_id,
                role_id=created_role_ids[rname],
                enforce_attenuation=False,
                now_ns=ts,
            )

    # Install Board-approved company-wide shared skills.
    artifact_dir = resolved_store_dir / "artifacts"
    installed_skills: list[str] = []
    for slug, title, skill_md in validated_skills:
        interactions.apply_skill_artifact_decision(
            conn,
            cid,
            proposal={
                "slug": slug,
                "delta_kind": "ADD",
                "audience_scope": "company",
                "title": title,
                "rendered_skill_md": skill_md,
            },
            requester_id=board_id,
            decider_id=board_id,
            artifact_dir=artifact_dir,
            now_ns=ts,
        )
        installed_skills.append(slug)

    # Hire non-founder employees in topological manager order.
    hired_ids: list[str] = []
    for emp in ordered_employees:
        resolved_mgr = (
            board_id if emp["manager_id"] == "board" else str(emp["manager_id"])
        )
        workplace.hire_employee(
            conn,
            cid,
            hired_by=board_id,
            manager_id=resolved_mgr,
            principal_id=str(emp["principal_id"]),
            display_name=str(emp["display_name"]),
            title=str(emp["title"]),
            runtime_binding=emp["runtime_binding"],
            store_dir=resolved_store_dir,
            role_names=tuple(emp["role_names"]),
            now_ns=ts,
        )
        hired_ids.append(str(emp["principal_id"]))

    return {
        "company_id": cid,
        "company_name": company_name,
        "board_id": board_id,
        "founder_id": founder_pid,
        "agent_ids": [founder_pid, *hired_ids],
        "custom_roles": [rname for rname, _ in validated_roles],
        "installed_skills": installed_skills,
        "curated_memory_by_agent": curated_memory_by_agent,
    }


__all__ = [
    "export_company_bundle",
    "hydrate_company_from_bundle",
]
