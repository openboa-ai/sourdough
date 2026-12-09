"""Bounded-context SQLAlchemy Core stores: AgentStore, PolicyStore, and append-only AuditStore."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Unpack

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping
from sqlalchemy.exc import IntegrityError

from sourdough.foundation.contracts.state import AuditQueryOptions
from sourdough.foundation.contracts.state_models import (
    AgentRecord,
    AgentStatus,
    AuditLogRecord,
    BindingKind,
    BoardAckRecord,
    PolicyBindingRecord,
    PolicyRecord,
    PolicyStatementRecord,
)
from sourdough.foundation.errors import NotFoundError, ValidationFailedError, VersionConflictError
from sourdough.foundation.storage.dialect import MAX_STORAGE_ROWS
from sourdough.foundation.storage.schema import (
    agents_table,
    audit_log_table,
    board_state_table,
    policies_table,
    policy_bindings_table,
    policy_statements_table,
)


def _row_to_agent(row: RowMapping) -> AgentRecord:
    return AgentRecord(
        agent_id=row["agent_id"],
        name=row["name"],
        role=row["role"],
        avatar_type=row["avatar_type"],
        avatar_color=row["avatar_color"],
        agent_dir=row["agent_dir"],
        mission=row["mission"],
        adapter=row["adapter"],
        provider=row["provider"],
        execution_profile_ref=row["execution_profile_ref"],
        fencing_token=int(row["fencing_token"]),
        status=row["status"],
        created_at_ns=int(row["created_at_ns"]),
        retired_at_ns=int(row["retired_at_ns"]) if row["retired_at_ns"] is not None else None,
        budget_override_json=row.get("budget_override_json"),
    )


def _row_to_policy(row: RowMapping) -> PolicyRecord:
    return PolicyRecord(
        policy_id=row["policy_id"],
        name=row["name"],
        description=row["description"],
        version=int(row["version"]),
        created_by=row["created_by"],
        created_at_ns=int(row["created_at_ns"]),
        updated_at_ns=int(row["updated_at_ns"]),
    )


def _row_to_statement(row: RowMapping) -> PolicyStatementRecord:
    return PolicyStatementRecord(
        statement_id=row["statement_id"],
        policy_id=row["policy_id"],
        effect=row["effect"],
        action_pattern=row["action_pattern"],
        resource_pattern=row["resource_pattern"],
        condition_json=row["condition_json"],
    )


def _row_to_binding(row: RowMapping) -> PolicyBindingRecord:
    return PolicyBindingRecord(
        binding_id=row["binding_id"],
        subject_id=row["subject_id"],
        policy_id=row["policy_id"],
        binding_kind=row["binding_kind"],
        resource_scope=row["resource_scope"],
        granted_by=row["granted_by"],
        created_at_ns=int(row["created_at_ns"]),
        reason=row["reason"],
        expires_at_ns=int(row["expires_at_ns"]) if row["expires_at_ns"] is not None else None,
        revoked_at_ns=int(row["revoked_at_ns"]) if row["revoked_at_ns"] is not None else None,
    )


def _row_to_audit(row: RowMapping) -> AuditLogRecord:
    return AuditLogRecord(
        audit_id=row["audit_id"],
        occurred_at_ns=int(row["occurred_at_ns"]),
        actor_id=row["actor_id"],
        shift_id=row["shift_id"],
        action=row["action"],
        resource=row["resource"],
        outcome=row["outcome"],
        reason_code=row["reason_code"],
        trace_id=row["trace_id"],
        metadata_redacted_json=row["metadata_redacted_json"],
    )


class SqlAgentStore:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def get(self, agent_id: str) -> AgentRecord | None:
        stmt = sa.select(agents_table).where(agents_table.c.agent_id == agent_id)
        row = self._conn.execute(stmt).mappings().first()
        return _row_to_agent(row) if row is not None else None

    def list(self, *, status: AgentStatus | None = None) -> Sequence[AgentRecord]:
        stmt = (
            sa.select(agents_table)
            .order_by(agents_table.c.created_at_ns.asc())
            .limit(MAX_STORAGE_ROWS)
        )
        if status is not None:
            stmt = stmt.where(agents_table.c.status == status)
        return [_row_to_agent(r) for r in self._conn.execute(stmt).mappings()]

    def insert(self, record: AgentRecord) -> None:
        try:
            with self._conn.begin_nested():
                self._conn.execute(
                    sa.insert(agents_table).values(
                        agent_id=record.agent_id,
                        name=record.name,
                        role=record.role,
                        avatar_type=record.avatar_type,
                        avatar_color=record.avatar_color,
                        agent_dir=record.agent_dir,
                        mission=record.mission,
                        adapter=record.adapter,
                        provider=record.provider,
                        execution_profile_ref=record.execution_profile_ref,
                        fencing_token=record.fencing_token,
                        status=record.status,
                        created_at_ns=record.created_at_ns,
                        retired_at_ns=record.retired_at_ns,
                        budget_override_json=record.budget_override_json,
                    )
                )
        except IntegrityError as exc:
            raise ValidationFailedError(
                f"Agent '{record.agent_id}' or active name '{record.name}' violates uniqueness."
            ) from exc

    def update_profile_and_mission(
        self,
        agent_id: str,
        *,
        execution_profile_ref: str,
        mission: str,
        role: str | None = None,
    ) -> AgentRecord:
        values: dict[str, object] = {
            "execution_profile_ref": execution_profile_ref,
            "mission": mission,
        }
        if role is not None:
            values["role"] = role
        res = self._conn.execute(
            sa.update(agents_table).where(agents_table.c.agent_id == agent_id).values(**values)
        )
        if res.rowcount == 0:
            raise NotFoundError(f"Agent '{agent_id}' not found.")
        updated = self.get(agent_id)
        if updated is None:
            raise NotFoundError(f"Agent '{agent_id}' not found.")
        return updated

    def set_budget_override(self, agent_id: str, budget_override_json: str | None) -> AgentRecord:
        res = self._conn.execute(
            sa.update(agents_table)
            .where(agents_table.c.agent_id == agent_id)
            .values(budget_override_json=budget_override_json)
        )
        if res.rowcount == 0 or (updated := self.get(agent_id)) is None:
            raise NotFoundError(f"Agent '{agent_id}' not found.")
        return updated

    def retire(self, agent_id: str, *, retired_at_ns: int) -> AgentRecord:
        res = self._conn.execute(
            sa.update(agents_table)
            .where(agents_table.c.agent_id == agent_id)
            .values(
                status="retired",
                retired_at_ns=retired_at_ns,
                fencing_token=agents_table.c.fencing_token + 1,
            )
        )
        if res.rowcount == 0:
            raise NotFoundError(f"Agent '{agent_id}' not found.")
        retired = self.get(agent_id)
        if retired is None:
            raise NotFoundError(f"Agent '{agent_id}' not found.")
        return retired


class SqlPolicyStore:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def get_policy(self, policy_id: str) -> PolicyRecord | None:
        row = (
            self._conn.execute(
                sa.select(policies_table).where(policies_table.c.policy_id == policy_id)
            )
            .mappings()
            .first()
        )
        return _row_to_policy(row) if row is not None else None

    def get_policy_by_name(self, name: str) -> PolicyRecord | None:
        row = (
            self._conn.execute(sa.select(policies_table).where(policies_table.c.name == name))
            .mappings()
            .first()
        )
        return _row_to_policy(row) if row is not None else None

    def list_policies(self) -> Sequence[PolicyRecord]:
        stmt = (
            sa.select(policies_table).order_by(policies_table.c.name.asc()).limit(MAX_STORAGE_ROWS)
        )
        return [_row_to_policy(r) for r in self._conn.execute(stmt).mappings()]

    def list_statements(self, policy_id: str) -> Sequence[PolicyStatementRecord]:
        stmt = (
            sa.select(policy_statements_table)
            .where(policy_statements_table.c.policy_id == policy_id)
            .limit(MAX_STORAGE_ROWS)
        )
        return [_row_to_statement(r) for r in self._conn.execute(stmt).mappings()]

    def upsert_policy(
        self,
        policy: PolicyRecord,
        statements: Sequence[PolicyStatementRecord],
        *,
        expected_version: int | None = None,
    ) -> PolicyRecord:
        existing = self.get_policy(policy.policy_id)
        if existing is None:
            self._conn.execute(
                sa.insert(policies_table).values(
                    policy_id=policy.policy_id,
                    name=policy.name,
                    description=policy.description,
                    version=1,
                    created_by=policy.created_by,
                    created_at_ns=policy.created_at_ns,
                    updated_at_ns=policy.updated_at_ns,
                )
            )
            new_version = 1
        else:
            if expected_version is not None and existing.version != expected_version:
                raise VersionConflictError(
                    f"Policy '{policy.policy_id}' version conflict "
                    f"(expected {expected_version}, current {existing.version}).",
                    hint="Read the latest policy version via policy.list before retrying.",
                )
            new_version = existing.version + 1
            res = self._conn.execute(
                sa.update(policies_table)
                .where(
                    policies_table.c.policy_id == policy.policy_id,
                    policies_table.c.version == existing.version,
                )
                .values(
                    name=policy.name,
                    description=policy.description,
                    version=new_version,
                    updated_at_ns=policy.updated_at_ns,
                )
            )
            if res.rowcount == 0:
                raise VersionConflictError(
                    f"Policy '{policy.policy_id}' was modified concurrently.",
                    hint="Read the latest policy version via policy.list before retrying.",
                )
            self._conn.execute(
                sa.delete(policy_statements_table).where(
                    policy_statements_table.c.policy_id == policy.policy_id
                )
            )
        for st in statements:
            self._conn.execute(
                sa.insert(policy_statements_table).values(
                    statement_id=st.statement_id,
                    policy_id=policy.policy_id,
                    effect=st.effect,
                    action_pattern=st.action_pattern,
                    resource_pattern=st.resource_pattern,
                    condition_json=st.condition_json,
                )
            )
        return PolicyRecord(
            policy_id=policy.policy_id,
            name=policy.name,
            description=policy.description,
            version=new_version,
            created_by=existing.created_by if existing else policy.created_by,
            created_at_ns=existing.created_at_ns if existing else policy.created_at_ns,
            updated_at_ns=policy.updated_at_ns,
        )

    def get_binding(self, binding_id: str) -> PolicyBindingRecord | None:
        row = (
            self._conn.execute(
                sa.select(policy_bindings_table).where(
                    policy_bindings_table.c.binding_id == binding_id
                )
            )
            .mappings()
            .first()
        )
        return _row_to_binding(row) if row is not None else None

    def list_active_bindings(
        self,
        subject_id: str,
        *,
        now_ns: int,
        binding_kind: BindingKind | None = None,
    ) -> Sequence[PolicyBindingRecord]:
        stmt = sa.select(policy_bindings_table).where(
            policy_bindings_table.c.subject_id == subject_id,
            policy_bindings_table.c.revoked_at_ns.is_(None),
            sa.or_(
                policy_bindings_table.c.expires_at_ns.is_(None),
                policy_bindings_table.c.expires_at_ns > now_ns,
            ),
        )
        if binding_kind is not None:
            stmt = stmt.where(policy_bindings_table.c.binding_kind == binding_kind)
        stmt = stmt.limit(MAX_STORAGE_ROWS)
        return [_row_to_binding(r) for r in self._conn.execute(stmt).mappings()]

    def list_active_bindings_for_policy(
        self,
        policy_id: str,
        *,
        now_ns: int,
    ) -> Sequence[PolicyBindingRecord]:
        stmt = (
            sa.select(policy_bindings_table)
            .where(
                policy_bindings_table.c.policy_id == policy_id,
                policy_bindings_table.c.revoked_at_ns.is_(None),
                sa.or_(
                    policy_bindings_table.c.expires_at_ns.is_(None),
                    policy_bindings_table.c.expires_at_ns > now_ns,
                ),
            )
            .limit(MAX_STORAGE_ROWS)
        )
        return [_row_to_binding(r) for r in self._conn.execute(stmt).mappings()]

    def bind_policy(self, binding: PolicyBindingRecord) -> None:
        self._conn.execute(
            sa.insert(policy_bindings_table).values(
                binding_id=binding.binding_id,
                subject_id=binding.subject_id,
                policy_id=binding.policy_id,
                binding_kind=binding.binding_kind,
                resource_scope=binding.resource_scope,
                expires_at_ns=binding.expires_at_ns,
                revoked_at_ns=binding.revoked_at_ns,
                granted_by=binding.granted_by,
                reason=binding.reason,
                created_at_ns=binding.created_at_ns,
            )
        )

    def revoke_binding(self, binding_id: str, *, revoked_at_ns: int) -> bool:
        res = self._conn.execute(
            sa.update(policy_bindings_table)
            .where(
                policy_bindings_table.c.binding_id == binding_id,
                policy_bindings_table.c.revoked_at_ns.is_(None),
            )
            .values(revoked_at_ns=revoked_at_ns)
        )
        return res.rowcount > 0


class SqlAuditStore:
    """Strictly append-only security audit store (ZERO update or delete methods)."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def append(self, record: AuditLogRecord) -> None:
        self._conn.execute(
            sa.insert(audit_log_table).values(
                audit_id=record.audit_id,
                occurred_at_ns=record.occurred_at_ns,
                actor_id=record.actor_id,
                shift_id=record.shift_id,
                action=record.action,
                resource=record.resource,
                outcome=record.outcome,
                reason_code=record.reason_code,
                trace_id=record.trace_id,
                metadata_redacted_json=record.metadata_redacted_json,
            )
        )

    def list_entries(
        self,
        **opts: Unpack[AuditQueryOptions],
    ) -> Sequence[AuditLogRecord]:
        actor_id = opts.get("actor_id")
        outcome = opts.get("outcome")
        trace_id = opts.get("trace_id")
        shift_id = opts.get("shift_id")
        since_ns = opts.get("since_ns")
        until_ns = opts.get("until_ns")
        limit = opts.get("limit", 50)
        stmt = sa.select(audit_log_table).order_by(audit_log_table.c.occurred_at_ns.desc())
        if actor_id is not None:
            stmt = stmt.where(audit_log_table.c.actor_id == actor_id)
        if outcome is not None:
            stmt = stmt.where(audit_log_table.c.outcome == outcome)
        if trace_id is not None:
            stmt = stmt.where(audit_log_table.c.trace_id == trace_id)
        if shift_id is not None:
            stmt = stmt.where(audit_log_table.c.shift_id == shift_id)
        if since_ns is not None:
            stmt = stmt.where(audit_log_table.c.occurred_at_ns >= since_ns)
        if until_ns is not None:
            stmt = stmt.where(audit_log_table.c.occurred_at_ns <= until_ns)
        stmt = stmt.limit(max(1, min(limit, 5000)))
        return [_row_to_audit(r) for r in self._conn.execute(stmt).mappings()]

    def list_by_action(
        self,
        action: str,
        *,
        since_ns: int | None = None,
        until_ns: int | None = None,
        limit: int = 200,
    ) -> Sequence[AuditLogRecord]:
        stmt = (
            sa.select(audit_log_table)
            .where(audit_log_table.c.action == action)
            .order_by(audit_log_table.c.occurred_at_ns.desc())
        )
        if since_ns is not None:
            stmt = stmt.where(audit_log_table.c.occurred_at_ns >= since_ns)
        if until_ns is not None:
            stmt = stmt.where(audit_log_table.c.occurred_at_ns <= until_ns)
        stmt = stmt.limit(max(1, min(limit, MAX_STORAGE_ROWS)))
        return [_row_to_audit(r) for r in self._conn.execute(stmt).mappings()]


class SqlBoardStateStore:
    """SQLAlchemy Core persistence for durable Board visit acknowledgements."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def get_board_ack(self, scope: str = "board") -> BoardAckRecord | None:
        row = (
            self._conn.execute(
                sa.select(board_state_table).where(board_state_table.c.scope == scope)
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        return BoardAckRecord(
            scope=str(row["scope"]),
            ack_at_ns=int(row["ack_at_ns"]),
            ack_by=str(row["ack_by"]),
            updated_at_ns=int(row["updated_at_ns"]),
        )

    def upsert_board_ack(self, record: BoardAckRecord) -> BoardAckRecord:
        from sourdough.foundation.storage.dialect import upsert_on_conflict

        upsert_on_conflict(
            self._conn,
            board_state_table,
            {
                "scope": record.scope,
                "ack_at_ns": record.ack_at_ns,
                "ack_by": record.ack_by,
                "updated_at_ns": record.updated_at_ns,
            },
            conflict_columns=("scope",),
            update_columns=("ack_at_ns", "ack_by", "updated_at_ns"),
        )
        return record

    def insert_board_ack_if_absent(self, record: BoardAckRecord) -> bool:
        from sourdough.foundation.storage.dialect import insert_or_ignore

        return insert_or_ignore(
            self._conn,
            board_state_table,
            {
                "scope": record.scope,
                "ack_at_ns": record.ack_at_ns,
                "ack_by": record.ack_by,
                "updated_at_ns": record.updated_at_ns,
            },
        )
