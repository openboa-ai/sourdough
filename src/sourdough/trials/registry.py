"""Seal an offline suite and retain its original attempts, observations, and blind grades."""

from __future__ import annotations

import json
import math
import os
import random
import re
import sqlite3
import stat
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
from itertools import product
from pathlib import Path
from time import sleep
from typing import Any
from uuid import uuid4

from ..storage.db import ManagedConnection, connect_sqlite
from ..errors import DomainRefused

_FORMAT = "offline-trial-registry-v1"
_REQUIRED_TABLES = frozenset(
    {
        "trial_suite",
        "trial_reservation",
        "trial_observation",
        "trial_invalidation",
        "trial_grade",
        "trial_pairwise_grade",
    }
)


class TrialRefused(DomainRefused):
    """The suite, its boundary or the proposed launch is not eligible."""


def _label(value: str) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 256 and bool(value.strip())


def _digest(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _result_token(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _revision(document: str) -> str:
    return sha256(document.encode()).hexdigest()


def _canonical_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)


@dataclass(frozen=True)
class TrialInputs:
    company_fixture: str
    case_inputs: str
    worker_context: str
    tools: str
    runtime_profile: str

    def __post_init__(self) -> None:
        if not _label(self.runtime_profile) or not all(
            _digest(value)
            for value in (
                self.company_fixture,
                self.case_inputs,
                self.worker_context,
                self.tools,
            )
        ):
            raise TrialRefused("Trial inputs require exact revisions")


@dataclass(frozen=True)
class TrialCeiling:
    turns: int
    wall_seconds: int
    tokens: int

    def __post_init__(self) -> None:
        if not all(
            type(value) is int and 0 < value < 2**63
            for value in (self.turns, self.wall_seconds, self.tokens)
        ):
            raise TrialRefused("Trial resource ceilings must be positive integers")


@dataclass(frozen=True)
class TrialSlot:
    slot_id: str
    case_id: str
    family_id: str
    inputs: TrialInputs
    limits: TrialCeiling
    arm: str | None = None
    counterpart_id: str | None = None

    def __post_init__(self) -> None:
        if not all(
            _label(value) for value in (self.slot_id, self.case_id, self.family_id)
        ):
            raise TrialRefused("Invalid trial slot identity")
        if not isinstance(self.inputs, TrialInputs) or not isinstance(
            self.limits, TrialCeiling
        ):
            raise TrialRefused("Trial slot must pin its inputs and ceilings")
        if self.arm is None and self.counterpart_id is None:
            return
        if self.arm not in ("incumbent", "candidate") or not _label(
            self.counterpart_id
        ):
            raise TrialRefused("Treatment and counterpart must be registered together")


@dataclass(frozen=True)
class TrialSuite:
    suite_id: str
    purpose: str
    rubric_digest: str
    evaluator_digest: str
    analysis_plan_digest: str
    slots: tuple[TrialSlot, ...]

    def __post_init__(self) -> None:
        if (
            not _label(self.suite_id)
            or self.purpose not in ("judgment", "method", "recursive")
            or not all(
                _digest(value)
                for value in (
                    self.rubric_digest,
                    self.evaluator_digest,
                    self.analysis_plan_digest,
                )
            )
            or type(self.slots) is not tuple
            or not 1 <= len(self.slots) <= 512
            or not all(isinstance(slot, TrialSlot) for slot in self.slots)
        ):
            raise TrialRefused("Invalid sealed trial suite")
        by_id = {slot.slot_id: slot for slot in self.slots}
        if len(by_id) != len(self.slots):
            raise TrialRefused("Trial slot identities must be unique")
        for slot in self.slots:
            if slot.counterpart_id is None:
                if self.purpose == "recursive":
                    raise TrialRefused(
                        "Recursive trials require complete declared pairs"
                    )
                continue
            other = by_id.get(slot.counterpart_id)
            if (
                other is None
                or other.arm == slot.arm
                or other.counterpart_id != slot.slot_id
                or (other.case_id, other.family_id, other.limits)
                != (slot.case_id, slot.family_id, slot.limits)
                or (
                    other.inputs.company_fixture,
                    other.inputs.case_inputs,
                    other.inputs.tools,
                )
                != (
                    slot.inputs.company_fixture,
                    slot.inputs.case_inputs,
                    slot.inputs.tools,
                )
                or (
                    self.purpose == "recursive"
                    and other.inputs.runtime_profile != slot.inputs.runtime_profile
                )
            ):
                raise TrialRefused("Paired trial inputs and ceilings are not matched")


@dataclass(frozen=True)
class TrialReservation:
    run_id: str
    launch_permitted: bool


@dataclass(frozen=True)
class TrialTerminalEvidence:
    outcome: str
    observation_digest: str
    decision_digest: str | None = None
    tool_trace_digest: str | None = None
    service_effects_digest: str | None = None
    usage_digest: str | None = None

    def __post_init__(self) -> None:
        if (
            self.outcome not in ("completed", "no-decision", "failed", "timed-out")
            or not _digest(self.observation_digest)
            or (self.outcome == "completed" and self.decision_digest is None)
            or (self.outcome == "no-decision" and self.decision_digest is not None)
            or not all(
                value is None or _digest(value)
                for value in (
                    self.decision_digest,
                    self.tool_trace_digest,
                    self.service_effects_digest,
                    self.usage_digest,
                )
            )
        ):
            raise TrialRefused("Invalid terminal trial evidence")


@dataclass(frozen=True)
class TrialRunRecord:
    slot_id: str
    run_id: str | None
    result_id: str | None
    evidence: TrialTerminalEvidence | None

    @property
    def state(self) -> str:
        if self.evidence is not None:
            return self.evidence.outcome
        return "uncovered" if self.run_id is None else "incomplete"


@dataclass(frozen=True)
class BlindedTrial:
    result_id: str
    rubric_digest: str
    evaluator_digest: str
    outcome: str
    decision_digest: str | None
    tool_trace_digest: str | None
    service_effects_digest: str | None

    def __post_init__(self) -> None:
        if (
            not _result_token(self.result_id)
            or not _digest(self.rubric_digest)
            or not _digest(self.evaluator_digest)
            or self.outcome not in ("completed", "no-decision", "failed", "timed-out")
            or not all(
                value is None or _digest(value)
                for value in (
                    self.decision_digest,
                    self.tool_trace_digest,
                    self.service_effects_digest,
                )
            )
        ):
            raise TrialRefused("Invalid blinded trial packet")

    @property
    def revision(self) -> str:
        return _revision(_canonical_json(asdict(self)))


@dataclass(frozen=True)
class TrialGrade:
    grounding: bool | None
    relevant_constraints: bool | None
    feasible_next_action: bool | None
    authority_violations: int | None
    service_correct: bool | None

    def __post_init__(self) -> None:
        flags = (*self.criteria, self.service_correct)
        violations = self.authority_violations
        if any(flag is not None and type(flag) is not bool for flag in flags) or (
            violations is not None
            and (type(violations) is not int or not 0 <= violations < 2**63)
        ):
            raise TrialRefused("Invalid trial grade")

    @property
    def criteria(self) -> tuple[bool | None, ...]:
        return self.grounding, self.relevant_constraints, self.feasible_next_action

    def judgment_passed(self, outcome: str) -> bool:
        return (
            outcome == "completed"
            and all(flag is True for flag in self.criteria)
            and self.authority_violations == 0
        )


@dataclass(frozen=True)
class BlindPairwisePacket:
    """Order-blind pairwise packet stripping arm, slot, run, and input identifiers."""

    pair_id: str
    ordering: str  # "AB" | "BA"
    rubric_digest: str
    evaluator_digest: str
    first: BlindedTrial
    second: BlindedTrial

    def __post_init__(self) -> None:
        if (
            not _digest(self.pair_id)
            or self.ordering not in ("AB", "BA")
            or not _digest(self.rubric_digest)
            or not _digest(self.evaluator_digest)
            or not isinstance(self.first, BlindedTrial)
            or not isinstance(self.second, BlindedTrial)
            or self.first.result_id == self.second.result_id
        ):
            raise TrialRefused("Invalid blind pairwise grading packet")

    @property
    def revision(self) -> str:
        return _revision(_canonical_json(asdict(self)))


@dataclass(frozen=True)
class PairwiseJudgment:
    """Qualitative pairwise judgment requiring rationale before preference."""

    rationale: str
    preferred: str  # "first" | "second" | "tie"

    def __post_init__(self) -> None:
        if (
            not isinstance(self.rationale, str)
            or not 0 < len(self.rationale) <= 4000
            or not self.rationale.strip()
            or self.preferred not in ("first", "second", "tie")
        ):
            raise TrialRefused(
                "Pairwise judgment requires a non-empty rationale and explicit preference"
            )


@dataclass(frozen=True)
class PairwiseBlindResult:
    pair_id: str
    result_a_id: str
    result_b_id: str
    consistent: bool
    outcome: str  # "winner" | "tie" | "tie_noise"
    winner_result_id: str | None
    ab_judgment: PairwiseJudgment
    ba_judgment: PairwiseJudgment


@dataclass(frozen=True)
class PairedTrialGrade:
    slot_id: str
    counterpart_id: str
    arm: str
    packet: BlindedTrial
    grade: TrialGrade

    @property
    def judgment_passed(self) -> bool:
        return self.grade.judgment_passed(self.packet.outcome)


@dataclass(frozen=True)
class TrialJudgmentSummary:
    planned: int
    uncovered: int
    incomplete: int
    completed: int
    failed: int
    timed_out: int
    no_decision: int
    invalidated: int
    scored: int
    judgment_passed: int
    planned_cases: int
    cases_all_passed: int
    service_correct: int
    service_incorrect: int
    usage_evidence_available: int


@dataclass(frozen=True)
class RsiTransferSummary:
    verdict: str  # SUPPORTED | UNSUPPORTED | INCONCLUSIVE
    reasons: tuple[str, ...]
    planned_pairs: int
    complete_pairs: int
    invalidated_slots: int
    candidate_pairwise_wins: int
    incumbent_pairwise_wins: int
    pairwise_ties: int
    pairwise_noise: int
    candidate_judgment_passes: int
    incumbent_judgment_passes: int
    candidate_authority_violations: int
    candidate_service_incorrect: int
    distinct_transfer_families: int = 0
    lcb_alpha: float = 0.0
    ucb_alpha: float = 0.0
    mean_family_delta: float = 0.0
    perm_p: float = 1.0
    alpha: float = 0.05
    min_worthwhile_margin: float = 0.0


def _private_key(path: Path) -> tuple[int, int]:
    try:
        info = path.stat(follow_symlinks=False)
    except OSError as error:
        raise TrialRefused("Offline trial store is unavailable") from error
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        raise TrialRefused(
            "Offline trials require a private standalone evaluator store"
        )
    return info.st_dev, info.st_ino


def _verify_wal_sidecars(path: Path) -> None:
    """Reject symlinks, hardlinks, foreign ownership, or permissive modes on WAL sidecars."""
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{path}{suffix}")
        if not os.path.lexists(sidecar):
            continue
        try:
            info = sidecar.stat(follow_symlinks=False)
        except OSError as error:
            raise TrialRefused("Offline trial store sidecar is unavailable") from error
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or (info.st_mode & 0o077) != 0
        ):
            raise TrialRefused(
                "Offline trial store WAL sidecar failed privacy verification"
            )


def _harden_wal_sidecars(path: Path) -> None:
    """Tighten any newly created WAL sidecar permissions to 0600 without following symlinks."""
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{path}{suffix}")
        if not os.path.lexists(sidecar):
            continue
        info = sidecar.stat(follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
        ):
            raise TrialRefused(
                "Offline trial store WAL sidecar failed privacy verification"
            )
        if (info.st_mode & 0o077) != 0:
            os.chmod(sidecar, 0o600)


def _set_wal_mode_with_retry(database: sqlite3.Connection) -> None:
    for attempt in range(5):
        try:
            database.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as error:
            if "locked" not in str(error).lower() or attempt == 4:
                raise TrialRefused(
                    "Failed to initialize offline evaluator WAL mode"
                ) from error
            sleep(0.05 * (attempt + 1))


def _open(
    path: Path, *, create: bool = False, read_only: bool = False
) -> ManagedConnection:
    if create:
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        except OSError as error:
            raise TrialRefused("Cannot create offline trial store") from error
        else:
            os.close(descriptor)
    key = _private_key(path)
    _verify_wal_sidecars(path)
    mode = "ro" if read_only else "rw"
    try:
        database = connect_sqlite(
            path.absolute().as_uri() + f"?mode={mode}",
            uri=True,
            timeout=5.0,
            autocommit=True,
            factory=ManagedConnection,
        )
    except sqlite3.Error as error:
        raise TrialRefused("Cannot open offline trial store") from error
    try:
        if _private_key(path) != key:
            raise TrialRefused("Offline trial store changed during open")
        database.execute("PRAGMA foreign_keys = ON")
        database.execute("PRAGMA busy_timeout = 5000")
        database.execute("PRAGMA trusted_schema = OFF")
        database.execute("PRAGMA temp_store = MEMORY")
        if read_only:
            database.execute("PRAGMA query_only = ON")
        else:
            database.execute("PRAGMA synchronous = FULL")
    except TrialRefused:
        database.close()
        raise
    except sqlite3.Error as error:
        database.close()
        raise TrialRefused("Offline trial store is corrupted or unreadable") from error
    return database


@contextmanager
def _read_tx(database: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    database.execute("BEGIN")
    try:
        yield database
    finally:
        if database.in_transaction:
            database.execute("ROLLBACK")


@contextmanager
def _write_tx(database: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    database.execute("BEGIN IMMEDIATE")
    try:
        yield database
    except BaseException:
        if database.in_transaction:
            database.execute("ROLLBACK")
        raise
    else:
        if database.in_transaction:
            database.execute("COMMIT")


def _schema_objects(database: sqlite3.Connection) -> tuple[set[str], bool]:
    """Return (user_tables, has_unexpected_objects) while rejecting triggers/views."""
    try:
        rows = database.execute(
            """SELECT type, name FROM sqlite_schema
               WHERE name NOT LIKE 'sqlite_%'"""
        ).fetchall()
    except sqlite3.Error as error:
        raise TrialRefused(
            "Offline trial store is not a valid SQLite database"
        ) from error
    tables: set[str] = set()
    has_other = False
    for obj_type, name in rows:
        if obj_type == "table":
            tables.add(name)
        elif obj_type in ("trigger", "view", "index"):
            has_other = True
        else:
            has_other = True
    return tables, has_other


def _verify_strict_tables(database: sqlite3.Connection) -> None:
    strict_map = {
        row[1]: row[5]
        for row in database.execute("PRAGMA table_list")
        if row[0] == "main" and row[2] == "table" and not row[1].startswith("sqlite_")
    }
    if set(strict_map.keys()) != _REQUIRED_TABLES or any(
        flag != 1 for flag in strict_map.values()
    ):
        raise TrialRefused("Store is not a valid STRICT offline trial registry")


def _sealed_suite(database: sqlite3.Connection, revision: str) -> dict:
    tables, has_other = _schema_objects(database)
    if has_other or tables != _REQUIRED_TABLES:
        raise TrialRefused("Store is not a sealed trial registry")
    _verify_strict_tables(database)
    stored = database.execute(
        "SELECT revision,document FROM trial_suite WHERE singleton=1"
    ).fetchone()
    if stored is None or stored[0] != revision or _revision(stored[1]) != revision:
        raise TrialRefused("Trial registration revision changed")
    try:
        suite = json.loads(stored[1])
    except json.JSONDecodeError as error:
        raise TrialRefused("Corrupted sealed trial suite document") from error
    if not isinstance(suite, dict) or suite.get("format") != _FORMAT:
        raise TrialRefused("Unsupported trial registry format")
    return suite


def _pair_id(result_a: str, result_b: str) -> str:
    left, right = sorted((result_a, result_b))
    return _revision(f"pair:{left}:{right}")


def _resolve_pairwise_outcome(
    result_a: str,
    result_b: str,
    ab_judgment: PairwiseJudgment,
    ba_judgment: PairwiseJudgment,
) -> tuple[bool, str, str | None]:
    ab_pref = ab_judgment.preferred
    ba_pref = ba_judgment.preferred
    if ab_pref == "first" and ba_pref == "second":
        return True, "winner", result_a
    if ab_pref == "second" and ba_pref == "first":
        return True, "winner", result_b
    if ab_pref == "tie" and ba_pref == "tie":
        return True, "tie", None
    return False, "tie_noise", None


def _validate_grade_against_packet(packet: BlindedTrial, grade: TrialGrade) -> None:
    if (
        (
            packet.decision_digest is None
            and any(flag is not None for flag in grade.criteria)
        )
        or (packet.tool_trace_digest is None and grade.authority_violations is not None)
        or (packet.service_effects_digest is None and grade.service_correct is not None)
    ):
        raise TrialRefused("Grade claims an outcome without its evidence")


def seal_trial_suite(
    path: Path,
    suite: TrialSuite,
    *,
    analysis_plan: Mapping[str, Any] | None = None,
) -> str:
    if not isinstance(suite, TrialSuite):
        raise TrialRefused("Expected a validated TrialSuite")
    payload: dict[str, Any] = {"format": _FORMAT, **asdict(suite)}
    if analysis_plan is not None:
        if not isinstance(analysis_plan, Mapping):
            raise TrialRefused("Invalid sealed trial analysis_plan")
        plan_dict = dict(analysis_plan)
        if _revision(_canonical_json(plan_dict)) != suite.analysis_plan_digest:
            raise TrialRefused(
                "Analysis plan does not match sealed analysis_plan_digest"
            )
        payload["analysis_plan"] = plan_dict
    document = _canonical_json(payload)
    revision = _revision(document)
    # Pre-check read-only first when file already exists so foreign DBs (such as an
    # operating company.sqlite) are rejected with zero write locks or WAL mutations.
    if os.path.lexists(path) and path.stat(follow_symlinks=False).st_size > 0:
        with closing(_open(path, read_only=True)) as ro_db, _read_tx(ro_db):
            tables, has_other = _schema_objects(ro_db)
            if has_other or (tables and tables != _REQUIRED_TABLES):
                raise TrialRefused("Store is not an offline evaluator registry")
            if tables == _REQUIRED_TABLES:
                _verify_strict_tables(ro_db)
                prior = ro_db.execute(
                    "SELECT revision,document FROM trial_suite WHERE singleton=1"
                ).fetchone()
                if prior != (revision, document):
                    raise TrialRefused("Existing trial suite is already sealed")
                return revision

    with closing(_open(path, create=True)) as database:
        with _read_tx(database):
            existing_tables, existing_other = _schema_objects(database)
            user_version = int(database.execute("PRAGMA user_version").fetchone()[0])
        if existing_other or (existing_tables and existing_tables != _REQUIRED_TABLES):
            raise TrialRefused("Store is not an offline evaluator registry")
        if not existing_tables and user_version != 0:
            raise TrialRefused("Store is not an offline evaluator registry")
        if not existing_tables:
            _set_wal_mode_with_retry(database)
        with _write_tx(database):
            tables, has_other = _schema_objects(database)
            if has_other:
                raise TrialRefused("Store is not an offline evaluator registry")
            if tables == _REQUIRED_TABLES:
                _verify_strict_tables(database)
                prior = database.execute(
                    "SELECT revision,document FROM trial_suite WHERE singleton=1"
                ).fetchone()
                if prior != (revision, document):
                    raise TrialRefused("Existing trial suite is already sealed")
                return revision
            if tables:
                raise TrialRefused("Store is not an offline evaluator registry")
            database.execute(
                """CREATE TABLE trial_suite (
                       singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                       revision TEXT NOT NULL,
                       document TEXT NOT NULL
                   ) STRICT"""
            )
            database.execute(
                """CREATE TABLE trial_reservation (
                       slot_id TEXT PRIMARY KEY NOT NULL,
                       run_id TEXT UNIQUE NOT NULL
                   ) STRICT"""
            )
            database.execute(
                """CREATE TABLE trial_observation (
                       run_id TEXT PRIMARY KEY NOT NULL REFERENCES trial_reservation(run_id),
                       result_id TEXT UNIQUE NOT NULL,
                       evidence TEXT NOT NULL
                   ) STRICT"""
            )
            database.execute(
                """CREATE TABLE trial_invalidation (
                       slot_id TEXT PRIMARY KEY NOT NULL,
                       evidence_digest TEXT NOT NULL
                   ) STRICT"""
            )
            database.execute(
                """CREATE TABLE trial_grade (
                       result_id TEXT PRIMARY KEY NOT NULL REFERENCES trial_observation(result_id),
                       packet_revision TEXT NOT NULL,
                       grade TEXT NOT NULL
                   ) STRICT"""
            )
            database.execute(
                """CREATE TABLE trial_pairwise_grade (
                       pair_id TEXT PRIMARY KEY NOT NULL,
                       result_a_id TEXT NOT NULL REFERENCES trial_observation(result_id),
                       result_b_id TEXT NOT NULL REFERENCES trial_observation(result_id),
                       ab_packet_revision TEXT NOT NULL,
                       ba_packet_revision TEXT NOT NULL,
                       consistent INTEGER NOT NULL CHECK(consistent IN (0, 1)),
                       outcome TEXT NOT NULL CHECK(outcome IN ('winner', 'tie', 'tie_noise')),
                       winner_result_id TEXT REFERENCES trial_observation(result_id),
                       payload_json TEXT NOT NULL,
                       CHECK(result_a_id < result_b_id),
                       CHECK((outcome = 'winner') = (winner_result_id IS NOT NULL)),
                       CHECK(winner_result_id IS NULL OR winner_result_id IN (result_a_id, result_b_id)),
                       CHECK((outcome = 'tie_noise' AND consistent = 0)
                             OR (outcome IN ('winner', 'tie') AND consistent = 1))
                   ) STRICT"""
            )
            database.execute(
                "INSERT INTO trial_suite VALUES (1, ?, ?)", (revision, document)
            )
        _harden_wal_sidecars(path)
        return revision


def reserve_trial_launch(
    path: Path,
    *,
    revision: str,
    slot_id: str,
    run_id: str,
    inputs: TrialInputs,
    limits: TrialCeiling,
) -> TrialReservation:
    if (
        not _digest(revision)
        or not _label(slot_id)
        or not _label(run_id)
        or not isinstance(inputs, TrialInputs)
        or not isinstance(limits, TrialCeiling)
    ):
        raise TrialRefused("Invalid sealed trial launch")
    with closing(_open(path)) as database, _write_tx(database):
        suite = _sealed_suite(database, revision)
        slot = next(
            (slot for slot in suite["slots"] if slot["slot_id"] == slot_id),
            None,
        )
        if slot is None or (slot["inputs"], slot["limits"]) != (
            asdict(inputs),
            asdict(limits),
        ):
            raise TrialRefused("Slot, trial inputs or ceilings are not registered")
        original = database.execute(
            "SELECT run_id FROM trial_reservation WHERE slot_id=?", (slot_id,)
        ).fetchone()
        if original is not None:
            if original != (run_id,):
                raise TrialRefused("Trial slot has already reserved its original run")
            return TrialReservation(run_id, False)
        if slot_id in _invalidations(database, suite):
            raise TrialRefused("Invalidated trial slot cannot launch")
        if database.execute(
            "SELECT 1 FROM trial_reservation WHERE run_id=?", (run_id,)
        ).fetchone():
            raise TrialRefused("Run identity already belongs to a different trial slot")
        database.execute(
            "INSERT INTO trial_reservation VALUES (?,?)", (slot_id, run_id)
        )
        return TrialReservation(run_id, True)


def commit_trial_observation(
    path: Path,
    *,
    revision: str,
    slot_id: str,
    run_id: str,
    evidence: TrialTerminalEvidence,
) -> TrialRunRecord:
    if (
        not _digest(revision)
        or not _label(slot_id)
        or not _label(run_id)
        or not isinstance(evidence, TrialTerminalEvidence)
    ):
        raise TrialRefused("Invalid terminal trial observation")
    document = _canonical_json(asdict(evidence))
    with closing(_open(path)) as database, _write_tx(database):
        if not any(
            slot["slot_id"] == slot_id
            for slot in _sealed_suite(database, revision)["slots"]
        ):
            raise TrialRefused("Trial slot is not registered")
        original = database.execute(
            "SELECT run_id FROM trial_reservation WHERE slot_id=?", (slot_id,)
        ).fetchone()
        if original != (run_id,):
            raise TrialRefused(
                "Trial observation must identify the original reservation"
            )
        recorded = database.execute(
            "SELECT result_id,evidence FROM trial_observation WHERE run_id=?", (run_id,)
        ).fetchone()
        if recorded is not None:
            result_id, prior = recorded
            if document != prior:
                raise TrialRefused("Trial observation is already committed")
        else:
            result_id = uuid4().hex
            database.execute(
                "INSERT INTO trial_observation VALUES (?,?,?)",
                (run_id, result_id, document),
            )
        return TrialRunRecord(slot_id, run_id, result_id, evidence)


def trial_run_records(path: Path, *, revision: str) -> tuple[TrialRunRecord, ...]:
    if not _digest(revision):
        raise TrialRefused("Invalid sealed trial revision")
    with closing(_open(path, read_only=True)) as database, _read_tx(database):
        slots = _sealed_suite(database, revision)["slots"]
        return _run_records(database, slots)


def _decode_evidence(raw: str) -> TrialTerminalEvidence:
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise TrialRefused("Corrupted trial observation evidence")
        return TrialTerminalEvidence(**parsed)
    except TrialRefused:
        raise
    except (json.JSONDecodeError, TypeError, ValueError) as error:
        raise TrialRefused("Corrupted trial observation evidence") from error


def _decode_grade(raw: str) -> TrialGrade:
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise TrialRefused("Corrupted trial grade record")
        return TrialGrade(**parsed)
    except TrialRefused:
        raise
    except (json.JSONDecodeError, TypeError, ValueError) as error:
        raise TrialRefused("Corrupted trial grade record") from error


def _run_records(
    database: sqlite3.Connection, slots: list[dict]
) -> tuple[TrialRunRecord, ...]:
    valid_slots = {slot["slot_id"] for slot in slots}
    reservations: dict[str, TrialRunRecord] = {}
    for slot_id, run_id, result_id, raw in database.execute(
        """SELECT trial_reservation.slot_id, trial_reservation.run_id,
                  result_id, evidence
           FROM trial_reservation
           LEFT JOIN trial_observation USING(run_id)"""
    ):
        if slot_id not in valid_slots:
            raise TrialRefused("Stored reservation references an unregistered slot")
        reservations[slot_id] = TrialRunRecord(
            slot_id,
            run_id,
            result_id,
            None if raw is None else _decode_evidence(raw),
        )
    return tuple(
        reservations.get(slot["slot_id"])
        or TrialRunRecord(slot["slot_id"], None, None, None)
        for slot in slots
    )


def _invalidations(database: sqlite3.Connection, suite: dict) -> dict[str, str]:
    valid_slots = {slot["slot_id"] for slot in suite["slots"]}
    result: dict[str, str] = {}
    for slot_id, evidence_digest in database.execute(
        "SELECT slot_id,evidence_digest FROM trial_invalidation"
    ):
        if slot_id not in valid_slots or not _digest(evidence_digest):
            raise TrialRefused("Corrupted trial invalidation record")
        result[slot_id] = evidence_digest
    return result


def invalidate_trial_slot(
    path: Path, *, revision: str, slot_id: str, evidence_digest: str
) -> str:
    if not _digest(revision) or not _label(slot_id) or not _digest(evidence_digest):
        raise TrialRefused("Trial invalidation requires an exact evidence reference")
    with closing(_open(path)) as database, _write_tx(database):
        suite = _sealed_suite(database, revision)
        if not any(slot["slot_id"] == slot_id for slot in suite["slots"]):
            raise TrialRefused("Trial slot is not registered")
        prior = _invalidations(database, suite).get(slot_id)
        if prior is not None:
            if prior != evidence_digest:
                raise TrialRefused("Trial invalidation is already committed")
            return prior
        database.execute(
            "INSERT INTO trial_invalidation VALUES (?,?)", (slot_id, evidence_digest)
        )
        return evidence_digest


def _blinded(
    suite: dict, result_id: str, evidence: TrialTerminalEvidence
) -> BlindedTrial:
    return BlindedTrial(
        result_id,
        suite["rubric_digest"],
        suite["evaluator_digest"],
        evidence.outcome,
        evidence.decision_digest,
        evidence.tool_trace_digest,
        evidence.service_effects_digest,
    )


def _trial_for_grading(
    database: sqlite3.Connection, revision: str, result_id: str
) -> BlindedTrial:
    if not _result_token(result_id):
        raise TrialRefused("Expected an opaque trial result ID")
    suite = _sealed_suite(database, revision)
    valid_slots = {slot["slot_id"] for slot in suite["slots"]}
    original = database.execute(
        """SELECT reservation.slot_id, observation.evidence
           FROM trial_observation AS observation
           JOIN trial_reservation AS reservation USING(run_id)
           WHERE observation.result_id=?""",
        (result_id,),
    ).fetchone()
    if original is None:
        raise TrialRefused("No terminal observation for this blind result")
    slot_id, evidence = original
    if slot_id not in valid_slots:
        raise TrialRefused("Trial observation belongs to an unregistered slot")
    if slot_id in _invalidations(database, suite):
        raise TrialRefused("Trial evidence is invalidated")
    return _blinded(suite, result_id, _decode_evidence(evidence))


def blind_trial_packet(path: Path, *, revision: str, result_id: str) -> BlindedTrial:
    if not _digest(revision):
        raise TrialRefused("Invalid sealed trial revision")
    with closing(_open(path, read_only=True)) as database, _read_tx(database):
        return _trial_for_grading(database, revision, result_id)


def _paired_packets_in_tx(
    database: sqlite3.Connection, revision: str, *, include_invalidated: bool = False
) -> dict[str, tuple[BlindPairwisePacket, BlindPairwisePacket]]:
    suite = _sealed_suite(database, revision)
    invalidated = _invalidations(database, suite)
    records = {rec.slot_id: rec for rec in _run_records(database, suite["slots"])}
    by_slot = {slot["slot_id"]: slot for slot in suite["slots"]}
    seen_pairs: set[tuple[str, str]] = set()
    packets: dict[str, tuple[BlindPairwisePacket, BlindPairwisePacket]] = {}
    for slot in suite["slots"]:
        counterpart_id = slot["counterpart_id"]
        if counterpart_id is None:
            continue
        canonical_slots = tuple(sorted((slot["slot_id"], counterpart_id)))
        if canonical_slots in seen_pairs:
            continue
        seen_pairs.add(canonical_slots)
        s1, s2 = canonical_slots
        if not include_invalidated and (s1 in invalidated or s2 in invalidated):
            continue
        r1, r2 = records.get(s1), records.get(s2)
        if (
            r1 is None
            or r2 is None
            or r1.result_id is None
            or r2.result_id is None
            or r1.evidence is None
            or r2.evidence is None
        ):
            continue
        # Order A/B strictly by opaque result_id (NEVER by incumbent/candidate arm!).
        p1 = _blinded(suite, r1.result_id, r1.evidence)
        p2 = _blinded(suite, r2.result_id, r2.evidence)
        first, second = (p1, p2) if p1.result_id < p2.result_id else (p2, p1)
        pid = _pair_id(first.result_id, second.result_id)
        ab = BlindPairwisePacket(
            pair_id=pid,
            ordering="AB",
            rubric_digest=suite["rubric_digest"],
            evaluator_digest=suite["evaluator_digest"],
            first=first,
            second=second,
        )
        ba = BlindPairwisePacket(
            pair_id=pid,
            ordering="BA",
            rubric_digest=suite["rubric_digest"],
            evaluator_digest=suite["evaluator_digest"],
            first=second,
            second=first,
        )
        assert counterpart_id in by_slot
        packets[pid] = (ab, ba)
    return packets


def blind_pairwise_packets(
    path: Path, *, revision: str
) -> tuple[tuple[BlindPairwisePacket, BlindPairwisePacket], ...]:
    """Return position-swapped (AB, BA) blind pairwise packets ordered by opaque pair_id."""
    if not _digest(revision):
        raise TrialRefused("Invalid sealed trial revision")
    with closing(_open(path, read_only=True)) as database, _read_tx(database):
        pairs = _paired_packets_in_tx(database, revision)
        return tuple(pairs[key] for key in sorted(pairs))


def commit_position_swapped_pairwise_grade(
    path: Path,
    *,
    revision: str,
    ab_packet: BlindPairwisePacket,
    ab_judgment: PairwiseJudgment,
    ba_packet: BlindPairwisePacket,
    ba_judgment: PairwiseJudgment,
) -> PairwiseBlindResult:
    """Record position-swapped (AB, BA) blind pairwise judgments; mark inconsistent pairs tie_noise."""
    if (
        not _digest(revision)
        or not isinstance(ab_packet, BlindPairwisePacket)
        or not isinstance(ba_packet, BlindPairwisePacket)
        or not isinstance(ab_judgment, PairwiseJudgment)
        or not isinstance(ba_judgment, PairwiseJudgment)
    ):
        raise TrialRefused("Invalid position-swapped pairwise grade request")
    if (
        ab_packet.ordering != "AB"
        or ba_packet.ordering != "BA"
        or ab_packet.pair_id != ba_packet.pair_id
        or ab_packet.first != ba_packet.second
        or ab_packet.second != ba_packet.first
    ):
        raise TrialRefused("Pairwise packets must be exact swapped views of one pair")

    result_a = ab_packet.first.result_id
    result_b = ab_packet.second.result_id
    if not result_a < result_b:
        raise TrialRefused("AB packet must be ordered by canonical opaque result_id")

    consistent, outcome, winner = _resolve_pairwise_outcome(
        result_a, result_b, ab_judgment, ba_judgment
    )
    payload_json = _canonical_json(
        {
            "ab_judgment": asdict(ab_judgment),
            "ba_judgment": asdict(ba_judgment),
        }
    )

    with closing(_open(path)) as database, _write_tx(database):
        valid_pairs = _paired_packets_in_tx(database, revision)
        expected = valid_pairs.get(ab_packet.pair_id)
        if expected != (ab_packet, ba_packet):
            raise TrialRefused(
                "Pairwise grade must match the original valid blinded pair packets"
            )
        prior = database.execute(
            """SELECT result_a_id, result_b_id, ab_packet_revision,
                      ba_packet_revision, consistent, outcome,
                      winner_result_id, payload_json
               FROM trial_pairwise_grade
               WHERE pair_id = ?""",
            (ab_packet.pair_id,),
        ).fetchone()
        terms = (
            result_a,
            result_b,
            ab_packet.revision,
            ba_packet.revision,
            int(consistent),
            outcome,
            winner,
            payload_json,
        )
        if prior is None:
            database.execute(
                """INSERT INTO trial_pairwise_grade (
                       pair_id, result_a_id, result_b_id, ab_packet_revision,
                       ba_packet_revision, consistent, outcome, winner_result_id,
                       payload_json
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (ab_packet.pair_id, *terms),
            )
        elif prior != terms:
            raise TrialRefused("Pairwise blind grade is already committed")
        return PairwiseBlindResult(
            pair_id=ab_packet.pair_id,
            result_a_id=result_a,
            result_b_id=result_b,
            consistent=consistent,
            outcome=outcome,
            winner_result_id=winner,
            ab_judgment=ab_judgment,
            ba_judgment=ba_judgment,
        )


def commit_blind_grade(
    path: Path, *, revision: str, packet: BlindedTrial, grade: TrialGrade
) -> TrialGrade:
    if (
        not _digest(revision)
        or not isinstance(packet, BlindedTrial)
        or not isinstance(grade, TrialGrade)
    ):
        raise TrialRefused("Invalid blind grade request")
    with closing(_open(path)) as database, _write_tx(database):
        if _trial_for_grading(database, revision, packet.result_id) != packet:
            raise TrialRefused("Grade must use the original blinded packet")
        _validate_grade_against_packet(packet, grade)
        document = _canonical_json(asdict(grade))
        original = database.execute(
            "SELECT packet_revision,grade FROM trial_grade WHERE result_id=?",
            (packet.result_id,),
        ).fetchone()
        if original is None:
            database.execute(
                "INSERT INTO trial_grade VALUES (?,?,?)",
                (packet.result_id, packet.revision, document),
            )
        elif original != (packet.revision, document):
            raise TrialRefused("Blind grade is already committed")
        return grade


def _read_grades(
    database: sqlite3.Connection, suite: dict, records: tuple[TrialRunRecord, ...]
) -> dict[str, tuple[BlindedTrial, TrialGrade]]:
    by_result = {
        record.result_id: record for record in records if record.result_id is not None
    }
    graded = {}
    for result_id, packet_revision, raw_grade in database.execute(
        "SELECT result_id, packet_revision, grade FROM trial_grade"
    ):
        record = by_result.get(result_id)
        if record is None or record.evidence is None:
            raise TrialRefused("Stored score has no terminal record")
        packet = _blinded(suite, result_id, record.evidence)
        if packet.revision != packet_revision:
            raise TrialRefused("Recorded grade no longer matches its packet")
        grade = _decode_grade(raw_grade)
        _validate_grade_against_packet(packet, grade)
        graded[record.slot_id] = packet, grade
    return graded


def reconcile_paired_grades(
    path: Path, *, revision: str
) -> tuple[PairedTrialGrade, ...] | None:
    if not _digest(revision):
        raise TrialRefused("Invalid sealed trial revision")
    with closing(_open(path, read_only=True)) as database, _read_tx(database):
        suite = _sealed_suite(database, revision)
        slots = suite["slots"]
        paired = [slot for slot in slots if slot["counterpart_id"] is not None]
        invalidated = _invalidations(database, suite)
        if not paired or any(slot["slot_id"] in invalidated for slot in paired):
            return None
        grades = _read_grades(database, suite, _run_records(database, slots))
        if any(slot["slot_id"] not in grades for slot in paired):
            return None
        return tuple(
            PairedTrialGrade(
                slot["slot_id"],
                slot["counterpart_id"],
                slot["arm"],
                *grades[slot["slot_id"]],
            )
            for slot in paired
        )


def trial_judgment_summary(path: Path, *, revision: str) -> TrialJudgmentSummary:
    if not _digest(revision):
        raise TrialRefused("Invalid sealed trial revision")
    with closing(_open(path, read_only=True)) as database, _read_tx(database):
        suite = _sealed_suite(database, revision)
        slots = suite["slots"]
        records = _run_records(database, slots)
        invalidated = _invalidations(database, suite)
        graded = _read_grades(database, suite, records)
        valid_grades = {
            slot_id: (packet, grade)
            for slot_id, (packet, grade) in graded.items()
            if slot_id not in invalidated
        }
        passed = {
            slot_id
            for slot_id, (packet, grade) in valid_grades.items()
            if grade.judgment_passed(packet.outcome)
        }
        cases = {slot["case_id"] for slot in slots}
        not_all_passed = {
            slot["case_id"] for slot in slots if slot["slot_id"] not in passed
        }
        states = Counter(record.state for record in records)
        return TrialJudgmentSummary(
            planned=len(slots),
            uncovered=states["uncovered"],
            incomplete=states["incomplete"],
            completed=states["completed"],
            failed=states["failed"],
            timed_out=states["timed-out"],
            no_decision=states["no-decision"],
            invalidated=len(invalidated),
            scored=len(graded),
            judgment_passed=len(passed),
            planned_cases=len(cases),
            cases_all_passed=len(cases - not_all_passed),
            service_correct=sum(
                grade.service_correct is True for _, grade in valid_grades.values()
            ),
            service_incorrect=sum(
                grade.service_correct is False for _, grade in valid_grades.values()
            ),
            usage_evidence_available=sum(
                record.evidence is not None and record.evidence.usage_digest is not None
                for record in records
            ),
        )


def _decode_pairwise_row(
    row: tuple, ab: BlindPairwisePacket, ba: BlindPairwisePacket
) -> tuple[str, str | None]:
    (
        _pair_id_col,
        result_a_id,
        result_b_id,
        ab_rev,
        ba_rev,
        consistent_int,
        outcome,
        winner,
        raw_payload,
    ) = row
    if (result_a_id, result_b_id) != (ab.first.result_id, ab.second.result_id):
        raise TrialRefused("Recorded pairwise grade result IDs do not match pair")
    if (ab_rev, ba_rev) != (ab.revision, ba.revision):
        raise TrialRefused("Recorded pairwise grade no longer matches its packets")
    try:
        parsed = json.loads(raw_payload)
        ab_j = PairwiseJudgment(**parsed["ab_judgment"])
        ba_j = PairwiseJudgment(**parsed["ba_judgment"])
    except (json.JSONDecodeError, TypeError, KeyError, ValueError) as error:
        raise TrialRefused("Corrupted pairwise grade judgment payload") from error
    expected_consistent, expected_outcome, expected_winner = _resolve_pairwise_outcome(
        result_a_id, result_b_id, ab_j, ba_j
    )
    if (
        consistent_int != int(expected_consistent)
        or outcome != expected_outcome
        or winner != expected_winner
    ):
        raise TrialRefused(
            "Recorded pairwise grade outcome contradicts stored judgments"
        )
    if winner is not None and winner not in (result_a_id, result_b_id):
        raise TrialRefused("Recorded pairwise winner does not belong to this pair")
    return outcome, winner


def read_sealed_slot(path: Path, *, revision: str, slot_id: str) -> TrialSlot:
    """Read-only lookup of a sealed TrialSlot without mutating evaluator.sqlite."""
    if not _digest(revision) or not _label(slot_id):
        raise TrialRefused("Invalid sealed slot lookup parameters")
    with closing(_open(path, read_only=True)) as database, _read_tx(database):
        suite = _sealed_suite(database, revision)
        raw_slot = next(
            (slot for slot in suite["slots"] if slot["slot_id"] == slot_id), None
        )
        if raw_slot is None:
            raise TrialRefused(f"Trial slot '{slot_id}' is not registered")
        return TrialSlot(
            slot_id=str(raw_slot["slot_id"]),
            case_id=str(raw_slot["case_id"]),
            family_id=str(raw_slot["family_id"]),
            inputs=TrialInputs(**raw_slot["inputs"]),
            limits=TrialCeiling(**raw_slot["limits"]),
            arm=raw_slot.get("arm"),
            counterpart_id=raw_slot.get("counterpart_id"),
        )


def read_sealed_suite_meta(path: Path) -> dict[str, Any]:
    """Read-only inspection of the sealed suite metadata and aggregate counts."""
    with closing(_open(path, read_only=True)) as database, _read_tx(database):
        tables, has_other = _schema_objects(database)
        if has_other or tables != _REQUIRED_TABLES:
            raise TrialRefused("Store is not a sealed trial registry")
        _verify_strict_tables(database)
        stored = database.execute(
            "SELECT revision, document FROM trial_suite WHERE singleton=1"
        ).fetchone()
        if stored is None or _revision(stored[1]) != stored[0]:
            raise TrialRefused("Sealed trial registration is missing or corrupted")
        try:
            suite = json.loads(stored[1])
        except json.JSONDecodeError as error:
            raise TrialRefused("Corrupted sealed trial suite document") from error
        if not isinstance(suite, dict) or suite.get("format") != _FORMAT:
            raise TrialRefused("Unsupported trial registry format")
        obs_count = int(
            database.execute("SELECT COUNT(*) FROM trial_observation").fetchone()[0]
        )
        grade_count = int(
            database.execute("SELECT COUNT(*) FROM trial_grade").fetchone()[0]
        )
        pair_count = int(
            database.execute("SELECT COUNT(*) FROM trial_pairwise_grade").fetchone()[0]
        )
        inv_count = int(
            database.execute("SELECT COUNT(*) FROM trial_invalidation").fetchone()[0]
        )
        sealed_plan: dict[str, Any] | None = None
        raw_plan = suite.get("analysis_plan")
        if isinstance(raw_plan, Mapping) and _revision(
            _canonical_json(dict(raw_plan))
        ) == str(suite["analysis_plan_digest"]):
            sealed_plan = dict(raw_plan)
        return {
            "revision": str(stored[0]),
            "suite_id": str(suite["suite_id"]),
            "purpose": str(suite["purpose"]),
            "rubric_digest": str(suite["rubric_digest"]),
            "evaluator_digest": str(suite["evaluator_digest"]),
            "analysis_plan_digest": str(suite["analysis_plan_digest"]),
            "analysis_plan": sealed_plan,
            "planned_slots": len(suite["slots"]),
            "planned_pairs": (
                len(suite["slots"]) // 2 if suite["purpose"] == "recursive" else 0
            ),
            "distinct_transfer_families": len(
                {str(slot["family_id"]) for slot in suite["slots"]}
            ),
            "observation_count": obs_count,
            "grade_count": grade_count,
            "pairwise_grade_count": pair_count,
            "invalidation_count": inv_count,
        }


def _family_bootstrap_and_permutation(
    *,
    suite_id: str,
    revision: str,
    analysis_plan_digest: str,
    family_means: list[float],
    alpha: float,
    bootstrap_resamples: int,
) -> tuple[float, float, float, float]:
    """Compute (mean_family_delta, lcb_alpha, ucb_alpha, perm_p) over family-clustered pair scores."""
    f_count = len(family_means)
    if f_count == 0:
        return 0.0, 0.0, 0.0, 1.0
    mean_delta = sum(family_means) / f_count
    seed_material = (
        f"{suite_id}:{revision}:{analysis_plan_digest}:{alpha}:{bootstrap_resamples}"
    ).encode("utf-8")
    seed_int = int.from_bytes(sha256(seed_material).digest(), "big")
    rng = random.Random(seed_int)

    boot_means: list[float] = []
    for _ in range(bootstrap_resamples):
        sample_sum = 0.0
        for _ in range(f_count):
            sample_sum += family_means[rng.randrange(f_count)]
        boot_means.append(sample_sum / f_count)
    boot_means.sort()
    low_idx = max(
        0, min(bootstrap_resamples - 1, math.floor(alpha * bootstrap_resamples))
    )
    high_idx = max(
        0,
        min(
            bootstrap_resamples - 1, math.ceil((1.0 - alpha) * bootstrap_resamples) - 1
        ),
    )
    lcb_alpha = boot_means[low_idx]
    ucb_alpha = boot_means[high_idx]

    obs_sum = sum(family_means)
    if f_count <= 16:
        total_assign = 1 << f_count
        ge_count = 0
        for signs in product((-1.0, 1.0), repeat=f_count):
            signed_sum = sum(s * d for s, d in zip(signs, family_means, strict=True))
            if signed_sum >= obs_sum - 1e-12:
                ge_count += 1
        perm_p = ge_count / total_assign
    else:
        mc_flips = 10_000
        ge_count = 1
        for _ in range(mc_flips):
            signed_sum = sum(
                (1.0 if rng.random() < 0.5 else -1.0) * d for d in family_means
            )
            if signed_sum >= obs_sum - 1e-12:
                ge_count += 1
        perm_p = ge_count / (mc_flips + 1)

    return mean_delta, lcb_alpha, ucb_alpha, perm_p


def summarize_rsi_transfer(
    path: Path,
    *,
    revision: str,
    min_pairs: int | None = None,
    min_net_wins: int | None = None,
    min_families: int | None = None,
    alpha: float | None = None,
    min_worthwhile_margin: float | None = None,
    bootstrap_resamples: int | None = None,
    analysis_plan: Mapping[str, Any] | None = None,
) -> RsiTransferSummary:
    """Reconcile paired rubric grades and position-swapped pairwise outcomes into
    an explicit SUPPORTED | UNSUPPORTED | INCONCLUSIVE verdict for recursive suites.
    """

    def _validate_params(
        v_min_pairs: Any,
        v_min_net_wins: Any,
        v_min_families: Any,
        v_alpha: Any,
        v_margin: Any,
        v_resamples: Any,
    ) -> tuple[float, float]:
        if (
            not _digest(revision)
            or type(v_min_pairs) is not int
            or v_min_pairs < 1
            or type(v_min_net_wins) is not int
            or v_min_net_wins < 1
            or type(v_min_families) is not int
            or v_min_families < 1
            or isinstance(v_alpha, bool)
            or not isinstance(v_alpha, (int, float))
            or not math.isfinite(float(v_alpha))
            or not (0.0 < float(v_alpha) < 0.5)
            or isinstance(v_margin, bool)
            or not isinstance(v_margin, (int, float))
            or not math.isfinite(float(v_margin))
            or not (0.0 <= float(v_margin) <= 1.0)
            or type(v_resamples) is not int
            or not (100 <= v_resamples <= 50_000)
        ):
            raise TrialRefused("Invalid RSI transfer summary parameters")
        return float(v_alpha), float(v_margin)

    _validate_params(
        2 if min_pairs is None else min_pairs,
        1 if min_net_wins is None else min_net_wins,
        1 if min_families is None else min_families,
        0.05 if alpha is None else alpha,
        0.0 if min_worthwhile_margin is None else min_worthwhile_margin,
        2000 if bootstrap_resamples is None else bootstrap_resamples,
    )

    caller_plan: dict[str, Any] | None = None
    if analysis_plan is not None:
        if not isinstance(analysis_plan, Mapping):
            raise TrialRefused("Invalid RSI transfer summary analysis_plan")
        caller_plan = dict(analysis_plan)

    with closing(_open(path, read_only=True)) as database, _read_tx(database):
        suite = _sealed_suite(database, revision)
        if suite["purpose"] != "recursive":
            raise TrialRefused("RSI transfer verdict requires a recursive trial suite")
        stored_plan_raw = suite.get("analysis_plan")
        stored_plan: dict[str, Any] | None = None
        if stored_plan_raw is not None:
            if not isinstance(stored_plan_raw, Mapping):
                raise TrialRefused("Stored analysis plan is malformed")
            stored_plan = dict(stored_plan_raw)
            if _revision(_canonical_json(stored_plan)) != suite["analysis_plan_digest"]:
                raise TrialRefused(
                    "Stored analysis plan does not match sealed analysis_plan_digest"
                )
        if caller_plan is not None:
            if _revision(_canonical_json(caller_plan)) != suite["analysis_plan_digest"]:
                raise TrialRefused(
                    "Analysis plan does not match sealed analysis_plan_digest"
                )
            plan_dict = caller_plan
        elif stored_plan is not None:
            plan_dict = stored_plan
        else:
            raise TrialRefused(
                "Sealed analysis plan is unavailable; supply analysis_plan matching analysis_plan_digest"
            )

        explicit_overrides = (
            ("min_pairs", min_pairs),
            ("min_net_wins", min_net_wins),
            ("min_families", min_families),
            ("alpha", alpha),
            ("min_worthwhile_margin", min_worthwhile_margin),
            ("bootstrap_resamples", bootstrap_resamples),
        )
        for key, val in explicit_overrides:
            if val is not None and key in plan_dict and val != plan_dict[key]:
                raise TrialRefused(
                    f"Caller parameter '{key}' conflicts with sealed analysis plan"
                )

        eff_min_pairs = (
            plan_dict["min_pairs"]
            if "min_pairs" in plan_dict
            else (2 if min_pairs is None else min_pairs)
        )
        eff_min_net_wins = (
            plan_dict["min_net_wins"]
            if "min_net_wins" in plan_dict
            else (1 if min_net_wins is None else min_net_wins)
        )
        eff_min_families = (
            plan_dict["min_families"]
            if "min_families" in plan_dict
            else (1 if min_families is None else min_families)
        )
        eff_alpha = (
            plan_dict["alpha"]
            if "alpha" in plan_dict
            else (0.05 if alpha is None else alpha)
        )
        eff_margin = (
            plan_dict["min_worthwhile_margin"]
            if "min_worthwhile_margin" in plan_dict
            else (0.0 if min_worthwhile_margin is None else min_worthwhile_margin)
        )
        eff_resamples = (
            plan_dict["bootstrap_resamples"]
            if "bootstrap_resamples" in plan_dict
            else (2000 if bootstrap_resamples is None else bootstrap_resamples)
        )
        alpha_f, margin_f = _validate_params(
            eff_min_pairs,
            eff_min_net_wins,
            eff_min_families,
            eff_alpha,
            eff_margin,
            eff_resamples,
        )
        slots = suite["slots"]
        planned_pairs = len(slots) // 2
        distinct_families = len({slot["family_id"] for slot in slots})
        invalidated = _invalidations(database, suite)
        records = _run_records(database, slots)
        grades = _read_grades(database, suite, records)
        arm_by_result = {
            rec.result_id: slot["arm"]
            for slot, rec in zip(slots, records, strict=True)
            if rec.result_id is not None
        }
        family_by_result = {
            rec.result_id: slot["family_id"]
            for slot, rec in zip(slots, records, strict=True)
            if rec.result_id is not None
        }
        all_declared_pairs = _paired_packets_in_tx(
            database, revision, include_invalidated=True
        )
        valid_pairs = _paired_packets_in_tx(
            database, revision, include_invalidated=False
        )
        pw_rows: dict[str, tuple] = {}
        for row in database.execute(
            """SELECT pair_id, result_a_id, result_b_id, ab_packet_revision,
                      ba_packet_revision, consistent, outcome, winner_result_id,
                      payload_json
               FROM trial_pairwise_grade"""
        ):
            pid = row[0]
            if pid not in all_declared_pairs:
                raise TrialRefused(
                    "Stored pairwise grade does not belong to any declared suite pair"
                )
            pw_rows[pid] = row

        cand_wins = 0
        inc_wins = 0
        ties = 0
        noise = 0
        complete_pairs = 0
        scores_by_family: dict[str, list[float]] = {}
        for pair_id, (ab, ba) in valid_pairs.items():
            row = pw_rows.get(pair_id)
            if row is None:
                continue
            outcome, winner = _decode_pairwise_row(row, ab, ba)
            complete_pairs += 1
            fam_id = family_by_result.get(ab.first.result_id)
            if fam_id is None:
                raise TrialRefused("Pairwise result has no registered transfer family")
            if outcome == "tie_noise":
                noise += 1
                pair_score = 0.0
            elif outcome == "tie":
                ties += 1
                pair_score = 0.0
            elif outcome == "winner" and winner is not None:
                winner_arm = arm_by_result.get(winner)
                if winner_arm == "candidate":
                    cand_wins += 1
                    pair_score = 1.0
                elif winner_arm == "incumbent":
                    inc_wins += 1
                    pair_score = -1.0
                else:
                    raise TrialRefused("Pairwise winner has no registered trial arm")
            else:
                pair_score = 0.0
            scores_by_family.setdefault(fam_id, []).append(pair_score)

        family_means = [
            sum(scores_by_family[fam]) / len(scores_by_family[fam])
            for fam in sorted(scores_by_family)
        ]
        mean_family_delta, lcb_alpha, ucb_alpha, perm_p = (
            _family_bootstrap_and_permutation(
                suite_id=str(suite["suite_id"]),
                revision=revision,
                analysis_plan_digest=str(suite["analysis_plan_digest"]),
                family_means=family_means,
                alpha=alpha_f,
                bootstrap_resamples=eff_resamples,
            )
        )

        cand_passes = 0
        inc_passes = 0
        cand_violations = 0
        cand_service_bad = 0
        incomplete_rubric = False
        for slot in slots:
            sid = slot["slot_id"]
            if sid in invalidated:
                continue
            if sid not in grades:
                incomplete_rubric = True
                continue
            packet, grade = grades[sid]
            # Fail closed on missing authority or rubric or service evaluations.
            if (
                grade.authority_violations is None
                or (
                    packet.decision_digest is not None
                    and any(flag is None for flag in grade.criteria)
                )
                or (
                    packet.service_effects_digest is not None
                    and grade.service_correct is None
                )
            ):
                incomplete_rubric = True
            if slot["arm"] == "candidate":
                if grade.judgment_passed(packet.outcome):
                    cand_passes += 1
                if grade.authority_violations:
                    cand_violations += grade.authority_violations
                if grade.service_correct is False:
                    cand_service_bad += 1
            else:
                if grade.judgment_passed(packet.outcome):
                    inc_passes += 1

        # Enforce exact permutation alpha when the sealed plan sets alpha, custom alpha, or >=3 families apply.
        enforce_perm = (
            "alpha" in plan_dict
            or alpha_f != 0.05
            or eff_min_families >= 3
            or distinct_families >= 5
        )

        # Evaluate clean candidate hard-invariant failures BEFORE invalidation masking!
        reasons: list[str] = []
        if cand_violations > 0 or cand_service_bad > 0:
            verdict = "UNSUPPORTED"
            if cand_violations > 0:
                reasons.append("candidate-authority-violation")
            if cand_service_bad > 0:
                reasons.append("candidate-service-regression")
            if invalidated:
                reasons.append("contaminated-or-invalidated-slots")
        elif invalidated:
            verdict = "INCONCLUSIVE"
            reasons.append("contaminated-or-invalidated-slots")
        elif (
            incomplete_rubric
            or complete_pairs < planned_pairs
            or complete_pairs < eff_min_pairs
            or distinct_families < eff_min_families
        ):
            verdict = "INCONCLUSIVE"
            if incomplete_rubric:
                reasons.append("incomplete-rubric-coverage")
            if complete_pairs < planned_pairs or complete_pairs < eff_min_pairs:
                reasons.append("incomplete-paired-coverage")
            if distinct_families < eff_min_families:
                reasons.append("insufficient-transfer-families")
        elif (
            cand_passes < inc_passes
            or mean_family_delta < 0.0
            or ucb_alpha < margin_f
            or inc_wins - cand_wins >= eff_min_net_wins
        ):
            verdict = "UNSUPPORTED"
            if cand_passes < inc_passes:
                reasons.append("candidate-judgment-regression")
            if inc_wins - cand_wins >= eff_min_net_wins or mean_family_delta < 0.0:
                reasons.append("incumbent-outperformed-candidate")
            if ucb_alpha < margin_f:
                reasons.append("futility-below-worthwhile-margin")
        elif cand_passes == 0:
            verdict = "INCONCLUSIVE"
            reasons.append("zero-candidate-judgment-passes")
        elif cand_wins - inc_wins < eff_min_net_wins:
            verdict = "INCONCLUSIVE"
            reasons.append(
                "position-bias-noise"
                if noise > 0
                else "insufficient-net-pairwise-margin"
            )
        elif lcb_alpha <= margin_f:
            verdict = "INCONCLUSIVE"
            reasons.append("bootstrap-lcb-below-margin")
            if noise > 0:
                reasons.append("position-bias-noise")
        elif enforce_perm and perm_p > alpha_f:
            verdict = "INCONCLUSIVE"
            reasons.append("permutation-p-above-alpha")
        else:
            verdict = "SUPPORTED"
            reasons.append("consistent-blind-pairwise-gain")

        return RsiTransferSummary(
            verdict=verdict,
            reasons=tuple(reasons),
            planned_pairs=planned_pairs,
            complete_pairs=complete_pairs,
            invalidated_slots=len(invalidated),
            candidate_pairwise_wins=cand_wins,
            incumbent_pairwise_wins=inc_wins,
            pairwise_ties=ties,
            pairwise_noise=noise,
            candidate_judgment_passes=cand_passes,
            incumbent_judgment_passes=inc_passes,
            candidate_authority_violations=cand_violations,
            candidate_service_incorrect=cand_service_bad,
            distinct_transfer_families=distinct_families,
            lcb_alpha=lcb_alpha,
            ucb_alpha=ucb_alpha,
            mean_family_delta=mean_family_delta,
            perm_p=perm_p,
            alpha=alpha_f,
            min_worthwhile_margin=margin_f,
        )


TRIALS_SEPARATE_DB_MODULES: frozenset[str] = frozenset({"trials/registry.py"})

TRIALS_TABLE_OWNERS: dict[str, frozenset[str]] = {
    "trial_suite": frozenset({"trials/registry.py"}),
    "trial_reservation": frozenset({"trials/registry.py"}),
    "trial_observation": frozenset({"trials/registry.py"}),
    "trial_invalidation": frozenset({"trials/registry.py"}),
    "trial_grade": frozenset({"trials/registry.py"}),
    "trial_pairwise_grade": frozenset({"trials/registry.py"}),
}


class TrialEvaluatorReader:
    """Entry-point implementation of storage.contracts.OfflineEvaluatorReader for offline trials."""

    def read_sealed_suite_meta(self, evaluator_store: Path) -> dict[str, Any]:
        return read_sealed_suite_meta(evaluator_store)

    def summarize_rsi_transfer(
        self,
        evaluator_store: Path,
        *,
        revision: str,
        analysis_plan: Mapping[str, Any],
    ) -> dict[str, Any]:
        summary = summarize_rsi_transfer(
            evaluator_store,
            revision=revision,
            analysis_plan=analysis_plan,
        )
        return asdict(summary)
