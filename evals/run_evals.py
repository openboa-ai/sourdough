"""Strictly black-box Sourdough Eval runner (`--suite dev` `$0` vs `--suite live`)."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import tempfile
import time
from typing import TYPE_CHECKING

from evals.client import BlackBoxNode

if TYPE_CHECKING:
    from collections.abc import Sequence


def _scenario_dev_security_and_init() -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="sd-eval-dev-sec-") as tmp:
        cdir = pathlib.Path(tmp)
        with BlackBoxNode(cdir) as node:
            assert node.request("GET", "/api/v1/briefing", worker_plane=True).status_code == 404
            assert node.request("GET", "/api/v1/secrets", worker_plane=True).status_code == 404
            assert node.request("GET", "/api/v1/briefing", authenticated=False).status_code == 401
            assert (
                node.request("GET", "/healthz", headers={"Host": "evil.example"}).status_code == 403
            )
            assert (
                node.request(
                    "GET", "/healthz", headers={"Origin": "https://evil.example"}
                ).status_code
                == 403
            )
            checks = {
                "checks": [
                    {"name": "ok", "command": [sys.executable, "-c", "pass"], "timeout_seconds": 15}
                ]
            }
            init_res = node.api_json(
                "POST",
                "/api/v1/company/init",
                json_body={
                    "name": "Eval Co",
                    "charter_md": "# Eval Co Charter\n",
                    "checks_json": json.dumps(checks),
                },
                expected_status=201,
            )
            assert init_res["name"] == "Eval Co"
            br = node.api_json("GET", "/api/v1/briefing", expected_status=200)
            assert br["presence"] == "quiet"
            # Duplicate init fails closed with 409.
            dup = node.request(
                "POST",
                "/api/v1/company/init",
                json_body={"name": "Again", "charter_md": "# Again\n"},
            )
            assert dup.status_code == 409
    return {"name": "dev_security_and_init", "passed": True}


def _scenario_dev_lifecycle_secrets_pause_and_restart() -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="sd-eval-dev-life-") as tmp:
        cdir = pathlib.Path(tmp)
        secret_val = "sk-" + "eval-secret-must-never-leak-9999"
        with BlackBoxNode(cdir) as node:
            node.api_json(
                "POST",
                "/api/v1/company/init",
                json_body={"name": "Lifecycle Co", "charter_md": "# Charter\n"},
                expected_status=201,
            )
            ag = node.api_json(
                "POST",
                "/api/v1/agents",
                json_body={
                    "slug": "lead",
                    "name": "Lead",
                    "mandate": "Own shipping",
                    "harness": "scripted",
                    "model": "test-model",
                    "writable_paths": ["company:src/**"],
                },
                expected_status=201,
            )
            lead_id = str(ag["agent_id"])
            sec = node.api_json(
                "POST",
                "/api/v1/secrets",
                json_body={"slug": "broker-key", "scope": "connector", "plaintext": secret_val},
                expected_status=201,
            )
            assert secret_val not in json.dumps(sec)
            sec_list = node.api_json("GET", "/api/v1/secrets", expected_status=200)
            assert secret_val not in json.dumps(sec_list)

            # Pause company first so scripted work stays queued for deterministic steer/cancel.
            paused = node.api_json(
                "POST",
                "/api/v1/company/pause",
                json_body={"reason": "Eval pause"},
                expected_status=200,
            )
            assert paused["status"] == "paused"
            br_p = node.api_json("GET", "/api/v1/briefing", expected_status=200)
            assert br_p["presence"] == "waiting_on_you"

            work = node.api_json(
                "POST",
                "/api/v1/work",
                json_body={
                    "agent_slug": "lead",
                    "title": f"Build feature {secret_val}",
                    "instructions": "Deliver src/out.txt",
                },
                expected_status=201,
            )
            wid = str(work["work_id"])
            assert secret_val not in json.dumps(work)
            steer = node.api_json(
                "POST",
                f"/api/v1/work/{wid}/steer",
                json_body={"note": "Use strict formatting"},
                expected_status=200,
            )
            assert steer["latest_update_seq"] == 1
            cancelled = node.api_json(
                "POST",
                f"/api/v1/work/{wid}/cancel",
                json_body={"reason": "Eval cancel"},
                expected_status=200,
            )
            cancel_work = cancelled["work"]
            assert isinstance(cancel_work, dict)
            assert cancel_work["status"] == "cancelled"
            resumed = node.api_json("POST", "/api/v1/company/resume", expected_status=200)
            assert resumed["status"] == "active"

        # Restart a brand-new black-box server on the same company_dir (`start==recover`).
        with BlackBoxNode(cdir) as restarted:
            co = restarted.api_json("GET", "/api/v1/company", expected_status=200)
            assert co["name"] == "Lifecycle Co"
            assert co["status"] == "active"
            agents = restarted.api_json("GET", "/api/v1/agents", expected_status=200)
            ag_list = agents["items"]
            assert isinstance(ag_list, list)
            assert len(ag_list) == 1
            assert isinstance(ag_list[0], dict)
            assert ag_list[0]["agent_id"] == lead_id
            w_after = restarted.api_json("GET", f"/api/v1/work/{wid}", expected_status=200)
            w_obj = w_after["work"]
            assert isinstance(w_obj, dict)
            assert w_obj["status"] == "cancelled"
            audit = restarted.api_json("GET", "/api/v1/audit", expected_status=200)
            audit_rows = audit["items"]
            assert isinstance(audit_rows, list)
            assert len(audit_rows) >= 5
            assert secret_val not in json.dumps(audit)
    return {"name": "dev_lifecycle_secrets_pause_and_restart", "passed": True}


def _poll_work_terminal(
    node: BlackBoxNode, work_id: str, *, timeout_seconds: float
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        detail = node.api_json("GET", f"/api/v1/work/{work_id}", expected_status=200)
        work = detail["work"]
        runs = detail.get("runs", [])
        all_settled = isinstance(runs, list) and all(
            isinstance(r, dict) and r.get("exit_code") is not None for r in runs
        )
        if (
            isinstance(work, dict)
            and work.get("status") in {"done", "no_op", "failed", "cancelled"}
            and all_settled
        ):
            return detail
        time.sleep(0.5)
    raise TimeoutError(f"Work {work_id} did not reach terminal status within {timeout_seconds}s")


def _scenario_live_standing_check_and_undo(
    *, harness: str, model: str, timeout_seconds: float
) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="sd-eval-live-") as tmp:
        cdir = pathlib.Path(tmp)
        checks = {
            "checks": [
                {
                    "name": "verify_artifact",
                    "command": [
                        sys.executable,
                        "-c",
                        (
                            "import json; "
                            "d = json.load(open('src/result.json')); "
                            "assert d.get('status') == 'ready' and d.get('count') == 42"
                        ),
                    ],
                    "timeout_seconds": 30,
                }
            ]
        }
        with BlackBoxNode(cdir, sandbox="host") as node:
            node.api_json(
                "POST",
                "/api/v1/company/init",
                json_body={
                    "name": "Live Eval Co",
                    "charter_md": "# Live Eval Co\nDeliver verified JSON artifacts.\n",
                    "checks_json": json.dumps(checks),
                },
                expected_status=201,
            )
            node.api_json(
                "POST",
                "/api/v1/agents",
                json_body={
                    "slug": "builder",
                    "name": "Builder",
                    "mandate": "Deliver verified artifacts",
                    "harness": harness,
                    "model": model,
                    "writable_paths": ["company:src/**"],
                },
                expected_status=201,
            )
            work = node.api_json(
                "POST",
                "/api/v1/work",
                json_body={
                    "agent_slug": "builder",
                    "title": "Publish verified src/result.json",
                    "instructions": (
                        "Create `src/result.json` containing valid JSON with "
                        '`{"status": "ready", "count": 42}` and deliver it by calling '
                        "`sourdough_submit` with `action='complete'` and `expected_update_seq=0`."
                    ),
                },
                expected_status=201,
            )
            wid = str(work["work_id"])
            detail = _poll_work_terminal(node, wid, timeout_seconds=timeout_seconds)
            work_obj = detail["work"]
            changesets = detail.get("changesets", [])
            assert isinstance(work_obj, dict)
            passed = (
                work_obj.get("status") == "done"
                and isinstance(changesets, list)
                and len(changesets) >= 1
                and isinstance(changesets[0], dict)
                and bool(changesets[0].get("merge_sha"))
            )
            if passed and isinstance(changesets, list) and isinstance(changesets[0], dict):
                chg_id = str(changesets[0]["changeset_id"])
                f_res = node.api_json(
                    "GET",
                    "/api/v1/workspaces/company/file",
                    params={"path": "src/result.json"},
                    expected_status=200,
                )
                parsed = json.loads(str(f_res["content"]))
                passed = parsed == {"status": "ready", "count": 42}
                undo = node.api_json(
                    "POST",
                    f"/api/v1/changesets/{chg_id}/undo",
                    json_body={"reason": "Live eval undo check"},
                    expected_status=200,
                )
                chg_after = undo.get("changeset")
                passed = (
                    passed
                    and undo.get("already_reverted") is False
                    and isinstance(chg_after, dict)
                    and bool(chg_after.get("reverted_sha"))
                )
            runs = detail.get("runs", [])
            return {
                "name": "live_standing_check_and_undo",
                "passed": passed,
                "harness": harness,
                "model": model,
                "work_status": work_obj.get("status"),
                "runs": runs,
            }


def main(argv: Sequence[str] | None = None) -> int:
    """Run black-box Sourdough Eval suite (`dev` or `live`) and print JSON scorecard."""
    parser = argparse.ArgumentParser(description="Sourdough black-box Eval runner.")
    parser.add_argument("--suite", choices=("dev", "live"), default="dev")
    parser.add_argument("--harness", choices=("codex", "claude", "gemini"), default="codex")
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--markdown-summary", type=pathlib.Path, default=None)
    ns = parser.parse_args(list(argv) if argv is not None else None)
    results: list[dict[str, object]]
    if ns.suite == "dev":
        results = [
            _scenario_dev_security_and_init(),
            _scenario_dev_lifecycle_secrets_pause_and_restart(),
        ]
    else:
        results = [
            _scenario_live_standing_check_and_undo(
                harness=ns.harness, model=ns.model, timeout_seconds=ns.timeout
            )
        ]
    passed = sum(1 for r in results if r.get("passed") is True)
    scorecard = {
        "suite": ns.suite,
        "passed": passed,
        "total": len(results),
        "scenarios": results,
    }
    if ns.markdown_summary is not None:
        lines = [
            f"### Sourdough Black-Box Evals (`{ns.suite}`): {passed}/{len(results)} passed",
            "",
            "| Scenario | Status |",
            "|---|---|",
            *[
                f"| `{r.get('name')}` | {'PASS' if r.get('passed') is True else 'FAIL'} |"
                for r in results
            ],
            "",
        ]
        ns.markdown_summary.parent.mkdir(parents=True, exist_ok=True)
        with ns.markdown_summary.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
    sys.stdout.write(json.dumps(scorecard, indent=2, sort_keys=True) + "\n")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
