"""Single-command local pre-flight verification runner for Sourdough (--fast | --all)."""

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

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_STEP_TIMEOUT_SECONDS = 600.0


@dataclass(frozen=True, slots=True)
class VerifyStep:
    """Single deterministic verification step executed as a subprocess."""

    name: str
    command: tuple[str, ...]
    timeout_seconds: float = DEFAULT_STEP_TIMEOUT_SECONDS


def build_steps(*, run_all: bool, python_exe: str = sys.executable) -> list[VerifyStep]:
    """Build the ordered verification steps for --fast or --all mode."""
    steps: list[VerifyStep] = [
        VerifyStep(
            name="Evergreen docs check",
            command=(python_exe, "-I", ".github/scripts/check_docs.py"),
            timeout_seconds=60.0,
        ),
        VerifyStep(
            name="Python format check",
            command=(
                python_exe,
                "-m",
                "ruff",
                "format",
                "--check",
                "src",
                "external",
                "tests",
                "evals",
                "scripts",
            ),
            timeout_seconds=120.0,
        ),
        VerifyStep(
            name="Python lint check",
            command=(
                python_exe,
                "-m",
                "ruff",
                "check",
                "src",
                "external",
                "tests",
                "evals",
                "scripts",
            ),
            timeout_seconds=120.0,
        ),
        VerifyStep(
            name="Python strict typecheck",
            command=(
                python_exe,
                "-m",
                "mypy",
                "--strict",
                "src",
                "external",
                "tests",
                "evals",
                "scripts",
            ),
            timeout_seconds=300.0,
        ),
    ]
    if (REPO_ROOT / "scripts" / "export_openapi.py").is_file():
        steps.append(
            VerifyStep(
                name="OpenAPI schema freshness",
                command=(python_exe, "-m", "scripts.export_openapi", "--check"),
                timeout_seconds=60.0,
            )
        )

    if run_all:
        steps.append(
            VerifyStep(
                name="Python full test suite",
                command=(python_exe, "-m", "pytest", "-q", "tests"),
                timeout_seconds=600.0,
            )
        )
        steps.append(
            VerifyStep(
                name="Scripted contract tests",
                command=(python_exe, "-m", "evals.run_evals", "--suite", "dev"),
            )
        )
    else:
        steps.append(
            VerifyStep(
                name="Python architecture guard",
                command=(python_exe, "-m", "pytest", "-q", "tests/unit/test_architecture.py"),
                timeout_seconds=120.0,
            )
        )

    steps.extend(
        (
            VerifyStep(
                name="Client typecheck & Biome lint",
                command=("npm", "--prefix", "apps/client", "run", "typecheck"),
                timeout_seconds=180.0,
            ),
            VerifyStep(
                name="Client Yogurt compliance check",
                command=("npm", "--prefix", "apps/client", "run", "check:yogurt"),
                timeout_seconds=180.0,
            ),
        )
    )

    if run_all:
        steps.extend(
            (
                VerifyStep(
                    name="Client full test suite",
                    command=("npm", "--prefix", "apps/client", "test"),
                    timeout_seconds=300.0,
                ),
                VerifyStep(
                    name="Client production build",
                    command=("npm", "--prefix", "apps/client", "run", "build"),
                    timeout_seconds=300.0,
                ),
            )
        )
    else:
        steps.append(
            VerifyStep(
                name="Client architecture guard",
                command=("npm", "--prefix", "apps/client", "test", "--", "architecture.test.ts"),
                timeout_seconds=180.0,
            )
        )

    return steps


def _run_step(step: VerifyStep, *, cwd: pathlib.Path) -> int:
    started = time.monotonic()
    cmd_str = " ".join(step.command)
    sys.stdout.write(f"==> {step.name}: {cmd_str}\n")
    sys.stdout.flush()
    try:
        proc = subprocess.run(
            list(step.command),
            cwd=cwd,
            check=False,
            timeout=step.timeout_seconds,
        )
    except FileNotFoundError as exc:
        sys.stderr.write(f"FAIL {step.name}: command not found ({exc})\n")
        return 127
    except subprocess.TimeoutExpired:
        sys.stderr.write(f"FAIL {step.name}: timed out after {step.timeout_seconds:.0f}s\n")
        return 124
    elapsed = time.monotonic() - started
    if proc.returncode != 0:
        sys.stderr.write(f"FAIL {step.name} (exit {proc.returncode}, {elapsed:.1f}s)\n")
        return proc.returncode
    sys.stdout.write(f"PASS {step.name} ({elapsed:.1f}s)\n")
    sys.stdout.flush()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Sourdough local pre-flight quality and architecture checks."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--fast",
        action="store_true",
        help="Run fast pre-flight checks (docs, format, lint, typecheck, architecture guards).",
    )
    mode.add_argument(
        "--all",
        action="store_true",
        help="Run all checks, pytest, contract scenarios, client tests and build.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute requested pre-flight verification suite and return process exit code."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    run_all = bool(args.all)
    steps = build_steps(run_all=run_all)
    started = time.monotonic()
    for step in steps:
        rc = _run_step(step, cwd=REPO_ROOT)
        if rc != 0:
            return rc
    elapsed = time.monotonic() - started
    mode_label = "--all" if run_all else "--fast"
    sys.stdout.write(
        f"All {len(steps)} verification steps ({mode_label}) passed in {elapsed:.1f}s.\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
