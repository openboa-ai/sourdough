"""Idempotent Day-0 Bootstrap service & secret-free portable company bundle export."""

from __future__ import annotations

import base64
import pathlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

from sourdough.company.governance import (
    AgentService,
    AuditEventInput,
    AuditService,
    HireAgentInput,
    PolicyService,
    resolve_executive_from_provider,
)
from sourdough.company.scheduler import ScheduleTimerInput, TimerScheduler
from sourdough.company.work import CreateWorkInput, WorkBoardService
from sourdough.foundation.config import RuntimeConfig
from sourdough.foundation.contracts.repos import RepoStore
from sourdough.foundation.contracts.state import StateStore
from sourdough.foundation.contracts.state_models import (
    AccountType,
    EventSubscriptionRecord,
    LedgerAccountRecord,
    PolicyStatementRecord,
    TimerRecord,
)
from sourdough.foundation.contracts.types import Clock, IdGenerator, SystemClock, UuidIdGenerator
from sourdough.foundation.errors import PreconditionFailedError, ValidationFailedError
from sourdough.foundation.json_codec import (
    JsonMapping,
    JsonObject,
    dump_json,
    json_dict,
    parse_json_object,
)


class PortableAccountSpec(TypedDict):
    """Serializable chart-of-accounts entry in portable company export."""

    code: str
    name: str
    account_type: AccountType
    currency: str
    minor_exponent: int


class PortablePolicyStatementSpec(TypedDict):
    """Serializable policy statement entry in portable company export."""

    effect: str
    action_pattern: str
    resource_pattern: str
    condition: JsonObject


class PortablePolicySpec(TypedDict):
    """Serializable policy bundle entry in portable company export."""

    name: str
    description: str
    statements: list[PortablePolicyStatementSpec]


class PortableAgentAvatar(TypedDict):
    """Serializable agent avatar metadata."""

    type: str
    color: str


class PortableAgentSubscriptionSpec(TypedDict):
    """Serializable agent subscription entry."""

    label: str
    topic_pattern: str
    resource_filter: NotRequired[str]


class PortableAgentTimerSpec(TypedDict):
    """Serializable agent timer entry."""

    label: str
    kind: str
    timezone: str
    cron_expr: NotRequired[str]
    interval_ns: NotRequired[int]


class PortableAgentSpec(TypedDict):
    """Serializable employee definition in portable company export."""

    agent_id: str
    name: str
    role: str
    avatar: PortableAgentAvatar
    execution_profile_ref: str
    mission: str
    grant_policies: list[str]
    boundary_policies: list[str]
    subscriptions: list[PortableAgentSubscriptionSpec]
    timers: list[PortableAgentTimerSpec]


class PortableTeamSpec(TypedDict):
    """Serializable team.yaml structure in portable company export."""

    schema_version: int
    ledger_accounts: list[PortableAccountSpec]
    policies: list[PortablePolicySpec]
    agents: list[PortableAgentSpec]


class PortableExportBundle(TypedDict):
    """Secret-free portable export bundle containing team spec and base64 repo files."""

    team: PortableTeamSpec
    repo_files_b64: dict[str, str]


def _parse_account_type(raw_t: str) -> AccountType:
    match raw_t:
        case "asset" | "liability" | "equity" | "revenue" | "expense":
            return raw_t
        case _:
            raise ValidationFailedError(f"Invalid account_type '{raw_t}'.")


def _as_object_list(value: object) -> list[JsonObject]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    return [json_dict(item) for item in value if isinstance(item, Mapping)]


def _as_int(value: object, *, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value)
    return default


@dataclass(frozen=True, slots=True)
class BootstrapRequest:
    """Inputs for idempotent Day-0 company initialization."""

    template_spec: JsonMapping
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
    work_board: WorkBoardService
    timers: TimerScheduler
    audit: AuditService
    config_provider: Callable[[], RuntimeConfig] | None = None
    clock: Clock | None = None
    ids: IdGenerator | None = None


def load_template_bundle(
    template_dir: pathlib.Path, *, charter_path: pathlib.Path | None = None
) -> tuple[JsonObject, dict[str, bytes]]:
    """Read team.yaml + starter repo files from an external bundle (never copying team.yaml!)."""
    team_file = template_dir / "team.yaml"
    if not team_file.exists():
        raise ValidationFailedError(f"Template directory '{template_dir}' missing 'team.yaml'.")
    try:
        spec = parse_json_object(team_file.read_text(encoding="utf-8"), strict=True)
    except ValueError as exc:
        raise ValidationFailedError(f"Invalid YAML/JSON in '{team_file}': {exc}") from exc

    repo_files: dict[str, bytes] = {}
    for path in sorted(template_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(template_dir).as_posix()
        if rel == "team.yaml":
            continue  # NEVER duplicate live DB team.yaml inside /repo!
        repo_files[rel] = path.read_bytes()

    if charter_path is not None:
        if not charter_path.exists():
            raise ValidationFailedError(f"Charter file '{charter_path}' does not exist.")
        repo_files["CHARTER.md"] = charter_path.read_bytes()
    return spec, repo_files


def _seed_accounts(deps: BootstrapDeps, spec: JsonMapping, now_ns: int, idg: IdGenerator) -> int:
    created = 0
    with deps.state.begin_write() as uow:
        for raw in _as_object_list(spec.get("ledger_accounts")):
            code = str(raw["code"])
            if uow.ledger.get_account_by_code(code) is not None:
                continue
            atype = _parse_account_type(str(raw["account_type"]))
            uow.ledger.create_account(
                LedgerAccountRecord(
                    account_id=idg.new_id("acct"),
                    code=code,
                    name=str(raw["name"]),
                    account_type=atype,
                    currency=str(raw.get("currency", "USD")),
                    minor_exponent=_as_int(raw.get("minor_exponent", 6), default=6),
                    status="active",
                    created_at_ns=now_ns,
                )
            )
            created += 1
        uow.commit()
    return created


def _seed_policies(deps: BootstrapDeps, spec: JsonMapping, actor_id: str) -> dict[str, str]:
    by_name: dict[str, str] = {}
    for raw in _as_object_list(spec.get("policies")):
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
                condition_json=dump_json(s.get("condition", {}), sort_keys=True),
            )
            for s in _as_object_list(raw.get("statements"))
        ]
        saved = deps.policies.upsert_policy(
            name=name,
            description=str(raw.get("description", "")),
            statements=stmts,
            actor_id=actor_id,
        )
        by_name[name] = saved.policy_id
    return by_name


def _resolve_bootstrap_profile_ref(requested_ref: str, configured_profiles: frozenset[str]) -> str:
    """Fall back configs that define only 'default' when template requests 'ceo'."""
    if (
        requested_ref == "ceo"
        and requested_ref not in configured_profiles
        and "default" in configured_profiles
    ):
        return "default"
    return requested_ref


def _seed_agents_and_schedules(
    deps: BootstrapDeps,
    spec: JsonMapping,
    policy_ids: Mapping[str, str],
    actor_id: str,
) -> tuple[int, list[str]]:
    created = 0
    agent_ids: list[str] = []
    configured_profiles = deps.agents.configured_profile_names()
    for raw in _as_object_list(spec.get("agents")):
        aid = str(raw["agent_id"])
        agent_ids.append(aid)
        with deps.state.begin_read() as ro:
            exists = ro.agents.get(aid) is not None
        if not exists:
            raw_grants = raw.get("grant_policies")
            raw_bounds = raw.get("boundary_policies")
            grants = (
                tuple(policy_ids[p] for p in raw_grants if isinstance(p, str) and p in policy_ids)
                if isinstance(raw_grants, Sequence) and not isinstance(raw_grants, str)
                else ()
            )
            bounds = (
                tuple(policy_ids[p] for p in raw_bounds if isinstance(p, str) and p in policy_ids)
                if isinstance(raw_bounds, Sequence) and not isinstance(raw_bounds, str)
                else ()
            )
            raw_av_val = raw.get("avatar")
            raw_av = json_dict(raw_av_val) if isinstance(raw_av_val, Mapping) else None
            profile_ref = _resolve_bootstrap_profile_ref(
                str(raw.get("execution_profile_ref", "default")),
                configured_profiles,
            )
            deps.agents.hire(
                HireAgentInput(
                    agent_id=aid,
                    name=str(raw["name"]) if raw.get("name") else None,
                    role=str(raw.get("role") or ""),
                    avatar_type=str(raw_av["type"]) if raw_av and raw_av.get("type") else None,
                    avatar_color=str(raw_av["color"]) if raw_av and raw_av.get("color") else None,
                    mission=str(raw.get("mission", "")),
                    execution_profile_ref=profile_ref,
                    actor_id=actor_id,
                    grant_policy_ids=grants,
                    boundary_policy_ids=bounds,
                )
            )
            created += 1
        # Idempotent validated subscriptions routed through TimerScheduler.
        for sub in _as_object_list(raw.get("subscriptions")):
            res_filter = sub.get("resource_filter")
            deps.timers.upsert_subscription(
                agent_id=aid,
                label=str(sub["label"]),
                topic_pattern=str(sub["topic_pattern"]),
                assigned_by=actor_id,
                enabled=True,
                resource_filter=str(res_filter) if isinstance(res_filter, str) else None,
            )
        # Idempotent timer seeding (skip timers already provisioned by AgentService.hire()).
        with deps.state.begin_read() as ro:
            existing_agent_timers = ro.scheduler.list_timers(agent_id=aid, status="active")
            existing_ids = {t.timer_id for t in existing_agent_timers}
            existing_labels = {t.label for t in existing_agent_timers}
        for tmr in _as_object_list(raw.get("timers")):
            det_id = f"tmr_boot_{aid}_{tmr['label']}"
            label = str(tmr["label"])
            if det_id in existing_ids or label in existing_labels:
                continue
            kind: Literal["once", "recurring"] = (
                "once" if str(tmr.get("kind")) == "once" else "recurring"
            )
            raw_cron = tmr.get("cron_expr")
            raw_int = tmr.get("interval_ns")
            raw_payload = tmr.get("payload")
            deps.timers.create_timer(
                ScheduleTimerInput(
                    agent_id=aid,
                    kind=kind,
                    label=label,
                    actor_id=actor_id,
                    cron_expr=raw_cron if isinstance(raw_cron, str) else None,
                    interval_ns=(
                        raw_int
                        if isinstance(raw_int, int) and not isinstance(raw_int, bool)
                        else None
                    ),
                    timezone=str(tmr.get("timezone", "UTC")),
                    payload=json_dict(raw_payload) if isinstance(raw_payload, Mapping) else None,
                    timer_id=det_id,
                )
            )
    return created, agent_ids


async def run_bootstrap(deps: BootstrapDeps, req: BootstrapRequest) -> JsonObject:
    """Execute 4-step strictly idempotent Day-0 company bootstrap."""
    repo_ok, repo_err = deps.repo.is_available()
    if not repo_ok:
        raise PreconditionFailedError(f"Bootstrap pre-flight failed (repo): {repo_err}")

    clk = deps.clock or SystemClock()
    idg = deps.ids or UuidIdGenerator()
    now_ns = clk.now_ns()

    # Seed repo template files BEFORE AgentService.hire() so founding AGENTS.md/MEMORY.md,
    # prebuilt shared .agents/skills/**, and .sourdough/checks.json are never shadowed by stubs.
    clean_files = {k: v for k, v in req.repo_files.items() if k.lstrip("/") != "team.yaml"}
    repo_sha = deps.repo.ensure_repo(initial_files=clean_files or None)

    accts_created = _seed_accounts(deps, req.template_spec, now_ns, idg)
    policy_ids = _seed_policies(deps, req.template_spec, req.actor_id)
    agents_created, agent_ids = _seed_agents_and_schedules(
        deps, req.template_spec, policy_ids, req.actor_id
    )
    # Refresh head SHA after agent desk scaffolding fills any missing per-agent Desk files.
    repo_sha = deps.repo.ensure_repo(initial_files=None)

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
                "repo_sha": repo_sha,
            },
        )
    )

    kickoff_work_id: str | None = None
    if req.start and agent_ids:
        exec_id = resolve_executive_from_provider(deps.config_provider)
        lead = exec_id if exec_id in agent_ids else agent_ids[0]
        saved_work, _ = await deps.work_board.create_item(
            CreateWorkInput(
                title="Company Kickoff Initiative",
                kind="initiative",
                description=req.kickoff_message.strip(),
                priority=1,
                assignee_id=lead,
                reviewer_id="board:owner",
                created_by=req.actor_id,
                idempotency_key="bootstrap:kickoff:v1",
            )
        )
        kickoff_work_id = saved_work.work_id

    return {
        "ok": True,
        "accounts_created": accts_created,
        "policies_count": len(policy_ids),
        "agents_created": agents_created,
        "agents": agent_ids,
        "repo_sha": repo_sha,
        "kickoff_work_id": kickoff_work_id,
    }


def _export_agent_subscriptions(
    subs: Sequence[EventSubscriptionRecord],
) -> list[PortableAgentSubscriptionSpec]:
    out: list[PortableAgentSubscriptionSpec] = []
    for s in subs:
        entry: PortableAgentSubscriptionSpec = {
            "label": s.label,
            "topic_pattern": s.topic_pattern,
        }
        if s.resource_filter:
            entry["resource_filter"] = s.resource_filter
        out.append(entry)
    return out


def _export_agent_timers(
    agent_id: str, all_timers: Sequence[TimerRecord]
) -> list[PortableAgentTimerSpec]:
    out: list[PortableAgentTimerSpec] = []
    for t in all_timers:
        if t.agent_id != agent_id or t.status != "active":
            continue
        entry: PortableAgentTimerSpec = {
            "label": t.label,
            "kind": t.kind,
            "timezone": t.timezone,
        }
        if t.cron_expr:
            entry["cron_expr"] = t.cron_expr
        if t.interval_ns:
            entry["interval_ns"] = t.interval_ns
        out.append(entry)
    return out


def build_portable_export(
    *,
    state: StateStore,
    repo: RepoStore,
    clock: Clock | None = None,
    now_ns: int | None = None,
) -> PortableExportBundle:
    """Export /repo files + live DB org/policies/schedules/accounts with zero secrets."""
    effective_now_ns = (
        now_ns
        if now_ns is not None
        else (clock.now_ns() if clock is not None else SystemClock().now_ns())
    )
    with state.begin_read() as ro:
        accounts: list[PortableAccountSpec] = [
            {
                "code": a.code,
                "name": a.name,
                "account_type": a.account_type,
                "currency": a.currency,
                "minor_exponent": a.minor_exponent,
            }
            for a in ro.ledger.list_accounts()
        ]
        pol_map: dict[str, str] = {}
        policies: list[PortablePolicySpec] = []
        for p in ro.policies.list_policies():
            pol_map[p.policy_id] = p.name
            stmts: list[PortablePolicyStatementSpec] = [
                {
                    "effect": s.effect,
                    "action_pattern": s.action_pattern,
                    "resource_pattern": s.resource_pattern,
                    "condition": parse_json_object(s.condition_json),
                }
                for s in ro.policies.list_statements(p.policy_id)
            ]
            policies.append({"name": p.name, "description": p.description, "statements": stmts})

        all_timers = ro.scheduler.list_timers(status="active", limit=5000)
        agents: list[PortableAgentSpec] = []
        for ag in ro.agents.list(status="active"):
            bindings = ro.policies.list_active_bindings(
                f"agent:{ag.agent_id}", now_ns=effective_now_ns
            )
            grants = sorted(
                {
                    pol_map[b.policy_id]
                    for b in bindings
                    if b.binding_kind == "grant" and b.policy_id in pol_map
                }
            )
            bounds = sorted(
                {
                    pol_map[b.policy_id]
                    for b in bindings
                    if b.binding_kind == "boundary" and b.policy_id in pol_map
                }
            )
            subs = _export_agent_subscriptions(
                ro.scheduler.list_subscriptions(agent_id=ag.agent_id, enabled_only=True)
            )
            ag_timers = _export_agent_timers(ag.agent_id, all_timers)
            agents.append(
                {
                    "agent_id": ag.agent_id,
                    "name": ag.name,
                    "role": ag.role,
                    "avatar": {"type": ag.avatar_type, "color": ag.avatar_color},
                    "execution_profile_ref": ag.execution_profile_ref,
                    "mission": ag.mission,
                    "grant_policies": grants,
                    "boundary_policies": bounds,
                    "subscriptions": subs,
                    "timers": ag_timers,
                }
            )

    team_spec: PortableTeamSpec = {
        "schema_version": 1,
        "ledger_accounts": accounts,
        "policies": policies,
        "agents": agents,
    }
    repo_files_b64: dict[str, str] = {}
    for entry in repo.list_files():
        if entry.kind == "file" and entry.path != "team.yaml":
            raw = repo.read_file(entry.path)
            repo_files_b64[entry.path] = base64.b64encode(raw).decode("ascii")
    return {"team": team_spec, "repo_files_b64": repo_files_b64}


def write_export_bundle(out_dir: pathlib.Path, exported: JsonMapping) -> list[str]:
    """Materialize a portable export payload to disk consumable by sourdough init --template."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    team_path = out_dir / "team.yaml"
    team_path.write_text(
        dump_json(exported["team"], indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    written.append("team.yaml")
    raw_files = exported.get("repo_files_b64")
    if isinstance(raw_files, Mapping):
        for rel, b64_content in sorted((str(k), str(v)) for k, v in raw_files.items()):
            dest = out_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(base64.b64decode(b64_content.encode("ascii")))
            written.append(rel)
    return written
