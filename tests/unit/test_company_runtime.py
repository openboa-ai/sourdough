import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from sourdough.company import FoundingTerms, found
from sourdough.duty_run import count_company_runs, has_turn_capacity
from sourdough.trading.execution import VenueRefused
from sourdough.trading.venue import FixedQuoteVenue
from sourdough.runtime.engine import CompanyRuntime, build_default_registry
from sourdough.runtime.registry import (
    DutyContext,
    DutyDescriptor,
    DutyOutcome,
    RuntimeRefused,
)
from sourdough.trading.venue_coordinator import (
    BoundedVenueCoordinator,
    VenueSegmentPolicy,
)
from sourdough.runtime.work_kernel import (
    claim_work_run,
    create_work_item,
    open_peer_request,
    record_peer_request_read,
    register_responsibility,
    resolve_peer_request,
    set_condition,
)
from sourdough.storage.db import open_reader, open_writer, read_tx, write_tx


class UnifiedCompanyRuntime(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.leases = self.root / "leases"
        self.store = self.root / "company.sqlite"
        self.receipt = found(
            self.store, FoundingTerms("setup", "charter-v1", "manage", "profile-v1")
        )
        self.company_id = self.receipt.company_id
        self.founder_id = self.receipt.founder_id

    def test_duty_registry_guards_duplicates_and_unknown_kinds(self):
        registry = build_default_registry(
            {"work.a": lambda _ctx: DutyOutcome("completed")}
        )
        self.assertEqual(registry.registered_kinds(), ("work.a",))
        with self.assertRaisesRegex(RuntimeRefused, "Duplicate"):
            registry.register(
                DutyDescriptor("work.a", lambda _ctx: DutyOutcome("completed"))
            )
        with self.assertRaisesRegex(RuntimeRefused, "Unregistered"):
            registry.get("work.missing")

    def test_runtime_step_reclaims_evaluates_dispatches_yields_and_wakes(self):
        events: list[tuple[str, int]] = []

        def handle_discovery(ctx: DutyContext) -> DutyOutcome:
            events.append((ctx.work_item.work_item_id, ctx.run.fencing_token))
            if ctx.run.fencing_token == 1:
                return DutyOutcome(
                    disposition="waiting",
                    wait_until_ns=20_000,
                    wait_reason="cooldown",
                )
            return DutyOutcome(
                disposition="completed",
                result={"decision": "verified"},
            )

        registry = build_default_registry({"work.discovery_review": handle_discovery})
        runtime = CompanyRuntime(
            self.store,
            self.company_id,
            registry,
            lease_directory=self.leases,
        )

        # Seed a standing responsibility + armed timer + an expired running claim to reclaim
        with closing(open_writer(self.store)) as conn, write_tx(conn):
            resp = register_responsibility(
                conn,
                company_id=self.company_id,
                owner_agent_id=self.founder_id,
                duty_kind="work.discovery_review",
                remit="Periodic check",
                readable_scope=["shared"],
                now_ns=1_000,
            )
            set_condition(
                conn,
                company_id=self.company_id,
                owner_agent_id=self.founder_id,
                responsibility_id=resp.responsibility_id,
                trigger_kind="timer",
                due_at_ns=5_000,
                now_ns=1_000,
            )
            stale_item, _ = create_work_item(
                conn,
                company_id=self.company_id,
                owner_agent_id=self.founder_id,
                duty_kind="work.discovery_review",
                source_kind="recovery",
                source_id="stale-1",
                now_ns=500,
            )
            stale_run = claim_work_run(
                conn,
                company_id=self.company_id,
                work_item_id=stale_item.work_item_id,
                lease_owner="dead-worker",
                lease_ttl_ns=1_000,
                now_ns=500,
            )

        # Step 1 at t=6_000: fences stale_run, admits condition item, runs both
        summary1 = runtime.step(max_dispatches=4, now_ns=6_000)
        self.assertEqual(summary1.fenced_runs, (stale_run.run_id,))
        self.assertEqual(len(summary1.admitted_items), 1)
        self.assertEqual(len(summary1.executed_runs), 2)
        # stale_item got fencing_token=2 -> completed; admitted item got token=1 -> waiting
        self.assertIn((stale_item.work_item_id, 2), events)
        self.assertIn((summary1.admitted_items[0], 1), events)

        # Step 2 at t=25_000: wakes waiting admitted item -> runs on fencing_token=2 -> settled
        summary2 = runtime.step(
            max_dispatches=4, now_ns=25_000, truncate_wal_on_exit=True
        )
        self.assertEqual(summary2.woken_items, summary1.admitted_items)
        self.assertEqual(len(summary2.executed_runs), 1)
        self.assertIn((summary1.admitted_items[0], 2), events)

        with closing(open_reader(self.store)) as reader, read_tx(reader):
            states = reader.execute(
                "SELECT state FROM work_items WHERE company_id = ? AND duty_kind != 'company.founding'",
                (self.company_id,),
            ).fetchall()
            self.assertEqual(states, [("settled",), ("settled",)])

    def test_bounded_venue_coordinator_enforces_independence_and_segment_bounds(self):
        with self.assertRaises(VenueRefused):
            VenueSegmentPolicy(segment_seconds=7)
        with self.assertRaises(VenueRefused):
            VenueSegmentPolicy(segment_seconds=601)
        with self.assertRaises(VenueRefused):
            VenueSegmentPolicy(segment_seconds=10, drain_margin_seconds=4)
        with self.assertRaises(VenueRefused):
            VenueSegmentPolicy(segment_seconds=8, drain_margin_seconds=8)

        # Same file as company store must be refused
        with self.assertRaises(VenueRefused):
            BoundedVenueCoordinator(self.store, FixedQuoteVenue(self.store))

        venue = FixedQuoteVenue(self.root / "venue.sqlite")
        coordinator = BoundedVenueCoordinator(
            self.store,
            venue,
            policy=VenueSegmentPolicy(segment_seconds=60, drain_margin_seconds=5),
        )
        # 124s splits into 60 + 56 + 8 (never leaving a <8s stub!)
        segments = coordinator.plan_segments(124)
        self.assertEqual([seg.active_seconds for seg in segments], [60, 56, 8])
        self.assertEqual(sum(seg.active_seconds for seg in segments), 124)
        self.assertTrue(all(seg.work_seconds >= 3 for seg in segments))

        # Tight cap (10s): 24s validly partitions as [8, 8, 8]; 14s has no valid [8, 10] split
        tight = BoundedVenueCoordinator(
            self.store,
            venue,
            policy=VenueSegmentPolicy(segment_seconds=10, drain_margin_seconds=5),
        )
        self.assertEqual(
            [seg.active_seconds for seg in tight.plan_segments(24)], [8, 8, 8]
        )
        with self.assertRaisesRegex(VenueRefused, "cannot be partitioned"):
            tight.plan_segments(14)

    def test_runtime_step_releases_agent_slot_on_handler_exception_and_peer_wait(self):
        peer_id = "peer-colleague"
        with closing(open_writer(self.store)) as conn, write_tx(conn):
            conn.execute(
                "INSERT INTO agent VALUES (?, ?, ?)",
                (peer_id, self.company_id, "profile-peer"),
            )
            conn.execute(
                "INSERT INTO standing_grant VALUES ('grant-peer-colleague', ?, 'manage')",
                (peer_id,),
            )
            register_responsibility(
                conn,
                company_id=self.company_id,
                owner_agent_id=peer_id,
                duty_kind="work.peer_response",
                remit="Review founder peer requests",
                readable_scope={
                    "allowed_requesters": [self.founder_id],
                    "evidence_prefixes": ["asset:"],
                },
                now_ns=500,
            )
            item, _ = create_work_item(
                conn,
                company_id=self.company_id,
                owner_agent_id=self.founder_id,
                duty_kind="work.flaky",
                source_kind="manual",
                source_id="flaky-1",
                now_ns=1_000,
            )

        attempts = 0

        def flaky_handler(ctx: DutyContext) -> DutyOutcome:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient tool crash")
            if attempts == 2:
                with closing(open_writer(self.store, lease=ctx.writer)) as conn:
                    with write_tx(conn):
                        open_peer_request(
                            conn,
                            company_id=ctx.company_id,
                            requester_work_item_id=ctx.work_item.work_item_id,
                            requester_run_id=ctx.run.run_id,
                            fencing_token=ctx.run.fencing_token,
                            recipient_agent_id=peer_id,
                            question="Confirm?",
                            expected_decision="yes_no",
                            evidence_refs=["asset:a"],
                            deadline_ns=50_000,
                            request_id="req-in-step",
                            now_ns=ctx.now_ns,
                        )
                return DutyOutcome(disposition="waiting", wait_reason="peer")
            return DutyOutcome(disposition="completed", result={"ok": True})

        def peer_handler(ctx: DutyContext) -> DutyOutcome:
            with closing(open_writer(self.store, lease=ctx.writer)) as conn:
                with write_tx(conn):
                    record_peer_request_read(
                        conn,
                        company_id=ctx.company_id,
                        request_id="req-in-step",
                        actor_id=peer_id,
                        response_run_id=ctx.run.run_id,
                        response_fencing_token=ctx.run.fencing_token,
                        now_ns=ctx.now_ns,
                    )
                    resolve_peer_request(
                        conn,
                        company_id=ctx.company_id,
                        request_id="req-in-step",
                        actor_id=peer_id,
                        resolution_state="answered",
                        response_payload={"answer": "yes"},
                        response_run_id=ctx.run.run_id,
                        response_fencing_token=ctx.run.fencing_token,
                        now_ns=ctx.now_ns,
                    )
            return DutyOutcome(disposition="completed", result={"answered": True})

        runtime = CompanyRuntime(
            self.store,
            self.company_id,
            build_default_registry(
                {
                    "work.flaky": flaky_handler,
                    "work.peer_response": peer_handler,
                }
            ),
            lease_directory=self.leases,
        )

        # Attempt 1 raises -> run marked failed, work item returned to due immediately
        with self.assertRaisesRegex(RuntimeError, "transient tool crash"):
            runtime.step(max_dispatches=2, now_ns=2_000)
        with closing(open_reader(self.store)) as reader, read_tx(reader):
            self.assertEqual(
                reader.execute(
                    "SELECT state FROM work_items WHERE work_item_id = ?",
                    (item.work_item_id,),
                ).fetchone(),
                ("due",),
            )
            self.assertEqual(
                reader.execute(
                    "SELECT COUNT(*) FROM work_runs WHERE status = 'running'"
                ).fetchone()[0],
                0,
            )

        # Attempt 2 opens peer request (already yields to waiting) -> peer answers -> attempt 3 settles!
        s2 = runtime.step(max_dispatches=4, now_ns=3_000)
        self.assertEqual(len(s2.executed_runs), 3)
        with closing(open_reader(self.store)) as reader, read_tx(reader):
            self.assertEqual(
                reader.execute(
                    "SELECT state FROM work_items WHERE work_item_id = ?",
                    (item.work_item_id,),
                ).fetchone(),
                ("settled",),
            )

    def test_hired_agent_turn_allocation_enforced_and_counted_by_work_kernel(self):
        from sourdough.runtime.work_kernel import WorkKernelRefused

        hired_id = "hired-1-turn"
        with closing(open_writer(self.store)) as conn, write_tx(conn):
            conn.execute(
                "INSERT INTO agent VALUES (?, ?, ?)",
                (hired_id, self.company_id, "profile-hired"),
            )
            conn.execute(
                "INSERT INTO standing_grant VALUES ('g-hired', ?, 'assessment')",
                (hired_id,),
            )
            conn.execute(
                "INSERT INTO staffing_authority VALUES (?, 'profile-hired', 'assessment', 1, 1, 'manage')",
                (self.receipt.grant_id,),
            )
            conn.execute(
                """INSERT INTO work_items (
                       work_item_id, company_id, owner_agent_id, duty_kind, state,
                       source_kind, source_id, payload_json, created_at_ns, updated_at_ns
                   ) VALUES ('staffing-duty-1', ?, ?, 'staffing_review', 'settled',
                             'staffing', 'staffing-duty-1', '{}', 10, 10)""",
                (self.company_id, self.receipt.founder_id),
            )
            conn.execute(
                """INSERT INTO work_runs (
                       run_id, company_id, work_item_id, agent_id, duty_kind,
                       status, fencing_token, created_at_ns, updated_at_ns
                   ) VALUES ('staffing-run-1', ?, 'staffing-duty-1', ?, 'staffing_review',
                             'completed', 1, 10, 10)""",
                (self.company_id, self.receipt.founder_id),
            )
            conn.execute(
                "INSERT INTO staffing_assignment VALUES ('staffing-duty-1', ?, '{}', 'rev-1', 10)",
                (self.receipt.grant_id,),
            )
            conn.execute(
                "INSERT INTO staffing_read VALUES ('staffing-run-1', '{}', 'rev-1', 10)"
            )
            conn.execute(
                "INSERT INTO staffing_choice VALUES ('staffing-duty-1', 'staffing-run-1', 'ch-h1', '{}', 100)"
            )
            conn.execute(
                """INSERT INTO hire_receipt VALUES (
                       'req-h1', 'ch-h1', ?, ?, 'g-hired', 1, '{}', 100
                   )""",
                (self.receipt.grant_id, hired_id),
            )
            item1, _ = create_work_item(
                conn,
                company_id=self.company_id,
                owner_agent_id=hired_id,
                duty_kind="work.task",
                source_kind="manual",
                source_id="t1",
                now_ns=1_000,
            )
            item2, _ = create_work_item(
                conn,
                company_id=self.company_id,
                owner_agent_id=hired_id,
                duty_kind="work.task",
                source_kind="manual",
                source_id="t2",
                now_ns=1_001,
            )

        ran: list[str] = []
        runtime = CompanyRuntime(
            self.store,
            self.company_id,
            build_default_registry(
                {
                    "work.task": lambda ctx: (
                        ran.append(ctx.work_item.work_item_id)
                        or DutyOutcome("completed", {"done": True})
                    )
                }
            ),
            lease_directory=self.leases,
        )
        before_runs = count_company_runs(self.store, self.company_id)
        summary = runtime.step(max_dispatches=4, now_ns=2_000)
        self.assertEqual(ran, [item1.work_item_id])
        self.assertEqual(summary.blocked_items, (item2.work_item_id,))
        self.assertEqual(
            count_company_runs(self.store, self.company_id), before_runs + 1
        )

        # Direct claim_work_run and has_turn_capacity must also refuse item2
        with closing(open_writer(self.store)) as conn:
            self.assertFalse(has_turn_capacity(conn, hired_id))
            with self.assertRaisesRegex(WorkKernelRefused, "remaining turn allocation"):
                with write_tx(conn):
                    claim_work_run(
                        conn,
                        company_id=self.company_id,
                        work_item_id=item2.work_item_id,
                        lease_owner="direct-worker",
                        lease_ttl_ns=10_000,
                        now_ns=2_500,
                    )

    def test_revoked_standing_grant_refuses_kernel_claim_and_runtime_dispatch(self):
        from sourdough.runtime.work_kernel import WorkKernelRefused

        with closing(open_writer(self.store)) as conn, write_tx(conn):
            item, _ = create_work_item(
                conn,
                company_id=self.company_id,
                owner_agent_id=self.founder_id,
                duty_kind="work.guarded",
                source_kind="manual",
                source_id="g1",
                now_ns=1_000,
            )
            conn.execute(
                "UPDATE standing_grant SET scope = 'revoked' WHERE agent_id = ?",
                (self.founder_id,),
            )

        executed = False

        def guarded_handler(_ctx: DutyContext) -> DutyOutcome:
            nonlocal executed
            executed = True
            return DutyOutcome("completed")

        runtime = CompanyRuntime(
            self.store,
            self.company_id,
            build_default_registry({"work.guarded": guarded_handler}),
            lease_directory=self.leases,
        )
        summary = runtime.step(max_dispatches=2, now_ns=2_000)
        self.assertFalse(executed)
        self.assertEqual(summary.executed_runs, ())
        self.assertEqual(summary.blocked_items, (item.work_item_id,))

        with closing(open_writer(self.store)) as conn:
            with self.assertRaisesRegex(WorkKernelRefused, "no active standing grant"):
                with write_tx(conn):
                    claim_work_run(
                        conn,
                        company_id=self.company_id,
                        work_item_id=item.work_item_id,
                        lease_owner="direct-worker",
                        lease_ttl_ns=10_000,
                        now_ns=2_500,
                    )

    def test_single_active_agent_exclusion_and_expired_peer_response_skip(self):
        from sourdough.runtime.work_kernel import WorkKernelRefused

        with closing(open_writer(self.store)) as conn, write_tx(conn):
            conn.execute(
                "UPDATE standing_grant SET scope = 'paper' WHERE agent_id = ?",
                (self.founder_id,),
            )
            kernel_item, _ = create_work_item(
                conn,
                company_id=self.company_id,
                owner_agent_id=self.founder_id,
                duty_kind="work.active",
                source_kind="manual",
                source_id="a1",
                now_ns=1_000,
            )
            second_item, _ = create_work_item(
                conn,
                company_id=self.company_id,
                owner_agent_id=self.founder_id,
                duty_kind="work.other",
                source_kind="manual",
                source_id="a2",
                now_ns=1_001,
            )
            active_run = claim_work_run(
                conn,
                company_id=self.company_id,
                work_item_id=kernel_item.work_item_id,
                lease_owner="kernel-worker",
                lease_ttl_ns=60_000,
                now_ns=1_100,
            )
            # Claiming a second work item while another run is active for the same Agent MUST fail
            with self.assertRaisesRegex(WorkKernelRefused, "active running execution"):
                claim_work_run(
                    conn,
                    company_id=self.company_id,
                    work_item_id=second_item.work_item_id,
                    lease_owner="kernel-worker-2",
                    lease_ttl_ns=60_000,
                    now_ns=1_150,
                )

            # Yield kernel run to peer wait, then claim second_item -> kernel must exclude founder from resuming
            peer_id = "peer-expired"
            conn.execute(
                "INSERT INTO agent VALUES (?, ?, ?)",
                (peer_id, self.company_id, "profile-peer"),
            )
            conn.execute(
                "INSERT INTO standing_grant VALUES ('grant-peer-exp', ?, 'manage')",
                (peer_id,),
            )
            register_responsibility(
                conn,
                company_id=self.company_id,
                owner_agent_id=peer_id,
                duty_kind="work.peer_response",
                remit="Review founder peer requests",
                readable_scope={
                    "allowed_requesters": [self.founder_id],
                    "evidence_prefixes": ["asset:"],
                },
                now_ns=500,
            )
            open_peer_request(
                conn,
                company_id=self.company_id,
                requester_work_item_id=kernel_item.work_item_id,
                requester_run_id=active_run.run_id,
                fencing_token=active_run.fencing_token,
                recipient_agent_id=peer_id,
                question="Too late?",
                expected_decision="yes_no",
                evidence_refs=[],
                deadline_ns=5_000,
                request_id="req-expired-step",
                now_ns=1_200,
            )
            claim_work_run(
                conn,
                company_id=self.company_id,
                work_item_id=second_item.work_item_id,
                lease_owner="kernel-worker-2",
                lease_ttl_ns=60_000,
                now_ns=1_300,
            )

        peer_ran = False
        founder_ran = False

        def peer_handler(_ctx: DutyContext) -> DutyOutcome:
            nonlocal peer_ran
            peer_ran = True
            return DutyOutcome("completed")

        def founder_handler(_ctx: DutyContext) -> DutyOutcome:
            nonlocal founder_ran
            founder_ran = True
            return DutyOutcome("completed")

        runtime = CompanyRuntime(
            self.store,
            self.company_id,
            build_default_registry(
                {
                    "work.active": founder_handler,
                    "work.peer_response": peer_handler,
                }
            ),
            lease_directory=self.leases,
        )
        # Step past peer deadline:
        # 1) Peer request expires & cancels response item -> peer_handler MUST NOT run
        # 2) Founder still has active second_item run -> founder_handler MUST NOT run either
        s_exp = runtime.step(max_dispatches=4, now_ns=10_000)
        self.assertFalse(peer_ran)
        self.assertFalse(founder_ran)
        self.assertEqual(s_exp.executed_runs, ())
        with closing(open_writer(self.store)) as conn:
            with self.assertRaisesRegex(WorkKernelRefused, "active running execution"):
                with write_tx(conn):
                    claim_work_run(
                        conn,
                        company_id=self.company_id,
                        work_item_id=kernel_item.work_item_id,
                        lease_owner="direct-worker",
                        lease_ttl_ns=10_000,
                        now_ns=10_100,
                    )

    def test_runtime_step_refreshes_clock_between_dispatches_and_during_handler_commits(
        self,
    ):
        from sourdough.runtime.work_kernel import WorkKernelRefused

        peer_id = "peer-clock"
        with closing(open_writer(self.store)) as conn, write_tx(conn):
            conn.execute(
                "INSERT INTO agent VALUES (?, ?, ?)",
                (peer_id, self.company_id, "profile-peer"),
            )
            conn.execute(
                "INSERT INTO standing_grant VALUES ('grant-peer-clock', ?, 'manage')",
                (peer_id,),
            )
            register_responsibility(
                conn,
                company_id=self.company_id,
                owner_agent_id=peer_id,
                duty_kind="work.peer_response",
                remit="Review peer requests",
                readable_scope={
                    "allowed_requesters": [self.founder_id],
                    "evidence_prefixes": ["asset:"],
                },
                now_ns=500,
            )
            item_first, _ = create_work_item(
                conn,
                company_id=self.company_id,
                owner_agent_id=self.founder_id,
                duty_kind="work.slow_first",
                source_kind="manual",
                source_id="sf1",
                now_ns=1_000,
            )

        # Case 1: Handler 1 opens a peer request (deadline 5_000) and advances the clock
        # past 5_000 before returning; the next dispatch in the SAME step() MUST see
        # fresh clock >= 5_000, cancel the expired response item, and skip peer_handler!
        now = [2_000]
        peer_called = False

        def slow_first(ctx: DutyContext) -> DutyOutcome:
            with closing(open_writer(self.store, lease=ctx.writer)) as conn:
                with write_tx(conn):
                    open_peer_request(
                        conn,
                        company_id=ctx.company_id,
                        requester_work_item_id=ctx.work_item.work_item_id,
                        requester_run_id=ctx.run.run_id,
                        fencing_token=ctx.run.fencing_token,
                        recipient_agent_id=peer_id,
                        question="Fast answer?",
                        expected_decision="yes_no",
                        evidence_refs=[],
                        deadline_ns=5_000,
                        request_id="req-clock-1",
                        now_ns=ctx.now_ns,
                    )
            now[0] = 6_000  # elapsed past deadline before next dispatch
            return DutyOutcome(disposition="waiting", wait_reason="peer")

        def peer_handler(_ctx: DutyContext) -> DutyOutcome:
            nonlocal peer_called
            peer_called = True
            return DutyOutcome("completed")

        runtime1 = CompanyRuntime(
            self.store,
            self.company_id,
            build_default_registry(
                {
                    "work.slow_first": slow_first,
                    "work.peer_response": peer_handler,
                }
            ),
            lease_ttl_ns=10_000,
            lease_directory=self.leases,
            clock=lambda: now[0],
        )
        runtime1.step(max_dispatches=4)
        self.assertFalse(peer_called)

        # Case 2: Peer handler starts before deadline, advances clock past deadline during
        # execution, and attempts resolve_peer_request(..., now_ns=ctx.now_ns) -> MUST fail!
        now2 = [10_000]
        with closing(open_writer(self.store)) as conn, write_tx(conn):
            item2, _ = create_work_item(
                conn,
                company_id=self.company_id,
                owner_agent_id=self.founder_id,
                duty_kind="work.opener",
                source_kind="manual",
                source_id="op2",
                now_ns=9_000,
            )
            run2 = claim_work_run(
                conn,
                company_id=self.company_id,
                work_item_id=item2.work_item_id,
                lease_owner="opener",
                lease_ttl_ns=20_000,
                now_ns=9_500,
            )
            open_peer_request(
                conn,
                company_id=self.company_id,
                requester_work_item_id=item2.work_item_id,
                requester_run_id=run2.run_id,
                fencing_token=run2.fencing_token,
                recipient_agent_id=peer_id,
                question="Do not exceed deadline",
                expected_decision="yes_no",
                evidence_refs=[],
                deadline_ns=15_000,
                request_id="req-clock-2",
                now_ns=9_600,
            )

        def slow_peer_handler(ctx: DutyContext) -> DutyOutcome:
            # Advance clock past deadline (15_000) while handler is executing
            now2[0] = 16_000
            with closing(open_writer(self.store, lease=ctx.writer)) as conn:
                with write_tx(conn):
                    resolve_peer_request(
                        conn,
                        company_id=ctx.company_id,
                        request_id="req-clock-2",
                        actor_id=peer_id,
                        resolution_state="answered",
                        response_payload={"answer": "too-late"},
                        response_run_id=ctx.run.run_id,
                        response_fencing_token=ctx.run.fencing_token,
                        now_ns=ctx.now_ns,
                    )
            return DutyOutcome("completed")

        runtime2 = CompanyRuntime(
            self.store,
            self.company_id,
            build_default_registry(
                {
                    "work.slow_first": lambda _ctx: DutyOutcome("completed"),
                    "work.peer_response": slow_peer_handler,
                }
            ),
            lease_ttl_ns=5_000,
            lease_directory=self.leases,
            clock=lambda: now2[0],
        )
        with self.assertRaisesRegex(WorkKernelRefused, "deadline has elapsed"):
            runtime2.step(max_dispatches=2)
        with closing(open_reader(self.store)) as reader, read_tx(reader):
            self.assertEqual(
                reader.execute(
                    "SELECT state FROM work_peer_requests WHERE request_id = 'req-clock-2'"
                ).fetchone(),
                ("open",),
            )
            self.assertEqual(
                reader.execute(
                    "SELECT state FROM work_items WHERE work_item_id = ?",
                    (item2.work_item_id,),
                ).fetchone(),
                ("waiting",),
            )

    def test_run_bound_handler_enforces_independent_process_guard(self):
        class _Guard:
            def __init__(self, reject: bool) -> None:
                self.reject = reject
                self.checked: list[Path] = []

            def require_independent_from(self, company_store: Path) -> None:
                self.checked.append(company_store)
                if self.reject:
                    raise RuntimeRefused("process not independent")

        runtime = CompanyRuntime(
            self.store,
            self.company_id,
            build_default_registry(
                {"work.bound": lambda _ctx: DutyOutcome("completed")}
            ),
            lease_directory=self.leases,
        )
        executed = False

        def _handler(_writer):
            nonlocal executed
            executed = True
            return "ok"

        bad_guard = _Guard(reject=True)
        with self.assertRaisesRegex(RuntimeRefused, "process not independent"):
            runtime.run_bound_handler(
                "work.bound", _handler, process_guard=bad_guard, now_ns=1_000
            )
        self.assertEqual(bad_guard.checked, [self.store.absolute()])
        self.assertFalse(executed)

        good_guard = _Guard(reject=False)
        self.assertEqual(
            runtime.run_bound_handler(
                "work.bound", _handler, process_guard=good_guard, now_ns=2_000
            ),
            "ok",
        )
        self.assertEqual(good_guard.checked, [self.store.absolute()])
        self.assertTrue(executed)

    def test_wake_priority_ordering_and_duplicate_signal_coalescing(self):
        from sourdough.runtime.work_kernel import (
            arm_result_continuation,
            complete_work_run,
            evaluate_conditions,
            record_work_decision,
        )
        from sourdough.storage.kernel import append_audit_event
        from sourdough.writer_lease import hold_company_writer

        execution_order: list[tuple[str, str]] = []
        with hold_company_writer(
            self.store, self.company_id, lease_directory=self.leases
        ) as writer:
            with closing(open_writer(self.store, lease=writer)) as db, write_tx(db):
                db.execute(
                    "INSERT INTO agent VALUES (?, ?, ?)",
                    ("peer-p", self.company_id, "profile-v1"),
                )
                db.execute(
                    "INSERT INTO standing_grant VALUES (?, ?, ?)",
                    ("grant-peer-p", "peer-p", "manage"),
                )
                db.execute(
                    "INSERT INTO private_desk VALUES (?, ?)",
                    ("peer-p", "desk-peer-p"),
                )
                # Earlier discretionary dreaming (t=100) and discovery_review (t=150)
                dream_item, _ = create_work_item(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=self.founder_id,
                    duty_kind="work.dreaming",
                    source_kind="manual",
                    source_id="prio-dream",
                    now_ns=100,
                )
                disc_item, _ = create_work_item(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=self.founder_id,
                    duty_kind="work.discovery_review",
                    source_kind="manual",
                    source_id="prio-disc",
                    now_ns=150,
                )
                # Later mandatory assessment_review (t=200) and result_dep continuation (t=210)
                assess_item, _ = create_work_item(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=self.founder_id,
                    duty_kind="work.assessment_review",
                    source_kind="manual",
                    source_id="prio-assess",
                    now_ns=200,
                )
                dep_parent, _ = create_work_item(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=self.founder_id,
                    duty_kind="work.discovery_review",
                    source_kind="manual",
                    source_id="prio-dep-parent",
                    now_ns=50,
                )
                dep_run = claim_work_run(
                    db,
                    company_id=self.company_id,
                    work_item_id=dep_parent.work_item_id,
                    lease_owner="seed",
                    lease_ttl_ns=60_000_000_000,
                    now_ns=60,
                )
                record_work_decision(
                    db,
                    company_id=self.company_id,
                    agent_id=self.founder_id,
                    work_item_id=dep_parent.work_item_id,
                    run_id=dep_run.run_id,
                    fencing_token=dep_run.fencing_token,
                    action_kind="noop",
                    rationale="Prerequisite committed",
                    evidence=(),
                    action_id="act-prio-dep",
                    decision_at_ns=70,
                )
                complete_work_run(
                    db,
                    dep_run.run_id,
                    dep_run.fencing_token,
                    outcome={"ok": True},
                    now_ns=80,
                )
                append_audit_event(
                    db,
                    company_id=self.company_id,
                    domain="work",
                    entity_type="shared_publication",
                    entity_id="asset-dep-1",
                    event_type="asset.published",
                    actor_id="peer-p",
                    payload={"asset_id": "asset-dep-1", "revision": "r1"},
                    recorded_at_ns=85,
                )
                cont_cond = arm_result_continuation(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=self.founder_id,
                    dependency_asset_id="asset-dep-1",
                    due_at_ns=210,
                    now_ns=90,
                    work_item_id=dep_parent.work_item_id,
                )
                # Later peer_response (t=220) and Board directives (t=230, t=240)
                peer_item, _ = create_work_item(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=self.founder_id,
                    duty_kind="work.peer_response",
                    source_kind="manual",
                    source_id="prio-peer",
                    now_ns=220,
                )
                board_item, _ = create_work_item(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=self.founder_id,
                    duty_kind="board.apply_decision",
                    source_kind="board",
                    source_id="prio-board",
                    now_ns=230,
                )
                ceo_item, _ = create_work_item(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=self.founder_id,
                    duty_kind="ceo.respond_message",
                    source_kind="board",
                    source_id="prio-ceo",
                    now_ns=240,
                )
                admitted = evaluate_conditions(db, self.company_id, now_ns=250)
                self.assertEqual(len(admitted), 1)
                self.assertEqual(admitted[0].source_id, cont_cond.condition_id)
                cont_item = admitted[0]

        def _rec(ctx: DutyContext) -> DutyOutcome:
            execution_order.append(
                (ctx.work_item.duty_kind, ctx.work_item.work_item_id)
            )
            return DutyOutcome("completed")

        registry = build_default_registry(
            {
                "ceo.respond_message": _rec,
                "board.apply_decision": _rec,
                "work.peer_response": _rec,
                "work.assessment_review": _rec,
                "work.discovery_review": _rec,
                "work.dreaming": _rec,
            }
        )
        runtime = CompanyRuntime(
            self.store, self.company_id, registry, lease_directory=self.leases
        )
        for idx in range(7):
            runtime.step(max_dispatches=1, now_ns=300 + idx)

        self.assertEqual(
            [wid for _, wid in execution_order],
            [
                board_item.work_item_id,
                ceo_item.work_item_id,
                peer_item.work_item_id,
                assess_item.work_item_id,
                cont_item.work_item_id,
                disc_item.work_item_id,
                dream_item.work_item_id,
            ],
        )

        # Duplicate signal coalescing: rapid asset.published events coalesce onto one work item
        with hold_company_writer(
            self.store, self.company_id, lease_directory=self.leases
        ) as writer:
            with closing(open_writer(self.store, lease=writer)) as db, write_tx(db):
                resp = register_responsibility(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=self.founder_id,
                    duty_kind="work.discovery_review",
                    remit="Watch proj-prio asset",
                    readable_scope={"projects": ["proj-prio"]},
                    now_ns=500,
                )
                set_condition(
                    db,
                    company_id=self.company_id,
                    owner_agent_id=self.founder_id,
                    responsibility_id=resp.responsibility_id,
                    trigger_kind="shared_asset_revision",
                    source_identity="asset-coalesce",
                    cooldown_ns=1,
                    now_ns=500,
                )
                for rev_idx in (1, 2):
                    append_audit_event(
                        db,
                        company_id=self.company_id,
                        domain="work",
                        entity_type="shared_publication",
                        entity_id="asset-coalesce",
                        event_type="asset.published",
                        actor_id="peer-p",
                        payload={
                            "asset_id": "asset-coalesce",
                            "revision": f"rev-{rev_idx}",
                        },
                        recorded_at_ns=510 + rev_idx,
                    )
                items = evaluate_conditions(db, self.company_id, now_ns=530)
                self.assertEqual(len(items), 1)
                append_audit_event(
                    db,
                    company_id=self.company_id,
                    domain="work",
                    entity_type="shared_publication",
                    entity_id="asset-coalesce",
                    event_type="asset.published",
                    actor_id="peer-p",
                    payload={"asset_id": "asset-coalesce", "revision": "rev-3"},
                    recorded_at_ns=540,
                )
                items2 = evaluate_conditions(db, self.company_id, now_ns=550)
                self.assertEqual(items2, ())
                due_disc = db.execute(
                    """SELECT COUNT(*), payload_json
                       FROM work_items
                       WHERE company_id = ? AND owner_agent_id = ?
                         AND duty_kind = 'work.discovery_review' AND state = 'due'""",
                    (self.company_id, self.founder_id),
                ).fetchone()
                self.assertEqual(due_disc[0], 1)
                self.assertIn("coalesced_revisions", str(due_disc[1]))
