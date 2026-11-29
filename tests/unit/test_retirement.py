import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from sourdough.desk.workspace import resolve_desk, save_draft
from sourdough.company.founding import FoundingTerms, found
from sourdough.storage.db import open_writer
from sourdough.collaboration.assets import (
    Selection,
    assign_project,
    publish_selection,
    read_shared_asset,
)
from sourdough.work.claims import DutyRefused, WorkRunClaim, resolve_run
from sourdough.company.retirement import (
    Retirement,
    TERMINATION_SCOPE,
    employment_revision,
    retire_agent,
)
from sourdough.work import (
    RunFenced,
    WorkKernelRefused,
    claim_work_run,
    create_work_item,
)
from sourdough.storage.lease import hold_company_writer


class RetirementFence(unittest.TestCase):
    def test_cutoff_blocks_new_and_stale_runs_but_preserves_the_admitted_asset(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        store = folder / "company.sqlite"
        company = found(
            store, FoundingTerms("retirement", "charter", "manage-company", "profile")
        )
        company_id = company.company_id
        with hold_company_writer(store, company_id) as writer:
            with closing(open_writer(store)) as connection, connection:
                for agent, scope in (
                    ("manager", TERMINATION_SCOPE),
                    ("author", "assessment"),
                    ("peer", "assessment"),
                ):
                    connection.execute(
                        "INSERT INTO agent VALUES (?,?,'profile')", (agent, company_id)
                    )
                    connection.execute(
                        "INSERT INTO standing_grant VALUES (?,?,?)",
                        (f"{agent}-grant", agent, scope),
                    )
                    connection.execute(
                        "INSERT INTO private_desk VALUES (?,'revision')", (agent,)
                    )
                claims = {}
                for agent in ("author", "peer"):
                    duty = f"{agent}-duty"
                    item, _ = create_work_item(
                        connection,
                        company_id=company_id,
                        owner_agent_id=agent,
                        duty_kind="work.assessment_review",
                        source_kind="unit",
                        source_id=duty,
                        work_item_id=duty,
                    )
                    run = claim_work_run(
                        connection,
                        company_id=company_id,
                        work_item_id=item.work_item_id,
                        lease_owner="retirement-test",
                        lease_ttl_ns=3_600 * 10**9,
                    )
                    claims[agent] = WorkRunClaim(
                        company_id=company_id,
                        founder_id=agent,
                        duty_id=duty,
                        run_id=run.run_id,
                        fencing_token=run.fencing_token,
                        grant_id=f"{agent}-grant",
                        grant_scope="assessment",
                        purpose="assessment",
                        execution_profile="profile",
                    )
                create_work_item(
                    connection,
                    company_id=company_id,
                    owner_agent_id="author",
                    duty_kind="work.assessment_review",
                    source_kind="unit",
                    source_id="later",
                    work_item_id="later",
                )
            project = assign_project(
                writer,
                company.grant_id,
                "review",
                ("author", "peer"),
                publishers=("author",),
            )
            draft = save_draft(
                writer,
                claims["author"],
                "assessment",
                name="record",
                content="Approved asset. Private context.",
                expected_revision=None,
            )
            selection = Selection(
                "prior",
                draft.name,
                draft.revision,
                "review",
                project,
                ("peer",),
                0,
                15,
            )
            asset = publish_selection(writer, claims["author"], "assessment", selection)
            revision = employment_revision(writer, "manager", "manager-grant", "author")
            request = Retirement(
                "release", "author", revision, "End the completed assignment."
            )
            with self.assertRaisesRegex(DutyRefused, "Current termination grant"):
                retire_agent(writer, company.founder_id, company.grant_id, request)
            with self.assertRaisesRegex(DutyRefused, "revision changed"):
                retire_agent(
                    writer,
                    "manager",
                    "manager-grant",
                    replace(request, employment_revision="stale"),
                )
            founder_revision = employment_revision(
                writer, "manager", "manager-grant", company.founder_id
            )
            with self.assertRaisesRegex(
                DutyRefused, "Cannot archive the founding owner"
            ):
                retire_agent(
                    writer,
                    "manager",
                    "manager-grant",
                    replace(
                        request,
                        agent_id=company.founder_id,
                        employment_revision=founder_revision,
                    ),
                )
            cutoff = retire_agent(writer, "manager", "manager-grant", request)
            self.assertEqual(cutoff.agent_id, "author")
            self.assertEqual(
                retire_agent(writer, "manager", "manager-grant", request), cutoff
            )
            with self.assertRaisesRegex(DutyRefused, "original request"):
                retire_agent(
                    writer,
                    "manager",
                    "manager-grant",
                    replace(request, reason="Other."),
                )
            with self.assertRaises((DutyRefused, RunFenced)):
                resolve_desk(writer, claims["author"], "assessment")
            with self.assertRaises((DutyRefused, RunFenced)):
                publish_selection(
                    writer,
                    claims["author"],
                    "assessment",
                    replace(selection, request_id="late"),
                )
            self.assertEqual(
                read_shared_asset(writer, claims["peer"], "assessment", asset.asset_id),
                asset,
            )

        with closing(open_writer(store)) as observed, observed:
            self.assertEqual(
                observed.execute(
                    "SELECT cutoff,agent_id,previous_scope FROM agent_archive"
                ).fetchall(),
                [(cutoff.sequence, "author", "assessment")],
            )
            self.assertEqual(
                observed.execute(
                    "SELECT work_item_id,state FROM work_items WHERE owner_agent_id='author' ORDER BY work_item_id"
                ).fetchall(),
                [
                    ("author-duty", "cancelled"),
                    ("later", "cancelled"),
                ],
            )
            historical = resolve_run(observed, claims["author"], allow_inactive=True)
            self.assertEqual(
                (historical.issued_scope, historical.current_scope),
                ("assessment", "revoked"),
            )
            self.assertFalse(historical.is_current)
            with self.assertRaises(WorkKernelRefused):
                claim_work_run(
                    observed,
                    company_id=company_id,
                    work_item_id="later",
                    lease_owner="retirement-test",
                    lease_ttl_ns=3_600 * 10**9,
                )
            self.assertEqual(
                observed.execute("SELECT count(*) FROM shared_publication").fetchone(),
                (1,),
            )

    def test_retired_agent_excluded_from_tier_snapshot_and_blocked_from_cancelling_sandbox_order(
        self,
    ):
        from sourdough.storage.db import open_reader, read_tx
        from sourdough.trading.accounts import open_agent_sandbox
        from sourdough.trading.domain import ExecutionTierRefused
        from sourdough.trading.ledger import (
            cancel_agent_sandbox_order,
            submit_agent_sandbox_order,
        )
        from sourdough.trading.migration import read_execution_tiers_snapshot

        folder = Path(self.enterContext(TemporaryDirectory()))
        store = folder / "company.sqlite"
        leases = folder / "leases"
        company = found(
            store, FoundingTerms("retirement-sbx", "charter", "paper", "profile")
        )
        company_id = company.company_id
        with hold_company_writer(store, company_id, lease_directory=leases) as writer:
            with closing(open_writer(store)) as connection, connection:
                for agent, scope in (
                    ("manager", TERMINATION_SCOPE),
                    ("quant-1", "trading"),
                ):
                    connection.execute(
                        "INSERT INTO agent VALUES (?,?,'profile')", (agent, company_id)
                    )
                    connection.execute(
                        "INSERT INTO standing_grant VALUES (?,?,?)",
                        (f"{agent}-grant", agent, scope),
                    )
                    connection.execute(
                        "INSERT INTO private_desk VALUES (?,'revision')", (agent,)
                    )
            open_agent_sandbox(writer, agent_id="quant-1", account_id="sbx-q1")
            resting = submit_agent_sandbox_order(
                writer,
                agent_id="quant-1",
                action_id="rest-q1",
                instrument_id="BTC-USDT",
                side="buy",
                quantity=1,
                limit_minor_units=90,
                market_price_minor_units=100,
                fill_mode="resting",
            )
            with closing(open_reader(store)) as db, read_tx(db):
                before = read_execution_tiers_snapshot(db, company_id)
            self.assertEqual(
                [s["agent_id"] for s in before["agent_sandboxes"]], ["quant-1"]
            )

            rev = employment_revision(writer, "manager", "manager-grant", "quant-1")
            retire_agent(
                writer,
                "manager",
                "manager-grant",
                Retirement("ret-q1", "quant-1", rev, "Assignment ended."),
            )

            with closing(open_reader(store)) as db, read_tx(db):
                after = read_execution_tiers_snapshot(db, company_id)
            self.assertEqual(after["agent_sandboxes"], [])

            with self.assertRaisesRegex(ExecutionTierRefused, "Retired agent"):
                cancel_agent_sandbox_order(
                    writer, agent_id="quant-1", order_id=resting.order_id
                )
