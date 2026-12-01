"""Deterministic ($0) unit tests for Board Client observability & skill/memory governance."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.company import (
    CompanyGateway,
    InMemoryCompanyVault,
    events,
    inbox,
    interactions,
    workplace,
)
from sourdough.company.control_plane import projections
from sourdough.company.memory_index import MemoryIndexStore
from sourdough.foundation import desk_fs
from sourdough.foundation.contracts import CallerPrincipal
from sourdough.foundation.storage import initialize_core_schema, open_writer, write_tx


class GovernanceObservabilityUiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store_path = self.root / "company.sqlite"
        self.conn = open_writer(self.store_path)
        initialize_core_schema(self.conn)
        self.vault = InMemoryCompanyVault({})
        self.gateway = CompanyGateway(
            conn=self.conn, store_dir=self.root, vault=self.vault
        )
        with write_tx(self.conn):
            boot = workplace.found_company(
                self.conn,
                company_name="Governance Co",
                store_dir=self.root,
                initial_capital_minor=2_000_000,
                founder_runtime_binding={
                    "provider": "scripted",
                    "model": "scripted",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
            )
        self.cid = str(boot["company"]["principal_id"])
        self.board_id = str(boot["board"]["principal_id"])
        self.founder_id = str(boot["founder"]["principal_id"])
        self.founder_desk = desk_fs.resolve_desk_root(
            self.root, str(boot["founder"]["desk_path"]), principal_id=self.founder_id
        )
        self.board = CallerPrincipal(
            company_id=self.cid, principal_id=self.board_id, kind="board"
        )
        self.founder = CallerPrincipal(
            company_id=self.cid, principal_id=self.founder_id, kind="agent"
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_org_projection_surfaces_company_and_project_skills_with_rollback(
        self,
    ) -> None:
        """build_org_projection exposes company-wide and project-scoped skills and reflects skill.rollback."""
        t0 = time_ns()
        with write_tx(self.conn):
            proj_ch = interactions.ensure_channel(
                self.conn,
                self.cid,
                kind="project",
                name="alpha-research",
                visibility="members",
                members=(self.board_id, self.founder_id),
                created_by=self.board_id,
            )
        proj_cid = str(proj_ch["channel_id"])

        # Propose & approve one company-wide skill and one project-scoped skill.
        with write_tx(self.conn):
            apr_co = interactions.propose_skill_artifact(
                self.conn,
                self.cid,
                requester_id=self.founder_id,
                slug="daily-brief",
                delta_kind="ADD",
                audience_scope="company",
                title="Daily Briefing Protocol",
                description="Concise daily company brief",
                instructions="## When to Use\nDaily.\n## When NOT to Use\nNever on outage.\n## Procedure\n1. Summarize.",
                source_episode_refs=["ep_daily_1"],
                negative_triggers=["During active incident outage"],
                falsification_criteria=[
                    "Brief exceeds 10 lines or misses top priority"
                ],
                now_ns=t0,
            )
            interactions.decide_approval(
                self.conn,
                self.cid,
                approval_id=str(apr_co["approval_id"]),
                expected_revision=1,
                decision="approve",
                decider_id=self.board_id,
                resolution={"note": "Approve company skill"},
                artifact_dir=self.root / "artifacts",
                now_ns=t0 + 1,
            )

            apr_pr = interactions.propose_skill_artifact(
                self.conn,
                self.cid,
                requester_id=self.founder_id,
                slug="alpha-checklist",
                delta_kind="ADD",
                audience_scope="project",
                channel_id=proj_cid,
                title="Alpha Project Checklist",
                description="Project-scoped validation routine",
                instructions="## When to Use\nIn alpha-research.\n## When NOT to Use\nPublic channels.\n## Procedure\n1. Check.",
                source_episode_refs=["ep_alpha_1"],
                negative_triggers=["General company broadcasts"],
                falsification_criteria=["Checklist misses verification sign-off"],
                now_ns=t0 + 3,
            )
            interactions.decide_approval(
                self.conn,
                self.cid,
                approval_id=str(apr_pr["approval_id"]),
                expected_revision=1,
                decision="approve",
                decider_id=self.board_id,
                resolution={"note": "Approve project skill"},
                artifact_dir=self.root / "artifacts",
                now_ns=t0 + 4,
            )

        org = projections.build_org_projection(
            self.conn,
            self.cid,
            artifact_dir=self.root / "artifacts",
            store_dir=self.root,
        )
        by_slug = {s["slug"]: s for s in org["shared_skills"]}
        self.assertEqual(set(by_slug.keys()), {"daily-brief", "alpha-checklist"})
        self.assertEqual(by_slug["daily-brief"]["scope_kind"], "company")
        self.assertEqual(by_slug["daily-brief"]["status"], "active")
        self.assertEqual(by_slug["alpha-checklist"]["scope_kind"], "project")
        self.assertEqual(by_slug["alpha-checklist"]["channel_name"], "alpha-research")
        self.assertEqual(by_slug["alpha-checklist"]["revision"], 1)

        # Board rolls back rev-1 project skill via CompanyGateway -> deprecated at rev 2.
        rb = self.gateway.call(
            self.board,
            "skill.rollback",
            {
                "slug": "alpha-checklist",
                "expected_revision": 1,
                "reason": "Pause alpha checklist",
            },
            call_id="c-skill-rb-1",
        )
        self.assertTrue(rb.ok, rb)

        org_after = projections.build_org_projection(
            self.conn,
            self.cid,
            artifact_dir=self.root / "artifacts",
            store_dir=self.root,
        )
        after_by_slug = {s["slug"]: s for s in org_after["shared_skills"]}
        self.assertEqual(after_by_slug["alpha-checklist"]["status"], "deprecated")
        self.assertEqual(after_by_slug["alpha-checklist"]["revision"], 2)

    def test_desk_rollback_memory_board_only_conflict_guard_privacy_and_fts_rebuild(
        self,
    ) -> None:
        """desk.rollback_memory enforces Board-only auth, running-shift conflict check, members-only preservation, and FTS5 sync."""
        # Seed snapshot v1, newer MEMORY.md, daily log, and a members-only private topic note!
        desk_fs.write_private_file(
            self.founder_desk, "MEMORY.md", "# V1 Memory\nRESTORE_TARGET_MARKER\n"
        )
        snap_dir = self.founder_desk / ".harness" / "versions" / "1796000000_snap1"
        snap_dir.mkdir(parents=True, exist_ok=True)
        (snap_dir / "MEMORY.md").write_text(
            "# V1 Memory\nRESTORE_TARGET_MARKER\n", encoding="utf-8"
        )
        desk_fs.write_private_file(
            self.founder_desk, "MEMORY.md", "# V2 Bad Memory\nCORRUPTED_DRIFT_MARKER\n"
        )
        desk_fs.write_private_file(
            self.founder_desk,
            "memory/topics/priv-secret-name.md",
            "# Private\nKEEP_PRIVATE_NOTE_INTACT\n",
        )
        desk_fs.record_file_scope(
            self.founder_desk,
            "memory/topics/priv-secret-name.md",
            "ch_members_only_1234567890ab",
        )
        desk_fs.write_dream_state(
            self.founder_desk,
            {
                "last_dream_at_ns": 1_796_000_000_000_000_000,
                "completed_shifts_since_dream": 2,
                "last_version_id": "1796000000_snap1",
            },
        )

        # 1. Non-sensitive memory summary exposes shifts + version IDs but ZERO private filenames/content!
        detail = projections.build_agent_detail_projection(
            self.conn, self.cid, self.founder_id, store_dir=self.root
        )
        ms = detail["desk_workspace"]["memory_summary"]
        self.assertEqual(ms["completed_shifts_since_dream"], 2)
        self.assertEqual(ms["last_version_id"], "1796000000_snap1")
        self.assertIn("1796000000_snap1", ms["available_version_ids"])
        self.assertNotIn("priv-secret-name", json.dumps(detail))
        self.assertNotIn("KEEP_PRIVATE_NOTE_INTACT", json.dumps(detail))

        # 2. Agent caller is DENIED desk.rollback_memory!
        t0 = time_ns()
        with write_tx(self.conn):
            ev = events.publish_event(
                self.conn,
                self.cid,
                topic="message:posted",
                producer_domain="core",
                actor_id=self.board_id,
                resource_ref="company:test",
                target_ids=(self.founder_id,),
                correlation_id="c-run",
                payload={"body": "work"},
                occurred_at_ns=t0,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.cid,
                agent_id=self.founder_id,
                event_id=ev["event_id"],
                topic="message:posted",
                priority_tier=1,
                resource_ref="company:test",
                payload={"body": "work"},
                correlation_id="c-run",
                now_ns=t0,
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.cid, agent_id=self.founder_id, now_ns=t0 + 1
            )
        assert claimed is not None
        item, _ = claimed
        agent_actor = CallerPrincipal(
            company_id=self.cid,
            principal_id=self.founder_id,
            kind="agent",
            run_id=item.run_id,
            fencing_token=item.fencing_token,
        )
        agent_deny = self.gateway.call(
            agent_actor,
            "desk.rollback_memory",
            {
                "agent_id": self.founder_id,
                "version_id": "1796000000_snap1",
                "reason": "unauthorized",
            },
            call_id="c-ag-rb",
        )
        self.assertFalse(agent_deny.ok)
        self.assertEqual(agent_deny.code, "policy_denied")

        # 3. Board caller while shift is actively running gets conflict!
        board_conflict = self.gateway.call(
            self.board,
            "desk.rollback_memory",
            {
                "agent_id": self.founder_id,
                "version_id": "1796000000_snap1",
                "reason": "rollback while running",
            },
            call_id="c-bd-conflict",
        )
        self.assertFalse(board_conflict.ok)
        self.assertEqual(board_conflict.code, "conflict")

        # 4. Complete shift -> Board rollback succeeds, restores MEMORY.md, preserves members-only note, rebuilds FTS5!
        with write_tx(self.conn):
            inbox.complete_inbox_item(
                self.conn,
                self.cid,
                item_id=item.item_id,
                run_id=item.run_id,
                outcome=inbox.RunOutcome(
                    status="completed",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                ),
                now_ns=t0 + 10,
            )
        board_ok = self.gateway.call(
            self.board,
            "desk.rollback_memory",
            {
                "agent_id": self.founder_id,
                "version_id": "1796000000_snap1",
                "reason": "Revert bad consolidation",
            },
            call_id="c-bd-ok",
        )
        self.assertTrue(board_ok.ok, board_ok)
        assert board_ok.data is not None
        self.assertEqual(board_ok.data["version_id"], "1796000000_snap1")
        self.assertEqual(board_ok.data["restored_file_count"], 1)
        self.assertNotIn("restored_files", board_ok.data)
        self.assertNotIn("priv-secret-name", json.dumps(board_ok.data))

        self.assertIn(
            "RESTORE_TARGET_MARKER",
            (self.founder_desk / "MEMORY.md").read_text(encoding="utf-8"),
        )
        self.assertEqual(
            (self.founder_desk / "memory" / "topics" / "priv-secret-name.md").read_text(
                encoding="utf-8"
            ),
            "# Private\nKEEP_PRIVATE_NOTE_INTACT\n",
        )
        fts = MemoryIndexStore(self.root).search(
            self.cid, self.founder_id, self.founder_desk, "RESTORE_TARGET_MARKER"
        )
        self.assertGreaterEqual(len(fts["matches"]), 1)

        # 5. build_meta_payload lists both skill.rollback and desk.rollback_memory and forwards diagnostics!
        meta = projections.build_meta_payload(
            self.conn,
            self.cid,
            store_key="test-store",
            incarnation_id="inc-1",
            daemon_pid=1234,
            resident_health={
                "running": True,
                "ticks_completed": 5,
                "runs_executed": 2,
                "last_tick_at_ns": t0,
                "last_error": None,
                "sleep_state": "awake",
                "wake_count": 1,
                "last_wake_reason": "timer",
                "last_good_tick_at_ns": t0,
                "recovered_runs_count": 0,
                "last_dream_skip_reason": "cooldown_active",
                "memory_finalizer_error_count": 1,
            },
        )
        self.assertIn("desk.rollback_memory", meta["supported_commands"])
        self.assertIn("skill.rollback", meta["supported_commands"])
        self.assertEqual(
            meta["resident_health"]["last_dream_skip_reason"], "cooldown_active"
        )
        self.assertEqual(meta["resident_health"]["memory_finalizer_error_count"], 1)


if __name__ == "__main__":
    unittest.main()
