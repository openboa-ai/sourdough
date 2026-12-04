"""Idempotent Day-0 Bootstrap service (POST /v1/admin/bootstrap, REQ-API-09, ADR-21/25)."""

from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sourdough.company.access import PolicyService
from sourdough.company.agents import AgentService, HireAgentInput
from sourdough.company.audit import AuditEventInput, AuditService
from sourdough.company.collab import MessengerService, PostMessageInput
from sourdough.company.scheduler import ScheduleTimerInput, TimerScheduler
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    AccountType,
    ChannelKind,
    EventSubscriptionRecord,
    LedgerAccountRecord,
    PolicyStatementRecord,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError


@dataclass(frozen=True, slots=True)
class BootstrapRequest:
    """Inputs for idempotent Day-0 company initialization."""

    template_spec: Mapping[str, Any]
    repo_files: Mapping[str, bytes]
    actor_id: str = "board:owner"
    start: bool = False
    kickoff_message: str = "Company initialized. Review /repo/CHARTER.md and coordinate kickoff."


@dataclass(frozen=True, slots=True)
class BootstrapDeps:
    """Services orchestrated by run_bootstrap()."""

    state: StateStore
    repo: RepoStore
    policies: PolicyService
    agents: AgentService
    messenger: MessengerService
    timers: TimerScheduler
    audit: AuditService
    clock: Clock | None = None
    ids: IdGenerator | None = None


def load_template_bundle(
    template_dir: pathlib.Path, *, charter_path: pathlib.Path | None = None
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Read team.yaml + starter repo files from an external bundle (never copying team.yaml!)."""
    team_file = template_dir / "team.yaml"
    if not team_file.exists():
        raise ValidationFailedError(f"Template directory '{template_dir}' missing 'team.yaml'.")
    try:
        spec = json.loads(team_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationFailedError(f"Invalid YAML/JSON in '{team_file}': {exc}") from exc
    if not isinstance(spec, dict):
        raise ValidationFailedError("team.yaml root must be an object.")

    repo_files: dict[str, bytes] = {}
    for path in sorted(template_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(template_dir).as_posix()
        if rel == "team.yaml":
            continue  # NEVER duplicate live DB team.yaml inside /repo (ADR-22)!
        repo_files[rel] = path.read_bytes()

    if charter_path is not None:
        if not charter_path.exists():
            raise ValidationFailedError(f"Charter file '{charter_path}' does not exist.")
        repo_files["CHARTER.md"] = charter_path.read_bytes()
    return spec, repo_files


def _seed_accounts(
    deps: BootstrapDeps, spec: Mapping[str, Any], now_ns: int, idg: IdGenerator
) -> int:
    created = 0
    with deps.state.begin_write() as uow:
        for raw in spec.get("ledger_accounts", ()):
            code = str(raw["code"])
            if uow.ledger.get_account_by_code(code) is not None:
                continue
            raw_t = str(raw["account_type"])
            if raw_t not in {"asset", "liability", "equity", "revenue", "expense"}:
                raise ValidationFailedError(f"Invalid account_type '{raw_t}'.")
            atype: AccountType = raw_t  # type: ignore[assignment]
            uow.ledger.create_account(
                LedgerAccountRecord(
                    account_id=idg.new_id("acct"),
                    code=code,
                    name=str(raw["name"]),
                    account_type=atype,
                    currency=str(raw.get("currency", "USD")),
                    minor_exponent=int(raw.get("minor_exponent", 6)),
                    status="active",
                    created_at_ns=now_ns,
                )
            )
            created += 1
        uow.commit()
    return created


def _seed_policies(deps: BootstrapDeps, spec: Mapping[str, Any], actor_id: str) -> dict[str, str]:
    by_name: dict[str, str] = {}
    for raw in spec.get("policies", ()):
        name = str(raw["name"])
        with deps.state.begin_read() as ro:
            existing = ro.policies.get_policy_by_name(name)
        if existing is not None:
            by_name[name] = existing.policy_id
            continue
        stmts = [
            PolicyStatementRecord(
                statement_id="",
                policy_id="",
                effect="deny" if str(s["effect"]) == "deny" else "allow",
                action_pattern=str(s["action_pattern"]),
                resource_pattern=str(s.get("resource_pattern", "*")),
                condition_json=json.dumps(s.get("condition", {}), sort_keys=True),
            )
            for s in raw.get("statements", ())
        ]
        saved = deps.policies.upsert_policy(
            name=name,
            description=str(raw.get("description", "")),
            statements=stmts,
            actor_id=actor_id,
        )
        by_name[name] = saved.policy_id
    return by_name


def _seed_agents_and_schedules(
    deps: BootstrapDeps,
    spec: Mapping[str, Any],
    policy_ids: Mapping[str, str],
    actor_id: str,
    now_ns: int,
    idg: IdGenerator,
) -> tuple[int, list[str]]:
    created = 0
    agent_ids: list[str] = []
    for raw in spec.get("agents", ()):
        aid = str(raw["agent_id"])
        agent_ids.append(aid)
        with deps.state.begin_read() as ro:
            exists = ro.agents.get(aid) is not None
        if not exists:
            grants = tuple(policy_ids[p] for p in raw.get("grant_policies", ()) if p in policy_ids)
            bounds = tuple(
                policy_ids[p] for p in raw.get("boundary_policies", ()) if p in policy_ids
            )
            raw_av = raw.get("avatar") if isinstance(raw.get("avatar"), Mapping) else None
            deps.agents.hire(
                HireAgentInput(
                    agent_id=aid,
                    name=str(raw["name"]) if raw.get("name") else None,
                    display_name=str(raw["display_name"]) if raw.get("display_name") else None,
                    role=str(raw.get("role") or ""),
                    avatar_type=str(raw_av["type"]) if raw_av and raw_av.get("type") else None,
                    avatar_color=str(raw_av["color"]) if raw_av and raw_av.get("color") else None,
                    mission=str(raw.get("mission", "")),
                    execution_profile_ref=str(raw.get("execution_profile_ref", "default")),
                    actor_id=actor_id,
                    grant_policy_ids=grants,
                    boundary_policy_ids=bounds,
                )
            )
            created += 1
        # Idempotent subscriptions (UNIQUE(agent_id, label) -> upsert).
        with deps.state.begin_write() as uow:
            for sub in raw.get("subscriptions", ()):
                uow.scheduler.upsert_subscription(
                    EventSubscriptionRecord(
                        subscription_id=idg.new_id("sub"),
                        agent_id=aid,
                        label=str(sub["label"]),
                        topic_pattern=str(sub["topic_pattern"]),
                        enabled=True,
                        assigned_by=actor_id,
                        created_at_ns=now_ns,
                        updated_at_ns=now_ns,
                        resource_filter=sub.get("resource_filter"),
                    )
                )
            uow.commit()
        # Idempotent timer seeding (skip timers already provisioned by AgentService.hire()).
        with deps.state.begin_read() as ro:
            existing_agent_timers = ro.scheduler.list_timers(agent_id=aid, status="active")
            existing_ids = {t.timer_id for t in existing_agent_timers}
            existing_labels = {t.label for t in existing_agent_timers}
        for tmr in raw.get("timers", ()):
            det_id = f"tmr_boot_{aid}_{tmr['label']}"
            label = str(tmr["label"])
            if det_id in existing_ids or label in existing_labels:
                continue
            kind: Literal["once", "recurring"] = (
                "once" if str(tmr.get("kind")) == "once" else "recurring"
            )
            deps.timers.create_timer(
                ScheduleTimerInput(
                    agent_id=aid,
                    kind=kind,
                    label=str(tmr["label"]),
                    actor_id=actor_id,
                    cron_expr=tmr.get("cron_expr"),
                    interval_ns=tmr.get("interval_ns"),
                    timezone=str(tmr.get("timezone", "UTC")),
                    payload=tmr.get("payload"),
                    timer_id=det_id,
                )
            )
    return created, agent_ids


async def run_bootstrap(deps: BootstrapDeps, req: BootstrapRequest) -> dict[str, Any]:
    """Execute 4-step strictly idempotent Day-0 company bootstrap (REQ-API-09)."""
    repo_ok, repo_err = deps.repo.is_available()
    if not repo_ok:
        raise PreconditionFailedError(f"Bootstrap pre-flight failed (repo): {repo_err}")

    clk = deps.clock or SystemClock()
    idg = deps.ids or UuidIdGenerator()
    now_ns = clk.now_ns()

    accts_created = _seed_accounts(deps, req.template_spec, now_ns, idg)
    policy_ids = _seed_policies(deps, req.template_spec, req.actor_id)
    agents_created, agent_ids = _seed_agents_and_schedules(
        deps, req.template_spec, policy_ids, req.actor_id, now_ns, idg
    )

    channels_seeded: list[str] = []
    for raw_ch in req.template_spec.get("channels", ()):
        raw_kind = str(raw_ch.get("kind", "public"))
        ckind: ChannelKind = raw_kind if raw_kind in {"public", "private", "dm"} else "public"  # type: ignore[assignment]
        ch = deps.messenger.create_channel(
            name=str(raw_ch["name"]),
            kind=ckind,
            actor_id=req.actor_id,
            topic=str(raw_ch.get("topic", "")),
            members=[f"agent:{aid}" for aid in agent_ids],
        )
        channels_seeded.append(ch.name)

    # Filter out any accidental team.yaml from repo_files (3-SSOT invariant ADR-22).
    clean_files = {k: v for k, v in req.repo_files.items() if k.lstrip("/") != "team.yaml"}
    repo_sha = deps.repo.ensure_repo(initial_files=clean_files or None)

    deps.audit.record(
        AuditEventInput(
            actor_id=req.actor_id,
            action="admin.bootstrap",
            resource="company:bootstrap",
            outcome="allowed",
            reason_code="bootstrapped",
            metadata={
                "accounts_created": accts_created,
                "agents_created": agents_created,
                "channels": channels_seeded,
                "repo_sha": repo_sha,
            },
        )
    )

    kickoff_msg_id: int | None = None
    if req.start and "general" in channels_seeded:
        mentions = " ".join(f"@{aid}" for aid in agent_ids)
        posted = await deps.messenger.post_message(
            PostMessageInput(
                channel_id="general",
                sender_id=req.actor_id,
                body=f"{mentions} {req.kickoff_message}".strip(),
                mentions=tuple(agent_ids),
                idempotency_key="bootstrap:kickoff:v1",
            )
        )
        kickoff_msg_id = posted.message.message_id

    return {
        "ok": True,
        "accounts_created": accts_created,
        "policies_count": len(policy_ids),
        "agents_created": agents_created,
        "agents": agent_ids,
        "channels": channels_seeded,
        "repo_sha": repo_sha,
        "kickoff_message_id": kickoff_msg_id,
    }
