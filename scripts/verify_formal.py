"""Anti-gaming formal protocol verification runner (Pure TLA+/TLC + Quint)."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Sequence

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
FORMAL_DIR: Final[Path] = REPO_ROOT / "specs" / "formal"
PINNED_TLA2TOOLS_SHA256: Final[str] = (
    "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
)
SUBPROCESS_TIMEOUT_SEC: Final[float] = 120.0
QUINT_SEED: Final[str] = "42"

_TLC_ACTION_COV_RE: Final[re.Pattern[str]] = re.compile(
    r"^(<[^>]+?\s+line\s+\d+.*?>):\s*(\d+):(\d+)\s*$"
)
_TLC_INVARIANT_ERR_RE: Final[re.Pattern[str]] = re.compile(
    r"Error:\s*Invariant\s+\S+\s+is\s+violated"
)
_QUINT_PARSE_TYPE_ERR_RE: Final[re.Pattern[str]] = re.compile(
    r"Error\s+\[QNT\d+\]|error:\s*(parsing|typechecking)\s+failed"
)
_QUINT_INVARIANT_ERR_RE: Final[re.Pattern[str]] = re.compile(
    r"^error:\s*Invariant violated\s*$", re.MULTILINE
)


class _ToolSetupError(RuntimeError):
    """Raised when required formal tooling or pinned checksum validation is missing/invalid."""


@dataclass(frozen=True, slots=True)
class TlaTarget:
    """One TLA+ specification, configuration, and deliberate broken mutants."""

    name: str
    spec: str
    cfg: str
    mutants: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class QuintTarget:
    """One Quint specification, milestone observations, and deliberate broken mutant steps."""

    name: str
    spec: str
    invariant: str
    observations: tuple[str, ...]
    mutant_steps: tuple[str, ...]
    max_samples: int = 10_000
    max_steps: int = 20


TLA_TARGETS: Final[tuple[TlaTarget, ...]] = (
    TlaTarget(
        name="OutboundGateway",
        spec="OutboundGateway.tla",
        cfg="OutboundGateway.cfg",
        mutants=(
            ("OutboundGateway_MutantCrossMonth.tla", "OutboundGateway_Mutant.cfg"),
            ("OutboundGateway_MutantPauseCancel.tla", "OutboundGateway_Mutant.cfg"),
            ("OutboundGateway_MutantBypassCircuit.tla", "OutboundGateway_Mutant.cfg"),
        ),
    ),
)

QUINT_TARGETS: Final[tuple[QuintTarget, ...]] = (
    QuintTarget(
        name="outbound_gateway",
        spec="outbound_gateway.qnt",
        invariant="allInvariants",
        observations=(
            "reachedCrossMonthReconcile",
            "reachedPauseInterruptedUnknown",
            "reachedCrashRecoveredUnknown",
            "reachedOverrideApprovedExecution",
            "reachedCompleteFailure",
            "reachedTimeoutUnknown",
            "reachedCircuitBreakerBlockedState",
            "reachedApprovedSucceeded",
            "reachedAutoSucceeded",
            "reachedMonthlyCapHold",
            "reachedTimeoutThenReconcile",
        ),
        mutant_steps=(
            "mutantCrossMonthStep",
            "mutantPauseCancelStep",
            "mutantBypassCircuitStep",
        ),
    ),
)


def _run_cmd(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = SUBPROCESS_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(cmd),
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        raise _ToolSetupError(f"Failed to execute {cmd[0]}: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise _ToolSetupError(f"Command timed out after {timeout:.0f}s: {cmd[0]}") from exc


def _find_java() -> str:
    java_home = os.environ.get("JAVA_HOME", "")
    candidates = (
        str(Path(java_home) / "bin" / "java") if java_home else "",
        "/opt/homebrew/opt/openjdk@21/bin/java",
        "/opt/homebrew/opt/openjdk/bin/java",
        shutil.which("java") or "",
    )
    for candidate in candidates:
        if not candidate or not Path(candidate).is_file():
            continue
        try:
            probe = _run_cmd([candidate, "-version"], timeout=15.0)
        except _ToolSetupError:
            continue
        if probe.returncode == 0:
            return candidate
    raise _ToolSetupError("No working Java runtime found (set JAVA_HOME or install OpenJDK 21).")


def _find_tla_jar(explicit: str | None) -> Path:
    candidates = (
        explicit,
        os.environ.get("TLA2TOOLS_JAR"),
        str(Path.home() / ".local" / "share" / "openboa-formal" / "tla2tools-v1.7.4.jar"),
        str(Path.home() / ".local" / "share" / "openboa-formal" / "tla2tools.jar"),
    )
    for raw in candidates:
        if raw and Path(raw).is_file():
            jar_path = Path(raw).resolve()
            digest = hashlib.sha256(jar_path.read_bytes()).hexdigest()
            if digest != PINNED_TLA2TOOLS_SHA256:
                raise _ToolSetupError(
                    f"tla2tools.jar SHA-256 mismatch for {jar_path}: "
                    f"got {digest}, expected {PINNED_TLA2TOOLS_SHA256}."
                )
            return jar_path
    raise _ToolSetupError(
        "tla2tools.jar not found (pass --jar or set TLA2TOOLS_JAR to pinned tla2tools-v1.7.4.jar)."
    )


def _run_tlc(
    java: str, jar: Path, spec: Path, cfg: Path, *, coverage: bool, workers: str
) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="tlc-metadir-") as metadir:
        cmd = [
            java,
            "-XX:+UseParallelGC",
            "-cp",
            str(jar),
            "tlc2.TLC",
            "-workers",
            workers,
            "-metadir",
            metadir,
            "-cleanup",
            "-config",
            str(cfg.resolve()),
        ]
        if coverage:
            cmd.extend(["-coverage", "1"])
        cmd.append(str(spec.resolve()))
        return _run_cmd(cmd, cwd=spec.parent)


def _parse_final_tlc_coverage(output: str) -> dict[str, tuple[int, int]]:
    marker = "The coverage statistics at"
    idx = output.rfind(marker)
    section = output[idx:] if idx != -1 else output
    counts: dict[str, tuple[int, int]] = {}
    for line in section.splitlines():
        match = _TLC_ACTION_COV_RE.match(line.strip())
        if match is not None:
            counts[match.group(1)] = (int(match.group(2)), int(match.group(3)))
    return counts


def _verify_tla_target(target: TlaTarget, *, java: str, jar: Path, workers: str) -> bool:
    spec = FORMAL_DIR / target.spec
    cfg = FORMAL_DIR / target.cfg
    sys.stdout.write(f"[TLA+] Checking {target.name} ({spec.name})\n")
    clean = _run_tlc(java, jar, spec, cfg, coverage=True, workers=workers)
    out = f"{clean.stdout}\n{clean.stderr}"
    if clean.returncode != 0 or "Model checking completed. No error has been found." not in out:
        sys.stderr.write(f"{out}\nFAIL: clean TLC run failed for {target.name}\n")
        return False

    counts = _parse_final_tlc_coverage(out)
    dead = [hdr for hdr, (_distinct, total) in counts.items() if total == 0]
    if not counts or dead:
        sys.stderr.write(f"FAIL: dead or missing TLC action coverage for {target.name}: {dead}\n")
        return False

    summary_match = re.search(r"(\d+ states generated, \d+ distinct states found.*)", out)
    summary = summary_match.group(1) if summary_match else "completed"
    sys.stdout.write(f"  PASS clean model: {summary}; actions={len(counts)} (0 dead)\n")

    for mutant_spec_name, mutant_cfg_name in target.mutants:
        m_spec = FORMAL_DIR / mutant_spec_name
        m_cfg = FORMAL_DIR / mutant_cfg_name
        res = _run_tlc(java, jar, m_spec, m_cfg, coverage=False, workers=workers)
        m_out = f"{res.stdout}\n{res.stderr}"
        inv_match = _TLC_INVARIANT_ERR_RE.search(m_out)
        if res.returncode != 12 or inv_match is None:
            sys.stderr.write(
                f"{m_out}\nFAIL: mutant {mutant_spec_name} did not violate a safety invariant "
                f"(exit={res.returncode}; expected 12)\n"
            )
            return False
        sys.stdout.write(f"  PASS mutant caught: {mutant_spec_name} -> {inv_match.group(0)}\n")
    return True


def _run_quint(quint_bin: str, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "NO_COLOR": "1", "FORCE_COLOR": "0"}
    return _run_cmd([quint_bin, *args], env=env)


def _verify_quint_target(target: QuintTarget, *, quint_bin: str) -> bool:
    spec = FORMAL_DIR / target.spec
    sys.stdout.write(f"[Quint] Simulating {target.name} ({target.max_samples} samples)\n")
    base = [
        "run",
        "--backend",
        "rust",
        "--seed",
        QUINT_SEED,
        "--max-samples",
        str(target.max_samples),
        "--max-steps",
        str(target.max_steps),
        "--invariant",
        target.invariant,
    ]
    sim = _run_quint(quint_bin, [*base, str(spec)])
    sim_out = f"{sim.stdout}\n{sim.stderr}"
    if sim.returncode != 0 or "[ok] No violation found" not in sim_out:
        sys.stderr.write(f"{sim_out}\nFAIL: clean Quint simulation failed for {target.name}\n")
        return False
    sys.stdout.write(f"  PASS clean simulation: {target.invariant}\n")

    for obs in target.observations:
        obs_res = _run_quint(quint_bin, [*base, "--observation", obs, str(spec)])
        obs_out = f"{obs_res.stdout}\n{obs_res.stderr}"
        if obs_res.returncode != 0 or f"Observed {obs}" not in obs_out:
            sys.stderr.write(f"{obs_out}\nFAIL: observation {obs!r} not reached\n")
            return False
        sys.stdout.write(f"  PASS observation reached: {obs}\n")

    for mutant_step in target.mutant_steps:
        m_res = _run_quint(
            quint_bin,
            [
                "run",
                "--backend",
                "rust",
                "--seed",
                QUINT_SEED,
                "--max-samples",
                "5000",
                "--max-steps",
                str(target.max_steps),
                "--step",
                mutant_step,
                "--invariant",
                target.invariant,
                str(spec),
            ],
        )
        m_out = f"{m_res.stdout}\n{m_res.stderr}"
        if (
            _QUINT_PARSE_TYPE_ERR_RE.search(m_out)
            or m_res.returncode == 0
            or _QUINT_INVARIANT_ERR_RE.search(m_out) is None
        ):
            sys.stderr.write(f"{m_out}\nFAIL: mutant step {mutant_step!r} not caught cleanly\n")
            return False
        sys.stdout.write(f"  PASS mutant caught: {mutant_step}\n")
    return True


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify Sourdough formal protocol specs.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--all", action="store_true", help="Run both TLA+/TLC and Quint gates.")
    mode.add_argument("--tla-only", action="store_true", help="Run Pure TLA+/TLC gates only.")
    mode.add_argument("--quint-only", action="store_true", help="Run Quint gates only.")
    parser.add_argument("--jar", default=None, help="Explicit path to pinned tla2tools.jar.")
    parser.add_argument("--workers", default="auto", help="TLC worker count (default: auto).")
    return parser


def _find_quint() -> str:
    quint_bin = shutil.which("quint")
    if quint_bin is None:
        raise _ToolSetupError("quint CLI not found on PATH (or pass --tla-only).")
    return quint_bin


def main(argv: Sequence[str] | None = None) -> int:
    """Execute configured TLA+ and/or Quint anti-gaming verification gates."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    run_tla = not args.quint_only
    run_quint = not args.tla_only
    ok = True
    try:
        if run_tla:
            java = _find_java()
            jar = _find_tla_jar(args.jar)
            for tla_target in TLA_TARGETS:
                ok = _verify_tla_target(tla_target, java=java, jar=jar, workers=args.workers) and ok
        if run_quint:
            quint_bin = _find_quint()
            for q_target in QUINT_TARGETS:
                ok = _verify_quint_target(q_target, quint_bin=quint_bin) and ok
    except _ToolSetupError as exc:
        sys.stderr.write(f"FAIL: {exc}\n")
        return 2
    if not ok:
        return 1
    sys.stdout.write("All formal protocol verification gates passed.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
