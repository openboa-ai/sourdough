"""End-to-End Day-0 sourdough init (idempotent), Founding SoD & secret-free sourdough export."""

from __future__ import annotations

import io
import json
import pathlib
from contextlib import redirect_stdout

import pytest
from starlette.testclient import TestClient
from tests.fakes.sandbox import FakeSandboxRuntime

from sourdough.cli import main as cli_main
from sourdough.foundation.errors import NotFoundError
from sourdough.runtime.events import SqlEventTransport
from sourdough.server import ControlPlaneRuntime, build_control_plane

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
FOUNDING_TEMPLATE = REPO_ROOT / "templates" / "founding"


def _run_cli(client: TestClient, args: list[str]) -> dict[str, object]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(["--admin-url", "http://admin.local", *args], client=client)
    assert rc == 0, buf.getvalue()
    parsed = json.loads(buf.getvalue())
    assert isinstance(parsed, dict)
    return parsed


def _assert_founding_sod_and_repo(rt: ControlPlaneRuntime) -> None:
    assert rt.repo.read_file("CHARTER.md") == b"# Custom Mission Charter\n"
    assert rt.repo.read_file("agents/ceo/AGENTS.md") is not None
    assert rt.repo.read_file("agents/finance/AGENTS.md") is not None
    with pytest.raises(NotFoundError):
        rt.repo.read_file("team.yaml")
    # ceo CAN hire/manage policies, CANNOT mutate ledger.post (ADR-21).
    assert rt.policies.authorize(actor_id="agent:ceo", action="agent.hire").allowed is True
    assert rt.policies.authorize(actor_id="agent:ceo", action="ledger.post").allowed is False
    # finance CAN post ledger, CANNOT hire agents or alter policies.
    assert rt.policies.authorize(actor_id="agent:finance", action="ledger.post").allowed is True
    assert rt.policies.authorize(actor_id="agent:finance", action="agent.hire").allowed is False
    assert rt.policies.authorize(actor_id="agent:finance", action="policy.upsert").allowed is False


def _verify_export_and_reinit(
    client: TestClient, export_dir: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    assert _run_cli(client, ["export", "--out", str(export_dir)])["ok"] is True
    assert (export_dir / "CHARTER.md").read_text(encoding="utf-8") == "# Custom Mission Charter\n"
    team = json.loads((export_dir / "team.yaml").read_text(encoding="utf-8"))
    assert len(team["ledger_accounts"]) == 7
    assert len(team["agents"]) == 2
    assert "messages" not in team
    assert "ledger_transactions" not in team

    rt2 = build_control_plane(
        tmp_path / "inst-2", sandbox_override=FakeSandboxRuntime(tmp_path / "sbx2")
    )
    try:
        with TestClient(rt2.server.admin_app, base_url="http://admin.local") as client2:
            res_rt = _run_cli(client2, ["init", "--template", str(export_dir)])
            assert res_rt["accounts_created"] == 7
            assert res_rt["agents_created"] == 2
            assert rt2.repo.read_file("CHARTER.md") == b"# Custom Mission Charter\n"
    finally:
        rt2.state.close()
        if isinstance(rt2.events, SqlEventTransport):
            rt2.events.close()


def test_day0_founding_init_idempotency_sod_and_portable_export_roundtrip(
    tmp_path: pathlib.Path,
) -> None:
    rt1 = build_control_plane(
        tmp_path / "inst-1", sandbox_override=FakeSandboxRuntime(tmp_path / "sbx1")
    )
    export_dir = tmp_path / "exported-bundle"
    try:
        with TestClient(rt1.server.admin_app, base_url="http://admin.local") as client:
            charter = tmp_path / "MY_CHARTER.md"
            charter.write_text("# Custom Mission Charter\n", encoding="utf-8")

            res1 = _run_cli(
                client,
                [
                    "init",
                    "--template",
                    str(FOUNDING_TEMPLATE),
                    "--charter",
                    str(charter),
                    "--start",
                ],
            )
            assert res1["accounts_created"] == 7
            assert res1["agents_created"] == 2
            assert res1["agents"] == ["ceo", "finance"]
            assert res1["channels"] == ["general", "finance"]
            assert res1["kickoff_message_id"] is not None
            _assert_founding_sod_and_repo(rt1)

            res2 = _run_cli(client, ["init", "--template", str(FOUNDING_TEMPLATE), "--start"])
            assert res2["accounts_created"] == 0
            assert res2["agents_created"] == 0
            assert res2["kickoff_message_id"] == res1["kickoff_message_id"]

            p_res = _run_cli(client, ["pause", "company:all", "--reason", "Drill"])
            assert p_res["scope"] == "company:all"
            assert _run_cli(client, ["resume", "company:all"])["resumed"] is True

            _verify_export_and_reinit(client, export_dir, tmp_path)
    finally:
        rt1.state.close()
        if isinstance(rt1.events, SqlEventTransport):
            rt1.events.close()
