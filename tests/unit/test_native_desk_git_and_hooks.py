"""Deterministic ($0) unit tests for PR 2: ultra-thin git_helper, Desk Git rollback, CLI hooks, and agent-desk projection."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from time import time_ns

from sourdough.agent.adapters.codex_cli import _write_codex_hooks_json
from sourdough.agent.adapters.gemini_cli import _write_isolated_gemini_settings
from sourdough.company import CompanyGateway, InMemoryCompanyVault, workplace
from sourdough.company.control_plane import projections
from sourdough.company.memory_index import MemoryIndexStore
from sourdough.errors import DomainRefused
from sourdough.foundation import desk_fs, git_helper
from sourdough.foundation.contracts import CallerPrincipal
from sourdough.foundation.storage import initialize_core_schema, open_writer, write_tx

_HOOK_SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "sourdough"
    / "agent"
    / "adapters"
    / "desk_hook.py"
)


def _run_hook(
    payload: dict[str, object],
    *,
    desk_root: Path | None = None,
    excluded_paths: list[str] | None = None,
    pause_sentinel: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if desk_root is not None:
        env["SOURDOUGH_DESK_ROOT"] = str(desk_root.resolve())
    if excluded_paths:
        env["SOURDOUGH_EXCLUDED_PATHS"] = json.dumps(excluded_paths)
    if pause_sentinel is not None:
        env["SOURDOUGH_PAUSE_SENTINEL"] = str(pause_sentinel.resolve())
    return subprocess.run(
        [sys.executable, "-I", str(_HOOK_SCRIPT)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


class TestNativeDeskGitAndHooks(unittest.TestCase):
    def test_git_helper_ref_validation_init_commit_diff_and_zero_versions_dir(
        self,
    ) -> None:
        for bad in ("", "-f", "--exec=id", "a..b", "HEAD@{0}", "foo/..bar", "x.lock"):
            with self.assertRaises(DomainRefused):
                git_helper.validate_git_ref(bad)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "desk"
            root.mkdir(mode=0o700)
            (root / "MEMORY.md").write_text("# V1\nInitial note\n", encoding="utf-8")
            (root / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (root / "memory" / "topics" / "public.md").write_text(
                "public line\n", encoding="utf-8"
            )
            (root / "memory" / "topics" / "secret-dm.md").write_text(
                "PRIVATE_DM_CONTENT\n", encoding="utf-8"
            )

            git_helper.ensure_desk_git_repo(
                root, author_name="Founder", author_email="agent-founder@company.local"
            )
            self.assertEqual(stat.S_IMODE((root / ".git").stat().st_mode), 0o700)
            self.assertFalse((root / ".harness" / "versions").exists())

            (root / "memory" / "topics" / "public.md").write_text(
                "public line updated\n", encoding="utf-8"
            )
            sha = git_helper.commit_desk_snapshot(
                root,
                message="shift: update public topic",
                author_name="Founder",
                author_email="agent-founder@company.local",
                tag="dream/v1",
                excluded_paths=(
                    "memory/topics/secret-dm.md",
                    ".harness/logs/run-1/call-1.txt",
                ),
            )
            self.assertIsNotNone(sha)
            assert sha is not None

            commits = git_helper.list_desk_commits(root, limit=10)
            self.assertGreaterEqual(len(commits), 2)
            self.assertEqual(commits[0]["sha"], sha)
            self.assertEqual(commits[0]["author_email"], "agent-founder@company.local")
            self.assertIn("v1", git_helper.list_desk_snapshot_ids(root))

            # Restricted/members-scoped files excluded from diff view.
            diff_obj = git_helper.show_desk_commit_diff(
                root, commits[-1]["sha"], excluded_paths=("memory/topics/secret-dm.md",)
            )
            self.assertNotIn("secret-dm.md", diff_obj["changed_files"])
            self.assertNotIn("PRIVATE_DM_CONTENT", diff_obj["diff"])

    def test_rollback_memory_by_raw_git_commit_sha_preserves_daily_and_members_notes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Desk Git Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-desk-git",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                cid = str(founded["company"]["principal_id"])
                founder_id = str(founded["founder"]["principal_id"])
                board = CallerPrincipal(
                    cid, str(founded["board"]["principal_id"]), "board"
                )
                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                from sourdough.agent.desk import project_desk_files

                founder_desk = root / "desks" / founder_id
                project_desk_files(
                    founder_desk,
                    company_name="Desk Git Co",
                    agent_id=founder_id,
                    display_name="Founder",
                    title="Founder & CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )
                self.assertTrue((founder_desk / ".git").is_dir())
                self.assertFalse((founder_desk / ".harness" / "versions").exists())

                desk_fs.write_private_file(
                    founder_desk, "MEMORY.md", "# V1 Clean\nGIT_V1_MARKER\n"
                )
                sha_v1 = git_helper.commit_desk_snapshot(
                    founder_desk,
                    message="v1 clean state",
                    author_name="Founder",
                    author_email=f"{founder_id}@company.local",
                )
                assert sha_v1 is not None

                # Advance to V2 + add daily log + members-scoped private note.
                desk_fs.write_private_file(
                    founder_desk, "MEMORY.md", "# V2 Bad\nGIT_V2_BAD\n"
                )
                desk_fs.write_private_file(
                    founder_desk,
                    "memory/2026-12-02.md",
                    "## [01:00:00Z] run-1\nDAILY_MUST_SURVIVE\n",
                )
                desk_fs.write_private_file(
                    founder_desk,
                    "memory/topics/dm-only.md",
                    "DM_NOTE_MUST_SURVIVE\n",
                )
                desk_fs.record_file_scope(
                    founder_desk, "memory/topics/dm-only.md", "ch_private_dm_12345"
                )
                git_helper.commit_desk_snapshot(
                    founder_desk,
                    message="v2 drift",
                    author_name="Founder",
                    author_email=f"{founder_id}@company.local",
                )

                # Roll back using raw short Git commit SHA via CompanyGateway!
                res = gw.call(
                    board,
                    "desk.rollback_memory",
                    {
                        "agent_id": founder_id,
                        "version_id": sha_v1[:10],
                        "reason": "Revert drift via Git commit SHA",
                    },
                    call_id="cmd-rb-sha-1",
                )
                self.assertTrue(res.ok, res)
                self.assertIn(
                    "GIT_V1_MARKER",
                    (founder_desk / "MEMORY.md").read_text(encoding="utf-8"),
                )
                self.assertIn(
                    "DAILY_MUST_SURVIVE",
                    (founder_desk / "memory" / "2026-12-02.md").read_text(
                        encoding="utf-8"
                    ),
                )
                self.assertIn(
                    "DM_NOTE_MUST_SURVIVE",
                    (founder_desk / "memory" / "topics" / "dm-only.md").read_text(
                        encoding="utf-8"
                    ),
                )
                self.assertFalse((founder_desk / ".harness" / "versions").exists())

                # FTS5 index rebuilt cleanly.
                fts = MemoryIndexStore(root).search(
                    cid, founder_id, founder_desk, "GIT_V1_MARKER"
                )
                self.assertGreaterEqual(len(fts["matches"]), 1)

                # Agent Desk projection returns files, commits, scrubbed diffs, and hides members-scoped notes.
                proj = projections.build_agent_desk_projection(
                    conn,
                    cid,
                    founder_id,
                    store_dir=root,
                    vault=gw.vault,
                    commit_sha=sha_v1,
                )
                listed_paths = [f["path"] for f in proj["files"]]
                self.assertIn("MEMORY.md", listed_paths)
                self.assertIn("AGENTS.md", listed_paths)
                self.assertNotIn("memory/topics/dm-only.md", listed_paths)
                self.assertIsNotNone(proj["selected_commit"])
                self.assertEqual(proj["selected_commit"]["sha"], sha_v1)

                with self.assertRaises(DomainRefused):
                    projections.build_agent_desk_projection(
                        conn,
                        cid,
                        founder_id,
                        store_dir=root,
                        file_path="memory/topics/dm-only.md",
                    )
                with self.assertRaises(DomainRefused):
                    projections.build_agent_desk_projection(
                        conn,
                        cid,
                        founder_id,
                        store_dir=root,
                        file_path=".harness/scope_manifest.json",
                    )
            finally:
                conn.close()

    def test_desk_hook_guardrails_and_cli_hook_config_generation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            desk = Path(td) / "desk"
            desk.mkdir(mode=0o700)
            codex_home = Path(td) / "codex"
            codex_home.mkdir(mode=0o700)
            gemini_home = Path(td) / "gemini"
            gemini_home.mkdir(mode=0o700)

            # 1. Protected path blocked.
            r_agents = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "write_file",
                    "tool_input": {"path": "AGENTS.md", "content": "hijack"},
                },
                desk_root=desk,
            )
            self.assertEqual(r_agents.returncode, 2)
            self.assertIn('"permissionDecision": "deny"', r_agents.stdout)

            # 2. Cross-channel excluded path blocked even for read.
            r_excl = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "read_file",
                    "tool_input": {"path": "memory/topics/private-dm.md"},
                },
                desk_root=desk,
                excluded_paths=["memory/topics/private-dm.md"],
            )
            self.assertEqual(r_excl.returncode, 2)

            # 3. MEMORY.md > 200 lines cap blocked.
            r_cap = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "write_file",
                    "tool_input": {
                        "path": "MEMORY.md",
                        "content": "\n".join(f"line {i}" for i in range(205)),
                    },
                },
                desk_root=desk,
            )
            self.assertEqual(r_cap.returncode, 2)
            self.assertIn("200 lines", r_cap.stdout)

            # 4. High-confidence raw secret pattern blocked (constructed dynamically for scanner hygiene).
            fake_pat = "".join(("ghp_", "A" * 26, "1234"))
            r_secret = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "write_file",
                    "tool_input": {
                        "path": "memory/topics/notes.md",
                        "content": f"token: {fake_pat}",
                    },
                },
                desk_root=desk,
            )
            self.assertEqual(r_secret.returncode, 2)

            # 5. Active Pause sentinel blocks all tools.
            sentinel = Path(td) / "paused.flag"
            sentinel.write_text("paused", encoding="utf-8")
            r_pause = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "write_file",
                    "tool_input": {
                        "path": "memory/topics/ok.md",
                        "content": "hello",
                    },
                },
                desk_root=desk,
                pause_sentinel=sentinel,
            )
            self.assertEqual(r_pause.returncode, 2)

            # 6. Clean native memory edit & MCP gateway tool allowed.
            r_ok = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "write_file",
                    "tool_input": {
                        "path": "memory/topics/ok.md",
                        "content": "# Strategy notes\nClean bullet.\n",
                    },
                },
                desk_root=desk,
            )
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)

            r_mcp = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "mcp__sourdough__channel__post",
                    "tool_input": {"channel_id": "general", "body": "ok"},
                },
                desk_root=desk,
            )
            self.assertEqual(r_mcp.returncode, 0, r_mcp.stderr)

            # 7. CLI hook config generators produce strict 0o600 configs.
            hooks_path = _write_codex_hooks_json(codex_home)
            self.assertEqual(stat.S_IMODE(hooks_path.stat().st_mode), 0o600)
            codex_cfg = json.loads(hooks_path.read_text(encoding="utf-8"))
            self.assertIn("PreToolUse", codex_cfg["hooks"])
            self.assertIn(
                "desk_hook.py",
                codex_cfg["hooks"]["PreToolUse"][0]["hooks"][0]["command"],
            )

            _write_isolated_gemini_settings(
                gemini_home=gemini_home,
                socket_path=Path(td) / "gw.sock",
                manifest_path=Path(td) / "manifest.json",
            )
            gem_cfg = json.loads(
                (gemini_home / "settings.json").read_text(encoding="utf-8")
            )
            self.assertIn("write_file", gem_cfg["tools"]["core"])
            self.assertIn("web_fetch", gem_cfg["tools"]["exclude"])
            self.assertIn("BeforeTool", gem_cfg["hooks"])
            self.assertEqual(
                gem_cfg["hooks"]["BeforeTool"][0]["hooks"][0]["timeout"], 10000
            )

    def test_pr221_r1_central_scope_exclusions_on_project_desk_and_redacted_history_after_delete(
        self,
    ) -> None:
        """PR #221 R1 P1 + Security P2: project_desk_files excludes scoped notes centrally and redacted_history survives delete."""
        from sourdough.agent.desk import project_desk_files

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            desk = root / "desks" / "agent-1"
            (desk / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (desk / ".harness").mkdir(parents=True, mode=0o700)
            (desk / "memory" / "topics" / "priv-note.md").write_text(
                "TOP_SECRET_DM_PAYLOAD_111\n", encoding="utf-8"
            )
            (desk / "memory" / "topics" / "pub-note.md").write_text(
                "PUBLIC_NOTE_222\n", encoding="utf-8"
            )
            desk_fs.record_file_scope(
                desk, "memory/topics/priv-note.md", "ch_members_alpha"
            )

            # First Desk Git initialization via project_desk_files MUST NOT stage or commit priv-note.md!
            project_desk_files(
                desk,
                company_name="Upgrade Co",
                agent_id="agent-1",
                display_name="Agent One",
                title="Engineer",
                role_names=("employee",),
                installed_domains=(),
            )
            tracked = git_helper.run_git(desk, "ls-files").stdout
            self.assertNotIn("priv-note.md", tracked)
            self.assertIn("pub-note.md", tracked)
            head_show = git_helper.run_git(desk, "show", "HEAD").stdout
            self.assertNotIn("TOP_SECRET_DM_PAYLOAD_111", head_show)

            # Deleting scope entry still retains historical redaction path.
            desk_fs.remove_file_scope(desk, "memory/topics/priv-note.md")
            self.assertNotIn(
                "memory/topics/priv-note.md", desk_fs.read_scope_manifest(desk)
            )
            self.assertIn(
                "memory/topics/priv-note.md",
                desk_fs.read_redacted_history_paths(desk),
            )

    def test_pr221_r1_modifying_existing_shared_note_during_members_shift_scopes_and_untracks_it(
        self,
    ) -> None:
        """PR #221 R1 P1: editing an existing company-scoped note during a members-only shift scopes & untracks it."""
        with tempfile.TemporaryDirectory() as td:
            desk = Path(td) / "desk"
            (desk / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (desk / ".harness").mkdir(parents=True, mode=0o700)
            shared = desk / "memory" / "topics" / "shared-note.md"
            shared.write_text("# Shared V1\nPUBLIC_ORIGINAL\n", encoding="utf-8")
            git_helper.commit_desk_snapshot(
                desk,
                message="initial shared",
                author_name="Founder",
                author_email="agent-founder@company.local",
            )
            self.assertIn(
                "memory/topics/shared-note.md",
                git_helper.run_git(desk, "ls-files").stdout,
            )

            pre_digests = desk_fs.snapshot_memory_digests(desk)
            # Members-only shift natively overwrites the existing company-scoped note!
            shared.write_text(
                "# Shared V2\nCONFIDENTIAL_DM_EDIT_999\n", encoding="utf-8"
            )
            res = desk_fs.finalize_native_desk_writes(
                desk,
                scrub_fn=lambda s: s,
                agent_id="agent-founder",
                display_name="Founder",
                shift_label="shift: members edit",
                pre_shift_digests=pre_digests,
                restricted_scope_thread_key="ch_dm_secret_123",
            )
            self.assertIn("memory/topics/shared-note.md", res["newly_scoped_files"])
            self.assertEqual(
                desk_fs.read_scope_manifest(desk).get("memory/topics/shared-note.md"),
                "ch_dm_secret_123",
            )
            # Untracked from Git index and private text NEVER committed to HEAD!
            self.assertNotIn(
                "memory/topics/shared-note.md",
                git_helper.run_git(desk, "ls-files").stdout,
            )
            self.assertNotIn(
                "CONFIDENTIAL_DM_EDIT_999",
                git_helper.run_git(desk, "show", "HEAD").stdout,
            )

    def test_pr221_r1_oversized_memory_md_bounded_and_unreadable_memory_file_quarantined(
        self,
    ) -> None:
        """PR #221 R1 P2: >4 MiB MEMORY.md is scrubbed & capped; oversized/non-md memory/ files are quarantined."""
        canary = "-".join(("oversized", "secret", "canary", "7788"))
        vault = InMemoryCompanyVault({"keychain:big": canary})

        with tempfile.TemporaryDirectory() as td:
            desk = Path(td) / "desk"
            (desk / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (desk / ".harness").mkdir(parents=True, mode=0o700)
            # > 4 MiB MEMORY.md containing secret in prefix AND tail.
            big_mem = (f"- line with {canary}\n" * 300) + ("x" * 4_300_000) + canary
            (desk / "MEMORY.md").write_text(big_mem, encoding="utf-8")
            # > 4 MiB topic note + non-.md binary file inside memory/topics/.
            (desk / "memory" / "topics" / "huge.md").write_text(
                ("y" * 4_300_000) + canary, encoding="utf-8"
            )
            (desk / "memory" / "topics" / "raw.bin").write_bytes(
                b"\xff\xfe\x00" + canary.encode()
            )

            res = desk_fs.finalize_native_desk_writes(
                desk,
                scrub_fn=vault.scrub_text,
                agent_id="agent-founder",
                display_name="Founder",
                shift_label="shift: oversized test",
            )
            self.assertTrue(res["capped_memory_md"])
            self.assertIn("memory/topics/huge.md", res["quarantined_files"])
            self.assertIn("memory/topics/raw.bin", res["quarantined_files"])

            # MEMORY.md is bounded strictly <= 200 lines & <= 24_576 bytes and completely scrubbed on disk and in Git HEAD.
            final_mem = (desk / "MEMORY.md").read_text(encoding="utf-8")
            self.assertLessEqual(desk_fs.count_lines(final_mem), 200)
            self.assertLessEqual(
                len(final_mem.encode("utf-8")), desk_fs.MEMORY_MD_MAX_BYTES
            )
            self.assertNotIn(canary, final_mem)
            self.assertFalse((desk / "memory" / "topics" / "huge.md").exists())
            self.assertFalse((desk / "memory" / "topics" / "raw.bin").exists())
            head_dump = git_helper.run_git(desk, "show", "HEAD").stdout
            self.assertNotIn(canary, head_dump)

    def test_pr221_r1_legacy_versions_pending_commit_journal_recovered_before_git_init(
        self,
    ) -> None:
        """PR #221 R1 P2: pre-PR-2 .harness/versions/pending_commit.json is recovered before Desk Git init."""
        from sourdough.agent.desk import project_desk_files

        with tempfile.TemporaryDirectory() as td:
            desk = Path(td) / "desk"
            legacy_snap = desk / ".harness" / "versions" / "1796000099_legacy"
            (legacy_snap / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (desk / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (legacy_snap / "MEMORY.md").write_text(
                "# Good Legacy Index\n", encoding="utf-8"
            )
            (legacy_snap / "memory" / "topics" / "keep.md").write_text(
                "GOOD_LEGACY_TOPIC\n", encoding="utf-8"
            )
            # Simulate crashed mid-write state on disk + legacy pending marker.
            (desk / "MEMORY.md").write_text(
                "# Half Written Corrupt\n", encoding="utf-8"
            )
            (desk / "memory" / "topics" / "stray.md").write_text(
                "STRAY_CRASH_FILE\n", encoding="utf-8"
            )
            legacy_marker = desk / ".harness" / "versions" / "pending_commit.json"
            legacy_marker.write_text(
                json.dumps({"version_id": "1796000099_legacy", "run_id": "r-old"}),
                encoding="utf-8",
            )

            project_desk_files(
                desk,
                company_name="Legacy Upgrade Co",
                agent_id="agent-founder",
                display_name="Founder",
                title="CEO",
                role_names=("founder",),
                installed_domains=(),
            )
            self.assertFalse(legacy_marker.exists())
            self.assertEqual(
                (desk / "MEMORY.md").read_text(encoding="utf-8"),
                "# Good Legacy Index\n",
            )
            self.assertEqual(
                (desk / "memory" / "topics" / "keep.md").read_text(encoding="utf-8"),
                "GOOD_LEGACY_TOPIC\n",
            )
            self.assertFalse((desk / "memory" / "topics" / "stray.md").exists())
            # Desk Git initial commit contains the RECOVERED state, never the corrupted half-write!
            head_mem = git_helper.run_git(desk, "show", "HEAD:MEMORY.md").stdout
            self.assertEqual(head_mem, "# Good Legacy Index\n")

    def test_pr221_r1_restricted_daily_episode_excluded_from_native_sandbox_access(
        self,
    ) -> None:
        """PR #221 R1 P1: daily logs containing unauthorized restricted episodes are added to excluded_paths for OS sandboxes."""
        from sourdough.agent import (
            AdapterRegistry,
            AgentRunner,
            LocalDeskHandle,
            ScriptedAdapter,
        )
        from sourdough.agent.adapters.protocol import AdapterTurnOutput
        from sourdough.company import CompanyDispatcher, events, inbox, interactions

        observed_excluded: list[tuple[str, ...]] = []

        def _handler(_item, _gw, desk, _binding, _caps) -> AdapterTurnOutput:
            observed_excluded.append(tuple(getattr(desk, "excluded_paths", ())))
            return AdapterTurnOutput(status="completed", final_text="ok")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Daily Scope Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-daily-scope",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    fid = str(founded["founder"]["principal_id"])
                    interactions.ensure_channel(
                        conn,
                        cid,
                        channel_id="dm:secret-room",
                        kind="direct",
                        name="Secret Room",
                        visibility="members",
                        members=("board-owner", fid),
                        created_by="board-owner",
                        now_ns=t0 + 1,
                    )
                founder_desk = root / "desks" / fid
                from sourdough.agent.desk import project_desk_files

                project_desk_files(
                    founder_desk,
                    company_name="Daily Scope Co",
                    agent_id=fid,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )
                # Write a daily log containing a members-only episode for dm:secret-room.
                dm_tk = desk_fs.derive_thread_key(
                    topic="message:posted",
                    resource_ref="channel:dm:secret-room",
                    payload={"channel_id": "dm:secret-room"},
                    run_id="",
                )
                desk_fs.write_private_file(
                    founder_desk,
                    "memory/2026-12-02.md",
                    f"## [01:00:00Z] run-dm\n- Event: `message:posted` · Origin: `{dm_tk}` · Resource: `channel:dm:secret-room`\n- Scope: members-only\n",
                )

                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                reg = AdapterRegistry()
                reg.register(ScriptedAdapter(_handler))
                disp = CompanyDispatcher(
                    conn=conn,
                    company_id=cid,
                    gateway=gw,
                    runner=AgentRunner(registry=reg),
                    desk_opener=LocalDeskHandle.open_for_run,
                    store_dir=root,
                )

                # 1. Company-wide shift MUST exclude memory/2026-12-02.md from native OS reads!
                with write_tx(conn):
                    ev1 = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:general",
                        payload={"channel_id": "general", "body": "public check"},
                        occurred_at_ns=t0 + 2,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=fid,
                        event_id=str(ev1["event_id"]),
                        now_ns=t0 + 2,
                    )
                disp.step(agent_id=fid, now_ns=t0 + 3)
                self.assertIn("memory/2026-12-02.md", observed_excluded[-1])

                # 2. Authorized dm:secret-room shift does NOT exclude its own daily episode file!
                with write_tx(conn):
                    ev2 = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:dm:secret-room",
                        payload={"channel_id": "dm:secret-room", "body": "dm check"},
                        occurred_at_ns=t0 + 4,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=fid,
                        event_id=str(ev2["event_id"]),
                        now_ns=t0 + 4,
                    )
                disp.step(agent_id=fid, now_ns=t0 + 5)
                self.assertNotIn("memory/2026-12-02.md", observed_excluded[-1])
            finally:
                conn.close()

    def test_pr221_r2_non_canonical_native_memory_files_quarantined_before_git_commit(
        self,
    ) -> None:
        """PR #221 R2 P1: non-canonical native memory/ paths (memory/private.md, nested subdirs, invalid slugs) are quarantined before scoping & Git."""
        with tempfile.TemporaryDirectory() as td:
            desk = Path(td) / "desk"
            (desk / "memory" / "topics" / "nested").mkdir(parents=True, mode=0o700)
            (desk / ".harness").mkdir(parents=True, mode=0o700)
            git_helper.ensure_desk_git_repo(
                desk,
                author_name="Founder",
                author_email="agent-founder@company.local",
            )
            pre_digests = desk_fs.snapshot_memory_digests(desk)

            # Simulate native writes outside canonical layout during a members-only shift.
            (desk / "memory" / "private.md").write_text(
                "CONFIDENTIAL_TOP_LEVEL_DM\n", encoding="utf-8"
            )
            (desk / "memory" / "topics" / "nested" / "secret.md").write_text(
                "CONFIDENTIAL_NESTED_DM\n", encoding="utf-8"
            )
            (desk / "memory" / "topics" / "BadUpper.md").write_text(
                "CONFIDENTIAL_UPPER_DM\n", encoding="utf-8"
            )
            # And one valid curated note written in the same members-only shift.
            (desk / "memory" / "topics" / "valid-dm.md").write_text(
                "VALID_SCOPED_DM\n", encoding="utf-8"
            )

            res = desk_fs.finalize_native_desk_writes(
                desk,
                scrub_fn=lambda s: s,
                agent_id="agent-founder",
                display_name="Founder",
                shift_label="shift: non-canonical test",
                pre_shift_digests=pre_digests,
                restricted_scope_thread_key="ch_dm_nested_1",
            )
            self.assertIn("memory/private.md", res["quarantined_files"])
            self.assertIn("memory/topics/nested/secret.md", res["quarantined_files"])
            self.assertIn("memory/topics/BadUpper.md", res["quarantined_files"])
            self.assertIn("memory/topics/valid-dm.md", res["newly_scoped_files"])

            self.assertFalse((desk / "memory" / "private.md").exists())
            self.assertFalse((desk / "memory" / "topics" / "nested").exists())
            self.assertFalse((desk / "memory" / "topics" / "BadUpper.md").exists())

            tracked = git_helper.run_git(desk, "ls-files").stdout
            head_show = git_helper.run_git(desk, "show", "HEAD").stdout
            for leaked in (
                "private.md",
                "nested/secret.md",
                "BadUpper.md",
                "valid-dm.md",
                "CONFIDENTIAL_TOP_LEVEL_DM",
                "CONFIDENTIAL_NESTED_DM",
                "CONFIDENTIAL_UPPER_DM",
                "VALID_SCOPED_DM",
            ):
                self.assertNotIn(leaked, tracked)
                self.assertNotIn(leaked, head_show)

    def test_pr221_r2_pruned_daily_log_with_restricted_episode_stays_excluded_from_git_diffs(
        self,
    ) -> None:
        """PR #221 R2 P1: retention-deleted daily logs containing members-only episodes stay excluded from Desk Git diffs."""
        from sourdough.agent.desk import project_desk_files
        from sourdough.company import interactions
        from sourdough.company.memory_index import append_shift_episode
        from sourdough.foundation.contracts import InboxItem, RunOutcome

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Pruned Daily Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-pruned-daily",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    fid = str(founded["founder"]["principal_id"])
                    interactions.ensure_channel(
                        conn,
                        cid,
                        channel_id="dm:board-private",
                        kind="direct",
                        name="Board Private",
                        visibility="members",
                        members=("board-owner", fid),
                        created_by="board-owner",
                        now_ns=t0 + 1,
                    )
                founder_desk = root / "desks" / fid
                project_desk_files(
                    founder_desk,
                    company_name="Pruned Daily Co",
                    agent_id=fid,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )
                dm_tk = desk_fs.derive_thread_key(
                    topic="message:posted",
                    resource_ref="channel:dm:board-private",
                    payload={"channel_id": "dm:board-private"},
                    run_id="",
                )
                # 1. Append restricted episode via append_shift_episode (records redacted_history.json) & commit.
                old_ts_ns = 1_767_225_600_000_000_000  # 2026-01-01T00:00:00Z
                rel_a, _ = append_shift_episode(
                    desk_root=founder_desk,
                    item=InboxItem(
                        item_id="itm-1",
                        run_id="run-dm-1",
                        company_id=cid,
                        agent_id=fid,
                        event_id="ev-1",
                        topic="message:posted",
                        resource_ref="channel:dm:board-private",
                        correlation_id="corr-1",
                        causation_id=None,
                        loop_depth=0,
                        fencing_token=1,
                        priority_tier=1,
                        payload={"channel_id": "dm:board-private"},
                    ),
                    outcome=RunOutcome(
                        status="completed",
                        final_text="SHOULD_BE_OMITTED",
                        input_tokens=1,
                        cached_input_tokens=0,
                        output_tokens=1,
                        cost_minor=0,
                    ),
                    vault=InMemoryCompanyVault(),
                    occurred_at_ns=old_ts_ns,
                    restricted_scope_thread_key=dm_tk,
                )
                self.assertIn(rel_a, desk_fs.read_redacted_history_paths(founder_desk))
                # Also write a legacy restricted daily log WITHOUT redacted_history.json entry to prove Git-blob fallback!
                rel_b = "memory/2026-01-02.md"
                desk_fs.write_private_file(
                    founder_desk,
                    rel_b,
                    f"## [01:00:00Z] message:posted (run:run-legacy, status:completed)\n"
                    f"- Event: `ev-legacy` · Correlation: `c2` · Resource: `channel:dm:board-private` · Scope: members-only · Origin: `{dm_tk}`\n"
                    f"- Outcome: LEGACY_DM_EPISODE_MARKER\n",
                )
                sha_add = git_helper.commit_desk_snapshot(
                    founder_desk,
                    message="add daily logs",
                    author_name="Founder",
                    author_email=f"{fid}@company.local",
                )
                assert sha_add is not None

                # Simulate episodic retention deleting both old daily logs, then commit deletion!
                (founder_desk / rel_a).unlink()
                (founder_desk / rel_b).unlink()
                sha_del = git_helper.commit_desk_snapshot(
                    founder_desk,
                    message="prune old daily logs",
                    author_name="Founder",
                    author_email=f"{fid}@company.local",
                )
                assert sha_del is not None

                # Neither creation commit nor deletion commit leaks either daily log!
                for target_sha in (sha_add, sha_del):
                    proj = projections.build_agent_desk_projection(
                        conn,
                        cid,
                        fid,
                        store_dir=root,
                        commit_sha=target_sha,
                    )
                    sel = proj["selected_commit"]
                    assert sel is not None
                    self.assertNotIn(rel_a, sel["changed_files"])
                    self.assertNotIn(rel_b, sel["changed_files"])
                    self.assertNotIn("LEGACY_DM_EPISODE_MARKER", sel["diff"])
                    self.assertNotIn("dm:board-private", sel["diff"])
            finally:
                conn.close()

    def test_pr221_r2_desk_hook_blocks_daily_log_and_non_canonical_writes(self) -> None:
        """PR #221 R2 P2: desk_hook blocks native writes/deletes to append-only daily logs and non-canonical memory/ paths."""
        with tempfile.TemporaryDirectory() as td:
            desk = Path(td) / "desk"
            desk.mkdir(mode=0o700)

            r_daily = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "write_file",
                    "tool_input": {
                        "path": "memory/2026-12-02.md",
                        "content": "overwrite",
                    },
                },
                desk_root=desk,
            )
            self.assertEqual(r_daily.returncode, 2)
            self.assertIn("append-only", r_daily.stdout)

            r_noncanon = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "write_file",
                    "tool_input": {
                        "path": "memory/private.md",
                        "content": "stray",
                    },
                },
                desk_root=desk,
            )
            self.assertEqual(r_noncanon.returncode, 2)

            r_nested = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "edit_file",
                    "tool_input": {
                        "path": "memory/topics/nested/secret.md",
                        "new_string": "stray",
                    },
                },
                desk_root=desk,
            )
            self.assertEqual(r_nested.returncode, 2)

            # Reading daily log is still allowed when not in excluded_paths.
            r_read_daily = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "read_file",
                    "tool_input": {"path": "memory/2026-12-02.md"},
                },
                desk_root=desk,
            )
            self.assertEqual(r_read_daily.returncode, 0, r_read_daily.stderr)

    def test_pr221_r3_mid_shift_native_write_during_members_shift_hidden_from_projection(
        self,
    ) -> None:
        """PR #221 R3 P1: unfinalized native notes written during an active members-only shift stay hidden from build_agent_desk_projection."""
        from sourdough.agent import (
            AdapterRegistry,
            AgentRunner,
            LocalDeskHandle,
            ScriptedAdapter,
        )
        from sourdough.agent.adapters.protocol import AdapterTurnOutput
        from sourdough.agent.desk import project_desk_files
        from sourdough.company import CompanyDispatcher, events, inbox, interactions

        mid_shift_checks: list[str] = []

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Mid Shift Scope Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-mid-shift",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    fid = str(founded["founder"]["principal_id"])
                    interactions.ensure_channel(
                        conn,
                        cid,
                        channel_id="dm:exec-only",
                        kind="direct",
                        name="Exec Only",
                        visibility="members",
                        members=("board-owner", fid),
                        created_by="board-owner",
                        now_ns=t0 + 1,
                    )
                founder_desk = root / "desks" / fid
                project_desk_files(
                    founder_desk,
                    company_name="Mid Shift Scope Co",
                    agent_id=fid,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )
                desk_fs.write_private_file(
                    founder_desk, "memory/topics/public-live.md", "# Public V1\n"
                )
                git_helper.commit_desk_snapshot(
                    founder_desk,
                    message="baseline public",
                    author_name="Founder",
                    author_email=f"{fid}@company.local",
                )

                def _handler(_item, _gw, _desk, _binding, _caps) -> AdapterTurnOutput:
                    # Simulate native CLI writing a brand-new private note AND mutating an existing note MID-SHIFT!
                    (founder_desk / "memory" / "topics" / "private-live.md").write_text(
                        "MID_SHIFT_DM_SECRET\n", encoding="utf-8"
                    )
                    (founder_desk / "memory" / "topics" / "public-live.md").write_text(
                        "# Public V2\nMID_SHIFT_MUTATED_SECRET\n", encoding="utf-8"
                    )
                    # Concurrent Control Plane projection read BEFORE shift ends MUST NOT expose either file!
                    proj_mid = projections.build_agent_desk_projection(
                        conn, cid, fid, store_dir=root
                    )
                    mid_paths = {f["path"] for f in proj_mid["files"]}
                    assert "memory/topics/private-live.md" not in mid_paths
                    assert "memory/topics/public-live.md" not in mid_paths
                    assert "MEMORY.md" in mid_paths
                    try:
                        projections.build_agent_desk_projection(
                            conn,
                            cid,
                            fid,
                            store_dir=root,
                            file_path="memory/topics/private-live.md",
                        )
                    except DomainRefused:
                        mid_shift_checks.append("refused_new")
                    try:
                        projections.build_agent_desk_projection(
                            conn,
                            cid,
                            fid,
                            store_dir=root,
                            file_path="memory/topics/public-live.md",
                        )
                    except DomainRefused:
                        mid_shift_checks.append("refused_mutated")
                    return AdapterTurnOutput(status="completed", final_text="done")

                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                reg = AdapterRegistry()
                reg.register(ScriptedAdapter(_handler))
                disp = CompanyDispatcher(
                    conn=conn,
                    company_id=cid,
                    gateway=gw,
                    runner=AgentRunner(registry=reg),
                    desk_opener=LocalDeskHandle.open_for_run,
                    store_dir=root,
                )
                with write_tx(conn):
                    ev = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:dm:exec-only",
                        payload={"channel_id": "dm:exec-only", "body": "secret"},
                        occurred_at_ns=t0 + 2,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=fid,
                        event_id=str(ev["event_id"]),
                        now_ns=t0 + 2,
                    )
                disp.step(agent_id=fid, now_ns=t0 + 3)
                self.assertEqual(mid_shift_checks, ["refused_new", "refused_mutated"])
                # Guard cleared cleanly after finalization, while scope_manifest keeps both hidden.
                self.assertIsNone(
                    desk_fs.read_active_restricted_shift_guard(founder_desk)
                )
                manifest = desk_fs.read_scope_manifest(founder_desk)
                self.assertIn("memory/topics/private-live.md", manifest)
                self.assertIn("memory/topics/public-live.md", manifest)

                # Also verify SQLite-only running shift fallback (without active_restricted_shift.json).
                with write_tx(conn):
                    ev2 = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:dm:exec-only",
                        payload={"channel_id": "dm:exec-only", "body": "secret2"},
                        occurred_at_ns=t0 + 10,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=fid,
                        event_id=str(ev2["event_id"]),
                        now_ns=t0 + 10,
                    )
                    claimed = inbox.claim_next_inbox_item(
                        conn, cid, agent_id=fid, now_ns=t0 + 11
                    )
                    self.assertIsNotNone(claimed)
                (founder_desk / "memory" / "topics" / "direct-running.md").write_text(
                    "DIRECT_SQLITE_RUNNING_SECRET\n", encoding="utf-8"
                )
                with self.assertRaises(DomainRefused):
                    projections.build_agent_desk_projection(
                        conn,
                        cid,
                        fid,
                        store_dir=root,
                        file_path="memory/topics/direct-running.md",
                    )
            finally:
                conn.close()

    def test_pr221_r3_legacy_rollback_receipt_recovered_and_cleared(self) -> None:
        """PR #221 R3 P2: legacy .harness/versions/last_rollback_receipt.json settles prepared rollback during reconcile_outbox."""
        from sourdough.agent.desk import project_desk_files

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Legacy Receipt Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-legacy-rcpt",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                cid = str(founded["company"]["principal_id"])
                fid = str(founded["founder"]["principal_id"])
                board_id = str(founded["board"]["principal_id"])
                founder_desk = root / "desks" / fid
                project_desk_files(
                    founder_desk,
                    company_name="Legacy Receipt Co",
                    agent_id=fid,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )
                # Insert a prepared desk.rollback_memory gateway_call (simulating crash after disk commit, before SQLite settle).
                call_id = "call-legacy-rb-1"
                with write_tx(conn):
                    conn.execute(
                        """INSERT INTO gateway_call (
                               company_id, call_id, actor_id, run_id, action, resource_ref,
                               decision, effect_state, dispatch_count, idempotency_key,
                               request_redacted_json, response_redacted_json, error_code,
                               created_at_ns, updated_at_ns
                           ) VALUES (?, ?, ?, NULL, 'desk.rollback_memory', ?,
                                     'allow', 'prepared', 0, NULL, ?, NULL, NULL, ?, ?)""",
                        (
                            cid,
                            call_id,
                            board_id,
                            f"desk:{fid}",
                            json.dumps(
                                {
                                    "agent_id": fid,
                                    "version_id": "v-legacy-1",
                                    "reason": "Crash after legacy rollback commit",
                                }
                            ),
                            t0 + 1,
                            t0 + 1,
                        ),
                    )
                # Place the completed rollback receipt ONLY at the legacy pre-PR-2 path!
                legacy_dir = founder_desk / ".harness" / "versions"
                legacy_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
                legacy_rcpt = legacy_dir / "last_rollback_receipt.json"
                legacy_rcpt.write_text(
                    json.dumps(
                        {
                            "call_id": call_id,
                            "version_id": "v-legacy-1",
                            "restored_files": ["MEMORY.md"],
                            "committed_at_ns": t0 + 2,
                        }
                    ),
                    encoding="utf-8",
                )
                parsed = desk_fs.read_last_rollback_receipt(founder_desk)
                self.assertIsNotNone(parsed)
                assert parsed is not None
                self.assertEqual(parsed["call_id"], call_id)

                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                reconciled = gw.reconcile_outbox(cid)
                self.assertEqual(len(reconciled), 1)
                self.assertEqual(reconciled[0]["status"], "settled")
                row = conn.execute(
                    "SELECT effect_state, error_code FROM gateway_call WHERE call_id = ?",
                    (call_id,),
                ).fetchone()
                self.assertIsNotNone(row)
                assert row is not None
                self.assertEqual(str(row["effect_state"]), "settled")
                self.assertIsNone(row["error_code"])
                self.assertFalse(legacy_rcpt.exists())
            finally:
                conn.close()

    def test_pr221_r3_aggregate_curated_memory_quotas_enforced_on_native_writes(
        self,
    ) -> None:
        """PR #221 R3 P2: finalize_native_desk_writes enforces per-file (64 KiB) and aggregate (256 files / 4 MiB) curated quotas so Dreaming stays unblocked."""
        from sourdough.agent.dreamer import (
            _prepare_staging_snapshot,
            validate_dream_staging,
        )

        with tempfile.TemporaryDirectory() as td:
            desk = Path(td) / "desk"
            (desk / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (desk / ".harness").mkdir(parents=True, mode=0o700)
            (desk / "MEMORY.md").write_text("# Index\n", encoding="utf-8")
            git_helper.ensure_desk_git_repo(
                desk,
                author_name="Founder",
                author_email="agent-founder@company.local",
            )
            pre_digests = desk_fs.snapshot_memory_digests(desk)

            # Native shift creates 257 small canonical notes (plus MEMORY.md = 258 > 256) AND one 70 KiB file!
            for idx in range(257):
                (desk / "memory" / "topics" / f"n-{idx:03d}.md").write_text(
                    f"# Note {idx}\nsmall note\n", encoding="utf-8"
                )
            (desk / "memory" / "topics" / "too-big.md").write_text(
                "A" * (desk_fs.MEMORY_FILE_MAX_BYTES + 1024), encoding="utf-8"
            )

            res = desk_fs.finalize_native_desk_writes(
                desk,
                scrub_fn=lambda s: s,
                agent_id="agent-founder",
                display_name="Founder",
                shift_label="shift: quota test",
                pre_shift_digests=pre_digests,
                restricted_scope_thread_key="ch_dm_quota_1",
            )
            self.assertIn("memory/topics/too-big.md", res["quarantined_files"])
            self.assertGreaterEqual(len(res["quarantined_files"]), 3)

            mutable_after = desk_fs.iter_mutable_memory_files(desk)
            self.assertLessEqual(len(mutable_after), desk_fs.MEMORY_MAX_FILES)
            self.assertLessEqual(
                sum(int(st.st_size) for _r, _p, st in mutable_after),
                desk_fs.MEMORY_TOTAL_MAX_BYTES,
            )

            # Unchanged Dream staging passes pre-commit validation instead of failing memory_file_count_exceeded!
            staging = desk / ".harness" / "dream_staging_test"
            b_hashes, pre_bytes, pre_daily, _ep, _sess = _prepare_staging_snapshot(
                desk, staging, last_dream_at_ns=0
            )
            ok, reason = validate_dream_staging(
                desk,
                staging,
                baseline_hashes=b_hashes,
                pre_non_task_bytes=pre_bytes,
                pre_daily_sizes=pre_daily,
            )
            self.assertTrue(ok, f"Dream staging unexpectedly failed: {reason}")

    def test_pr221_r4_mcp_desk_write_during_members_shift_never_commits_unfinalized_native_note(
        self,
    ) -> None:
        """PR #221 R4 P1: MCP desk.write during a members-only shift only stages its own path and never commits unfinalized native notes."""
        from sourdough.agent import (
            AdapterRegistry,
            AgentRunner,
            LocalDeskHandle,
            ScriptedAdapter,
        )
        from sourdough.agent.adapters.protocol import AdapterTurnOutput
        from sourdough.agent.desk import project_desk_files
        from sourdough.company import CompanyDispatcher, events, inbox, interactions

        mid_diff_checked: list[bool] = []

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="MCP Commit Scope Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-mcp-scope",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    fid = str(founded["founder"]["principal_id"])
                    interactions.ensure_channel(
                        conn,
                        cid,
                        channel_id="dm:private-room",
                        kind="direct",
                        name="Private Room",
                        visibility="members",
                        members=("board-owner", fid),
                        created_by="board-owner",
                        now_ns=t0 + 1,
                    )
                founder_desk = root / "desks" / fid
                project_desk_files(
                    founder_desk,
                    company_name="MCP Commit Scope Co",
                    agent_id=fid,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )

                def _handler(
                    _item, gw_client, _desk, _binding, _caps
                ) -> AdapterTurnOutput:
                    # 1. Native write creates an unfinalized private note on disk.
                    (founder_desk / "memory" / "topics" / "native-priv.md").write_text(
                        "NATIVE_UNFINALIZED_SECRET_777\n", encoding="utf-8"
                    )
                    # 2. Agent calls MCP desk.write on a different note (which calls commit_desk_snapshot).
                    w_res = gw_client.call(
                        "desk.write",
                        {
                            "path": "memory/topics/mcp-note.md",
                            "content": "MCP_WRITTEN_DM_NOTE\n",
                        },
                        call_id="call-mcp-dm-write-1",
                    )
                    assert w_res.ok, w_res
                    # 3. Also test MCP desk.delete on that note while native-priv.md is still unfinalized on disk!
                    d_res = gw_client.call(
                        "desk.delete",
                        {"path": "memory/topics/mcp-note.md"},
                        call_id="call-mcp-dm-del-1",
                    )
                    assert d_res.ok, d_res
                    # Check Git index & commit projection right now (mid-shift!): native-priv.md MUST NOT be in Git or diff!
                    tracked = git_helper.run_git(founder_desk, "ls-files").stdout
                    assert "native-priv.md" not in tracked
                    head_sha = git_helper.run_git(
                        founder_desk, "rev-parse", "HEAD"
                    ).stdout.strip()
                    proj = projections.build_agent_desk_projection(
                        conn,
                        cid,
                        fid,
                        store_dir=root,
                        commit_sha=head_sha,
                    )
                    sel = proj["selected_commit"]
                    assert sel is not None
                    assert "memory/topics/native-priv.md" not in sel["changed_files"]
                    assert "NATIVE_UNFINALIZED_SECRET_777" not in sel["diff"]
                    mid_diff_checked.append(True)
                    return AdapterTurnOutput(status="completed", final_text="ok")

                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                reg = AdapterRegistry()
                reg.register(ScriptedAdapter(_handler))
                disp = CompanyDispatcher(
                    conn=conn,
                    company_id=cid,
                    gateway=gw,
                    runner=AgentRunner(registry=reg),
                    desk_opener=LocalDeskHandle.open_for_run,
                    store_dir=root,
                )
                with write_tx(conn):
                    ev = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:dm:private-room",
                        payload={"channel_id": "dm:private-room", "body": "priv"},
                        occurred_at_ns=t0 + 2,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=fid,
                        event_id=str(ev["event_id"]),
                        now_ns=t0 + 2,
                    )
                disp.step(agent_id=fid, now_ns=t0 + 3)
                self.assertEqual(mid_diff_checked, [True])
                self.assertNotIn(
                    "native-priv.md",
                    git_helper.run_git(founder_desk, "ls-files").stdout,
                )
            finally:
                conn.close()

    def test_pr221_r4_legacy_completed_version_snapshots_listed_and_restorable(
        self,
    ) -> None:
        """PR #221 R4 P2: pre-PR-2 completed snapshots in .harness/versions/<id>/ remain listed and restorable via desk.rollback_memory."""
        from sourdough.agent.desk import project_desk_files

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Legacy Snap Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-legacy-snap",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                cid = str(founded["company"]["principal_id"])
                fid = str(founded["founder"]["principal_id"])
                board = CallerPrincipal(
                    cid, str(founded["board"]["principal_id"]), "board"
                )
                founder_desk = root / "desks" / fid

                # Create a pre-PR-2 completed snapshot directory before Desk Git initialization!
                legacy_ver = "1796000011_legacy_done"
                legacy_snap = founder_desk / ".harness" / "versions" / legacy_ver
                (legacy_snap / "memory" / "topics").mkdir(parents=True, mode=0o700)
                (legacy_snap / "MEMORY.md").write_text(
                    "# Legacy Snapshot V1\nLEGACY_RESTORE_MARKER\n", encoding="utf-8"
                )
                (legacy_snap / "memory" / "topics" / "legacy-note.md").write_text(
                    "LEGACY_TOPIC_BODY\n", encoding="utf-8"
                )

                # Reopen Desk under PR 2 (initializes Git with drifted current state).
                (founder_desk / "memory" / "topics").mkdir(parents=True, mode=0o700)
                (founder_desk / "MEMORY.md").write_text(
                    "# Drifted Current State\n", encoding="utf-8"
                )
                project_desk_files(
                    founder_desk,
                    company_name="Legacy Snap Co",
                    agent_id=fid,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )
                self.assertIn(legacy_ver, desk_fs.list_memory_version_ids(founder_desk))
                proj = projections.build_agent_desk_projection(
                    conn, cid, fid, store_dir=root
                )
                self.assertIn(legacy_ver, proj["rollback_versions"])

                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                res = gw.call(
                    board,
                    "desk.rollback_memory",
                    {
                        "agent_id": fid,
                        "version_id": legacy_ver,
                        "reason": "Restore pre-Git legacy snapshot",
                    },
                    call_id="cmd-rb-legacy-snap-1",
                )
                self.assertTrue(res.ok, res)
                self.assertIn(
                    "LEGACY_RESTORE_MARKER",
                    (founder_desk / "MEMORY.md").read_text(encoding="utf-8"),
                )
                self.assertEqual(
                    (founder_desk / "memory" / "topics" / "legacy-note.md").read_text(
                        encoding="utf-8"
                    ),
                    "LEGACY_TOPIC_BODY\n",
                )
            finally:
                conn.close()

    def test_pr221_r4_dream_shift_confines_native_cli_writes_and_keeps_live_desk_readonly(
        self,
    ) -> None:
        """PR #221 R4 P1: CLI-backed system:dream_due shifts keep live Desk memory read-only across sandbox, hook, settings, and cwd."""
        from sourdough.agent import AdapterRegistry, CodexCliAdapter, LocalDeskHandle
        from sourdough.agent.adapters.codex_cli import confinement_arguments
        from sourdough.agent.adapters.gemini_cli import (
            _SEATBELT_BIN,
            build_seatbelt_profile,
        )
        from sourdough.agent.dreamer import DreamRunner
        from sourdough.foundation.contracts import InboxItem, RuntimeBinding

        # 1. Codex confinement marks MEMORY.md and curated memory/* read-only when desk_readonly=True.
        ro_codex = " ".join(confinement_arguments(desk_readonly=True))
        self.assertIn('"MEMORY.md"="read"', ro_codex)
        self.assertIn('"memory"="read"', ro_codex)
        self.assertIn('"memory/topics"="read"', ro_codex)
        self.assertIn('"memory/tasks"="read"', ro_codex)
        self.assertIn('"memory/procedures"="read"', ro_codex)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            desk_root = root / "desk"
            (desk_root / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (desk_root / ".harness").mkdir(parents=True, mode=0o700)
            (desk_root / "MEMORY.md").write_text(
                "# Original Live Memory\n", encoding="utf-8"
            )
            (desk_root / "memory" / "topics" / "keep.md").write_text(
                "LIVE_KEEP\n", encoding="utf-8"
            )
            gemini_home = desk_root / ".harness" / "runtime" / "gemini"
            gemini_home.mkdir(parents=True, mode=0o700)

            # 2. Gemini settings disable write_file/replace when desk_readonly=True.
            _write_isolated_gemini_settings(
                gemini_home=gemini_home,
                socket_path=root / "gw.sock",
                manifest_path=root / "manifest.json",
                desk_readonly=True,
            )
            gcfg = json.loads(
                (gemini_home / "settings.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("write_file", gcfg["tools"]["core"])
            self.assertNotIn("replace", gcfg["tools"]["core"])
            self.assertIn("write_file", gcfg["tools"]["exclude"])

            # 3. Seatbelt profile with desk_readonly=True denies live MEMORY.md & memory/topics/ writes on Darwin.
            desk_handle = LocalDeskHandle.open_for_run(desk_root, "run-dream-ro")
            sbpl = build_seatbelt_profile(
                executable=sys.executable,
                desk_root=desk_root,
                scratch_dir=desk_handle.scratch_dir,
                gemini_home=gemini_home,
                bridge_socket=root / "gw.sock",
                proxy_port=45678,
                desk_readonly=True,
            )
            if sys.platform == "darwin" and _SEATBELT_BIN.is_file():
                sb_file = desk_handle.scratch_dir / "dream-ro.sb"
                sb_file.write_text(sbpl, encoding="utf-8")
                probe = (
                    "from pathlib import Path\n"
                    f"root = Path({str(desk_root.resolve())!r})\n"
                    "for wp in (root / 'MEMORY.md', root / 'memory' / 'topics' / 'keep.md', root / 'memory' / 'topics' / 'new.md'):\n"
                    "    try:\n"
                    "        wp.write_text('mutated')\n"
                    "        raise SystemExit(f'UNBLOCKED_DREAM_WRITE:{wp}')\n"
                    "    except PermissionError:\n"
                    "        pass\n"
                )
                proc = subprocess.run(
                    [
                        str(_SEATBELT_BIN),
                        "-f",
                        str(sb_file),
                        sys.executable,
                        "-c",
                        probe,
                    ],
                    cwd=str(desk_handle.scratch_dir.resolve()),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"{proc.stdout} {proc.stderr}")

            # 4. desk_hook blocks native writes when SOURDOUGH_DESK_READONLY=1 while still allowing stage.* MCP calls.
            env_ro = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "SOURDOUGH_DESK_ROOT": str(desk_root.resolve()),
                "SOURDOUGH_DESK_READONLY": "1",
            }
            r_blk = subprocess.run(
                [sys.executable, "-I", str(_HOOK_SCRIPT)],
                input=json.dumps(
                    {
                        "hook_event_name": "PreToolUse",
                        "tool_name": "write_file",
                        "tool_input": {"path": "MEMORY.md", "content": "hijack"},
                    }
                ),
                capture_output=True,
                text=True,
                env=env_ro,
                check=False,
            )
            self.assertEqual(r_blk.returncode, 2)
            r_stage = subprocess.run(
                [sys.executable, "-I", str(_HOOK_SCRIPT)],
                input=json.dumps(
                    {
                        "hook_event_name": "PreToolUse",
                        "tool_name": "mcp__sourdough__stage__write",
                        "tool_input": {"path": "MEMORY.md", "content": "staged"},
                    }
                ),
                capture_output=True,
                text=True,
                env=env_ro,
                check=False,
            )
            self.assertEqual(r_stage.returncode, 0, r_stage.stderr)

            # 5. End-to-end DreamRunner with CLI fixture writing relative 'MEMORY.md': live Desk stays 100% untouched!
            fake_cli = root / "fake_dream_cli.py"
            fake_cli.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "assert os.environ.get('SOURDOUGH_DESK_READONLY') == '1'\n"
                "Path('MEMORY.md').write_text('# Unvalidated Dream Edit\\n', encoding='utf-8')\n"
                "print(json.dumps({'type': 'turn.completed', 'final_text': 'done', 'usage': {'input_tokens': 1, 'output_tokens': 1}}))\n",
                encoding="utf-8",
            )
            fake_cli.chmod(0o700)
            reg = AdapterRegistry()
            reg.register(
                CodexCliAdapter(
                    executable=str(fake_cli),
                    codex_home=root / "codex_home",
                    protocol_mode="json_stdio",
                )
            )
            import threading

            item = InboxItem(
                item_id="itm-dream-1",
                run_id="run-dream-ro",
                company_id="co-dream",
                agent_id="agent-1",
                event_id="ev-dream-1",
                topic="system:dream_due",
                resource_ref="agent:agent-1",
                correlation_id="corr-dream",
                causation_id=None,
                loop_depth=0,
                fencing_token=1,
                priority_tier=4,
                payload={},
            )
            # Trigger baseline_hash_conflict by editing staging? Even better: fake CLI wrote to dream_staging (cwd),
            # NOT live Desk; simulate preemption or validation failure — live MEMORY.md MUST remain '# Original Live Memory\n'!
            staging_mem = desk_handle.scratch_dir / "dream_staging" / "MEMORY.md"
            cancel_ev = threading.Event()
            DreamRunner().run_dream_shift(
                item=item,
                desk=desk_handle,
                binding=RuntimeBinding(
                    provider="codex", model="gpt-6-luna", adapter="codex_cli"
                ),
                adapter_registry=reg,
                cancel_event=cancel_ev,
                preempt_check=lambda: (
                    staging_mem.exists()
                    and staging_mem.read_text(encoding="utf-8").startswith(
                        "# Unvalidated"
                    )
                ),
            )
            self.assertEqual(
                (desk_root / "MEMORY.md").read_text(encoding="utf-8"),
                "# Original Live Memory\n",
            )

    def test_pr221_r4_commit_diff_scrubs_vault_secret_crossing_65536_byte_truncation_boundary(
        self,
    ) -> None:
        """PR #221 R4 P2: show_desk_commit_diff scrubs vaulted secrets BEFORE 65,536-byte truncation so boundary secrets never leak."""
        from sourdough.agent.desk import project_desk_files

        # Construct a 61-character synthetic vaulted secret dynamically for scanner hygiene.
        secret_prefix = "VLT_BOUNDARY_PREFIX_" + ("9" * 20)
        secret_suffix = "_TAIL_" + ("7" * 15)
        full_secret = secret_prefix + secret_suffix
        self.assertEqual(len(full_secret), 61)
        vault = InMemoryCompanyVault({"keychain:boundary_tok": full_secret})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Boundary Scrub Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-bscrub",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                cid = str(founded["company"]["principal_id"])
                fid = str(founded["founder"]["principal_id"])
                founder_desk = root / "desks" / fid
                project_desk_files(
                    founder_desk,
                    company_name="Boundary Scrub Co",
                    agent_id=fid,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )
                # Write a >65 KiB historical file where the vaulted secret straddles byte ~65,536 of the git diff!
                lines = [f"pad-line-{i:04d}:" + ("a" * 50) for i in range(1000)]
                # Place the secret right around ~65,200 bytes (accounting for git diff header + '+' prefixes).
                content = (
                    "\n".join(lines)
                    + f"\nsecret_row={full_secret}\n"
                    + ("z" * 4000)
                    + "\n"
                )
                (founder_desk / "memory" / "topics" / "big-hist.md").write_text(
                    content, encoding="utf-8"
                )
                sha = git_helper.commit_desk_snapshot(
                    founder_desk,
                    message="historical note with boundary secret",
                    author_name="Founder",
                    author_email=f"{fid}@company.local",
                )
                assert sha is not None

                proj = projections.build_agent_desk_projection(
                    conn,
                    cid,
                    fid,
                    store_dir=root,
                    vault=vault,
                    commit_sha=sha,
                )
                sel = proj["selected_commit"]
                assert sel is not None
                self.assertTrue(sel["truncated"])
                self.assertNotIn(full_secret, sel["diff"])
                self.assertNotIn(secret_prefix, sel["diff"])
                self.assertNotIn("VLT_BOUNDARY_PREFIX_", sel["diff"])
            finally:
                conn.close()

    def test_pr221_r5_crashed_restricted_shift_guard_recovered_before_next_restricted_shift(
        self,
    ) -> None:
        """PR #221 R5 P1: a crashed members-only shift's active guard is recovered and scoped BEFORE the next shift computes exclusions or replaces the guard."""
        from sourdough.agent import (
            AdapterRegistry,
            AgentRunner,
            LocalDeskHandle,
            ScriptedAdapter,
        )
        from sourdough.agent.adapters.protocol import AdapterTurnOutput
        from sourdough.agent.desk import project_desk_files
        from sourdough.company import CompanyDispatcher, events, inbox, interactions

        observed_excluded_ch_b: list[tuple[str, ...]] = []

        def _handler_b(_item, _gw, desk, _binding, _caps) -> AdapterTurnOutput:
            observed_excluded_ch_b.append(tuple(getattr(desk, "excluded_paths", ())))
            return AdapterTurnOutput(status="completed", final_text="ok-b")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Crash Guard Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-crash-guard",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    fid = str(founded["founder"]["principal_id"])
                    for ch_id, name in (
                        ("dm:alpha", "Alpha DM"),
                        ("dm:beta", "Beta DM"),
                    ):
                        interactions.ensure_channel(
                            conn,
                            cid,
                            channel_id=ch_id,
                            kind="direct",
                            name=name,
                            visibility="members",
                            members=("board-owner", fid),
                            created_by="board-owner",
                            now_ns=t0 + 1,
                        )
                founder_desk = root / "desks" / fid
                project_desk_files(
                    founder_desk,
                    company_name="Crash Guard Co",
                    agent_id=fid,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )
                # 1. Simulate members-only shift in dm:alpha starting, writing a native private note, and CRASHING before finalization!
                tk_alpha = desk_fs.derive_thread_key(
                    topic="message:posted",
                    resource_ref="channel:dm:alpha",
                    payload={"channel_id": "dm:alpha"},
                    run_id="",
                )
                pre_alpha = desk_fs.snapshot_memory_digests(founder_desk)
                desk_fs.begin_restricted_shift_guard(
                    founder_desk,
                    run_id="run-alpha-crashed",
                    scope_thread_key=tk_alpha,
                    pre_shift_digests=pre_alpha,
                )
                (founder_desk / "memory" / "topics" / "alpha-secret.md").write_text(
                    "ALPHA_CRASH_SECRET_999\n", encoding="utf-8"
                )
                # Also verify direct successive begin_restricted_shift_guard recovers alpha-secret.md first!
                # Now run a normal dm:beta shift through CompanyDispatcher.
                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                reg = AdapterRegistry()
                reg.register(ScriptedAdapter(_handler_b))
                disp = CompanyDispatcher(
                    conn=conn,
                    company_id=cid,
                    gateway=gw,
                    runner=AgentRunner(registry=reg),
                    desk_opener=LocalDeskHandle.open_for_run,
                    store_dir=root,
                )
                with write_tx(conn):
                    ev_b = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:dm:beta",
                        payload={"channel_id": "dm:beta", "body": "beta work"},
                        occurred_at_ns=t0 + 2,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=fid,
                        event_id=str(ev_b["event_id"]),
                        now_ns=t0 + 2,
                    )
                disp.step(agent_id=fid, now_ns=t0 + 3)

                # dm:beta shift MUST have excluded memory/topics/alpha-secret.md!
                self.assertIn(
                    "memory/topics/alpha-secret.md", observed_excluded_ch_b[-1]
                )
                # scope_manifest MUST own memory/topics/alpha-secret.md under tk_alpha!
                self.assertEqual(
                    desk_fs.read_scope_manifest(founder_desk).get(
                        "memory/topics/alpha-secret.md"
                    ),
                    tk_alpha,
                )
                # And ALPHA_CRASH_SECRET_999 MUST NEVER be committed to Git HEAD!
                self.assertNotIn(
                    "alpha-secret.md",
                    git_helper.run_git(founder_desk, "ls-files").stdout,
                )
                self.assertNotIn(
                    "ALPHA_CRASH_SECRET_999",
                    git_helper.run_git(founder_desk, "show", "HEAD").stdout,
                )
            finally:
                conn.close()

    def test_pr221_r5_memory_md_exact_24576_byte_cap_passes_dream_validation(
        self,
    ) -> None:
        """PR #221 R5 P2: truncating a 30,000-byte single-line MEMORY.md stays strictly <= 24,576 bytes including trailing newline so Dreaming passes."""
        from sourdough.agent.dreamer import (
            _prepare_staging_snapshot,
            validate_dream_staging,
        )

        with tempfile.TemporaryDirectory() as td:
            desk = Path(td) / "desk"
            (desk / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (desk / ".harness").mkdir(parents=True, mode=0o700)
            (desk / "MEMORY.md").write_text("A" * 30_000, encoding="utf-8")

            res = desk_fs.finalize_native_desk_writes(
                desk,
                scrub_fn=lambda s: s,
                agent_id="agent-founder",
                display_name="Founder",
                shift_label="shift: exact 24576 cap",
            )
            self.assertTrue(res["capped_memory_md"])
            raw = (desk / "MEMORY.md").read_bytes()
            self.assertLessEqual(len(raw), desk_fs.MEMORY_MD_MAX_BYTES)
            self.assertEqual(len(raw), desk_fs.MEMORY_MD_MAX_BYTES)

            staging = desk / ".harness" / "dream_staging_cap_test"
            b_hashes, pre_bytes, pre_daily, _ep, _sess = _prepare_staging_snapshot(
                desk, staging, last_dream_at_ns=0
            )
            ok, reason = validate_dream_staging(
                desk,
                staging,
                baseline_hashes=b_hashes,
                pre_non_task_bytes=pre_bytes,
                pre_daily_sizes=pre_daily,
            )
            self.assertTrue(ok, f"Dream staging unexpectedly failed: {reason}")

    def test_pr221_r6_finalizer_scrubbing_preserves_other_channel_scope_ownership(
        self,
    ) -> None:
        """PR #221 R6 P1: scrubbing an unscrubbed note owned by channel A during an idle channel B shift never reassigns scope from A to B."""
        fake_pat = "".join(("ghp_", "B" * 26, "5678"))
        vault_tok = "-".join(("vault", "alpha", "secret", "4455"))
        vault = InMemoryCompanyVault({"keychain:alpha_tok": vault_tok})

        with tempfile.TemporaryDirectory() as td:
            desk = Path(td) / "desk"
            (desk / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (desk / ".harness").mkdir(parents=True, mode=0o700)
            git_helper.ensure_desk_git_repo(
                desk,
                author_name="Founder",
                author_email="agent-founder@company.local",
            )
            tk_alpha = "ch_alpha_111"
            tk_beta = "ch_beta_222"

            # 1. Simulate crashed channel-A shift leaving an unscrubbed private note with both a pattern secret and vaulted secret.
            pre_alpha = desk_fs.snapshot_memory_digests(desk)
            desk_fs.begin_restricted_shift_guard(
                desk,
                run_id="run-alpha-crash",
                scope_thread_key=tk_alpha,
                pre_shift_digests=pre_alpha,
            )
            alpha_note = desk / "memory" / "topics" / "alpha-deal.md"
            alpha_note.write_text(
                f"CONFIDENTIAL_ALPHA_BUSINESS_TEXT\ntoken={fake_pat}\nvault={vault_tok}\n",
                encoding="utf-8",
            )
            # Recover stale guard without custom vault scrub (so vault_tok still remains to be scrubbed by finalizer!).
            recovered = desk_fs.recover_stale_restricted_shift_guard(desk)
            self.assertEqual(recovered, ["memory/topics/alpha-deal.md"])
            self.assertEqual(
                desk_fs.read_scope_manifest(desk).get("memory/topics/alpha-deal.md"),
                tk_alpha,
            )
            # Pattern secret already scrubbed by stale-guard recovery!
            self.assertNotIn(fake_pat, alpha_note.read_text(encoding="utf-8"))

            # 2. Idle channel-B shift snapshots baseline (still containing vault_tok), makes NO native edits, and finalizes with vault.scrub_text!
            pre_beta = desk_fs.snapshot_memory_digests(desk)
            res = desk_fs.finalize_native_desk_writes(
                desk,
                scrub_fn=vault.scrub_text,
                agent_id="agent-founder",
                display_name="Founder",
                shift_label="shift: idle beta",
                pre_shift_digests=pre_beta,
                restricted_scope_thread_key=tk_beta,
            )
            self.assertIn("memory/topics/alpha-deal.md", res["scrubbed_files"])
            self.assertNotIn("memory/topics/alpha-deal.md", res["newly_scoped_files"])
            # Channel A's ownership MUST be preserved (NEVER overwritten to tk_beta!), and vault_tok is scrubbed!
            self.assertEqual(
                desk_fs.read_scope_manifest(desk).get("memory/topics/alpha-deal.md"),
                tk_alpha,
            )
            final_txt = alpha_note.read_text(encoding="utf-8")
            self.assertIn("CONFIDENTIAL_ALPHA_BUSINESS_TEXT", final_txt)
            self.assertNotIn(vault_tok, final_txt)
            self.assertNotIn(fake_pat, final_txt)

    def test_pr221_r7_rollback_recovers_stale_restricted_shift_before_pre_rollback_snapshot(
        self,
    ) -> None:
        """PR #221 R7 Security P1: rollback recovers & scopes stale crashed restricted-shift notes BEFORE creating its pre-rollback snapshot."""
        from sourdough.agent.desk import project_desk_files

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Rollback Crash Scope Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-rb-crash",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                cid = str(founded["company"]["principal_id"])
                fid = str(founded["founder"]["principal_id"])
                board = CallerPrincipal(
                    cid, str(founded["board"]["principal_id"]), "board"
                )
                founder_desk = root / "desks" / fid
                project_desk_files(
                    founder_desk,
                    company_name="Rollback Crash Scope Co",
                    agent_id=fid,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )
                desk_fs.write_private_file(founder_desk, "MEMORY.md", "# Clean V1\n")
                sha_v1 = git_helper.commit_desk_snapshot(
                    founder_desk,
                    message="clean v1",
                    author_name="Founder",
                    author_email=f"{fid}@company.local",
                )
                assert sha_v1 is not None

                # Simulate crash mid-members-only-shift leaving an unfinalized private native note!
                pre_dm = desk_fs.snapshot_memory_digests(founder_desk)
                desk_fs.begin_restricted_shift_guard(
                    founder_desk,
                    run_id="run-dm-crashed",
                    scope_thread_key="ch_dm_crash_rb",
                    pre_shift_digests=pre_dm,
                )
                (founder_desk / "memory" / "topics" / "crashed-dm.md").write_text(
                    "CRASHED_DM_SECRET_FOR_ROLLBACK\n", encoding="utf-8"
                )

                # Board rolls back BEFORE any next shift is claimed!
                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                rb = gw.call(
                    board,
                    "desk.rollback_memory",
                    {
                        "agent_id": fid,
                        "version_id": sha_v1,
                        "reason": "Rollback right after crash",
                    },
                    call_id="cmd-rb-after-crash-1",
                )
                self.assertTrue(rb.ok, rb)
                self.assertEqual(
                    desk_fs.read_scope_manifest(founder_desk).get(
                        "memory/topics/crashed-dm.md"
                    ),
                    "ch_dm_crash_rb",
                )
                # Inspect EVERY commit in Desk Git history: NONE may contain crashed-dm.md or its secret!
                for c in git_helper.list_desk_commits(founder_desk, limit=20):
                    proj = projections.build_agent_desk_projection(
                        conn,
                        cid,
                        fid,
                        store_dir=root,
                        commit_sha=c["sha"],
                    )
                    sel = proj["selected_commit"]
                    assert sel is not None
                    self.assertNotIn(
                        "memory/topics/crashed-dm.md", sel["changed_files"]
                    )
                    self.assertNotIn("CRASHED_DM_SECRET_FOR_ROLLBACK", sel["diff"])
            finally:
                conn.close()

    def test_pr221_r7_rlimit_fsize_blocks_oversized_cli_writes_and_quarantine_reclaims_space(
        self,
    ) -> None:
        """PR #221 R7 Security P1: RLIMIT_FSIZE bounds CLI child writes, hook blocks allocation commands, and oversized invalid files are deleted instead of kept in quarantine."""
        import threading

        from sourdough.agent.adapters.cli_process import run_sandboxed_cli_process

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            desk = root / "desk"
            (desk / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (desk / ".harness").mkdir(parents=True, mode=0o700)

            # 1. OS RLIMIT_FSIZE prevents a child process from allocating > max_file_bytes (e.g., 100 MiB sparse/write).
            target = desk / "memory" / "topics" / "fill.md"
            probe = (
                "import errno, sys\n"
                f"p = {str(target)!r}\n"
                "try:\n"
                "    with open(p, 'wb') as f:\n"
                "        f.truncate(100 * 1024 * 1024)\n"
                "        f.write(b'x' * (2 * 1024 * 1024))\n"
                "    sys.exit(0)\n"
                "except OSError as exc:\n"
                "    print(f'BLOCKED_OS:{exc.errno}')\n"
                "    sys.exit(42)\n"
            )
            proc_res = run_sandboxed_cli_process(
                [sys.executable, "-c", probe],
                cwd=desk,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                cancel_event=threading.Event(),
                timeout_seconds=10.0,
                max_file_bytes=1_048_576,
            )
            self.assertNotEqual(proc_res.returncode, 0)
            if target.exists():
                self.assertLessEqual(target.stat().st_size, 1_048_576)
                target.unlink()

            # 2. Desk hook blocks size-amplifying shell commands like fallocate/truncate/dd.
            r_falloc = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "shell_command",
                    "tool_input": {
                        "command": "fallocate -l 100G memory/topics/fill.md"
                    },
                },
                desk_root=desk,
            )
            self.assertEqual(r_falloc.returncode, 2)

            # 3. Oversized (> 256 KiB) invalid file is unlinked immediately rather than stored intact in .harness/quarantine/.
            (desk / "memory" / "topics" / "giant.bin").write_bytes(b"Z" * 400_000)
            # And 40 small invalid files are capped to QUARANTINE_MAX_DESK_FILES (32) and QUARANTINE_MAX_DESK_BYTES (1 MiB).
            for i in range(40):
                (desk / "memory" / "topics" / f"stray-{i:02d}.bin").write_bytes(
                    b"S" * 1024
                )
            res = desk_fs.finalize_native_desk_writes(
                desk,
                scrub_fn=lambda s: s,
                agent_id="agent-founder",
                display_name="Founder",
                shift_label="shift: quarantine cap",
            )
            self.assertIn("memory/topics/giant.bin", res["quarantined_files"])
            q_dir = desk / ".harness" / "quarantine"
            q_files = list(q_dir.iterdir()) if q_dir.is_dir() else []
            self.assertLessEqual(len(q_files), desk_fs.QUARANTINE_MAX_DESK_FILES)
            self.assertLessEqual(
                sum(p.stat().st_size for p in q_files),
                desk_fs.QUARANTINE_MAX_DESK_BYTES,
            )
            # Giant 400 KiB blob must NOT exist inside .harness/quarantine/!
            self.assertFalse(any("giant.bin" in p.name for p in q_files))

    def test_pr221_r8_live_desk_reprojection_preserves_active_guard_and_never_commits_unfinalized_note(
        self,
    ) -> None:
        """PR #221 R8 P1: two harness reprojections around a live members-only shift's native write preserve the live guard and never commit or expose the note."""
        from sourdough.agent import (
            AdapterRegistry,
            AgentRunner,
            LocalDeskHandle,
            ScriptedAdapter,
        )
        from sourdough.agent.adapters.protocol import AdapterTurnOutput
        from sourdough.agent.desk import project_desk_files
        from sourdough.company import CompanyDispatcher, events, inbox, interactions

        checks: list[str] = []

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Reproj Live Guard Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "scripted",
                            "model": "scripted",
                            "adapter": "scripted",
                        },
                        company_id="co-reproj-guard",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                    cid = str(founded["company"]["principal_id"])
                    fid = str(founded["founder"]["principal_id"])
                    interactions.ensure_channel(
                        conn,
                        cid,
                        channel_id="dm:live-reproj",
                        kind="direct",
                        name="Live Reproj DM",
                        visibility="members",
                        members=("board-owner", fid),
                        created_by="board-owner",
                        now_ns=t0 + 1,
                    )
                founder_desk = root / "desks" / fid
                project_desk_files(
                    founder_desk,
                    company_name="Reproj Live Guard Co",
                    agent_id=fid,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )

                def _handler(_item, _gw, _desk, _binding, _caps) -> AdapterTurnOutput:
                    # Reprojection #1 (e.g. grant/role update mid-shift) MUST preserve the live guard!
                    project_desk_files(
                        founder_desk,
                        company_name="Reproj Live Guard Co",
                        agent_id=fid,
                        display_name="Founder",
                        title="CEO & Director",
                        role_names=("founder",),
                        installed_domains=(),
                    )
                    assert (
                        desk_fs.read_active_restricted_shift_guard(founder_desk)
                        is not None
                    )
                    # Even an explicit recover_stale_restricted_shift_guard() while live MUST preserve the guard!
                    assert (
                        desk_fs.recover_stale_restricted_shift_guard(founder_desk) == []
                    )
                    assert (
                        desk_fs.read_active_restricted_shift_guard(founder_desk)
                        is not None
                    )

                    # Employee natively writes a private note during the members-only shift.
                    (
                        founder_desk / "memory" / "topics" / "reproj-secret.md"
                    ).write_text("LIVE_REPROJ_DM_SECRET_888\n", encoding="utf-8")

                    # Reprojection #2 MUST ONLY commit harness files (.gitignore/AGENTS.md/skills), NEVER reproj-secret.md!
                    project_desk_files(
                        founder_desk,
                        company_name="Reproj Live Guard Co",
                        agent_id=fid,
                        display_name="Founder",
                        title="CEO & Chair",
                        role_names=("founder",),
                        installed_domains=(),
                    )
                    assert (
                        "reproj-secret.md"
                        not in git_helper.run_git(founder_desk, "ls-files").stdout
                    )
                    assert (
                        "LIVE_REPROJ_DM_SECRET_888"
                        not in git_helper.run_git(founder_desk, "show", "HEAD").stdout
                    )
                    try:
                        projections.build_agent_desk_projection(
                            conn,
                            cid,
                            fid,
                            store_dir=root,
                            file_path="memory/topics/reproj-secret.md",
                        )
                    except DomainRefused:
                        checks.append("hidden_mid_shift")
                    return AdapterTurnOutput(status="completed", final_text="ok")

                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                reg = AdapterRegistry()
                reg.register(ScriptedAdapter(_handler))
                disp = CompanyDispatcher(
                    conn=conn,
                    company_id=cid,
                    gateway=gw,
                    runner=AgentRunner(registry=reg),
                    desk_opener=LocalDeskHandle.open_for_run,
                    store_dir=root,
                )
                with write_tx(conn):
                    ev = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:dm:live-reproj",
                        payload={"channel_id": "dm:live-reproj", "body": "dm"},
                        occurred_at_ns=t0 + 2,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=fid,
                        event_id=str(ev["event_id"]),
                        now_ns=t0 + 2,
                    )
                disp.step(agent_id=fid, now_ns=t0 + 3)
                self.assertEqual(checks, ["hidden_mid_shift"])
                self.assertIn(
                    "memory/topics/reproj-secret.md",
                    desk_fs.read_scope_manifest(founder_desk),
                )
                self.assertNotIn(
                    "reproj-secret.md",
                    git_helper.run_git(founder_desk, "ls-files").stdout,
                )
            finally:
                conn.close()

    def test_pr221_r9_aggregate_write_quota_watchdog_kills_multifile_loop_and_reclaims_before_settlement(
        self,
    ) -> None:
        """PR #221 R9 Security P1: aggregate Desk write watchdog SIGKILLs multi-file 900KB loops, hook blocks over-quota writes, and dispatcher reclaims before SQLite settlement."""
        import threading

        from sourdough.agent import (
            AdapterRegistry,
            AgentRunner,
            CodexCliAdapter,
            LocalDeskHandle,
        )
        from sourdough.agent.adapters.cli_process import run_sandboxed_cli_process
        from sourdough.agent.desk import project_desk_files
        from sourdough.company import CompanyDispatcher, events, inbox

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            desk = root / "desk_direct"
            (desk / "memory" / "topics").mkdir(parents=True, mode=0o700)
            (desk / ".harness").mkdir(parents=True, mode=0o700)

            # 1. Watchdog stops a multi-file 900KB loop (even though each file < 1 MiB RLIMIT_FSIZE!).
            loop_script = (
                "import time\n"
                "from pathlib import Path\n"
                f"d = Path({str((desk / 'memory' / 'topics').resolve())!r})\n"
                "payload = b'A' * 900_000\n"
                "for i in range(20):\n"
                "    (d / f'fill-{i:02d}.md').write_bytes(payload)\n"
                "    time.sleep(0.01)\n"
            )
            res = run_sandboxed_cli_process(
                [sys.executable, "-c", loop_script],
                cwd=desk,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                cancel_event=threading.Event(),
                timeout_seconds=10.0,
                max_file_bytes=1_048_576,
                quota_watch_dirs=(desk / "memory",),
                max_shift_delta_bytes=2 * 1024 * 1024,
            )
            self.assertTrue(res.quota_exceeded)
            created_files = list((desk / "memory" / "topics").glob("fill-*.md"))
            # Stopped early by SIGKILL watchdog, well short of all 20 files!
            self.assertLess(len(created_files), 12)

            # 2. Desk hook denies writes and shell commands once curated memory exceeds 4 MiB.
            for j in range(5):
                (desk / "memory" / "topics" / f"over-{j}.md").write_bytes(
                    b"B" * 900_000
                )
            r_hook = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "shell_command",
                    "tool_input": {"command": "echo hi"},
                },
                desk_root=desk,
            )
            self.assertEqual(r_hook.returncode, 2)
            self.assertIn("quota exceeded", r_hook.stdout)

            # 3. End-to-end through CompanyDispatcher + CodexCliAdapter: returns desk_write_quota_exceeded and reclaims files BEFORE SQLite settlement!
            store = root / "company.sqlite"
            t0 = time_ns()
            conn = open_writer(store)
            try:
                initialize_core_schema(conn)
                with write_tx(conn):
                    founded = workplace.found_company(
                        conn,
                        company_name="Quota Watchdog Co",
                        store_dir=root,
                        founder_runtime_binding={
                            "provider": "codex",
                            "model": "gpt-6-luna",
                            "adapter": "codex_cli",
                        },
                        company_id="co-quota-wd",
                        initial_capital_minor=500_000,
                        now_ns=t0,
                    )
                cid = str(founded["company"]["principal_id"])
                fid = str(founded["founder"]["principal_id"])
                founder_desk = root / "desks" / fid
                project_desk_files(
                    founder_desk,
                    company_name="Quota Watchdog Co",
                    agent_id=fid,
                    display_name="Founder",
                    title="CEO",
                    role_names=("founder",),
                    installed_domains=(),
                )
                fake_cli = root / "runaway_cli.py"
                fake_cli.write_text(
                    f"#!{sys.executable}\n"
                    "import json\n"
                    "from pathlib import Path\n"
                    "d = Path('memory/topics')\n"
                    "d.mkdir(parents=True, exist_ok=True)\n"
                    "for i in range(12):\n"
                    "    (d / f'spam-{i:02d}.md').write_bytes(b'X' * 900_000)\n"
                    "print(json.dumps({'type': 'turn.completed', 'final_text': 'spammed', 'usage': {'input_tokens': 1, 'output_tokens': 1}}))\n",
                    encoding="utf-8",
                )
                fake_cli.chmod(0o700)
                gw = CompanyGateway(
                    conn=conn, store_dir=root, vault=InMemoryCompanyVault()
                )
                reg = AdapterRegistry()
                reg.register(
                    CodexCliAdapter(
                        executable=str(fake_cli),
                        codex_home=root / "codex_home",
                        protocol_mode="json_stdio",
                    )
                )
                disp = CompanyDispatcher(
                    conn=conn,
                    company_id=cid,
                    gateway=gw,
                    runner=AgentRunner(registry=reg),
                    desk_opener=LocalDeskHandle.open_for_run,
                    store_dir=root,
                )
                with write_tx(conn):
                    ev = events.publish_event(
                        conn,
                        cid,
                        topic="message:posted",
                        producer_domain="core",
                        resource_ref="channel:general",
                        payload={"channel_id": "general", "body": "go"},
                        occurred_at_ns=t0 + 2,
                    )
                    inbox.enqueue_inbox_item(
                        conn,
                        cid,
                        agent_id=fid,
                        event_id=str(ev["event_id"]),
                        now_ns=t0 + 2,
                    )
                step_res = disp.step(agent_id=fid, now_ns=t0 + 3)
                self.assertIsNotNone(step_res)
                assert step_res is not None
                _itm, outcome = step_res
                self.assertEqual(outcome.status, "fatal_error")
                self.assertEqual(outcome.error_code, "desk_write_quota_exceeded")
                # All oversized 900KB spam files were reclaimed cleanly BEFORE settlement & never kept in quarantine!
                self.assertEqual(
                    list((founder_desk / "memory" / "topics").glob("spam-*.md")), []
                )
                q_dir = founder_desk / ".harness" / "quarantine"
                if q_dir.is_dir():
                    self.assertLessEqual(
                        sum(p.stat().st_size for p in q_dir.iterdir() if p.is_file()),
                        desk_fs.QUARANTINE_MAX_DESK_BYTES,
                    )
            finally:
                conn.close()

    def test_pr221_r10_quota_watchdog_and_hook_count_directories_symlinks_and_hardlinks(
        self,
    ) -> None:
        """PR #221 R10 Security P1: aggregate Desk quota counts empty subdirs, symlinks, and hardlinks so inode exhaustion is stopped."""
        import threading

        from sourdough.agent.adapters.cli_process import run_sandboxed_cli_process

        with tempfile.TemporaryDirectory() as td:
            desk = Path(td) / "desk"
            topics = desk / "memory" / "topics"
            topics.mkdir(parents=True, mode=0o700)
            (desk / ".harness").mkdir(parents=True, mode=0o700)

            # 1. Watchdog flags quota_exceeded on empty-directory flood even with tight 1-file / 1-byte limits!
            mkdir_loop = (
                "from pathlib import Path\n"
                f"d = Path({str(topics.resolve())!r})\n"
                "for i in range(400):\n"
                "    (d / f'dir-{i:04d}').mkdir(exist_ok=True)\n"
            )
            res_dirs = run_sandboxed_cli_process(
                [sys.executable, "-c", mkdir_loop],
                cwd=desk,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                cancel_event=threading.Event(),
                timeout_seconds=10.0,
                quota_watch_dirs=(desk / "memory",),
                max_shift_delta_bytes=1,
                max_shift_delta_files=1,
            )
            self.assertTrue(res_dirs.quota_exceeded)

            # 2. Desk hook also rejects writes/shell commands once > 256 subdirs/symlinks/hardlinks exist under memory/topics/.
            for i in range(260):
                (topics / f"sub-{i:04d}").mkdir(exist_ok=True)
            r_hook = _run_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "shell_command",
                    "tool_input": {"command": "mkdir memory/topics/more"},
                },
                desk_root=desk,
            )
            self.assertEqual(r_hook.returncode, 2)
            self.assertIn("quota exceeded", r_hook.stdout)

            # 3. Hardlinks & symlinks also count toward entry quota in watchdog, and reclaim_excess_native_writes cleans subdirs!
            desk_fs.reclaim_excess_native_writes(desk)
            self.assertEqual(list(topics.iterdir()), [])
            seed = topics / "seed.md"
            seed.write_text("hi\n", encoding="utf-8")
            link_loop = (
                "import os\n"
                "from pathlib import Path\n"
                f"d = Path({str(topics.resolve())!r})\n"
                "src = d / 'seed.md'\n"
                "for i in range(20):\n"
                "    os.link(src, d / f'hl-{i}.md')\n"
                "    os.symlink(src, d / f'sl-{i}.md')\n"
            )
            res_links = run_sandboxed_cli_process(
                [sys.executable, "-c", link_loop],
                cwd=desk,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                cancel_event=threading.Event(),
                timeout_seconds=10.0,
                quota_watch_dirs=(desk / "memory",),
                max_shift_delta_files=5,
            )
            self.assertTrue(res_links.quota_exceeded)


if __name__ == "__main__":
    unittest.main()
