import http.client
import json
import os
import re
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

from sourdough.company.founding import FoundingTerms, found
from sourdough.company.governance import bind_board_principal
from sourdough.storage.lease import hold_company_writer

LOOPBACK_ORIGIN_RE = re.compile(r"^http://127\.0\.0\.1:([1-9][0-9]{0,4})(/.*)?$")


class ConnectedFlow(unittest.TestCase):
    """End-to-end verification of the Zig macOS desktop shell contract and managed run-company bridge."""

    def test_end_to_end(self):
        repo_root = Path(__file__).resolve().parents[3]
        desktop_dir = repo_root / "apps" / "desktop"

        # 1. Verify required Zig desktop shell files and .gitignore exclusions exist.
        required_files = [
            desktop_dir / "build.zig",
            desktop_dir / "README.md",
            desktop_dir / "src" / "origin.zig",
            desktop_dir / "src" / "main.zig",
            desktop_dir / "src" / "macos_webview.m",
        ]
        for path in required_files:
            self.assertTrue(
                path.is_file(), f"Missing required desktop shell file: {path}"
            )

        gitignore_text = (repo_root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("/apps/desktop/zig-out/", gitignore_text)
        self.assertIn("/apps/desktop/.zig-cache/", gitignore_text)

        # 2. Verify security & native macOS integration invariants in desktop shell sources.
        origin_zig = (desktop_dir / "src" / "origin.zig").read_text(encoding="utf-8")
        self.assertIn("http://127.0.0.1:", origin_zig)
        self.assertIn("parseLoopbackOrigin", origin_zig)
        self.assertIn("extractWebUrlFromAnnouncement", origin_zig)

        macos_m = (desktop_dir / "src" / "macos_webview.m").read_text(encoding="utf-8")
        for required_marker in (
            "nonPersistentDataStore",
            "decidePolicyForNavigationAction",
            "createWebViewWithConfiguration",
            "NSWindowStyleMaskFullSizeContentView",
            "titlebarAppearsTransparent",
            "desktopHost = 'macos'",
            "com.apple.screenIsLocked",
            "NSWorkspaceWillSleepNotification",
            "__sdLockScreen",
            "sdNotify",
            "UNUserNotificationCenter",
            "setupMainMenu",
        ):
            self.assertIn(required_marker, macos_m)

        # 3. Verify real `python -m sourdough.cli run-company --web-port 0` emits the exact
        #    single-line JSON announcement with a strict loopback `web_url`, serves the
        #    Board Client, and releases the company writer lease cleanly on SIGTERM.
        root = Path(self.enterContext(TemporaryDirectory(prefix="dz-")))
        store = root / "c.sqlite"
        leases = root / "l"
        sock_dir = root / "s"
        static_dir = root / "d"
        static_dir.mkdir()
        (static_dir / "index.html").write_text(
            "<!doctype html><html><body>Sourdough Desktop Target</body></html>",
            encoding="utf-8",
        )

        receipt = found(
            store, FoundingTerms("flow-desktop-co", "charter-v1", "paper", "profile-v1")
        )
        company_id = receipt.company_id
        with hold_company_writer(store, company_id, lease_directory=leases) as writer:
            bind_board_principal(
                writer, principal_id="board-desktop", role_name="board_control"
            )

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "sourdough.cli",
                "run-company",
                str(store),
                "--company-id",
                company_id,
                "--socket-dir",
                str(sock_dir),
                "--lease-dir",
                str(leases),
                "--static-dir",
                str(static_dir),
                "--principal",
                "board-desktop",
                "--web-port",
                "0",
                "--tick-interval",
                "0.5",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            self.assertIsNotNone(proc.stdout)
            announcement_line = proc.stdout.readline()
            self.assertTrue(
                announcement_line.strip().startswith("{"),
                f"Expected JSON startup announcement, got: {announcement_line!r}",
            )
            announcement = json.loads(announcement_line)
            web_url = announcement.get("web_url")
            self.assertIsInstance(web_url, str)
            match = LOOPBACK_ORIGIN_RE.match(web_url)
            self.assertIsNotNone(match, f"Non-loopback web_url: {web_url!r}")

            parsed = urlparse(web_url)
            self.assertEqual(parsed.hostname, "127.0.0.1")
            self.assertIsNotNone(parsed.port)
            self.assertGreater(parsed.port, 0)

            conn = http.client.HTTPConnection("127.0.0.1", parsed.port, timeout=5)
            try:
                conn.request("GET", "/", headers={"Host": f"127.0.0.1:{parsed.port}"})
                resp = conn.getresponse()
                body = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertIn(b"Sourdough Desktop Target", body)
            finally:
                conn.close()

            # Graceful SIGTERM (same signal sent by apps/desktop/src/main.zig on exit).
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=10)
            self.assertEqual(rc, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        # Re-acquiring the company writer lease proves clean daemon shutdown.
        with hold_company_writer(store, company_id, lease_directory=leases) as writer:
            self.assertEqual(writer.company_id, company_id)
