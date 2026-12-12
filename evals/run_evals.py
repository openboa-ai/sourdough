"""Deterministic `$0` black-box evaluation runner (zero `src/` imports)."""

from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

DEFAULT_SCENARIO_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class EvalOutcome:
    """Result record for one black-box evaluation scenario."""

    name: str
    passed: bool
    elapsed_ms: int
    detail: str


def _run_blackbox_probe(name: str, python_snippet: str) -> EvalOutcome:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, "-c", python_snippet],
            capture_output=True,
            text=True,
            check=False,
            timeout=DEFAULT_SCENARIO_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return EvalOutcome(
            name=name,
            passed=False,
            elapsed_ms=elapsed_ms,
            detail=f"Timed out after {DEFAULT_SCENARIO_TIMEOUT_SECONDS:.0f}s.",
        )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if proc.returncode == 0:
        summary = proc.stdout.strip() or "Passed."
        return EvalOutcome(name=name, passed=True, elapsed_ms=elapsed_ms, detail=summary)
    err = (proc.stderr or proc.stdout).strip()[:400] or f"exit={proc.returncode}"
    return EvalOutcome(name=name, passed=False, elapsed_ms=elapsed_ms, detail=err)


def run_dev_suite() -> tuple[EvalOutcome, ...]:
    """Execute deterministic `$0` black-box package and fail-closed startup scenarios."""
    probes: tuple[tuple[str, str], ...] = (
        (
            "foundation_production_fail_closed",
            (
                "from pydantic import ValidationError; "
                "from sourdough.foundation.config import RuntimeConfig; "
                "bad = False\n"
                "try:\n"
                "    RuntimeConfig(env='production', host='0.0.0.0')\n"
                "except ValidationError:\n"
                "    bad = True\n"
                "assert bad, 'production non-loopback without TLS must fail closed'\n"
                "print('Verified fail-closed ENV=production startup invariants.')"
            ),
        ),
        (
            "foundation_scrubber_and_ids_contract",
            (
                "from sourdough.foundation.ids import ENTITY_PREFIXES, is_valid_id, new_id; "
                "from sourdough.foundation.scrubbing import SecretScrubber; "
                "assert len(ENTITY_PREFIXES) == 14\n"
                "cid = new_id('company')\n"
                "assert is_valid_id(cid, 'company')\n"
                "scrubber = SecretScrubber(['top-secret-token-value'])\n"
                "out = scrubber.scrub_text('leak=top-secret-token-value')\n"
                "assert 'top-secret-token-value' not in out\n"
                "print('Verified 14 canonical ID prefixes and streaming secret scrubber.')"
            ),
        ),
    )
    return tuple(_run_blackbox_probe(name, snippet) for name, snippet in probes)


def _escape_md_cell(raw: str) -> str:
    return raw.replace("\r", " ").replace("\n", " ").replace("|", r"\|")


def _render_markdown(outcomes: Sequence[EvalOutcome]) -> str:
    lines = [
        "### Sourdough Black-Box Evals (`dev`)",
        "",
        "| Scenario | Result | Elapsed | Detail |",
        "| --- | --- | ---: | --- |",
    ]
    for item in outcomes:
        status = "PASS" if item.passed else "FAIL"
        detail = _escape_md_cell(item.detail)
        lines.append(f"| `{item.name}` | {status} | {item.elapsed_ms}ms | {detail} |")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `python -m evals.run_evals --suite dev`."""
    parser = argparse.ArgumentParser(description="Run Sourdough deterministic black-box evals.")
    parser.add_argument("--suite", choices=("dev",), default="dev")
    parser.add_argument("--markdown-summary", type=pathlib.Path, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    outcomes = run_dev_suite()
    for item in outcomes:
        tag = "PASS" if item.passed else "FAIL"
        sys.stdout.write(f"[{tag}] {item.name} ({item.elapsed_ms}ms) — {item.detail}\n")
    if args.markdown_summary is not None:
        args.markdown_summary.parent.mkdir(parents=True, exist_ok=True)
        with args.markdown_summary.open("a", encoding="utf-8") as fh:
            fh.write(_render_markdown(outcomes))
    return 0 if all(item.passed for item in outcomes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
