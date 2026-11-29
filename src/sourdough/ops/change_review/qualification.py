"""Record independent qualification of published company evidence review rules."""

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from hashlib import sha256
from sqlite3 import Connection
from time import time_ns

from ...storage.company_identity import read_company_identity as _identity
from .rules import (
    CheckOutcome,
    EvidenceClass,
    ReviewCase,
    ReviewQualification,
    ReviewRule,
    ReviewRuleRefused,
    TrialEvaluator,
    negative_criteria_digest,
    qualify_review_rule_gated,
)
from ...storage.db import write_uow
from ...storage.kernel import append_audit_event
from ...storage.lease import WriterLease


_RECEIPT_FORMAT = "evidence-qualification-receipt-v1"
CHANGE_QUALIFY_DUTY_KIND = "ops.change_qualify"


@dataclass(frozen=True)
class PublishedReviewRule:
    company_id: str
    asset_id: str
    rule: ReviewRule
    author_id: str | None = None


PublishedRuleResolver = Callable[[Connection, str, str], PublishedReviewRule | None]


@dataclass(frozen=True)
class ReviewQualificationReceipt:
    receipt_id: str
    candidate_asset_id: str
    baseline_asset_id: str | None
    qualification: ReviewQualification


@dataclass(frozen=True)
class ReviewQualificationRecord:
    receipt: ReviewQualificationReceipt
    passed: bool
    trial_count: int
    parent_asset_id: str | None
    evaluator_id: str


def is_valid_asset_id(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 128


_valid_asset_id = is_valid_asset_id


def resolve_shared_review_rule(
    database: Connection, company_id: str, asset_id: str
) -> PublishedReviewRule | None:
    """Resolve an immutable ReviewRule published in core shared_publication."""
    row = database.execute(
        """SELECT company_id, asset_id, content, author_id
           FROM shared_publication
           WHERE company_id = ? AND asset_id = ?""",
        (company_id, asset_id),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row[2])
    except (TypeError, json.JSONDecodeError) as error:
        raise ReviewRuleRefused(
            "Published review asset payload is not valid JSON"
        ) from error
    return PublishedReviewRule(
        str(row[0]), str(row[1]), ReviewRule.from_payload(payload), str(row[3])
    )


def resolve_published_asset(
    database: Connection, company_id: str, asset_id: str, resolve: PublishedRuleResolver
) -> PublishedReviewRule:
    if not is_valid_asset_id(asset_id):
        raise ReviewRuleRefused("Invalid published review asset identity")
    asset = resolve(database, company_id, asset_id)
    if (
        asset is None
        or not isinstance(asset, PublishedReviewRule)
        or (asset.company_id, asset.asset_id) != (company_id, asset_id)
        or not isinstance(asset.rule, ReviewRule)
        or (asset.author_id is not None and not is_valid_asset_id(asset.author_id))
    ):
        raise ReviewRuleRefused("Published review asset is unavailable in this company")
    return asset


_resolve_published_asset = resolve_published_asset


def reopen_published_review_rule(
    database: Connection, company_id: str, asset_id: str, resolve: PublishedRuleResolver
) -> ReviewRule:
    return resolve_published_asset(database, company_id, asset_id, resolve).rule


def candidate_authors(
    database: Connection,
    company_id: str,
    candidate_asset_id: str,
    asset: PublishedReviewRule,
) -> frozenset[str]:
    authors: set[str] = set()
    if asset.author_id is not None:
        authors.add(asset.author_id)
    pub_row = database.execute(
        """SELECT p.author_id, w.owner_agent_id
           FROM shared_publication p
           LEFT JOIN work_items w
             ON w.work_item_id = p.work_item_id AND w.company_id = p.company_id
           WHERE p.company_id = ? AND p.asset_id = ?""",
        (company_id, candidate_asset_id),
    ).fetchone()
    if pub_row is not None:
        if pub_row[0] is not None:
            authors.add(str(pub_row[0]))
        if pub_row[1] is not None:
            authors.add(str(pub_row[1]))
    return frozenset(authors)


_candidate_authors = candidate_authors


def _receipt_id(document: str) -> str:
    return sha256(document.encode()).hexdigest()


def record_review_qualification_in_tx(
    database: Connection,
    company_id: str,
    candidate_asset_id: str,
    baseline_asset_id: str | None,
    *,
    resolve: PublishedRuleResolver,
    cases: tuple[ReviewCase, ...],
    parent_asset_id: str | None = None,
    negative_cases: tuple[ReviewCase, ...] = (),
    trials: int = 1,
    trial_evaluator: TrialEvaluator | None = None,
    actor_id: str = "evaluator",
    run_id: str | None = None,
    recorded_at_ns: int | None = None,
) -> ReviewQualificationRecord:
    if not _valid_asset_id(actor_id):
        raise ReviewRuleRefused("Invalid evaluator identity")
    if parent_asset_id is not None and not _valid_asset_id(parent_asset_id):
        raise ReviewRuleRefused("Invalid parent review asset identity")
    if parent_asset_id is not None and parent_asset_id == candidate_asset_id:
        raise ReviewRuleRefused("Review asset cannot be its own lineage parent")
    candidate_asset = _resolve_published_asset(
        database, company_id, candidate_asset_id, resolve
    )
    authors = _candidate_authors(
        database, company_id, candidate_asset_id, candidate_asset
    )
    if actor_id in authors:
        raise ReviewRuleRefused("Candidate author cannot self-evaluate")
    candidate = candidate_asset.rule
    baseline = (
        reopen_published_review_rule(database, company_id, baseline_asset_id, resolve)
        if baseline_asset_id is not None
        else None
    )
    neg_digest = negative_criteria_digest(negative_cases)
    verdict = qualify_review_rule_gated(
        candidate,
        baseline,
        cases,
        negative_cases=negative_cases,
        trials=trials,
        trial_evaluator=trial_evaluator,
    )
    qualified = verdict.qualification
    body: dict[str, object] = {
        "format": _RECEIPT_FORMAT,
        "company_id": company_id,
        "candidate_asset_id": candidate_asset_id,
        "baseline_asset_id": baseline_asset_id,
        "parent_asset_id": parent_asset_id,
        "evaluator_id": actor_id,
        "passed": verdict.passed,
        "trial_count": verdict.trial_count,
        "negative_criteria_digest": neg_digest,
        "qualification": asdict(qualified),
    }
    if verdict.failure_stage is not None:
        body["gate_failure"] = {
            "stage": verdict.failure_stage,
            "trial_count": verdict.trial_count,
        }
    document = json.dumps(body, separators=(",", ":"), sort_keys=True)
    receipt_id = _receipt_id(document)
    now_ns = time_ns() if recorded_at_ns is None else recorded_at_ns
    cursor = database.execute(
        """INSERT INTO review_qualification (
               company_id, receipt_id, candidate_asset_id, baseline_asset_id,
               parent_asset_id, passed, trial_count, evidence, recorded_at_ns
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (company_id, receipt_id) DO NOTHING""",
        (
            company_id,
            receipt_id,
            candidate_asset_id,
            baseline_asset_id,
            parent_asset_id,
            int(verdict.passed),
            verdict.trial_count,
            document,
            now_ns,
        ),
    )
    stored = read_review_qualification_record(
        database, receipt_id, company_id=company_id
    )
    expected = ReviewQualificationRecord(
        receipt=ReviewQualificationReceipt(
            receipt_id, candidate_asset_id, baseline_asset_id, qualified
        ),
        passed=verdict.passed,
        trial_count=verdict.trial_count,
        parent_asset_id=parent_asset_id,
        evaluator_id=actor_id,
    )
    if stored is None or stored != expected:
        raise ReviewRuleRefused("Recorded review qualification does not match")
    if cursor.rowcount == 1:
        append_audit_event(
            database,
            company_id=company_id,
            domain="ops",
            entity_type="review_qualification",
            entity_id=receipt_id,
            event_type="ops.review_qualified",
            actor_id=actor_id,
            run_id=run_id,
            payload={
                "candidate_asset_id": candidate_asset_id,
                "baseline_asset_id": baseline_asset_id,
                "parent_asset_id": parent_asset_id,
                "passed": verdict.passed,
                "trial_count": verdict.trial_count,
                "failure_stage": verdict.failure_stage,
            },
            recorded_at_ns=now_ns,
        )
    return stored


def record_review_qualification(
    writer: WriterLease,
    candidate_asset_id: str,
    baseline_asset_id: str | None,
    *,
    resolve: PublishedRuleResolver,
    cases: tuple[ReviewCase, ...],
    parent_asset_id: str | None = None,
    negative_cases: tuple[ReviewCase, ...] = (),
    trials: int = 1,
    trial_evaluator: TrialEvaluator | None = None,
    actor_id: str = "evaluator",
) -> ReviewQualificationReceipt:
    """Resolve published assets and sealed cases through trusted company services."""
    with write_uow(writer) as database:
        company_id = _identity(database)
        if company_id != writer.company_id:
            raise ReviewRuleRefused("Company identity mismatch")
        record = _record_review_qualification_in_tx(
            database,
            company_id,
            candidate_asset_id,
            baseline_asset_id,
            resolve=resolve,
            cases=cases,
            parent_asset_id=parent_asset_id,
            negative_cases=negative_cases,
            trials=trials,
            trial_evaluator=trial_evaluator,
            actor_id=actor_id,
        )
        return record.receipt


def _classes(raw: list[str]) -> tuple[EvidenceClass, ...]:
    if not isinstance(raw, list):
        raise ReviewRuleRefused("Review qualification evidence classes are malformed")
    try:
        return tuple(EvidenceClass(value) for value in raw)
    except ValueError as error:
        raise ReviewRuleRefused(
            "Review qualification evidence classes are unsupported"
        ) from error


def _outcome(raw: object) -> CheckOutcome:
    if not isinstance(raw, dict):
        raise ReviewRuleRefused("Review qualification outcome is malformed")
    try:
        previous = raw["baseline_missing"]
        return CheckOutcome(
            _classes(raw["present"]),
            _classes(raw["expected_missing"]),
            _classes(raw["candidate_missing"]),
            _classes(previous) if previous is not None else None,
        )
    except (KeyError, TypeError) as error:
        raise ReviewRuleRefused("Review qualification outcome is malformed") from error


def read_review_qualification_record(
    database: Connection,
    receipt_id: str,
    *,
    company_id: str | None = None,
) -> ReviewQualificationRecord | None:
    expected_company_id = _identity(database) if company_id is None else company_id
    row = database.execute(
        """SELECT candidate_asset_id, baseline_asset_id, parent_asset_id,
                  passed, trial_count, evidence
           FROM review_qualification
           WHERE company_id = ? AND receipt_id = ?""",
        (expected_company_id, receipt_id),
    ).fetchone()
    if row is None:
        return None
    (
        db_candidate_id,
        db_baseline_id,
        db_parent_id,
        db_passed,
        db_trial_count,
        document,
    ) = row
    if not isinstance(document, str) or _receipt_id(document) != receipt_id:
        raise ReviewRuleRefused("Review qualification receipt integrity mismatch")
    try:
        stored = json.loads(document)
        if not isinstance(stored, dict):
            raise ReviewRuleRefused("Review qualification receipt integrity mismatch")
        if (
            stored["format"] != _RECEIPT_FORMAT
            or stored["company_id"] != expected_company_id
        ):
            raise ReviewRuleRefused("Review qualification is not for this company")
        candidate_asset_id = stored["candidate_asset_id"]
        baseline_asset_id = stored["baseline_asset_id"]
        parent_asset_id = stored["parent_asset_id"]
        evaluator_id = stored["evaluator_id"]
        stored_passed = stored["passed"]
        stored_trial_count = stored["trial_count"]
        qualified = stored["qualification"]
        if (
            not isinstance(qualified, dict)
            or not isinstance(stored_passed, bool)
            or type(stored_trial_count) is not int
            or not _valid_asset_id(evaluator_id)
        ):
            raise ReviewRuleRefused("Review qualification receipt integrity mismatch")
        qualification = ReviewQualification(
            qualified["candidate_digest"],
            qualified["baseline_digest"],
            qualified["criteria_digest"],
            tuple(_outcome(outcome) for outcome in qualified["outcomes"]),
            qualified["evaluator_revision"],
            bool(qualified.get("gate_passed", True)),
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        if isinstance(error, ReviewRuleRefused):
            raise
        raise ReviewRuleRefused(
            "Review qualification receipt integrity mismatch"
        ) from error

    gate_failed = "gate_failure" in stored
    effective_passed = stored_passed and qualification.passed and not gate_failed
    if (
        db_candidate_id != candidate_asset_id
        or db_baseline_id != baseline_asset_id
        or db_parent_id != parent_asset_id
        or bool(db_passed) != effective_passed
        or int(db_trial_count) != stored_trial_count
    ):
        raise ReviewRuleRefused("Review qualification receipt integrity mismatch")
    return ReviewQualificationRecord(
        receipt=ReviewQualificationReceipt(
            receipt_id,
            candidate_asset_id,
            baseline_asset_id,
            qualification,
        ),
        passed=effective_passed,
        trial_count=stored_trial_count,
        parent_asset_id=None if parent_asset_id is None else str(parent_asset_id),
        evaluator_id=str(evaluator_id),
    )


def read_review_qualification(
    database: Connection,
    receipt_id: str,
    *,
    company_id: str | None = None,
) -> ReviewQualificationReceipt | None:
    record = read_review_qualification_record(
        database, receipt_id, company_id=company_id
    )
    return None if record is None else record.receipt


def parse_cases(raw: object) -> tuple[ReviewCase, ...]:
    if not isinstance(raw, list):
        raise ReviewRuleRefused("Expected a list of review cases in duty payload")
    parsed: list[ReviewCase] = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or set(item.keys()) != {"present", "expected_missing"}
            or not isinstance(item["present"], list)
            or not isinstance(item["expected_missing"], list)
        ):
            raise ReviewRuleRefused("Invalid review case entry in duty payload")
        try:
            parsed.append(
                ReviewCase(
                    tuple(EvidenceClass(value) for value in item["present"]),
                    tuple(EvidenceClass(value) for value in item["expected_missing"]),
                )
            )
        except ValueError as error:
            raise ReviewRuleRefused(
                "Unsupported evidence class in duty payload"
            ) from error
    return tuple(parsed)


_parse_cases = parse_cases
_record_review_qualification_in_tx = record_review_qualification_in_tx
