"""Connected E2E flow: CLI export-bundle -> CLI import-bundle -> live ResidentCompanyService & ControlPlaneClient."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from time import time_ns

from sourdough import cli
from sourdough.company import access, interactions, workplace
from sourdough.company.control_plane import ControlPlaneClient
from sourdough.company.memory_index import MemoryIndexStore
from sourdough.foundation import desk_fs
from sourdough.foundation.storage import open_writer, write_tx
from sourdough.resident import ResidentCompanyService, found_company_store


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "source"
            src_dir.mkdir(parents=True, exist_ok=True)
            src_store = src_dir / "company.sqlite"
            t0 = time_ns()

            founded = found_company_store(
                store_path=src_store,
                company_name="Template Source Co",
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                company_id="co-src-e2e",
                company_mandate="Operate cleanly and transfer knowledge safely across teams.",
                lease_dir=root / "leases",
                now_ns=t0,
            )
            cid = str(founded["company"]["principal_id"])
            board_id = str(founded["board"]["principal_id"])
            founder_id = str(founded["founder"]["principal_id"])

            conn = open_writer(src_store)
            try:
                with write_tx(conn):
                    access.create_role(
                        conn,
                        cid,
                        name="ops_specialist",
                        action_patterns=(
                            "company.status",
                            "channel.post",
                            "channel.read",
                            "desk.read",
                            "desk.write",
                        ),
                        created_by=board_id,
                        now_ns=t0 + 1,
                    )
                    workplace.hire_employee(
                        conn,
                        cid,
                        hired_by=board_id,
                        manager_id=founder_id,
                        principal_id="agent-ops",
                        display_name="Ops Engineer",
                        title="Operations",
                        runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                            "profile_id": "default",
                        },
                        store_dir=src_dir,
                        role_names=("employee", "ops_specialist"),
                        now_ns=t0 + 2,
                    )
                    apr = interactions.propose_skill_artifact(
                        conn,
                        cid,
                        requester_id=founder_id,
                        slug="handoff-checklist",
                        delta_kind="ADD",
                        audience_scope="company",
                        title="Shift Handoff Checklist",
                        description="Company-wide shift handoff routine",
                        instructions="## Procedure\n1. Record open items before shift end.",
                        source_episode_refs=["ep-handoff-1"],
                        negative_triggers=["Emergency shutdown"],
                        falsification_criteria=["Drops active owner"],
                        now_ns=t0 + 3,
                    )
                    interactions.decide_approval(
                        conn,
                        cid,
                        approval_id=str(apr["approval_id"]),
                        decider_id=board_id,
                        expected_revision=1,
                        decision="approve",
                        artifact_dir=src_dir / "artifacts",
                        now_ns=t0 + 4,
                    )
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()

            src_founder_desk = src_dir / "desks" / founder_id
            desk_fs.write_private_file(
                src_founder_desk,
                "MEMORY.md",
                "# Source Index\nHANDOFF_BUNDLE_MARKER\n",
            )
            desk_fs.write_private_file(
                src_founder_desk,
                "memory/topics/private-only.md",
                "# Restricted\nDO_NOT_EXPORT_E2E\n",
            )
            desk_fs.record_file_scope(
                src_founder_desk, "memory/topics/private-only.md", "ch_private_e2e"
            )

            bundle_path = root / "company-template.zip"
            buf_exp = io.StringIO()
            with redirect_stdout(buf_exp):
                rc_exp = cli.main(
                    [
                        "export-bundle",
                        str(src_store),
                        "--company-id",
                        cid,
                        "--output",
                        str(bundle_path),
                        "--include-curated-memory",
                    ]
                )
            self.assertEqual(rc_exp, 0)
            exp_payload = json.loads(buf_exp.getvalue())
            self.assertTrue(exp_payload["ok"])
            self.assertEqual(exp_payload["exported_skills"], ["handoff-checklist"])
            self.assertEqual(exp_payload["curated_memory_files_count"], 1)

            dst_dir = root / "imported"
            dst_store = dst_dir / "company.sqlite"
            buf_imp = io.StringIO()
            with redirect_stdout(buf_imp):
                rc_imp = cli.main(
                    [
                        "import-bundle",
                        str(bundle_path),
                        "--store",
                        str(dst_store),
                        "--company-name",
                        "Cloned Template Co",
                        "--company-id",
                        "co-dst-e2e",
                        "--lease-dir",
                        str(root / "dst_leases"),
                    ]
                )
            self.assertEqual(rc_imp, 0)
            imp_payload = json.loads(buf_imp.getvalue())
            self.assertTrue(imp_payload["ok"])
            self.assertEqual(imp_payload["company_id"], "co-dst-e2e")
            self.assertEqual(imp_payload["installed_skills"], ["handoff-checklist"])
            self.assertEqual(imp_payload["imported_curated_memory_files"], 1)

            # Boot live ResidentCompanyService on the imported store and verify via Control Plane!
            sock_dir = root / "sockets"
            sock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            svc = ResidentCompanyService(
                store_path=dst_store,
                company_id="co-dst-e2e",
                socket_dir=sock_dir,
                lease_dir=root / "dst_leases",
                start_control_plane=True,
                start_llm_proxy=False,
            )
            info = svc.start(run_background_loop=False)
            try:
                client = ControlPlaneClient(Path(info.socket_path))
                meta = client.meta()
                self.assertEqual(meta["company_name"], "Cloned Template Co")

                org_status, _etag, org = client.projection("org")
                self.assertEqual(org_status, 200)
                assert org is not None
                self.assertEqual(
                    [s["slug"] for s in org["shared_skills"]], ["handoff-checklist"]
                )
                roster_ids = {r["agent_id"] for r in org["roster"]}
                self.assertEqual(roster_ids, {"agent-founder", "agent-ops"})

                dst_founder_desk = dst_dir / "desks" / "agent-founder"
                self.assertTrue(
                    (
                        dst_founder_desk / "skills" / "handoff-checklist" / "SKILL.md"
                    ).is_file()
                )
                self.assertFalse(
                    (
                        dst_founder_desk / "memory" / "topics" / "private-only.md"
                    ).exists()
                )
                fts = MemoryIndexStore(dst_dir).search(
                    "co-dst-e2e",
                    "agent-founder",
                    dst_founder_desk,
                    "HANDOFF_BUNDLE_MARKER",
                )
                self.assertGreaterEqual(len(fts["matches"]), 1)
            finally:
                svc.stop()


if __name__ == "__main__":
    unittest.main()
