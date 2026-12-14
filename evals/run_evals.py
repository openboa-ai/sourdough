"""Strictly black-box v3 Eval runner (`--suite dev` `$0` vs `--suite live` real harness)."""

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
                    "harness": "scripted",
                    "model": "test-model",
                    "writable_path_globs": ["src/**"],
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

            # Pause company first so scripted task stays queued for deterministic steer/cancel.
            paused = node.api_json(
                "POST",
                "/api/v1/company/pause",
                json_body={"reason": "Eval pause"},
                expected_status=200,
            )
            assert paused["status"] == "paused"
            br_p = node.api_json("GET", "/api/v1/briefing", expected_status=200)
            assert br_p["presence"] == "waiting_on_you"

            task = node.api_json(
                "POST",
                "/api/v1/tasks",
                json_body={
                    "agent_slug": "lead",
                    "title": f"Build feature {secret_val}",
                    "instructions": "Deliver src/out.txt",
                },
                expected_status=201,
            )
            tid = str(task["task_id"])
            assert secret_val not in json.dumps(task)
            steer = node.api_json(
                "POST",
                f"/api/v1/tasks/{tid}/steer",
                json_body={"note": "Use strict formatting"},
                expected_status=200,
            )
            assert steer["latest_update_seq"] == 1
            cancelled = node.api_json("POST", f"/api/v1/tasks/{tid}/cancel", expected_status=200)
            assert cancelled["status"] == "cancelled"
            resumed = node.api_json("POST", "/api/v1/company/resume", expected_status=200)
            assert resumed["status"] == "active"

        # Restart a brand-new black-box server on the same company_dir (`start==recover`).
        with BlackBoxNode(cdir) as restarted:
            co = restarted.api_json("GET", "/api/v1/company", expected_status=200)
            assert co["name"] == "Lifecycle Co"
            assert co["status"] == "active"
            agents = restarted.api_json("GET", "/api/v1/agents", expected_status=200)
            ag_list = agents["agents"]
            assert isinstance(ag_list, list)
            assert len(ag_list) == 1
            assert isinstance(ag_list[0], dict)
            assert ag_list[0]["agent_id"] == lead_id
            t_after = restarted.api_json("GET", f"/api/v1/tasks/{tid}", expected_status=200)
            t_obj = t_after["task"]
            assert isinstance(t_obj, dict)
            assert t_obj["status"] == "cancelled"
            audit = restarted.api_json("GET", "/api/v1/audit", expected_status=200)
            audit_rows = audit["audit"]
            assert isinstance(audit_rows, list)
            assert len(audit_rows) >= 5
            assert secret_val not in json.dumps(audit)
    return {"name": "dev_lifecycle_secrets_pause_and_restart", "passed": True}


def _poll_task_terminal(
    node: BlackBoxNode, task_id: str, *, timeout_seconds: float
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        detail = node.api_json("GET", f"/api/v1/tasks/{task_id}", expected_status=200)
        task = detail["task"]
        sessions = detail.get("sessions", [])
        all_settled = isinstance(sessions, list) and all(
            isinstance(s, dict) and s.get("exit_code") is not None for s in sessions
        )
        if (
            isinstance(task, dict)
            and task.get("status") in {"done", "failed", "cancelled"}
            and all_settled
        ):
            return detail
        time.sleep(0.5)
    raise TimeoutError(f"Task {task_id} did not reach terminal status within {timeout_seconds}s")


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
                    "harness": harness,
                    "model": model,
                    "writable_path_globs": ["src/**"],
                },
                expected_status=201,
            )
            task = node.api_json(
                "POST",
                "/api/v1/tasks",
                json_body={
                    "agent_slug": "builder",
                    "title": "Publish verified src/result.json",
                    "instructions": (
                        "Create `src/result.json` containing valid JSON with "
                        '`{"status": "ready", "count": 42}` and deliver it by calling '
                        "`sourdough_submit` with `expected_update_seq=0`."
                    ),
                },
                expected_status=201,
            )
            tid = str(task["task_id"])
            detail = _poll_task_terminal(node, tid, timeout_seconds=timeout_seconds)
            task_obj = detail["task"]
            assert isinstance(task_obj, dict)
            passed = task_obj.get("status") == "done" and bool(task_obj.get("rollback_sha"))
            if passed:
                f_res = node.api_json(
                    "GET",
                    "/api/v1/workspace/file",
                    params={"path": "src/result.json"},
                    expected_status=200,
                )
                parsed = json.loads(str(f_res["content"]))
                passed = parsed == {"status": "ready", "count": 42}
                undo = node.api_json(
                    "POST",
                    f"/api/v1/tasks/{tid}/undo",
                    json_body={"reason": "Live eval undo check"},
                    expected_status=200,
                )
                passed = (
                    passed
                    and undo.get("already_undone") is False
                    and bool(undo.get("reverted_sha"))
                )
            sessions = detail.get("sessions", [])
            return {
                "name": "live_standing_check_and_undo",
                "passed": passed,
                "harness": harness,
                "model": model,
                "task_status": task_obj.get("status"),
                "sessions": sessions,
            }


def main(argv: Sequence[str] | None = None) -> int:
    """Run black-box Sourdough v3 Eval suite (`dev` or `live`) and print JSON scorecard."""
    parser = argparse.ArgumentParser(description="Sourdough v3 black-box Eval runner.")
    parser.add_argument("--suite", choices=("dev", "live"), default="dev")
    parser.add_argument("--harness", choices=("codex", "claude", "gemini"), default="codex")
    parser.add_argument("--model", default="gpt-5.6-luna")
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
