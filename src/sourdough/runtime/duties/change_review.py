"""Core DutyRegistry handler for Flow 12 change-qualification (ops.change_qualify)."""

from __future__ import annotations

import json
from contextlib import closing

from ...evidence_review import PASS_K_TRIALS, ReviewRuleRefused, TrialEvaluator
from ...review_qualification_store import (
    CHANGE_QUALIFY_DUTY_KIND,
    PublishedRuleResolver,
    _candidate_authors,
    _parse_cases,
    _record_review_qualification_in_tx,
    _resolve_published_asset,
    _valid_asset_id,
    resolve_shared_review_rule,
)
from ...storage.company_identity import read_company_identity
from ...storage.db import open_writer, write_tx
from ...storage.kernel import append_audit_event
from ..registry import DutyContext, DutyDescriptor, DutyOutcome, DutyRegistry


def register_change_qualification_duty(
    registry: DutyRegistry,
    *,
    resolve: PublishedRuleResolver = resolve_shared_review_rule,
    trial_evaluator: TrialEvaluator | None = None,
    required_scope: str | None = None,
) -> None:
    """Register the ops.change_qualify DutyRegistry handler enforcing 3-stage pass^3 gating."""

    def _execute(context: DutyContext) -> DutyOutcome:
        payload = json.loads(context.work_item.payload_json)
        if not isinstance(payload, dict):
            raise ReviewRuleRefused("Invalid ops.change_qualify payload")
        candidate_asset_id = payload.get("candidate_asset_id")
        baseline_asset_id = payload.get("baseline_asset_id")
        parent_asset_id = payload.get("parent_asset_id")
        if not isinstance(candidate_asset_id, str) or not _valid_asset_id(
            candidate_asset_id
        ):
            raise ReviewRuleRefused("Missing valid candidate_asset_id")
        if baseline_asset_id is not None and (
            not isinstance(baseline_asset_id, str)
            or not _valid_asset_id(baseline_asset_id)
        ):
            raise ReviewRuleRefused("Invalid baseline_asset_id")
        if parent_asset_id is not None and (
            not isinstance(parent_asset_id, str) or not _valid_asset_id(parent_asset_id)
        ):
            raise ReviewRuleRefused("Invalid parent_asset_id")
        cases = _parse_cases(payload.get("cases"))
        if "negative_cases" in payload:
            raw_negative = payload["negative_cases"]
            if not isinstance(raw_negative, list):
                raise ReviewRuleRefused(
                    "Expected a list for negative_cases in duty payload"
                )
            negative_cases = _parse_cases(raw_negative) if raw_negative else ()
        else:
            negative_cases = ()
        trials = payload.get("trials", PASS_K_TRIALS)
        if type(trials) is not int or trials < PASS_K_TRIALS:
            raise ReviewRuleRefused(
                f"ops.change_qualify requires at least {PASS_K_TRIALS} trials (pass^3)"
            )

        now_ns = context.now_ns
        actors = {context.work_item.owner_agent_id, context.run.agent_id}
        with (
            closing(
                open_writer(context.writer.store, lease=context.writer)
            ) as database,
            write_tx(database),
        ):
            context.writer.verify()
            if read_company_identity(database) != context.company_id:
                raise ReviewRuleRefused("Company identity mismatch")
            candidate_asset = _resolve_published_asset(
                database, context.company_id, candidate_asset_id, resolve
            )
            authors = _candidate_authors(
                database, context.company_id, candidate_asset_id, candidate_asset
            )
            if not authors:
                raise ReviewRuleRefused(
                    "Candidate author provenance is required for independent qualification"
                )
            if not authors.isdisjoint(actors):
                append_audit_event(
                    database,
                    company_id=context.company_id,
                    domain="ops",
                    entity_type="review_qualification",
                    entity_id=candidate_asset_id,
                    event_type="ops.review_self_evaluation_blocked",
                    actor_id=context.run.agent_id,
                    run_id=context.run.run_id,
                    payload={
                        "candidate_asset_id": candidate_asset_id,
                        "authors": sorted(authors),
                    },
                    recorded_at_ns=now_ns,
                )
                return DutyOutcome(
                    disposition="blocked",
                    result={
                        "reason": "self_evaluation_refused",
                        "candidate_asset_id": candidate_asset_id,
                        "authors": sorted(authors),
                    },
                )
            record = _record_review_qualification_in_tx(
                database,
                context.company_id,
                candidate_asset_id,
                baseline_asset_id,
                resolve=resolve,
                cases=cases,
                parent_asset_id=parent_asset_id,
                negative_cases=negative_cases,
                trials=trials,
                trial_evaluator=trial_evaluator,
                actor_id=context.run.agent_id,
                run_id=context.run.run_id,
                recorded_at_ns=now_ns,
            )
        return DutyOutcome(
            disposition="completed",
            result={
                "receipt_id": record.receipt.receipt_id,
                "candidate_asset_id": record.receipt.candidate_asset_id,
                "baseline_asset_id": record.receipt.baseline_asset_id,
                "parent_asset_id": record.parent_asset_id,
                "passed": record.passed,
                "trial_count": record.trial_count,
            },
        )

    registry.register(
        DutyDescriptor(
            duty_kind=CHANGE_QUALIFY_DUTY_KIND,
            execute=_execute,
            required_scope=required_scope,
        )
    )


__all__ = [
    "CHANGE_QUALIFY_DUTY_KIND",
    "register_change_qualification_duty",
]
