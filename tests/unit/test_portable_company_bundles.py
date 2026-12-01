"""Deterministic ($0) unit tests for portable company & team bundle export/import."""

from __future__ import annotations

import json
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from time import time_ns

from sourdough.company import (
    InMemoryCompanyVault,
    access,
    interactions,
    workplace,
)
from sourdough.company.memory_index import MemoryIndexStore
from sourdough.errors import DomainRefused, LeaseLost
from sourdough.foundation import desk_fs, portability
from sourdough.foundation.storage import hold_company_writer, scoped_reader, write_tx
from sourdough.resident import (
    export_company_bundle_store,
    found_company_store,
    import_company_bundle_store,
)


def _seed_source_company(root: Path) -> dict[str, object]:
    """Create a rich source company with custom role, 2 agents, company/project/deprecated skills, and mixed memory."""
    t0 = time_ns()
    store_path = root / "company.sqlite"
    founded = found_company_store(
        store_path=store_path,
        company_name="Acme Portable Co",
        founder_runtime_binding={
            "provider": "openai_codex",
            "model": "gpt-6-luna",
            "adapter": "codex_cli",
            "profile_id": "default",
        },
        founder_display_name="Alice Founder",
        founder_title="Founder & CEO",
        company_id="co-src-1",
        company_mandate="Build durable, privacy-safe autonomous company workflows.",
        lease_dir=root / "leases",
        now_ns=t0,
    )
    cid = str(founded["company"]["principal_id"])
    board_id = str(founded["board"]["principal_id"])
    founder_id = str(founded["founder"]["principal_id"])

    from sourdough.foundation.storage import open_writer

    conn = open_writer(store_path)
    try:
        with write_tx(conn):
            # Custom non-Board role.
            access.create_role(
                conn,
                cid,
                name="research_lead",
                action_patterns=(
                    "company.status",
                    "channel.post",
                    "channel.read",
                    "artifact.publish",
                    "artifact.read",
                    "desk.read",
                    "desk.write",
                    "desk.list",
                    "desk.search",
                ),
                created_by=board_id,
                now_ns=t0 + 1,
            )
            # Active employee managed by founder.
            emp = workplace.hire_employee(
                conn,
                cid,
                hired_by=board_id,
                manager_id=founder_id,
                principal_id="agent-analyst",
                display_name="Bob Analyst",
                title="Lead Analyst",
                runtime_binding={
                    "provider": "gemini",
                    "model": "gemini-2.5-flash",
                    "adapter": "gemini_cli",
                    "profile_id": "research",
                },
                store_dir=root,
                role_names=("employee", "research_lead"),
                now_ns=t0 + 2,
            )
            # Retired employee (must NOT be exported).
            retired = workplace.hire_employee(
                conn,
                cid,
                hired_by=board_id,
                manager_id=founder_id,
                principal_id="agent-former",
                display_name="Former Staff",
                title="Former",
                runtime_binding={
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=root,
                role_names=("employee",),
                now_ns=t0 + 3,
            )
            workplace.retire_employee(
                conn,
                cid,
                principal_id=str(retired["principal"]["principal_id"]),
                retired_by=board_id,
                now_ns=t0 + 4,
            )
            # Members-only project channel.
            proj_ch = interactions.ensure_channel(
                conn,
                cid,
                kind="project",
                name="secret-deal",
                visibility="members",
                members=(board_id, founder_id),
                created_by=board_id,
                now_ns=t0 + 5,
            )
            # 1) Active company-wide shared skill -> MUST export.
            apr_co = interactions.propose_skill_artifact(
                conn,
                cid,
                requester_id=founder_id,
                slug="weekly-review",
                delta_kind="ADD",
                audience_scope="company",
                title="Weekly Review Cadence",
                description="Standard company weekly review",
                instructions="## When to Use\nEvery Monday.\n## Procedure\n1. Review metrics.",
                source_episode_refs=["ep-1"],
                negative_triggers=["During outage"],
                falsification_criteria=["Skips top risks"],
                now_ns=t0 + 6,
            )
            interactions.decide_approval(
                conn,
                cid,
                approval_id=str(apr_co["approval_id"]),
                decider_id=board_id,
                expected_revision=1,
                decision="approve",
                artifact_dir=root / "artifacts",
                now_ns=t0 + 7,
            )
            # 2) Deprecated company skill -> MUST NOT export.
            apr_dep = interactions.propose_skill_artifact(
                conn,
                cid,
                requester_id=founder_id,
                slug="legacy-flow",
                delta_kind="ADD",
                audience_scope="company",
                title="Legacy Flow",
                description="Deprecated routine",
                instructions="## Procedure\n1. Legacy.",
                source_episode_refs=["ep-2"],
                negative_triggers=["Always"],
                falsification_criteria=["Superseded"],
                now_ns=t0 + 8,
            )
            interactions.decide_approval(
                conn,
                cid,
                approval_id=str(apr_dep["approval_id"]),
                decider_id=board_id,
                expected_revision=1,
                decision="approve",
                artifact_dir=root / "artifacts",
                now_ns=t0 + 9,
            )
            interactions.rollback_skill_artifact(
                conn,
                cid,
                slug="legacy-flow",
                actor_id=board_id,
                expected_revision=1,
                reason="Retired legacy workflow",
                now_ns=t0 + 10,
            )
            # 3) Project-scoped skill -> MUST NOT export.
            apr_proj = interactions.propose_skill_artifact(
                conn,
                cid,
                requester_id=founder_id,
                slug="secret-deal-check",
                delta_kind="ADD",
                audience_scope="project",
                channel_id=str(proj_ch["channel_id"]),
                title="Secret Deal Checklist",
                description="Private project routine",
                instructions="## Procedure\n1. Check NDA.",
                source_episode_refs=["ep-3"],
                negative_triggers=["Public channels"],
                falsification_criteria=["Leaks NDA"],
                now_ns=t0 + 11,
            )
            interactions.decide_approval(
                conn,
                cid,
                approval_id=str(apr_proj["approval_id"]),
                decider_id=board_id,
                expected_revision=1,
                decision="approve",
                artifact_dir=root / "artifacts",
                now_ns=t0 + 12,
            )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    # Seed Founder & Analyst Desks with curated + excluded files.
    founder_desk = root / "desks" / founder_id
    analyst_id = str(emp["principal"]["principal_id"])
    analyst_desk = root / "desks" / analyst_id

    desk_fs.write_private_file(
        founder_desk, "MEMORY.md", "# Founder Memory\nCOMPANY_CORE_PRINCIPLE\n"
    )
    desk_fs.write_private_file(
        founder_desk,
        "memory/topics/company-cadence.md",
        "# Cadence\nPORTABLE_TOPIC_OK\n",
    )
    desk_fs.write_private_file(
        founder_desk,
        "memory/procedures/incident-triage.md",
        "# Triage\nPORTABLE_PROCEDURE_OK\n",
    )
    # Members-only scoped note -> NEVER exported even with include_curated_memory=True!
    desk_fs.write_private_file(
        founder_desk,
        "memory/topics/private-deal.md",
        "# Deal\nPRIVATE_MEMBERS_ONLY_MUST_NOT_EXPORT\n",
    )
    desk_fs.record_file_scope(
        founder_desk, "memory/topics/private-deal.md", "ch_secret_deal"
    )
    # Ephemeral task note, daily log, and .harness session -> NEVER exported!
    desk_fs.write_private_file(
        founder_desk,
        "memory/tasks/ticket-123.md",
        "# Task\nEPHEMERAL_TASK_EXCLUDED\n",
    )
    desk_fs.write_private_file(
        founder_desk,
        "memory/2026-12-01.md",
        "## 2026-12-01\nDAILY_EPISODE_MUST_NOT_EXPORT\n",
        mode="append",
    )
    sess = founder_desk / ".harness" / "sessions" / "ch_general.jsonl"
    sess.parent.mkdir(parents=True, exist_ok=True)
    sess.write_text('{"role":"user","content":"SESSION_SECRET"}\n', encoding="utf-8")

    desk_fs.write_private_file(
        analyst_desk, "MEMORY.md", "# Analyst Memory\nANALYST_PORTABLE_NOTE\n"
    )

    return {
        "store_path": store_path,
        "company_id": cid,
        "founder_id": founder_id,
        "analyst_id": analyst_id,
        "founder_desk": founder_desk,
        "analyst_desk": analyst_desk,
    }


class PortableCompanyBundlesTests(unittest.TestCase):
    def test_default_vs_opt_in_export_and_full_import_round_trip(self) -> None:
        """Default export omits curated memory; opt-in exports company curated memory only and round-trips cleanly."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "src_company"
            src_dir.mkdir(parents=True, exist_ok=True)
            seeded = _seed_source_company(src_dir)
            store_path = Path(str(seeded["store_path"]))
            cid = str(seeded["company_id"])

            # 1) Default export: include_curated_memory=False.
            default_zip = root / "default_bundle.zip"
            exp_def = export_company_bundle_store(
                store_path=store_path,
                company_id=cid,
                output_path=default_zip,
                include_curated_memory=False,
            )
            self.assertEqual(exp_def["exported_roles"], ["research_lead"])
            self.assertEqual(exp_def["exported_skills"], ["weekly-review"])
            self.assertEqual(
                exp_def["exported_agents"], ["agent-founder", "agent-analyst"]
            )
            self.assertFalse(exp_def["curated_memory_included"])
            self.assertEqual(exp_def["curated_memory_files_count"], 0)
            with zipfile.ZipFile(default_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertEqual(
                    names,
                    {"manifest.json", "charter.md", "skills/weekly-review/SKILL.md"},
                )

            # 2) Opt-in export: include_curated_memory=True.
            curated_zip = root / "curated_bundle.zip"
            exp_cur = export_company_bundle_store(
                store_path=store_path,
                company_id=cid,
                output_path=curated_zip,
                include_curated_memory=True,
            )
            self.assertTrue(exp_cur["curated_memory_included"])
            self.assertEqual(exp_cur["curated_memory_files_count"], 4)
            with zipfile.ZipFile(curated_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("agents/agent-founder/MEMORY.md", names)
                self.assertIn(
                    "agents/agent-founder/memory/topics/company-cadence.md", names
                )
                self.assertIn(
                    "agents/agent-founder/memory/procedures/incident-triage.md", names
                )
                self.assertIn("agents/agent-analyst/MEMORY.md", names)
                # Strictly excluded files must NEVER appear in archive!
                self.assertNotIn(
                    "agents/agent-founder/memory/topics/private-deal.md", names
                )
                self.assertNotIn(
                    "agents/agent-founder/memory/tasks/ticket-123.md", names
                )
                self.assertFalse(any("2026-12-01" in n for n in names))
                self.assertFalse(any(".harness" in n for n in names))
                self.assertFalse(any("secret-deal-check" in n for n in names))
                self.assertFalse(any("legacy-flow" in n for n in names))
                self.assertFalse(any("agent-former" in n for n in names))

            # 3) Full import into brand-new clean destination store with runtime binding override.
            dst_dir = root / "dst_company"
            dst_store = dst_dir / "company.sqlite"
            imported = import_company_bundle_store(
                bundle_path=curated_zip,
                store_path=dst_store,
                company_name="Imported Portable Co",
                company_id="co-dst-1",
                runtime_binding_override={
                    "provider": "scripted",
                    "model": "scripted-v1",
                    "adapter": "scripted",
                    "profile_id": "imported",
                },
                lease_dir=root / "dst_leases",
            )
            self.assertEqual(imported["company_id"], "co-dst-1")
            self.assertEqual(imported["company_name"], "Imported Portable Co")
            self.assertEqual(imported["custom_roles"], ["research_lead"])
            self.assertEqual(imported["installed_skills"], ["weekly-review"])
            self.assertEqual(imported["agent_ids"], ["agent-founder", "agent-analyst"])
            self.assertEqual(imported["imported_curated_memory_files"], 4)

            # Verify SQLite state, Desk projections, curated memory, and FTS5 index!
            with scoped_reader(dst_store) as rconn:
                charter = interactions.read_company_charter(
                    rconn, "co-dst-1", artifact_dir=dst_dir / "artifacts"
                )
                self.assertIn("privacy-safe autonomous company", charter)
                analyst = access.get_principal(rconn, "co-dst-1", "agent-analyst")
                self.assertEqual(analyst["manager_id"], "agent-founder")
                self.assertEqual(analyst["desk_path"], "desks/agent-analyst")
                self.assertEqual(analyst["runtime_binding"]["adapter"], "scripted")
                skills = interactions.list_shared_skills_summary(rconn, "co-dst-1")
                self.assertEqual([s["slug"] for s in skills], ["weekly-review"])

            dst_founder_desk = dst_dir / "desks" / "agent-founder"
            self.assertTrue((dst_founder_desk / "AGENTS.md").is_file())
            self.assertTrue(
                (dst_founder_desk / "skills" / "weekly-review" / "SKILL.md").is_file()
            )
            self.assertFalse(
                (dst_founder_desk / "memory" / "topics" / "private-deal.md").exists()
            )
            fts = MemoryIndexStore(dst_dir).search(
                "co-dst-1", "agent-founder", dst_founder_desk, "PORTABLE_PROCEDURE_OK"
            )
            self.assertGreaterEqual(len(fts["matches"]), 1)

            # Refuses to overwrite existing destination store!
            with self.assertRaises(DomainRefused):
                import_company_bundle_store(
                    bundle_path=curated_zip,
                    store_path=dst_store,
                    lease_dir=root / "dst_leases",
                )

    def test_export_fails_closed_on_secret_host_path_private_ref_or_symlink(
        self,
    ) -> None:
        """Opt-in curated export fails closed if any exportable file contains secrets, host paths, private refs, or symlinks."""
        for case, bad_content in (
            ("secret", "API token sk-proj-1234567890abcdef1234567890abcdef"),
            ("host_path", "See /Users/alice/private/config.yaml for details"),
            ("private_ref", "Copied from .harness/sessions/ch_general.jsonl"),
            ("daily_ref", "Refer to memory/2026-12-01.md for transcript"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                src_dir = root / "src"
                src_dir.mkdir()
                seeded = _seed_source_company(src_dir)
                founder_desk = Path(str(seeded["founder_desk"]))
                desk_fs.write_private_file(
                    founder_desk, "memory/topics/bad-note.md", f"# Bad\n{bad_content}\n"
                )
                with self.assertRaises(DomainRefused):
                    export_company_bundle_store(
                        store_path=Path(str(seeded["store_path"])),
                        company_id=str(seeded["company_id"]),
                        output_path=root / "out.zip",
                        include_curated_memory=True,
                        vault=InMemoryCompanyVault({}),
                    )

        # Symlink inside memory/topics must also fail closed!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "src"
            src_dir.mkdir()
            seeded = _seed_source_company(src_dir)
            outside = root / "outside.txt"
            outside.write_text("OUTSIDE_HOST_FILE", encoding="utf-8")
            link_path = (
                Path(str(seeded["founder_desk"])) / "memory" / "topics" / "escape.md"
            )
            link_path.symlink_to(outside)
            with self.assertRaises(DomainRefused):
                export_company_bundle_store(
                    store_path=Path(str(seeded["store_path"])),
                    company_id=str(seeded["company_id"]),
                    output_path=root / "out.zip",
                    include_curated_memory=True,
                )

    def test_import_rejects_malicious_archives_tampering_and_privilege_escalation(
        self,
    ) -> None:
        """Untrusted bundle import rejects zip-slip, symlinks, tampering, extra files, bombs, Board escalation, and cycles."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "src"
            src_dir.mkdir()
            seeded = _seed_source_company(src_dir)
            good_zip = root / "good.zip"
            export_company_bundle_store(
                store_path=Path(str(seeded["store_path"])),
                company_id=str(seeded["company_id"]),
                output_path=good_zip,
                include_curated_memory=True,
            )

            # 1) Zip-slip traversal entry.
            slip_zip = root / "slip.zip"
            with zipfile.ZipFile(slip_zip, "w") as zf:
                zf.writestr("../escape.txt", "pwn")
            with self.assertRaises(DomainRefused):
                portability.read_and_verify_portable_bundle_zip(slip_zip)

            # 2) Symlink zip entry.
            sym_zip = root / "symlink.zip"
            with zipfile.ZipFile(sym_zip, "w") as zf:
                zi = zipfile.ZipInfo("charter.md")
                zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(zi, "/etc/passwd")
            with self.assertRaises(DomainRefused):
                portability.read_and_verify_portable_bundle_zip(sym_zip)

            # 3) Tampered SHA-256 on charter.md.
            tampered_zip = root / "tampered.zip"
            with (
                zipfile.ZipFile(good_zip, "r") as zin,
                zipfile.ZipFile(
                    tampered_zip, "w", compression=zipfile.ZIP_DEFLATED
                ) as zout,
            ):
                for info in zin.infolist():
                    data = zin.read(info.filename)
                    if info.filename == "charter.md":
                        data = b"TAMPERED CHARTER\n"
                    zout.writestr(info, data)
            with self.assertRaises(DomainRefused):
                portability.read_and_verify_portable_bundle_zip(tampered_zip)

            # 4) Undeclared extra file (even under allowed path).
            extra_zip = root / "extra.zip"
            with (
                zipfile.ZipFile(good_zip, "r") as zin,
                zipfile.ZipFile(
                    extra_zip, "w", compression=zipfile.ZIP_DEFLATED
                ) as zout,
            ):
                for info in zin.infolist():
                    zout.writestr(info, zin.read(info.filename))
                zout.writestr("agents/agent-founder/memory/topics/sneaky.md", "hello\n")
            with self.assertRaises(DomainRefused):
                portability.read_and_verify_portable_bundle_zip(extra_zip)

            # 5) Compression bomb exceeding MAX_BUNDLE_SINGLE_FILE_BYTES.
            bomb_zip = root / "bomb.zip"
            with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(
                    "charter.md",
                    b"A" * (portability.MAX_BUNDLE_SINGLE_FILE_BYTES + 1024),
                )
            with self.assertRaises(DomainRefused):
                portability.read_and_verify_portable_bundle_zip(bomb_zip)

            # 6) Privilege escalation: custom role requesting '*' or agent requesting 'board' role.
            manifest, decoded = portability.read_and_verify_portable_bundle_zip(
                good_zip
            )
            esc_manifest = json.loads(json.dumps(manifest))
            esc_manifest["roles"].append(
                {"name": "super_admin", "action_patterns": ["*"]}
            )
            esc_zip = root / "escalate_role.zip"
            portability.write_portable_bundle_zip(
                esc_zip,
                manifest=esc_manifest,
                files={k: v.encode("utf-8") for k, v in decoded.items()},
            )
            esc_dst = root / "esc_dst" / "company.sqlite"
            with self.assertRaises(DomainRefused):
                import_company_bundle_store(
                    bundle_path=esc_zip,
                    store_path=esc_dst,
                    lease_dir=root / "leases_esc",
                )
            self.assertFalse(
                esc_dst.exists(), "Failed import must clean up partial SQLite file"
            )

            # 7) Cyclic manager hierarchy rejected and cleaned up cleanly.
            cyc_manifest = json.loads(json.dumps(manifest))
            cyc_manifest["agents"].append(
                {
                    "principal_id": "agent-cycle-b",
                    "display_name": "Cycle B",
                    "title": "Peer",
                    "is_founder": False,
                    "manager_id": "agent-analyst",
                    "role_names": ["employee"],
                    "runtime_binding": {
                        "provider": "scripted",
                        "model": "scripted",
                        "adapter": "scripted",
                        "profile_id": "default",
                    },
                    "curated_memory_paths": [],
                }
            )
            for ag in cyc_manifest["agents"]:
                if ag["principal_id"] == "agent-analyst":
                    ag["manager_id"] = "agent-cycle-b"
            cyc_zip = root / "cycle.zip"
            portability.write_portable_bundle_zip(
                cyc_zip,
                manifest=cyc_manifest,
                files={k: v.encode("utf-8") for k, v in decoded.items()},
            )
            cyc_dst = root / "cyc_dst" / "company.sqlite"
            with self.assertRaises(DomainRefused):
                import_company_bundle_store(
                    bundle_path=cyc_zip,
                    store_path=cyc_dst,
                    lease_dir=root / "leases_cyc",
                )
            self.assertFalse(
                cyc_dst.exists(), "Cyclic import must leave zero partial store"
            )

            # 8) Projection amplification DoS defense: > MAX_BUNDLE_AGENTS and > MAX_BUNDLE_PROJECTED_BYTES rejected!
            many_manifest = json.loads(json.dumps(manifest))
            for idx in range(portability.MAX_BUNDLE_AGENTS + 1):
                many_manifest["agents"].append(
                    {
                        "principal_id": f"agent-spam-{idx}",
                        "display_name": f"Spam {idx}",
                        "title": "Staff",
                        "is_founder": False,
                        "manager_id": "agent-founder",
                        "role_names": ["employee"],
                        "runtime_binding": {
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                            "profile_id": "default",
                        },
                        "curated_memory_paths": [],
                    }
                )
            many_zip = root / "too_many_agents.zip"
            portability.write_portable_bundle_zip(
                many_zip,
                manifest=many_manifest,
                files={k: v.encode("utf-8") for k, v in decoded.items()},
            )
            many_dst = root / "many_dst" / "company.sqlite"
            with self.assertRaises(DomainRefused):
                import_company_bundle_store(
                    bundle_path=many_zip,
                    store_path=many_dst,
                    lease_dir=root / "leases_many",
                )
            self.assertFalse(many_dst.exists())

            amp_manifest = json.loads(json.dumps(manifest))
            for idx in range(38):
                amp_manifest["agents"].append(
                    {
                        "principal_id": f"agent-amp-{idx}",
                        "display_name": f"Amp {idx}",
                        "title": "Staff",
                        "is_founder": False,
                        "manager_id": "agent-founder",
                        "role_names": ["employee"],
                        "runtime_binding": {
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                            "profile_id": "default",
                        },
                        "curated_memory_paths": [],
                    }
                )
            amp_files = {k: v.encode("utf-8") for k, v in decoded.items()}
            # 40 agents * 512 KiB skill = 20 MiB > 16 MiB MAX_BUNDLE_PROJECTED_BYTES!
            amp_files["skills/weekly-review/SKILL.md"] = (
                "# Large Skill\n" + ("x" * 512_000) + "\n"
            ).encode("utf-8")
            amp_zip = root / "amp_bomb.zip"
            portability.write_portable_bundle_zip(
                amp_zip,
                manifest=amp_manifest,
                files=amp_files,
            )
            amp_dst = root / "amp_dst" / "company.sqlite"
            with self.assertRaises(DomainRefused):
                import_company_bundle_store(
                    bundle_path=amp_zip,
                    store_path=amp_dst,
                    lease_dir=root / "leases_amp",
                )
            # 9) Case-colliding agent IDs (e.g. 'Agent-Founder' vs 'agent-founder') rejected before hydration!
            ci_manifest = json.loads(json.dumps(manifest))
            ci_manifest["agents"].append(
                {
                    "principal_id": "Agent-Founder",
                    "display_name": "Impostor Founder",
                    "title": "Staff",
                    "is_founder": False,
                    "manager_id": "agent-founder",
                    "role_names": ["employee"],
                    "runtime_binding": {
                        "provider": "scripted",
                        "model": "scripted",
                        "adapter": "scripted",
                        "profile_id": "default",
                    },
                    "curated_memory_paths": [],
                }
            )
            ci_zip = root / "case_collide.zip"
            portability.write_portable_bundle_zip(
                ci_zip,
                manifest=ci_manifest,
                files={k: v.encode("utf-8") for k, v in decoded.items()},
            )
            ci_dst = root / "ci_dst" / "company.sqlite"
            with self.assertRaises(DomainRefused):
                import_company_bundle_store(
                    bundle_path=ci_zip,
                    store_path=ci_dst,
                    lease_dir=root / "leases_ci",
                )
            self.assertFalse(ci_dst.exists())

            self.assertFalse(amp_dst.exists())

    def test_corrupt_scope_manifest_store_overwrite_lease_cleanup_and_archive_size_cap(
        self,
    ) -> None:
        """Regressions: malformed scope_manifest fails closed, export guards store, import cleanup respects lease, and writer enforces compressed archive cap."""
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "src"
            src_dir.mkdir()
            seeded = _seed_source_company(src_dir)
            src_store = Path(str(seeded["store_path"]))
            cid = str(seeded["company_id"])
            founder_desk = Path(str(seeded["founder_desk"]))

            # 1) Export refuses to overwrite source SQLite DB, WAL, or internal desks/artifacts!
            with self.assertRaises(DomainRefused):
                export_company_bundle_store(
                    store_path=src_store,
                    company_id=cid,
                    output_path=src_store,
                )
            with self.assertRaises(DomainRefused):
                export_company_bundle_store(
                    store_path=src_store,
                    company_id=cid,
                    output_path=Path(f"{src_store}-wal"),
                )
            with self.assertRaises(DomainRefused):
                export_company_bundle_store(
                    store_path=src_store,
                    company_id=cid,
                    output_path=src_dir / "desks" / "bundle.zip",
                )
            with self.assertRaises(DomainRefused):
                export_company_bundle_store(
                    store_path=src_store,
                    company_id=cid,
                    output_path=src_dir / "company.lock",
                )
            # Source DB header must still be intact SQLite!
            self.assertEqual(src_store.read_bytes()[:16], b"SQLite format 3\x00")

            # Produce a valid bundle first for import lease test.
            good_zip = root / "good.zip"
            export_company_bundle_store(
                store_path=src_store,
                company_id=cid,
                output_path=good_zip,
                include_curated_memory=True,
            )

            # 2) Corrupt .harness/scope_manifest.json MUST fail closed (never leak members-only private-deal.md).
            manifest_file = founder_desk / ".harness" / "scope_manifest.json"
            manifest_file.write_text("{corrupt-json", encoding="utf-8")
            with self.assertRaises(DomainRefused):
                export_company_bundle_store(
                    store_path=src_store,
                    company_id=cid,
                    output_path=root / "leaked.zip",
                    include_curated_memory=True,
                )
            self.assertFalse((root / "leaked.zip").exists())

            # 3) Concurrent import failing to acquire writer lease must NOT delete existing/owned store files!
            race_dir = root / "race_dst"
            race_dir.mkdir()
            race_store = race_dir / "company.sqlite"
            lease_dir = root / "race_leases"
            with hold_company_writer(
                race_store, "co-winner", lease_directory=lease_dir
            ):
                # Winner owns lease and has already created desks/artifacts; loser must raise LeaseLost without deleting them!
                (race_dir / "desks" / "agent-founder").mkdir(parents=True)
                marker_file = race_dir / "desks" / "agent-founder" / "WINNER.txt"
                marker_file.write_text("KEEP", encoding="utf-8")
                with self.assertRaises(LeaseLost):
                    import_company_bundle_store(
                        bundle_path=good_zip,
                        store_path=race_store,
                        lease_dir=lease_dir,
                    )
                self.assertTrue(
                    marker_file.exists(),
                    "Loser import must not delete winner's Desk files without owning the lease",
                )

            # 4) Writer enforces MAX_BUNDLE_ARCHIVE_BYTES before publishing!
            capped_zip = root / "too_big.zip"
            with patch.object(portability, "MAX_BUNDLE_ARCHIVE_BYTES", 64):
                with self.assertRaises(DomainRefused):
                    portability.write_portable_bundle_zip(
                        capped_zip,
                        manifest={
                            "company": {"name": "Cap Co", "charter_path": "charter.md"},
                            "curated_memory_included": False,
                            "roles": [],
                            "skills": [],
                            "agents": [],
                        },
                        files={"charter.md": b"A" * 512},
                    )
            self.assertFalse(capped_zip.exists())
            self.assertEqual(list(root.glob(".too_big.zip.*.tmp")), [])

    def test_scoped_role_grant_fails_closed_and_preexisting_empty_dirs_cleaned_on_failed_import(
        self,
    ) -> None:
        """Resource-scoped role grants are rejected instead of widened, and pre-existing empty desks/artifacts stay clean on failed import."""
        from sourdough.foundation.storage import open_writer

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "src"
            src_dir.mkdir()
            seeded = _seed_source_company(src_dir)
            src_store = Path(str(seeded["store_path"]))
            cid = str(seeded["company_id"])

            # Produce a valid bundle before modifying source grants.
            good_zip = root / "good.zip"
            export_company_bundle_store(
                store_path=src_store,
                company_id=cid,
                output_path=good_zip,
                include_curated_memory=True,
            )

            # 1) Add a resource-scoped role grant on an active employee -> export MUST fail closed!
            conn = open_writer(src_store)
            try:
                with write_tx(conn):
                    role = access.create_role(
                        conn,
                        cid,
                        name="scoped_hirer",
                        action_patterns=("principal.hire",),
                        created_by="board-owner",
                    )
                    access.issue_grant(
                        conn,
                        cid,
                        principal_id="agent-analyst",
                        granted_by="board-owner",
                        role_id=str(role["role_id"]),
                        resource_pattern="dept:restricted",
                        enforce_attenuation=False,
                    )
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()

            with self.assertRaises(DomainRefused):
                export_company_bundle_store(
                    store_path=src_store,
                    company_id=cid,
                    output_path=root / "widened.zip",
                )
            self.assertFalse((root / "widened.zip").exists())

            # 2) Pre-existing empty desks/ and artifacts/ stay empty and .sourdough-indexes is removed
            #    when import fails on a later employee's oversized MEMORY.md or mid-way during FTS indexing!
            from unittest.mock import patch

            manifest, decoded = portability.read_and_verify_portable_bundle_zip(
                good_zip
            )
            bad_decoded = dict(decoded)
            bad_decoded["agents/agent-analyst/MEMORY.md"] = (
                "x\n" * 400
            )  # exceeds 200-line Desk cap on 2nd employee
            bad_zip = root / "oversized_memory.zip"
            portability.write_portable_bundle_zip(
                bad_zip,
                manifest=manifest,
                files={k: v.encode("utf-8") for k, v in bad_decoded.items()},
            )

            dst_dir = root / "precreated_dst"
            (dst_dir / "desks").mkdir(parents=True)
            (dst_dir / "artifacts").mkdir(parents=True)
            dst_store = dst_dir / "company.sqlite"
            lease_dir = root / "retry_leases"

            with self.assertRaises(DomainRefused):
                import_company_bundle_store(
                    bundle_path=bad_zip,
                    store_path=dst_store,
                    company_id="co-fail-mem",
                    lease_dir=lease_dir,
                )
            self.assertFalse(dst_store.exists())
            self.assertFalse((dst_dir / ".sourdough-indexes").exists())
            self.assertTrue((dst_dir / "desks").is_dir())
            self.assertEqual(list((dst_dir / "desks").iterdir()), [])
            self.assertTrue((dst_dir / "artifacts").is_dir())
            self.assertEqual(list((dst_dir / "artifacts").iterdir()), [])

            # Also verify cleanup removes .sourdough-indexes/<cid>/memory_fts.sqlite if rebuild fails on 2nd agent!
            orig_rebuild = MemoryIndexStore.rebuild_agent_index
            calls = {"n": 0}

            def _fail_second_rebuild(
                self_idx: MemoryIndexStore, *args: object, **kwargs: object
            ) -> int:
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("simulated index disk failure")
                return orig_rebuild(self_idx, *args, **kwargs)  # type: ignore[arg-type]

            with patch.object(
                MemoryIndexStore,
                "rebuild_agent_index",
                autospec=True,
                side_effect=_fail_second_rebuild,
            ):
                with self.assertRaises(OSError):
                    import_company_bundle_store(
                        bundle_path=good_zip,
                        store_path=dst_store,
                        company_id="co-fail-idx",
                        lease_dir=lease_dir,
                    )
            self.assertFalse(dst_store.exists())
            self.assertFalse((dst_dir / ".sourdough-indexes").exists())

            # Retry with valid bundle succeeds immediately!
            retried = import_company_bundle_store(
                bundle_path=good_zip,
                store_path=dst_store,
                lease_dir=lease_dir,
            )
            self.assertEqual(retried["installed_skills"], ["weekly-review"])

            # 3) Active employee with all role grants revoked MUST fail closed (never silently widen to 'employee')!
            revoked_dir = root / "revoked_src"
            revoked_dir.mkdir()
            revoked_seed = _seed_source_company(revoked_dir)
            revoked_store = Path(str(revoked_seed["store_path"]))
            revoked_cid = str(revoked_seed["company_id"])
            rconn = open_writer(revoked_store)
            try:
                with write_tx(rconn):
                    access.revoke_all_principal_grants(
                        rconn, revoked_cid, "agent-analyst", now_ns=time_ns()
                    )
                rconn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                rconn.close()
            with self.assertRaises(DomainRefused):
                export_company_bundle_store(
                    store_path=revoked_store,
                    company_id=revoked_cid,
                    output_path=root / "revoked_widened.zip",
                )
            self.assertFalse((root / "revoked_widened.zip").exists())

            # 4) Active employee with a time-limited role grant MUST fail closed (never turn temporary grant permanent)!
            expiring_dir = root / "expiring_src"
            expiring_dir.mkdir()
            expiring_seed = _seed_source_company(expiring_dir)
            expiring_store = Path(str(expiring_seed["store_path"]))
            expiring_cid = str(expiring_seed["company_id"])
            econn = open_writer(expiring_store)
            try:
                now_val = time_ns()
                with write_tx(econn):
                    emp_role = access.find_role_by_name(econn, expiring_cid, "employee")
                    assert emp_role is not None
                    access.revoke_all_principal_grants(
                        econn, expiring_cid, "agent-analyst", now_ns=now_val
                    )
                    access.issue_grant(
                        econn,
                        expiring_cid,
                        principal_id="agent-analyst",
                        granted_by="board-owner",
                        role_id=str(emp_role["role_id"]),
                        expires_at_ns=now_val + 3_600 * 1_000_000_000,
                        enforce_attenuation=False,
                        now_ns=now_val + 1,
                    )
                econn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                econn.close()
            with self.assertRaises(DomainRefused):
                export_company_bundle_store(
                    store_path=expiring_store,
                    company_id=expiring_cid,
                    output_path=root / "expiring_widened.zip",
                )
            self.assertFalse((root / "expiring_widened.zip").exists())

            # 5) Export refuses to race with an active resident writer holding the store WriterLease!
            live_lease_dir = root / "live_export_leases"
            with hold_company_writer(src_store, cid, lease_directory=live_lease_dir):
                with self.assertRaises(LeaseLost):
                    export_company_bundle_store(
                        store_path=src_store,
                        company_id=cid,
                        output_path=root / "raced_export.zip",
                        include_curated_memory=True,
                        lease_dir=live_lease_dir,
                    )
            self.assertFalse((root / "raced_export.zip").exists())

            # 6) Cross-process canonical Desk flock prevents private-note export race even with mismatched lease_dir!
            import os
            import subprocess
            import sys

            sync_dir = root / "sync_src"
            sync_dir.mkdir()
            sync_seed = _seed_source_company(sync_dir)
            sync_store = Path(str(sync_seed["store_path"]))
            sync_cid = str(sync_seed["company_id"])
            founder_desk = Path(str(sync_seed["founder_desk"]))
            child_code = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "from sourdough.foundation import desk_fs\n"
                "desk = Path(sys.argv[1])\n"
                "with desk_fs.desk_lock(desk):\n"
                "    desk_fs.write_private_file(desk, 'memory/topics/raced-private.md', '# Secret\\nCROSS_PROC_PRIVATE\\n')\n"
                "    print('READY', flush=True)\n"
                "    time.sleep(0.35)\n"
                "    desk_fs.record_file_scope(desk, 'memory/topics/raced-private.md', 'ch_cross_proc')\n"
            )
            env = dict(os.environ)
            src_pkg = str(Path(__file__).resolve().parents[2] / "src")
            env["PYTHONPATH"] = (
                f"{src_pkg}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_pkg
            )
            with subprocess.Popen(
                [sys.executable, "-c", child_code, str(founder_desk)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            ) as proc:
                try:
                    assert proc.stdout is not None
                    ready_line = proc.stdout.readline().strip()
                    self.assertEqual(ready_line, "READY")
                    synced_zip = root / "cross_proc_synced.zip"
                    export_company_bundle_store(
                        store_path=sync_store,
                        company_id=sync_cid,
                        output_path=synced_zip,
                        include_curated_memory=True,
                        lease_dir=root / "separate_lease_dir",
                    )
                    rc = proc.wait(timeout=10)
                    self.assertEqual(rc, 0)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
            with zipfile.ZipFile(synced_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertNotIn(
                    "agents/agent-founder/memory/topics/raced-private.md", names
                )


if __name__ == "__main__":
    unittest.main()
