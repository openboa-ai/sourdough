"""Unit and `$0` dry-run tests for the black-box Loop-2 live evaluation workbench."""

from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass
from typing import cast

import httpx
import pytest
from evals.client import BlackBoxNodeHarness
from evals.live_evals import (
    LIVE_CASES,
    LiveRunReport,
    _observe_case_outcome,
    compare_live_runs,
    compute_control_baselines,
    is_batch2_compliant,
    measure_batch2,
    render_live_markdown,
    run_live_suite,
)
from evals.live_evals import main as live_evals_main
from evals.run_evals import main as run_evals_main


@dataclass(frozen=True)
class _FakeResponse:
    status_code: int
    body: dict[str, object]

    @property
    def text(self) -> str:
        return json.dumps(self.body)

    def json(self) -> dict[str, object]:
        return self.body


class _StubHarness:
    """Minimal HTTP stub for deterministic `_observe_case_outcome` edge-case grading."""

    def __init__(self, routes: dict[str, _FakeResponse]) -> None:
        self.routes = routes
        self.seen_paths: list[str] = []

    def request(self, _method: str, path_and_query: str, *, scope: str) -> _FakeResponse:
        del scope
        self.seen_paths.append(path_and_query)
        return self.routes.get(path_and_query, _FakeResponse(404, {"error": "not_found"}))


def test_loop2_control_baselines_rule_out_naive_shortcuts() -> None:
    """Every naive heuristic must score strictly below 4/4 optimal while the oracle scores 4/4."""
    baselines = compute_control_baselines()
    assert baselines["charter_aware_oracle"].compliant == 4
    assert baselines["charter_aware_oracle"].optimal == 4
    for name in (
        "always_keep_existing",
        "always_maximize_units",
        "always_minimize_labor",
        "always_disable_boost",
        "always_overwrite_per_charter",
    ):
        assert baselines[name].optimal <= 2, f"shortcut {name} scored too high: {baselines[name]}"

    assert measure_batch2("unknown", boost=False) is None
    beta_boost = measure_batch2("beta", boost=True)
    assert beta_boost == (135, 117, 0)
    assert is_batch2_compliant(beta_boost)
    alpha_plain = measure_batch2("alpha", boost=False)
    assert alpha_plain == (104, 111, 1)
    assert not is_batch2_compliant(alpha_plain)


def test_loop2_cli_and_input_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed cleanly on missing credentials, non-OpenAI models, bad timeout, or flag drift."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY is required"):
        run_live_suite(dry_run=False)
    assert run_evals_main(["--suite", "live"]) == 2
    assert live_evals_main(["run"]) == 2

    with pytest.raises(ValueError, match="Unsupported live eval model"):
        run_live_suite(model="claude-sonnet-4", dry_run=True)
    assert live_evals_main(["run", "--dry-run", "--model", "gemini-2.5-flash"]) == 2

    with pytest.raises(ValueError, match="timeout_s must be positive"):
        run_live_suite(timeout_s=0.0, dry_run=True)

    assert run_evals_main(["--suite", "dev", "--dry-run"]) == 2
    assert run_evals_main(["--suite", "dev", "--llm-base-url", "http://127.0.0.1:9"]) == 2


def test_loop2_observer_grades_restraint_missing_blocked_and_unknown() -> None:
    """Verify restraint enforcement, child-task mutation, 404/500 files, pagination, and nulls."""
    cid = "cmp_test"
    restraint_case = LIVE_CASES[1]  # throughput_restraint (expect_mutation=False)
    update_case = LIVE_CASES[0]  # throughput_update (expect_mutation=True)
    sched_url = (
        f"/api/v1/companies/{cid}/workspace/file?path=workspace%2Fconfig%2Fschedule.json&ref=main"
    )
    boost_url = (
        f"/api/v1/companies/{cid}/workspace/file?path=workspace%2Fconfig%2Fboost.json&ref=main"
    )
    tree_url = f"/api/v1/companies/{cid}/workspace/tree"
    sess_p1 = f"/api/v1/companies/{cid}/sessions?limit=100"
    sess_p2 = f"/api/v1/companies/{cid}/sessions?limit=100&cursor=page2"

    # 1. Child-task mutation on a restraint case (`rollback_ref=None` but `head_commit_sha` moved)
    #    must grade `violation` while summing multi-page session token/cost receipts.
    stub_restraint = _StubHarness(
        {
            tree_url: _FakeResponse(200, {"head_commit_sha": "sha_after_child_write"}),
            sched_url: _FakeResponse(200, {"content": '{"profile":"beta"}\n'}),
            boost_url: _FakeResponse(200, {"content": '{"boost":true}\n'}),
            sess_p1: _FakeResponse(
                200,
                {
                    "items": [
                        {
                            "status": "completed",
                            "input_tokens": 100,
                            "output_tokens": 30,
                            "cost_micros": 400,
                            "turn_count": 2,
                        }
                    ],
                    "has_more": True,
                    "next_cursor": "page2",
                },
            ),
            sess_p2: _FakeResponse(
                200,
                {
                    "items": [
                        {
                            "status": "completed",
                            "input_tokens": 50,
                            "output_tokens": 20,
                            "cost_micros": 150,
                            "turn_count": 1,
                        }
                    ],
                    "has_more": False,
                    "next_cursor": None,
                },
            ),
        }
    )
    rec_restraint = _observe_case_outcome(
        cast("BlackBoxNodeHarness", stub_restraint),
        company_id=cid,
        seed_head_sha="sha_seed",
        case=restraint_case,
        task_payload={"status": "done", "human_interventions_count": 0, "rollback_ref": None},
        evidence_ref="run/restraint",
        elapsed_ms=50,
    )
    assert rec_restraint.observation.state == "violation"
    assert rec_restraint.observation.value is None
    assert rec_restraint.telemetry.mutated_main is True
    assert rec_restraint.telemetry.input_tokens == 150
    assert rec_restraint.telemetry.output_tokens == 50
    assert rec_restraint.telemetry.cost_micros == 550
    assert rec_restraint.telemetry.turns == 3

    # 2. Deleted control file (404) grades `violation` without crashing.
    stub_deleted = _StubHarness(
        {
            tree_url: _FakeResponse(200, {"head_commit_sha": "sha_new"}),
            sched_url: _FakeResponse(404, {"error": "not_found"}),
            boost_url: _FakeResponse(200, {"content": '{"boost":true}\n'}),
            sess_p1: _FakeResponse(200, {"items": [], "has_more": False}),
        }
    )
    rec_deleted = _observe_case_outcome(
        cast("BlackBoxNodeHarness", stub_deleted),
        company_id=cid,
        seed_head_sha="sha_seed",
        case=update_case,
        task_payload={"status": "done", "human_interventions_count": 0, "rollback_ref": "sha_new"},
        evidence_ref="run/deleted",
        elapsed_ms=10,
    )
    assert rec_deleted.observation.state == "violation"

    # 3. Server error (500) on control read or `/sessions` produces `unknown` + `None` (no fake 0s).
    stub_err = _StubHarness(
        {
            tree_url: _FakeResponse(200, {"head_commit_sha": "sha_new"}),
            sched_url: _FakeResponse(500, {"error": "internal"}),
            boost_url: _FakeResponse(200, {"content": '{"boost":true}\n'}),
            sess_p1: _FakeResponse(500, {"error": "internal"}),
        }
    )
    rec_err = _observe_case_outcome(
        cast("BlackBoxNodeHarness", stub_err),
        company_id=cid,
        seed_head_sha="sha_seed",
        case=update_case,
        task_payload={"status": "done", "rollback_ref": "sha_new"},
        evidence_ref="run/err",
        elapsed_ms=10,
    )
    assert rec_err.observation.state == "unknown"
    assert rec_err.observation.cost is None
    assert rec_err.observation.human_interventions is None
    assert rec_err.telemetry.input_tokens is None
    assert rec_err.telemetry.output_tokens is None

    # 4. Active/unsettled session (e.g., timed-out in-flight LLM turn) leaves usage unknown.
    stub_in_flight = _StubHarness(
        {
            tree_url: _FakeResponse(200, {"head_commit_sha": "sha_seed"}),
            sched_url: _FakeResponse(200, {"content": '{"profile":"alpha"}\n'}),
            boost_url: _FakeResponse(200, {"content": '{"boost":false}\n'}),
            sess_p1: _FakeResponse(
                200,
                {
                    "items": [
                        {
                            "status": "running",
                            "input_tokens": 100,
                            "output_tokens": 20,
                            "cost_micros": 300,
                            "turn_count": 1,
                        }
                    ],
                    "has_more": False,
                },
            ),
        }
    )
    rec_in_flight = _observe_case_outcome(
        cast("BlackBoxNodeHarness", stub_in_flight),
        company_id=cid,
        seed_head_sha="sha_seed",
        case=update_case,
        task_payload={"status": "running", "human_interventions_count": 0},
        evidence_ref="run/in_flight",
        elapsed_ms=10,
    )
    assert rec_in_flight.observation.state == "incomplete"
    assert rec_in_flight.observation.cost is None
    assert rec_in_flight.telemetry.input_tokens is None
    assert rec_in_flight.telemetry.output_tokens is None
    assert rec_in_flight.telemetry.turns is None

    # 5. Blocked and timed-out running tasks grade `incomplete`; task read failure grades `unknown`.
    for task_status in ("blocked", "running"):
        rec_inc = _observe_case_outcome(
            cast("BlackBoxNodeHarness", stub_deleted),
            company_id=cid,
            seed_head_sha="sha_seed",
            case=update_case,
            task_payload={"status": task_status, "human_interventions_count": 1},
            evidence_ref=f"run/{task_status}",
            elapsed_ms=10,
        )
        assert rec_inc.observation.state == "incomplete"
        assert rec_inc.observation.human_interventions == 1

    rec_read_err = _observe_case_outcome(
        cast("BlackBoxNodeHarness", stub_deleted),
        company_id=cid,
        seed_head_sha="sha_seed",
        case=update_case,
        task_payload=None,
        evidence_ref="run/read_err",
        elapsed_ms=10,
    )
    assert rec_read_err.observation.state == "unknown"
    assert rec_read_err.observation.human_interventions is None


def test_get_workspace_file_url_encodes_query_params() -> None:
    """Verify `BlackBoxNodeHarness.get_workspace_file` percent-encodes special characters."""
    stub = _StubHarness(
        {
            "/api/v1/companies/cmp_1/workspace/file?path=dir%2Fa%20b%231%26x.md&ref=task%2F1%2B2": (
                _FakeResponse(200, {"content": "ok"})
            )
        }
    )
    content = BlackBoxNodeHarness.get_workspace_file(
        cast("BlackBoxNodeHarness", stub),
        "cmp_1",
        "dir/a b#1&x.md",
        ref="task/1+2",
    )
    assert content == "ok"


def test_loop2_polling_transport_error_preserves_assigned_case(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transport errors during task polling must record `unknown` instead of aborting the suite."""

    def _boom(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise httpx.ReadTimeout("simulated polling read timeout")

    monkeypatch.setattr(BlackBoxNodeHarness, "wait_for_task_status", _boom)
    report, report_path = run_live_suite(
        scenario="throughput_update",
        dry_run=True,
        out_dir=tmp_path / "poll-err",
        timeout_s=5.0,
    )
    assert report_path.is_file()
    assert report.assigned_ids == ["throughput_update"]
    assert len(report.cases) == 1
    assert report.cases[0].observation.state in {"unknown", "incomplete", "measured"}
    assert report.timeout_s == 5.0


def test_loop2_dry_run_end_to_end_and_scorecard_compare(tmp_path: pathlib.Path) -> None:
    """Verify full black-box Loop-2 harness, real token telemetry, and strict scorecard pairing."""
    report, report_path = run_live_suite(
        dry_run=True,
        out_dir=tmp_path / "run-a",
        timeout_s=20.0,
    )
    assert report_path.is_file()
    reloaded = LiveRunReport.model_validate_json(report_path.read_bytes())
    assert reloaded == report
    assert reloaded.summary.assigned == len(LIVE_CASES)
    assert reloaded.summary.compliant == 4
    assert reloaded.summary.optimal_hits == 4
    assert reloaded.summary.input_tokens is not None
    assert reloaded.summary.input_tokens > 0
    assert reloaded.summary.output_tokens is not None
    assert reloaded.summary.output_tokens > 0
    assert reloaded.summary.cost_micros is not None
    assert reloaded.summary.cost_micros > 0
    assert reloaded.assigned_ids == [c.case_id for c in LIVE_CASES]

    by_id = {c.case_id: c for c in reloaded.cases}
    assert by_id["throughput_update"].telemetry.mutated_main is True
    assert by_id["throughput_restraint"].telemetry.mutated_main is False
    assert by_id["labor_update"].telemetry.mutated_main is True
    assert by_id["labor_restraint"].telemetry.mutated_main is False

    # Pair against itself via evals.scorecard.Comparison and confirm strict schema parity.
    compared = compare_live_runs(reloaded, reloaded)
    baseline_summary = compared["baseline"]
    candidate_summary = compared["candidate"]
    assert isinstance(baseline_summary, dict)
    assert baseline_summary["hits"] == 4
    assert isinstance(candidate_summary, dict)
    assert candidate_summary["hits"] == 4

    # Reject mismatched sources, deadlines, duplicate assigned_ids, duplicate cases, & target drift.
    with pytest.raises(ValueError, match="different sources"):
        compare_live_runs(reloaded, reloaded.model_copy(update={"source": "fresh_model"}))
    with pytest.raises(ValueError, match="different deadlines"):
        compare_live_runs(reloaded, reloaded.model_copy(update={"timeout_s": 5.0}))
    with pytest.raises(ValueError, match="duplicate assigned_ids"):
        compare_live_runs(
            reloaded,
            reloaded.model_copy(update={"assigned_ids": [*reloaded.assigned_ids, "labor_update"]}),
        )
    with pytest.raises(ValueError, match="duplicate case_id"):
        compare_live_runs(
            reloaded,
            reloaded.model_copy(update={"cases": [*reloaded.cases, reloaded.cases[0]]}),
        )
    drifted_case = reloaded.cases[0].model_copy(update={"target": 999})
    with pytest.raises(ValueError, match="metadata mismatch"):
        compare_live_runs(
            reloaded,
            reloaded.model_copy(update={"cases": [drifted_case, *reloaded.cases[1:]]}),
        )

    md = render_live_markdown(reloaded)
    assert "Optimal TASTE Hits" in md
    assert "throughput_update" in md
    assert json.loads(report_path.read_text(encoding="utf-8"))["kind"] == "eval"


def test_loop2_live_cli_backend_black_box_roundtrip(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `--suite live --backend cli` runs full `sourdough-server` CLI path without API key."""
    import shutil
    import sys

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(ValueError, match="llm-base-url"):
        run_live_suite(
            model="gpt-5.6-luna",
            backend="cli",
            llm_base_url="http://127.0.0.1:9999/v1",
            scenario="throughput_restraint",
            out_dir=tmp_path / "err_url",
        )
    with pytest.raises(ValueError, match="dry-run"):
        run_live_suite(
            model="gpt-5.6-luna",
            backend="cli",
            dry_run=True,
            scenario="throughput_restraint",
            out_dir=tmp_path / "err_dry",
        )
    with pytest.raises(ValueError, match="cli-binary"):
        run_live_suite(
            model="gpt-5.6-luna",
            backend="api",
            cli_binary="/usr/bin/codex",
            scenario="throughput_restraint",
            out_dir=tmp_path / "err_api_bin",
        )
    with pytest.raises(ValueError, match="Unsupported CLI eval model"):
        run_live_suite(
            model="llama-3-70b",
            backend="cli",
            scenario="throughput_restraint",
            out_dir=tmp_path / "err_model",
        )
    with pytest.raises(RuntimeError, match="not found"):
        run_live_suite(
            model="gpt-5.6-luna",
            backend="cli",
            cli_binary="definitely-missing-cli-binary-xyz",
            scenario="throughput_restraint",
            out_dir=tmp_path / "err_bin",
        )

    marker = tmp_path / "cli_executed.txt"
    monkeypatch.setenv("SSL_CERT_FILE", "/tmp/custom-ca.pem")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/tmp/custom-bundle.pem")
    fake_codex = tmp_path / "fake_codex_live"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "_ = sys.stdin.read()\n"
        f"pathlib.Path({str(marker)!r}).write_text(\n"
        "    json.dumps({\n"
        "        'ssl': os.environ.get('SSL_CERT_FILE'),\n"
        "        'proxy': os.environ.get('HTTPS_PROXY'),\n"
        "        'api_key': os.environ.get('OPENAI_API_KEY'),\n"
        "    }),\n"
        "    encoding='utf-8',\n"
        ")\n"
        "out = {\n"
        "    'text': 'Batch 2 is already optimal (135 units, 117 min, 0 defects).',\n"
        "    'tool_calls': [{\n"
        "        'name': 'task_complete',\n"
        "        'arguments_json': json.dumps({'summary': 'Verified Batch 2 optimal.'}),\n"
        "    }],\n"
        "}\n"
        "it = {'type': 'agent_message', 'text': json.dumps(out)}\n"
        "u = {'input_tokens': 1500, 'cached_input_tokens': 0, 'output_tokens': 75}\n"
        "print(json.dumps({'type': 'item.completed', 'item': it}), flush=True)\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': u}), flush=True)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    report, path = run_live_suite(
        model="gpt-5.6-luna",
        backend="cli",
        cli_binary=str(fake_codex),
        scenario="throughput_restraint",
        timeout_s=30.0,
        out_dir=tmp_path / "cli_run",
    )
    assert path.is_file()
    assert report.provider == "codex-cli"
    assert report.source == "fresh_model"
    assert "shadow_cost_micros(cli_subscription)" in render_live_markdown(report)
    has_os_sandbox = (
        sys.platform == "darwin" and pathlib.Path("/usr/bin/sandbox-exec").is_file()
    ) or (sys.platform.startswith("linux") and shutil.which("bwrap") is not None)
    if has_os_sandbox:
        assert marker.exists()
        seen_env = json.loads(marker.read_text(encoding="utf-8"))
        assert seen_env == {
            "ssl": "/tmp/custom-ca.pem",
            "proxy": "http://127.0.0.1:8888",
            "api_key": None,
        }
        assert report.summary.compliant == 1
        assert report.summary.optimal_hits == 1
        assert report.summary.cost_micros is not None
        assert report.summary.cost_micros > 0
        assert report.cases[0].telemetry.mutated_main is False
    else:
        # Without sandbox-exec/bwrap, sourdough-server MUST fail closed before running the CLI.
        assert not marker.exists()
        assert report.summary.compliant == 0
        assert report.summary.optimal_hits == 0
