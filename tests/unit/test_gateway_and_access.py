"""Tests for Gateway 5-stage pipeline, single-Grant RBAC, taint guard, Vault, and LLM Proxy."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from time import time_ns

from sourdough.agent import (
    CompanyProxyAdapter,
    DirectGatewayClient,
    LocalDeskHandle,
    project_desk_files,
)
from sourdough.company import (
    CompanyGateway,
    CompanyLLMProxy,
    InMemoryCompanyVault,
    access,
    events,
    inbox,
    routines,
    workplace,
)
from sourdough.errors import AuthorizationRefused, DomainRefused
from sourdough.external import SandboxVenueConnector, TradingDomain
from sourdough.foundation.contracts import (
    CallerPrincipal,
    InboxItem,
    MaskedSecret,
    RuntimeBinding,
)
from sourdough.foundation.storage import (
    configure_writer_connection,
    connect_sqlite,
    initialize_core_schema,
    write_tx,
)


class TestGatewayAndAccess(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = self.root / "company.sqlite"
        self.conn = connect_sqlite(self.store)
        configure_writer_connection(self.conn)
        initialize_core_schema(self.conn)
        self.vault = InMemoryCompanyVault(
            {
                "keychain:venue_secret": "super-secret-venue-token-999",
                "keychain:openai_api_key": "test-proxy-key-abc123456",
            }
        )
        self.gw = CompanyGateway(conn=self.conn, store_dir=self.root, vault=self.vault)
        self.t0 = time_ns()
        with write_tx(self.conn):
            founded = workplace.found_company(
                self.conn,
                company_name="Acme Co",
                store_dir=self.root,
                founder_runtime_binding={
                    "provider": "openai",
                    "model": "gpt-6-luna",
                    "adapter": "company_proxy",
                    "profile_id": "default",
                },
                initial_capital_minor=50_000_000,
                now_ns=self.t0,
            )
        self.company_id = founded["company"]["principal_id"]
        self.board_id = founded["board"]["principal_id"]
        self.founder_id = founded["founder"]["principal_id"]
        self.board = CallerPrincipal(self.company_id, self.board_id, "board")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _claim_founder_actor(self) -> tuple[InboxItem, CallerPrincipal]:
        ts = time_ns()
        with write_tx(self.conn):
            routines.RoutineScheduler().tick(self.conn, self.company_id, now_ns=ts)
            events.EventBus().route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=ts,
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=self.founder_id, now_ns=ts
            )
        assert claimed is not None
        item, _ = claimed
        actor = CallerPrincipal(
            company_id=self.company_id,
            principal_id=self.founder_id,
            kind="agent",
            run_id=item.run_id,
            fencing_token=item.fencing_token,
        )
        return item, actor

    def test_zero_cross_grant_splicing_and_role_resource_intersection(self) -> None:
        with write_tx(self.conn):
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                action_pattern="trading.order.submit",
                resource_pattern="trading:book:b1",
                enforce_attenuation=False,
            )
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                action_pattern="trading.book.read",
                resource_pattern="trading:book:b2",
                enforce_attenuation=False,
            )
            role = access.create_role(
                self.conn,
                self.company_id,
                name="scoped_trader",
                action_patterns=[
                    {
                        "action_pattern": "trading.order.cancel",
                        "resource_pattern": "trading:book:*",
                    }
                ],
                created_by=self.board_id,
            )
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                role_id=role["role_id"],
                resource_pattern="trading:book:b1",
                enforce_attenuation=False,
            )

        # Direct grants must never splice action from grant 1 with resource from grant 2.
        self.assertTrue(
            access.evaluate_grant(
                self.conn,
                self.company_id,
                self.founder_id,
                "trading.order.submit",
                "trading:book:b1",
            )
        )
        self.assertFalse(
            access.evaluate_grant(
                self.conn,
                self.company_id,
                self.founder_id,
                "trading.order.submit",
                "trading:book:b2",
            )
        )
        # Role grant resource intersection restricts b1 only.
        self.assertTrue(
            access.evaluate_grant(
                self.conn,
                self.company_id,
                self.founder_id,
                "trading.order.cancel",
                "trading:book:b1",
            )
        )
        self.assertFalse(
            access.evaluate_grant(
                self.conn,
                self.company_id,
                self.founder_id,
                "trading.order.cancel",
                "trading:book:b2",
            )
        )

    def test_delegation_attenuation_and_live_jit_expiry_revocation(self) -> None:
        now = time_ns()
        with write_tx(self.conn):
            hired = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.founder_id,
                display_name="Analyst",
                title="Analyst",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
                role_names=("employee",),
            )
            analyst_id = hired["principal"]["principal_id"]

            # Founder lacks trading.order.submit -> cannot delegate it.
            with self.assertRaises(AuthorizationRefused):
                access.issue_grant(
                    self.conn,
                    self.company_id,
                    principal_id=analyst_id,
                    granted_by=self.founder_id,
                    action_pattern="trading.order.submit",
                    resource_pattern="*",
                    enforce_attenuation=True,
                )

            # Board issues a JIT grant valid for 60s.
            jit = access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=analyst_id,
                granted_by=self.board_id,
                action_pattern="trading.order.submit",
                resource_pattern="trading:book:*",
                expires_at_ns=now + 60 * 10**9,
                enforce_attenuation=False,
                now_ns=now,
            )

        self.assertTrue(
            access.evaluate_grant(
                self.conn,
                self.company_id,
                analyst_id,
                "trading.order.submit",
                "trading:book:b1",
                now_ns=now + 10 * 10**9,
            )
        )
        # Automatically expires at expires_at_ns without background sweep.
        self.assertFalse(
            access.evaluate_grant(
                self.conn,
                self.company_id,
                analyst_id,
                "trading.order.submit",
                "trading:book:b1",
                now_ns=now + 61 * 10**9,
            )
        )
        # Immediate revocation.
        with write_tx(self.conn):
            self.assertTrue(
                access.revoke_grant(
                    self.conn, self.company_id, jit["grant_id"], now_ns=now
                )
            )
        self.assertFalse(
            access.evaluate_grant(
                self.conn,
                self.company_id,
                analyst_id,
                "trading.order.submit",
                "trading:book:b1",
                now_ns=now + 5 * 10**9,
            )
        )

    def test_subscription_grant_scope_and_wildcard_prohibition(self) -> None:
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        with write_tx(self.conn):
            restricted_role = access.create_role(
                self.conn,
                self.company_id,
                name="minimal_clerk",
                action_patterns=("subscription.manage.self", "subscription.list"),
                created_by=self.board_id,
            )
            hired = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.board_id,
                display_name="Clerk",
                title="Clerk",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
                role_names=(restricted_role["name"],),
                principal_id="agent-clerk",
                routine_interval_seconds=60,
                now_ns=self.t0,
            )
            clerk_id = hired["principal"]["principal_id"]
            routines.RoutineScheduler().tick(
                self.conn, self.company_id, now_ns=self.t0 + 1
            )
            events.EventBus().route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0 + 1,
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=clerk_id, now_ns=self.t0 + 1
            )
        assert claimed is not None
        item, _ = claimed
        clerk = CallerPrincipal(
            self.company_id,
            clerk_id,
            "agent",
            run_id=item.run_id,
            fencing_token=item.fencing_token,
        )

        # Subscribing to domain topic without domain.projection.read grant -> policy_denied!
        denied_dom = self.gw.call(
            clerk,
            "subscription.upsert",
            {"label": "watch", "topic_pattern": "trading:order_filled"},
            call_id="c-sub-deny-dom",
        )
        self.assertFalse(denied_dom.ok)
        self.assertEqual(denied_dom.code, "policy_denied")

        # Subscribing to channel without channel.read grant -> policy_denied!
        denied_ch = self.gw.call(
            clerk,
            "subscription.upsert",
            {
                "label": "board_snoop",
                "topic_pattern": "message:posted",
                "resource_filter": "channel:board",
            },
            call_id="c-sub-deny-ch",
        )
        self.assertFalse(denied_ch.ok)
        self.assertEqual(denied_ch.code, "policy_denied")

        # Wildcard '*' broadcast subscription is strictly forbidden even for Founder/Board!
        bad_wild = self.gw.call(
            self.board,
            "subscription.upsert",
            {"agent_id": clerk_id, "label": "all", "topic_pattern": "*"},
            call_id="c-sub-wild",
        )
        self.assertFalse(bad_wild.ok)

    def test_private_desk_taint_blocks_external_write_sink_but_skill_read_does_not(
        self,
    ) -> None:
        venue = SandboxVenueConnector()
        self.gw.register_connector(
            venue,
            company_id=self.company_id,
            environment="sandbox",
            vault_key_ref="keychain:venue_secret",
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        with write_tx(self.conn):
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                action_pattern="trading.*",
                resource_pattern="*",
                enforce_attenuation=False,
            )
        founder_info = access.get_principal(self.conn, self.company_id, self.founder_id)
        project_desk_files(
            Path(founder_info["desk_path"]),
            company_name="Acme Co",
            agent_id=self.founder_id,
            display_name="Founder",
            title="CEO",
            role_names=("founder",),
            installed_domains=("trading",),
            domain_skills=self.gw.collect_domain_skills(),
        )

        item, actor = self._claim_founder_actor()
        desk = LocalDeskHandle.open_for_run(
            Path(founder_info["desk_path"]), item.run_id
        )
        # Reading company-scope skill via DeskHandle MUST NOT taint the run.
        skill_text = desk.read_skill("trading-desk")
        self.assertIn("Trading Desk Operating Procedure", skill_text)

        open_resp = self.gw.call(
            actor,
            "trading.book.open",
            {"book_id": "b-main", "name": "Main", "initial_cash_minor": 10_000_000},
            call_id="c-open",
        )
        self.assertTrue(open_resp.ok)

        # Clean run can execute external write sink.
        ok_order = self.gw.call(
            actor,
            "trading.order.submit",
            {
                "book_id": "b-main",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100_000,
            },
            call_id="c-ord-1",
            idempotency_key="ord-clean-1",
        )
        self.assertTrue(ok_order.ok, ok_order)
        self.assertTrue(venue.last_revealed_secret_seen)

        # Accessing private .desk/drafts/ via Gateway taints active run.
        draft_resp = self.gw.call(
            actor,
            "desk.draft.write",
            {"draft_name": "notes.md", "content": "private memo"},
            call_id="c-draft-w",
        )
        self.assertTrue(draft_resp.ok)

        blocked = self.gw.call(
            actor,
            "trading.order.submit",
            {
                "book_id": "b-main",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100_000,
            },
            call_id="c-ord-tainted",
            idempotency_key="ord-tainted-2",
        )
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.code, "write_sink_blocked")

        # Stale fencing token is rejected with run_fenced.
        stale = CallerPrincipal(
            self.company_id,
            self.founder_id,
            "agent",
            run_id=item.run_id,
            fencing_token=item.fencing_token + 99,
        )
        fenced = self.gw.call(stale, "company.status", {}, call_id="c-fenced")
        self.assertFalse(fenced.ok)
        self.assertEqual(fenced.code, "run_fenced")

        # Verify zero vault secret leakage in gateway_call audit rows.
        rows = self.conn.execute(
            "SELECT request_redacted_json, response_redacted_json FROM gateway_call"
        ).fetchall()
        for row in rows:
            joined = f"{row[0] or ''}{row[1] or ''}"
            self.assertNotIn("super-secret-venue-token-999", joined)

    def test_masked_secret_single_use_and_outbox_reconcile(self) -> None:
        secret = MaskedSecret("my-one-shot-secret")
        self.assertNotIn("my-one-shot-secret", repr(secret))
        self.assertNotIn("my-one-shot-secret", str(secret))
        self.assertEqual(secret.reveal_once(), "my-one-shot-secret")
        with self.assertRaises(DomainRefused):
            secret.reveal_once()

        venue = SandboxVenueConnector(simulate_unknown_keys={"idemp-ambig-1"})
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-rec", "name": "Rec", "initial_cash_minor": 5_000_000},
            call_id="c-rec-open",
        )
        unknown = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-rec",
                "instrument_id": "ETH-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 200_000,
                "idempotency_key": "idemp-ambig-1",
            },
            call_id="c-rec-sub",
            idempotency_key="idemp-ambig-1",
        )
        self.assertFalse(unknown.ok)
        self.assertEqual(unknown.data["effect_state"], "outcome_unknown")  # type: ignore[index]

        # Reconcile resolves outcome_unknown -> settled atomically across Boundary C.
        reconciled = self.gw.reconcile_outbox(self.company_id)
        self.assertEqual(len(reconciled), 1)
        self.assertEqual(reconciled[0]["status"], "settled")

        fills = self.conn.execute(
            "SELECT * FROM trading_fill WHERE company_id = ?", (self.company_id,)
        ).fetchall()
        self.assertEqual(len(fills), 1)

    def test_company_llm_proxy_injects_vault_key_and_enforces_pause(self) -> None:
        seen_keys: list[str] = []

        def fake_openai(payload: dict, api_key: str) -> dict:
            _ = payload
            seen_keys.append(api_key)
            return {
                "content": "Shift completed cleanly.",
                "tool_calls": [],
                "usage": {
                    "input_tokens": 1200,
                    "cached_input_tokens": 400,
                    "output_tokens": 200,
                },
            }

        proxy = CompanyLLMProxy(
            vault=self.vault,
            is_paused_fn=lambda cid: self.gw.is_paused(cid, "company:all"),
            forwarders={"openai": fake_openai},
        )
        url = proxy.start()
        try:
            adapter = CompanyProxyAdapter(proxy_base_url=url)
            item, actor = self._claim_founder_actor()
            founder_info = access.get_principal(
                self.conn, self.company_id, self.founder_id
            )
            desk = LocalDeskHandle.open_for_run(
                Path(founder_info["desk_path"]), item.run_id
            )
            gw_client = DirectGatewayClient(self.gw, actor)
            binding = RuntimeBinding("openai", "gpt-6-luna", "company_proxy", "default")

            out = adapter.run_shift(
                item=item,
                gateway=gw_client,
                desk=desk,
                binding=binding,
                system_prompt="sys",
                user_prompt="user",
                capabilities=gw_client.list_capabilities(),
                cancel_event=threading.Event(),
            )
            self.assertEqual(out.status, "completed")
            self.assertEqual(out.input_tokens, 1200)
            self.assertEqual(seen_keys, ["test-proxy-key-abc123456"])

            # Pause company -> proxy returns 423 -> adapter yields interrupted.
            self.gw.call(
                self.board,
                "pause.activate",
                {"reason": "proxy halt test"},
                call_id="c-proxy-pause",
            )
            paused_out = adapter.run_shift(
                item=item,
                gateway=gw_client,
                desk=desk,
                binding=binding,
                system_prompt="sys",
                user_prompt="user",
                capabilities=gw_client.list_capabilities(),
                cancel_event=threading.Event(),
            )
            self.assertEqual(paused_out.status, "interrupted")
            self.assertEqual(paused_out.error_code, "paused")
        finally:
            proxy.stop()


if __name__ == "__main__":
    unittest.main()
