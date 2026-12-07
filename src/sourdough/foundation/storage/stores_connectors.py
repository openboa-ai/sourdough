"""Bounded-context SQLAlchemy Core ConnectorStore (connectors and connector_outbox)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from sourdough.foundation.contracts.state_models import (
    ConnectorOutboxRecord,
    ConnectorRecord,
    OutboxState,
)
from sourdough.foundation.errors import PreconditionFailedError
from sourdough.foundation.storage.dialect import MAX_STORAGE_ROWS, insert_or_ignore
from sourdough.foundation.storage.schema import connector_outbox_table, connectors_table


def _row_to_connector(row: RowMapping) -> ConnectorRecord:
    raw_preset = row.get("preset_id")
    return ConnectorRecord(
        connector_id=row["connector_id"],
        name=row["name"],
        adapter_type=row["adapter_type"],
        environment=row["environment"],
        config_json=row["config_json"],
        auth_kind=row["auth_kind"],
        secret_ref=row["secret_ref"],
        inbound_mode=row["inbound_mode"],
        webhook_secret_ref=row["webhook_secret_ref"],
        call_policy_json=row["call_policy_json"],
        cached_actions_json=str(row.get("cached_actions_json") or "[]"),
        preset_id=str(raw_preset) if isinstance(raw_preset, str) and raw_preset else None,
        status=row["status"],
        created_at_ns=int(row["created_at_ns"]),
        updated_at_ns=int(row["updated_at_ns"]),
    )


def _row_to_outbox(row: RowMapping) -> ConnectorOutboxRecord:
    return ConnectorOutboxRecord(
        outbox_id=row["outbox_id"],
        idempotency_key=row["idempotency_key"],
        request_hash=row["request_hash"],
        connector_id=row["connector_id"],
        action_name=row["action_name"],
        actor_id=row["actor_id"],
        shift_id=row["shift_id"],
        state=row["state"],
        attempt_count=int(row["attempt_count"]),
        external_ref_id=row["external_ref_id"],
        request_redacted_json=row["request_redacted_json"],
        receipt_redacted_json=row["receipt_redacted_json"],
        next_reconcile_at_ns=(
            int(row["next_reconcile_at_ns"]) if row["next_reconcile_at_ns"] is not None else None
        ),
        error_code=row["error_code"],
        created_at_ns=int(row["created_at_ns"]),
        updated_at_ns=int(row["updated_at_ns"]),
    )


class SqlConnectorStore:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def upsert_connector(self, record: ConnectorRecord) -> None:
        existing = self.get_connector(record.name)
        if existing is None:
            self._conn.execute(
                sa.insert(connectors_table).values(
                    connector_id=record.connector_id,
                    name=record.name,
                    adapter_type=record.adapter_type,
                    environment=record.environment,
                    config_json=record.config_json,
                    auth_kind=record.auth_kind,
                    secret_ref=record.secret_ref,
                    inbound_mode=record.inbound_mode,
                    webhook_secret_ref=record.webhook_secret_ref,
                    call_policy_json=record.call_policy_json,
                    cached_actions_json=record.cached_actions_json,
                    preset_id=record.preset_id,
                    status=record.status,
                    created_at_ns=record.created_at_ns,
                    updated_at_ns=record.updated_at_ns,
                )
            )
            return
        self._conn.execute(
            sa.update(connectors_table)
            .where(connectors_table.c.connector_id == existing.connector_id)
            .values(
                adapter_type=record.adapter_type,
                environment=record.environment,
                config_json=record.config_json,
                auth_kind=record.auth_kind,
                secret_ref=record.secret_ref,
                inbound_mode=record.inbound_mode,
                webhook_secret_ref=record.webhook_secret_ref,
                call_policy_json=record.call_policy_json,
                cached_actions_json=record.cached_actions_json,
                preset_id=record.preset_id,
                status=record.status,
                updated_at_ns=record.updated_at_ns,
            )
        )

    def get_connector(self, name: str) -> ConnectorRecord | None:
        row = (
            self._conn.execute(sa.select(connectors_table).where(connectors_table.c.name == name))
            .mappings()
            .first()
        )
        return _row_to_connector(row) if row is not None else None

    def get_connector_by_id(self, connector_id: str) -> ConnectorRecord | None:
        row = (
            self._conn.execute(
                sa.select(connectors_table).where(connectors_table.c.connector_id == connector_id)
            )
            .mappings()
            .first()
        )
        return _row_to_connector(row) if row is not None else None

    def list_connectors(self) -> Sequence[ConnectorRecord]:
        stmt = (
            sa.select(connectors_table)
            .order_by(connectors_table.c.name.asc())
            .limit(MAX_STORAGE_ROWS)
        )
        return [_row_to_connector(r) for r in self._conn.execute(stmt).mappings()]

    def delete_connector(self, name: str) -> bool:
        connector = self.get_connector(name)
        if connector is None:
            return False
        unreconciled = self._conn.execute(
            sa.select(connector_outbox_table.c.outbox_id).where(
                connector_outbox_table.c.connector_id == connector.connector_id,
                connector_outbox_table.c.state.in_(["pending", "dispatching", "outcome_unknown"]),
            )
        ).first()
        if unreconciled is not None:
            raise PreconditionFailedError(
                f"Cannot delete connector '{name}' while unreconciled outbox rows exist."
            )
        res = self._conn.execute(
            sa.delete(connectors_table).where(
                connectors_table.c.connector_id == connector.connector_id
            )
        )
        return res.rowcount > 0

    def prepare_outbox(self, record: ConnectorOutboxRecord) -> ConnectorOutboxRecord:
        inserted = insert_or_ignore(
            self._conn,
            connector_outbox_table,
            {
                "outbox_id": record.outbox_id,
                "idempotency_key": record.idempotency_key,
                "request_hash": record.request_hash,
                "connector_id": record.connector_id,
                "action_name": record.action_name,
                "actor_id": record.actor_id,
                "shift_id": record.shift_id,
                "state": record.state,
                "attempt_count": record.attempt_count,
                "external_ref_id": record.external_ref_id,
                "request_redacted_json": record.request_redacted_json,
                "receipt_redacted_json": record.receipt_redacted_json,
                "next_reconcile_at_ns": record.next_reconcile_at_ns,
                "error_code": record.error_code,
                "created_at_ns": record.created_at_ns,
                "updated_at_ns": record.updated_at_ns,
            },
        )
        if inserted:
            return record
        existing = self.get_outbox_by_key(record.idempotency_key)
        if existing is None:
            raise PreconditionFailedError(
                f"Failed to prepare outbox record for idempotency_key '{record.idempotency_key}'."
            )
        if existing.request_hash != record.request_hash:
            raise PreconditionFailedError(
                f"Idempotency key '{record.idempotency_key}' was already used with "
                "different request parameters (idempotency_key_conflict).",
                hint="Use a fresh idempotency_key for distinct request arguments.",
            )
        return existing

    def get_outbox(self, outbox_id: str) -> ConnectorOutboxRecord | None:
        row = (
            self._conn.execute(
                sa.select(connector_outbox_table).where(
                    connector_outbox_table.c.outbox_id == outbox_id
                )
            )
            .mappings()
            .first()
        )
        return _row_to_outbox(row) if row is not None else None

    def get_outbox_by_key(self, idempotency_key: str) -> ConnectorOutboxRecord | None:
        row = (
            self._conn.execute(
                sa.select(connector_outbox_table).where(
                    connector_outbox_table.c.idempotency_key == idempotency_key
                )
            )
            .mappings()
            .first()
        )
        return _row_to_outbox(row) if row is not None else None

    def update_outbox_state(
        self,
        outbox_id: str,
        *,
        state: OutboxState,
        updated_at_ns: int,
        external_ref_id: str | None = None,
        receipt_redacted_json: str | None = None,
        error_code: str | None = None,
    ) -> bool:
        res = self._conn.execute(
            sa.update(connector_outbox_table)
            .where(
                connector_outbox_table.c.outbox_id == outbox_id,
                connector_outbox_table.c.state.notin_(["succeeded", "failed"]),
            )
            .values(
                state=state,
                updated_at_ns=updated_at_ns,
                external_ref_id=external_ref_id,
                receipt_redacted_json=receipt_redacted_json,
                error_code=error_code,
            )
        )
        return bool(res.rowcount)

    def list_outbox(
        self, *, states: Sequence[OutboxState] | None = None, limit: int = 50
    ) -> Sequence[ConnectorOutboxRecord]:
        stmt = sa.select(connector_outbox_table).order_by(
            connector_outbox_table.c.created_at_ns.desc()
        )
        if states:
            stmt = stmt.where(connector_outbox_table.c.state.in_(list(states)))
        stmt = stmt.limit(max(1, min(limit, 5000)))
        return [_row_to_outbox(r) for r in self._conn.execute(stmt).mappings()]
