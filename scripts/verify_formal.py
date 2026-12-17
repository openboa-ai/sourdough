"""Single-source Quint formal design verification + ephemeral ITF live MBT runner."""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Sequence

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
FORMAL_DIR: Final[Path] = REPO_ROOT / "specs" / "formal"
TRACES_ENV_VAR: Final[str] = "SOURDOUGH_FORMAL_TRACES_DIR"
SUBPROCESS_TIMEOUT_SEC: Final[float] = 180.0
QUINT_SEED: Final[str] = "42"

_QUINT_PARSE_TYPE_ERR_RE: Final[re.Pattern[str]] = re.compile(
    r"Error\s+\[QNT\d+\]|error:\s*(parsing|typechecking)\s+failed"
)
_QUINT_INVARIANT_ERR_RE: Final[re.Pattern[str]] = re.compile(
    r"^error:\s*Invariant violated\s*$", re.MULTILINE
)


class ToolSetupError(RuntimeError):
    """Raised when required formal verification tooling is missing or fails to launch."""


@dataclass(frozen=True, slots=True)
class QuintTarget:
    """One single-source Quint protocol specification and its live MBT test module."""

    name: str
    spec: str
    invariant: str
    observations: tuple[str, ...]
    mutant_steps: tuple[str, ...]
    mbt_test: str
    n_random_traces: int = 4
    max_samples: int = 50_000
    obs_max_samples: int = 4_000
    max_steps: int = 20


QUINT_TARGETS: Final[tuple[QuintTarget, ...]] = (
    QuintTarget(
        name="work_queue",
        spec="work_queue.qnt",
        invariant="allInvariants",
        observations=(
            "reachedOpenBoardClaimed",
            "reachedSameAgentMultiPartitionParallel",
            "reachedP1ReservedSlotBlockedLowPriority",
            "reachedP1UsedReservedSlot",
            "reachedSignalBeforeWaitImmediateReturn",
            "reachedAsyncSignalWokeWaitingWork",
            "reachedWaitDeadlineExpiredWake",
            "reachedDependencyFailureImmediateWake",
            "reachedCascadingCancel",
            "reachedCrashLeaseRecovery",
            "reachedSilentNoOpTerminal",
            "reachedSignalDuplicateDropped",
            "reachedForgedSignalRejected",
            "reachedTriggerCircuitBreaker",
            "reachedTreeBudgetCapBlocked",
        ),
        mutant_steps=(
            "mutantDoublePartitionRunStep",
            "mutantLostSignalBeforeWaitStep",
            "mutantStarveP1ReserveStep",
            "mutantDoubleOpenClaimStep",
            "mutantOverlappingPathsStep",
            "mutantDuplicateSignalCreatesDuplicateWorkStep",
            "mutantAcceptForgedWebhookSignalStep",
        ),
        mbt_test="tests/formal_mbt/test_work_queue_mbt.py",
        obs_max_samples=10_000,
        max_steps=25,
    ),
    QuintTarget(
        name="verification_gate",
        spec="verification_gate.qnt",
        invariant="allInvariants",
        observations=(
            "reachedMultiChangesetSameWork",
            "reachedAuditAutoConvergedMerge",
            "reachedAuditChangesRequestedThenReworked",
            "reachedAuditRoundLimitEscalatedProposal",
            "reachedLedgerOnlyDoneWithoutChangeset",
            "reachedCleanNoOpTerminal",
            "reachedPhaseBCrashConverged",
            "reachedPhaseACrashRolledBack",
            "reachedIdempotentChangesetUndo",
            "reachedCrossAgentMemoryDenied",
            "reachedStaleSeqSubmitRejected",
            "reachedProposalApprovedLanded",
            "reachedProposalStaleShaRefused",
            "reachedAuditReadAllowed",
            "reachedExternalAuditApproved",
            "reachedExternalAuditChangesRequested",
            "reachedExternalAuditLimitEscalated",
            "reachedExternalProposalApprovedDone",
            "reachedExternalProposalStaleSeqRefused",
        ),
        mutant_steps=(
            "mutantCrossAgentMemoryWriteStep",
            "mutantStaleAuditAutoConvergeStep",
            "mutantNoOpDropsDirtyDiffStep",
            "mutantEmptyDoneWithoutEffectStep",
            "mutantStaleSeqMergeStep",
            "mutantAuditExternalWriteStep",
            "mutantSelfAuditExternalWorkStep",
        ),
        mbt_test="tests/formal_mbt/test_verification_gate_mbt.py",
        obs_max_samples=10_000,
        max_steps=25,
    ),
    QuintTarget(
        name="external_gateway",
        spec="external_gateway.qnt",
        invariant="allInvariants",
        observations=(
            "reachedReadTimeoutRetrySucceeded",
            "reachedQueryFirstAutoReconcileCommitted",
            "reachedQueryFirstCrossMonthRefund",
            "reachedProbeInconclusiveFounderReconcile",
            "reachedPauseInterruptedWriteToUnknown",
            "reachedCrashRecoveredWriteToUnknown",
            "reachedIdempotentWriteRetry",
            "reachedMcpRugPullBlocked",
            "reachedMcpRePinRecovered",
        ),
        mutant_steps=(
            "mutantReadTimeoutCausesDeadlockStep",
            "mutantQueryFirstWrongMonthRefundStep",
            "mutantBlindRetryUnknownWriteStep",
            "mutantAcceptUnpinnedRugPullToolStep",
        ),
        mbt_test="tests/formal_mbt/test_external_gateway_mbt.py",
        obs_max_samples=10_000,
        max_steps=25,
    ),
    QuintTarget(
        name="commons_quota",
        spec="commons_quota.qnt",
        invariant="allInvariants",
        observations=(
            "reachedP1ReservedDenial",
            "reachedAgentCapDenial",
            "reachedTotalCapDenial",
            "reachedP1EmergencySlotUsed",
            "reachedRolloverRecovery",
            "reachedRetryUnderFullWindow",
            "reachedFailureNoRefund",
            "reachedCrashPreservesQuota",
            "reachedHeldOverrideAccounted",
            "reachedHeldRejectedNoLeak",
            "reachedPeerPostRateLimited",
            "reachedExecuteContinuesUnderAuditCap",
            "reachedAgentRetired",
        ),
        mutant_steps=(
            "mutantStarveP1Step",
            "mutantExceedAgentCapStep",
            "mutantRefundOnFailureStep",
            "mutantPeerPostBureaucracyStormStep",
        ),
        mbt_test="tests/formal_mbt/test_commons_quota_mbt.py",
        obs_max_samples=10_000,
        max_steps=25,
    ),
    QuintTarget(
        name="memory_lifecycle",
        spec="memory_lifecycle.qnt",
        invariant="allInvariants",
        observations=(
            "reachedOwnAgentMemoryWrite",
            "reachedRetiredAgentMemoryFrozen",
            "reachedCompanyMemoryPromoted",
            "reachedCompanyMemoryCapRejected",
            "reachedFounderTasteAnchorMirrored",
            "reachedSleepTimeGcReclaimedSpace",
            "reachedGcCasAbortedOnConcurrentPromotion",
        ),
        mutant_steps=(
            "mutantCrossAgentWriteStep",
            "mutantWriteRetiredAgentMemoryStep",
            "mutantGcDeletesFounderAnchorStep",
            "mutantGcIgnoresConcurrentPromotionStep",
        ),
        mbt_test="tests/formal_mbt/test_memory_lifecycle_mbt.py",
        obs_max_samples=10_000,
        max_steps=25,
    ),
    QuintTarget(
        name="runtime_containment",
        spec="runtime_containment.qnt",
        invariant="allInvariants",
        observations=(
            "reachedParallelSandboxesActive",
            "reachedUnpricedModelPreservesRawTokens",
            "reachedKilledRunReportsUnknownKilled",
            "reachedSecretRotatedWhileRunInflight",
            "reachedScrubberDrainedAfterRunExit",
            "reachedPauseZeroMsRevokedTokens",
            "reachedStaleTokenRejected",
            "reachedCrashReapedOrphanSandboxes",
        ),
        mutant_steps=(
            "mutantStaleTokenAcceptedStep",
            "mutantWrongSecretScopeStep",
            "mutantPrematureScrubberDropStep",
            "mutantFakeZeroCostOnKilledRunStep",
        ),
        mbt_test="tests/formal_mbt/test_runtime_containment_mbt.py",
        obs_max_samples=10_000,
        max_steps=25,
    ),
)


def get_target(name: str) -> QuintTarget:
    """Look up one registered `QuintTarget` by canonical name."""
    for target in QUINT_TARGETS:
        if target.name == name:
            return target
    known = ", ".join(t.name for t in QUINT_TARGETS)
    raise KeyError(f"Unknown formal target {name!r} (known: {known}).")


def trace_slot_names(target: QuintTarget) -> tuple[str, ...]:
    """Return the deterministic random + milestone ITF trace slot names for `target`."""
    random_slots = tuple(f"rand_{idx}" for idx in range(target.n_random_traces))
    return (*random_slots, *target.observations)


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
        raise ToolSetupError(f"Failed to execute {cmd[0]}: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ToolSetupError(f"Command timed out after {timeout:.0f}s: {cmd[0]}") from exc


def find_quint(explicit: str | None = None) -> str:
    """Locate a working `quint` executable (CLI arg -> env -> PATH)."""
    raw = explicit or os.environ.get("QUINT_BIN") or shutil.which("quint")
    if not raw or not Path(raw).is_file():
        raise ToolSetupError(
            "quint binary not found (install Quint v0.35.0, pass --quint, or set QUINT_BIN)."
        )
    return str(Path(raw).resolve())


def _run_quint(quint_bin: str, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "NO_COLOR": "1", "FORCE_COLOR": "0"}
    return _run_cmd([quint_bin, *args], env=env)


def export_target_traces(
    target: QuintTarget,
    out_dir: Path,
    *,
    quint_bin: str | None = None,
) -> dict[str, Path]:
    """Export deterministic random + milestone ITF traces from `target.spec` into `out_dir`."""
    resolved_quint = find_quint(quint_bin)
    spec = FORMAL_DIR / target.spec
    out_dir.mkdir(parents=True, exist_ok=True)

    rand_pattern = out_dir / f"{target.name}_rand_{{seq}}.itf.json"
    rand_proc = _run_quint(
        resolved_quint,
        [
            "run",
            str(spec),
            "--backend=rust",
            f"--seed={QUINT_SEED}",
            "--max-samples=200",
            f"--max-steps={target.max_steps}",
            f"--invariant={target.invariant}",
            f"--n-traces={target.n_random_traces}",
            f"--out-itf={rand_pattern}",
        ],
    )
    if rand_proc.returncode != 0:
        detail = f"{rand_proc.stdout}\n{rand_proc.stderr}".strip()
        raise RuntimeError(f"Failed exporting random ITF traces for {target.name}:\n{detail}")

    for obs in target.observations:
        obs_path = out_dir / f"{target.name}_{obs}.itf.json"
        obs_proc = _run_quint(
            resolved_quint,
            [
                "run",
                str(spec),
                "--backend=rust",
                f"--seed={QUINT_SEED}",
                f"--max-samples={target.obs_max_samples}",
                f"--max-steps={target.max_steps}",
                f"--invariant={target.invariant}",
                f"--observation={obs}",
                f"--out-itf={obs_path}",
            ],
        )
        if obs_proc.returncode != 0 or not obs_path.is_file():
            detail = f"{obs_proc.stdout}\n{obs_proc.stderr}".strip()
            raise RuntimeError(
                f"Failed exporting milestone ITF trace {obs} for {target.name}:\n{detail}"
            )

    exported: dict[str, Path] = {}
    for slot in trace_slot_names(target):
        path = out_dir / f"{target.name}_{slot}.itf.json"
        if not path.is_file():
            raise RuntimeError(f"Expected exported ITF trace missing: {path}")
        exported[slot] = path
    return exported


def _verify_clean_simulation(target: QuintTarget, *, quint_bin: str, spec: Path) -> bool:
    clean = _run_quint(
        quint_bin,
        [
            "run",
            str(spec),
            "--backend=rust",
            f"--seed={QUINT_SEED}",
            f"--max-samples={target.max_samples}",
            f"--max-steps={target.max_steps}",
            f"--invariant={target.invariant}",
        ],
    )
    if clean.returncode != 0:
        sys.stderr.write(f"{clean.stdout}\n{clean.stderr}\nFAIL: clean Quint run failed\n")
        return False
    sys.stdout.write(
        f"  PASS clean simulation: {target.invariant} held across {target.max_samples} samples\n"
    )
    return True


def _verify_observations(target: QuintTarget, *, quint_bin: str, spec: Path) -> bool:
    for obs in target.observations:
        res = _run_quint(
            quint_bin,
            [
                "run",
                str(spec),
                "--backend=rust",
                f"--seed={QUINT_SEED}",
                f"--max-samples={target.obs_max_samples}",
                f"--max-steps={target.max_steps}",
                f"--observation={obs}",
            ],
        )
        if res.returncode != 0:
            sys.stderr.write(
                f"{res.stdout}\n{res.stderr}\nFAIL: observation {obs} not reached "
                f"in {target.name}\n"
            )
            return False
        sys.stdout.write(f"  PASS observation reached: {obs}\n")
    return True


def _verify_mutants(target: QuintTarget, *, quint_bin: str, spec: Path) -> bool:
    for mutant in target.mutant_steps:
        res = _run_quint(
            quint_bin,
            [
                "run",
                str(spec),
                "--backend=rust",
                f"--seed={QUINT_SEED}",
                f"--max-samples={target.obs_max_samples}",
                f"--max-steps={target.max_steps}",
                f"--step={mutant}",
                f"--invariant={target.invariant}",
            ],
        )
        m_out = f"{res.stdout}\n{res.stderr}"
        has_parse_err = _QUINT_PARSE_TYPE_ERR_RE.search(m_out) is not None
        has_inv_err = _QUINT_INVARIANT_ERR_RE.search(m_out) is not None
        if res.returncode == 0 or has_parse_err or not has_inv_err:
            sys.stderr.write(
                f"{m_out}\nFAIL: mutant {mutant} did not fail with an invariant violation\n"
            )
            return False
        sys.stdout.write(f"  PASS mutant caught: {mutant} -> error: Invariant violated\n")
    return True


def _verify_quint_target(target: QuintTarget, *, quint_bin: str) -> bool:
    spec = FORMAL_DIR / target.spec
    sys.stdout.write(
        f"[Quint] Checking {target.name} ({spec.name}, {target.max_samples} samples, rust)\n"
    )
    return (
        _verify_clean_simulation(target, quint_bin=quint_bin, spec=spec)
        and _verify_observations(target, quint_bin=quint_bin, spec=spec)
        and _verify_mutants(target, quint_bin=quint_bin, spec=spec)
    )


def _check_junit_zero_skips(junit_path: Path) -> tuple[int, int]:
    root = ET.parse(junit_path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    total = sum(int(s.attrib.get("tests", 0)) for s in suites)
    skipped = sum(int(s.attrib.get("skipped", 0)) for s in suites)
    return total, skipped


def _run_live_mbt(
    targets: Sequence[QuintTarget],
    *,
    quint_bin: str,
    filtered: bool,
) -> bool:
    with tempfile.TemporaryDirectory(prefix="sourdough-formal-itf-") as tmp_dir:
        base = Path(tmp_dir)
        traces_dir = base / "traces"
        junit_path = base / "formal-mbt-junit.xml"
        workers = max(1, min(len(targets), os.cpu_count() or 2))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                (t, pool.submit(export_target_traces, t, traces_dir, quint_bin=quint_bin))
                for t in targets
            ]
            for target, fut in futs:
                exported = fut.result()
                sys.stdout.write(
                    f"[MBT] Exported {len(exported)} fresh ephemeral ITF traces for {target.name}\n"
                )
        pytest_paths = (
            [str(REPO_ROOT / t.mbt_test) for t in targets]
            if filtered
            else [str(REPO_ROOT / "tests")]
        )
        env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
        env[TRACES_ENV_VAR] = str(traces_dir)
        proc = _run_cmd(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-o",
                "addopts=",
                "-m",
                "formal_mbt",
                f"--junitxml={junit_path}",
                *pytest_paths,
            ],
            cwd=REPO_ROOT,
            env=env,
            timeout=300.0,
        )
        if proc.stdout:
            sys.stdout.write(proc.stdout)
        if proc.stderr:
            sys.stderr.write(proc.stderr)
        if proc.returncode != 0:
            sys.stderr.write("FAIL: live formal MBT conformance suite failed\n")
            return False
        total, skipped = _check_junit_zero_skips(junit_path)
        min_tests = sum(len(trace_slot_names(t)) + 1 for t in targets)
        if total < min_tests or skipped > 0:
            sys.stderr.write(
                f"FAIL: formal MBT must run >= {min_tests} tests with 0 skips "
                f"(tests={total}, skipped={skipped})\n"
            )
            return False
        sys.stdout.write(f"[MBT] PASS live code conformance: {total} passed, 0 skipped\n")
        return True


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Sourdough single-source Quint design checks and ephemeral live MBT."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--all",
        action="store_true",
        help="Run Quint design checks, ephemeral ITF trace export, and live pytest MBT (default).",
    )
    mode.add_argument(
        "--quint-only",
        action="store_true",
        help="Run Quint design checks only (skip ephemeral ITF export and live pytest MBT).",
    )
    parser.add_argument(
        "--target",
        action="append",
        default=[],
        help="Verify only named formal target(s); defaults to all registered targets.",
    )
    parser.add_argument(
        "--quint",
        help="Explicit path to quint binary (else QUINT_BIN or PATH).",
    )
    return parser


def _resolve_targets(names: Sequence[str]) -> tuple[QuintTarget, ...]:
    if not names:
        return QUINT_TARGETS
    try:
        return tuple(get_target(name) for name in names)
    except KeyError as exc:
        raise ToolSetupError(str(exc)) from exc


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint: exit 0 on pass, 1 on verification failure, 2 on tool/setup errors."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        targets = _resolve_targets(args.target)
        quint_bin = find_quint(args.quint)
        workers = max(1, min(len(targets), os.cpu_count() or 2))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = [pool.submit(_verify_quint_target, t, quint_bin=quint_bin) for t in targets]
            if not all(fut.result() for fut in results):
                return 1
        if not args.quint_only and not _run_live_mbt(
            targets, quint_bin=quint_bin, filtered=bool(args.target)
        ):
            return 1
    except (ToolSetupError, RuntimeError) as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2
    sys.stdout.write("[Formal] ALL DESIGN & LIVE CODE CONFORMANCE GATES PASSED.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
