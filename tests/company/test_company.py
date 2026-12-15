"""Real-substrate contract tests for L2 `company/company.py`."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from sourdough.company.briefing import build_briefing
from sourdough.company.company import CompanyService
from sourdough.company.connectors import ConnectorRegistry
from sourdough.company.triggers import create_trigger
from sourdough.domain.clock import FixedClock, now_utc_str
from sourdough.domain.errors import ConflictError, ForbiddenError, ValidationError
from sourdough.domain.ids import Uuid7IdGenerator
from sourdough.platform.db import CompanyDatabase
from sourdough.platform.git_cli import GitWorkspace
from sourdough.platform.secrets import LocalAesGcmSecretStore, SecretScrubber

if TYPE_CHECKING:
    import pathlib


def _seed_running_task_and_session(
    svc: CompanyService,
    *,
    agent_id: str,
    title: str,
    base_sha: str,
) -> tuple[str, str]:
    tid = svc.ids.new_id("task")
    sid = svc.ids.new_id("session")
    now = now_utc_str(svc.clock)
    with svc.db.write_tx() as tx:
        tx.execute(
            "INSERT INTO tasks (task_id, parent_task_id, agent_id, trigger_id, title, "
            "instructions, updates_json, latest_update_seq, mode, priority, depth, status, "
            "target_sha, base_sha, head_sha, created_at, updated_at) VALUES (?, NULL, ?, NULL, "
            "?, 'Do the work', '[]', 0, 'standard', 1, 0, 'running', NULL, ?, NULL, ?, ?)",
            (tid, agent_id, title, base_sha, now, now),
        )
        tx.execute(
            "INSERT INTO sessions (session_id, task_id, agent_id, harness, model, mode, status, "
            "submit_attempts, started_at, cost_basis, log_path) VALUES (?, ?, ?, 'scripted', "
            "'test-model', 'standard', 'running', 0, ?, 'harness_reported', 'logs/s.jsonl')",
            (sid, tid, agent_id, now),
        )
    return tid, sid


async def test_company_lifecycle_briefing_secrets_and_pause(tmp_path: pathlib.Path) -> None:
    clock = FixedClock(datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC))
    ids = Uuid7IdGenerator()
    db = CompanyDatabase(tmp_path)
    try:
        git_ws = GitWorkspace(tmp_path)
        secret_store = LocalAesGcmSecretStore(tmp_path)
        scrubber = SecretScrubber()
        svc = CompanyService(
            db=db,
            git_ws=git_ws,
            secret_store=secret_store,
            scrubber=scrubber,
            clock=clock,
            ids=ids,
        )
        connectors = ConnectorRegistry(company=svc)
        init_res = await svc.init_company(name="Acme Co", charter_md="# Acme Charter\n")
        assert init_res["name"] == "Acme Co"
        with pytest.raises(ConflictError):
            await svc.init_company(name="Dup", charter_md="# Dup\n")
        assert build_briefing(db, clock)["presence"] == "quiet"

        # Agent CRUD + trigger + retirement cancels queued work and disables triggers.
        lead = svc.create_agent(
            slug="lead",
            name="Lead",
            harness="scripted",
            model="test-model",
            writable_path_globs=("src/**", "skills/**"),
        )
        lead_id = str(lead["agent_id"])
        create_trigger(
            svc,
            agent_id=lead_id,
            kind="timer",
            schedule_expr="2026-06-01T13:00:00.000000Z",
            task_template={"title": "Check"},
            next_fire_at="2026-06-01T13:00:00.000000Z",
        )
        for bad_cron in ("0-59 * * * *", "0,59 * * * *", "99 99 99 99 99", "*** /// --- * *"):
            with pytest.raises(ValidationError):
                create_trigger(
                    svc,
                    agent_id=lead_id,
                    kind="cron",
                    schedule_expr=bad_cron,
                    task_template={"title": "Bad"},
                    next_fire_at="2026-06-01T13:00:00.000000Z",
                )
        with pytest.raises(ValidationError):
            create_trigger(
                svc,
                agent_id=lead_id,
                kind="timer",
                schedule_expr="2026-06-01T12:00:05.000000Z",
                task_template={"title": "TooSoon"},
                next_fire_at="2026-06-01T12:00:05.000000Z",
            )
        # Secrets create/rotate/revoke + scope mismatch + scrubber min-length guard.
        with pytest.raises(ValidationError):
            connectors.set_secret(slug="too-short", scope="connector", plaintext="abcde")
        sec_val_1 = "connector-" + "secret-v1-abcdef"
        sec_val_2 = "connector-" + "secret-v2-ghijkl"
        sec = connectors.set_secret(slug="broker-api", scope="connector", plaintext=sec_val_1)
        assert sec["version"] == 1
        with pytest.raises(ConflictError):
            connectors.set_secret(slug="broker-api", scope="llm_provider", plaintext="other-secret")
        sec2 = connectors.set_secret(slug="broker-api", scope="connector", plaintext=sec_val_2)
        assert sec2["version"] == 2
        # Agent listing exposes explicit pagination & truncation metadata.
        svc.create_agent(slug="peer", name="Peer", harness="scripted", model="test-model")
        page1 = svc.list_agents(limit=1, offset=0)
        assert page1["truncated"] is True
        assert page1["total"] == 2
        page2 = svc.list_agents(limit=1, offset=1)
        assert page2["truncated"] is False
        with pytest.raises(ValidationError):
            connectors.create_connector(
                slug="bad-host",
                kind="http",
                base_url="https://api.example.com",
                allowed_hosts=(".",),
            )
        with pytest.raises(ValidationError):
            connectors.create_connector(
                slug="bad-auth",
                kind="http",
                base_url="https://api.example.com",
                allowed_hosts=("api.example.com",),
                secret_id=str(sec2["secret_id"]),
                auth_injection={"kind": "header", "name": "X-Auth", "prefix": "Bearer \r\nX: 1"},
            )
        with pytest.raises(ValidationError):
            connectors.create_connector(
                slug="bad-path",
                kind="http",
                base_url="https://api.example.com",
                allowed_hosts=("api.example.com",),
                allowed_paths=("/api/#/../evil",),
            )
        with pytest.raises(ValidationError):
            connectors.create_connector(
                slug="bad-rule",
                kind="http",
                base_url="https://api.example.com",
                allowed_hosts=("api.example.com",),
                operation_rules=[{"action_risk": "financial", "amount_field": 123}],
            )
        connectors.create_connector(
            slug="broker",
            kind="http",
            base_url="https://api.example.com",
            allowed_hosts=("api.example.com",),
            secret_id=str(sec2["secret_id"]),
        )
        revoked = connectors.revoke_secret(str(sec2["secret_id"]))
        assert revoked["status"] == "revoked"
        assert (
            scrubber.scrub_text(f"a={sec_val_1} b={sec_val_2}")
            == "a=[REDACTED:secret] b=[REDACTED:secret]"
        )

        # Findings deduplication enforces owner identity; status updates log audits.
        f1 = svc.record_finding(
            severity="warning",
            title="Drift",
            summary="v1",
            agent_id=lead_id,
            dedup_key="drift-1",
        )
        f2 = svc.record_finding(
            severity="critical",
            title="Drift",
            summary="v2",
            agent_id=lead_id,
            dedup_key="drift-1",
        )
        assert f1["finding_id"] == f2["finding_id"]
        assert f2["severity"] == "critical"
        f3 = svc.record_finding(
            severity="info",
            title="Drift",
            summary="v3",
            agent_id=lead_id,
            dedup_key="drift-1",
        )
        assert f3["severity"] == "critical"
        with pytest.raises(ForbiddenError):
            svc.record_finding(
                severity="warning",
                title="Hijack",
                summary="bad",
                agent_id="agt_other",
                dedup_key="drift-1",
            )
        svc.update_finding_status(str(f1["finding_id"]), "acknowledged")

        # Caller cancellation during pause_company still finishes all kill hooks before propagating.
        hook_finished = False

        async def _slow_hook() -> None:
            nonlocal hook_finished
            await asyncio.sleep(0.05)
            hook_finished = True

        cancel_task = asyncio.create_task(
            svc.pause_company(reason="Cancel mid-hook", on_pause_kill=_slow_hook)
        )
        await asyncio.sleep(0.01)
        cancel_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancel_task
        assert hook_finished is True
        await svc.resume_company()

        # Serialized 0ms Pause runs registered hooks + on_pause_kill, requeues tasks.
        tid, sid = _seed_running_task_and_session(
            svc, agent_id=lead_id, title="Active task", base_sha=git_ws.main_sha()
        )
        assert build_briefing(db, clock)["presence"] == "working"
        hook_calls: list[str] = []
        svc.register_pause_hook(lambda: hook_calls.append("sync_hook"))

        async def _kill() -> None:
            hook_calls.append("async_kill")

        pem_hdr = "".join(("-----BEGIN ", "PRIVATE KEY-----"))
        paused = await svc.pause_company(
            reason=f"Emergency stop {pem_hdr}\nABCDEF", on_pause_kill=_kill
        )
        assert hook_calls == ["sync_hook", "async_kill"]
        assert paused["status"] == "paused"
        assert pem_hdr not in str(paused["pause_reason"])
        assert build_briefing(db, clock)["presence"] == "waiting_on_you"
        with db.read_tx() as tx:
            t_row = tx.fetchone(
                "SELECT status, latest_update_seq FROM tasks WHERE task_id = ?", (tid,)
            )
            s_row = tx.fetchone(
                "SELECT status, cost_basis FROM sessions WHERE session_id = ?", (sid,)
            )
        assert t_row is not None
        assert t_row["status"] == "queued"
        assert t_row["latest_update_seq"] == 1
        assert s_row is not None
        assert s_row["status"] == "interrupted"
        assert s_row["cost_basis"] == "unknown_killed"

        # Restart scrubber hydration reloads active secret plaintexts into a fresh scrubber.
        sec_active = connectors.set_secret(
            slug="restart-key", scope="llm_provider", plaintext="live-secret-restart-9911"
        )
        assert sec_active["version"] == 1
        cold_scrubber = SecretScrubber()
        cold_svc = CompanyService(
            db=db,
            git_ws=git_ws,
            secret_store=secret_store,
            scrubber=cold_scrubber,
            clock=clock,
            ids=ids,
        )
        assert cold_svc.hydrate_scrubber() >= 1
        assert cold_scrubber.scrub_text("tok=live-secret-restart-9911") == "tok=[REDACTED:secret]"

        # Secret-bearing finding dedup_key rejected fail-closed.
        with pytest.raises(ValidationError):
            svc.record_finding(
                severity="info",
                title="clean",
                summary="clean",
                dedup_key="key:live-secret-restart-9911",
            )
        # System dedup finding (update_if_exists=False) scrubs secrets, skips owner collision,
        # and does not roll back when a short registered secret overlaps a system dedup_key.
        scrubber.register("budget")
        open_ag_f = svc.record_finding(
            severity="info",
            title="Agent open",
            summary="Owned by lead",
            agent_id=lead_id,
            dedup_key="agent-open-1",
        )
        with db.write_tx() as tx:
            sys_f = svc.record_finding_tx(
                tx,
                severity="warning",
                title="Err live-secret-restart-9911",
                summary="Detail live-secret-restart-9911",
                dedup_key="budget_exhausted:sys:scrub-check",
                update_if_exists=False,
            )
            assert "live-secret-restart-9911" not in str(sys_f["title"])
            assert "live-secret-restart-9911" not in str(sys_f["summary"])
            same_f = svc.record_finding_tx(
                tx,
                severity="critical",
                title="Ignored overwrite",
                summary="Ignored",
                dedup_key="agent-open-1",
                update_if_exists=False,
            )
            assert same_f["finding_id"] == open_ag_f["finding_id"]
            assert same_f["severity"] == "info"

        resumed = await svc.resume_company()
        assert resumed["status"] == "active"

        # 0ms Pause runs urgent token revocation even while workspace_git_lock is held,
        # and promoting an existing non-urgent hook to urgent=True takes effect.
        urgent_fired = asyncio.Event()

        def _promotable_hook() -> None:
            urgent_fired.set()

        svc.register_pause_hook(_promotable_hook, urgent=False)
        svc.register_pause_hook(_promotable_hook, urgent=True)
        async with svc.workspace_git_lock:
            p_task = asyncio.create_task(svc.pause_company(reason="Pause while Git locked"))
            await asyncio.wait_for(urgent_fired.wait(), timeout=2.0)
            assert svc.get_company()["status"] == "paused"
            assert not p_task.done()
        await asyncio.wait_for(p_task, timeout=2.0)
        await svc.resume_company()

        # Retiring an agent with an unrecovered pending_merge_id MUST fail closed (409).
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET pending_merge_id = 'mrg_pend' WHERE task_id = ?", (tid,))
        with pytest.raises(ConflictError):
            svc.update_agent(lead_id, status="retired")
        with db.write_tx() as tx:
            tx.execute("UPDATE tasks SET pending_merge_id = NULL WHERE task_id = ?", (tid,))

        # Presence-driving mutations emit SSE events (`policy_updated`, `finding.*`, `agent.*`).
        seen_events: list[str] = []
        svc._on_event = lambda et, _p: seen_events.append(et)
        svc.update_policy({"daily_budget_micros": 20_000_000})
        fnd_ev = svc.record_finding(severity="critical", title="SSE fnd", summary="Check")
        svc.update_finding_status(str(fnd_ev["finding_id"]), "acknowledged")

        # Retiring agent disables triggers and cancels queued tasks.
        svc.update_agent(lead_id, status="retired")
        assert {
            "company.policy_updated",
            "finding.recorded",
            "finding.updated",
            "agent.updated",
        }.issubset(set(seen_events))
        with db.read_tx() as tx:
            t_after = tx.fetchone("SELECT status FROM tasks WHERE task_id = ?", (tid,))
            tr_after = tx.fetchone("SELECT enabled FROM triggers WHERE agent_id = ?", (lead_id,))
        assert t_after is not None
        assert t_after["status"] == "cancelled"
        assert tr_after is not None
        assert tr_after["enabled"] == 0
    finally:
        db.close()
