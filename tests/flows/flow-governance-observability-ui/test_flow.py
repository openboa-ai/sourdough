"""Connected end-to-end flow for Board Client observability & skill/memory governance."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.company import InMemoryCompanyVault, interactions
from sourdough.company.control_plane.client import ControlPlaneClient
from sourdough.foundation import desk_fs
from sourdough.foundation.storage import write_tx
from sourdough.resident import ResidentCompanyService, found_company_store


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store_path = root / "company.sqlite"
            founded = found_company_store(
                store_path=store_path,
                company_name="Gov Flow Co",
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                initial_capital_minor=5_000_000,
                timer_interval_seconds=3600,
                lease_dir=root / "leases",
            )
            cid = str(founded["company"]["principal_id"])
            board_id = str(founded["board"]["principal_id"])
            founder_id = str(founded["founder"]["principal_id"])
            founder_desk = desk_fs.resolve_desk_root(
                root, str(founded["founder"]["desk_path"]), principal_id=founder_id
            )

            svc = ResidentCompanyService(
                store_path=store_path,
                company_id=cid,
                vault=InMemoryCompanyVault({}),
                lease_dir=root / "leases",
                socket_dir=root / "uds",
                start_control_plane=True,
                start_llm_proxy=False,
            )
            info = svc.start(run_background_loop=False)
            try:
                t0 = time_ns()
                # Seed an approved project skill and a Dream memory snapshot.
                with svc._lock, write_tx(svc.conn):  # noqa: SLF001
                    proj_ch = interactions.ensure_channel(
                        svc.conn,
                        cid,
                        kind="project",
                        name="desk-ops",
                        visibility="members",
                        members=(board_id, founder_id),
                        created_by=board_id,
                    )
                    apr = interactions.propose_skill_artifact(
                        svc.conn,
                        cid,
                        requester_id=founder_id,
                        slug="ops-check",
                        delta_kind="ADD",
                        audience_scope="project",
                        channel_id=str(proj_ch["channel_id"]),
                        title="Ops Check",
                        description="Project ops verification",
                        instructions="## When to Use\nOps.\n## When NOT to Use\nOff-duty.\n## Procedure\n1. Verify.",
                        source_episode_refs=["ep_ops_1"],
                        negative_triggers=["Off-duty windows"],
                        falsification_criteria=["Ops check skips verification log"],
                        now_ns=t0,
                    )
                    interactions.decide_approval(
                        svc.conn,
                        cid,
                        approval_id=str(apr["approval_id"]),
                        expected_revision=1,
                        decision="approve",
                        decider_id=board_id,
                        resolution={"note": "Approve ops skill"},
                        artifact_dir=root / "artifacts",
                        now_ns=t0 + 1,
                    )

                snap_dir = founder_desk / ".harness" / "versions" / "1796111111_v1"
                snap_dir.mkdir(parents=True, exist_ok=True)
                (snap_dir / "MEMORY.md").write_text(
                    "# Snapshot V1\nCLEAN_RESTORE_E2E\n", encoding="utf-8"
                )
                desk_fs.write_private_file(
                    founder_desk, "MEMORY.md", "# Drifted\nBAD_STATE_E2E\n"
                )

                client = ControlPlaneClient(Path(info.socket_path))
                meta = client.meta()
                self.assertIn("skill.rollback", meta["supported_commands"])
                self.assertIn("desk.rollback_memory", meta["supported_commands"])
                self.assertIn("last_dream_skip_reason", meta["resident_health"])
                self.assertEqual(
                    meta["resident_health"]["memory_finalizer_error_count"], 0
                )

                org_status, _org_etag, org = client.projection("org")
                self.assertEqual(org_status, 200)
                assert org is not None
                self.assertEqual(len(org["shared_skills"]), 1)
                self.assertEqual(org["shared_skills"][0]["slug"], "ops-check")
                self.assertEqual(org["shared_skills"][0]["scope_kind"], "project")
                self.assertEqual(org["shared_skills"][0]["channel_name"], "desk-ops")

                rb_skill_status, rb_skill = client.submit_command(
                    company_id=cid,
                    command_id="cmd-e2e-skill-rb",
                    command_type="skill.rollback",
                    payload={
                        "slug": "ops-check",
                        "expected_revision": 1,
                        "reason": "Pause ops check",
                    },
                )
                self.assertEqual(rb_skill_status, 200, rb_skill)
                self.assertEqual(rb_skill["state"], "applied", rb_skill)

                det_status, _det_etag, detail = client.projection(
                    f"agents/{founder_id}"
                )
                self.assertEqual(det_status, 200)
                assert detail is not None
                self.assertIn(
                    "1796111111_v1",
                    detail["desk_workspace"]["memory_summary"]["available_version_ids"],
                )

                rb_mem_status, rb_mem = client.submit_command(
                    company_id=cid,
                    command_id="cmd-e2e-desk-rb",
                    command_type="desk.rollback_memory",
                    payload={
                        "agent_id": founder_id,
                        "version_id": "1796111111_v1",
                        "reason": "Restore verified baseline",
                    },
                )
                self.assertEqual(rb_mem_status, 200, rb_mem)
                self.assertEqual(rb_mem["state"], "applied", rb_mem)
                receipt = client.command_receipt("cmd-e2e-desk-rb")
                self.assertEqual(receipt["state"], "applied", receipt)
                self.assertEqual(receipt["command_id"], "cmd-e2e-desk-rb")

                # Verify an in-progress (prepared) rollback reports non-terminal state='accepted' (never 'denied').
                with svc._lock, write_tx(svc.conn):  # noqa: SLF001
                    svc.conn.execute(
                        """INSERT INTO gateway_call (
                               company_id, call_id, actor_id, run_id, action, resource_ref,
                               decision, effect_state, dispatch_count, idempotency_key,
                               request_redacted_json, response_redacted_json, error_code,
                               created_at_ns, updated_at_ns
                           ) VALUES (?, 'cmd-e2e-in-flight-rb', ?, NULL, 'desk.rollback_memory', ?,
                                     'allow', 'prepared', 0, NULL, '{}', NULL, NULL, ?, ?)""",
                        (cid, board_id, f"desk:{founder_id}", t0 + 10, t0 + 10),
                    )
                pending_receipt = client.command_receipt("cmd-e2e-in-flight-rb")
                self.assertEqual(pending_receipt["status"], "found", pending_receipt)
                self.assertEqual(pending_receipt["state"], "accepted", pending_receipt)
                self.assertEqual(
                    pending_receipt["disposition"], "prepared", pending_receipt
                )
                self.assertIn(
                    "CLEAN_RESTORE_E2E",
                    (founder_desk / "MEMORY.md").read_text(encoding="utf-8"),
                )
            finally:
                svc.stop()


if __name__ == "__main__":
    unittest.main()
