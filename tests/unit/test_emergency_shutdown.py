"""Unit and integration tests for Top-Bar System Controls & Emergency Kill Switch (R1-R4)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from time import monotonic, time_ns

from sourdough.company.founding import FoundingTerms, found
from sourdough.company.governance import (
    BOARD_CONTROL_ROLE,
    BOARD_VIEWER_ROLE,
    EMERGENCY_SHUTDOWN,
    SYSTEM_CONTROL_COMMAND,
    BoardControlConflict,
    BoardControlForbidden,
    apply_company_restriction,
    bind_board_principal,
    clear_company_restriction,
    execute_emergency_shutdown,
)
from sourdough.ipc.client import ControlPlaneClient
from sourdough.ipc.server import CompanyDaemon
from sourdough.resident import ResidentCompanyService
from sourdough.runtime.engine import CompanyRuntime
from sourdough.runtime.registry import (
    DutyContext,
    DutyDescriptor,
    DutyOutcome,
    DutyRegistry,
)
from sourdough.storage.db import open_reader, read_tx, write_uow
from sourdough.storage.lease import hold_company_writer
from sourdough.work import (
    claim_work_run,
    create_work_item,
    yield_run_to_wait,
)


class TestEmergencyShutdown(unittest.TestCase):
    def _found_company(
        self,
        root: Path,
        *,
        bind_control: bool = True,
        bind_viewer: bool = False,
    ) -> tuple[Path, Path, Path, str, str]:
        store = root / "co.sqlite"
        leases = root / "leases"
        sock_dir = root / "s"
        leases.mkdir(mode=0o700, parents=True, exist_ok=True)
        sock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        receipt = found(
            store,
            FoundingTerms(
                "kill-switch-test",
                "charter-v1",
                "manage-company",
                "profile-v1",
                company_name="Kill Switch Test Co",
            ),
        )
        with hold_company_writer(
            store, receipt.company_id, lease_directory=leases
        ) as writer:
            if bind_control:
                bind_board_principal(
                    writer,
                    principal_id="board-owner",
                    role_name=BOARD_CONTROL_ROLE,
                    scope_ref="company:all",
                )
            if bind_viewer:
                bind_board_principal(
                    writer,
                    principal_id="board-auditor",
                    role_name=BOARD_VIEWER_ROLE,
                    scope_ref="company:all",
                )
        return store, leases, sock_dir, receipt.company_id, receipt.founder_id

    def test_rbac_and_charter_precondition_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sd-ks-") as raw:
            root = Path(raw)
            store, leases, _sock, cid, _fid = self._found_company(
                root, bind_control=False
            )
            # Bootstrap-locked company must refuse emergency_shutdown.
            with hold_company_writer(store, cid, lease_directory=leases) as writer:
                with self.assertRaises(BoardControlForbidden):
                    execute_emergency_shutdown(
                        writer,
                        command_id="cmd-locked-1",
                        charter_revision="charter-v1",
                        restriction_id="kill-switch-1",
                        reason="Locked attempt",
                        principal_hint="board-owner",
                    )

                bind_board_principal(
                    writer,
                    principal_id="board-owner",
                    role_name=BOARD_CONTROL_ROLE,
                )
                bind_board_principal(
                    writer,
                    principal_id="board-auditor",
                    role_name=BOARD_VIEWER_ROLE,
                )
                # Viewer role must be refused.
                with self.assertRaises(BoardControlForbidden):
                    execute_emergency_shutdown(
                        writer,
                        command_id="cmd-viewer-1",
                        charter_revision="charter-v1",
                        restriction_id="kill-switch-2",
                        reason="Viewer attempt",
                        principal_hint="board-auditor",
                    )

                # Wrong charter revision records denied receipt without side effects.
                denied = execute_emergency_shutdown(
                    writer,
                    command_id="cmd-wrong-charter",
                    charter_revision="charter-stale",
                    restriction_id="kill-switch-3",
                    reason="Stale charter attempt",
                    principal_hint="board-owner",
                )
                self.assertEqual(denied.state, "denied")
                self.assertEqual(denied.denial_code, "conflicting_revision")

            with closing(open_reader(store)) as db, read_tx(db):
                active_count = db.execute(
                    "SELECT COUNT(*) FROM restriction_cause WHERE company_id = ? AND active = 1",
                    (cid,),
                ).fetchone()[0]
                self.assertEqual(active_count, 0)

    def test_atomic_pause_interrupts_all_active_runs_and_replays_idempotently(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="sd-ks-") as raw:
            root = Path(raw)
            store, leases, _sock, cid, fid = self._found_company(root)
            now = time_ns()

            with hold_company_writer(store, cid, lease_directory=leases) as writer:
                with write_uow(writer) as db:
                    # Create one waiting run first, then one active running run.
                    item_wait, _ = create_work_item(
                        db,
                        company_id=cid,
                        owner_agent_id=fid,
                        duty_kind="work.handoff_followup",
                        source_kind="manual",
                        source_id="src-wait",
                        dedupe_key="ks-wait-1",
                        now_ns=now,
                    )
                    run_waiting = claim_work_run(
                        db,
                        company_id=cid,
                        work_item_id=item_wait.work_item_id,
                        lease_owner="worker-b",
                        lease_ttl_ns=60_000_000_000,
                        now_ns=now,
                    )
                    yield_run_to_wait(
                        db,
                        run_waiting.run_id,
                        run_waiting.fencing_token,
                        wait_until_ns=now + 60_000_000_000,
                        reason="waiting_for_peer",
                        now_ns=now + 10,
                    )
                    item_run, _ = create_work_item(
                        db,
                        company_id=cid,
                        owner_agent_id=fid,
                        duty_kind="work.discovery_review",
                        source_kind="manual",
                        source_id="src-run",
                        dedupe_key="ks-run-1",
                        now_ns=now + 20,
                    )
                    run_active = claim_work_run(
                        db,
                        company_id=cid,
                        work_item_id=item_run.work_item_id,
                        lease_owner="worker-a",
                        lease_ttl_ns=60_000_000_000,
                        now_ns=now + 20,
                    )

                outcome = execute_emergency_shutdown(
                    writer,
                    command_id="cmd-ks-001",
                    charter_revision="charter-v1",
                    restriction_id="kill-switch-halt",
                    reason="Board emergency kill switch",
                    principal_hint="board-owner",
                    now_ns=now + 100,
                )
                self.assertEqual(outcome.state, "applied")
                self.assertEqual(outcome.disposition, "applied")
                self.assertEqual(outcome.result["restriction_id"], "kill-switch-halt")
                self.assertEqual(outcome.result["interrupted_count"], 2)
                self.assertEqual(
                    set(outcome.result["interrupted_run_ids"]),
                    {run_active.run_id, run_waiting.run_id},
                )

                # Idempotent replay with identical inputs returns exact persisted receipt
                # and does NOT invoke on_fresh_apply again.
                fresh_calls: list[int] = []
                replayed = execute_emergency_shutdown(
                    writer,
                    command_id="cmd-ks-001",
                    charter_revision="charter-v1",
                    restriction_id="kill-switch-halt",
                    reason="Board emergency kill switch",
                    principal_hint="board-owner",
                    now_ns=now + 200,
                    on_fresh_apply=lambda: fresh_calls.append(1),
                )
                self.assertEqual(replayed.state, "applied")
                self.assertEqual(replayed.recorded_at_ns, outcome.recorded_at_ns)
                self.assertEqual(replayed.result["interrupted_count"], 2)
                self.assertEqual(fresh_calls, [])

                # Conflicting payload with same command_id must raise conflict.
                with self.assertRaises(BoardControlConflict):
                    execute_emergency_shutdown(
                        writer,
                        command_id="cmd-ks-001",
                        charter_revision="charter-v1",
                        restriction_id="kill-switch-halt",
                        reason="Different reason",
                        principal_hint="board-owner",
                        now_ns=now + 300,
                    )

            with closing(open_reader(store)) as db, read_tx(db):
                rest = db.execute(
                    """SELECT cause_category, scope_ref, active, operator_releasable
                       FROM restriction_cause
                       WHERE company_id = ? AND restriction_id = 'kill-switch-halt'""",
                    (cid,),
                ).fetchone()
                self.assertEqual(rest, ("emergency_shutdown", "company:all", 1, 1))

                statuses = {
                    row[0]: (row[1], row[2])
                    for row in db.execute(
                        "SELECT run_id, status, lease_owner FROM work_runs WHERE company_id = ?",
                        (cid,),
                    ).fetchall()
                }
                self.assertEqual(statuses[run_active.run_id], ("cancelled", None))
                self.assertEqual(statuses[run_waiting.run_id], ("cancelled", None))

                events = [
                    row[0]
                    for row in db.execute(
                        "SELECT event_type FROM audit_event WHERE company_id = ?",
                        (cid,),
                    ).fetchall()
                ]
                self.assertIn("governance.emergency_shutdown_initiated", events)
                self.assertEqual(events.count("work.run_interrupted"), 2)

    def test_runtime_safe_paused_restart_gating_and_resume(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sd-ks-") as raw:
            root = Path(raw)
            store, leases, _sock, cid, fid = self._found_company(root)
            executed_kinds: list[str] = []

            registry = DutyRegistry()
            for kind in ("ceo.respond_message", "work.discovery_review"):

                def _make_handler(duty_name: str):
                    def _run(_ctx: DutyContext) -> DutyOutcome:
                        executed_kinds.append(duty_name)
                        return DutyOutcome(disposition="settled", result={"ok": True})

                    return _run

                registry.register(
                    DutyDescriptor(duty_kind=kind, execute=_make_handler(kind))
                )

            with hold_company_writer(store, cid, lease_directory=leases) as writer:
                with write_uow(writer) as db:
                    create_work_item(
                        db,
                        company_id=cid,
                        owner_agent_id=fid,
                        duty_kind="ceo.respond_message",
                        source_kind="manual",
                        source_id="msg-1",
                        dedupe_key="gate-msg-1",
                    )
                    create_work_item(
                        db,
                        company_id=cid,
                        owner_agent_id=fid,
                        duty_kind="work.discovery_review",
                        source_kind="manual",
                        source_id="disc-1",
                        dedupe_key="gate-disc-1",
                    )

                # Apply emergency_shutdown -> runtime must claim ZERO items on restart.
                execute_emergency_shutdown(
                    writer,
                    command_id="cmd-ks-gate",
                    charter_revision="charter-v1",
                    restriction_id="kill-switch-gate",
                    reason="Halt before restart",
                    principal_hint="board-owner",
                )
                runtime = CompanyRuntime(store, cid, registry, lease_directory=leases)
                summary_halted = runtime.step_with_writer(writer, max_dispatches=8)
                self.assertEqual(summary_halted.executed_runs, ())
                self.assertEqual(executed_kinds, [])

                # Clear emergency_shutdown, apply board_pause -> discovery stays blocked, CEO message runs.
                clear_company_restriction(
                    writer,
                    command_id="cmd-clear-ks",
                    restriction_id="kill-switch-gate",
                    charter_revision="charter-v1",
                    expected_restriction_revision=1,
                    reason="Ready to resume cautiously",
                    principal_hint="board-owner",
                )
                apply_company_restriction(
                    writer,
                    command_id="cmd-board-pause",
                    restriction_id="board-quick-pause",
                    charter_revision="charter-v1",
                    expected_restriction_revision=0,
                    cause_category="board_pause",
                    scope_ref="company:all",
                    reason="Quick pause from topbar",
                    principal_hint="board-owner",
                )
                summary_paused = runtime.step_with_writer(writer, max_dispatches=8)
                self.assertEqual(len(summary_paused.executed_runs), 1)
                self.assertEqual(executed_kinds, ["ceo.respond_message"])

                # Clear board_pause -> discovery now runs cleanly.
                clear_company_restriction(
                    writer,
                    command_id="cmd-clear-bp",
                    restriction_id="board-quick-pause",
                    charter_revision="charter-v1",
                    expected_restriction_revision=1,
                    reason="Resume full operations",
                    principal_hint="board-owner",
                )
                summary_resumed = runtime.step_with_writer(writer, max_dispatches=8)
                self.assertEqual(len(summary_resumed.executed_runs), 1)
                self.assertEqual(
                    executed_kinds, ["ceo.respond_message", "work.discovery_review"]
                )

    def test_meta_operational_status_and_daemon_shutdown_hook(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sd-ks-") as raw:
            root = Path(raw)
            store, leases, sock_dir, cid, fid = self._found_company(root)
            shutdown_fired = threading.Event()

            with CompanyDaemon(
                store,
                cid,
                socket_dir=sock_dir,
                lease_directory=leases,
                on_shutdown_requested=shutdown_fired.set,
                shutdown_delay_seconds=0.05,
            ) as daemon:
                client = ControlPlaneClient(daemon.socket_path)
                meta = client.meta(principal="board-owner")
                self.assertIn(EMERGENCY_SHUTDOWN, meta["supported_commands"])
                self.assertEqual(
                    meta["supported_commands"][EMERGENCY_SHUTDOWN],
                    [SYSTEM_CONTROL_COMMAND],
                )
                op = meta["operational_status"]
                self.assertEqual(op["state"], "running")
                self.assertFalse(op["company_paused"])
                self.assertEqual(op["active_company_pauses"], [])
                self.assertEqual(op["active_runs_count"], 0)

                # Denied command (stale charter) MUST NOT trigger shutdown.
                status, denied = client.submit_command(
                    company_id=cid,
                    command_id="cmd-bad-charter",
                    command_type=EMERGENCY_SHUTDOWN,
                    contract_version=SYSTEM_CONTROL_COMMAND,
                    preconditions={
                        "charter_revision": "charter-wrong",
                        "restriction_id": "ks-bad",
                    },
                    payload={"reason": "Should be denied"},
                    principal="board-owner",
                )
                self.assertEqual(status, 200)
                self.assertEqual(denied["state"], "denied")
                self.assertFalse(shutdown_fired.wait(timeout=0.15))

                # Seed one running work_run so active_runs_count reflects it.
                with write_uow(daemon.writer_lease, tx_lock=daemon.write_lock) as db:
                    item, _ = create_work_item(
                        db,
                        company_id=cid,
                        owner_agent_id=fid,
                        duty_kind="work.discovery_review",
                        source_kind="manual",
                        source_id="src-meta-run",
                        dedupe_key="ks-meta-run",
                    )
                    claim_work_run(
                        db,
                        company_id=cid,
                        work_item_id=item.work_item_id,
                        lease_owner="worker-meta",
                        lease_ttl_ns=60_000_000_000,
                    )

                meta_busy = client.meta(principal="board-owner")
                self.assertEqual(
                    meta_busy["operational_status"]["active_runs_count"], 1
                )

                # Valid emergency_shutdown returns 200 OK first, then triggers shutdown callback.
                status, applied = client.submit_command(
                    company_id=cid,
                    command_id="cmd-ks-live",
                    command_type=EMERGENCY_SHUTDOWN,
                    contract_version=SYSTEM_CONTROL_COMMAND,
                    preconditions={
                        "charter_revision": "charter-v1",
                        "restriction_id": "kill-switch-live",
                    },
                    payload={"reason": "Board emergency kill switch"},
                    principal="board-owner",
                )
                self.assertEqual(status, 200)
                self.assertEqual(applied["state"], "applied")
                self.assertEqual(applied["disposition"], "applied")
                self.assertEqual(applied["result"]["interrupted_count"], 1)
                self.assertTrue(applied["result"]["shutdown_scheduled"])
                self.assertTrue(shutdown_fired.wait(timeout=2.0))

                # Meta immediately reflects paused state and 0 active runs.
                meta_after = client.meta(principal="board-owner")
                op_after = meta_after["operational_status"]
                self.assertEqual(op_after["state"], "paused")
                self.assertTrue(op_after["company_paused"])
                self.assertEqual(op_after["active_runs_count"], 0)
                self.assertEqual(len(op_after["active_company_pauses"]), 1)
                self.assertEqual(
                    op_after["active_company_pauses"][0]["restriction_id"],
                    "kill-switch-live",
                )

                # Replay MUST NOT re-schedule shutdown.
                shutdown_fired.clear()
                status, replayed = client.submit_command(
                    company_id=cid,
                    command_id="cmd-ks-live",
                    command_type=EMERGENCY_SHUTDOWN,
                    contract_version=SYSTEM_CONTROL_COMMAND,
                    preconditions={
                        "charter_revision": "charter-v1",
                        "restriction_id": "kill-switch-live",
                    },
                    payload={"reason": "Board emergency kill switch"},
                    principal="board-owner",
                )
                self.assertEqual(status, 200)
                self.assertEqual(replayed["recorded_at_ns"], applied["recorded_at_ns"])
                self.assertFalse(replayed["result"]["shutdown_scheduled"])
                self.assertFalse(shutdown_fired.wait(timeout=0.15))

    def test_resident_cli_run_company_exits_cleanly_on_emergency_shutdown(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sd-ks-") as raw:
            root = Path(raw)
            store, leases, sock_dir, cid, _fid = self._found_company(root)

            with subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "sourdough.cli",
                    "run-company",
                    str(store),
                    "--company-id",
                    cid,
                    "--socket-dir",
                    str(sock_dir),
                    "--lease-dir",
                    str(leases),
                    "--principal",
                    "board-owner",
                    "--web-port",
                    "0",
                    "--tick-interval",
                    "1.0",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as proc:
                try:
                    assert proc.stdout is not None
                    line = proc.stdout.readline()
                    self.assertTrue(line, "Expected startup JSON announcement")
                    info = json.loads(line)
                    sock_path = Path(info["socket_path"])
                    self.assertTrue(sock_path.exists())

                    client = ControlPlaneClient(sock_path)
                    status, resp = client.submit_command(
                        company_id=cid,
                        command_id="cmd-cli-ks-1",
                        command_type=EMERGENCY_SHUTDOWN,
                        contract_version=SYSTEM_CONTROL_COMMAND,
                        preconditions={
                            "charter_revision": "charter-v1",
                            "restriction_id": "kill-switch-cli",
                        },
                        payload={"reason": "CLI kill switch E2E"},
                        principal="board-owner",
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(resp["state"], "applied")
                    self.assertTrue(resp["result"]["shutdown_scheduled"])

                    deadline = monotonic() + 10.0
                    rc = proc.wait(timeout=max(1.0, deadline - monotonic()))
                    self.assertEqual(rc, 0)
                    self.assertFalse(sock_path.exists())
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=5)

            # Writer lease must be cleanly released so we can immediately re-acquire it
            # and verify durable emergency_shutdown pause remains active on reopen.
            with hold_company_writer(store, cid, lease_directory=leases) as writer:
                writer.verify()
            with closing(open_reader(store)) as db, read_tx(db):
                row = db.execute(
                    """SELECT cause_category, scope_ref, active
                       FROM restriction_cause
                       WHERE company_id = ? AND restriction_id = 'kill-switch-cli'""",
                    (cid,),
                ).fetchone()
                self.assertEqual(row, ("emergency_shutdown", "company:all", 1))

    def test_resident_service_request_shutdown_stops_scheduler(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sd-ks-") as raw:
            root = Path(raw)
            store, leases, sock_dir, cid, _fid = self._found_company(root)
            fired = threading.Event()
            with ResidentCompanyService(
                store,
                cid,
                DutyRegistry(),
                socket_dir=sock_dir,
                lease_directory=leases,
                tick_interval_seconds=0.5,
                on_shutdown_requested=fired.set,
                shutdown_delay_seconds=0.05,
            ) as service:
                service.wait_for(lambda h: h.ticks_completed >= 1, timeout_seconds=5.0)
                client = ControlPlaneClient(service.socket_path)
                status, resp = client.submit_command(
                    company_id=cid,
                    command_id="cmd-res-ks-1",
                    command_type=EMERGENCY_SHUTDOWN,
                    contract_version=SYSTEM_CONTROL_COMMAND,
                    preconditions={
                        "charter_revision": "charter-v1",
                        "restriction_id": "kill-switch-res",
                    },
                    payload={"reason": "Resident shutdown test"},
                    principal="board-owner",
                )
                self.assertEqual(status, 200)
                self.assertEqual(resp["state"], "applied")
                self.assertTrue(fired.wait(timeout=2.0))


if __name__ == "__main__":
    unittest.main()
