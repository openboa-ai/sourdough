"""Unit tests for PR 1 backend data integrity, projections, and local bridge preferences."""

from __future__ import annotations

import http.client
import json
import os
import stat
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns

from sourdough.company.founding import (
    FoundingRefused,
    FoundingTerms,
    found,
    set_company_display_name,
)
from sourdough.company.governance import (
    BOARD_CONTROL_ROLE,
    bind_board_principal,
    upsert_agent_profile,
)
from sourdough.finance.close import CloseRequest, ExpectedCost, close_period
from sourdough.finance.ledger import JournalEntry, JournalLine, post_journal
from sourdough.ipc import ClientWebBridge, CompanyDaemon
from sourdough.ipc.projections import (
    projection_etag,
    read_agent_detail_projection,
    read_agents_graph_projection,
    read_finance_projection,
    read_messages_projection,
    read_system_safety_projection,
)
from sourdough.storage.checkpoint import checkpoint_store
from sourdough.storage.db import write_uow
from sourdough.storage.lease import hold_company_writer
from sourdough.trading.accounts import open_company_paper_book
from sourdough.trading.funding import (
    FUNDING_INTERVAL_NS,
    FundingChart,
    FundingRateEvidence,
    MarkPriceEvidence,
    book_funding_settlement,
)
from sourdough.trading.ledger import (
    record_trading_book_valuation,
    submit_company_paper_book_order,
)
from sourdough.trading.projections import (
    read_order_trace_projection,
    read_trading_desk_projection,
)


class UiDataIntegrityUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="sd-ui-")))
        self.store = self.root / "c.sqlite"
        self.leases = self.root / "l"
        self.sock_dir = self.root / "s"
        self.sock_dir.mkdir(mode=0o700)
        self.sock_path = self.sock_dir / "d.sock"
        self.pending_dir = self.root / "p"
        self.prefs_dir = self.root / "pr"
        self.static_dir = self.root / "dist"
        self.static_dir.mkdir()
        (self.static_dir / "index.html").write_text(
            "<!doctype html><html><head></head><body>Sourdough UI</body></html>",
            encoding="utf-8",
        )
        (self.static_dir / "assets").mkdir()
        (self.static_dir / "assets" / "app.js").write_text(
            "console.log('ok');", encoding="utf-8"
        )

    def _raw_http(
        self,
        port: int,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            req_headers = {"Host": f"127.0.0.1:{port}"}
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

    def test_company_display_name_founding_replay_rename_and_meta(self) -> None:
        terms = FoundingTerms(
            "setup-alpha",
            "charter-v1",
            "paper",
            "profile-v1",
            company_name="Sourdough Capital",
        )
        receipt = found(self.store, terms)
        # Idempotent replay with matching company_name succeeds.
        replay = found(self.store, terms)
        self.assertEqual(replay, receipt)
        # Conflicting company_name on replay fails closed.
        with self.assertRaises(FoundingRefused):
            found(
                self.store,
                FoundingTerms(
                    "setup-alpha",
                    "charter-v1",
                    "paper",
                    "profile-v1",
                    company_name="Other Fund",
                ),
            )

        with hold_company_writer(
            self.store, receipt.company_id, lease_directory=self.leases
        ) as writer:
            bind_board_principal(
                writer, principal_id="owner-1", role_name=BOARD_CONTROL_ROLE
            )
            renamed = set_company_display_name(
                writer, company_name="Sourdough Quant Partners"
            )
            self.assertEqual(renamed, "Sourdough Quant Partners")

        # After rename, replaying the ORIGINAL founding terms still succeeds (immutable founding receipt).
        self.assertEqual(found(self.store, terms), receipt)
        # Replaying with the mutated post-rename display name is refused.
        with self.assertRaises(FoundingRefused):
            found(
                self.store,
                FoundingTerms(
                    "setup-alpha",
                    "charter-v1",
                    "paper",
                    "profile-v1",
                    company_name="Sourdough Quant Partners",
                ),
            )

        with (
            CompanyDaemon(
                self.store,
                receipt.company_id,
                socket_path=self.sock_path,
                lease_directory=self.leases,
            ) as daemon,
            ClientWebBridge(
                daemon.socket_path,
                static_dir=self.static_dir,
                pending_dir=self.pending_dir,
                preferences_dir=self.prefs_dir,
                principal="owner-1",
            ) as bridge,
        ):
            st, _, body = self._raw_http(
                bridge.info.port,
                "GET",
                "/api/v1/meta",
                headers={"Authorization": f"Bearer {bridge.info.session_token}"},
            )
            self.assertEqual(st, 200)
            meta = json.loads(body.decode("utf-8"))
            self.assertEqual(meta["company_name"], "Sourdough Quant Partners")

    def test_fail_closed_two_layer_pnl_opex_sign_multicurrency_gl_and_funding_scale(
        self,
    ) -> None:
        receipt = found(
            self.store,
            FoundingTerms(
                "setup-pnl",
                "charter-v1",
                "paper",
                "profile-v1",
                company_name="Quant Desk",
            ),
        )
        cid = receipt.company_id
        now = time_ns()
        day = 86_400 * 10**9

        with hold_company_writer(
            self.store, cid, lease_directory=self.leases
        ) as writer:
            upsert_agent_profile(
                writer,
                agent_id=receipt.founder_id,
                display_name="Aria Chen",
                role_label="CEO",
                avatar_variant="wide-oval-top",
            )
            book = open_company_paper_book(
                writer,
                account_id="paper-usd-1",
                book_name="Core Momentum",
                currency="USD",
                starting_minor_units=10_000_000,
                exposure_limit_minor_units=5_000_000,
                fee_bps=5,
                slippage_bps=0,
                now_ns=now - 5 * day,
            )
            submit_company_paper_book_order(
                writer,
                binding_id=book.binding_id,
                actor_id=receipt.founder_id,
                action_id="ord-1",
                instrument_id="BTC-USD",
                side="buy",
                quantity=10,
                limit_minor_units=100_000,
                market_price_minor_units=100_000,
                quote_observed_at_ns=now - 4 * day,
                now_ns=now - 4 * day,
            )
            record_trading_book_valuation(
                writer,
                binding_id=book.binding_id,
                label="Mark +10%",
                mark_prices={"BTC-USD": 110_000},
                now_ns=now - 2 * day,
            )

            # 1. Before any opex posted, agent_llm_opex MUST be None (not 0), status unavailable.
            desk_no_opex, _ = read_trading_desk_projection(
                self.store, cid, environment="paper"
            )
            self.assertIsNone(desk_no_opex["kpis"]["agent_llm_opex"]["value_minor"])
            self.assertEqual(
                desk_no_opex["kpis"]["agent_llm_opex"]["status"], "unavailable"
            )
            self.assertEqual(desk_no_opex["kpis"]["company_net_pnl"]["status"], "ok")
            self.assertEqual(
                desk_no_opex["kpis"]["company_net_pnl"]["value_minor"],
                desk_no_opex["kpis"]["trading_pnl"]["value_minor"],
            )

            # 2. Post USD opex (+12,000), a USD opex credit reversal (-2,000), and a USDT funding settlement (1e8 scale).
            post_journal(
                writer,
                JournalEntry(
                    company_id=cid,
                    source="bank",
                    source_event="seed-cash",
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
                    source_event="llm-nov",
                    evidence_revision="ev-2",
                    effective_date=date(2026, 11, 5),
                    currency="USD",
                    mapping_revision="map-v1",
                    lines=(
                        JournalLine("expense:llm_compute", 12_000),
                        JournalLine("cash", -12_000),
                    ),
                ),
            )
            post_journal(
                writer,
                JournalEntry(
                    company_id=cid,
                    source="vendor",
                    source_event="llm-credit",
                    evidence_revision="ev-3",
                    effective_date=date(2026, 11, 6),
                    currency="USD",
                    mapping_revision="map-v1",
                    lines=(
                        JournalLine("expense:llm_compute", -2_000),
                        JournalLine("cash", 2_000),
                    ),
                ),
            )
            interval_end = ((now // FUNDING_INTERVAL_NS) - 1) * FUNDING_INTERVAL_NS
            book_funding_settlement(
                writer,
                destination_id="binance-paper",
                account_id="perp-usdt-1",
                instrument_id="BTCUSDT-PERP",
                interval_end_ns=interval_end,
                signed_position_lots=10,
                funding=FundingRateEvidence(
                    instrument_id="BTCUSDT-PERP",
                    interval_end_ns=interval_end,
                    funding_rate_e9=100_000,
                    available_at_ns=interval_end - 1_000,
                    source_revision="fr-1",
                ),
                mark=MarkPriceEvidence(
                    instrument_id="BTCUSDT-PERP",
                    observed_ns=interval_end - 1_000,
                    mark_price_atoms=50_000 * 10**8,
                    quote_units_per_whole=10**8,
                    source_revision="mp-1",
                ),
                chart=FundingChart(
                    revision="fund-v1",
                    currency="USDT",
                    units_per_whole=10**8,
                    funding_expense_account="expense:perpetual_funding",
                    funding_income_account="income:perpetual_funding",
                    paper_cash_account="cash",
                ),
            )

            # Verify signed USD opex == 10,000 (not 14,000, and not polluted by USDT funding atoms!).
            desk_with_opex, _ = read_trading_desk_projection(
                self.store, cid, environment="paper"
            )
            self.assertEqual(
                desk_with_opex["kpis"]["agent_llm_opex"]["value_minor"], -10_000
            )
            self.assertEqual(desk_with_opex["kpis"]["agent_llm_opex"]["status"], "ok")
            trading_pnl = desk_with_opex["kpis"]["trading_pnl"]["value_minor"]
            self.assertEqual(
                desk_with_opex["kpis"]["company_net_pnl"]["value_minor"],
                trading_pnl - 10_000,
            )

            # Verify bridge additive invariant (no double counting).
            bridge_map = {
                row["step"]: row for row in desk_with_opex["pnl_reconciliation_bridge"]
            }
            self.assertEqual(
                bridge_map["gross_trading_pnl"]["amount_minor"]
                + bridge_map["trading_fees"]["amount_minor"],
                bridge_map["trading_book_pnl"]["amount_minor"],
            )
            self.assertEqual(
                bridge_map["realized_pnl"]["amount_minor"]
                + bridge_map["unrealized_pnl"]["amount_minor"],
                bridge_map["trading_book_pnl"]["amount_minor"],
            )
            self.assertEqual(bridge_map["realized_pnl"]["kind"], "detail")
            self.assertEqual(bridge_map["unrealized_pnl"]["kind"], "detail")
            self.assertEqual(
                bridge_map["trading_book_pnl"]["amount_minor"]
                + bridge_map["agent_llm_opex"]["amount_minor"],
                bridge_map["company_net_pnl"]["amount_minor"],
            )

            # 3. Record an accounting close with a missing receipt issue -> strict fail-closed!
            close_period(
                writer,
                CloseRequest(
                    request_id="close-nov-1",
                    company_id=cid,
                    from_date=date(2026, 11, 1),
                    through_date=date(2026, 11, 30),
                    cash_account="cash",
                    currency="USD",
                    mapping_revision="map-v1",
                    statement_revision="stmt-nov-1",
                    opening_cash_minor=0,
                    statement_cash_minor=9_990_000,
                    expense_accounts=("expense:llm_compute",),
                    expected_costs=(
                        ExpectedCost(
                            source="vendor",
                            event_id="llm-missing",
                            expense_account="expense:llm_compute",
                            owner=receipt.founder_id,
                        ),
                    ),
                    owner=receipt.founder_id,
                    recheck_at_ns=now + day,
                ),
            )

            desk_blocked, _ = read_trading_desk_projection(
                self.store, cid, environment="paper"
            )
            self.assertEqual(
                desk_blocked["kpis"]["trading_pnl"]["value_minor"], trading_pnl
            )
            self.assertEqual(
                desk_blocked["kpis"]["agent_llm_opex"]["value_minor"], -10_000
            )
            self.assertIsNone(desk_blocked["kpis"]["company_net_pnl"]["value_minor"])
            self.assertEqual(
                desk_blocked["kpis"]["company_net_pnl"]["status"], "unavailable"
            )
            self.assertTrue(
                desk_blocked["kpis"]["company_net_pnl"]["blocked_by_close_issues"]
            )
            self.assertGreaterEqual(
                desk_blocked["kpis"]["company_net_pnl"]["open_close_issues_count"], 1
            )

            # 4. Verify Finance projection separates USD & USDT balances, formats closes, and scales funding!
            fin, _ = read_finance_projection(self.store, cid)
            cash_rows = [b for b in fin["account_balances"] if b["account"] == "cash"]
            self.assertEqual(len(cash_rows), 2)
            by_ccy = {r["currency"]: r for r in cash_rows}
            self.assertEqual(by_ccy["USD"]["units_per_whole"], 100)
            self.assertEqual(by_ccy["USD"]["balance_minor"], 9_990_000)
            self.assertEqual(by_ccy["USDT"]["units_per_whole"], 10**8)

            self.assertEqual(len(fin["accounting_closes"]), 1)
            c0 = fin["accounting_closes"][0]
            self.assertEqual(c0["status"], "open_issues")
            self.assertEqual(c0["period"], "2026-11-01 to 2026-11-30")
            self.assertEqual(c0["scope_label"], "cash · USD")
            self.assertTrue(len(fin["open_close_issues"]) >= 1)
            issue = fin["open_close_issues"][0]
            self.assertEqual(issue["owner_name"], "Aria Chen")
            self.assertTrue(issue["reference_label"])
            self.assertTrue(issue["reason_label"])

            self.assertEqual(len(fin["funding_settlements"]), 1)
            fs = fin["funding_settlements"][0]
            self.assertEqual(fs["currency"], "USDT")
            self.assertEqual(fs["units_per_whole"], 10**8)

            # 5. Order trace formats USD amounts & singular "1 fill".
            order_id = desk_blocked["execution_tape"][0]["order_id"]
            trace, _ = read_order_trace_projection(self.store, cid, order_id)
            assert trace is not None
            steps = {s["stage"]: s for s in trace["causal_steps"]}
            self.assertIn("$1,000.00", steps["Order"]["detail"])
            self.assertEqual(steps["Fills & Fees"]["id"], "1 fill")
            self.assertIn("$", steps["Fills & Fees"]["detail"])

    def test_portfolio_valuation_keeps_book_open_first_on_backdated_marks(self) -> None:
        receipt = found(
            self.store, FoundingTerms("setup-val", "charter-1", "paper", "profile-1")
        )
        cid = receipt.company_id
        now = time_ns()
        day = 86_400 * 10**9
        with hold_company_writer(
            self.store, cid, lease_directory=self.leases
        ) as writer:
            book = open_company_paper_book(
                writer,
                account_id="paper-val-1",
                book_name="Backfill Check",
                starting_minor_units=10_000_000,
                slippage_bps=0,
            )
            submit_company_paper_book_order(
                writer,
                binding_id=book.binding_id,
                actor_id=receipt.founder_id,
                action_id="ord-v1",
                instrument_id="BTC-USD",
                side="buy",
                quantity=5,
                limit_minor_units=100_000,
                market_price_minor_units=100_000,
                quote_observed_at_ns=now - 3 * day,
                now_ns=now - 3 * day,
            )
            record_trading_book_valuation(
                writer,
                binding_id=book.binding_id,
                label="Mark -1d",
                mark_prices={"BTC-USD": 115_000},
                now_ns=now - day,
            )
        desk, _ = read_trading_desk_projection(self.store, cid, environment="paper")
        series = desk["cumulative_return_series"]
        self.assertEqual(series[0]["source"], "book_open")
        self.assertEqual(series[-1]["label"], "Mark -1d")
        self.assertGreater(series[-1]["return_pct"], 0.0)

    def test_agents_graph_etag_stability_and_unified_live_status(self) -> None:
        receipt = found(
            self.store, FoundingTerms("setup-ag", "charter-1", "paper", "profile-1")
        )
        cid = receipt.company_id
        founder = receipt.founder_id
        now = time_ns()

        with hold_company_writer(
            self.store, cid, lease_directory=self.leases
        ) as writer:
            with write_uow(writer) as db:
                db.execute(
                    "INSERT INTO agent (id, company_id, execution_profile) VALUES (?, ?, ?)",
                    ("agent-quant", cid, "profile-1"),
                )
                db.execute(
                    "INSERT INTO standing_grant (id, agent_id, scope) VALUES (?, ?, ?)",
                    ("grant-quant", "agent-quant", "paper"),
                )
                db.execute(
                    """INSERT INTO work_items (
                           work_item_id, company_id, owner_agent_id, duty_kind,
                           source_kind, source_id, payload_json, state,
                           attempt_count, created_at_ns, updated_at_ns
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                    (
                        "wi-1",
                        cid,
                        founder,
                        "work.analysis",
                        "board",
                        "src-1",
                        '{"summary":"Review exposure"}',
                        "waiting",
                        now - 5000,
                        now - 5000,
                    ),
                )
                # Older waiting run + newer completed run -> waiting MUST win!
                db.execute(
                    """INSERT INTO work_runs (
                           run_id, company_id, work_item_id, agent_id, duty_kind,
                           status, fencing_token, wait_event_key, budget_ceiling_minor,
                           created_at_ns, updated_at_ns
                       ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, 1000, ?, ?)""",
                    (
                        "run-wait",
                        cid,
                        "wi-1",
                        founder,
                        "work.analysis",
                        "waiting",
                        "peer_response:pr-1",
                        now - 4000,
                        now - 4000,
                    ),
                )
                db.execute(
                    """INSERT INTO work_runs (
                           run_id, company_id, work_item_id, agent_id, duty_kind,
                           status, fencing_token, budget_ceiling_minor,
                           created_at_ns, updated_at_ns
                       ) VALUES (?, ?, ?, ?, ?, ?, 2, 1000, ?, ?)""",
                    (
                        "run-done",
                        cid,
                        "wi-1",
                        founder,
                        "work.analysis",
                        "completed",
                        now - 2000,
                        now - 1000,
                    ),
                )
                db.execute(
                    """INSERT INTO work_items (
                           work_item_id, company_id, owner_agent_id, duty_kind,
                           source_kind, source_id, payload_json, state,
                           attempt_count, created_at_ns, updated_at_ns
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                    (
                        "wi-resp-1",
                        cid,
                        "agent-quant",
                        "work.peer_request",
                        "peer_request",
                        "pr-1",
                        '{"summary":"Respond to CEO"}',
                        "due",
                        now - 3000,
                        now - 3000,
                    ),
                )
                db.execute(
                    """INSERT INTO work_peer_requests (
                           request_id, company_id, requester_work_item_id, requester_run_id,
                           requester_agent_id, recipient_agent_id, response_work_item_id,
                           project_id, question, expected_decision, evidence_refs_json,
                           deadline_ns, state, created_at_ns
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, 'open', ?)""",
                    (
                        "pr-1",
                        cid,
                        "wi-1",
                        "run-wait",
                        founder,
                        "agent-quant",
                        "wi-resp-1",
                        "desk-ops",
                        "Confirm max slippage?",
                        "Confirm bps",
                        now + 60_000_000_000,
                        now - 3000,
                    ),
                )
                db.execute(
                    """INSERT INTO shared_project (
                           project_id, company_id, revision, members, publishers
                       ) VALUES (?, ?, 'r1', ?, ?)""",
                    (
                        "desk-ops",
                        cid,
                        json.dumps([founder, "agent-quant"]),
                        json.dumps([founder, "agent-quant"]),
                    ),
                )
                db.execute(
                    """INSERT INTO project_message (
                           message_id, company_id, project_id, sender_id, run_id,
                           body, asset_id, audience, membership_revision, request_id
                       ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, 'r1', 'req-msg-1')""",
                    (
                        "pm-1",
                        cid,
                        "desk-ops",
                        founder,
                        "run-done",
                        "Desk status check",
                        json.dumps([founder, "agent-quant"]),
                    ),
                )

            upsert_agent_profile(
                writer,
                agent_id="agent-quant",
                display_name="Atlas Quant",
                role_label="Quant Researcher",
                avatar_variant="tall-capsule-right",
            )

        g1, seq1 = read_agents_graph_projection(self.store, cid)
        g2, seq2 = read_agents_graph_projection(self.store, cid)
        self.assertEqual(projection_etag(g1, seq1), projection_etag(g2, seq2))
        channel_edge = next(e for e in g1["edges"] if e["kind"] == "channel")
        self.assertEqual(channel_edge["updated_at_ns"], now - 1000)
        self.assertNotEqual(channel_edge["updated_at_ns"], g1["as_of_ns"])

        ceo_node = next(n for n in g1["nodes"] if n["agent_id"] == founder)
        self.assertEqual(ceo_node["live_status"], "waiting")
        self.assertEqual(ceo_node["waiting_on"]["kind"], "peer")
        self.assertEqual(ceo_node["waiting_on"]["agent_name"], "Atlas Quant")

        detail, _ = read_agent_detail_projection(self.store, cid, founder)
        assert detail is not None
        self.assertEqual(detail["profile"]["live_status"], "waiting")
        self.assertEqual(detail["profile"]["waiting_on"]["agent_id"], "agent-quant")

        msgs, _ = read_messages_projection(self.store, cid)
        self.assertEqual(msgs["ceo_thread"]["ceo_live_status"], "waiting")
        self.assertEqual(msgs["ceo_thread"]["ceo_avatar_state"], "waiting")

        # Timer-only waiting run must NOT falsely attribute an unrelated open Board question or peer request.
        with hold_company_writer(
            self.store, cid, lease_directory=self.leases
        ) as writer:
            with write_uow(writer) as db:
                db.execute(
                    """UPDATE work_runs
                       SET wait_event_key = NULL, wait_until_ns = ?
                       WHERE run_id = 'run-wait'""",
                    (now + 120_000_000_000,),
                )
                db.execute(
                    """INSERT INTO decision_question (
                           question_id, company_id, kind, title, summary,
                           impact_json, options_json, revision, payload_hash, state,
                           created_by_agent_id, created_at_ns, application_status, delivery_status
                       ) VALUES (?, ?, 'budget', 'Unrelated proposal', 'Summary',
                                 '{}', '["approve","decline"]', 1, 'hash-u', 'open',
                                 ?, ?, 'pending', 'pending')""",
                    ("dq-unrelated", cid, founder, now - 500),
                )
        g_timer, _ = read_agents_graph_projection(self.store, cid)
        ceo_timer = next(n for n in g_timer["nodes"] if n["agent_id"] == founder)
        self.assertEqual(ceo_timer["live_status"], "waiting")
        self.assertIsNone(ceo_timer["waiting_on"])

    def test_system_safety_honest_zero_checkpoint_custody(self) -> None:
        receipt = found(
            self.store, FoundingTerms("setup-safe", "charter-1", "paper", "profile-1")
        )
        cid = receipt.company_id
        safety_before, _ = read_system_safety_projection(self.store, cid)
        self.assertEqual(safety_before["checkpoint_count"], 0)
        self.assertIsNone(safety_before["latest_checkpoint_ns"])
        data_cut_before = next(
            s for s in safety_before["safe_custody_hold"] if s["id"] == "data_cut"
        )
        self.assertEqual(data_cut_before["status"], "pending")

        ckpt_dir = self.store.parent / "checkpoints"
        ckpt_dir.mkdir(mode=0o700)
        old_zip = ckpt_dir / "z-old.zip"
        new_zip = ckpt_dir / "a-new.zip"
        checkpoint_store(
            self.store,
            cid,
            old_zip,
            lease_directory=self.leases,
        )
        checkpoint_store(
            self.store,
            cid,
            new_zip,
            lease_directory=self.leases,
        )
        old_ns = 1_700_000_000_000_000_000
        new_ns = 1_750_000_000_000_000_000
        os.utime(old_zip, ns=(old_ns, old_ns))
        os.utime(new_zip, ns=(new_ns, new_ns))

        safety_after, _ = read_system_safety_projection(self.store, cid)
        self.assertEqual(safety_after["checkpoint_count"], 2)
        self.assertEqual(safety_after["latest_checkpoint_ns"], new_ns)
        self.assertEqual(safety_after["checkpoints"][0]["archive_name"], "a-new.zip")
        data_cut_after = next(
            s for s in safety_after["safe_custody_hold"] if s["id"] == "data_cut"
        )
        self.assertEqual(data_cut_after["status"], "done")

    def test_web_bridge_dotted_spa_routes_and_local_preferences_persistence(
        self,
    ) -> None:
        receipt = found(
            self.store, FoundingTerms("setup-wb", "charter-1", "paper", "profile-1")
        )
        cid = receipt.company_id
        with hold_company_writer(
            self.store, cid, lease_directory=self.leases
        ) as writer:
            bind_board_principal(
                writer, principal_id="owner-1", role_name=BOARD_CONTROL_ROLE
            )

        with CompanyDaemon(
            self.store,
            cid,
            socket_dir=self.sock_dir,
            lease_directory=self.leases,
        ) as daemon:
            with ClientWebBridge(
                daemon.socket_path,
                static_dir=self.static_dir,
                pending_dir=self.pending_dir,
                preferences_dir=self.prefs_dir,
                principal="owner-1",
            ) as bridge1:
                port1 = bridge1.info.port
                # Dotted SPA entity routes fall back to index.html.
                for route in (
                    "/orders/ord.v1",
                    "/agents/agent.quant",
                    "/approvals/dq.2026.01",
                ):
                    st, _, body = self._raw_http(port1, "GET", route)
                    self.assertEqual(st, 200, route)
                    self.assertIn(b"Sourdough UI", body)

                # Missing real static assets still return 404.
                for asset_path in (
                    "/assets/missing.js",
                    "/missing.css",
                    "/favicon.ico",
                ):
                    st, _, _ = self._raw_http(port1, "GET", asset_path)
                    self.assertEqual(st, 404, asset_path)

                # Existing asset serves 200.
                st, _, js = self._raw_http(port1, "GET", "/assets/app.js")
                self.assertEqual(st, 200)
                self.assertIn(b"console.log", js)

                # Auth & CSRF guards on /api/local/preferences.
                st, _, _ = self._raw_http(port1, "GET", "/api/local/preferences")
                self.assertEqual(st, 401)

                st, hdrs, _ = self._raw_http(port1, "GET", "/")
                cookie_pair = hdrs["set-cookie"].split(";", 1)[0]
                st, _, _ = self._raw_http(
                    port1,
                    "PUT",
                    "/api/local/preferences",
                    headers={
                        "Cookie": cookie_pair,
                        "Content-Type": "application/json",
                    },
                    body=b'{"appearance":"dark"}',
                )
                self.assertEqual(st, 403)

                same_origin = {"Origin": f"http://127.0.0.1:{port1}"}
                # Reject unknown preference key.
                st, _, _ = self._raw_http(
                    port1,
                    "PUT",
                    "/api/local/preferences",
                    headers={
                        "Cookie": cookie_pair,
                        "Content-Type": "application/json",
                    }
                    | same_origin,
                    body=b'{"evilKey":"x"}',
                )
                self.assertEqual(st, 400)

                # Save preferences and verify partial merge + 0o600 permissions.
                st, _, body = self._raw_http(
                    port1,
                    "PUT",
                    "/api/local/preferences",
                    headers={
                        "Cookie": cookie_pair,
                        "Content-Type": "application/json",
                    }
                    | same_origin,
                    body=json.dumps(
                        {
                            "appearance": "dark",
                            "material": "paper",
                            "lastSeenSeq": 42,
                        }
                    ).encode("utf-8"),
                )
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(body)["preferences"]["appearance"], "dark")
                st, _, body = self._raw_http(
                    port1,
                    "PUT",
                    "/api/local/preferences",
                    headers={
                        "Cookie": cookie_pair,
                        "Content-Type": "application/json",
                    }
                    | same_origin,
                    body=json.dumps({"notificationsEnabled": True}).encode("utf-8"),
                )
                self.assertEqual(st, 200)
                merged = json.loads(body)["preferences"]
                self.assertEqual(merged["appearance"], "dark")
                self.assertEqual(merged["lastSeenSeq"], 42)
                self.assertTrue(merged["notificationsEnabled"])

                # Concurrent PUT patches to distinct keys must NOT drop either update.
                from concurrent.futures import ThreadPoolExecutor

                def _patch(payload: dict[str, object]) -> int:
                    status_code, _, _ = self._raw_http(
                        port1,
                        "PUT",
                        "/api/local/preferences",
                        headers={
                            "Cookie": cookie_pair,
                            "Content-Type": "application/json",
                        }
                        | same_origin,
                        body=json.dumps(payload).encode("utf-8"),
                    )
                    return status_code

                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures = [
                        pool.submit(_patch, {"material": "mist"}),
                        pool.submit(_patch, {"lastMessagesSeq": 99}),
                        pool.submit(_patch, {"sinceLastVisitDismissedSeq": 37}),
                        pool.submit(_patch, {"notificationsEnabled": False}),
                    ]
                    self.assertEqual(
                        [f.result() for f in futures], [200, 200, 200, 200]
                    )

                st, _, body = self._raw_http(
                    port1,
                    "GET",
                    "/api/local/preferences",
                    headers={"Cookie": cookie_pair},
                )
                self.assertEqual(st, 200)
                concurrent_merged = json.loads(body)["preferences"]
                self.assertEqual(concurrent_merged["material"], "mist")
                self.assertEqual(concurrent_merged["lastMessagesSeq"], 99)
                self.assertEqual(concurrent_merged["sinceLastVisitDismissedSeq"], 37)
                self.assertFalse(concurrent_merged["notificationsEnabled"])

                stored_files = list(self.prefs_dir.rglob("*.json"))
                self.assertEqual(len(stored_files), 1)
                self.assertEqual(stat.S_IMODE(os.lstat(stored_files[0]).st_mode), 0o600)

            # Restart ClientWebBridge on a brand-new ephemeral port -> preferences MUST persist!
            with ClientWebBridge(
                daemon.socket_path,
                static_dir=self.static_dir,
                pending_dir=self.pending_dir,
                preferences_dir=self.prefs_dir,
                principal="owner-1",
            ) as bridge2:
                st, _, body = self._raw_http(
                    bridge2.info.port,
                    "GET",
                    "/api/local/preferences",
                    headers={"Authorization": f"Bearer {bridge2.info.session_token}"},
                )
                self.assertEqual(st, 200)
                persisted = json.loads(body)["preferences"]
                self.assertEqual(persisted["appearance"], "dark")
                self.assertEqual(persisted["material"], "mist")
                self.assertEqual(persisted["lastSeenSeq"], 42)
                self.assertEqual(persisted["lastMessagesSeq"], 99)
                self.assertEqual(persisted["sinceLastVisitDismissedSeq"], 37)
                self.assertFalse(persisted["notificationsEnabled"])


if __name__ == "__main__":
    unittest.main()
