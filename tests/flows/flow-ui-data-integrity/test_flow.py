"""Connected Flow E2E test for UI Data Integrity & Local Bridge Persistence."""

from __future__ import annotations

import http.client
import json
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns

from sourdough.company.founding import FoundingTerms, found
from sourdough.company.governance import (
    BOARD_CONTROL_ROLE,
    bind_board_principal,
    upsert_agent_profile,
)
from sourdough.finance.close import CloseRequest, ExpectedCost, close_period
from sourdough.finance.ledger import JournalEntry, JournalLine, post_journal
from sourdough.ipc import ClientWebBridge, CompanyDaemon
from sourdough.storage.lease import hold_company_writer
from sourdough.trading.accounts import open_company_paper_book
from sourdough.trading.ledger import (
    record_trading_book_valuation,
    submit_company_paper_book_order,
)


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        req_headers = {"Host": f"127.0.0.1:{port}"}
        if token is not None:
            req_headers["Authorization"] = f"Bearer {token}"
        if headers:
            req_headers.update(headers)
        conn.putrequest(method, path, skip_host=True)
        for key, value in req_headers.items():
            conn.putheader(key, value)
        if body or method in ("POST", "PUT"):
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        with TemporaryDirectory(prefix="sd-ui-") as tmp:
            root = Path(tmp)
            store = root / "c.sqlite"
            leases = root / "l"
            sock_dir = root / "s"
            sock_dir.mkdir(mode=0o700)
            sock_path = sock_dir / "d.sock"
            pending_dir = root / "p"
            prefs_dir = root / "pr"
            static_dir = root / "dist"
            static_dir.mkdir()
            (static_dir / "index.html").write_text(
                "<!doctype html><html><head></head><body>Board Client</body></html>",
                encoding="utf-8",
            )

            receipt = found(
                store,
                FoundingTerms(
                    "flow-ui-int",
                    "charter-v1",
                    "paper",
                    "profile-v1",
                    company_name="Sourdough Capital",
                ),
            )
            cid = receipt.company_id
            now = time_ns()
            day = 86_400 * 10**9

            with hold_company_writer(store, cid, lease_directory=leases) as writer:
                bind_board_principal(
                    writer, principal_id="owner-1", role_name=BOARD_CONTROL_ROLE
                )
                upsert_agent_profile(
                    writer,
                    agent_id=receipt.founder_id,
                    display_name="Aria Chen",
                    role_label="CEO",
                    avatar_variant="wide-oval-top",
                )
                book = open_company_paper_book(
                    writer,
                    account_id="paper-1",
                    book_name="Momentum Paper",
                    currency="USD",
                    starting_minor_units=10_000_000,
                    exposure_limit_minor_units=5_000_000,
                    now_ns=now - 4 * day,
                )
                submit_company_paper_book_order(
                    writer,
                    binding_id=book.binding_id,
                    actor_id=receipt.founder_id,
                    action_id="act.v1",
                    instrument_id="ETH-USD",
                    side="buy",
                    quantity=20,
                    limit_minor_units=20_000,
                    market_price_minor_units=20_000,
                    quote_observed_at_ns=now - 3 * day,
                    now_ns=now - 3 * day,
                )
                record_trading_book_valuation(
                    writer,
                    binding_id=book.binding_id,
                    label="Mark +5%",
                    mark_prices={"ETH-USD": 21_000},
                    now_ns=now - day,
                )
                post_journal(
                    writer,
                    JournalEntry(
                        company_id=cid,
                        source="bank",
                        source_event="capital-1",
                        evidence_revision="ev-1",
                        effective_date=date(2026, 11, 1),
                        currency="USD",
                        mapping_revision="map-v1",
                        lines=(
                            JournalLine("cash", 10_000_000),
                            JournalLine("equity:paid_in", -10_000_000),
                        ),
                    ),
                )
                post_journal(
                    writer,
                    JournalEntry(
                        company_id=cid,
                        source="vendor",
                        source_event="opex-1",
                        evidence_revision="ev-2",
                        effective_date=date(2026, 11, 2),
                        currency="USD",
                        mapping_revision="map-v1",
                        lines=(
                            JournalLine("expense:inference_compute", 8_000),
                            JournalLine("cash", -8_000),
                        ),
                    ),
                )
                close_period(
                    writer,
                    CloseRequest(
                        request_id="close-1",
                        company_id=cid,
                        from_date=date(2026, 11, 1),
                        through_date=date(2026, 11, 30),
                        cash_account="cash",
                        currency="USD",
                        mapping_revision="map-v1",
                        statement_revision="stmt-1",
                        opening_cash_minor=0,
                        statement_cash_minor=9_992_000,
                        expense_accounts=("expense:inference_compute",),
                        expected_costs=(
                            ExpectedCost(
                                source="vendor",
                                event_id="missing-invoice",
                                expense_account="expense:inference_compute",
                                owner=receipt.founder_id,
                            ),
                        ),
                        owner=receipt.founder_id,
                        recheck_at_ns=now + day,
                    ),
                )

            with (
                CompanyDaemon(
                    store, cid, socket_path=sock_path, lease_directory=leases
                ) as daemon,
                ClientWebBridge(
                    daemon.socket_path,
                    static_dir=static_dir,
                    pending_dir=pending_dir,
                    preferences_dir=prefs_dir,
                    principal="owner-1",
                ) as bridge,
            ):
                port = bridge.info.port
                tok = bridge.info.session_token

                # 1. Meta exposes human company_name.
                st, _, body = _http_request(port, "GET", "/api/v1/meta", token=tok)
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(body)["company_name"], "Sourdough Capital")

                # 2. Paper desk fails closed on company_net_pnl due to open close issue.
                st, _, body = _http_request(
                    port,
                    "GET",
                    "/api/v1/projections/trading-desk?environment=paper",
                    token=tok,
                )
                self.assertEqual(st, 200)
                desk = json.loads(body)
                self.assertIsNone(desk["kpis"]["company_net_pnl"]["value_minor"])
                self.assertEqual(
                    desk["kpis"]["company_net_pnl"]["status"], "unavailable"
                )
                self.assertEqual(desk["kpis"]["agent_llm_opex"]["value_minor"], -8_000)

                # 3. Agents graph returns stable ETag + 304 Not Modified.
                st, hdrs, _ = _http_request(
                    port, "GET", "/api/v1/projections/agents-graph", token=tok
                )
                self.assertEqual(st, 200)
                etag = hdrs["etag"]
                st2, _, _ = _http_request(
                    port,
                    "GET",
                    "/api/v1/projections/agents-graph",
                    token=tok,
                    headers={"If-None-Match": etag},
                )
                self.assertEqual(st2, 304)

                # 4. Dotted SPA route works and preferences persist across bridge restarts.
                st, _, html = _http_request(port, "GET", "/orders/ord.v1")
                self.assertEqual(st, 200)
                self.assertIn(b"Board Client", html)

                st, _, _ = _http_request(
                    port,
                    "PUT",
                    "/api/local/preferences",
                    token=tok,
                    headers={"Content-Type": "application/json"},
                    body=b'{"appearance":"dark","lastSeenSeq":9}',
                )
                self.assertEqual(st, 200)

                with ClientWebBridge(
                    daemon.socket_path,
                    static_dir=static_dir,
                    pending_dir=pending_dir,
                    preferences_dir=prefs_dir,
                    principal="owner-1",
                ) as bridge2:
                    st, _, body = _http_request(
                        bridge2.info.port,
                        "GET",
                        "/api/local/preferences",
                        token=bridge2.info.session_token,
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(
                        json.loads(body)["preferences"],
                        {"appearance": "dark", "lastSeenSeq": 9},
                    )


if __name__ == "__main__":
    unittest.main()
