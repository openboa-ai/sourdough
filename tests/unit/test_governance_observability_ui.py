"""Deterministic ($0) unit tests for Board Client observability & skill/memory governance."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from time import time_ns
from unittest.mock import patch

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

    def test_rollback_fences_shift_admission_and_recovers_stranded_prepared_call(
        self,
    ) -> None:
        """In-flight desk.rollback_memory blocks shift admission until restore & index rebuild finish."""
        t0 = time_ns()
        snap_dir = self.founder_desk / ".harness" / "versions" / "1796000001_fence"
        snap_dir.mkdir(parents=True, exist_ok=True)
        (snap_dir / "MEMORY.md").write_text("# Fenced\nCLEAN_FENCE\n", encoding="utf-8")
        desk_fs.write_private_file(
            self.founder_desk, "MEMORY.md", "# Live\nSTALE_FENCE\n"
        )

        # Queue a due shift for founder before triggering rollback.
        with write_tx(self.conn):
            ev = events.publish_event(
                self.conn,
                self.cid,
                topic="message:posted",
                producer_domain="core",
                resource_ref="channel:general",
                payload={"body": "Queued while rollback executes"},
                occurred_at_ns=t0,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.cid,
                agent_id=self.founder_id,
                event_id=str(ev["event_id"]),
                topic="message:posted",
                priority_tier=1,
                resource_ref="channel:general",
                payload={"body": "Queued while rollback executes"},
                now_ns=t0,
            )

        observed_mid_claim: list[object] = []
        observed_concurrent_rb: list[str] = []
        real_rollback = desk_fs.rollback_memory_snapshot

        def _hooked_rollback(
            desk_root: Path,
            version_id: str,
            *,
            call_id: str | None = None,
            now_ns: int | None = None,
        ) -> dict[str, object]:
            # While rollback is in flight (gateway_call in 'prepared'), claim_next_inbox_item must refuse!
            with write_tx(self.conn):
                observed_mid_claim.append(
                    inbox.claim_next_inbox_item(
                        self.conn,
                        self.cid,
                        agent_id=self.founder_id,
                        now_ns=t0 + 1,
                    )
                )
            dup = self.gateway.call(
                self.board,
                "desk.rollback_memory",
                {
                    "agent_id": self.founder_id,
                    "version_id": version_id,
                    "reason": "Concurrent duplicate rollback",
                },
                call_id="cmd-rb-concurrent-dup",
            )
            observed_concurrent_rb.append(dup.code)
            return real_rollback(desk_root, version_id, call_id=call_id, now_ns=now_ns)

        with patch.object(
            desk_fs, "rollback_memory_snapshot", side_effect=_hooked_rollback
        ):
            res = self.gateway.call(
                self.board,
                "desk.rollback_memory",
                {
                    "agent_id": self.founder_id,
                    "version_id": "1796000001_fence",
                    "reason": "Verify shift admission fence",
                },
                call_id="cmd-rb-fence-ok",
            )
        self.assertTrue(res.ok, res)
        self.assertEqual(observed_mid_claim, [None])
        self.assertEqual(observed_concurrent_rb, ["conflict"])

        # After rollback settles, queued shift can be claimed cleanly.
        with write_tx(self.conn):
            claimed = inbox.claim_next_inbox_item(
                self.conn,
                self.cid,
                agent_id=self.founder_id,
                now_ns=t0 + 2,
            )
        self.assertIsNotNone(claimed)

    def test_pending_journal_preserved_on_restore_failure_and_reconciled_after_crash(
        self,
    ) -> None:
        """Pending recovery journal stays intact on I/O failure and stranded prepared rollbacks reconcile."""
        t0 = time_ns()
        versions_dir = self.founder_desk / ".harness" / "versions"
        backup_dir = versions_dir / "1796000002_backup"
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "MEMORY.md").write_text(
            "# Backup\nGOOD_BACKUP\n", encoding="utf-8"
        )
        desk_fs.write_private_file(
            self.founder_desk, "MEMORY.md", "# Corrupted\nPARTIAL_WRITE\n"
        )
        marker = versions_dir / "pending_commit.json"
        marker.write_text(
            json.dumps({"version_id": "1796000002_backup", "operation": "rollback"}),
            encoding="utf-8",
        )

        # Simulate transient I/O failure during pending recovery -> must propagate AND preserve marker!
        with patch.object(
            desk_fs,
            "_restore_version_snapshot_nolock",
            side_effect=OSError("simulated disk error"),
        ):
            with self.assertRaises(OSError):
                desk_fs.rollback_memory_snapshot(
                    self.founder_desk, "nonexistent_ver", now_ns=t0
                )
        self.assertTrue(
            marker.exists(), "pending_commit.json must be preserved on error"
        )

        # Simulate a stranded 'prepared' desk.rollback_memory call left after a crash.
        with write_tx(self.conn):
            self.conn.execute(
                """INSERT INTO gateway_call (
                       company_id, call_id, actor_id, run_id, action, resource_ref,
                       decision, effect_state, dispatch_count, idempotency_key,
                       request_redacted_json, response_redacted_json, error_code,
                       created_at_ns, updated_at_ns
                   ) VALUES (?, 'cmd-stranded-rb', ?, NULL, 'desk.rollback_memory', ?,
                             'allow', 'prepared', 0, NULL, '{}', NULL, NULL, ?, ?)""",
                (self.cid, self.board_id, f"desk:{self.founder_id}", t0, t0),
            )
            ev = events.publish_event(
                self.conn,
                self.cid,
                topic="message:posted",
                producer_domain="core",
                resource_ref="channel:general",
                payload={"body": "Wait for crash recovery"},
                occurred_at_ns=t0 + 1,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.cid,
                agent_id=self.founder_id,
                event_id=str(ev["event_id"]),
                topic="message:posted",
                priority_tier=1,
                resource_ref="channel:general",
                payload={"body": "Wait for crash recovery"},
                now_ns=t0 + 1,
            )
            # While stranded row is prepared, shift admission stays fenced.
            self.assertIsNone(
                inbox.claim_next_inbox_item(
                    self.conn, self.cid, agent_id=self.founder_id, now_ns=t0 + 2
                )
            )

        reconciled = self.gateway.reconcile_outbox(self.cid)
        self.assertEqual(len(reconciled), 1)
        self.assertEqual(reconciled[0]["action"], "desk.rollback_memory")
        self.assertEqual(reconciled[0]["status"], "failed")
        self.assertFalse(
            marker.exists(), "pending_commit.json cleared after successful recovery"
        )
        self.assertIn(
            "GOOD_BACKUP",
            (self.founder_desk / "MEMORY.md").read_text(encoding="utf-8"),
        )
        # Shift admission unblocks once crash recovery completes!
        with write_tx(self.conn):
            unblocked = inbox.claim_next_inbox_item(
                self.conn, self.cid, agent_id=self.founder_id, now_ns=t0 + 3
            )
        self.assertIsNotNone(unblocked)

    def test_reconcile_outbox_preserves_completed_rollback_when_crash_happens_before_db_settle(
        self,
    ) -> None:
        """If daemon crashes after rollback completes on disk but before SQLite settle, reconcile marks settled."""
        t0 = time_ns()
        target_dir = self.founder_desk / ".harness" / "versions" / "1796000003_done"
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / "MEMORY.md").write_text(
            "# Completed\nPOST_COMMIT_CRASH_TARGET\n", encoding="utf-8"
        )
        desk_fs.write_private_file(
            self.founder_desk, "MEMORY.md", "# Before\nOLD_STATE\n"
        )

        # Simulate: DB row reserved as 'prepared', rollback_memory_snapshot finished on disk, then crash before DB settle.
        with write_tx(self.conn):
            self.conn.execute(
                """INSERT INTO gateway_call (
                       company_id, call_id, actor_id, run_id, action, resource_ref,
                       decision, effect_state, dispatch_count, idempotency_key,
                       request_redacted_json, response_redacted_json, error_code,
                       created_at_ns, updated_at_ns
                   ) VALUES (?, 'cmd-post-commit-crash', ?, NULL, 'desk.rollback_memory', ?,
                             'allow', 'prepared', 0, NULL, ?, NULL, NULL, ?, ?)""",
                (
                    self.cid,
                    self.board_id,
                    f"desk:{self.founder_id}",
                    json.dumps(
                        {
                            "agent_id": self.founder_id,
                            "version_id": "1796000003_done",
                            "reason": "Crash after disk commit",
                        }
                    ),
                    t0,
                    t0,
                ),
            )
        desk_fs.rollback_memory_snapshot(
            self.founder_desk,
            "1796000003_done",
            call_id="cmd-post-commit-crash",
            now_ns=t0 + 1,
        )
        self.assertIsNotNone(desk_fs.read_last_rollback_receipt(self.founder_desk))

        reconciled = self.gateway.reconcile_outbox(self.cid)
        self.assertEqual(len(reconciled), 1)
        self.assertEqual(reconciled[0]["status"], "settled")

        row = self.conn.execute(
            "SELECT decision, effect_state, error_code, response_redacted_json FROM gateway_call WHERE call_id = ?",
            ("cmd-post-commit-crash",),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["decision"], "allow")
        self.assertEqual(row["effect_state"], "settled")
        self.assertIsNone(row["error_code"])
        payload = json.loads(row["response_redacted_json"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["version_id"], "1796000003_done")
        self.assertEqual(payload["data"]["reason"], "Crash after disk commit")
        self.assertIsNone(desk_fs.read_last_rollback_receipt(self.founder_desk))
        fts = MemoryIndexStore(self.root).search(
            self.cid, self.founder_id, self.founder_desk, "POST_COMMIT_CRASH_TARGET"
        )
        self.assertGreaterEqual(len(fts["matches"]), 1)

    def test_desk_rollback_sanitizes_private_filenames_on_corrupt_snapshot_error(
        self,
    ) -> None:
        """Corrupt snapshot errors must never leak private Desk filenames into Board responses or receipts."""
        bad_snap = (
            self.founder_desk
            / ".harness"
            / "versions"
            / "1796000004_corrupt"
            / "memory"
            / "topics"
        )
        bad_snap.mkdir(parents=True, exist_ok=True)
        (bad_snap / "confidential-acquisition.md").write_bytes(b"\xff\xfe\x00\x80")

        res = self.gateway.call(
            self.board,
            "desk.rollback_memory",
            {
                "agent_id": self.founder_id,
                "version_id": "1796000004_corrupt",
                "reason": "Test error sanitization",
            },
            call_id="cmd-rb-corrupt-snap",
        )
        self.assertFalse(res.ok)
        self.assertNotIn("confidential-acquisition", str(res.error_message or ""))
        row = self.conn.execute(
            "SELECT response_redacted_json FROM gateway_call WHERE call_id = ?",
            ("cmd-rb-corrupt-snap",),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertNotIn(
            "confidential-acquisition", str(row["response_redacted_json"] or "")
        )


if __name__ == "__main__":
    unittest.main()
