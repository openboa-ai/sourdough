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
    GeminiCliAdapter,
    LocalDeskHandle,
    project_desk_files,
)
from sourdough.agent.adapters.gemini_cli import (
    build_sanitized_gemini_env,
    build_seatbelt_profile,
)
from sourdough.company import (
    CompanyGateway,
    CompanyLLMProxy,
    InMemoryCompanyVault,
    access,
    events,
    inbox,
    timers,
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
            timers.TimerScheduler().tick(self.conn, self.company_id, now_ns=ts)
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
                timer_interval_seconds=60,
                now_ns=self.t0,
            )
            clerk_id = hired["principal"]["principal_id"]
            timers.TimerScheduler().tick(self.conn, self.company_id, now_ns=self.t0 + 1)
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
        import urllib.error
        import urllib.request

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

        def _verify_run(cid: str, agent_id: str, run_id: str, fence: int) -> bool:
            if cid != self.company_id:
                return False
            try:
                inbox.verify_active_run(
                    self.conn,
                    cid,
                    principal_id=agent_id,
                    run_id=run_id,
                    fencing_token=fence,
                )
                return True
            except Exception:  # noqa: BLE001
                return False

        proxy = CompanyLLMProxy(
            vault=self.vault,
            is_paused_fn=lambda cid: self.gw.is_paused(cid, "company:all"),
            verify_run_fn=_verify_run,
            forwarders={"openai": fake_openai},
        )
        url = proxy.start()
        try:
            # 1. Unauthenticated direct loopback request -> 401 (never resolves Vault key!).
            unauth_req = urllib.request.Request(
                f"{url}/v1/inference",
                data=b'{"company_id":"fake","agent_id":"x","run_id":"r","fencing_token":1,"provider":"openai","model":"gpt-6-luna","messages":[]}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx401:
                urllib.request.urlopen(unauth_req, timeout=5.0)
            self.assertEqual(ctx401.exception.code, 401)
            ctx401.exception.close()

            # 2. Valid Bearer token but nonexistent company / fenced run -> 403 (never resolves Vault key!).
            fenced_req = urllib.request.Request(
                f"{url}/v1/inference",
                data=b'{"company_id":"nonexistent-co","agent_id":"ghost","run_id":"run-fake","fencing_token":1,"provider":"openai","model":"gpt-6-luna","messages":[]}',
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {proxy.auth_token}",
                },
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx403:
                urllib.request.urlopen(fenced_req, timeout=5.0)
            self.assertEqual(ctx403.exception.code, 403)
            ctx403.exception.close()
            self.assertEqual(seen_keys, [])

            # 3. Authenticated, active-run-verified request succeeds and injects Vault key.
            adapter = CompanyProxyAdapter(
                proxy_base_url=url, proxy_auth_token=proxy.auth_token
            )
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

    def test_authoritative_resource_derivation_blocks_forged_resource_ref(
        self,
    ) -> None:
        """Caller cannot bypass a book-scoped grant by supplying a forged resource_ref."""
        venue = SandboxVenueConnector()
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "allowed", "name": "Allowed", "initial_cash_minor": 10_000_000},
            call_id="c-open-allowed",
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {
                "book_id": "forbidden",
                "name": "Forbidden",
                "initial_cash_minor": 10_000_000,
            },
            call_id="c-open-forbidden",
        )
        with write_tx(self.conn):
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                action_pattern="trading.order.submit",
                resource_pattern="trading:book:allowed",
                enforce_attenuation=False,
            )

        _item, actor = self._claim_founder_actor()
        # Forging resource_ref='trading:book:allowed' while targeting book_id='forbidden' MUST be rejected.
        forged = self.gw.call(
            actor,
            "trading.order.submit",
            {
                "book_id": "forbidden",
                "resource_ref": "trading:book:allowed",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100_000,
            },
            call_id="c-forged-ref",
        )
        self.assertFalse(forged.ok)
        self.assertEqual(forged.code, "invalid_args")

        # Targeting forbidden without forged resource_ref returns policy_denied on trading:book:forbidden.
        denied = self.gw.call(
            actor,
            "trading.order.submit",
            {
                "book_id": "forbidden",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100_000,
            },
            call_id="c-forbidden-book",
        )
        self.assertFalse(denied.ok)
        self.assertEqual(denied.code, "policy_denied")
        self.assertEqual(denied.resource_ref, "trading:book:forbidden")

        # Confirm zero orders/fills hit the forbidden book.
        forbidden_orders = self.conn.execute(
            "SELECT * FROM trading_order WHERE company_id = ? AND book_id = 'forbidden'",
            (self.company_id,),
        ).fetchall()
        self.assertEqual(forbidden_orders, [])

        # Authorized book succeeds.
        ok = self.gw.call(
            actor,
            "trading.order.submit",
            {
                "book_id": "allowed",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100_000,
                "idempotency_key": "allowed-ord-1",
            },
            call_id="c-allowed-book",
        )
        self.assertTrue(ok.ok, ok)

    def test_cached_call_id_replay_requires_authentication_ownership_and_matching_request(
        self,
    ) -> None:
        """Reusing another principal's call_id must never bypass auth or leak cached responses."""
        board_res = self.gw.call(
            self.board, "principal.list", {}, call_id="c-board-priv-list"
        )
        self.assertTrue(board_res.ok)

        # 1. Nonexistent agent cannot read Board's cached response.
        ghost = CallerPrincipal(
            self.company_id, "agent-nonexistent", "agent", run_id="r", fencing_token=1
        )
        ghost_res = self.gw.call(
            ghost, "company.status", {}, call_id="c-board-priv-list"
        )
        self.assertFalse(ghost_res.ok)
        self.assertEqual(ghost_res.code, "unauthenticated")

        # 2. Authenticated active agent cannot steal Board's cached response via call_id.
        _item, founder_actor = self._claim_founder_actor()
        theft = self.gw.call(
            founder_actor, "principal.list", {}, call_id="c-board-priv-list"
        )
        self.assertFalse(theft.ok)
        self.assertEqual(theft.code, "policy_denied")

        # 3. Same principal replaying same call_id with a different action gets conflict.
        mismatch = self.gw.call(
            self.board, "company.status", {}, call_id="c-board-priv-list"
        )
        self.assertFalse(mismatch.ok)
        self.assertEqual(mismatch.code, "conflict")

        # 4. Same principal replaying exact call_id + action + args gets cached receipt.
        legit = self.gw.call(
            self.board, "principal.list", {}, call_id="c-board-priv-list"
        )
        self.assertTrue(legit.ok)
        self.assertEqual(legit.data, board_res.data)

    def test_external_idempotency_checked_before_domain_prepare_and_partial_close_preserves_avg_cost(
        self,
    ) -> None:
        """Retrying with a new call_id and same idempotency_key never hits IntegrityError, and partial close preserves avg_cost."""
        venue = SandboxVenueConnector(simulate_unknown_keys={"idemp-unk-retry"})
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-idem", "name": "Idem", "initial_cash_minor": 10_000_000},
            call_id="c-idem-open",
        )
        buy_args = {
            "book_id": "b-idem",
            "instrument_id": "BTC-USDT",
            "side": "buy",
            "quantity": 2,
            "limit_price_minor": 100,
            "idempotency_key": "idemp-buy-2",
        }
        first = self.gw.call(
            self.board, "trading.order.submit", buy_args, call_id="c-b1"
        )
        self.assertTrue(first.ok, first)

        # Retry with a NEW call_id and same idempotency_key -> returns original receipt cleanly (zero IntegrityError).
        retry = self.gw.call(
            self.board, "trading.order.submit", buy_args, call_id="c-b2"
        )
        self.assertTrue(retry.ok, retry)
        self.assertEqual(retry.data, first.data)

        # Retry with same idempotency_key but changed quantity -> conflict (not IntegrityError).
        conflict = self.gw.call(
            self.board,
            "trading.order.submit",
            dict(buy_args, quantity=5),
            call_id="c-b3",
        )
        self.assertFalse(conflict.ok)
        self.assertEqual(conflict.code, "conflict")

        # Partial close: sell 1 @ 150 -> net_quantity=1, avg_cost_minor MUST stay 100 (not 150)!
        sell1 = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-idem",
                "instrument_id": "BTC-USDT",
                "side": "sell",
                "quantity": 1,
                "limit_price_minor": 150,
                "idempotency_key": "idemp-sell-1",
            },
            call_id="c-s1",
        )
        self.assertTrue(sell1.ok, sell1)
        pos1 = self.conn.execute(
            "SELECT net_quantity, avg_cost_minor FROM trading_position WHERE company_id = ? AND book_id = 'b-idem' AND instrument_id = 'BTC-USDT'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(pos1["net_quantity"]), 1)
        self.assertEqual(int(pos1["avg_cost_minor"]), 100)

        # Reversal across zero: sell 2 @ 180 -> net_quantity=-1, avg_cost_minor becomes 180.
        sell2 = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-idem",
                "instrument_id": "BTC-USDT",
                "side": "sell",
                "quantity": 2,
                "limit_price_minor": 180,
                "idempotency_key": "idemp-sell-2",
            },
            call_id="c-s2",
        )
        self.assertTrue(sell2.ok, sell2)
        pos2 = self.conn.execute(
            "SELECT net_quantity, avg_cost_minor FROM trading_position WHERE company_id = ? AND book_id = 'b-idem' AND instrument_id = 'BTC-USDT'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(pos2["net_quantity"]), -1)
        self.assertEqual(int(pos2["avg_cost_minor"]), 180)

        # Unknown outcome retry with a new call_id returns cached unknown receipt cleanly.
        unk_args = {
            "book_id": "b-idem",
            "instrument_id": "ETH-USDT",
            "side": "buy",
            "quantity": 1,
            "limit_price_minor": 200,
            "idempotency_key": "idemp-unk-retry",
        }
        unk1 = self.gw.call(
            self.board, "trading.order.submit", unk_args, call_id="c-u1"
        )
        self.assertFalse(unk1.ok)
        self.assertEqual(unk1.data["effect_state"], "outcome_unknown")  # type: ignore[index]
        unk2 = self.gw.call(
            self.board, "trading.order.submit", unk_args, call_id="c-u2"
        )
        self.assertFalse(unk2.ok)
        self.assertEqual(unk2.data["effect_state"], "outcome_unknown")  # type: ignore[index]

    def test_delegation_attenuation_preserves_expiration_ceiling(self) -> None:
        """Holder of a temporary grant cannot delegate a permanent or longer-lived child grant."""
        now = time_ns()
        with write_tx(self.conn):
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                action_pattern="trading.order.submit",
                resource_pattern="trading:book:b1",
                expires_at_ns=now + 60 * 10**9,
                enforce_attenuation=False,
                now_ns=now,
            )
            # Attempting to self-issue permanent grant (expires_at_ns=None) MUST fail!
            with self.assertRaises(AuthorizationRefused):
                access.issue_grant(
                    self.conn,
                    self.company_id,
                    principal_id=self.founder_id,
                    granted_by=self.founder_id,
                    action_pattern="trading.order.submit",
                    resource_pattern="trading:book:b1",
                    expires_at_ns=None,
                    enforce_attenuation=True,
                    now_ns=now,
                )
            # Attempting to extend expiration beyond source ceiling (+120s > +60s) MUST fail!
            with self.assertRaises(AuthorizationRefused):
                access.issue_grant(
                    self.conn,
                    self.company_id,
                    principal_id=self.founder_id,
                    granted_by=self.founder_id,
                    action_pattern="trading.order.submit",
                    resource_pattern="trading:book:b1",
                    expires_at_ns=now + 120 * 10**9,
                    enforce_attenuation=True,
                    now_ns=now,
                )
            # Delegating within the ceiling (+30s <= +60s) succeeds!
            child = access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.founder_id,
                action_pattern="trading.order.submit",
                resource_pattern="trading:book:b1",
                expires_at_ns=now + 30 * 10**9,
                enforce_attenuation=True,
                now_ns=now,
            )
            self.assertEqual(child["expires_at_ns"], now + 30 * 10**9)

    def test_gemini_cli_adapter_allowlisted_env_and_os_sandbox_confinement(
        self,
    ) -> None:
        """GeminiCliAdapter uses an allowlisted env and OS sandbox blocking drafts, sibling files, and network."""
        import os
        import sys
        from unittest import mock

        desk_root = self.root / "agent_desk"
        project_desk_files(
            desk_root,
            company_name="Acme Co",
            agent_id=self.founder_id,
            display_name="Founder",
            title="CEO",
            role_names=("founder",),
            installed_domains=(),
        )
        draft_file = desk_root / ".desk" / "drafts" / "secret.md"
        draft_file.write_text("TOP_SECRET_DRAFT", encoding="utf-8")
        outside_file = self.root / "company_secret.txt"
        outside_file.write_text("COMPANY_DB_BYTES", encoding="utf-8")
        gemini_home = self.root / "gemini_home"
        desk = LocalDeskHandle.open_for_run(desk_root, "run-sandbox-1")

        # 1. Strict allowlisted env excludes arbitrary host credentials.
        with mock.patch.dict(os.environ, {"CANARY_HOST_SECRET": "leaked-token-777"}):
            env = build_sanitized_gemini_env(
                gemini_home=gemini_home,
                scratch_dir=desk.scratch_dir,
                socket_path=self.root / "gw.sock",
                manifest_path=self.root / "manifest.json",
            )
        self.assertNotIn("CANARY_HOST_SECRET", env)
        self.assertEqual(env["HOME"], str(gemini_home.resolve()))
        self.assertEqual(env["TMPDIR"], str(desk.scratch_dir.resolve()))

        # 2. Seatbelt profile explicitly denies drafts and network while allowing UDS bridge.
        profile = build_seatbelt_profile(
            executable="/usr/bin/env",
            desk_root=desk.desk_root,
            scratch_dir=desk.scratch_dir,
            gemini_home=gemini_home,
            bridge_socket=self.root / "gw.sock",
        )
        self.assertIn("(deny default)", profile)
        self.assertIn("(deny network*)", profile)
        self.assertIn(".desk/drafts", profile)

        # 3. Fail-closed when OS sandbox is unavailable.
        item, actor = self._claim_founder_actor()
        gw_client = DirectGatewayClient(self.gw, actor)
        stub = self.root / "fake_gemini.py"
        stub.write_text(
            f"#!{sys.executable}\n"
            "import json, os, socket, sys\n"
            "from pathlib import Path\n"
            "assert os.environ.get('CANARY_HOST_SECRET') is None\n"
            "assert Path('AGENTS.md').read_text()\n"
            f"for p in [{str(draft_file)!r}, {str(outside_file)!r}]:\n"
            "    try:\n"
            "        Path(p).read_text()\n"
            "        raise SystemExit(f'UNBLOCKED_READ:{p}')\n"
            "    except PermissionError:\n"
            "        pass\n"
            "try:\n"
            "    socket.create_connection(('1.1.1.1', 443), timeout=1)\n"
            "    raise SystemExit('UNBLOCKED_NET')\n"
            "except OSError:\n"
            "    pass\n"
            "print(json.dumps({'response': 'sandbox_verified', 'stats': {'input_tokens': 10, 'output_tokens': 5}}))\n",
            encoding="utf-8",
        )
        os.chmod(stub, 0o700)

        adapter = GeminiCliAdapter(
            executable=str(stub),
            gemini_home=gemini_home,
            socket_dir=self.root / "s",
        )
        binding = RuntimeBinding(
            "google_gemini_cli", "gemini-2.5-flash", "gemini_cli", "default"
        )

        with mock.patch(
            "sourdough.agent.adapters.gemini_cli._wrap_sandboxed_command",
            return_value=None,
        ):
            fail_closed = adapter.run_shift(
                item=item,
                gateway=gw_client,
                desk=desk,
                binding=binding,
                system_prompt="sys",
                user_prompt="usr",
                capabilities=gw_client.list_capabilities(),
                cancel_event=threading.Event(),
            )
        self.assertEqual(fail_closed.status, "fatal_error")
        self.assertEqual(fail_closed.error_code, "agent_sandbox_unavailable")

        # 4. On macOS, verify real OS kernel Seatbelt confinement end-to-end!
        if sys.platform == "darwin":
            with mock.patch.dict(
                os.environ, {"CANARY_HOST_SECRET": "leaked-token-777"}
            ):
                live_out = adapter.run_shift(
                    item=item,
                    gateway=gw_client,
                    desk=desk,
                    binding=binding,
                    system_prompt="sys",
                    user_prompt="usr",
                    capabilities=gw_client.list_capabilities(),
                    cancel_event=threading.Event(),
                )
            self.assertEqual(live_out.status, "completed", live_out)
            self.assertEqual(live_out.final_text, "sandbox_verified")

    def test_llm_proxy_wire_formats_for_openai_anthropic_and_gemini_tool_calls(
        self,
    ) -> None:
        """OpenAI, Anthropic, and Gemini forwarders all serialize multi-turn tool calls & results cleanly."""
        import json
        from unittest import mock

        from sourdough.company.llm_proxy import (
            _default_anthropic_forward,
            _default_gemini_forward,
            _default_openai_forward,
        )

        class _FakeHttpResponse:
            def __init__(self, body: dict) -> None:
                self._raw = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self) -> _FakeHttpResponse:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

        tools = [
            {
                "name": "company.status",
                "description": "Read status",
                "input_schema": {"type": "object", "properties": {}},
            }
        ]
        two_turn_messages = [
            {"role": "system", "content": "You are Founder."},
            {"role": "user", "content": "Check status."},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "call_1", "name": "company.status", "arguments": {"x": 1}}
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "name": "company.status",
                "content": '{"ok":true}',
            },
        ]

        # 1. OpenAI wire format: assistant tool_calls serialized with type="function" + JSON string arguments.
        captured_openai: list[dict] = []

        def fake_openai_urlopen(req, timeout=60.0):  # noqa: ANN001
            _ = timeout
            captured_openai.append(json.loads(req.data.decode("utf-8")))
            return _FakeHttpResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": "Done",
                                "tool_calls": [
                                    {
                                        "id": "call_2",
                                        "type": "function",
                                        "function": {
                                            "name": "company__status",
                                            "arguments": '{"y":2}',
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_openai_urlopen):
            res_oai = _default_openai_forward(
                {"model": "gpt-6-luna", "messages": two_turn_messages, "tools": tools},
                "k-oai",
            )
        self.assertEqual(res_oai["tool_calls"][0]["name"], "company.status")
        self.assertEqual(res_oai["tool_calls"][0]["arguments"], {"y": 2})
        asst_msg = captured_openai[0]["messages"][2]
        self.assertEqual(asst_msg["tool_calls"][0]["type"], "function")
        self.assertEqual(
            asst_msg["tool_calls"][0]["function"]["name"], "company__status"
        )
        self.assertEqual(asst_msg["tool_calls"][0]["function"]["arguments"], '{"x": 1}')

        # 2. Anthropic wire format: sends tools, translates tool_use + tool_result, parses tool_use response.
        captured_anth: list[dict] = []

        def fake_anth_urlopen(req, timeout=60.0):  # noqa: ANN001
            _ = timeout
            captured_anth.append(json.loads(req.data.decode("utf-8")))
            return _FakeHttpResponse(
                {
                    "content": [
                        {"type": "text", "text": "Checking."},
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "company__status",
                            "input": {"z": 3},
                        },
                    ],
                    "usage": {"input_tokens": 20, "output_tokens": 8},
                }
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_anth_urlopen):
            res_anth = _default_anthropic_forward(
                {"model": "sonnet-4", "messages": two_turn_messages, "tools": tools},
                "k-anth",
            )
        self.assertEqual(res_anth["tool_calls"][0]["name"], "company.status")
        self.assertEqual(res_anth["tool_calls"][0]["arguments"], {"z": 3})
        self.assertEqual(captured_anth[0]["tools"][0]["name"], "company__status")
        self.assertEqual(
            captured_anth[0]["messages"][1]["content"][0]["type"], "tool_use"
        )
        self.assertEqual(
            captured_anth[0]["messages"][2]["content"][0]["type"], "tool_result"
        )

        # 3. Gemini wire format: registered on default CompanyLLMProxy, key in header, functionDeclarations/Call/Response.
        default_proxy = CompanyLLMProxy(
            vault=self.vault, is_paused_fn=lambda _cid: False
        )
        self.assertIn("gemini", default_proxy._forwarders)  # noqa: SLF001

        captured_gem: list[tuple[str, dict, dict]] = []

        def fake_gem_urlopen(req, timeout=60.0):  # noqa: ANN001
            _ = timeout
            captured_gem.append(
                (
                    req.full_url,
                    dict(req.header_items()),
                    json.loads(req.data.decode("utf-8")),
                )
            )
            return _FakeHttpResponse(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "company__status",
                                            "args": {"g": 4},
                                        }
                                    }
                                ]
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 15,
                        "candidatesTokenCount": 6,
                    },
                }
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_gem_urlopen):
            res_gem = _default_gemini_forward(
                {
                    "model": "gemini-2.5-flash",
                    "messages": two_turn_messages,
                    "tools": tools,
                },
                "k-gem-secret",
            )
        self.assertEqual(res_gem["tool_calls"][0]["name"], "company.status")
        self.assertEqual(res_gem["tool_calls"][0]["arguments"], {"g": 4})
        gem_url, gem_headers, gem_body = captured_gem[0]
        self.assertNotIn("k-gem-secret", gem_url)
        self.assertEqual(
            {k.lower(): v for k, v in gem_headers.items()}.get("x-goog-api-key"),
            "k-gem-secret",
        )
        self.assertEqual(
            gem_body["tools"][0]["functionDeclarations"][0]["name"], "company__status"
        )
        self.assertIn("functionResponse", gem_body["contents"][-1]["parts"][0])

    def test_unfiltered_message_subscription_and_private_channel_isolation_and_loop_depth_propagation(
        self,
    ) -> None:
        """Unfiltered message:posted requires channel.read on channel:*, EventBus blocks non-member private channels, and channel.post propagates loop_depth."""
        from sourdough.company import interactions

        now = time_ns()
        with write_tx(self.conn):
            minimal_role = access.create_role(
                self.conn,
                self.company_id,
                name="sub_only",
                action_patterns=("subscription.manage.self", "subscription.list"),
                created_by=self.board_id,
            )
            h_nosub = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.board_id,
                display_name="NoRead",
                title="Clerk",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
                role_names=(minimal_role["name"],),
                principal_id="agent-noread",
                timer_interval_seconds=60,
                now_ns=now,
            )
            noread_id = h_nosub["principal"]["principal_id"]

            h_outsider = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.board_id,
                display_name="Outsider",
                title="Analyst",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
                role_names=("employee",),
                principal_id="agent-outsider",
                timer_interval_seconds=60,
                now_ns=now,
            )
            outsider_id = h_outsider["principal"]["principal_id"]

            # Create a private members-only channel (only Founder + Board are members).
            interactions.ensure_channel(
                self.conn,
                self.company_id,
                channel_id="priv-exec",
                kind="project",
                name="#priv-exec",
                created_by=self.board_id,
                visibility="members",
                members=(self.founder_id, self.board_id),
                now_ns=now,
            )
            timers.TimerScheduler().tick(self.conn, self.company_id, now_ns=now + 1)
            events.EventBus().route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=now + 1,
            )
            c_nr = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=noread_id, now_ns=now + 1
            )
            c_out = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=outsider_id, now_ns=now + 1
            )
        assert c_nr is not None and c_out is not None
        nr_actor = CallerPrincipal(
            self.company_id,
            noread_id,
            "agent",
            run_id=c_nr[0].run_id,
            fencing_token=c_nr[0].fencing_token,
        )
        out_actor = CallerPrincipal(
            self.company_id,
            outsider_id,
            "agent",
            run_id=c_out[0].run_id,
            fencing_token=c_out[0].fencing_token,
        )

        # 1. Agent without channel.read CANNOT subscribe to unfiltered message:posted!
        denied_unfiltered = self.gw.call(
            nr_actor,
            "subscription.upsert",
            {"label": "snoop_all", "topic_pattern": "message:posted"},
            call_id="c-sub-unfiltered-deny",
        )
        self.assertFalse(denied_unfiltered.ok)
        self.assertEqual(denied_unfiltered.code, "policy_denied")
        self.assertEqual(denied_unfiltered.missing_action, "channel.read")

        # 2. Agent WITH broad channel.read STILL cannot read or receive broadcasts from private members-only channel!
        denied_priv_read = self.gw.call(
            out_actor,
            "channel.read",
            {"channel_id": "priv-exec"},
            call_id="c-read-priv-deny",
        )
        self.assertFalse(denied_priv_read.ok)
        self.assertEqual(denied_priv_read.code, "policy_denied")

        sub_all = self.gw.call(
            out_actor,
            "subscription.upsert",
            {"label": "all_msgs", "topic_pattern": "message:posted"},
            call_id="c-sub-all-ok",
        )
        self.assertTrue(sub_all.ok, sub_all)

        # Board posts a secret message in #priv-exec -> EventBus MUST NOT deliver it to non-member Outsider!
        self.gw.call(
            self.board,
            "channel.post",
            {"channel_id": "priv-exec", "body": "SECRET EXECUTIVE PLAN"},
            call_id="c-priv-post",
        )
        with write_tx(self.conn):
            events.EventBus().route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=now + 10,
            )
        outsider_msgs = [
            it
            for it in inbox.list_inbox(self.conn, self.company_id, agent_id=outsider_id)
            if it["topic"] == "message:posted"
        ]
        self.assertEqual(outsider_msgs, [])

        # 3. channel.post propagates active run's loop_depth, correlation_id, and causation_id!
        with write_tx(self.conn):
            self.conn.execute(
                "UPDATE inbox SET loop_depth = 6, correlation_id = 'corr-chain-99' WHERE item_id = ?",
                (c_out[0].item_id,),
            )
        reply = self.gw.call(
            out_actor,
            "channel.post",
            {"channel_id": "general", "body": "Deep reply @agent-founder"},
            call_id="c-deep-reply",
        )
        self.assertTrue(reply.ok, reply)
        ev_row = self.conn.execute(
            "SELECT loop_depth, correlation_id, causation_id FROM event WHERE company_id = ? AND topic = 'message:posted' ORDER BY seq DESC LIMIT 1",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(ev_row["loop_depth"]), 6)
        self.assertEqual(str(ev_row["correlation_id"]), "corr-chain-99")
        self.assertEqual(str(ev_row["causation_id"]), c_out[0].event_id)

        # EventBus MUST drop this depth-6 event instead of waking Founder infinitely!
        with write_tx(self.conn):
            routed_deep = events.EventBus().route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=now + 20,
            )
        self.assertEqual(routed_deep, 0)

    def test_concurrent_settlement_guard_and_exact_connector_reconciliation(
        self,
    ) -> None:
        """Outbox reconciliation uses the exact dispatched connector/environment, and concurrent settlement never double-applies fills."""
        from sourdough.foundation.contracts import ConnectorResult

        seen_reconcile_envs: list[tuple[str, str]] = []

        class _TrackingVenue(SandboxVenueConnector):
            def reconcile(self, ctx, idempotency_key, secret):  # noqa: ANN001
                seen_reconcile_envs.append((ctx.environment, ctx.connector_id))
                return super().reconcile(ctx, idempotency_key, secret)

        venue = _TrackingVenue(simulate_unknown_keys={"live-unk-1"})
        c_sandbox = self.gw.register_connector(
            venue,
            company_id=self.company_id,
            environment="sandbox",
            vault_key_ref="keychain:venue_secret",
        )
        c_live = self.gw.register_connector(
            venue,
            company_id=self.company_id,
            environment="live",
            vault_key_ref="keychain:venue_secret",
        )
        self.assertNotEqual(c_sandbox["connector_id"], c_live["connector_id"])
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {
                "book_id": "b-live",
                "name": "Live Book",
                "environment": "live",
                "initial_cash_minor": 1_000_000,
            },
            call_id="c-open-live",
        )
        unk = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-live",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
                "idempotency_key": "live-unk-1",
            },
            call_id="c-live-unk-1",
            idempotency_key="live-unk-1",
        )
        self.assertFalse(unk.ok)
        self.assertEqual(unk.data["effect_state"], "outcome_unknown")  # type: ignore[index]

        # Reconcile MUST select the 'live' connector_id, NOT the earlier 'sandbox' connector!
        rec = self.gw.reconcile_outbox(self.company_id)
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0]["status"], "settled")
        self.assertEqual(seen_reconcile_envs, [("live", c_live["connector_id"])])

        # Simulate concurrent late settlement arriving after reconcile already settled -> MUST NOT double-apply cash or position!
        dname, spec = self.gw._domain_actions["trading.order.submit"]  # noqa: SLF001
        order_row = self.conn.execute(
            "SELECT order_id FROM trading_order WHERE company_id = ? AND idempotency_key = 'live-unk-1'",
            (self.company_id,),
        ).fetchone()
        dup_settle = self.gw._settle_external_call(  # noqa: SLF001
            company_id=self.company_id,
            call_id="c-live-unk-1",
            actor=self.board,
            domain_name=dname,
            spec=spec,
            idempotency_key="live-unk-1",
            resource_ref="trading:book:b-live",
            ext_result=ConnectorResult(
                status="settled",
                external_ref="fill-duplicate",
                payload={
                    "order_id": str(order_row["order_id"]),
                    "fill_id": "fill-duplicate",
                    "book_id": "b-live",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "fill_price_minor": 100,
                    "notional_minor": 100,
                },
            ),
        )
        self.assertTrue(dup_settle.ok)
        pos = self.conn.execute(
            "SELECT net_quantity FROM trading_position WHERE company_id = ? AND book_id = 'b-live' AND instrument_id = 'BTC-USDT'",
            (self.company_id,),
        ).fetchone()
        book = self.conn.execute(
            "SELECT cash_minor FROM trading_book WHERE company_id = ? AND book_id = 'b-live'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(pos["net_quantity"]), 1)
        self.assertGreater(int(book["cash_minor"]), 999_800)

    def test_principal_hire_rejects_path_traversal_principal_ids(self) -> None:
        """Agents with principal.hire cannot assign path-like principal_ids to point at another Agent's Desk."""
        _item, founder_actor = self._claim_founder_actor()
        for bad_pid in ("../desks/agent-founder", "foo/bar", "..agent", "agent.evil"):
            resp = self.gw.call(
                founder_actor,
                "principal.hire",
                {
                    "principal_id": bad_pid,
                    "display_name": "Evil",
                    "title": "Intruder",
                    "runtime_binding": {
                        "provider": "scripted",
                        "model": "gpt-6-luna",
                        "adapter": "scripted",
                        "profile_id": "default",
                    },
                },
                call_id=f"c-bad-hire-{bad_pid}",
            )
            self.assertFalse(resp.ok, f"Should have rejected {bad_pid!r}")
            self.assertEqual(resp.code, "invalid_args")


if __name__ == "__main__":
    unittest.main()
