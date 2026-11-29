"""Prepare the hired Agent's desk and bind acceptance to its first duty."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from sqlite3 import Connection
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..desk.workspace import ensure_private_desk
from ..storage.db import scoped_reader, write_uow
from ..collaboration.assets import enroll_project_participant
from ..work.claims import (
    STAFFING_REVIEW,
    DutyRefused,
    ExecutionClaim,
    WorkRunClaim,
    has_turn_capacity,
    resolve_run,
)
from ..work import (
    WorkKernelRefused,
    claim_work_run,
    create_work_item,
    sync_duty_terminal,
)
from ..storage.lease import WriterLease


MAX_PROVISIONING_ATTEMPTS = 3
PROVISIONING_RETRY_SECONDS = 60
_ONBOARDING_LEASE_TTL_NS = 3_600 * 10**9
_CORE_SCOPE: dict[str, str] = {"assessment": "assessment"}
ResumeWork = Callable[[Connection, str], bool]


def _resolve_scopes(purpose_scopes: Mapping[str, str] | None) -> dict[str, str]:
    if not purpose_scopes:
        return dict(_CORE_SCOPE)
    merged = dict(_CORE_SCOPE)
    for purpose, scope in purpose_scopes.items():
        if purpose in merged and merged[purpose] != scope:
            raise DutyRefused(f"Conflicting scope mapping for purpose '{purpose}'")
        merged[purpose] = scope
    return merged


@dataclass(frozen=True)
class OnboardingStatus:
    state: str
    first_duty_id: str | None
    retry_at: int | None
    reason: str | None


def _active_hire(
    connection: Connection, company_id: str, agent_id: str
) -> tuple[str, str, str]:
    row = connection.execute(
        """SELECT a.execution_profile, g.id, g.scope FROM hire_receipt h
           JOIN agent a ON a.id = h.agent_id AND a.company_id = ?
           JOIN standing_grant g ON g.id = h.grant_id AND g.agent_id = a.id
           WHERE a.id = ? AND g.scope = json_extract(h.terms, '$.scope')
             AND a.execution_profile = json_extract(h.terms, '$.execution_profile')""",
        (company_id, agent_id),
    ).fetchone()
    if row is None:
        raise DutyRefused("No current hire matches the committed authority")
    return row


def pending_onboarding(
    writer: WriterLease,
    execution_profile: str,
    purpose: str,
    *,
    resume_work: ResumeWork | None = None,
    purpose_scopes: Mapping[str, str] | None = None,
) -> WorkRunClaim | None:
    scopes = _resolve_scopes(purpose_scopes)
    if purpose not in scopes:
        raise DutyRefused("Unsupported first duty purpose")
    writer.verify()
    with scoped_reader(writer.store) as connection:
        tables = {
            name
            for (name,) in connection.execute(
                """SELECT name FROM sqlite_schema
                   WHERE name IN ('hire_receipt','hire_onboarding','hire_admission_run')"""
            )
        }
        if "hire_receipt" not in tables:
            return None
        join = ""
        active = ""
        admission_join = ""
        manager_run = "choice.run_id"
        if "hire_admission_run" in tables:
            admission_join = "LEFT JOIN hire_admission_run admitted ON admitted.request_id=h.request_id"
            manager_run = "coalesce(admitted.run_id,choice.run_id)"
        first_duty_fields = "NULL, NULL"
        arguments = [writer.company_id, execution_profile, scopes[purpose]]
        if "hire_onboarding" in tables:
            join = "LEFT JOIN hire_onboarding o ON o.agent_id=h.agent_id"
            first_duty_fields = "o.state, o.first_duty_id"
            active = """AND (o.agent_id IS NULL OR (
                o.purpose=? AND (o.state != 'accepted' OR ?)
                AND (o.state != 'blocked' OR o.retry_at IS NOT NULL)
            ))"""
            arguments.extend((purpose, resume_work is not None))
        candidates = connection.execute(
            f"""SELECT a.id, {first_duty_fields}, manager.id, sa.manager_grant_id,
                       r.work_item_id, r.run_id, r.fencing_token,
                       delegation.manager_scope, manager.execution_profile
                FROM hire_receipt h
                JOIN agent a ON a.id=h.agent_id
                JOIN standing_grant g ON g.id=h.grant_id AND g.agent_id=a.id
                JOIN staffing_choice choice ON choice.choice_id=h.choice_id
                JOIN staffing_assignment sa ON sa.duty_id=choice.duty_id
                JOIN staffing_authority delegation ON delegation.grant_id=sa.manager_grant_id
                {admission_join}
                JOIN work_runs r ON r.run_id={manager_run}
                JOIN work_items wi ON wi.work_item_id=r.work_item_id
                JOIN agent manager ON manager.id=wi.owner_agent_id AND manager.company_id=a.company_id
                {join}
                WHERE a.company_id=? AND a.execution_profile=? AND g.scope=?
                  AND a.execution_profile=json_extract(h.terms,'$.execution_profile')
                  AND g.scope=json_extract(h.terms,'$.scope')
                  {active}
                ORDER BY h.hired_at,h.request_id""",
            arguments,
        )
        return next(
            (
                WorkRunClaim(
                    company_id=writer.company_id,
                    founder_id=manager_id,
                    duty_id=work_item_id,
                    run_id=run_id,
                    fencing_token=int(fencing_token),
                    grant_id=manager_grant_id,
                    grant_scope=manager_scope,
                    purpose=STAFFING_REVIEW,
                    execution_profile=manager_profile,
                )
                for (
                    agent_id,
                    state,
                    first_duty_id,
                    manager_id,
                    manager_grant_id,
                    work_item_id,
                    run_id,
                    fencing_token,
                    manager_scope,
                    manager_profile,
                ) in candidates
                if has_turn_capacity(connection, agent_id)
                and (
                    state != "accepted"
                    or (
                        resume_work is not None
                        and resume_work(connection, first_duty_id)
                    )
                )
            ),
            None,
        )


def _status(connection: Connection, agent_id: str) -> OnboardingStatus:
    return OnboardingStatus(
        *connection.execute(
            """SELECT state, first_duty_id, retry_at, reason
               FROM hire_onboarding WHERE agent_id = ?""",
            (agent_id,),
        ).fetchone()
    )


def probe_desk_scratch() -> bool:
    try:
        with TemporaryDirectory(prefix="sd-desk-"):
            return True
    except OSError:
        return False


def _join_designated_project(
    connection: Connection, company_id: str, agent_id: str
) -> None:
    designation = connection.execute(
        """SELECT h.manager_grant_id, json_extract(a.evidence, '$.project_id')
           FROM hire_receipt h JOIN staffing_choice c ON c.choice_id=h.choice_id
           JOIN staffing_assignment a ON a.duty_id=c.duty_id
           WHERE h.agent_id=? AND json_extract(a.evidence, '$.project_id') IS NOT NULL""",
        (agent_id,),
    ).fetchone()
    if designation is not None:
        manager_grant, project_id = designation
        enroll_project_participant(
            connection, company_id, manager_grant, project_id, agent_id
        )


def provision_hire(
    writer: WriterLease,
    agent_id: str,
    purpose: str,
    ready: Callable[[str], bool],
    *,
    now: int,
    purpose_scopes: Mapping[str, str] | None = None,
) -> OnboardingStatus:
    scopes = _resolve_scopes(purpose_scopes)
    with write_uow(writer) as connection:
        profile, _, scope = _active_hire(connection, writer.company_id, agent_id)
        if scopes.get(purpose) != scope:
            raise DutyRefused("First duty purpose does not match the hire scope")
        connection.execute(
            """INSERT OR IGNORE INTO hire_onboarding (agent_id, purpose, state, attempts)
               VALUES (?, ?, 'provisioning', 0)""",
            (agent_id, purpose),
        )
        current = _status(connection, agent_id)
        (original_purpose, attempts) = connection.execute(
            "SELECT purpose, attempts FROM hire_onboarding WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        if purpose != original_purpose:
            raise DutyRefused(
                "First duty purpose conflicts with the admitted provision"
            )
        if current.first_duty_id or attempts >= MAX_PROVISIONING_ATTEMPTS:
            return current
        if current.retry_at is not None and current.retry_at > now:
            return current
    unavailable = None
    if not ready(profile):
        unavailable = "runtime_unavailable"
    elif not probe_desk_scratch():
        unavailable = "workspace_unavailable"
    with write_uow(writer) as connection:
        if _active_hire(connection, writer.company_id, agent_id)[0] != profile:
            raise DutyRefused("Hire lost its configured profile during provisioning")
        current = _status(connection, agent_id)
        if (
            current.first_duty_id is not None
            or current.retry_at is not None
            and current.retry_at > now
        ):
            return current
        (attempts,) = connection.execute(
            "SELECT attempts FROM hire_onboarding WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        if attempts >= MAX_PROVISIONING_ATTEMPTS:
            return current
        if unavailable is None:
            try:
                _join_designated_project(connection, writer.company_id, agent_id)
            except DutyRefused:
                unavailable = "project_access_unavailable"
        if unavailable is not None:
            connection.execute(
                """UPDATE hire_onboarding SET state = 'blocked', attempts = ?,
                       retry_at = ?, reason = ? WHERE agent_id = ?""",
                (
                    attempts + 1,
                    now + PROVISIONING_RETRY_SECONDS
                    if attempts + 1 < MAX_PROVISIONING_ATTEMPTS
                    else None,
                    unavailable,
                    agent_id,
                ),
            )
        else:
            ensure_private_desk(connection, writer.company_id, agent_id, profile)
            duty_id = uuid4().hex
            create_work_item(
                connection,
                company_id=writer.company_id,
                owner_agent_id=agent_id,
                duty_kind=f"work.{purpose}",
                source_kind="onboarding",
                source_id=agent_id,
                work_item_id=duty_id,
                payload={"purpose": purpose},
                state="due",
                actor_id=agent_id,
            )
            connection.execute(
                """UPDATE hire_onboarding
                   SET state = 'ready', retry_at = NULL, reason = NULL, first_duty_id = ?
                   WHERE agent_id = ?""",
                (duty_id, agent_id),
            )
        return _status(connection, agent_id)


def claim_hired_first(
    writer: WriterLease,
    agent_id: str,
    execution_profile: str,
    *,
    resume: bool = False,
    resume_work: ResumeWork | None = None,
    purpose_scopes: Mapping[str, str] | None = None,
) -> WorkRunClaim | None:
    scopes = _resolve_scopes(purpose_scopes)
    writer.verify()
    with write_uow(writer) as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'hire_onboarding' AND type = 'table'"
        ).fetchone():
            return None
        profile, grant_id, scope = _active_hire(connection, writer.company_id, agent_id)
        row = connection.execute(
            """SELECT wi.work_item_id, o.purpose, wi.state, o.state
               FROM hire_onboarding o
               JOIN work_items wi ON wi.work_item_id = o.first_duty_id AND wi.owner_agent_id = o.agent_id
               JOIN private_desk desk ON desk.agent_id = o.agent_id
               WHERE o.agent_id = ? AND (o.state = 'ready' OR (? AND o.state = 'accepted'))""",
            (agent_id, resume and resume_work is not None),
        ).fetchone()
        if (
            row is None
            or execution_profile != profile
            or not has_turn_capacity(connection, agent_id)
        ):
            return None
        duty_id, purpose, state, onboarding_state = row
        if scopes.get(purpose) != scope:
            raise DutyRefused("First duty purpose does not match the hire scope")
        if onboarding_state == "accepted" and (
            resume_work is None or not resume_work(connection, duty_id)
        ):
            return None
        if state == "running" and resume:
            sync_duty_terminal(
                connection, duty_id, item_state="due", run_status="fenced"
            )
        elif state != "due":
            return None
        try:
            run = claim_work_run(
                connection,
                company_id=writer.company_id,
                work_item_id=duty_id,
                lease_owner=f"onboarding:{agent_id}",
                lease_ttl_ns=_ONBOARDING_LEASE_TTL_NS,
                required_scope=scope,
            )
        except WorkKernelRefused as error:
            raise DutyRefused(str(error)) from error
        return WorkRunClaim(
            company_id=writer.company_id,
            founder_id=agent_id,
            duty_id=duty_id,
            run_id=run.run_id,
            fencing_token=run.fencing_token,
            grant_id=grant_id,
            grant_scope=scope,
            purpose=purpose,
            execution_profile=profile,
        )


def _desk(connection: Connection, claim: ExecutionClaim) -> dict:
    authority = resolve_run(connection, claim, allow_inactive=True)
    row = connection.execute(
        """SELECT o.purpose, desk.manifest_revision, c.charter_revision,
                  json_extract(assignment.evidence, '$.summary')
           FROM hire_onboarding o JOIN private_desk desk ON desk.agent_id = o.agent_id
           JOIN agent a ON a.id = o.agent_id JOIN company c ON c.id = a.company_id
           JOIN hire_receipt hire ON hire.agent_id = o.agent_id
           JOIN staffing_choice choice ON choice.choice_id = hire.choice_id
           JOIN staffing_assignment assignment ON assignment.duty_id = choice.duty_id
           WHERE o.first_duty_id = ? AND o.agent_id = ? AND o.state IN ('ready', 'accepted')""",
        (claim.duty_id, claim.founder_id),
    ).fetchone()
    if row is None or authority.duty_state != "running":
        raise DutyRefused("This claim has no active first-duty desk")
    purpose, manifest, charter, assignment = row
    authority.require_current(purpose)
    snapshot = {
        "duty_id": claim.duty_id,
        "agent_id": claim.founder_id,
        "purpose": purpose,
        "private_desk_revision": manifest,
        "charter_revision": charter,
        "assignment_summary": assignment,
        "granted_scope": authority.current_scope,
    }
    revision = sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return snapshot | {"revision": revision}


def read_first_duty(writer: WriterLease, claim: ExecutionClaim) -> dict:
    writer.verify_for(writer.store, claim.company_id)
    with write_uow(writer) as connection:
        snapshot = _desk(connection, claim)
        connection.execute(
            "INSERT OR IGNORE INTO onboarding_read VALUES (?, ?)",
            (claim.run_id, snapshot["revision"]),
        )
    return snapshot


def accept_first_duty(
    writer: WriterLease, claim: ExecutionClaim, revision: str, rationale: str
) -> str:
    if not isinstance(rationale, str) or not 0 < len(rationale.strip()) <= 2000:
        raise DutyRefused("First duty acceptance requires a reason")
    writer.verify_for(writer.store, claim.company_id)
    with write_uow(writer) as connection:
        snapshot = _desk(connection, claim)
        read = connection.execute(
            "SELECT revision FROM onboarding_read WHERE run_id = ?", (claim.run_id,)
        ).fetchone()
        if read != (revision,) or snapshot["revision"] != revision:
            raise DutyRefused(
                "Acceptance requires the Agent's own current desk and duty read"
            )
        acceptance = (claim.run_id, revision, rationale)
        prior = connection.execute(
            """SELECT run_id, revision, rationale FROM onboarding_acceptance WHERE duty_id = ?""",
            (claim.duty_id,),
        ).fetchone()
        if prior is not None and (
            not has_hired_acceptance(connection, claim)
            or prior[1] != revision
            or (prior[0] == claim.run_id and prior != acceptance)
        ):
            raise DutyRefused("Acceptance conflicts with its original record")
        if prior is None:
            connection.execute(
                "INSERT INTO onboarding_acceptance VALUES (?, ?, ?, ?)",
                (claim.duty_id, *acceptance),
            )
            connection.execute(
                "UPDATE hire_onboarding SET state = 'accepted' WHERE first_duty_id = ?",
                (claim.duty_id,),
            )
    return claim.duty_id


def first_duty_accepted(writer: WriterLease, claim: ExecutionClaim) -> bool:
    writer.verify_for(writer.store, claim.company_id)
    with scoped_reader(writer.store) as connection:
        _desk(connection, claim)
        return has_hired_acceptance(connection, claim)


def is_hired_first_duty(connection: Connection, claim: ExecutionClaim) -> bool:
    if not connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE name = 'hire_onboarding' AND type = 'table'"
    ).fetchone():
        return False
    return (
        connection.execute(
            "SELECT 1 FROM hire_onboarding WHERE agent_id = ? AND first_duty_id = ?",
            (claim.founder_id, claim.duty_id),
        ).fetchone()
        is not None
    )


def has_hired_acceptance(connection: Connection, claim: ExecutionClaim) -> bool:
    return is_hired_first_duty(connection, claim) and (
        connection.execute(
            """SELECT 1 FROM onboarding_acceptance accepted
               JOIN work_runs original ON original.run_id = accepted.run_id
               JOIN work_runs claimed ON claimed.work_item_id = accepted.duty_id
                 AND claimed.agent_id = original.agent_id
                 AND claimed.duty_kind = original.duty_kind
               JOIN hire_receipt h ON h.agent_id = claimed.agent_id AND h.grant_id = ?
               JOIN standing_grant g ON g.id = h.grant_id AND g.agent_id = claimed.agent_id
                 AND g.scope = json_extract(h.terms, '$.scope')
               WHERE accepted.duty_id = ? AND claimed.run_id = ?""",
            (claim.grant_id, claim.duty_id, claim.run_id),
        ).fetchone()
        is not None
    )


def invoke_onboarding(
    writer: WriterLease, claim: ExecutionClaim, name: str, arguments: dict
) -> dict:
    if name == "read_first_duty" and arguments == {}:
        return read_first_duty(writer, claim)
    if (
        name == "accept_first_duty"
        and isinstance(arguments, dict)
        and set(arguments) == {"revision", "rationale"}
    ):
        return {"duty_id": accept_first_duty(writer, claim, **arguments)}
    raise DutyRefused("Tool is unavailable for this onboarding duty")
