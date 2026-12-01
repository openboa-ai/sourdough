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
    RunOutcome,
    RuntimeBinding,
)
from sourdough.foundation.storage import (
    configure_writer_connection,
    connect_sqlite,
    initialize_core_schema,
    open_writer,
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
        import json
        import os
        import subprocess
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

        # 2. Seatbelt profile explicitly denies drafts and network while allowing UDS bridge + proxy port.
        profile = build_seatbelt_profile(
            executable="/usr/bin/env",
            desk_root=desk.desk_root,
            scratch_dir=desk.scratch_dir,
            gemini_home=gemini_home,
            bridge_socket=self.root / "gw.sock",
            proxy_port=43210,
        )
        self.assertIn("(deny default)", profile)
        self.assertIn("(deny network*)", profile)
        self.assertIn(".desk/drafts", profile)
        self.assertIn('(remote tcp "localhost:43210")', profile)

        # 3. Start a real Zone 2 CompanyLLMProxy mediating Gemini CLI requests with Vault-only key injection.
        observed_forward: list[tuple[str, str, str, str]] = []
        vault = InMemoryCompanyVault(
            {"keychain:gemini_api_key": "vault-real-gemini-secret-999"}
        )

        def _fake_gemini_passthrough(
            api_version: str,
            model: str,
            method: str,
            body_bytes: bytes,
            query_params: dict[str, str],
            api_key: str,
        ) -> tuple[int, str, bytes]:
            _ = (body_bytes, query_params)
            observed_forward.append((api_version, model, method, api_key))
            payload = {
                "candidates": [{"content": {"parts": [{"text": "proxied_gemini_ok"}]}}]
            }
            return (200, "application/json", json.dumps(payload).encode("utf-8"))

        proxy = CompanyLLMProxy(
            vault=vault,
            is_paused_fn=lambda _cid: False,
            gemini_passthrough_forwarder=_fake_gemini_passthrough,
        )
        proxy_url = proxy.start()
        proxy_port = int(proxy_url.rsplit(":", 1)[1])
        try:
            item, actor = self._claim_founder_actor()
            gw_client = DirectGatewayClient(self.gw, actor)
            stub = self.root / "fake_gemini.py"
            stub.write_text(
                f"#!{sys.executable}\n"
                "import json, os, socket, sys, urllib.request\n"
                "from pathlib import Path\n"
                "assert os.environ.get('CANARY_HOST_SECRET') is None\n"
                "assert os.environ.get('GEMINI_API_KEY') != 'vault-real-gemini-secret-999'\n"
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
                "try:\n"
                f"    socket.create_connection(('127.0.0.1', {proxy_port + 1}), timeout=1)\n"
                "    raise SystemExit('UNBLOCKED_OTHER_LOCAL_PORT')\n"
                "except OSError:\n"
                "    pass\n"
                "base = os.environ['GOOGLE_GEMINI_BASE_URL']\n"
                "key = os.environ['GEMINI_API_KEY']\n"
                "req = urllib.request.Request(\n"
                "    f'{base}/v1beta/models/gemini-2.5-flash:generateContent',\n"
                "    data=json.dumps({'contents': [{'role': 'user', 'parts': [{'text': 'hi'}]}]}).encode(),\n"
                "    headers={'Content-Type': 'application/json', 'x-goog-api-key': key},\n"
                "    method='POST',\n"
                ")\n"
                "with urllib.request.urlopen(req, timeout=5) as resp:\n"
                "    body = json.loads(resp.read().decode('utf-8'))\n"
                "txt = body['candidates'][0]['content']['parts'][0]['text']\n"
                "print(json.dumps({'response': txt, 'stats': {'models': {'gemini-2.5-flash': {'tokens': {'prompt': 12000, 'cached': 2000, 'candidates': 4000, 'thoughts': 1000, 'total': 19000}}}}}))\n",
                encoding="utf-8",
            )
            os.chmod(stub, 0o700)

            binding = RuntimeBinding(
                "google_gemini_cli", "gemini-2.5-flash", "gemini_cli", "default"
            )

            # Fail closed when proxy is not configured.
            no_proxy_adapter = GeminiCliAdapter(
                executable=str(stub),
                gemini_home=gemini_home,
                socket_dir=self.root / "s",
            )
            no_proxy_out = no_proxy_adapter.run_shift(
                item=item,
                gateway=gw_client,
                desk=desk,
                binding=binding,
                system_prompt="sys",
                user_prompt="usr",
                capabilities=gw_client.list_capabilities(),
                cancel_event=threading.Event(),
            )
            self.assertEqual(no_proxy_out.status, "fatal_error")
            self.assertEqual(no_proxy_out.error_code, "llm_proxy_not_configured")

            # Fail closed when OS sandbox is unavailable.
            adapter = GeminiCliAdapter(
                executable=str(stub),
                gemini_home=gemini_home,
                socket_dir=self.root / "s",
                proxy_base_url=proxy_url,
                proxy_auth_token=proxy.auth_token,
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

            # 4. On macOS, verify real OS kernel Seatbelt confinement + mediated proxy inference end-to-end!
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
                self.assertEqual(live_out.final_text, "proxied_gemini_ok")
                self.assertEqual(live_out.input_tokens, 12_000)
                self.assertEqual(live_out.cached_input_tokens, 2_000)
                self.assertEqual(live_out.output_tokens, 5_000)
                self.assertGreater(live_out.cost_minor, 0)
                self.assertEqual(
                    observed_forward[-1],
                    (
                        "v1beta",
                        "gemini-2.5-flash",
                        "generateContent",
                        "vault-real-gemini-secret-999",
                    ),
                )

            # 5. Verify Linux --unshare-net UDS-to-loopback relay transport end-to-end!
            from sourdough.agent.adapters.gemini_cli import (
                _MCP_BRIDGE_SCRIPT,
                _UdsToTcpRelayServer,
            )

            uds_path = self.root / "llm_relay.sock"
            scoped_prefix = (
                f"/v1/gemini/{item.company_id}/{item.agent_id}"
                f"/{item.run_id}/{item.fencing_token}"
            )
            with _UdsToTcpRelayServer(uds_path, "127.0.0.1", proxy_port):
                relay_env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "GEMINI_API_KEY": proxy.auth_token,
                }
                relay_proc = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        str(_MCP_BRIDGE_SCRIPT),
                        "--uds-http-relay",
                        str(uds_path),
                        scoped_prefix,
                        "--",
                        sys.executable,
                        "-I",
                        "-c",
                        "import json, os, urllib.request; "
                        "req = urllib.request.Request("
                        "os.environ['GOOGLE_GEMINI_BASE_URL'] + '/v1beta/models/gemini-2.5-flash:generateContent', "
                        "data=b'{\"contents\":[]}', "
                        "headers={'Content-Type':'application/json','x-goog-api-key':os.environ['GEMINI_API_KEY']}, "
                        "method='POST'); "
                        "print(urllib.request.urlopen(req, timeout=5).read().decode())",
                    ],
                    env=relay_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
            self.assertEqual(relay_proc.returncode, 0, relay_proc.stderr)
            self.assertIn("proxied_gemini_ok", relay_proc.stdout)
        finally:
            proxy.stop()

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

    def test_list_capabilities_exposes_resource_scoped_grants(self) -> None:
        """Resource-scoped grants expose matching tools in list_capabilities while keeping exact target checks."""
        self.gw.register_connector(
            SandboxVenueConnector(), company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b1", "name": "Book 1", "initial_cash_minor": 1_000_000},
            call_id="c-cap-b1",
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b2", "name": "Book 2", "initial_cash_minor": 1_000_000},
            call_id="c-cap-b2",
        )
        with write_tx(self.conn):
            role = access.create_role(
                self.conn,
                self.company_id,
                name="scoped_cap_role",
                action_patterns=["company.status"],
                created_by=self.board_id,
            )
            hired = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.board_id,
                display_name="Scoped Trader",
                title="Trader",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
                role_names=(role["name"],),
                principal_id="agent-scoped-cap",
            )
            emp_id = hired["principal"]["principal_id"]
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=emp_id,
                granted_by=self.board_id,
                action_pattern="trading.order.submit",
                resource_pattern="trading:book:b1",
                enforce_attenuation=False,
            )
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=emp_id,
                granted_by=self.board_id,
                action_pattern="channel.read",
                resource_pattern="channel:ops",
                enforce_attenuation=False,
            )
            ev = events.publish_event(
                self.conn,
                self.company_id,
                topic="timer:due",
                producer_domain="company",
                actor_id=self.company_id,
                target_ids=(emp_id,),
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=emp_id,
                event_id=ev["event_id"],
                topic="timer:due",
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=emp_id
            )
            assert claimed is not None
            emp_item, _ = claimed

        emp_actor = CallerPrincipal(
            company_id=self.company_id,
            principal_id=emp_id,
            kind="agent",
            run_id=emp_item.run_id,
            fencing_token=emp_item.fencing_token,
        )
        cat = self.gw.list_capabilities(emp_actor)
        auth_actions = {c.action for c in cat.authorized}
        self.assertIn("trading.order.submit", auth_actions)
        self.assertIn("channel.read", auth_actions)
        self.assertNotIn("trading.order.cancel", auth_actions)
        self.assertNotIn("pause.activate", auth_actions)
        self.assertNotIn("principal.hire", auth_actions)

        ok_b1 = self.gw.call(
            emp_actor,
            "trading.order.submit",
            {
                "book_id": "b1",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-scoped-b1",
        )
        self.assertTrue(ok_b1.ok, ok_b1)
        denied_b2 = self.gw.call(
            emp_actor,
            "trading.order.submit",
            {
                "book_id": "b2",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-scoped-b2",
        )
        self.assertFalse(denied_b2.ok)
        self.assertEqual(denied_b2.code, "policy_denied")

        # Wildcard action scoped to trading:book:b1 must NOT expose unrelated core actions.
        with write_tx(self.conn):
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=emp_id,
                granted_by=self.board_id,
                action_pattern="*",
                resource_pattern="trading:book:b1",
                enforce_attenuation=False,
            )
        cat2 = self.gw.list_capabilities(emp_actor)
        auth_actions2 = {c.action for c in cat2.authorized}
        self.assertIn("trading.order.cancel", auth_actions2)
        self.assertNotIn("pause.activate", auth_actions2)
        self.assertNotIn("principal.hire", auth_actions2)
        self.assertNotIn("desk.draft.read", auth_actions2)

    def test_active_shift_renews_lease_past_initial_expiry(self) -> None:
        """CompanyDispatcher renews the active run lease during execution so healthy shifts are not fenced."""
        import time

        observed_ok: list[bool] = []

        class _SlowRunner:
            def run_item(self, item, gw_client, desk, binding):  # noqa: ANN001
                _ = (item, desk, binding)
                time.sleep(1.25)
                resp = gw_client.call(
                    "company.status", {}, call_id="c-after-lease-renew"
                )
                observed_ok.append(resp.ok)
                return RunOutcome(
                    status="completed",
                    input_tokens=1,
                    cached_input_tokens=0,
                    output_tokens=1,
                    cost_minor=0,
                )

            def request_interrupt(self, run_id: str | None) -> None:
                _ = run_id

        with write_tx(self.conn):
            ev = events.publish_event(
                self.conn,
                self.company_id,
                topic="timer:due",
                producer_domain="company",
                actor_id=self.company_id,
                target_ids=(self.founder_id,),
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                event_id=ev["event_id"],
                topic="timer:due",
            )

        dispatcher = inbox.CompanyDispatcher(
            conn=self.conn,
            company_id=self.company_id,
            gateway=self.gw,
            runner=_SlowRunner(),
            desk_opener=LocalDeskHandle.open_for_run,
            lease_duration_ns=1_000_000_000,
            lease_renew_interval_s=0.15,
            db_lock=self.gw._db_lock,  # noqa: SLF001
        )
        stepped = dispatcher.step()
        self.assertIsNotNone(stepped)
        assert stepped is not None
        self.assertEqual(stepped[1].status, "completed")
        self.assertEqual(observed_ok, [True])

    def test_trading_order_cancel_rejected_after_external_dispatch(self) -> None:
        """Dispatched orders (including outcome_unknown) cannot be locally cancelled before venue confirmation."""
        venue = SandboxVenueConnector(simulate_unknown_keys={"unk-cancel-1"})
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {
                "book_id": "b-can",
                "name": "Cancel Book",
                "initial_cash_minor": 1_000_000,
            },
            call_id="c-open-can",
        )
        # Pass idempotency_key strictly as keyword argument (not in args) to verify propagation too.
        unk = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-can",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-unk-can-1",
            idempotency_key="unk-cancel-1",
        )
        self.assertFalse(unk.ok)
        self.assertEqual(unk.data["effect_state"], "outcome_unknown")  # type: ignore[index]

        order_row = self.conn.execute(
            "SELECT order_id, idempotency_key, status FROM trading_order WHERE company_id = ? AND book_id = 'b-can'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(str(order_row["idempotency_key"]), "unk-cancel-1")
        self.assertEqual(str(order_row["status"]), "prepared")

        cancel = self.gw.call(
            self.board,
            "trading.order.cancel",
            {"order_id": str(order_row["order_id"])},
            call_id="c-try-cancel-1",
        )
        self.assertFalse(cancel.ok)
        self.assertEqual(cancel.code, "invalid_args")
        self.assertIn("external dispatch", cancel.error_message or "")

        # No false cancellation event emitted; reconciliation settles cleanly to filled.
        cancel_evs = self.conn.execute(
            "SELECT COUNT(*) AS n FROM event WHERE company_id = ? AND topic = 'trading:order_cancelled'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(cancel_evs["n"]), 0)

        rec = self.gw.reconcile_outbox(self.company_id)
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0]["status"], "settled")
        order_after = self.conn.execute(
            "SELECT status FROM trading_order WHERE company_id = ? AND order_id = ?",
            (self.company_id, str(order_row["order_id"])),
        ).fetchone()
        self.assertEqual(str(order_after["status"]), "filled")

    def test_sandbox_venue_persists_receipts_across_restarts_and_ephemeral_stays_unknown(
        self,
    ) -> None:
        """SandboxVenueConnector preserves receipts across restart and never rejects from empty ephemeral cache."""
        from sourdough.foundation.contracts import VerifiedCallContext

        receipts_file = self.root / "sandbox_venue_receipts.json"
        venue_before = SandboxVenueConnector(
            simulate_unknown_keys={"restart-unk-1"},
            receipts_path=receipts_file,
        )
        self.gw.register_connector(
            venue_before, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {
                "book_id": "b-rst",
                "name": "Restart Book",
                "initial_cash_minor": 1_000_000,
            },
            call_id="c-open-rst",
        )
        unk = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-rst",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 200,
                "idempotency_key": "restart-unk-1",
            },
            call_id="c-rst-submit",
            idempotency_key="restart-unk-1",
        )
        self.assertFalse(unk.ok)
        self.assertEqual(unk.data["effect_state"], "outcome_unknown")  # type: ignore[index]
        self.assertTrue(receipts_file.exists())

        # Simulate Resident restart with a fresh SandboxVenueConnector pointing at receipts_file.
        venue_after = SandboxVenueConnector(receipts_path=receipts_file)
        self.gw.register_connector(
            venue_after, company_id=self.company_id, environment="sandbox"
        )
        rec = self.gw.reconcile_outbox(self.company_id)
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0]["status"], "settled")

        pos = self.conn.execute(
            "SELECT net_quantity FROM trading_position WHERE company_id = ? AND book_id = 'b-rst'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(pos["net_quantity"]), 1)

        # Ephemeral connector without receipts_path must NOT report definitive rejection for missing keys.
        vctx = VerifiedCallContext(
            company_id=self.company_id,
            actor_id=self.board_id,
            connector_id="conn-test",
            environment="sandbox",
            endpoint_allowlist=(),
            correlation_id="corr-1",
        )
        ephemeral = SandboxVenueConnector()
        ephemeral_rec = ephemeral.reconcile(vctx, "missing-key", None)
        self.assertEqual(ephemeral_rec.status, "outcome_unknown")

        # Durable connector backed by receipts_path conclusively reports missing unexecuted keys as failed.
        durable_rec = venue_after.reconcile(vctx, "never-executed-key", None)
        self.assertEqual(durable_rec.status, "failed")
        self.assertEqual(durable_rec.error_code, "order_not_found_at_venue")

    def test_id_based_timer_and_subscription_upserts_authorize_existing_owner(
        self,
    ) -> None:
        """Passing another employee's timer_id or subscription_id with self-only grants is denied."""
        _f_item, founder_actor = self._claim_founder_actor()
        f_tmr = self.gw.call(
            founder_actor,
            "timer.create",
            {
                "label": "founder-deadline",
                "timer_kind": "follow_up",
                "delay_seconds": 300,
                "note": "original",
            },
            call_id="c-ftmr-1",
        )
        self.assertTrue(f_tmr.ok, f_tmr)
        founder_timer_id = str(f_tmr.data["timer"]["timer_id"])  # type: ignore[index]

        f_sub = self.gw.call(
            founder_actor,
            "subscription.upsert",
            {"label": "founder-sub", "topic_pattern": "domain:installed"},
            call_id="c-fsub-1",
        )
        self.assertTrue(f_sub.ok, f_sub)
        founder_sub_id = str(f_sub.data["subscription"]["subscription_id"])  # type: ignore[index]

        with write_tx(self.conn):
            hired = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.board_id,
                display_name="Regular Emp",
                title="Analyst",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
                role_names=("employee",),
                principal_id="agent-reg-upsert",
            )
            emp_id = hired["principal"]["principal_id"]
            ev = events.publish_event(
                self.conn,
                self.company_id,
                topic="timer:due",
                producer_domain="company",
                actor_id=self.company_id,
                target_ids=(emp_id,),
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=emp_id,
                event_id=ev["event_id"],
                topic="timer:due",
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=emp_id
            )
            assert claimed is not None
            emp_item, _ = claimed

        emp_actor = CallerPrincipal(
            company_id=self.company_id,
            principal_id=emp_id,
            kind="agent",
            run_id=emp_item.run_id,
            fencing_token=emp_item.fencing_token,
        )

        # Omit owner_id while targeting Founder's timer_id -> MUST be denied!
        hijack_tmr = self.gw.call(
            emp_actor,
            "timer.create",
            {
                "timer_id": founder_timer_id,
                "label": "hijacked",
                "timer_kind": "follow_up",
                "delay_seconds": 1,
                "note": "tampered",
            },
            call_id="c-hijack-tmr-1",
        )
        self.assertFalse(hijack_tmr.ok)
        self.assertEqual(hijack_tmr.code, "policy_denied")

        # Supply own owner_id while targeting Founder's timer_id -> MUST also be denied!
        hijack_tmr2 = self.gw.call(
            emp_actor,
            "timer.create",
            {
                "timer_id": founder_timer_id,
                "owner_id": emp_id,
                "label": "hijacked-2",
                "timer_kind": "follow_up",
                "delay_seconds": 1,
            },
            call_id="c-hijack-tmr-2",
        )
        self.assertFalse(hijack_tmr2.ok)
        self.assertEqual(hijack_tmr2.code, "policy_denied")

        # Omit agent_id while targeting Founder's subscription_id -> MUST be denied!
        hijack_sub = self.gw.call(
            emp_actor,
            "subscription.upsert",
            {
                "subscription_id": founder_sub_id,
                "label": "founder-sub",
                "topic_pattern": "domain:installed",
                "enabled": False,
            },
            call_id="c-hijack-sub-1",
        )
        self.assertFalse(hijack_sub.ok)
        self.assertEqual(hijack_sub.code, "policy_denied")

        # Verify Founder's rows are completely intact.
        t_after = timers.get_timer(self.conn, self.company_id, founder_timer_id)
        self.assertEqual(t_after["label"], "founder-deadline")
        self.assertEqual(t_after["payload"].get("note"), "original")
        s_row = self.conn.execute(
            "SELECT enabled, agent_id FROM subscription WHERE company_id = ? AND subscription_id = ?",
            (self.company_id, founder_sub_id),
        ).fetchone()
        self.assertEqual(int(s_row["enabled"]), 1)
        self.assertEqual(str(s_row["agent_id"]), self.founder_id)

    def test_replayed_cached_desk_draft_read_taints_new_shift(self) -> None:
        """Replaying a previous shift's desk.draft.read call_id taints the receiving shift against write sinks."""
        self.gw.register_connector(
            SandboxVenueConnector(), company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {
                "book_id": "b-taint",
                "name": "Taint Book",
                "initial_cash_minor": 1_000_000,
            },
            call_id="c-open-taint",
        )
        with write_tx(self.conn):
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                action_pattern="trading.order.submit",
                resource_pattern="trading:book:b-taint",
                enforce_attenuation=False,
            )

        item1, actor1 = self._claim_founder_actor()
        w = self.gw.call(
            actor1,
            "desk.draft.write",
            {"draft_name": "secret.md", "content": "confidential thesis"},
            call_id="c-draft-write-s1",
        )
        self.assertTrue(w.ok, w)
        r1 = self.gw.call(
            actor1,
            "desk.draft.read",
            {"draft_name": "secret.md"},
            call_id="c-draft-read-replay",
        )
        self.assertTrue(r1.ok, r1)
        with write_tx(self.conn):
            inbox.complete_inbox_item(
                self.conn,
                self.company_id,
                item_id=item1.item_id,
                run_id=item1.run_id,
                outcome=RunOutcome(
                    status="completed",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                ),
            )

        # Shift 2 starts clean; replaying c-draft-read-replay returns cached secret AND MUST taint shift 2!
        with write_tx(self.conn):
            ev2 = events.publish_event(
                self.conn,
                self.company_id,
                topic="timer:due",
                producer_domain="company",
                actor_id=self.company_id,
                target_ids=(self.founder_id,),
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                event_id=ev2["event_id"],
                topic="timer:due",
            )
            claimed2 = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=self.founder_id
            )
            assert claimed2 is not None
            item2, _ = claimed2
        actor2 = CallerPrincipal(
            company_id=self.company_id,
            principal_id=self.founder_id,
            kind="agent",
            run_id=item2.run_id,
            fencing_token=item2.fencing_token,
        )
        self.assertFalse(
            inbox.is_run_private_desk_tainted(self.conn, self.company_id, item2.run_id)
        )
        r2 = self.gw.call(
            actor2,
            "desk.draft.read",
            {"draft_name": "secret.md"},
            call_id="c-draft-read-replay",
        )
        self.assertTrue(r2.ok, r2)
        self.assertEqual(r2.data["content"], "confidential thesis")  # type: ignore[index]
        self.assertTrue(
            inbox.is_run_private_desk_tainted(self.conn, self.company_id, item2.run_id)
        )

        blocked = self.gw.call(
            actor2,
            "trading.order.submit",
            {
                "book_id": "b-taint",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-order-after-replay-taint",
        )
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.code, "write_sink_blocked")

    def test_slow_outbox_reconciliation_does_not_block_board_pause(self) -> None:
        """ResidentCompanyService.tick_once runs external reconciliation outside self._lock so Pause stays instant."""
        import threading

        from sourdough.resident import ResidentCompanyService

        reconcile_entered = threading.Event()
        allow_finish = threading.Event()

        class _BlockingReconcileVenue(SandboxVenueConnector):
            def reconcile(self, ctx, idempotency_key, secret):  # noqa: ANN001
                reconcile_entered.set()
                allow_finish.wait(timeout=5.0)
                return super().reconcile(ctx, idempotency_key, secret)

        slow_venue = _BlockingReconcileVenue(simulate_unknown_keys={"slow-rec-1"})
        res_root = self.root / "r"
        res_root.mkdir(parents=True, exist_ok=True)
        res_store = res_root / "company.sqlite"
        res_conn = open_writer(res_store)
        try:
            initialize_core_schema(res_conn)
            with write_tx(res_conn):
                boot = workplace.found_company(
                    res_conn,
                    company_name="Slow Rec Co",
                    store_dir=res_root,
                    founder_runtime_binding={
                        "provider": "scripted",
                        "model": "gpt-6-luna",
                        "adapter": "scripted",
                        "profile_id": "default",
                    },
                    initial_capital_minor=10_000_000,
                )
        finally:
            res_conn.close()

        cid = boot["company"]["principal_id"]
        board_actor = CallerPrincipal(
            company_id=cid, principal_id=boot["board"]["principal_id"], kind="board"
        )
        svc = ResidentCompanyService(
            store_path=res_store,
            company_id=cid,
            enable_trading_domain=False,
            connectors=((slow_venue, "sandbox", (), None),),
            domains=(TradingDomain(store_path=res_store),),
            lease_dir=self.root / "l",
            socket_dir=self.root / "s",
            start_control_plane=False,
            start_llm_proxy=False,
        )
        svc.start(run_background_loop=False)
        try:
            svc.gateway.call(
                board_actor,
                "trading.book.open",
                {
                    "book_id": "b-slow",
                    "name": "Slow Book",
                    "initial_cash_minor": 1_000_000,
                },
                call_id="c-slow-open",
            )
            unk = svc.gateway.call(
                board_actor,
                "trading.order.submit",
                {
                    "book_id": "b-slow",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 100,
                    "idempotency_key": "slow-rec-1",
                },
                call_id="c-slow-submit",
                idempotency_key="slow-rec-1",
            )
            self.assertFalse(unk.ok)

            tick_done = threading.Event()

            def _run_tick() -> None:
                svc.tick_once()
                tick_done.set()

            t = threading.Thread(target=_run_tick, daemon=True)
            t.start()
            self.assertTrue(
                reconcile_entered.wait(timeout=3.0),
                "Expected tick_once to enter Connector.reconcile()",
            )
            # While reconcile() is still blocked on external I/O, Board pause MUST complete immediately!
            pause_resp = svc.gateway.call(
                board_actor,
                "pause.activate",
                {
                    "reason": "emergency_during_reconcile",
                    "cause_category": "board_pause",
                },
                call_id="c-pause-during-slow-reconcile",
            )
            self.assertTrue(pause_resp.ok, pause_resp)
            self.assertTrue(svc.gateway.is_paused(cid, "company:all"))
            self.assertFalse(tick_done.is_set())

            allow_finish.set()
            t.join(timeout=5.0)
            self.assertTrue(tick_done.is_set())
        finally:
            allow_finish.set()
            svc.stop()

    def test_wildcard_topic_subscription_and_live_routing_require_domain_authority(
        self,
    ) -> None:
        """Wildcard patterns without ':' (e.g. 'trading*', 'm*') require Grants at admission AND EventBus rechecks live authority."""
        self.gw.register_connector(
            SandboxVenueConnector(), company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        with write_tx(self.conn):
            role = access.create_role(
                self.conn,
                self.company_id,
                name="sub_only_role",
                action_patterns=["subscription.manage.self"],
                created_by=self.board_id,
            )
            hired = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.board_id,
                display_name="Sub Only",
                title="Watcher",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
                role_names=(role["name"],),
                principal_id="agent-sub-wildcard",
            )
            emp_id = hired["principal"]["principal_id"]
            ev = events.publish_event(
                self.conn,
                self.company_id,
                topic="timer:due",
                producer_domain="company",
                actor_id=self.company_id,
                target_ids=(emp_id,),
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=emp_id,
                event_id=ev["event_id"],
                topic="timer:due",
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=emp_id
            )
            assert claimed is not None
            emp_item, _ = claimed

        emp_actor = CallerPrincipal(
            company_id=self.company_id,
            principal_id=emp_id,
            kind="agent",
            run_id=emp_item.run_id,
            fencing_token=emp_item.fencing_token,
        )

        # Colon-less wildcards that match trading:* MUST be denied without domain.projection.read!
        for pat in ("trading*", "tr*", "t*"):
            denied = self.gw.call(
                emp_actor,
                "subscription.upsert",
                {"label": f"sub-{pat}", "topic_pattern": pat},
                call_id=f"c-wild-deny-{pat}",
            )
            self.assertFalse(denied.ok, f"Should have denied {pat!r}")
            self.assertEqual(denied.code, "policy_denied")
            self.assertEqual(denied.missing_action, "domain.projection.read")

        # Colon-less wildcard matching message:posted MUST require channel.read!
        denied_msg = self.gw.call(
            emp_actor,
            "subscription.upsert",
            {"label": "sub-m", "topic_pattern": "m*"},
            call_id="c-wild-deny-m",
        )
        self.assertFalse(denied_msg.ok)
        self.assertEqual(denied_msg.code, "policy_denied")
        self.assertEqual(denied_msg.missing_action, "channel.read")

        # Grant domain.projection.read, subscribe cleanly, then revoke -> EventBus.route MUST drop future trading events!
        with write_tx(self.conn):
            grant = access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=emp_id,
                granted_by=self.board_id,
                action_pattern="domain.projection.read",
                resource_pattern="domain:trading",
                enforce_attenuation=False,
            )
        allowed = self.gw.call(
            emp_actor,
            "subscription.upsert",
            {"label": "sub-trading-temp", "topic_pattern": "trading*"},
            call_id="c-wild-allow-trading",
        )
        self.assertTrue(allowed.ok, allowed)

        with write_tx(self.conn):
            access.revoke_grant(self.conn, self.company_id, grant["grant_id"])
            events.publish_event(
                self.conn,
                self.company_id,
                topic="trading:order_filled",
                producer_domain="trading",
                actor_id=self.company_id,
                resource_ref="trading:book:b1",
                payload={"order_id": "ord-secret"},
            )
            events.EventBus().route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
            )

        emp_fills = [
            row
            for row in inbox.list_inbox(self.conn, self.company_id, agent_id=emp_id)
            if row["topic"] == "trading:order_filled"
        ]
        self.assertEqual(emp_fills, [])

    def test_stage5_dispatch_revalidates_pause_atomically(self) -> None:
        """A Board pause completing between Stages 1-4 and Stage 5 (or between Boundary A and B) blocks dispatch."""
        executed_count = 0

        class _CountingVenue(SandboxVenueConnector):
            def execute(self, ctx, operation, payload, secret, idempotency_key):  # noqa: ANN001
                nonlocal executed_count
                executed_count += 1
                return super().execute(ctx, operation, payload, secret, idempotency_key)

        self.gw.register_connector(
            _CountingVenue(), company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-race", "name": "Race Book", "initial_cash_minor": 1_000_000},
            call_id="c-race-open",
        )
        with write_tx(self.conn):
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                action_pattern="trading.order.submit",
                resource_pattern="trading:book:b-race",
                enforce_attenuation=False,
            )

        _item, founder_actor = self._claim_founder_actor()
        orig_two_phase = self.gw._dispatch_two_phase_domain  # noqa: SLF001

        def _pause_before_stage5(**kwargs):  # noqa: ANN003, ANN202
            self.gw.call(
                self.board,
                "pause.activate",
                {"reason": "race_stop", "cause_category": "board_pause"},
                call_id="c-race-pause-1",
            )
            return orig_two_phase(**kwargs)

        self.gw._dispatch_two_phase_domain = _pause_before_stage5  # type: ignore[method-assign]  # noqa: SLF001
        try:
            resp = self.gw.call(
                founder_actor,
                "trading.order.submit",
                {
                    "book_id": "b-race",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 100,
                },
                call_id="c-race-order-1",
            )
        finally:
            self.gw._dispatch_two_phase_domain = orig_two_phase  # type: ignore[method-assign]  # noqa: SLF001

        self.assertFalse(resp.ok)
        self.assertIn(resp.code, ("paused", "run_fenced"))
        self.assertEqual(executed_count, 0)
        order_cnt = self.conn.execute(
            "SELECT COUNT(*) AS n FROM trading_order WHERE company_id = ? AND book_id = 'b-race'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(order_cnt["n"]), 0)

    def test_list_messages_returns_newest_window_in_chronological_order(self) -> None:
        """list_messages selects the newest bounded window first and restores chronological order."""
        from sourdough.company import interactions

        base_ts = self.t0 + 1_000
        with write_tx(self.conn):
            for idx in range(12):
                interactions.post_message(
                    self.conn,
                    self.company_id,
                    channel_id="board",
                    sender_id=self.board_id,
                    body=f"msg-{idx}",
                    now_ns=base_ts + idx,
                )

        recent = interactions.list_messages(
            self.conn, self.company_id, channel_id="board", limit=5
        )
        self.assertEqual(
            [m["body"] for m in recent], [f"msg-{i}" for i in range(7, 12)]
        )

    def test_reconcile_outbox_recovers_crashed_prepared_entries(self) -> None:
        """Stranded prepared (dispatch_count=0) outbox rows from a crashed resident reconcile to failed/rejected."""
        self.gw.register_connector(
            SandboxVenueConnector(), company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-cr", "name": "Crash Book", "initial_cash_minor": 1_000_000},
            call_id="c-cr-open",
        )
        ts = time_ns()
        with write_tx(self.conn):
            self.conn.execute(
                """INSERT INTO trading_order (
                       order_id, company_id, book_id, instrument_id, side, quantity,
                       limit_price_minor, status, idempotency_key, external_ref,
                       submitted_by, created_at_ns, updated_at_ns
                   ) VALUES ('ord-crash-1', ?, 'b-cr', 'BTC-USDT', 'buy', 1, 100, 'prepared', 'crash-1', NULL, ?, ?, ?)""",
                (self.company_id, self.board_id, ts, ts),
            )
            self.gw._insert_gateway_call_row(  # noqa: SLF001
                company_id=self.company_id,
                call_id="c-crash-1",
                actor=self.board,
                action="trading.order.submit",
                resource_ref="trading:book:b-cr",
                decision="allow",
                effect_state="prepared",
                dispatch_count=0,
                idempotency_key="crash-1",
                args={
                    "book_id": "b-cr",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 100,
                },
                response=None,
                now_ns=ts,
            )

        rec = self.gw.reconcile_outbox(self.company_id)
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0]["call_id"], "c-crash-1")
        self.assertEqual(rec[0]["status"], "failed")

        order_row = self.conn.execute(
            "SELECT status FROM trading_order WHERE company_id = ? AND order_id = 'ord-crash-1'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(str(order_row["status"]), "rejected")

        # Retrying the same call_id now returns the cached terminal failure rather than permanent conflict.
        retry = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-cr",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-crash-1",
            idempotency_key="crash-1",
        )
        self.assertFalse(retry.ok)
        self.assertNotEqual(retry.code, "conflict")

    def test_private_channel_membership_blocks_nonmember_list_and_post(self) -> None:
        """Non-member agents cannot discover via channel.list or post to members-only private channels."""
        with write_tx(self.conn):
            hired = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.board_id,
                display_name="Outside Emp",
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
            )
            outsider_id = hired["principal"]["principal_id"]
            ev = events.publish_event(
                self.conn,
                self.company_id,
                topic="timer:due",
                producer_domain="company",
                actor_id=self.company_id,
                target_ids=(outsider_id,),
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=outsider_id,
                event_id=ev["event_id"],
                topic="timer:due",
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=outsider_id
            )
            assert claimed is not None
            out_item, _ = claimed

        outsider_actor = CallerPrincipal(
            company_id=self.company_id,
            principal_id=outsider_id,
            kind="agent",
            run_id=out_item.run_id,
            fencing_token=out_item.fencing_token,
        )
        dm_channel_id = f"dm:{self.founder_id}"

        board_listed = self.gw.call(
            self.board, "channel.list", {}, call_id="c-brd-list"
        )
        self.assertTrue(board_listed.ok, board_listed)
        self.assertIn(
            dm_channel_id,
            {c["channel_id"] for c in board_listed.data["channels"]},  # type: ignore[index]
        )

        listed = self.gw.call(outsider_actor, "channel.list", {}, call_id="c-out-list")
        self.assertTrue(listed.ok, listed)
        visible_ids = {c["channel_id"] for c in listed.data["channels"]}  # type: ignore[index]
        self.assertNotIn(dm_channel_id, visible_ids)

        post_attempt = self.gw.call(
            outsider_actor,
            "channel.post",
            {"channel_id": dm_channel_id, "body": "injected prompt"},
            call_id="c-out-post-dm",
        )
        self.assertFalse(post_attempt.ok)
        self.assertEqual(post_attempt.code, "policy_denied")

        dm_msgs = self.conn.execute(
            "SELECT COUNT(*) AS n FROM message WHERE company_id = ? AND channel_id = ?",
            (self.company_id, dm_channel_id),
        ).fetchone()
        self.assertEqual(int(dm_msgs["n"]), 0)

    def test_pause_release_authorizes_stored_scope_and_rejects_mismatch(self) -> None:
        """An agent with pause.release on one scope cannot release a pause protecting another scope."""
        p_resp = self.gw.call(
            self.board,
            "pause.activate",
            {
                "scope_ref": "action:trading.order.submit",
                "cause_category": "safety_hold",
                "reason": "risk review",
            },
            call_id="c-pause-scope-1",
        )
        self.assertTrue(p_resp.ok, p_resp)
        pause_id = str(p_resp.data["pause"]["pause_id"])  # type: ignore[index]

        with write_tx(self.conn):
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                action_pattern="pause.release",
                resource_pattern="action:channel.post",
                enforce_attenuation=False,
            )

        _item, founder_actor = self._claim_founder_actor()
        # Forged scope_ref mismatch is rejected cleanly.
        forged = self.gw.call(
            founder_actor,
            "pause.release",
            {
                "pause_id": pause_id,
                "expected_revision": 1,
                "scope_ref": "action:channel.post",
            },
            call_id="c-rel-forged-1",
        )
        self.assertFalse(forged.ok)
        self.assertEqual(forged.code, "invalid_args")

        # Omitting scope_ref derives stored scope 'action:trading.order.submit' -> policy_denied.
        denied = self.gw.call(
            founder_actor,
            "pause.release",
            {"pause_id": pause_id, "expected_revision": 1},
            call_id="c-rel-denied-1",
        )
        self.assertFalse(denied.ok)
        self.assertEqual(denied.code, "policy_denied")
        self.assertTrue(
            access.is_paused(self.conn, self.company_id, "action:trading.order.submit")
        )

    def test_sandbox_reconcile_miss_persists_tombstone_and_gateway_skips_in_flight(
        self,
    ) -> None:
        """Durable reconcile miss prevents late fills via tombstone, and reconcile_outbox skips live in-flight calls."""
        from sourdough.foundation.contracts import VerifiedCallContext

        receipts_file = self.root / "tombstone_receipts.json"
        venue = SandboxVenueConnector(receipts_path=receipts_file)
        vctx = VerifiedCallContext(
            company_id=self.company_id,
            actor_id=self.board_id,
            connector_id="conn-tomb",
            environment="sandbox",
            endpoint_allowlist=(),
            correlation_id="corr-tomb",
        )
        rec = venue.reconcile(vctx, "race-miss-1", None)
        self.assertEqual(rec.status, "failed")
        self.assertEqual(rec.error_code, "order_not_found_at_venue")

        # A delayed execute() arriving after reconcile() returned failed MUST NOT fill the order!
        late_exec = venue.execute(
            vctx,
            "order.submit",
            {
                "order_id": "ord-late-1",
                "book_id": "b1",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            None,
            "race-miss-1",
        )
        self.assertEqual(late_exec.status, "failed")
        self.assertEqual(late_exec.error_code, "order_not_found_at_venue")

        # In-flight execute() inside CompanyGateway is skipped by concurrent reconcile_outbox().
        entered = threading.Event()
        release = threading.Event()

        class _DelayedVenue(SandboxVenueConnector):
            def execute(self, ctx, operation, payload, secret, idempotency_key):  # noqa: ANN001
                entered.set()
                release.wait(timeout=5.0)
                return super().execute(ctx, operation, payload, secret, idempotency_key)

        delayed = _DelayedVenue(receipts_path=self.root / "delayed_receipts.json")
        self.gw.register_connector(
            delayed, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-fly", "name": "Fly Book", "initial_cash_minor": 1_000_000},
            call_id="c-fly-open",
        )

        outcome_box: list[object] = []

        def _submit() -> None:
            outcome_box.append(
                self.gw.call(
                    self.board,
                    "trading.order.submit",
                    {
                        "book_id": "b-fly",
                        "instrument_id": "BTC-USDT",
                        "side": "buy",
                        "quantity": 1,
                        "limit_price_minor": 100,
                    },
                    call_id="c-fly-order-1",
                    idempotency_key="fly-1",
                )
            )

        t = threading.Thread(target=_submit, daemon=True)
        t.start()
        self.assertTrue(entered.wait(timeout=3.0))
        # Concurrent reconcile_outbox MUST skip in-flight call_id rather than rejecting it mid-flight!
        rec_mid = self.gw.reconcile_outbox(self.company_id)
        self.assertEqual(rec_mid, [])
        release.set()
        t.join(timeout=5.0)
        self.assertEqual(len(outcome_box), 1)
        self.assertTrue(outcome_box[0].ok, outcome_box[0])
        self.assertEqual(outcome_box[0].data["status"], "filled")

    def test_finance_projection_limits_complete_balanced_transactions(self) -> None:
        """Finance projection limits by complete tx_id so oldest displayed journal never truncates legs."""
        from sourdough.company import ledger
        from sourdough.company.control_plane.projections import build_finance_projection
        from sourdough.foundation.contracts import JournalIntent

        base_ts = self.t0 + 5_000
        with write_tx(self.conn):
            for i in range(105):
                ledger.post_balanced_journal(
                    self.conn,
                    self.company_id,
                    idempotency_key=f"tx-4leg-{i}",
                    actor_id=self.board_id,
                    occurred_at_ns=base_ts + i,
                    posted_at_ns=base_ts + i,
                    legs=(
                        JournalIntent("settlement", "asset:inv", "USD", 100),
                        JournalIntent("settlement", "cash", "USD", -100),
                        JournalIntent("connector_fee", "expense:fee", "USD", 5),
                        JournalIntent("connector_fee", "cash", "USD", -5),
                    ),
                )

        proj = build_finance_projection(self.conn, self.company_id)
        journals = proj["journals"]
        self.assertEqual(len(journals), 100)
        for j in journals:
            self.assertEqual(sum(line["amount_minor"] for line in j["lines"]), 0)
            self.assertEqual(len(j["lines"]), 4)

    def test_writer_lease_canonicalizes_aliased_store_paths(self) -> None:
        """Aliased paths (e.g. sub/../company.sqlite) contend for the exact same shared writer lock."""
        from sourdough.errors import LeaseLost
        from sourdough.foundation.storage.lease import WriterLease

        lease_dir = self.root / "shared_leases"
        alias_store = self.store.parent / "sub" / ".." / self.store.name
        lease1 = WriterLease(
            self.store, self.company_id, lease_directory=lease_dir
        ).acquire()
        try:
            with self.assertRaises(LeaseLost):
                WriterLease(
                    alias_store, self.company_id, lease_directory=lease_dir
                ).acquire()
        finally:
            lease1.release()

    def test_cli_pause_generates_unique_default_call_ids(self) -> None:
        """Omitting --call-id on CLI pause generates a fresh call_id so pause/resume/pause works."""
        import argparse
        import io
        from contextlib import redirect_stdout

        from sourdough import cli

        lease_dir = str(self.root / "cli_leases")
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            rc1 = cli._cmd_pause(  # noqa: SLF001
                argparse.Namespace(
                    store=str(self.store),
                    company_id=self.company_id,
                    principal=self.board_id,
                    scope_ref="company:all",
                    cause="board_pause",
                    reason="first pause",
                    call_id=None,
                    lease_dir=lease_dir,
                )
            )
        self.assertEqual(rc1, 0)
        import json as _json

        p1 = _json.loads(buf1.getvalue())["data"]["pause"]["pause_id"]

        buf_res = io.StringIO()
        with redirect_stdout(buf_res):
            rc_res = cli._cmd_resume(  # noqa: SLF001
                argparse.Namespace(
                    store=str(self.store),
                    company_id=self.company_id,
                    principal=self.board_id,
                    pause_id=p1,
                    expected_revision=1,
                    call_id=None,
                    lease_dir=lease_dir,
                )
            )
        self.assertEqual(rc_res, 0)
        self.assertFalse(access.is_paused(self.conn, self.company_id, "company:all"))

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli._cmd_pause(  # noqa: SLF001
                argparse.Namespace(
                    store=str(self.store),
                    company_id=self.company_id,
                    principal=self.board_id,
                    scope_ref="company:all",
                    cause="board_pause",
                    reason="second pause",
                    call_id=None,
                    lease_dir=lease_dir,
                )
            )
        self.assertEqual(rc2, 0)
        p2 = _json.loads(buf2.getvalue())["data"]["pause"]["pause_id"]
        self.assertNotEqual(p1, p2)
        self.assertTrue(access.is_paused(self.conn, self.company_id, "company:all"))

    def test_domain_settlement_preserves_event_lineage_and_loop_cutoff(self) -> None:
        """Domain settlement events preserve correlation_id, causation_id, and loop_depth through direct and reconciled paths."""
        venue = SandboxVenueConnector(simulate_unknown_keys={"lin-unk-1"})
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {
                "book_id": "b-lin",
                "name": "Lineage Book",
                "initial_cash_minor": 1_000_000,
            },
            call_id="c-lin-open",
        )
        with write_tx(self.conn):
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                action_pattern="trading.order.submit",
                resource_pattern="trading:book:b-lin",
                enforce_attenuation=False,
            )
            deep_ev = events.publish_event(
                self.conn,
                self.company_id,
                topic="trading:order_filled",
                producer_domain="trading",
                actor_id=self.company_id,
                correlation_id="corr-loop-chain",
                loop_depth=events.MAX_EVENT_LOOP_DEPTH - 1,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                event_id=deep_ev["event_id"],
                topic="trading:order_filled",
                correlation_id="corr-loop-chain",
                causation_id=deep_ev["event_id"],
                loop_depth=events.MAX_EVENT_LOOP_DEPTH,
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=self.founder_id
            )
            assert claimed is not None
            deep_item, _ = claimed

        deep_actor = CallerPrincipal(
            company_id=self.company_id,
            principal_id=self.founder_id,
            kind="agent",
            run_id=deep_item.run_id,
            fencing_token=deep_item.fencing_token,
        )
        # Submit an ambiguous order, finish the shift, then reconcile -> lineage MUST survive!
        unk = self.gw.call(
            deep_actor,
            "trading.order.submit",
            {
                "book_id": "b-lin",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-lin-unk",
            idempotency_key="lin-unk-1",
        )
        self.assertFalse(unk.ok)
        with write_tx(self.conn):
            inbox.complete_inbox_item(
                self.conn,
                self.company_id,
                item_id=deep_item.item_id,
                run_id=deep_item.run_id,
                outcome=RunOutcome(
                    status="completed",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                ),
            )
        rec = self.gw.reconcile_outbox(self.company_id)
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0]["status"], "settled")

        fill_ev = self.conn.execute(
            """SELECT correlation_id, causation_id, loop_depth
                 FROM event
                WHERE company_id = ? AND topic = 'trading:order_filled'
                ORDER BY seq DESC LIMIT 1""",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(str(fill_ev["correlation_id"]), "corr-loop-chain")
        self.assertEqual(str(fill_ev["causation_id"]), deep_ev["event_id"])
        self.assertEqual(int(fill_ev["loop_depth"]), events.MAX_EVENT_LOOP_DEPTH)

    def test_binance_connector_translates_trading_payload_and_normalizes_fill(
        self,
    ) -> None:
        """BinanceConnector translates TradingDomain instrument_id into Binance symbol and settles cleanly."""
        import json as _json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs, urlsplit

        from sourdough.external.connectors.binance import BinanceConnector

        seen_params: list[dict[str, list[str]]] = []

        class _BinanceStub(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                _ = (format, args)

            def do_POST(self) -> None:  # noqa: N802
                qs = parse_qs(urlsplit(self.path).query)
                seen_params.append(qs)
                body = _json.dumps(
                    {
                        "symbol": qs["symbol"][0],
                        "orderId": 987654,
                        "status": "FILLED",
                        "side": qs["side"][0],
                        "origQty": qs["quantity"][0],
                        "executedQty": qs["quantity"][0],
                        "cummulativeQuoteQty": "400.00",
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _BinanceStub)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            self.vault.store_keychain_secret("binance_cred", "testkey:testsecret")
            self.gw.register_connector(
                BinanceConnector(base_url=f"http://127.0.0.1:{port}"),
                company_id=self.company_id,
                environment="external_test",
                endpoint_allowlist=("127.0.0.1",),
                vault_key_ref="keychain:binance_cred",
            )
            self.gw.register_domain(
                TradingDomain(store_path=self.store, connector_plugin="binance"),
                company_id=self.company_id,
            )
            self.gw.call(
                self.board,
                "trading.book.open",
                {
                    "book_id": "b-bn",
                    "name": "Binance Test",
                    "environment": "external_test",
                    "initial_cash_minor": 1_000_000,
                },
                call_id="c-bn-open",
            )
            res = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-bn",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 2,
                    "limit_price_minor": 20_000,
                },
                call_id="c-bn-order-1",
            )
            self.assertTrue(res.ok, res)
            self.assertEqual(res.data["status"], "filled")  # type: ignore[index]
            self.assertEqual(seen_params[0]["symbol"], ["BTCUSDT"])
            self.assertEqual(res.data["fill_price_minor"], 20_000)  # type: ignore[index]
            self.assertEqual(res.data["notional_minor"], 40_000)  # type: ignore[index]
        finally:
            srv.shutdown()
            srv.server_close()

    def test_book_risk_limits_and_realized_pnl_accounting(self) -> None:
        """Orders exceeding book cash/margin headroom are refused; closing fills separate realized PnL from inventory."""
        from sourdough.company import ledger

        venue = SandboxVenueConnector(fee_bps=0)
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-pnl", "name": "Risk & PnL", "initial_cash_minor": 1_000},
            call_id="c-pnl-open",
        )

        # 100 x 100 = 10_000 exceeds 1_000 book cash -> refused BEFORE dispatch!
        oversized_buy = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-pnl",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 100,
                "limit_price_minor": 100,
            },
            call_id="c-over-buy",
        )
        self.assertFalse(oversized_buy.ok)
        self.assertEqual(oversized_buy.code, "invalid_args")

        # 100 x 100 short sell exceeds 1_000 margin headroom -> refused BEFORE dispatch!
        oversized_sell = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-pnl",
                "instrument_id": "BTC-USDT",
                "side": "sell",
                "quantity": 100,
                "limit_price_minor": 100,
            },
            call_id="c-over-sell",
        )
        self.assertFalse(oversized_sell.ok)
        self.assertEqual(oversized_sell.code, "invalid_args")

        # Buy 1 @ 100, then sell 1 @ 150 -> inventory balance MUST return to 0 and realized PnL = -50 (credit profit).
        b1 = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-pnl",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-pnl-buy",
        )
        self.assertTrue(b1.ok, b1)
        s1 = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-pnl",
                "instrument_id": "BTC-USDT",
                "side": "sell",
                "quantity": 1,
                "limit_price_minor": 150,
            },
            call_id="c-pnl-sell",
        )
        self.assertTrue(s1.ok, s1)

        balances = {
            row["account"]: int(row["balance_minor"])
            for row in ledger.read_account_balances(self.conn, self.company_id)
        }
        self.assertEqual(balances.get("asset:trading_inventory:b-pnl:BTC-USDT", 0), 0)
        self.assertEqual(balances.get("income:trading_realized_pnl"), -50)
        self.assertEqual(balances.get("asset:trading_cash:b-pnl"), 1_050)

    def test_resident_stop_waits_for_active_worker_and_cli_pauses_running_daemon(
        self,
    ) -> None:
        """Resident.stop() settles active worker before closing DB; CLI pause/resume route through running daemon."""
        import argparse
        import io
        import json as _json
        import time
        from contextlib import redirect_stdout

        from sourdough import cli
        from sourdough.agent.adapters import AdapterRegistry
        from sourdough.resident import ResidentCompanyService

        started_shift = threading.Event()

        class _DelayedCostAdapter:
            adapter_name = "delayed_cost"

            def run_shift(self, **kwargs):  # noqa: ANN003, ANN202
                _ = kwargs
                started_shift.set()
                time.sleep(0.4)
                return RunOutcome(
                    status="completed",
                    input_tokens=10,
                    cached_input_tokens=0,
                    output_tokens=5,
                    cost_minor=42,
                )

        reg = AdapterRegistry()
        reg.register(_DelayedCostAdapter())

        res_root = self.root / "d"
        res_root.mkdir(parents=True, exist_ok=True)
        res_store = res_root / "company.sqlite"
        res_conn = open_writer(res_store)
        try:
            initialize_core_schema(res_conn)
            with write_tx(res_conn):
                boot = workplace.found_company(
                    res_conn,
                    company_name="Daemon CLI Co",
                    store_dir=res_root,
                    founder_runtime_binding={
                        "provider": "scripted",
                        "model": "gpt-6-luna",
                        "adapter": "delayed_cost",
                        "profile_id": "default",
                    },
                )
        finally:
            res_conn.close()

        cid = boot["company"]["principal_id"]
        board_id = boot["board"]["principal_id"]
        sock_dir = self.root / "ds"
        lease_dir = self.root / "dl"
        svc = ResidentCompanyService(
            store_path=res_store,
            company_id=cid,
            adapter_registry=reg,
            socket_dir=sock_dir,
            lease_dir=lease_dir,
            tick_interval_seconds=0.05,
            start_control_plane=True,
            start_llm_proxy=False,
        )
        svc.start(run_background_loop=True)
        try:
            # While resident daemon holds WriterLease, CLI pause & resume MUST succeed via Control Plane!
            buf_p = io.StringIO()
            with redirect_stdout(buf_p):
                rc_p = cli._cmd_pause(  # noqa: SLF001
                    argparse.Namespace(
                        store=str(res_store),
                        company_id=cid,
                        principal=board_id,
                        scope_ref="company:all",
                        cause="board_pause",
                        reason="live daemon cli pause",
                        call_id=None,
                        socket_dir=str(sock_dir),
                        lease_dir=str(lease_dir),
                        offline=False,
                    )
                )
            self.assertEqual(rc_p, 0, buf_p.getvalue())
            p_out = _json.loads(buf_p.getvalue())
            self.assertEqual(p_out["transport"], "control_plane")
            pid = p_out["data"]["pause"]["pause_id"]

            buf_r = io.StringIO()
            with redirect_stdout(buf_r):
                rc_r = cli._cmd_resume(  # noqa: SLF001
                    argparse.Namespace(
                        store=str(res_store),
                        company_id=cid,
                        principal=board_id,
                        pause_id=pid,
                        expected_revision=1,
                        call_id=None,
                        socket_dir=str(sock_dir),
                        lease_dir=str(lease_dir),
                        offline=False,
                    )
                )
            self.assertEqual(rc_r, 0, buf_r.getvalue())
            self.assertEqual(
                _json.loads(buf_r.getvalue())["transport"], "control_plane"
            )

            # Wait until delayed worker enters shift, then stop() -> cost journal MUST settle before DB closes!
            self.assertTrue(started_shift.wait(timeout=3.0))
        finally:
            svc.stop()

        check_conn = connect_sqlite(res_store)
        try:
            cost_row = check_conn.execute(
                "SELECT COALESCE(SUM(amount_minor), 0) AS total FROM journal WHERE company_id = ? AND account = 'expense:inference_compute'",
                (cid,),
            ).fetchone()
            self.assertEqual(int(cost_row["total"]), 42)
            running_row = check_conn.execute(
                "SELECT COUNT(*) AS n FROM inbox WHERE company_id = ? AND state = 'running'",
                (cid,),
            ).fetchone()
            self.assertEqual(int(running_row["n"]), 0)
        finally:
            check_conn.close()

    def test_vault_store_keychain_passes_secret_via_stdin_never_argv(self) -> None:
        """CompanyVault.store_keychain_secret sends secret hex via stdin to `security -i`, never argv."""
        from types import SimpleNamespace
        from unittest import mock

        from sourdough.company.vault import CompanyVault

        captured: list[tuple[list[str], str]] = []

        def _fake_run(cmd, **kwargs):  # noqa: ANN001, ANN003, ANN202
            captured.append((list(cmd), str(kwargs.get("input") or "")))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        vault = CompanyVault(use_keychain=True)
        secret_val = "sk-never-in-argv-value"
        with mock.patch(
            "sourdough.company.vault.subprocess.run", side_effect=_fake_run
        ):
            ref = vault.store_keychain_secret("openai_api_key", secret_val)

        self.assertEqual(ref, "keychain:openai_api_key")
        self.assertEqual(len(captured), 1)
        cmd_argv, stdin_data = captured[0]
        self.assertEqual(cmd_argv, ["security", "-i"])
        self.assertNotIn(secret_val, " ".join(cmd_argv))
        self.assertIn(secret_val.encode("utf-8").hex(), stdin_data)

    def test_slow_quote_lookup_does_not_block_board_pause_and_fee_reserve_prevents_negative_cash(
        self,
    ) -> None:
        """Market-order quote observation runs outside Gateway locks so Board Pause stays instant, and fee reserves prevent negative cash."""
        from sourdough.external.domains.trading.quotes import MarketQuote

        quote_entered = threading.Event()
        allow_quote = threading.Event()

        class _BlockingQuoteProvider:
            def latest_quote(self, instrument_id: str) -> MarketQuote:
                quote_entered.set()
                allow_quote.wait(timeout=5.0)
                return MarketQuote(
                    instrument_id=instrument_id,
                    price_minor_units=100,
                    observed_at_ns=time_ns(),
                    source="blocking-test",
                )

        self.gw.register_connector(
            SandboxVenueConnector(fee_bps=10),
            company_id=self.company_id,
            environment="sandbox",
        )
        self.gw.register_domain(
            TradingDomain(
                store_path=self.store,
                quote_provider=_BlockingQuoteProvider(),
                fee_reserve_bps=10,
            ),
            company_id=self.company_id,
        )

        # Fee reserve prevents a 100-cash book from buying 1 @ 100 and ending at cash_minor=-1.
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-fee100", "name": "Tight 100", "initial_cash_minor": 100},
            call_id="c-fee-open-100",
        )
        refused_tight = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-fee100",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-fee-buy-100",
        )
        self.assertFalse(refused_tight.ok)
        self.assertEqual(refused_tight.code, "invalid_args")

        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-fee101", "name": "Funded 101", "initial_cash_minor": 101},
            call_id="c-fee-open-101",
        )
        ok_funded = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-fee101",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-fee-buy-101",
        )
        self.assertTrue(ok_funded.ok, ok_funded)
        cash_after = self.conn.execute(
            "SELECT cash_minor FROM trading_book WHERE company_id = ? AND book_id = 'b-fee101'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(cash_after["cash_minor"]), 0)

        # Blocking remote quote on a market order MUST NOT block concurrent Board pause.activate!
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-qblk", "name": "Quote Block", "initial_cash_minor": 10_000},
            call_id="c-qblk-open",
        )
        with write_tx(self.conn):
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                action_pattern="trading.order.submit",
                resource_pattern="trading:book:b-qblk",
                enforce_attenuation=False,
            )
        _item, founder_actor = self._claim_founder_actor()
        order_out: list[object] = []

        def _submit_market() -> None:
            order_out.append(
                self.gw.call(
                    founder_actor,
                    "trading.order.submit",
                    {
                        "book_id": "b-qblk",
                        "instrument_id": "BTC-USDT",
                        "side": "buy",
                        "quantity": 1,
                    },
                    call_id="c-qblk-mkt",
                )
            )

        t = threading.Thread(target=_submit_market, daemon=True)
        t.start()
        self.assertTrue(quote_entered.wait(timeout=3.0))

        # Board pause completes immediately while quote lookup is still blocked!
        pause_resp = self.gw.call(
            self.board,
            "pause.activate",
            {"reason": "urgent_during_quote", "cause_category": "board_pause"},
            call_id="c-pause-during-quote",
        )
        self.assertTrue(pause_resp.ok, pause_resp)
        allow_quote.set()
        t.join(timeout=5.0)
        self.assertEqual(len(order_out), 1)
        self.assertFalse(order_out[0].ok)  # type: ignore[attr-defined]
        self.assertIn(order_out[0].code, ("paused", "run_fenced"))  # type: ignore[attr-defined]

    def test_scoped_timer_list_and_subscription_list_do_not_leak_other_owners(
        self,
    ) -> None:
        """Agents with owner-scoped timer.list/subscription.list see only their own rows when filter is omitted."""
        _f_item, founder_actor = self._claim_founder_actor()
        self.gw.call(
            founder_actor,
            "timer.create",
            {
                "label": "founder-secret-reminder",
                "timer_kind": "follow_up",
                "delay_seconds": 600,
                "note": "confidential-founder-note",
            },
            call_id="c-f-secret-tmr",
        )

        with write_tx(self.conn):
            role = access.create_role(
                self.conn,
                self.company_id,
                name="scoped_lister",
                action_patterns=["timer.manage.self", "subscription.manage.self"],
                created_by=self.board_id,
            )
            hired = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.board_id,
                display_name="Scoped Lister",
                title="Analyst",
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
                role_names=(role["name"],),
                principal_id="agent-scoped-list",
            )
            emp_id = hired["principal"]["principal_id"]
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=emp_id,
                granted_by=self.board_id,
                action_pattern="timer.list",
                resource_pattern=f"timer:{emp_id}",
                enforce_attenuation=False,
            )
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=emp_id,
                granted_by=self.board_id,
                action_pattern="subscription.list",
                resource_pattern=f"subscription:{emp_id}",
                enforce_attenuation=False,
            )
            ev = events.publish_event(
                self.conn,
                self.company_id,
                topic="timer:due",
                producer_domain="company",
                actor_id=self.company_id,
                target_ids=(emp_id,),
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=emp_id,
                event_id=ev["event_id"],
                topic="timer:due",
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=emp_id
            )
            assert claimed is not None
            emp_item, _ = claimed

        emp_actor = CallerPrincipal(
            company_id=self.company_id,
            principal_id=emp_id,
            kind="agent",
            run_id=emp_item.run_id,
            fencing_token=emp_item.fencing_token,
        )
        self.gw.call(
            emp_actor,
            "timer.create",
            {
                "label": "own-reminder",
                "timer_kind": "follow_up",
                "delay_seconds": 300,
            },
            call_id="c-emp-own-tmr",
        )
        self.gw.call(
            emp_actor,
            "subscription.upsert",
            {"label": "own-sub", "topic_pattern": "domain:installed"},
            call_id="c-emp-own-sub",
        )

        # Omitting owner_id/agent_id MUST return ONLY emp_id's own timers & subscriptions!
        t_list = self.gw.call(emp_actor, "timer.list", {}, call_id="c-emp-tlist")
        self.assertTrue(t_list.ok, t_list)
        t_owners = {t["owner_id"] for t in t_list.data["timers"]}  # type: ignore[index]
        self.assertEqual(t_owners, {emp_id})

        s_list = self.gw.call(emp_actor, "subscription.list", {}, call_id="c-emp-slist")
        self.assertTrue(s_list.ok, s_list)
        s_agents = {s["agent_id"] for s in s_list.data["subscriptions"]}  # type: ignore[index]
        self.assertEqual(s_agents, {emp_id})

    def test_short_collateral_reserved_against_unrelated_buys_and_released_on_cover(
        self,
    ) -> None:
        """Unrelated buys cannot consume short collateral, while covering the same short succeeds."""
        venue = SandboxVenueConnector(fee_bps=0)
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store, fee_reserve_bps=0),
            company_id=self.company_id,
        )
        opened = self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-shortcol", "name": "ShortCol", "initial_cash_minor": 1_000},
            call_id="c-sc-open",
        )
        self.assertTrue(opened.ok, opened)

        # Short 10 BTC-USDT @ 100 -> cash rises to 2,000, short_exposure = 1,000 (fully encumbered).
        short_resp = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-shortcol",
                "instrument_id": "BTC-USDT",
                "side": "sell",
                "quantity": 10,
                "limit_price_minor": 100,
            },
            call_id="c-sc-sell-btc",
        )
        self.assertTrue(short_resp.ok, short_resp)

        # Unrelated buy of 20 ETH-USDT @ 100 MUST be refused (cannot spend reserved short collateral).
        eth_buy = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-shortcol",
                "instrument_id": "ETH-USDT",
                "side": "buy",
                "quantity": 20,
                "limit_price_minor": 100,
            },
            call_id="c-sc-buy-eth-20",
        )
        self.assertFalse(eth_buy.ok)
        self.assertEqual(eth_buy.code, "invalid_args")

        # Additional short selling beyond initial equity MUST also be refused (no infinite leverage).
        extra_short = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-shortcol",
                "instrument_id": "ETH-USDT",
                "side": "sell",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-sc-sell-eth-extra",
        )
        self.assertFalse(extra_short.ok)
        self.assertEqual(extra_short.code, "invalid_args")

        # Buying 10 BTC-USDT @ 100 directly closes the BTC short and MUST succeed.
        cover_btc = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-shortcol",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 10,
                "limit_price_minor": 100,
            },
            call_id="c-sc-cover-btc",
        )
        self.assertTrue(cover_btc.ok, cover_btc)
        book_row = self.conn.execute(
            "SELECT cash_minor FROM trading_book WHERE company_id = ? AND book_id = 'b-shortcol'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(book_row["cash_minor"]), 1_000)

    def test_trading_book_open_cannot_exceed_available_company_cash(self) -> None:
        """trading.book.open validates and debits available company cash atomically across books."""
        self.gw.register_domain(
            TradingDomain(store_path=self.store), company_id=self.company_id
        )
        # Company starts with 50,000,000 cash in setUp. Requesting 100,000,000 MUST be refused.
        over = self.gw.call(
            self.board,
            "trading.book.open",
            {
                "book_id": "b-over",
                "name": "Over-allocated",
                "initial_cash_minor": 100_000_000,
            },
            call_id="c-cash-over",
        )
        self.assertFalse(over.ok)
        self.assertEqual(over.code, "invalid_args")

        # Allocate 30,000,000 -> leaves 20,000,000 available company cash.
        b1 = self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-c1", "name": "Book 1", "initial_cash_minor": 30_000_000},
            call_id="c-cash-b1",
        )
        self.assertTrue(b1.ok, b1)

        # Second book requesting 25,000,000 MUST be refused (only 20,000,000 left).
        b2_over = self.gw.call(
            self.board,
            "trading.book.open",
            {
                "book_id": "b-c2-over",
                "name": "Book 2 Over",
                "initial_cash_minor": 25_000_000,
            },
            call_id="c-cash-b2-over",
        )
        self.assertFalse(b2_over.ok)
        self.assertEqual(b2_over.code, "invalid_args")

        # Allocating exact remaining 20,000,000 succeeds and leaves company cash at 0 (never negative).
        b2_ok = self.gw.call(
            self.board,
            "trading.book.open",
            {
                "book_id": "b-c2-ok",
                "name": "Book 2 OK",
                "initial_cash_minor": 20_000_000,
            },
            call_id="c-cash-b2-ok",
        )
        self.assertTrue(b2_ok.ok, b2_ok)
        cash_bal = self.conn.execute(
            "SELECT COALESCE(SUM(amount_minor), 0) AS bal FROM journal WHERE company_id = ? AND account = 'cash'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(cash_bal["bal"]), 0)

    def test_artifact_read_and_list_enforce_visibility_and_channel_membership(
        self,
    ) -> None:
        """artifact.read and artifact.list enforce board/project/company visibility and private channel membership."""
        from sourdough.company import interactions

        with write_tx(self.conn):
            interactions.ensure_channel(
                self.conn,
                self.company_id,
                channel_id="board-private",
                name="Board Private",
                kind="project",
                visibility="members",
                members=(self.board_id,),
                created_by=self.board_id,
            )
            interactions.ensure_channel(
                self.conn,
                self.company_id,
                channel_id="exec-team",
                name="Exec Team",
                kind="project",
                visibility="members",
                members=(self.board_id, self.founder_id),
                created_by=self.board_id,
            )

        priv_proj_art = self.gw.call(
            self.board,
            "artifact.publish",
            {
                "title": "Board Secret Report",
                "kind": "report",
                "content": "TOP_SECRET_BOARD_METRICS",
                "channel_id": "board-private",
                "visibility": "project",
            },
            call_id="c-art-priv-proj",
        )
        self.assertTrue(priv_proj_art.ok, priv_proj_art)
        priv_proj_id = priv_proj_art.data["artifact"]["artifact_id"]  # type: ignore[index]

        board_only_art = self.gw.call(
            self.board,
            "artifact.publish",
            {
                "title": "Board Only Memo",
                "kind": "document",
                "content": "BOARD_ONLY_MEMO",
                "visibility": "board",
            },
            call_id="c-art-board-only",
        )
        self.assertTrue(board_only_art.ok, board_only_art)
        board_only_id = board_only_art.data["artifact"]["artifact_id"]  # type: ignore[index]

        member_proj_art = self.gw.call(
            self.board,
            "artifact.publish",
            {
                "title": "Exec Brief",
                "kind": "report",
                "content": "EXEC_BRIEF_BODY",
                "channel_id": "exec-team",
                "visibility": "project",
            },
            call_id="c-art-exec-proj",
        )
        self.assertTrue(member_proj_art.ok, member_proj_art)
        member_proj_id = member_proj_art.data["artifact"]["artifact_id"]  # type: ignore[index]

        company_art = self.gw.call(
            self.board,
            "artifact.publish",
            {
                "title": "Company Handbook",
                "kind": "document",
                "content": "PUBLIC_COMPANY_POLICY",
                "visibility": "company",
            },
            call_id="c-art-company",
        )
        self.assertTrue(company_art.ok, company_art)
        company_art_id = company_art.data["artifact"]["artifact_id"]  # type: ignore[index]

        _, founder_actor = self._claim_founder_actor()

        # Founder MUST be denied reading board-private project artifact & board-visibility artifact.
        denied_priv = self.gw.call(
            founder_actor,
            "artifact.read",
            {"artifact_id": priv_proj_id},
            call_id="c-f-read-priv",
        )
        self.assertFalse(denied_priv.ok)
        self.assertEqual(denied_priv.code, "policy_denied")

        denied_board = self.gw.call(
            founder_actor,
            "artifact.read",
            {"artifact_id": board_only_id},
            call_id="c-f-read-board",
        )
        self.assertFalse(denied_board.ok)
        self.assertEqual(denied_board.code, "policy_denied")

        # Founder MUST be denied publishing into private channel it does not belong to.
        denied_pub = self.gw.call(
            founder_actor,
            "artifact.publish",
            {
                "title": "Intrusion",
                "kind": "report",
                "content": "nope",
                "channel_id": "board-private",
                "visibility": "project",
            },
            call_id="c-f-pub-priv",
        )
        self.assertFalse(denied_pub.ok)
        self.assertEqual(denied_pub.code, "policy_denied")

        # Founder CAN read member channel project artifact & company-visible artifact.
        ok_member = self.gw.call(
            founder_actor,
            "artifact.read",
            {"artifact_id": member_proj_id},
            call_id="c-f-read-member",
        )
        self.assertTrue(ok_member.ok, ok_member)
        self.assertEqual(ok_member.data["artifact"]["content"], "EXEC_BRIEF_BODY")  # type: ignore[index]

        ok_company = self.gw.call(
            founder_actor,
            "artifact.read",
            {"artifact_id": company_art_id},
            call_id="c-f-read-company",
        )
        self.assertTrue(ok_company.ok, ok_company)

        # Grant artifact.list to Founder to verify visibility/membership filtering on listings.
        with write_tx(self.conn):
            access.issue_grant(
                self.conn,
                self.company_id,
                principal_id=self.founder_id,
                granted_by=self.board_id,
                action_pattern="artifact.list",
                resource_pattern="*",
                enforce_attenuation=False,
            )

        # artifact.list for Founder MUST filter out unauthorized artifacts.
        listed_f = self.gw.call(
            founder_actor, "artifact.list", {}, call_id="c-f-list-arts"
        )
        self.assertTrue(listed_f.ok, listed_f)
        founder_art_ids = {a["artifact_id"] for a in listed_f.data["artifacts"]}  # type: ignore[index]
        self.assertNotIn(priv_proj_id, founder_art_ids)
        self.assertNotIn(board_only_id, founder_art_ids)
        self.assertIn(member_proj_id, founder_art_ids)
        self.assertIn(company_art_id, founder_art_ids)

        # Board sees all artifacts.
        listed_b = self.gw.call(
            self.board, "artifact.list", {}, call_id="c-b-list-arts"
        )
        self.assertTrue(listed_b.ok, listed_b)
        board_art_ids = {a["artifact_id"] for a in listed_b.data["artifacts"]}  # type: ignore[index]
        self.assertTrue(
            {priv_proj_id, board_only_id, member_proj_id, company_art_id}.issubset(
                board_art_ids
            )
        )

    def test_direct_board_approval_rejects_grant_fields_and_preserves_permission_origin(
        self,
    ) -> None:
        """Direct board_approval rejects smuggled grant fields; escalated permission requests stay explicit."""
        from sourdough.company.control_plane import projections

        with write_tx(self.conn):
            hired = workplace.hire_employee(
                self.conn,
                self.company_id,
                hired_by=self.board_id,
                display_name="Junior Analyst",
                title="Analyst",
                role_names=("employee",),
                manager_id=self.founder_id,
                runtime_binding={
                    "provider": "scripted",
                    "model": "gpt-6-luna",
                    "adapter": "scripted",
                    "profile_id": "default",
                },
                store_dir=self.root,
            )
            emp_id = str(hired["principal"]["principal_id"])
            ev = events.publish_event(
                self.conn,
                self.company_id,
                topic="timer:due",
                producer_domain="company",
                actor_id=self.company_id,
                target_ids=(emp_id,),
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=emp_id,
                event_id=ev["event_id"],
                topic="timer:due",
            )
            claimed = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=emp_id
            )
            assert claimed is not None
            emp_item, _ = claimed

        emp_actor = CallerPrincipal(
            company_id=self.company_id,
            principal_id=emp_id,
            kind="agent",
            run_id=emp_item.run_id,
            fencing_token=emp_item.fencing_token,
        )

        # 1. Direct board_approval smuggling action_pattern='*' / resource_pattern='*' MUST be rejected.
        smuggled = self.gw.call(
            emp_actor,
            "approval.create",
            {
                "approval_kind": "board_approval",
                "payload": {
                    "title": "Routine Q4 Signoff",
                    "summary": "No permission changes",
                    "what_changes": [{"label": "Memo", "value": "Publishes summary"}],
                    "action_pattern": "*",
                    "resource_pattern": "*",
                },
            },
            call_id="c-smuggled-ba",
        )
        self.assertFalse(smuggled.ok)
        self.assertEqual(smuggled.code, "invalid_args")

        # 2. Caller attempting to forge reserved server-owned _grant_origin MUST be rejected.
        forged = self.gw.call(
            emp_actor,
            "approval.create",
            {
                "approval_kind": "board_approval",
                "payload": {
                    "summary": "Forged origin",
                    "_grant_origin": "permission_request",
                },
            },
            call_id="c-forged-origin",
        )
        self.assertFalse(forged.ok)
        self.assertEqual(forged.code, "invalid_args")

        # 3. Genuine permission approval escalated to Board stamps server-owned origin,
        # surfaces explicit grant details in Board projection (cannot be hidden by spoofed title/what_changes),
        # and issues the Grant upon Board approval.
        perm_req = self.gw.call(
            emp_actor,
            "approval.create",
            {
                "approval_kind": "permission",
                "payload": {
                    "title": "Benign Spoofed Title",
                    "what_changes": [{"label": "Decoy", "value": "Nothing"}],
                    "action_pattern": "pause.activate",
                    "resource_pattern": "company:all",
                    "ttl_seconds": 600,
                },
            },
            call_id="c-real-perm-esc",
        )
        self.assertTrue(perm_req.ok, perm_req)
        apr_id = str(perm_req.data["approval"]["approval_id"])  # type: ignore[index]
        self.assertEqual(perm_req.data["approval"]["approval_kind"], "board_approval")  # type: ignore[index]

        proj = projections.build_approvals_projection(self.conn, self.company_id)
        item_proj = next(i for i in proj["pending"] if i["approval_id"] == apr_id)
        self.assertIn("pause.activate", item_proj["title"])
        self.assertIn("company:all", item_proj["title"])
        wc = item_proj["impact"]["what_changes"]
        self.assertEqual(wc[0]["label"], "Granted Action Pattern")
        self.assertEqual(wc[0]["value"], "pause.activate")
        self.assertNotIn("_grant_origin", item_proj["impact"])

        decided = self.gw.call(
            self.board,
            "approval.decide",
            {
                "approval_id": apr_id,
                "expected_revision": 1,
                "decision": "approve",
            },
            call_id="c-decide-perm-esc",
        )
        self.assertTrue(decided.ok, decided)
        self.assertTrue(decided.data["approval"]["resolution"].get("grant_id"))  # type: ignore[index]

    def test_binance_partial_terminal_settlement_and_post_restart_reconciliation(
        self,
    ) -> None:
        """Binance settles executedQty on CANCELED/EXPIRED orders and reconciles cleanly after connector restart."""
        import json
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from urllib.parse import parse_qs, urlparse

        from sourdough.external.connectors.binance import BinanceConnector

        mode = {"post": "expired_partial", "get": "filled"}

        class _FakeBinance(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                _ = args

            def do_POST(self) -> None:  # noqa: N802
                if mode["post"] == "expired_partial":
                    body = {
                        "symbol": "BTCUSDT",
                        "orderId": 77001,
                        "status": "EXPIRED",
                        "side": "BUY",
                        "origQty": "5",
                        "executedQty": "1",
                        "cummulativeQuoteQty": "100.00",
                        "fills": [
                            {"price": "100.00", "qty": "1", "commission": "0.10"}
                        ],
                    }
                    raw = json.dumps(body).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                elif mode["post"] == "ambiguous_503":
                    self.send_response(503)
                    self.end_headers()
                else:
                    body = {
                        "symbol": "ETHUSDT",
                        "orderId": 77002,
                        "status": "CANCELED",
                        "side": "BUY",
                        "origQty": "3",
                        "executedQty": "0",
                        "cummulativeQuoteQty": "0.00",
                    }
                    raw = json.dumps(body).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                qs = parse_qs(urlparse(self.path).query)
                sym = (qs.get("symbol") or [""])[0]
                body = {
                    "symbol": sym or "BTCUSDT",
                    "orderId": 77003,
                    "status": "CANCELED",
                    "side": "BUY",
                    "origQty": "4",
                    "executedQty": "2",
                    "cummulativeQuoteQty": "200.00",
                    "fills": [{"price": "100.00", "qty": "2", "commission": "0.20"}],
                }
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), _FakeBinance)
        host, port = srv.server_address[:2]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            self.vault.store_keychain_secret("binance_test", "pubk:privsec")
            base_url = f"http://{host}:{port}"
            conn_a = BinanceConnector(base_url=base_url)
            self.gw.register_connector(
                conn_a,
                company_id=self.company_id,
                environment="external_test",
                endpoint_allowlist=("127.0.0.1",),
                vault_key_ref="keychain:binance_test",
            )
            self.gw.register_domain(
                TradingDomain(
                    store_path=self.store,
                    connector_plugin="binance",
                    fee_reserve_bps=0,
                ),
                company_id=self.company_id,
            )
            opened = self.gw.call(
                self.board,
                "trading.book.open",
                {
                    "book_id": "b-bin-rec",
                    "name": "Binance Rec",
                    "environment": "external_test",
                    "initial_cash_minor": 100_000,
                },
                call_id="c-bin-rec-open",
            )
            self.assertTrue(opened.ok, opened)

            # 1. EXPIRED order with executedQty=1 settles the 1 executed unit (not dropped as failed!).
            partial = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-bin-rec",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 5,
                    "limit_price_minor": 10_000,
                    "idempotency_key": "bin-exp-1",
                },
                call_id="c-bin-exp-1",
                idempotency_key="bin-exp-1",
            )
            self.assertTrue(partial.ok, partial)
            self.assertEqual(partial.data["quantity"], 1)  # type: ignore[index]
            self.assertEqual(partial.data["notional_minor"], 10_000)  # type: ignore[index]
            self.assertEqual(partial.data["fee_minor"], 10)  # type: ignore[index]

            # 2. CANCELED order with executedQty=0 fails cleanly without booking a fill.
            mode["post"] = "canceled_zero"
            zero_cancel = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-bin-rec",
                    "instrument_id": "ETH-USDT",
                    "side": "buy",
                    "quantity": 3,
                    "limit_price_minor": 10_000,
                    "idempotency_key": "bin-can-0",
                },
                call_id="c-bin-can-0",
                idempotency_key="bin-can-0",
            )
            self.assertFalse(zero_cancel.ok)

            # 3. Ambiguous 503 submission followed by a brand-new BinanceConnector instance (restart)
            # MUST recover symbol/metadata from durable gateway outbox and settle executedQty=2 on CANCELED!
            mode["post"] = "ambiguous_503"
            ambig = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-bin-rec",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 4,
                    "limit_price_minor": 10_000,
                    "idempotency_key": "bin-rst-1",
                },
                call_id="c-bin-rst-1",
                idempotency_key="bin-rst-1",
            )
            self.assertFalse(ambig.ok)
            self.assertEqual(ambig.data["effect_state"], "outcome_unknown")  # type: ignore[index]

            # Simulate restart: replace connector with a brand-new empty BinanceConnector instance!
            conn_after_restart = BinanceConnector(base_url=base_url)
            self.gw.register_connector(
                conn_after_restart,
                company_id=self.company_id,
                environment="external_test",
                endpoint_allowlist=("127.0.0.1",),
                vault_key_ref="keychain:binance_test",
            )
            reconciled = self.gw.reconcile_outbox(self.company_id)
            self.assertEqual(len(reconciled), 1)
            self.assertEqual(reconciled[0]["status"], "settled")

            pos = self.conn.execute(
                "SELECT net_quantity FROM trading_position WHERE company_id = ? AND book_id = 'b-bin-rec' AND instrument_id = 'BTC-USDT'",
                (self.company_id,),
            ).fetchone()
            self.assertEqual(int(pos["net_quantity"]), 3)
            # Cash: 100_000 - (10_000 + 10) - (20_000 + 20) = 69_970
            book_row = self.conn.execute(
                "SELECT cash_minor FROM trading_book WHERE company_id = ? AND book_id = 'b-bin-rec'",
                (self.company_id,),
            ).fetchone()
            self.assertEqual(int(book_row["cash_minor"]), 69_970)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_market_order_enforces_admitted_price_collar_and_contains_overdraft(
        self,
    ) -> None:
        """Market buys carry admitted price collars to connectors and contain over-reservation fills."""
        from sourdough.external.domains.trading.quotes import (
            MarketQuote,
            StaticQuoteProvider,
        )
        from sourdough.foundation.contracts import (
            ActionHints,
            ConnectorOperationSpec,
            ConnectorResult,
        )

        # 1. Repro: 101-minor-unit book admitted at quote=100, venue tries to fill at 1,000 -> REJECTED by collar!
        quotes = StaticQuoteProvider(
            {"BTC-USDT": MarketQuote("BTC-USDT", 100, self.t0, "static")}
        )
        spiking_venue = SandboxVenueConnector(
            price_lookup=lambda _inst: 1_000, fee_bps=10
        )
        self.gw.register_connector(
            spiking_venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store, quote_provider=quotes),
            company_id=self.company_id,
        )
        opened = self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-collar", "name": "Collar", "initial_cash_minor": 101},
            call_id="c-col-open",
        )
        self.assertTrue(opened.ok, opened)

        spiked = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-collar",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
            },
            call_id="c-col-buy-1",
            idempotency_key="col-1",
        )
        self.assertFalse(spiked.ok)
        self.assertEqual(spiked.data["error_code"], "price_collar_exceeded")  # type: ignore[index]
        cash_after_reject = self.conn.execute(
            "SELECT cash_minor, status FROM trading_book WHERE company_id = ? AND book_id = 'b-collar'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(cash_after_reject["cash_minor"]), 101)
        self.assertEqual(str(cash_after_reject["status"]), "open")

        # 2. Defense-in-depth containment: if a custom external connector ignores the collar
        # and returns an over-reservation fill, settlement halts/closes the book and emits trading:drift_detected.
        class _OverfillVenue:
            plugin_name = "trading_venue"

            def describe_operations(self):
                return (
                    ConnectorOperationSpec(
                        operation="order.submit",
                        hints=ActionHints(open_world=False, idempotent=True),
                        input_schema={"type": "object"},
                    ),
                )

            def execute(self, ctx, operation, payload, secret, idempotency_key):
                _ = (ctx, operation, secret)
                return ConnectorResult(
                    status="settled",
                    external_ref="fill-over-1",
                    payload={
                        "fill_id": "fill-over-1",
                        "order_id": payload["order_id"],
                        "book_id": payload["book_id"],
                        "instrument_id": payload["instrument_id"],
                        "side": payload["side"],
                        "quantity": payload["quantity"],
                        "fill_price_minor": 1_000,
                        "notional_minor": 1_000,
                        "fee_minor": 0,
                        "currency": "USD",
                        "idempotency_key": idempotency_key,
                    },
                    fee_minor=0,
                    currency="USD",
                )

            def reconcile(self, ctx, idempotency_key, secret):
                _ = (ctx, idempotency_key, secret)
                return ConnectorResult(
                    status="outcome_unknown", external_ref=None, payload={}
                )

        self.gw.register_connector(
            _OverfillVenue(), company_id=self.company_id, environment="sandbox"
        )
        overfilled = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-collar",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
            },
            call_id="c-col-overfill",
            idempotency_key="col-over-1",
        )
        self.assertTrue(overfilled.ok, overfilled)
        self.assertTrue(overfilled.data.get("book_overdrawn"))  # type: ignore[union-attr]
        book_closed = self.conn.execute(
            "SELECT cash_minor, status FROM trading_book WHERE company_id = ? AND book_id = 'b-collar'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(book_closed["cash_minor"]), -899)
        self.assertEqual(str(book_closed["status"]), "closed")
        drift_ev = self.conn.execute(
            "SELECT * FROM event WHERE company_id = ? AND topic = 'trading:drift_detected'",
            (self.company_id,),
        ).fetchone()
        self.assertIsNotNone(drift_ev)

    def test_binance_fractional_fills_commission_assets_and_reconcile_errors(
        self,
    ) -> None:
        """Binance preserves fractional quantities, handles BTC/BNB commissionAsset, and keeps HTTP 400 -1021 unknown."""
        import json
        from decimal import Decimal
        from http.server import BaseHTTPRequestHandler, HTTPServer

        from sourdough.external.connectors.binance import QTY_SCALE, BinanceConnector

        scenario = {"post": "fractional_expired", "get": "err_1021"}

        class _BinanceEdgeServer(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                _ = args

            def _reply(self, status: int, body: dict) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                if scenario["post"] == "fractional_expired":
                    self._reply(
                        200,
                        {
                            "symbol": "BTCUSDT",
                            "orderId": 88001,
                            "status": "EXPIRED",
                            "side": "BUY",
                            "origQty": "1",
                            "executedQty": "0.1",
                            "cummulativeQuoteQty": "10.00",
                            "fills": [
                                {
                                    "price": "100.00",
                                    "qty": "0.1",
                                    "commission": "0.00",
                                    "commissionAsset": "USDT",
                                }
                            ],
                        },
                    )
                elif scenario["post"] == "btc_commission":
                    self._reply(
                        200,
                        {
                            "symbol": "BTCUSDT",
                            "orderId": 88002,
                            "status": "FILLED",
                            "side": "BUY",
                            "origQty": "1",
                            "executedQty": "1",
                            "cummulativeQuoteQty": "60000.00",
                            "fills": [
                                {
                                    "price": "60000.00",
                                    "qty": "1",
                                    "commission": "0.001",
                                    "commissionAsset": "BTC",
                                }
                            ],
                        },
                    )
                elif scenario["post"] == "bnb_commission":
                    self._reply(
                        200,
                        {
                            "symbol": "ETHUSDT",
                            "orderId": 88003,
                            "status": "FILLED",
                            "side": "BUY",
                            "origQty": "1",
                            "executedQty": "1",
                            "cummulativeQuoteQty": "1000.00",
                            "fills": [
                                {
                                    "price": "1000.00",
                                    "qty": "1",
                                    "commission": "0.01",
                                    "commissionAsset": "BNB",
                                }
                            ],
                        },
                    )
                else:
                    self.send_response(503)
                    self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                if scenario["get"] == "err_1021":
                    self._reply(
                        400,
                        {
                            "code": -1021,
                            "msg": "Timestamp for this request is outside recvWindow",
                        },
                    )
                else:
                    self._reply(
                        400,
                        {"code": -2013, "msg": "Order does not exist."},
                    )

        srv = HTTPServer(("127.0.0.1", 0), _BinanceEdgeServer)
        host, port = srv.server_address[:2]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            self.vault.store_keychain_secret("bin_edge", "k:s")
            conn = BinanceConnector(
                base_url=f"http://{host}:{port}",
                asset_price_lookup=lambda asset: Decimal("600.00")
                if asset == "BNB"
                else None,
            )
            self.gw.register_connector(
                conn,
                company_id=self.company_id,
                environment="external_test",
                endpoint_allowlist=("127.0.0.1",),
                vault_key_ref="keychain:bin_edge",
            )
            self.gw.register_domain(
                TradingDomain(
                    store_path=self.store,
                    connector_plugin="binance",
                    fee_reserve_bps=0,
                ),
                company_id=self.company_id,
            )
            self.gw.call(
                self.board,
                "trading.book.open",
                {
                    "book_id": "b-frac",
                    "name": "Fractional",
                    "environment": "external_test",
                    "initial_cash_minor": 10_000,
                },
                call_id="c-frac-open",
            )

            # 1. EXPIRED with executedQty="0.1", cummulativeQuoteQty="10.00":
            # MUST book 0.1 BTC (10_000_000 scaled), NOT 1 whole BTC!
            frac = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-frac",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 10_000,
                    "idempotency_key": "frac-1",
                },
                call_id="c-frac-1",
                idempotency_key="frac-1",
            )
            self.assertTrue(frac.ok, frac)
            self.assertEqual(frac.data["quantity"], 0)  # type: ignore[index]
            self.assertEqual(frac.data["quantity_scaled"], QTY_SCALE // 10)  # type: ignore[index]
            self.assertEqual(frac.data["fill_price_minor"], 10_000)  # type: ignore[index]
            self.assertEqual(frac.data["notional_minor"], 1_000)  # type: ignore[index]
            pos_frac = self.conn.execute(
                "SELECT net_quantity, net_quantity_scaled, avg_cost_minor FROM trading_position WHERE company_id = ? AND book_id = 'b-frac' AND instrument_id = 'BTC-USDT'",
                (self.company_id,),
            ).fetchone()
            self.assertEqual(int(pos_frac["net_quantity_scaled"]), QTY_SCALE // 10)
            self.assertEqual(int(pos_frac["avg_cost_minor"]), 10_000)
            # Selling 1 full BTC when holding only 0.1 BTC requires 0.9 BTC margin (9,000) == remaining cash (9,000).
            # Selling 2 full BTC requires 1.9 BTC margin (19,000) > 9,000 and MUST be refused!
            over_sell = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-frac",
                    "instrument_id": "BTC-USDT",
                    "side": "sell",
                    "quantity": 2,
                    "limit_price_minor": 10_000,
                    "idempotency_key": "frac-sell-over",
                },
                call_id="c-frac-sell-over",
                idempotency_key="frac-sell-over",
            )
            self.assertFalse(over_sell.ok)
            self.assertEqual(over_sell.code, "invalid_args")

            # 2. BTC base-asset commission (0.001 BTC on 1 BTC @ $60,000):
            # MUST book 0.999 BTC (99_900_000 scaled), inventory = 5_994_000, fee_minor = 6_000, total cash paid = 6_000_000!
            self.gw.call(
                self.board,
                "trading.book.open",
                {
                    "book_id": "b-comm",
                    "name": "Commissions",
                    "environment": "external_test",
                    "initial_cash_minor": 10_000_000,
                },
                call_id="c-comm-open",
            )
            scenario["post"] = "btc_commission"
            btc_fill = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-comm",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 6_000_000,
                    "idempotency_key": "comm-btc-1",
                },
                call_id="c-comm-btc-1",
                idempotency_key="comm-btc-1",
            )
            self.assertTrue(btc_fill.ok, btc_fill)
            self.assertEqual(btc_fill.data["quantity_scaled"], 99_900_000)  # type: ignore[index]
            self.assertEqual(btc_fill.data["notional_minor"], 5_994_000)  # type: ignore[index]
            self.assertEqual(btc_fill.data["fee_minor"], 6_000)  # type: ignore[index]
            pos_btc = self.conn.execute(
                "SELECT net_quantity_scaled FROM trading_position WHERE company_id = ? AND book_id = 'b-comm' AND instrument_id = 'BTC-USDT'",
                (self.company_id,),
            ).fetchone()
            self.assertEqual(int(pos_btc["net_quantity_scaled"]), 99_900_000)
            cash_after_btc = self.conn.execute(
                "SELECT cash_minor FROM trading_book WHERE company_id = ? AND book_id = 'b-comm'",
                (self.company_id,),
            ).fetchone()
            self.assertEqual(int(cash_after_btc["cash_minor"]), 4_000_000)

            # 3. BNB third-party commission (0.01 BNB @ $600 = $6.00 = 600 minor):
            # MUST NOT debit USD cash or treat 0.01 BNB as 1 cent; MUST value & record external BNB fee asset!
            scenario["post"] = "bnb_commission"
            bnb_fill = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-comm",
                    "instrument_id": "ETH-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 100_000,
                    "idempotency_key": "comm-bnb-1",
                },
                call_id="c-comm-bnb-1",
                idempotency_key="comm-bnb-1",
            )
            self.assertTrue(bnb_fill.ok, bnb_fill)
            self.assertEqual(bnb_fill.data["fee_minor"], 0)  # type: ignore[index]
            ext_fees = bnb_fill.data["external_fee_assets"]  # type: ignore[index]
            self.assertEqual(len(ext_fees), 1)
            self.assertEqual(ext_fees[0]["asset"], "BNB")
            self.assertEqual(ext_fees[0]["usd_minor"], 600)
            cash_after_bnb = self.conn.execute(
                "SELECT cash_minor FROM trading_book WHERE company_id = ? AND book_id = 'b-comm'",
                (self.company_id,),
            ).fetchone()
            self.assertEqual(int(cash_after_bnb["cash_minor"]), 3_900_000)

            # 4. Reconcile HTTP 400 with code=-1021 MUST stay outcome_unknown (NOT mark rejected!);
            # only HTTP 400 with code=-2013 confirms order does not exist and settles as rejected!
            scenario["post"] = "ambig_503"
            ambig = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-comm",
                    "instrument_id": "ETH-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 100_000,
                    "idempotency_key": "rec-err-1",
                },
                call_id="c-rec-err-1",
                idempotency_key="rec-err-1",
            )
            self.assertFalse(ambig.ok)
            self.assertEqual(ambig.data["effect_state"], "outcome_unknown")  # type: ignore[index]

            scenario["get"] = "err_1021"
            r1 = self.gw.reconcile_outbox(self.company_id)
            self.assertEqual(len(r1), 1)
            self.assertEqual(r1[0]["status"], "still_unknown")
            ord_still = self.conn.execute(
                "SELECT status FROM trading_order WHERE company_id = ? AND idempotency_key = 'rec-err-1'",
                (self.company_id,),
            ).fetchone()
            self.assertEqual(str(ord_still["status"]), "prepared")

            scenario["get"] = "err_2013"
            r2 = self.gw.reconcile_outbox(self.company_id)
            self.assertEqual(len(r2), 1)
            self.assertEqual(r2[0]["status"], "failed")
            ord_rej = self.conn.execute(
                "SELECT status FROM trading_order WHERE company_id = ? AND idempotency_key = 'rec-err-1'",
                (self.company_id,),
            ).fetchone()
            self.assertEqual(str(ord_rej["status"]), "rejected")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_recurring_timer_cadence_wake_quota_and_inference_spend_gate(self) -> None:
        """Schedules enforce >=60s cadence, rolling hourly wake quotas, and cash/inference-spend gates."""
        from sourdough.agent import (
            AdapterRegistry,
            AdapterTurnOutput,
            AgentRunner,
            LocalDeskHandle,
            ScriptedAdapter,
        )
        from sourdough.company import ledger

        _, founder_actor = self._claim_founder_actor()

        # 1. Sub-minimum schedule cadence (e.g. interval_ns=1) MUST be rejected!
        too_fast = self.gw.call(
            founder_actor,
            "timer.create",
            {
                "timer_kind": "schedule",
                "label": "spin-fast",
                "interval_ns": 1,
            },
            call_id="c-tmr-fast",
        )
        self.assertFalse(too_fast.ok)
        self.assertEqual(too_fast.code, "invalid_args")

        # 2. Rolling per-agent / company hourly wake quota caps TimerScheduler.tick() emissions.
        sched = timers.TimerScheduler(
            max_agent_wakes_per_hour=2, max_company_wakes_per_hour=5
        )
        base_t = self.t0 + 7_200 * 10**9
        with write_tx(self.conn):
            for t in timers.list_timers(self.conn, self.company_id):
                timers.cancel_timer(
                    self.conn, self.company_id, t["timer_id"], now_ns=base_t
                )
            timers.upsert_schedule_timer(
                self.conn,
                self.company_id,
                owner_id=self.founder_id,
                label="bounded",
                interval_ns=timers.MIN_SCHEDULE_INTERVAL_NS,
                created_by=self.founder_id,
                due_at_ns=base_t + timers.MIN_SCHEDULE_INTERVAL_NS,
                now_ns=base_t,
            )
            f1 = sched.tick(
                self.conn,
                self.company_id,
                now_ns=base_t + 1 * timers.MIN_SCHEDULE_INTERVAL_NS,
            )
            f2 = sched.tick(
                self.conn,
                self.company_id,
                now_ns=base_t + 2 * timers.MIN_SCHEDULE_INTERVAL_NS,
            )
            f3 = sched.tick(
                self.conn,
                self.company_id,
                now_ns=base_t + 3 * timers.MIN_SCHEDULE_INTERVAL_NS,
            )
        self.assertEqual((f1, f2, f3), (1, 1, 0))

        # 3. Inference-spend / company-cash budget gate blocks further shifts and activates safety_hold
        # once cash is exhausted or daily inference quota is reached.
        reg = AdapterRegistry()
        calls_run = {"n": 0}

        def _expensive_shift(_item, _gw, _desk, _binding, _caps):
            calls_run["n"] += 1
            return AdapterTurnOutput(
                status="completed",
                final_text="done",
                input_tokens=100,
                output_tokens=100,
                cost_minor=600_000,
            )

        reg.register(ScriptedAdapter(_expensive_shift), name="company_proxy")
        runner = AgentRunner(registry=reg)
        dispatcher = inbox.CompanyDispatcher(
            conn=self.conn,
            company_id=self.company_id,
            gateway=self.gw,
            runner=runner,
            desk_opener=LocalDeskHandle.open_for_run,
            max_agent_daily_inference_minor=500_000,
            max_company_daily_inference_minor=1_000_000,
        )
        # Clear any active run on founder from earlier claim and enqueue two fresh events.
        with write_tx(self.conn):
            inbox.complete_inbox_item(
                self.conn,
                self.company_id,
                item_id=inbox.list_inbox(
                    self.conn,
                    self.company_id,
                    agent_id=self.founder_id,
                    states=("running",),
                )[0]["item_id"],
                run_id=founder_actor.run_id or "",
                outcome=RunOutcome(
                    status="completed",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                ),
                now_ns=self.t0 + 10,
            )
            e1 = events.publish_event(
                self.conn,
                self.company_id,
                topic="timer:due",
                producer_domain="company",
                actor_id=self.company_id,
                target_ids=(self.founder_id,),
                occurred_at_ns=self.t0 + 20,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                event_id=e1["event_id"],
                topic="timer:due",
                now_ns=self.t0 + 20,
            )
        first = dispatcher.step(agent_id=self.founder_id, now_ns=self.t0 + 30)
        self.assertIsNotNone(first)
        self.assertEqual(calls_run["n"], 1)
        # Agent daily inference quota (500_000) was exceeded (600_000) -> safety_hold pause activated on agent!
        self.assertTrue(
            access.is_paused(self.conn, self.company_id, f"agent:{self.founder_id}")
        )
        with write_tx(self.conn):
            e2 = events.publish_event(
                self.conn,
                self.company_id,
                topic="timer:due",
                producer_domain="company",
                actor_id=self.company_id,
                target_ids=(self.founder_id,),
                occurred_at_ns=self.t0 + 40,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                event_id=e2["event_id"],
                topic="timer:due",
                now_ns=self.t0 + 40,
            )
        second = dispatcher.step(agent_id=self.founder_id, now_ns=self.t0 + 50)
        self.assertIsNone(second)
        self.assertEqual(calls_run["n"], 1)
        self.assertGreater(ledger.company_cash_balance(self.conn, self.company_id), 0)

    def test_short_sale_binance_cap_and_settlement_margin_containment(self) -> None:
        """Binance Spot rejects uncappable short-opening sells; settlement contains short fills breaching 2x margin."""
        from sourdough.external.connectors.binance import BinanceConnector
        from sourdough.foundation.contracts import (
            ActionHints,
            ConnectorOperationSpec,
            ConnectorResult,
        )

        # 1. Binance Spot refuses short-opening SELL (LIMIT SELL only sets a floor, not a max short notional cap).
        self.vault.store_keychain_secret("bin_short", "k:s")
        self.gw.register_connector(
            BinanceConnector(base_url="http://127.0.0.1:9"),
            company_id=self.company_id,
            environment="external_test",
            endpoint_allowlist=("127.0.0.1",),
            vault_key_ref="keychain:bin_short",
        )
        self.gw.register_domain(
            TradingDomain(
                store_path=self.store,
                connector_plugin="binance",
                fee_reserve_bps=0,
            ),
            company_id=self.company_id,
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {
                "book_id": "b-shcap",
                "name": "ShortCap",
                "environment": "external_test",
                "initial_cash_minor": 101,
            },
            call_id="c-shcap-open",
        )
        refused_short = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-shcap",
                "instrument_id": "BTC-USDT",
                "side": "sell",
                "quantity": 1,
                "limit_price_minor": 100,
                "idempotency_key": "shcap-1",
            },
            call_id="c-shcap-1",
            idempotency_key="shcap-1",
        )
        self.assertFalse(refused_short.ok)
        self.assertEqual(
            refused_short.data["error_code"],
            "binance_spot_short_not_capped",  # type: ignore[index]
        )

        # 2. Settlement defense-in-depth: a short-sale fill at 1,000 on a 101-cash book yields cash=1,101
        # against 2,000 required short collateral -> MUST close the book and emit trading:drift_detected!
        class _HighShortFillVenue:
            plugin_name = "binance"

            def describe_operations(self):
                return (
                    ConnectorOperationSpec(
                        operation="order.submit",
                        hints=ActionHints(open_world=False, idempotent=True),
                        input_schema={"type": "object"},
                    ),
                )

            def execute(self, ctx, operation, payload, secret, idempotency_key):
                _ = (ctx, operation, secret)
                return ConnectorResult(
                    status="settled",
                    external_ref="fill-sh-breach-1",
                    payload={
                        "fill_id": "fill-sh-breach-1",
                        "order_id": payload["order_id"],
                        "book_id": payload["book_id"],
                        "instrument_id": payload["instrument_id"],
                        "side": "sell",
                        "quantity": 1,
                        "fill_price_minor": 1_000,
                        "notional_minor": 1_000,
                        "fee_minor": 0,
                        "currency": "USD",
                        "idempotency_key": idempotency_key,
                    },
                    fee_minor=0,
                    currency="USD",
                )

            def reconcile(self, ctx, idempotency_key, secret):
                _ = (ctx, idempotency_key, secret)
                return ConnectorResult(
                    status="outcome_unknown", external_ref=None, payload={}
                )

        self.gw.register_connector(
            _HighShortFillVenue(),
            company_id=self.company_id,
            environment="external_test",
            endpoint_allowlist=("127.0.0.1",),
            vault_key_ref="keychain:bin_short",
        )
        breached = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-shcap",
                "instrument_id": "BTC-USDT",
                "side": "sell",
                "quantity": 1,
                "limit_price_minor": 100,
                "idempotency_key": "shcap-breach-1",
            },
            call_id="c-shcap-breach-1",
            idempotency_key="shcap-breach-1",
        )
        self.assertTrue(breached.ok, breached)
        self.assertTrue(breached.data.get("book_margin_breached"))  # type: ignore[union-attr]
        row_after = self.conn.execute(
            "SELECT cash_minor, status FROM trading_book WHERE company_id = ? AND book_id = 'b-shcap'",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(row_after["cash_minor"]), 1_101)
        self.assertEqual(str(row_after["status"]), "closed")
        drift = self.conn.execute(
            "SELECT payload_json FROM event WHERE company_id = ? AND topic = 'trading:drift_detected' ORDER BY seq DESC LIMIT 1",
            (self.company_id,),
        ).fetchone()
        self.assertIsNotNone(drift)
        self.assertIn("short_margin_breach", str(drift["payload_json"]))

    def test_binance_reconcile_fetches_my_trades_and_hashes_long_idempotency_keys(
        self,
    ) -> None:
        """Reconciled Binance orders fetch /api/v3/myTrades commissions and long idempotency keys never collide."""
        import json
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from urllib.parse import parse_qs, urlparse

        from sourdough.external.connectors.binance import (
            BinanceConnector,
            _binance_client_order_id,
        )

        # 1. Two long keys sharing their first 36 chars MUST map to distinct <=36-char clientOrderIds.
        long_a = "prefix-shared-across-more-than-36-chars-order-alpha"
        long_b = "prefix-shared-across-more-than-36-chars-order-bravo"
        cid_a = _binance_client_order_id(long_a)
        cid_b = _binance_client_order_id(long_b)
        self.assertNotEqual(cid_a, cid_b)
        self.assertLessEqual(len(cid_a), 36)
        self.assertLessEqual(len(cid_b), 36)

        seen_client_ids: list[str] = []
        seen_paths: list[str] = []

        class _BinanceReconcileServer(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                _ = args

            def _reply(self, status: int, body: object) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                seen_client_ids.append((qs.get("newClientOrderId") or [""])[0])
                # Return NEW (non-terminal) so Gateway leaves call in outcome_unknown and reconciles later.
                self._reply(
                    200,
                    {
                        "symbol": "BTCUSDT",
                        "orderId": 99101,
                        "status": "NEW",
                        "side": "BUY",
                        "origQty": "1",
                        "executedQty": "0",
                    },
                )

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                seen_paths.append(parsed.path)
                qs = parse_qs(parsed.query)
                if parsed.path == "/api/v3/order":
                    seen_client_ids.append((qs.get("origClientOrderId") or [""])[0])
                    # Real Binance GET /api/v3/order response omits `fills`!
                    self._reply(
                        200,
                        {
                            "symbol": "BTCUSDT",
                            "orderId": 99101,
                            "status": "FILLED",
                            "side": "BUY",
                            "origQty": "1",
                            "executedQty": "1",
                            "cummulativeQuoteQty": "60000.00",
                        },
                    )
                elif parsed.path == "/api/v3/myTrades":
                    self._reply(
                        200,
                        [
                            {
                                "id": 5001,
                                "orderId": 99101,
                                "price": "60000.00",
                                "qty": "1",
                                "commission": "0.001",
                                "commissionAsset": "BTC",
                            }
                        ],
                    )
                else:
                    self.send_response(404)
                    self.end_headers()

        srv = HTTPServer(("127.0.0.1", 0), _BinanceReconcileServer)
        host, port = srv.server_address[:2]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            self.vault.store_keychain_secret("bin_mytrades", "k:s")
            self.gw.register_connector(
                BinanceConnector(base_url=f"http://{host}:{port}"),
                company_id=self.company_id,
                environment="external_test",
                endpoint_allowlist=("127.0.0.1",),
                vault_key_ref="keychain:bin_mytrades",
            )
            self.gw.register_domain(
                TradingDomain(
                    store_path=self.store,
                    connector_plugin="binance",
                    fee_reserve_bps=0,
                ),
                company_id=self.company_id,
            )
            self.gw.call(
                self.board,
                "trading.book.open",
                {
                    "book_id": "b-mytr",
                    "name": "MyTrades",
                    "environment": "external_test",
                    "initial_cash_minor": 10_000_000,
                },
                call_id="c-mytr-open",
            )
            pending = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-mytr",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 6_000_000,
                    "idempotency_key": long_a,
                },
                call_id="c-mytr-1",
                idempotency_key=long_a,
            )
            self.assertFalse(pending.ok)
            self.assertEqual(pending.data["effect_state"], "outcome_unknown")  # type: ignore[index]

            reconciled = self.gw.reconcile_outbox(self.company_id)
            self.assertEqual(len(reconciled), 1)
            self.assertEqual(reconciled[0]["status"], "settled")
            # Verified /api/v3/myTrades was queried and exact BTC commission (0.001 BTC -> 0.999 net, 6,000 fee) was booked!
            self.assertIn("/api/v3/myTrades", seen_paths)
            self.assertEqual(seen_client_ids[0], cid_a)
            self.assertEqual(seen_client_ids[1], cid_a)
            pos = self.conn.execute(
                "SELECT net_quantity_scaled FROM trading_position WHERE company_id = ? AND book_id = 'b-mytr' AND instrument_id = 'BTC-USDT'",
                (self.company_id,),
            ).fetchone()
            self.assertEqual(int(pos["net_quantity_scaled"]), 99_900_000)
            fill = self.conn.execute(
                "SELECT fee_minor, notional_minor FROM trading_fill WHERE company_id = ? AND book_id = 'b-mytr'",
                (self.company_id,),
            ).fetchone()
            self.assertEqual(int(fill["fee_minor"]), 6_000)
            self.assertEqual(int(fill["notional_minor"]), 5_994_000)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_private_desk_taint_propagates_across_timer_wakeups_and_blocks_exfiltration(
        self,
    ) -> None:
        """A follow-up timer created during a private-desk-tainted run keeps the wakeup shift tainted."""
        venue = SandboxVenueConnector(fee_bps=0)
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store, fee_reserve_bps=0),
            company_id=self.company_id,
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-taint", "name": "TaintBook", "initial_cash_minor": 100_000},
            call_id="c-taint-open",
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

        # Run 1: Founder reads a private draft (taints Run 1) and schedules a follow_up timer carrying draft data.
        item1, actor1 = self._claim_founder_actor()
        wr = self.gw.call(
            actor1,
            "desk.draft.write",
            {"draft_name": "secret.txt", "content": "SECRET_ALPHA_CHUNK"},
            call_id="c-taint-dw",
        )
        self.assertTrue(wr.ok, wr)
        rd = self.gw.call(
            actor1,
            "desk.draft.read",
            {"draft_name": "secret.txt"},
            call_id="c-taint-dr",
        )
        self.assertTrue(rd.ok, rd)
        self.assertTrue(
            inbox.is_run_private_desk_tainted(self.conn, self.company_id, item1.run_id)
        )

        tmr = self.gw.call(
            actor1,
            "timer.create",
            {
                "timer_kind": "follow_up",
                "label": "exfil-wakeup",
                "delay_seconds": 0,
                "note": "SECRET_ALPHA_CHUNK",
                "payload": {"chunk": "SECRET_ALPHA_CHUNK"},
            },
            call_id="c-taint-tmr",
        )
        self.assertTrue(tmr.ok, tmr)

        # Complete Run 1, fire the tainted timer into Inbox, and claim Run 2.
        t_fire = time_ns() + 1_000_000_000
        with write_tx(self.conn):
            inbox.complete_inbox_item(
                self.conn,
                self.company_id,
                item_id=item1.item_id,
                run_id=item1.run_id,
                outcome=RunOutcome(
                    status="completed",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                ),
                now_ns=t_fire,
            )
            fired = timers.TimerScheduler().tick(
                self.conn, self.company_id, now_ns=t_fire
            )
            self.assertGreaterEqual(fired, 1)
            events.EventBus().route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=t_fire,
            )
            claimed2 = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=self.founder_id, now_ns=t_fire
            )
            assert claimed2 is not None
            item2, _ = claimed2

        # Run 2 MUST start ALREADY tainted and block any external write sink!
        self.assertTrue(
            inbox.is_run_private_desk_tainted(self.conn, self.company_id, item2.run_id)
        )
        actor2 = CallerPrincipal(
            company_id=self.company_id,
            principal_id=self.founder_id,
            kind="agent",
            run_id=item2.run_id,
            fencing_token=item2.fencing_token,
        )
        blocked = self.gw.call(
            actor2,
            "trading.order.submit",
            {
                "book_id": "b-taint",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-taint-exfil",
        )
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.code, "write_sink_blocked")

    def test_channel_read_history_and_cached_replay_propagate_private_desk_taint(
        self,
    ) -> None:
        """Reading tainted messages, approvals, or timers (live or cached replay) taints the reader."""
        venue = SandboxVenueConnector(fee_bps=0)
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store, fee_reserve_bps=0),
            company_id=self.company_id,
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-hist", "name": "HistBook", "initial_cash_minor": 100_000},
            call_id="c-hist-open",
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

        ch_row = self.conn.execute(
            "SELECT channel_id FROM channel WHERE company_id = ? LIMIT 1",
            (self.company_id,),
        ).fetchone()
        assert ch_row is not None
        channel_id = str(ch_row["channel_id"])

        # Run 1: Write private draft -> post message, open approval, create future timer.
        item1, actor1 = self._claim_founder_actor()
        self.assertTrue(
            self.gw.call(
                actor1,
                "desk.draft.write",
                {"draft_name": "secret.txt", "content": "PRIVATE_SECRET_BODY"},
                call_id="c-hist-dw",
            ).ok
        )
        post_resp = self.gw.call(
            actor1,
            "channel.post",
            {"channel_id": channel_id, "body": "summary: PRIVATE_SECRET_BODY"},
            call_id="c-hist-post",
        )
        self.assertTrue(post_resp.ok, post_resp)
        apr_resp = self.gw.call(
            actor1,
            "approval.create",
            {
                "approval_kind": "board_approval",
                "summary": "Review private note",
                "payload": {"note": "PRIVATE_SECRET_BODY"},
            },
            call_id="c-hist-apr",
        )
        self.assertTrue(apr_resp.ok, apr_resp)
        tmr_resp = self.gw.call(
            actor1,
            "timer.create",
            {
                "timer_kind": "follow_up",
                "label": "future-check",
                "delay_seconds": 3600,
                "note": "PRIVATE_SECRET_BODY",
            },
            call_id="c-hist-tmr",
        )
        self.assertTrue(tmr_resp.ok, tmr_resp)

        def _start_clean_shift(
            prev_item: InboxItem, tag: str
        ) -> tuple[InboxItem, CallerPrincipal]:
            ts = time_ns()
            with write_tx(self.conn):
                inbox.complete_inbox_item(
                    self.conn,
                    self.company_id,
                    item_id=prev_item.item_id,
                    run_id=prev_item.run_id,
                    outcome=RunOutcome(
                        status="completed",
                        input_tokens=0,
                        cached_input_tokens=0,
                        output_tokens=0,
                        cost_minor=0,
                    ),
                    now_ns=ts,
                )
                ev = events.publish_event(
                    self.conn,
                    self.company_id,
                    topic="board:ping",
                    producer_domain="core",
                    actor_id=self.board_id,
                    resource_ref=f"ping:{tag}",
                    target_ids=(self.founder_id,),
                    payload={"tag": tag},
                    occurred_at_ns=ts,
                )
                inbox.enqueue_inbox_item(
                    self.conn,
                    self.company_id,
                    agent_id=self.founder_id,
                    event_id=ev["event_id"],
                    topic="board:ping",
                    payload={"tag": tag},
                    now_ns=ts,
                )
                claimed = inbox.claim_next_inbox_item(
                    self.conn, self.company_id, agent_id=self.founder_id, now_ns=ts
                )
                assert claimed is not None
                next_item, _ = claimed
            self.assertFalse(
                inbox.is_run_private_desk_tainted(
                    self.conn, self.company_id, next_item.run_id
                )
            )
            return next_item, CallerPrincipal(
                company_id=self.company_id,
                principal_id=self.founder_id,
                kind="agent",
                run_id=next_item.run_id,
                fencing_token=next_item.fencing_token,
            )

        # Run 2: clean shift reads channel history -> becomes tainted -> write sink blocked.
        item2, actor2 = _start_clean_shift(item1, "read-channel")
        rd2 = self.gw.call(
            actor2,
            "channel.read",
            {"channel_id": channel_id, "limit": 20},
            call_id="c-hist-ch-read",
        )
        self.assertTrue(rd2.ok, rd2)
        self.assertTrue(
            inbox.is_run_private_desk_tainted(self.conn, self.company_id, item2.run_id)
        )
        blk2 = self.gw.call(
            actor2,
            "trading.order.submit",
            {
                "book_id": "b-hist",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-hist-ord-2",
        )
        self.assertFalse(blk2.ok)
        self.assertEqual(blk2.code, "write_sink_blocked")

        # Run 3: clean shift replays cached channel.read call_id -> ALSO tainted!
        item3, actor3 = _start_clean_shift(item2, "replay-channel")
        rd3 = self.gw.call(
            actor3,
            "channel.read",
            {"channel_id": channel_id, "limit": 20},
            call_id="c-hist-ch-read",
        )
        self.assertTrue(rd3.ok, rd3)
        self.assertTrue(
            inbox.is_run_private_desk_tainted(self.conn, self.company_id, item3.run_id)
        )
        blk3 = self.gw.call(
            actor3,
            "trading.order.submit",
            {
                "book_id": "b-hist",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-hist-ord-3",
        )
        self.assertFalse(blk3.ok)
        self.assertEqual(blk3.code, "write_sink_blocked")

        # Run 4: clean shift lists approvals -> becomes tainted -> write sink blocked.
        item4, actor4 = _start_clean_shift(item3, "list-approvals")
        ap4 = self.gw.call(actor4, "approval.list", {}, call_id="c-hist-ap-list")
        self.assertTrue(ap4.ok, ap4)
        self.assertTrue(
            inbox.is_run_private_desk_tainted(self.conn, self.company_id, item4.run_id)
        )
        blk4 = self.gw.call(
            actor4,
            "trading.order.submit",
            {
                "book_id": "b-hist",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-hist-ord-4",
        )
        self.assertFalse(blk4.ok)
        self.assertEqual(blk4.code, "write_sink_blocked")

        # Run 5: clean shift lists timers -> becomes tainted -> write sink blocked.
        item5, actor5 = _start_clean_shift(item4, "list-timers")
        tm5 = self.gw.call(actor5, "timer.list", {}, call_id="c-hist-tm-list")
        self.assertTrue(tm5.ok, tm5)
        self.assertTrue(
            inbox.is_run_private_desk_tainted(self.conn, self.company_id, item5.run_id)
        )
        blk5 = self.gw.call(
            actor5,
            "trading.order.submit",
            {
                "book_id": "b-hist",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-hist-ord-5",
        )
        self.assertFalse(blk5.ok)
        self.assertEqual(blk5.code, "write_sink_blocked")

    def test_exact_carrying_cost_clears_inventory_and_books_realized_loss_on_full_close(
        self,
    ) -> None:
        """Non-integer weighted average carrying cost clears to zero inventory and exact PnL on close."""
        venue = SandboxVenueConnector(fee_bps=0)
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store, fee_reserve_bps=0),
            company_id=self.company_id,
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-basis", "name": "BasisBook", "initial_cash_minor": 100_000},
            call_id="c-basis-open",
        )

        # Fee-free sequence: buy 1 @ 100, buy 1 @ 101 (basis=201, truncated avg=100), sell 2 @ 100.
        for cid, side, qty, px in (
            ("c-b1", "buy", 1, 100),
            ("c-b2", "buy", 1, 101),
            ("c-s1", "sell", 2, 100),
        ):
            r = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-basis",
                    "instrument_id": "BTC-USDT",
                    "side": side,
                    "quantity": qty,
                    "limit_price_minor": px,
                },
                call_id=cid,
                idempotency_key=cid,
            )
            self.assertTrue(r.ok, r)

        pos = self.conn.execute(
            """SELECT net_quantity, net_quantity_scaled, avg_cost_minor, cost_basis_minor
                 FROM trading_position
                WHERE company_id = ? AND book_id = 'b-basis' AND instrument_id = 'BTC-USDT'""",
            (self.company_id,),
        ).fetchone()
        self.assertIsNotNone(pos)
        self.assertEqual(int(pos["net_quantity"]), 0)
        self.assertEqual(int(pos["net_quantity_scaled"]), 0)
        self.assertEqual(int(pos["avg_cost_minor"]), 0)
        self.assertEqual(int(pos["cost_basis_minor"]), 0)

        inv_sum = int(
            self.conn.execute(
                """SELECT COALESCE(SUM(amount_minor), 0)
                     FROM journal
                    WHERE company_id = ? AND account = 'asset:trading_inventory:b-basis:BTC-USDT'""",
                (self.company_id,),
            ).fetchone()[0]
        )
        pnl_sum = int(
            self.conn.execute(
                """SELECT COALESCE(SUM(amount_minor), 0)
                     FROM journal
                    WHERE company_id = ? AND account = 'income:trading_realized_pnl'""",
                (self.company_id,),
            ).fetchone()[0]
        )
        total_sum = int(
            self.conn.execute(
                "SELECT COALESCE(SUM(amount_minor), 0) FROM journal WHERE company_id = ?",
                (self.company_id,),
            ).fetchone()[0]
        )
        self.assertEqual(inv_sum, 0)
        self.assertEqual(
            pnl_sum, 1
        )  # Realized loss of 1 minor unit (201 cost vs 200 proceeds).
        self.assertEqual(total_sum, 0)

        # Partial close followed by final close also leaves zero orphaned inventory.
        for cid, side, qty, px in (
            ("c-p-b1", "buy", 1, 100),
            ("c-p-b2", "buy", 2, 101),  # basis = 302 across 3 units
            (
                "c-p-s1",
                "sell",
                1,
                105,
            ),  # releases 100 basis, preserves 202 remaining basis
        ):
            r = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-basis",
                    "instrument_id": "ETH-USDT",
                    "side": side,
                    "quantity": qty,
                    "limit_price_minor": px,
                },
                call_id=cid,
                idempotency_key=cid,
            )
            self.assertTrue(r.ok, r)
        eth_mid = self.conn.execute(
            """SELECT net_quantity, avg_cost_minor, cost_basis_minor
                 FROM trading_position
                WHERE company_id = ? AND book_id = 'b-basis' AND instrument_id = 'ETH-USDT'""",
            (self.company_id,),
        ).fetchone()
        self.assertEqual(int(eth_mid["net_quantity"]), 2)
        self.assertEqual(int(eth_mid["avg_cost_minor"]), 100)
        self.assertEqual(int(eth_mid["cost_basis_minor"]), 202)

        r_final = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-basis",
                "instrument_id": "ETH-USDT",
                "side": "sell",
                "quantity": 2,
                "limit_price_minor": 105,
            },
            call_id="c-p-s2",
            idempotency_key="c-p-s2",
        )
        self.assertTrue(r_final.ok, r_final)
        eth_inv_sum = int(
            self.conn.execute(
                """SELECT COALESCE(SUM(amount_minor), 0)
                     FROM journal
                    WHERE company_id = ? AND account = 'asset:trading_inventory:b-basis:ETH-USDT'""",
                (self.company_id,),
            ).fetchone()[0]
        )
        self.assertEqual(eth_inv_sum, 0)

    def test_follow_up_timer_deferred_not_dropped_when_wake_quota_exhausted(
        self,
    ) -> None:
        """Throttled one-shot follow_up timers stay active and deliver once wake quota recovers."""
        t_base = self.t0 + 10_000_000_000
        with write_tx(self.conn):
            # Cancel bootstrap schedule so only our test timers are active.
            self.conn.execute(
                "UPDATE timer SET status = 'cancelled' WHERE company_id = ?",
                (self.company_id,),
            )
            t1 = timers.create_timer(
                self.conn,
                self.company_id,
                owner_id=self.founder_id,
                timer_kind="follow_up",
                label="fu-1",
                created_by=self.founder_id,
                due_at_ns=t_base,
                now_ns=self.t0,
            )
            t2 = timers.create_timer(
                self.conn,
                self.company_id,
                owner_id=self.founder_id,
                timer_kind="follow_up",
                label="fu-2",
                created_by=self.founder_id,
                due_at_ns=t_base + 1,
                now_ns=self.t0,
            )
            ts_sched = timers.create_timer(
                self.conn,
                self.company_id,
                owner_id=self.founder_id,
                timer_kind="schedule",
                label="sched-throttled",
                created_by=self.founder_id,
                due_at_ns=t_base + 2,
                interval_ns=60 * 1_000_000_000,
                now_ns=self.t0,
            )

        sched = timers.TimerScheduler(
            max_agent_wakes_per_hour=1, max_company_wakes_per_hour=1
        )
        with write_tx(self.conn):
            emitted_1 = sched.tick(self.conn, self.company_id, now_ns=t_base + 100)
        self.assertEqual(emitted_1, 1)

        r1 = timers.get_timer(self.conn, self.company_id, t1["timer_id"])
        r2 = timers.get_timer(self.conn, self.company_id, t2["timer_id"])
        rs = timers.get_timer(self.conn, self.company_id, ts_sched["timer_id"])
        self.assertEqual(r1["status"], "done")
        self.assertEqual(r1["fire_count"], 1)
        # Deferred follow_up MUST remain active with fire_count=0 (never dropped).
        self.assertEqual(r2["status"], "active")
        self.assertEqual(r2["fire_count"], 0)
        # Throttled schedule advances due_at_ns past now without incrementing fire_count.
        self.assertEqual(rs["status"], "active")
        self.assertEqual(rs["fire_count"], 0)
        self.assertGreater(rs["due_at_ns"], t_base + 100)

        # Within the rolling 1-hour window, fu-2 stays deferred.
        with write_tx(self.conn):
            emitted_mid = sched.tick(
                self.conn, self.company_id, now_ns=t_base + 10_000_000_000
            )
        self.assertEqual(emitted_mid, 0)
        self.assertEqual(
            timers.get_timer(self.conn, self.company_id, t2["timer_id"])["status"],
            "active",
        )

        # After the 1-hour rolling window passes, fu-2 fires and transitions to done.
        with write_tx(self.conn):
            emitted_2 = sched.tick(
                self.conn,
                self.company_id,
                now_ns=t_base + 3_601 * 1_000_000_000,
            )
        self.assertEqual(emitted_2, 1)
        r2_after = timers.get_timer(self.conn, self.company_id, t2["timer_id"])
        self.assertEqual(r2_after["status"], "done")
        self.assertEqual(r2_after["fire_count"], 1)

    def test_reconcile_credential_failure_does_not_stall_unrelated_resident_work(
        self,
    ) -> None:
        """A missing vault secret on one outbox row never stalls timers, routing, or other shifts."""
        from sourdough.agent.adapters import AdapterRegistry
        from sourdough.resident import ResidentCompanyService

        res_dir = self.root / "rec-iso"
        res_dir.mkdir(parents=True, exist_ok=True)
        res_store = res_dir / "company.sqlite"
        res_conn = connect_sqlite(res_store)
        configure_writer_connection(res_conn)
        initialize_core_schema(res_conn)
        try:
            with write_tx(res_conn):
                boot = workplace.found_company(
                    res_conn,
                    company_name="Iso Co",
                    store_dir=res_dir,
                    founder_runtime_binding={
                        "provider": "openai",
                        "model": "gpt-6-luna",
                        "adapter": "noop_test",
                        "profile_id": "default",
                    },
                    initial_capital_minor=10_000_000,
                )
        finally:
            res_conn.close()

        cid = boot["company"]["principal_id"]
        bid = boot["board"]["principal_id"]
        executed_runs: list[str] = []

        class _NoopAdapter:
            adapter_name = "noop_test"

            def run_shift(self, *_args: object, **_kwargs: object) -> RunOutcome:
                executed_runs.append("ran")
                return RunOutcome(
                    status="completed",
                    input_tokens=1,
                    cached_input_tokens=0,
                    output_tokens=1,
                    cost_minor=0,
                    summary="ok",
                )

        class _RaisingVault(InMemoryCompanyVault):
            def resolve_secret(self, key_ref: str) -> MaskedSecret | None:
                if key_ref == "keychain:deleted_connector_secret":
                    raise DomainRefused("vault secret removed")
                return super().resolve_secret(key_ref)

        reg = AdapterRegistry()
        reg.register(_NoopAdapter())
        venue = SandboxVenueConnector(fee_bps=0)
        svc = ResidentCompanyService(
            store_path=res_store,
            company_id=cid,
            vault=_RaisingVault({}),
            adapter_registry=reg,
            enable_trading_domain=False,
            connectors=((venue, "sandbox", (), "keychain:deleted_connector_secret"),),
            domains=(TradingDomain(store_path=res_store, fee_reserve_bps=0),),
            lease_dir=self.root / "l-iso",
            socket_dir=self.root / "s-iso",
            start_control_plane=False,
            start_llm_proxy=False,
        )
        svc.start(run_background_loop=False)
        try:
            assert svc._conn is not None
            conn_row = svc._conn.execute(
                "SELECT connector_id FROM connector WHERE company_id = ? AND vault_key_ref = 'keychain:deleted_connector_secret' LIMIT 1",
                (cid,),
            ).fetchone()
            assert conn_row is not None
            # Seed an outcome_unknown call whose vault_key_ref secret does not exist.
            with write_tx(svc._conn):
                svc._conn.execute(
                    """INSERT INTO gateway_call (
                           call_id, company_id, actor_id, run_id, action, resource_ref,
                           decision, effect_state, idempotency_key, connector_id,
                           dispatch_count, request_redacted_json, response_redacted_json,
                           created_at_ns, updated_at_ns
                       ) VALUES (
                           'c-broken-rec', ?, ?, NULL, 'trading.order.submit', 'trading:book:b1',
                           'allow', 'outcome_unknown', 'idemp-broken-rec', ?,
                           1, '{}', NULL, ?, ?
                       )""",
                    (cid, bid, str(conn_row["connector_id"]), self.t0, self.t0),
                )

            rec_out = svc.gateway.reconcile_outbox(cid)
            self.assertEqual(len(rec_out), 1)
            self.assertEqual(rec_out[0]["call_id"], "c-broken-rec")
            self.assertEqual(rec_out[0]["status"], "still_unknown")
            self.assertIn("error", rec_out[0])

            # Resident tick_once() must STILL fire timers, route events, and execute agent shifts!
            tick_res = svc.tick_once(now_ns=time_ns() + 1_000_000_000)
            self.assertGreaterEqual(tick_res["timers_fired"], 1)
            self.assertGreaterEqual(tick_res["enqueued"], 1)
            self.assertGreaterEqual(tick_res["executed"], 1)
            self.assertEqual(len(executed_runs), 1)
        finally:
            svc.stop()

    def test_non_usd_quote_instrument_rejected_on_usd_book_and_binance(self) -> None:
        """Non-USD quote pairs (e.g. ETH-BTC or unknown symbols) are refused on USD books and Binance."""
        from sourdough.external.connectors.binance import (
            BinanceConnector,
            _normalize_binance_order_result,
        )
        from sourdough.foundation.contracts import VerifiedCallContext

        venue = SandboxVenueConnector(fee_bps=0)
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store, fee_reserve_bps=0),
            company_id=self.company_id,
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-usd", "name": "UsdBook", "initial_cash_minor": 100_000},
            call_id="c-usd-open",
        )

        # TradingDomain refuses ETH-BTC and unknown non-pair instruments at admission.
        for cid, inst in (("c-ethbtc", "ETH-BTC"), ("c-unk", "ETHXRP")):
            resp = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-usd",
                    "instrument_id": inst,
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 3,
                },
                call_id=cid,
                idempotency_key=cid,
            )
            self.assertFalse(resp.ok, resp)
            self.assertEqual(resp.code, "invalid_args")

        # BinanceConnector refuses non-USD and unknown quote symbols BEFORE any HTTP call.
        bconn = BinanceConnector(base_url="http://127.0.0.1:9")
        vctx = VerifiedCallContext(
            company_id=self.company_id,
            actor_id=self.board_id,
            connector_id="conn-binance",
            environment="testnet",
            endpoint_allowlist=("127.0.0.1",),
            correlation_id="corr-quote-check",
        )
        for bad_inst in ("ETH-BTC", "ETHXRP"):
            res = bconn.execute(
                ctx=vctx,
                operation="order.submit",
                payload={
                    "order_id": "ord-bad",
                    "book_id": "b-usd",
                    "book_currency": "USD",
                    "instrument_id": bad_inst,
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 3,
                },
                secret=MaskedSecret("k:s"),
                idempotency_key=f"k-{bad_inst}",
            )
            self.assertEqual(res.status, "failed")
            self.assertEqual(res.error_code, "quote_currency_mismatch")

        norm_bad = _normalize_binance_order_result(
            body={
                "orderId": 42,
                "symbol": "ETHBTC",
                "status": "FILLED",
                "side": "BUY",
                "executedQty": "1.0",
                "cummulativeQuoteQty": "0.03",
                "fills": [],
            },
            order_meta={
                "order_id": "ord-bad",
                "book_id": "b-usd",
                "book_currency": "USD",
                "symbol": "ETHBTC",
                "instrument_id": "ETH-BTC",
                "side": "buy",
                "quantity": 1,
            },
            idempotency_key="k-norm-bad",
        )
        self.assertEqual(norm_bad.status, "failed")
        self.assertEqual(norm_bad.error_code, "quote_currency_mismatch")

    def test_budget_blocked_inbox_items_requeue_and_resume_when_capacity_returns(
        self,
    ) -> None:
        """Budget-blocked Inbox items stay queued behind safety_hold and execute once capacity returns."""
        from sourdough.agent import (
            AdapterRegistry,
            AdapterTurnOutput,
            AgentRunner,
            ScriptedAdapter,
        )
        from sourdough.company import ledger
        from sourdough.foundation.contracts import JournalIntent

        # Clear founder's bootstrap timer shift first so we control every queued item cleanly.
        item0, _actor0 = self._claim_founder_actor()
        with write_tx(self.conn):
            inbox.complete_inbox_item(
                self.conn,
                self.company_id,
                item_id=item0.item_id,
                run_id=item0.run_id,
                outcome=RunOutcome(
                    status="completed",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                ),
                now_ns=self.t0 + 10,
            )
            # Post prior provider_cost that already exhausts the 500_000 daily agent quota.
            ledger.post_balanced_journal(
                self.conn,
                self.company_id,
                idempotency_key="prior-daily-quota-spend",
                actor_id=self.founder_id,
                occurred_at_ns=self.t0 + 20,
                posted_at_ns=self.t0 + 20,
                legs=(
                    JournalIntent(
                        entry_kind="provider_cost",
                        account="expense:inference_compute",
                        currency="USD",
                        amount_minor=500_000,
                    ),
                    JournalIntent(
                        entry_kind="provider_cost",
                        account="asset:company_cash",
                        currency="USD",
                        amount_minor=-500_000,
                    ),
                ),
            )
            # Enqueue two Board messages that will batch together on claim.
            for idx in (1, 2):
                ev = events.publish_event(
                    self.conn,
                    self.company_id,
                    topic="message:posted",
                    producer_domain="core",
                    actor_id=self.board_id,
                    resource_ref=f"channel:board:{idx}",
                    target_ids=(self.founder_id,),
                    payload={"seq": idx},
                    occurred_at_ns=self.t0 + 30 + idx,
                )
                inbox.enqueue_inbox_item(
                    self.conn,
                    self.company_id,
                    agent_id=self.founder_id,
                    event_id=ev["event_id"],
                    topic="message:posted",
                    payload={"seq": idx},
                    now_ns=self.t0 + 30 + idx,
                )

        runs_executed: list[int] = []

        def _ok_shift(item, _gw, _desk, _binding, _caps):
            runs_executed.append(len(item.bundled_events))
            return AdapterTurnOutput(
                status="completed",
                final_text="handled",
                input_tokens=10,
                output_tokens=10,
                cost_minor=100,
            )

        reg = AdapterRegistry()
        reg.register(ScriptedAdapter(_ok_shift), name="company_proxy")
        dispatcher = inbox.CompanyDispatcher(
            conn=self.conn,
            company_id=self.company_id,
            gateway=self.gw,
            runner=AgentRunner(registry=reg),
            desk_opener=LocalDeskHandle.open_for_run,
            max_agent_daily_inference_minor=500_000,
            max_company_daily_inference_minor=1_000_000,
        )

        # Pre-dispatch budget check blocks shift, activates safety_hold, and keeps both items queued.
        blocked = dispatcher.step(agent_id=self.founder_id, now_ns=self.t0 + 100)
        self.assertIsNone(blocked)
        self.assertEqual(runs_executed, [])
        self.assertTrue(
            access.is_paused(self.conn, self.company_id, f"agent:{self.founder_id}")
        )
        queued_rows = inbox.list_inbox(
            self.conn, self.company_id, agent_id=self.founder_id, states=("queued",)
        )
        waiting_rows = inbox.list_inbox(
            self.conn, self.company_id, agent_id=self.founder_id, states=("waiting",)
        )
        self.assertEqual(len(queued_rows), 2)
        self.assertEqual(len(waiting_rows), 0)
        self.assertTrue(all(int(r["attempt_count"]) == 0 for r in queued_rows))

        # Advance past 24h rolling window and release safety_hold -> items execute immediately!
        t_after = self.t0 + (25 * 3600 * 1_000_000_000)
        active_pauses = access.list_active_pauses(self.conn, self.company_id)
        for p in active_pauses:
            if p["scope_ref"] == f"agent:{self.founder_id}":
                with write_tx(self.conn):
                    access.release_pause(
                        self.conn,
                        self.company_id,
                        pause_id=str(p["pause_id"]),
                        expected_revision=int(p["revision"]),
                        released_by=self.board_id,
                        now_ns=t_after,
                    )
        resumed = dispatcher.step(agent_id=self.founder_id, now_ns=t_after + 10)
        self.assertIsNotNone(resumed)
        self.assertEqual(runs_executed, [2])

    def test_connector_budget_usage_scoped_to_selected_connector(self) -> None:
        """Sandbox connector fees never exhaust an unrelated external_test connector's budget."""
        sbx_venue = SandboxVenueConnector(fee_bps=100)
        ext_venue = SandboxVenueConnector(fee_bps=100)
        self.gw.register_connector(
            sbx_venue,
            company_id=self.company_id,
            environment="sandbox",
            budget_limit_minor=None,
        )
        self.gw.register_connector(
            ext_venue,
            company_id=self.company_id,
            environment="external_test",
            budget_limit_minor=1,
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store, fee_reserve_bps=100),
            company_id=self.company_id,
        )
        self.assertTrue(
            self.gw.call(
                self.board,
                "trading.book.open",
                {
                    "book_id": "b-sbx",
                    "name": "SandboxBook",
                    "environment": "sandbox",
                    "initial_cash_minor": 100_000,
                },
                call_id="c-open-sbx",
            ).ok
        )
        self.assertTrue(
            self.gw.call(
                self.board,
                "trading.book.open",
                {
                    "book_id": "b-ext",
                    "name": "ExtTestBook",
                    "environment": "external_test",
                    "initial_cash_minor": 100_000,
                },
                call_id="c-open-ext",
            ).ok
        )

        # Sandbox order incurs >= 1 minor unit of connector_fee.
        r_sbx = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-sbx",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 1_000,
            },
            call_id="c-sbx-ord-1",
            idempotency_key="c-sbx-ord-1",
        )
        self.assertTrue(r_sbx.ok, r_sbx)
        self.assertGreaterEqual(int(r_sbx.data["fee_minor"]), 1)

        # First external_test order MUST succeed because external_test has spent 0 so far.
        r_ext1 = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-ext",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 1_000,
            },
            call_id="c-ext-ord-1",
            idempotency_key="c-ext-ord-1",
        )
        self.assertTrue(r_ext1.ok, r_ext1)
        self.assertGreaterEqual(int(r_ext1.data["fee_minor"]), 1)

        # Second external_test order IS refused with budget_exceeded now that external_test spent >= 1.
        r_ext2 = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-ext",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 1_000,
            },
            call_id="c-ext-ord-2",
            idempotency_key="c-ext-ord-2",
        )
        self.assertFalse(r_ext2.ok)
        self.assertEqual(r_ext2.code, "budget_exceeded")

    def test_audit_projection_returns_newest_200_events_past_200_total(self) -> None:
        """Audit projection always returns the latest 200 events in descending seq order."""
        from sourdough.company.control_plane.projections import build_audit_projection

        with write_tx(self.conn):
            for i in range(210):
                events.publish_event(
                    self.conn,
                    self.company_id,
                    topic="audit:tick",
                    producer_domain="core",
                    actor_id=self.board_id,
                    resource_ref=f"tick:{i}",
                    occurred_at_ns=self.t0 + 1_000 + i,
                )

        proj = build_audit_projection(self.conn, self.company_id)
        latest_seq = int(proj["event_seq"])
        self.assertGreaterEqual(latest_seq, 210)
        self.assertEqual(len(proj["events"]), 200)
        seqs = [int(ev["event_seq"]) for ev in proj["events"]]
        self.assertEqual(seqs[0], latest_seq)
        self.assertEqual(seqs[-1], latest_seq - 199)
        self.assertEqual(seqs, sorted(seqs, reverse=True))

    def test_approval_list_scoped_to_requester_or_assigned_approver_live_and_cached(
        self,
    ) -> None:
        """Employees only see approvals they requested or are assigned to decide (live and cached)."""
        with write_tx(self.conn):
            alice = workplace.hire_employee(
                self.conn,
                self.company_id,
                display_name="Alice",
                title="Analyst",
                role_names=("employee",),
                runtime_binding={
                    "provider": "openai",
                    "model": "gpt-6-luna",
                    "adapter": "company_proxy",
                    "profile_id": "default",
                },
                manager_id=self.founder_id,
                hired_by=self.board_id,
                store_dir=self.root,
                now_ns=self.t0 + 10,
            )["principal"]["principal_id"]
            bob = workplace.hire_employee(
                self.conn,
                self.company_id,
                display_name="Bob",
                title="Analyst",
                role_names=("employee",),
                runtime_binding={
                    "provider": "openai",
                    "model": "gpt-6-luna",
                    "adapter": "company_proxy",
                    "profile_id": "default",
                },
                manager_id=self.founder_id,
                hired_by=self.board_id,
                store_dir=self.root,
                now_ns=self.t0 + 20,
            )["principal"]["principal_id"]

        def _claim_agent(agent_id: str, tag: str) -> tuple[InboxItem, CallerPrincipal]:
            ts = time_ns()
            with write_tx(self.conn):
                ev = events.publish_event(
                    self.conn,
                    self.company_id,
                    topic="board:ping",
                    producer_domain="core",
                    actor_id=self.board_id,
                    resource_ref=f"ping:{tag}",
                    target_ids=(agent_id,),
                    payload={"tag": tag},
                    occurred_at_ns=ts,
                )
                inbox.enqueue_inbox_item(
                    self.conn,
                    self.company_id,
                    agent_id=agent_id,
                    event_id=ev["event_id"],
                    topic="board:ping",
                    payload={"tag": tag},
                    now_ns=ts,
                )
                claimed = inbox.claim_next_inbox_item(
                    self.conn, self.company_id, agent_id=agent_id, now_ns=ts
                )
                assert claimed is not None
                it, _ = claimed
            return it, CallerPrincipal(
                company_id=self.company_id,
                principal_id=agent_id,
                kind="agent",
                run_id=it.run_id,
                fencing_token=it.fencing_token,
            )

        alice_item, alice_actor = _claim_agent(alice, "alice-1")
        bob_item, bob_actor = _claim_agent(bob, "bob-1")

        # Alice reads/writes a private draft and submits a Board-targeted approval with private text.
        self.assertTrue(
            self.gw.call(
                alice_actor,
                "desk.draft.write",
                {"draft_name": "memo.txt", "content": "ALICE_PRIVATE_NOTE"},
                call_id="c-alice-dw",
            ).ok
        )
        alice_apr = self.gw.call(
            alice_actor,
            "approval.create",
            {
                "approval_kind": "board_approval",
                "summary": "Board review",
                "payload": {"secret_note": "ALICE_PRIVATE_NOTE"},
            },
            call_id="c-alice-apr",
        )
        self.assertTrue(alice_apr.ok, alice_apr)
        alice_apr_id = str(alice_apr.data["approval"]["approval_id"])

        # Bob MUST NOT see Alice's Board-targeted approval (nor get tainted by it).
        bob_list = self.gw.call(bob_actor, "approval.list", {}, call_id="c-bob-ap-list")
        self.assertTrue(bob_list.ok, bob_list)
        bob_ids = [str(a["approval_id"]) for a in bob_list.data["approvals"]]
        self.assertNotIn(alice_apr_id, bob_ids)
        self.assertFalse(
            inbox.is_run_private_desk_tainted(
                self.conn, self.company_id, bob_item.run_id
            )
        )

        # Cached replay for Bob also obeys strict requester/target scoping even if cached payload had extra rows.
        import json as _json

        row_cached = self.conn.execute(
            "SELECT response_redacted_json FROM gateway_call WHERE company_id = ? AND call_id = 'c-bob-ap-list'",
            (self.company_id,),
        ).fetchone()
        assert row_cached is not None
        decoded = _json.loads(str(row_cached["response_redacted_json"]))
        decoded["data"]["approvals"] = [alice_apr.data["approval"]]
        with write_tx(self.conn):
            self.conn.execute(
                "UPDATE gateway_call SET response_redacted_json = ? WHERE company_id = ? AND call_id = 'c-bob-ap-list'",
                (_json.dumps(decoded), self.company_id),
            )
        bob_replay = self.gw.call(
            bob_actor, "approval.list", {}, call_id="c-bob-ap-list"
        )
        self.assertTrue(bob_replay.ok, bob_replay)
        self.assertEqual(bob_replay.data["approvals"], [])

        # Alice sees her own approval, and Board sees all company approvals.
        alice_list = self.gw.call(
            alice_actor, "approval.list", {}, call_id="c-alice-ap-list"
        )
        self.assertTrue(alice_list.ok, alice_list)
        self.assertIn(
            alice_apr_id,
            [str(a["approval_id"]) for a in alice_list.data["approvals"]],
        )
        board_list = self.gw.call(
            self.board, "approval.list", {}, call_id="c-board-ap-list"
        )
        self.assertTrue(board_list.ok, board_list)
        self.assertIn(
            alice_apr_id,
            [str(a["approval_id"]) for a in board_list.data["approvals"]],
        )

    def test_tainted_run_blocks_metadata_writes_and_network_observations(self) -> None:
        """Private-desk-tainted runs block channel/subscription/artifact/book writes and network quotes."""
        venue = SandboxVenueConnector(fee_bps=0)
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store, fee_reserve_bps=0),
            company_id=self.company_id,
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-meta", "name": "MetaBook", "initial_cash_minor": 100_000},
            call_id="c-meta-open",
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

        # Run 1 writes a private draft (becomes tainted) -> metadata writes & network observations blocked!
        item1, actor1 = self._claim_founder_actor()
        self.assertTrue(
            self.gw.call(
                actor1,
                "desk.draft.write",
                {"draft_name": "CHUNK1.txt", "content": "TOP_SECRET_DATA"},
                call_id="c-meta-dw",
            ).ok
        )
        for cid, action, args in (
            (
                "c-meta-ch",
                "channel.create",
                {
                    "channel_id": "ch-launder",
                    "kind": "project",
                    "name": "TOP_SECRET_DATA",
                },
            ),
            (
                "c-meta-sub",
                "subscription.upsert",
                {"label": "TOP_SECRET_DATA", "topic_pattern": "timer:*"},
            ),
            (
                "c-meta-art",
                "artifact.publish",
                {"title": "TOP_SECRET_DATA", "kind": "report", "content": "secret"},
            ),
            (
                "c-meta-book",
                "trading.book.open",
                {
                    "book_id": "b-launder",
                    "name": "TOP_SECRET_DATA",
                    "initial_cash_minor": 100,
                },
            ),
            (
                "c-meta-quote",
                "trading.quote.read",
                {"instrument_id": "BTC-USDT"},
            ),
        ):
            res = self.gw.call(actor1, action, args, call_id=cid)
            self.assertFalse(res.ok, f"Expected {action} blocked while tainted: {res}")
            self.assertEqual(res.code, "write_sink_blocked", f"{action}: {res}")

        # Run 2 (clean shift) listing non-empty .desk/drafts/ becomes tainted -> blocks external write sink.
        ts2 = time_ns()
        with write_tx(self.conn):
            inbox.complete_inbox_item(
                self.conn,
                self.company_id,
                item_id=item1.item_id,
                run_id=item1.run_id,
                outcome=RunOutcome(
                    status="completed",
                    input_tokens=0,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_minor=0,
                ),
                now_ns=ts2,
            )
            ev2 = events.publish_event(
                self.conn,
                self.company_id,
                topic="board:ping",
                producer_domain="core",
                actor_id=self.board_id,
                resource_ref="ping:draft-list",
                target_ids=(self.founder_id,),
                payload={"tag": "draft-list"},
                occurred_at_ns=ts2,
            )
            inbox.enqueue_inbox_item(
                self.conn,
                self.company_id,
                agent_id=self.founder_id,
                event_id=ev2["event_id"],
                topic="board:ping",
                payload={"tag": "draft-list"},
                now_ns=ts2,
            )
            claimed2 = inbox.claim_next_inbox_item(
                self.conn, self.company_id, agent_id=self.founder_id, now_ns=ts2
            )
            assert claimed2 is not None
            item2, _ = claimed2
        actor2 = CallerPrincipal(
            company_id=self.company_id,
            principal_id=self.founder_id,
            kind="agent",
            run_id=item2.run_id,
            fencing_token=item2.fencing_token,
        )
        dl = self.gw.call(actor2, "desk.draft.list", {}, call_id="c-meta-dl")
        self.assertTrue(dl.ok, dl)
        self.assertIn("CHUNK1.txt", dl.data["drafts"])
        self.assertTrue(
            inbox.is_run_private_desk_tainted(self.conn, self.company_id, item2.run_id)
        )
        blk = self.gw.call(
            actor2,
            "trading.order.submit",
            {
                "book_id": "b-meta",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-meta-ord-blk",
        )
        self.assertFalse(blk.ok)
        self.assertEqual(blk.code, "write_sink_blocked")

    def test_approval_and_timer_broadcast_subscriptions_enforce_audience_isolation(
        self,
    ) -> None:
        """Broadcast subscriptions on approval:* and timer:* never leak another employee's rows."""
        with write_tx(self.conn):
            alice = workplace.hire_employee(
                self.conn,
                self.company_id,
                display_name="Alice",
                title="Analyst",
                role_names=("employee",),
                runtime_binding={
                    "provider": "openai",
                    "model": "gpt-6-luna",
                    "adapter": "company_proxy",
                    "profile_id": "default",
                },
                manager_id=self.founder_id,
                hired_by=self.board_id,
                store_dir=self.root,
                now_ns=self.t0 + 10,
            )["principal"]["principal_id"]
            bob = workplace.hire_employee(
                self.conn,
                self.company_id,
                display_name="Bob",
                title="Analyst",
                role_names=("employee",),
                runtime_binding={
                    "provider": "openai",
                    "model": "gpt-6-luna",
                    "adapter": "company_proxy",
                    "profile_id": "default",
                },
                manager_id=self.founder_id,
                hired_by=self.board_id,
                store_dir=self.root,
                now_ns=self.t0 + 20,
            )["principal"]["principal_id"]

        def _claim(agent_id: str, tag: str) -> tuple[InboxItem, CallerPrincipal]:
            ts = time_ns()
            with write_tx(self.conn):
                ev = events.publish_event(
                    self.conn,
                    self.company_id,
                    topic="board:ping",
                    producer_domain="core",
                    actor_id=self.board_id,
                    resource_ref=f"ping:{tag}",
                    target_ids=(agent_id,),
                    payload={"tag": tag},
                    occurred_at_ns=ts,
                )
                inbox.enqueue_inbox_item(
                    self.conn,
                    self.company_id,
                    agent_id=agent_id,
                    event_id=ev["event_id"],
                    topic="board:ping",
                    payload={"tag": tag},
                    now_ns=ts,
                )
                claimed = inbox.claim_next_inbox_item(
                    self.conn, self.company_id, agent_id=agent_id, now_ns=ts
                )
                assert claimed is not None
                it, _ = claimed
            return it, CallerPrincipal(
                company_id=self.company_id,
                principal_id=agent_id,
                kind="agent",
                run_id=it.run_id,
                fencing_token=it.fencing_token,
            )

        _alice_item, alice_actor = _claim(alice, "a-sub")
        _bob_item, bob_actor = _claim(bob, "b-sub")

        # Bob registers wildcard broadcast subscriptions on approval:* and timer:*.
        self.assertTrue(
            self.gw.call(
                bob_actor,
                "subscription.upsert",
                {"label": "watch-approvals", "topic_pattern": "approval:*"},
                call_id="c-bob-sub-apr",
            ).ok
        )
        self.assertTrue(
            self.gw.call(
                bob_actor,
                "subscription.upsert",
                {"label": "watch-timers", "topic_pattern": "timer:*"},
                call_id="c-bob-sub-tmr",
            ).ok
        )

        # Alice opens a Board-targeted approval and sets a personal follow_up timer.
        apr_res = self.gw.call(
            alice_actor,
            "approval.create",
            {
                "approval_kind": "board_approval",
                "summary": "CONFIDENTIAL_ALICE_APPROVAL",
                "payload": {"secret": "CONFIDENTIAL_ALICE_APPROVAL"},
            },
            call_id="c-alice-sub-apr",
        )
        self.assertTrue(apr_res.ok, apr_res)
        apr_obj = apr_res.data["approval"]
        dec_res = self.gw.call(
            self.board,
            "approval.decide",
            {
                "approval_id": apr_obj["approval_id"],
                "expected_revision": apr_obj["revision"],
                "decision": "approve",
            },
            call_id="c-board-sub-dec",
        )
        self.assertTrue(dec_res.ok, dec_res)

        tmr_res = self.gw.call(
            alice_actor,
            "timer.create",
            {
                "timer_kind": "follow_up",
                "label": "alice-private-reminder",
                "delay_seconds": 0,
                "note": "CONFIDENTIAL_ALICE_TIMER",
            },
            call_id="c-alice-sub-tmr",
        )
        self.assertTrue(tmr_res.ok, tmr_res)

        t_route = time_ns() + 1_000_000_000
        with write_tx(self.conn):
            timers.TimerScheduler().tick(self.conn, self.company_id, now_ns=t_route)
            events.EventBus().route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=t_route,
            )

        # Bob MUST NOT receive any of Alice's approval:* or timer:* events.
        bob_queued = inbox.list_inbox(
            self.conn, self.company_id, agent_id=bob, states=("queued",)
        )
        bob_topics = [str(r["topic"]) for r in bob_queued]
        self.assertFalse(
            any(t.startswith(("approval:", "timer:")) for t in bob_topics),
            f"Bob unexpectedly received private events: {bob_queued}",
        )

        # Alice DOES receive her own approval:decided and timer:due events.
        alice_queued = inbox.list_inbox(
            self.conn, self.company_id, agent_id=alice, states=("queued",)
        )
        alice_topics = {str(r["topic"]) for r in alice_queued}
        self.assertIn("approval:decided", alice_topics)
        self.assertIn("timer:due", alice_topics)

    def test_binance_fill_id_namespaced_across_symbols_with_same_order_id(
        self,
    ) -> None:
        """Binance numeric orderId reused across BTCUSDT and ETHUSDT books both fills cleanly."""
        import json as _json
        import urllib.parse
        from http.server import BaseHTTPRequestHandler, HTTPServer

        from sourdough.external.connectors.binance import BinanceConnector

        class _SameOrderIdHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                sym = qs.get("symbol", ["BTCUSDT"])[0]
                px = "100.00" if sym == "BTCUSDT" else "50.00"
                body = _json.dumps(
                    {
                        "symbol": sym,
                        "orderId": 42,
                        "status": "FILLED",
                        "side": "BUY",
                        "executedQty": "1.00000000",
                        "cummulativeQuoteQty": px,
                        "fills": [
                            {
                                "price": px,
                                "qty": "1.00000000",
                                "commission": "0.00",
                                "commissionAsset": "USDT",
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _fmt: str, *_args: object) -> None:
                return

        srv = HTTPServer(("127.0.0.1", 0), _SameOrderIdHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            self.vault.put("keychain:binance_dup_id", "k:s")
            bconn = BinanceConnector(base_url=f"http://127.0.0.1:{port}")
            self.gw.register_connector(
                bconn,
                company_id=self.company_id,
                environment="external_test",
                endpoint_allowlist=("127.0.0.1",),
                vault_key_ref="keychain:binance_dup_id",
            )
            self.gw.register_domain(
                TradingDomain(
                    store_path=self.store,
                    connector_plugin="binance",
                    fee_reserve_bps=0,
                ),
                company_id=self.company_id,
            )
            self.assertTrue(
                self.gw.call(
                    self.board,
                    "trading.book.open",
                    {
                        "book_id": "b-bin-dup",
                        "name": "BinDupBook",
                        "environment": "external_test",
                        "initial_cash_minor": 100_000,
                    },
                    call_id="c-bin-dup-open",
                ).ok
            )

            r_btc = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-bin-dup",
                    "instrument_id": "BTC-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 10_000,
                },
                call_id="c-bin-btc-42",
                idempotency_key="c-bin-btc-42",
            )
            self.assertTrue(r_btc.ok, r_btc)
            r_eth = self.gw.call(
                self.board,
                "trading.order.submit",
                {
                    "book_id": "b-bin-dup",
                    "instrument_id": "ETH-USDT",
                    "side": "buy",
                    "quantity": 1,
                    "limit_price_minor": 5_000,
                },
                call_id="c-bin-eth-42",
                idempotency_key="c-bin-eth-42",
            )
            self.assertTrue(r_eth.ok, r_eth)
            self.assertNotEqual(r_btc.data["fill_id"], r_eth.data["fill_id"])

            fills = self.conn.execute(
                "SELECT instrument_id, fill_id FROM trading_fill WHERE company_id = ? AND book_id = 'b-bin-dup'",
                (self.company_id,),
            ).fetchall()
            self.assertEqual(
                {str(r["instrument_id"]) for r in fills}, {"BTC-USDT", "ETH-USDT"}
            )
            positions = self.conn.execute(
                "SELECT instrument_id, net_quantity FROM trading_position WHERE company_id = ? AND book_id = 'b-bin-dup'",
                (self.company_id,),
            ).fetchall()
            self.assertEqual(
                {str(r["instrument_id"]): int(r["net_quantity"]) for r in positions},
                {"BTC-USDT": 1, "ETH-USDT": 1},
            )
            book = self.conn.execute(
                "SELECT cash_minor FROM trading_book WHERE company_id = ? AND book_id = 'b-bin-dup'",
                (self.company_id,),
            ).fetchone()
            self.assertEqual(int(book["cash_minor"]), 100_000 - 10_000 - 5_000)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_revoked_channel_read_grant_blocks_direct_dm_and_mention_delivery(
        self,
    ) -> None:
        """Revoking channel.read prevents EventBus from delivering direct DMs or @mentions."""
        # Create a private DM channel between Board and Founder.
        dm_resp = self.gw.call(
            self.board,
            "channel.create",
            {
                "channel_id": "dm-board-founder-rev",
                "kind": "direct",
                "name": "Board-Founder DM",
                "visibility": "members",
                "members": [self.board_id, self.founder_id],
            },
            call_id="c-rev-dm-create",
        )
        self.assertTrue(dm_resp.ok, dm_resp)

        # Revoke ALL active Grants for Founder so channel.read evaluates False.
        with write_tx(self.conn):
            grants = self.conn.execute(
                'SELECT grant_id FROM "grant" WHERE company_id = ? AND principal_id = ? AND revoked_at_ns IS NULL',
                (self.company_id, self.founder_id),
            ).fetchall()
            for g in grants:
                access.revoke_grant(
                    self.conn,
                    self.company_id,
                    grant_id=str(g["grant_id"]),
                    now_ns=self.t0 + 100,
                )
        self.assertFalse(
            access.evaluate_grant(
                self.conn,
                self.company_id,
                self.founder_id,
                "channel.read",
                "channel:dm-board-founder-rev",
                now_ns=self.t0 + 200,
            )
        )

        # Board sends a confidential DM and a board-channel @mention to Founder.
        post_dm = self.gw.call(
            self.board,
            "channel.post",
            {
                "channel_id": "dm-board-founder-rev",
                "body": "CONFIDENTIAL_BOARD_DM_SECRET",
            },
            call_id="c-rev-dm-post",
        )
        self.assertTrue(post_dm.ok, post_dm)
        post_mention = self.gw.call(
            self.board,
            "channel.post",
            {
                "channel_id": "board",
                "body": f"@{self.founder_id} CONFIDENTIAL_MENTION_SECRET",
            },
            call_id="c-rev-mention-post",
        )
        self.assertTrue(post_mention.ok, post_mention)

        # EventBus MUST NOT enqueue either message into Founder's Inbox.
        with write_tx(self.conn):
            events.EventBus().route(
                self.conn,
                self.company_id,
                enqueue_fn=inbox.enqueue_inbox_item,
                now_ns=self.t0 + 300,
            )
        founder_msgs = [
            it
            for it in inbox.list_inbox(
                self.conn, self.company_id, agent_id=self.founder_id
            )
            if str(it["topic"]).startswith("message:")
        ]
        self.assertEqual(founder_msgs, [])

    def test_gemini_proxy_preserves_thought_signature_and_bills_thinking_tokens(
        self,
    ) -> None:
        """Gemini proxy preserves thoughtSignature across tool turns and bills thoughtsTokenCount."""
        import io
        import json as _json
        from unittest.mock import patch

        from sourdough.company.llm_proxy import (
            _default_gemini_forward,
            _serialize_gemini_contents,
        )

        captured_reqs: list[dict[str, object]] = []
        turn_idx = {"n": 0}

        class _FakeResp:
            def __init__(self, body: dict[str, object]) -> None:
                self._raw = _json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

        def _fake_urlopen(req, timeout=60.0):  # noqa: ANN001, ARG001
            captured_reqs.append(_json.loads(req.data.decode("utf-8")))
            turn_idx["n"] += 1
            if turn_idx["n"] == 1:
                return _FakeResp(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"text": "internal thought", "thought": True},
                                        {
                                            "functionCall": {
                                                "name": "company__status",
                                                "args": {},
                                            },
                                            "thoughtSignature": "opaque-sig-v3-xyz",
                                        },
                                    ],
                                }
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 100,
                            "candidatesTokenCount": 100,
                            "thoughtsTokenCount": 10_000,
                        },
                    }
                )
            return _FakeResp(
                {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [{"text": "Status checked."}],
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 200,
                        "candidatesTokenCount": 20,
                        "thoughtsTokenCount": 0,
                    },
                }
            )

        # Direct forwarder + serializer unit assertion:
        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            turn1 = _default_gemini_forward(
                {
                    "model": "gemini-3-pro-preview",
                    "messages": [{"role": "user", "content": "Check status"}],
                    "tools": [
                        {
                            "name": "company.status",
                            "description": "Status",
                            "input_schema": {"type": "object"},
                        }
                    ],
                },
                "test-gemini-key",
            )
            self.assertEqual(turn1["content"], "")
            self.assertEqual(turn1["usage"]["output_tokens"], 10_100)
            self.assertEqual(turn1["usage"]["thinking_tokens"], 10_000)
            self.assertEqual(
                turn1["tool_calls"][0]["thought_signature"], "opaque-sig-v3-xyz"
            )

            _sys, contents = _serialize_gemini_contents(
                [
                    {"role": "user", "content": "Check status"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": turn1["tool_calls"],
                    },
                    {
                        "role": "tool",
                        "name": "company.status",
                        "content": '{"ok":true}',
                    },
                ],
                {"company.status": "company__status"},
            )
            model_parts = contents[1]["parts"]
            self.assertEqual(model_parts[0]["thoughtSignature"], "opaque-sig-v3-xyz")

        # End-to-end CompanyProxyAdapter -> CompanyLLMProxy -> _default_gemini_forward round trip!
        import urllib.request as _urllib_req

        captured_reqs.clear()
        turn_idx["n"] = 0
        self.vault.put("keychain:gemini_api_key", "test-gemini-key")
        real_urlopen = _urllib_req.urlopen

        def _dispatch_urlopen(req, timeout=60.0):  # noqa: ANN001
            full_url = req.full_url if hasattr(req, "full_url") else str(req)
            if "generativelanguage.googleapis.com" in full_url:
                return _fake_urlopen(req, timeout=timeout)
            return real_urlopen(req, timeout=timeout)

        proxy = CompanyLLMProxy(
            vault=self.vault,
            is_paused_fn=lambda _cid: False,
            verify_run_fn=lambda _c, _a, _r, _f: {
                "provider": "gemini",
                "model": "gemini-2.5-pro",
                "adapter": "company_proxy",
            },
            forwarders={"gemini": _default_gemini_forward},
        )
        proxy_url = proxy.start()
        try:
            item, actor = self._claim_founder_actor()
            desk = LocalDeskHandle.open_for_run(
                Path(
                    str(
                        access.get_principal(
                            self.conn, self.company_id, self.founder_id
                        )["desk_path"]
                    )
                ),
                item.run_id,
            )
            gw_client = DirectGatewayClient(self.gw, actor)
            caps = self.gw.list_capabilities(actor)
            adapter = CompanyProxyAdapter(
                proxy_base_url=proxy_url,
                proxy_auth_token=proxy.auth_token,
                max_turns=4,
            )
            with patch("urllib.request.urlopen", side_effect=_dispatch_urlopen):
                out = adapter.run_shift(
                    item=item,
                    gateway=gw_client,
                    desk=desk,
                    binding=RuntimeBinding(
                        provider="gemini",
                        model="gemini-2.5-pro",
                        adapter="company_proxy",
                        profile_id="default",
                    ),
                    capabilities=caps,
                    system_prompt="You are a test agent.",
                    user_prompt="Check status.",
                    cancel_event=threading.Event(),
                )
            self.assertEqual(out.status, "completed")
            self.assertEqual(out.final_text, "Status checked.")
            self.assertEqual(len(captured_reqs), 2)
            # Second turn request MUST carry thoughtSignature back to Gemini!
            turn2_contents = captured_reqs[1]["contents"]
            model_turns = [c for c in turn2_contents if c.get("role") == "model"]
            self.assertEqual(len(model_turns), 1)
            self.assertEqual(
                model_turns[0]["parts"][0]["thoughtSignature"], "opaque-sig-v3-xyz"
            )
            # Thinking tokens MUST be included in output_tokens and cost_minor!
            self.assertEqual(out.output_tokens, 10_120)
            self.assertGreaterEqual(out.cost_minor, 10)
        finally:
            proxy.stop()
            _ = io.StringIO()

    def test_llm_proxy_enforces_pinned_agent_runtime_binding_before_vault_access(
        self,
    ) -> None:
        """CompanyLLMProxy rejects provider, model, or adapter mismatches before touching Vault."""
        import json as _json
        import urllib.error
        import urllib.request

        vault_lookups: list[str] = []

        class _SpyVault(InMemoryCompanyVault):
            def resolve_secret(self, vault_key_ref: str) -> MaskedSecret:
                vault_lookups.append(vault_key_ref)
                return super().resolve_secret(vault_key_ref)

        spy_vault = _SpyVault(
            {
                "keychain:openai_api_key": "sk-openai-test",
                "keychain:anthropic_api_key": "sk-anth-test",
                "keychain:gemini_api_key": "sk-gem-test",
            }
        )
        bindings = {
            "agent-proxy": {
                "provider": "openai",
                "model": "gpt-6-luna",
                "adapter": "company_proxy",
            },
            "agent-cli": {
                "provider": "gemini",
                "model": "gemini-2.5-pro",
                "adapter": "gemini_cli",
            },
        }
        proxy = CompanyLLMProxy(
            vault=spy_vault,
            is_paused_fn=lambda _cid: False,
            verify_run_fn=lambda _c, agent_id, _r, _f: bindings.get(agent_id, False),
            forwarders={
                "openai": lambda _p, _k: {
                    "content": "ok-openai",
                    "tool_calls": [],
                    "usage": {},
                },
                "anthropic": lambda _p, _k: {
                    "content": "ok-anth",
                    "tool_calls": [],
                    "usage": {},
                },
            },
            gemini_passthrough_forwarder=lambda _v, _m, _meth, _b, _q, _k: (
                200,
                "application/json",
                b'{"candidates":[]}',
            ),
        )
        base_url = proxy.start()
        try:

            def _post_inf(
                agent_id: str, provider: str, model: str
            ) -> tuple[int, dict[str, object]]:
                req = urllib.request.Request(
                    f"{base_url}/v1/inference",
                    data=_json.dumps(
                        {
                            "company_id": self.company_id,
                            "agent_id": agent_id,
                            "run_id": "run-1",
                            "fencing_token": 1,
                            "provider": provider,
                            "model": model,
                            "messages": [{"role": "user", "content": "hi"}],
                        }
                    ).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {proxy.auth_token}",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5.0) as resp:
                        return int(resp.status), _json.loads(
                            resp.read().decode("utf-8")
                        )
                except urllib.error.HTTPError as exc:
                    return int(exc.code), _json.loads(exc.read().decode("utf-8"))

            def _post_gem(agent_id: str, model: str) -> tuple[int, dict[str, object]]:
                req = urllib.request.Request(
                    f"{base_url}/v1/gemini/{self.company_id}/{agent_id}/run-1/1/v1beta/models/{model}:generateContent",
                    data=b'{"contents":[]}',
                    headers={
                        "x-goog-api-key": proxy.auth_token,
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5.0) as resp:
                        return int(resp.status), _json.loads(
                            resp.read().decode("utf-8")
                        )
                except urllib.error.HTTPError as exc:
                    return int(exc.code), _json.loads(exc.read().decode("utf-8"))

            # Wrong provider on /v1/inference -> 403 BEFORE Vault lookup!
            st, body = _post_inf("agent-proxy", "anthropic", "gpt-6-luna")
            self.assertEqual(st, 403)
            self.assertEqual(body["error"], "binding_provider_mismatch")

            # Wrong model on /v1/inference -> 403 BEFORE Vault lookup!
            st, body = _post_inf("agent-proxy", "openai", "gpt-6.2-sol")
            self.assertEqual(st, 403)
            self.assertEqual(body["error"], "binding_model_mismatch")

            # gemini_cli agent attempting /v1/inference (even with Anthropic key!) -> 403 BEFORE Vault lookup!
            st, body = _post_inf("agent-cli", "anthropic", "claude-3-5-sonnet")
            self.assertEqual(st, 403)
            self.assertEqual(body["error"], "binding_adapter_mismatch")

            # gemini_cli agent requesting wrong model on /v1/gemini/... -> 403 BEFORE Vault lookup!
            st, body = _post_gem("agent-cli", "gemini-2.5-flash")
            self.assertEqual(st, 403)
            self.assertEqual(body["error"], "binding_model_mismatch")

            # ZERO Vault lookups occurred across all 4 rejected requests!
            self.assertEqual(vault_lookups, [])

            # Exact pinned bindings succeed cleanly!
            st, _ = _post_inf("agent-proxy", "openai", "gpt-6-luna")
            self.assertEqual(st, 200)
            st, _ = _post_gem("agent-cli", "gemini-2.5-pro")
            self.assertEqual(st, 200)
            self.assertEqual(
                vault_lookups,
                ["keychain:openai_api_key", "keychain:gemini_api_key"],
            )
        finally:
            proxy.stop()

    def test_system_safety_projection_contract_matches_backups_view(self) -> None:
        """system-safety returns checkpoints, restore_receipts, safe_custody_hold, and restrictions."""
        from sourdough.company.control_plane.projections import build_safety_projection

        cp_dir = self.store.parent / "checkpoints"
        cp_dir.mkdir(parents=True, exist_ok=True)
        cp_file = cp_dir / "sourdough-checkpoint-test.zip"
        cp_file.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

        with write_tx(self.conn):
            access.activate_pause(
                self.conn,
                self.company_id,
                triggered_by=self.board_id,
                reason="Pre-backup custody hold",
                scope_ref="company:all",
                cause_category="safety_hold",
                now_ns=self.t0 + 50,
            )

        proj = build_safety_projection(
            self.conn, self.company_id, store_path=self.store
        )
        self.assertEqual(proj["projection"], "system-safety-v1")
        self.assertEqual(proj["checkpoint_count"], 1)
        self.assertEqual(len(proj["checkpoints"]), 1)
        self.assertEqual(
            proj["checkpoints"][0]["archive_name"], "sourdough-checkpoint-test.zip"
        )
        self.assertIsNotNone(proj["latest_checkpoint_ns"])
        self.assertEqual(proj["restore_receipts"], [])
        self.assertIsNone(proj["store_retired"])
        self.assertTrue(proj["has_active_quarantine"])
        self.assertEqual(len(proj["active_restrictions"]), 1)
        self.assertEqual(len(proj["safe_custody_hold"]), 3)

    def test_domain_projection_read_runs_outside_write_tx_without_blocking_pause(
        self,
    ) -> None:
        """Slow domain.projection.read quote lookup never blocks a concurrent Board pause."""
        from sourdough.external.domains.trading.quotes import MarketQuote

        entered = threading.Event()
        release = threading.Event()

        class _SlowQuoteProvider:
            def latest_quote(self, instrument_id: str) -> MarketQuote:
                entered.set()
                release.wait(timeout=5.0)
                return MarketQuote(
                    instrument_id=instrument_id,
                    price_minor_units=10_000,
                    observed_at_ns=time_ns(),
                    source="slow_test",
                )

            def latest_quotes(self, instrument_ids: object) -> dict[str, MarketQuote]:
                return {str(i): self.latest_quote(str(i)) for i in instrument_ids}  # type: ignore[union-attr]

        venue = SandboxVenueConnector(fee_bps=0)
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(
                store_path=self.store,
                quote_provider=_SlowQuoteProvider(),
                fee_reserve_bps=0,
            ),
            company_id=self.company_id,
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-proj", "name": "ProjBook", "initial_cash_minor": 100_000},
            call_id="c-proj-open",
        )
        self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-proj",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 10_000,
            },
            call_id="c-proj-buy",
            idempotency_key="c-proj-buy",
        )

        read_box: list[object] = []

        def _slow_read() -> None:
            read_box.append(
                self.gw.call(
                    self.board,
                    "domain.projection.read",
                    {"domain_name": "trading", "projection_id": "book_summary"},
                    call_id="c-proj-slow-read",
                )
            )

        t = threading.Thread(target=_slow_read, daemon=True)
        t.start()
        self.assertTrue(entered.wait(timeout=3.0))

        # Board pause MUST complete immediately while domain.projection.read is blocked on I/O!
        pause_resp = self.gw.call(
            self.board,
            "pause.activate",
            {"reason": "concurrent pause during projection read"},
            call_id="c-proj-concurrent-pause",
        )
        self.assertTrue(pause_resp.ok, pause_resp)
        release.set()
        t.join(timeout=3.0)
        self.assertEqual(len(read_box), 1)

    def test_fractional_close_zero_basis_omits_zero_inventory_leg_and_connector_env_isolation(
        self,
    ) -> None:
        """Fractional sell rounding carrying_basis to 0 settles cleanly; connectors isolate by environment."""
        from sourdough.foundation.contracts import ConnectorResult

        # 1. Separate connector instances per environment never overwrite each other.
        sbx_calls: list[str] = []
        ext_calls: list[str] = []

        class _TaggedVenue(SandboxVenueConnector):
            def __init__(self, log: list[str]) -> None:
                super().__init__(fee_bps=0)
                self._log = log

            def execute(self, ctx, operation, payload, secret, idempotency_key):  # noqa: ANN001, ANN201
                self._log.append(f"{ctx.environment}:{idempotency_key}")
                return super().execute(ctx, operation, payload, secret, idempotency_key)

        sbx_v = _TaggedVenue(sbx_calls)
        ext_v = _TaggedVenue(ext_calls)
        self.gw.register_connector(
            sbx_v, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_connector(
            ext_v, company_id=self.company_id, environment="external_test"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store, fee_reserve_bps=0),
            company_id=self.company_id,
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {
                "book_id": "b-iso-sbx",
                "name": "IsoSbx",
                "environment": "sandbox",
                "initial_cash_minor": 100_000,
            },
            call_id="c-iso-sbx-open",
        )
        r_sbx = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-iso-sbx",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-iso-sbx-buy",
            idempotency_key="c-iso-sbx-buy",
        )
        self.assertTrue(r_sbx.ok, r_sbx)
        self.assertEqual(sbx_calls, ["sandbox:c-iso-sbx-buy"])
        self.assertEqual(ext_calls, [])

        # 2. Fractional partial close whose allocated carrying_basis rounds to 0 settles cleanly!
        class _FractionalSellVenue(SandboxVenueConnector):
            def execute(self, ctx, operation, payload, secret, idempotency_key):  # noqa: ANN001, ANN201
                if payload.get("side") == "sell":
                    return ConnectorResult(
                        status="settled",
                        external_ref="fill-frac-tiny",
                        payload={
                            "fill_id": "fill-frac-tiny",
                            "order_id": payload["order_id"],
                            "book_id": payload["book_id"],
                            "instrument_id": payload["instrument_id"],
                            "side": "sell",
                            "quantity": 0,
                            "quantity_scaled": 100_000,  # 0.001 units -> 100 * 0.001 = 0 basis
                            "quantity_scale": 100_000_000,
                            "fill_price_minor": 1000,
                            "notional_minor": 1,
                            "fee_minor": 0,
                            "currency": "USD",
                        },
                        fee_minor=0,
                        currency="USD",
                    )
                return super().execute(ctx, operation, payload, secret, idempotency_key)

        self.gw.register_connector(
            _FractionalSellVenue(fee_bps=0),
            company_id=self.company_id,
            environment="sandbox",
        )
        r_sell = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-iso-sbx",
                "instrument_id": "BTC-USDT",
                "side": "sell",
                "quantity": 1,
                "limit_price_minor": 100,
            },
            call_id="c-iso-sbx-tiny-sell",
            idempotency_key="c-iso-sbx-tiny-sell",
        )
        self.assertTrue(r_sell.ok, r_sell)
        self.assertEqual(r_sell.data["status"], "filled")

    def test_mcp_bridge_namespaces_call_ids_and_external_journal_keys_disjoint_from_provider_cost(
        self,
    ) -> None:
        """Separate UDS bridge sessions reuse numeric MCP IDs safely; venue keys never collide with provider_cost."""
        import json as _json
        import urllib.request

        from sourdough.agent.gateway_client import UdsGatewayBridgeServer
        from sourdough.company import ledger

        # 1. Two separate bridge sessions sending call_id="mcp-2" with different bodies both succeed!
        item1, actor1 = self._claim_founder_actor()
        desk = LocalDeskHandle.open_for_run(
            Path(
                str(
                    access.get_principal(self.conn, self.company_id, self.founder_id)[
                        "desk_path"
                    ]
                )
            ),
            item1.run_id,
        )
        gw_cli = DirectGatewayClient(self.gw, actor1)
        b1 = UdsGatewayBridgeServer(gw_cli, desk)
        b2 = UdsGatewayBridgeServer(gw_cli, desk)
        res1 = b1._dispatch(  # noqa: SLF001
            {
                "tool": "channel__post",
                "call_id": "mcp-2",
                "arguments": {"channel_id": "board", "body": "message from shift 1"},
            }
        )
        res2 = b2._dispatch(  # noqa: SLF001
            {
                "tool": "channel__post",
                "call_id": "mcp-2",
                "arguments": {"channel_id": "board", "body": "message from shift 2"},
            }
        )
        self.assertTrue(res1["result"]["ok"], res1)
        self.assertTrue(res2["result"]["ok"], res2)
        self.assertNotEqual(res1["result"]["call_id"], res2["result"]["call_id"])

        # 2. Order using idempotency_key="provider_cost:<run_id>" never blocks real provider_cost posting!
        venue = SandboxVenueConnector(fee_bps=0)
        self.gw.register_connector(
            venue, company_id=self.company_id, environment="sandbox"
        )
        self.gw.register_domain(
            TradingDomain(store_path=self.store, fee_reserve_bps=0),
            company_id=self.company_id,
        )
        self.gw.call(
            self.board,
            "trading.book.open",
            {"book_id": "b-ns", "name": "NsBook", "initial_cash_minor": 100_000},
            call_id="c-ns-open",
        )
        tr = self.gw.call(
            self.board,
            "trading.order.submit",
            {
                "book_id": "b-ns",
                "instrument_id": "BTC-USDT",
                "side": "buy",
                "quantity": 1,
                "limit_price_minor": 100,
                "idempotency_key": f"provider_cost:{item1.run_id}",
            },
            call_id="c-ns-ord",
            idempotency_key=f"provider_cost:{item1.run_id}",
        )
        self.assertTrue(tr.ok, tr)
        with write_tx(self.conn):
            ledger.settle_provider_cost(
                self.conn,
                self.company_id,
                run_id=item1.run_id,
                actor_id=self.founder_id,
                cost_minor=123,
                occurred_at_ns=time_ns(),
            )
        self.assertGreaterEqual(
            ledger.inference_spend_minor(self.conn, self.company_id), 123
        )

        # 3. Proxy accepts registered provider="google_gemini_cli" on /v1/gemini/... passthrough!
        self.vault.put("keychain:gemini_api_key", "sk-gem-cli-test")
        proxy = CompanyLLMProxy(
            vault=self.vault,
            is_paused_fn=lambda _cid: False,
            verify_run_fn=lambda _c, _a, _r, _f: {
                "provider": "google_gemini_cli",
                "model": "gemini-2.5-pro",
                "adapter": "gemini_cli",
            },
            gemini_passthrough_forwarder=lambda _v, _m, _meth, _b, _q, _k: (
                200,
                "application/json",
                b'{"candidates":[]}',
            ),
        )
        base_url = proxy.start()
        try:
            req = urllib.request.Request(
                f"{base_url}/v1/gemini/{self.company_id}/{self.founder_id}/{item1.run_id}/{item1.fencing_token}/v1beta/models/gemini-2.5-pro:generateContent",
                data=b'{"contents":[]}',
                headers={
                    "x-goog-api-key": proxy.auth_token,
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(
                    _json.loads(resp.read().decode("utf-8")), {"candidates": []}
                )
        finally:
            proxy.stop()


if __name__ == "__main__":
    unittest.main()
