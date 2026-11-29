import http.client
import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns

from sourdough.company.founding import (
    FoundingTerms,
    found,
    set_company_display_name,
)
from sourdough.company.governance import (
    bind_board_principal,
    upsert_agent_profile,
)
from sourdough.ipc import ClientWebBridge, CompanyDaemon
from sourdough.storage.db import open_writer, write_tx
from sourdough.storage.lease import hold_company_writer
from sourdough.storage.schema import enable_domain_v1


class ConnectedFlow(unittest.TestCase):
    """End-to-end verification of Board Client UX/UI overhaul routes, meta, and host preferences."""

    def test_end_to_end(self):
        root = Path(self.enterContext(TemporaryDirectory(prefix="ux-")))
        store = root / "c.sqlite"
        leases = root / "l"
        sock_dir = root / "s"
        pending_dir = root / "p"

        static_dir = root / "d"
        assets_dir = static_dir / "assets"
        assets_dir.mkdir(parents=True)
        (static_dir / "index.html").write_text(
            (
                "<!doctype html><html><head>"
                '<link rel="stylesheet" href="/assets/index-test.css" />'
                '<script type="module" src="/assets/index-test.js"></script>'
                "</head><body>Sourdough Board Client</body></html>"
            ),
            encoding="utf-8",
        )
        (assets_dir / "index-test.js").write_text(
            "export const SOURDOUGH_CHUNK = true;\n",
            encoding="utf-8",
        )
        (assets_dir / "index-test.css").write_text(
            "body { margin: 0; }\n",
            encoding="utf-8",
        )

        receipt = found(
            store, FoundingTerms("flow-ux-co", "charter-v1", "paper", "profile-v1")
        )
        company_id = receipt.company_id
        founder_id = receipt.founder_id
        now = time_ns()

        with hold_company_writer(store, company_id, lease_directory=leases) as writer:
            bind_board_principal(
                writer, principal_id="board-lead", role_name="board_control"
            )
            set_company_display_name(writer, company_name="Sourdough Capital")
            upsert_agent_profile(
                writer,
                agent_id=founder_id,
                display_name="Aria Chen",
                role_label="CEO",
                avatar_variant="wide-oval-top",
                monthly_budget_minor=120000,
            )

            with closing(open_writer(store)) as db, write_tx(db):
                enable_domain_v1(db, "trading", company_id=company_id, actor_id="setup")
                db.execute(
                    """INSERT INTO execution_environment_binding (
                           binding_id, company_id, tier, environment, owner_agent_id,
                           account_id, destination_id, connector_revision, instrument_rules_digest,
                           currency, starting_minor_units, exposure_limit_minor_units,
                           fee_bps, slippage_bps, quote_source, binding_revision, book_name,
                           book_role, status, created_at_ns, updated_at_ns
                       ) VALUES ('book-1', ?, 'company_paper', 'paper', NULL,
                                 'acct-paper-1', 'dest-1', 'paper-v1', 'BTC-USD',
                                 'USD', 10000000, 2500000, 5, 3, 'live_read_only', 'rev-1',
                                 'Paper Desk', 'active', 'active', ?, ?)""",
                    (company_id, now, now),
                )
                db.execute(
                    """INSERT INTO accounting_close (request_id, scope, supersedes, request, receipt, assessed_ns)
                       VALUES ('close-ux-1', 'monthly', NULL, '{"period":"2026-11"}',
                               '{"status":"incomplete","issues":[{"code":"missing_invoice"}]}', ?)""",
                    (now,),
                )

        with (
            CompanyDaemon(
                store,
                company_id,
                socket_dir=sock_dir,
                lease_directory=leases,
            ) as daemon,
            ClientWebBridge(
                daemon.socket_path,
                static_dir=static_dir,
                pending_dir=pending_dir,
                principal="board-lead",
            ) as bridge,
        ):
            port = bridge.info.port

            def req(method: str, path: str, *, headers=None, body=b""):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    h = {"Host": f"127.0.0.1:{port}"}
                    if headers:
                        h.update(headers)
                    conn.putrequest(method, path, skip_host=True)
                    for k, v in h.items():
                        conn.putheader(k, v)
                    if body or method in ("POST", "PUT"):
                        conn.putheader("Content-Length", str(len(body)))
                    conn.endheaders(body)
                    r = conn.getresponse()
                    return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
                finally:
                    conn.close()

            # 1. Verify SPA shell + dotted routes & top-level /evals, /daemon routes resolve to index.html.
            st, hdrs, html = req("GET", "/")
            self.assertEqual(st, 200)
            cookie = hdrs["set-cookie"].split(";", 1)[0]
            auth = {"Cookie": cookie, "Origin": f"http://127.0.0.1:{port}"}

            for spa_path in (
                "/trading/paper",
                "/evals",
                "/daemon",
                "/orders/ord.v1.2026?env=paper",
            ):
                st_spa, hdrs_spa, body_spa = req("GET", spa_path, headers=auth)
                self.assertEqual(st_spa, 200, spa_path)
                self.assertIn("text/html", hdrs_spa.get("content-type", ""), spa_path)
                self.assertIn(b"<!doctype html>", body_spa.lower(), spa_path)

            # 2. Verify chunked static JS/CSS assets serve cleanly with exact content types and missing asset paths return 404.
            st_js, hdrs_js, body_js = req("GET", "/assets/index-test.js", headers=auth)
            self.assertEqual(st_js, 200)
            self.assertIn("javascript", hdrs_js.get("content-type", ""))
            self.assertIn(b"SOURDOUGH_CHUNK", body_js)

            st_css, hdrs_css, body_css = req(
                "GET", "/assets/index-test.css", headers=auth
            )
            self.assertEqual(st_css, 200)
            self.assertIn("text/css", hdrs_css.get("content-type", ""))
            self.assertIn(b"margin: 0", body_css)

            st_missing_js, _, _ = req("GET", "/assets/does-not-exist.js", headers=auth)
            self.assertEqual(st_missing_js, 404)

            # 3. Verify /api/v1/meta surfaces renamed company_name and supported_commands.
            st_meta, _, meta_raw = req("GET", "/api/v1/meta", headers=auth)
            self.assertEqual(st_meta, 200)
            meta = json.loads(meta_raw)
            self.assertEqual(meta["company_name"], "Sourdough Capital")
            self.assertIsInstance(meta.get("supported_commands"), dict)
            self.assertIn("pause_company", meta["supported_commands"])
            self.assertIn("cut_checkpoint", meta["supported_commands"])

            # 4. Verify host-persisted /api/local/preferences round-trips cleanly.
            st_put, _, put_raw = req(
                "PUT",
                "/api/local/preferences",
                headers=auth | {"Content-Type": "application/json"},
                body=json.dumps(
                    {
                        "appearance": "dark",
                        "notificationsEnabled": True,
                        "sinceLastVisitDismissedSeq": 7,
                    }
                ).encode("utf-8"),
            )
            self.assertEqual(st_put, 200)
            self.assertEqual(json.loads(put_raw)["preferences"]["appearance"], "dark")

            st_get, _, get_raw = req("GET", "/api/local/preferences", headers=auth)
            self.assertEqual(st_get, 200)
            prefs = json.loads(get_raw)["preferences"]
            self.assertEqual(prefs["appearance"], "dark")
            self.assertTrue(prefs["notificationsEnabled"])
            self.assertEqual(prefs["sinceLastVisitDismissedSeq"], 7)

            # 5. Verify fail-closed company_net_pnl & unavailable opex when close issue is open.
            st_td, _, td_raw = req(
                "GET",
                "/api/v1/projections/trading-desk?environment=paper",
                headers=auth,
            )
            self.assertEqual(st_td, 200)
            td = json.loads(td_raw)
            net_pnl = td["kpis"]["company_net_pnl"]
            self.assertIsNone(net_pnl["value_minor"])
            self.assertEqual(net_pnl["status"], "unavailable")
            self.assertTrue(net_pnl["blocked_by_close_issues"])
            self.assertEqual(net_pnl["open_close_issues_count"], 1)
            self.assertIsNone(td["kpis"]["agent_llm_opex"]["value_minor"])
            self.assertEqual(td["kpis"]["agent_llm_opex"]["status"], "unavailable")
