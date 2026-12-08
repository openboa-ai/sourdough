"""Bounded-context SQLAlchemy Core ArtifactStore (artifacts table)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from sourdough.foundation.contracts.state_models import ArtifactKind, ArtifactRecord
from sourdough.foundation.storage.dialect import MAX_STORAGE_ROWS
from sourdough.foundation.storage.schema import artifacts_table


def _row_to_artifact(row: RowMapping) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_id=str(row["artifact_id"]),
        kind=row["kind"],
        title=str(row["title"]),
        uri=str(row["uri"]),
        sha256=str(row["sha256"]),
        media_type=str(row["media_type"]),
        byte_size=int(row["byte_size"]),
        created_by=str(row["created_by"]),
        created_at_ns=int(row["created_at_ns"]),
        work_id=str(row["work_id"]) if row["work_id"] is not None else None,
        shift_id=str(row["shift_id"]) if row["shift_id"] is not None else None,
        metadata_json=str(row["metadata_json"] or "{}"),
    )


class SqlArtifactStore:
    """SQLAlchemy 2.0 Core ArtifactStore supporting bounded queries and spill TTL cleanup."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def insert(self, record: ArtifactRecord) -> ArtifactRecord:
        self._conn.execute(
            sa.insert(artifacts_table).values(
                artifact_id=record.artifact_id,
                work_id=record.work_id,
                shift_id=record.shift_id,
                kind=record.kind,
                title=record.title,
                uri=record.uri,
                sha256=record.sha256,
                media_type=record.media_type,
                byte_size=record.byte_size,
                metadata_json=record.metadata_json,
                created_by=record.created_by,
                created_at_ns=record.created_at_ns,
            )
        )
        return record

    def get(self, artifact_id: str) -> ArtifactRecord | None:
        row = (
            self._conn.execute(
                sa.select(artifacts_table).where(artifacts_table.c.artifact_id == artifact_id)
            )
            .mappings()
            .first()
        )
        return _row_to_artifact(row) if row is not None else None

    def list(
        self,
        *,
        kind: ArtifactKind | None = None,
        work_id: str | None = None,
        shift_id: str | None = None,
        created_by: str | None = None,
        limit: int = 50,
    ) -> Sequence[ArtifactRecord]:
        stmt = sa.select(artifacts_table).order_by(artifacts_table.c.created_at_ns.desc())
        if kind is not None:
            stmt = stmt.where(artifacts_table.c.kind == kind)
        if work_id is not None:
            stmt = stmt.where(artifacts_table.c.work_id == work_id)
        if shift_id is not None:
            stmt = stmt.where(artifacts_table.c.shift_id == shift_id)
        if created_by is not None:
            stmt = stmt.where(artifacts_table.c.created_by == created_by)
        stmt = stmt.limit(max(1, min(limit, MAX_STORAGE_ROWS)))
        return [_row_to_artifact(r) for r in self._conn.execute(stmt).mappings()]

    def count_by_sha256(self, sha256: str) -> int:
        stmt = (
            sa.select(sa.func.count())
            .select_from(artifacts_table)
            .where(artifacts_table.c.sha256 == sha256)
        )
        return int(self._conn.execute(stmt).scalar_one())

    def delete_expired_spills(
        self, *, older_than_ns: int, limit: int = 500
    ) -> Sequence[ArtifactRecord]:
        bounded = max(1, min(limit, MAX_STORAGE_ROWS))
        stmt = (
            sa.select(artifacts_table)
            .where(
                artifacts_table.c.kind == "delivery_spill",
                artifacts_table.c.created_at_ns < older_than_ns,
            )
            .order_by(artifacts_table.c.created_at_ns.asc())
            .limit(bounded)
        )
        rows = [_row_to_artifact(r) for r in self._conn.execute(stmt).mappings()]
        if not rows:
            return ()
        ids = [r.artifact_id for r in rows]
        self._conn.execute(sa.delete(artifacts_table).where(artifacts_table.c.artifact_id.in_(ids)))
        return rows
