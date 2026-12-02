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


if __name__ == "__main__":
    unittest.main()
