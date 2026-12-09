"""Transport-private SQLAlchemy 2.0 Core event stream & outbox tables (Port 5 helper).

These tables are strictly transport-private adapter state for runtime/events/ and are
intentionally separate from the 20 normalized Core Company OS Alembic tables.
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Callable, Sequence
from typing import Any, Protocol

import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool

from sourdough.foundation.contracts.events import EventEnvelope, PublishReceipt
from sourdough.foundation.errors import StorageError

INT64 = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
TEXT = sa.Text()

transport_metadata = sa.MetaData()

event_stream_table = sa.Table(
    "event_stream",
    transport_metadata,
    sa.Column("seq", sa.Integer(), primary_key=True, autoincrement=True),
    sa.Column("event_id", TEXT, nullable=False, unique=True),
    sa.Column("dedupe_key", TEXT, nullable=True, unique=True),
    sa.Column("topic", TEXT, nullable=False),
    sa.Column("envelope_json", TEXT, nullable=False),
    sa.Column("created_at_ns", INT64, nullable=False),
    sqlite_strict=True,
)
sa.Index("idx_event_stream_topic_seq", event_stream_table.c.topic, event_stream_table.c.seq)

event_consumer_offsets_table = sa.Table(
    "event_consumer_offsets",
    transport_metadata,
    sa.Column("consumer_name", TEXT, primary_key=True),
    sa.Column("last_seq", INT64, nullable=False, server_default="0"),
    sqlite_strict=True,
)

event_outbox_table = sa.Table(
    "event_outbox",
    transport_metadata,
    sa.Column("outbox_seq", sa.Integer(), primary_key=True, autoincrement=True),
    sa.Column("event_id", TEXT, nullable=False, unique=True),
    sa.Column("envelope_json", TEXT, nullable=False),
    sa.Column("dispatched_at_ns", INT64, nullable=True),
    sqlite_strict=True,
)


def serialize_envelope(event: EventEnvelope) -> str:
    return json.dumps(
        {
            "event_id": event.event_id,
            "topic": event.topic,
            "source": event.source,
            "actor_id": event.actor_id,
            "resource_ref": event.resource_ref,
            "target_ids": list(event.target_ids),
            "dedupe_key": event.dedupe_key,
            "correlation_id": event.correlation_id,
            "causation_id": event.causation_id,
            "loop_depth": event.loop_depth,
            "occurred_at_ns": event.occurred_at_ns,
            "payload": dict(event.payload),
        },
        sort_keys=True,
        ensure_ascii=False,
    )


def deserialize_envelope(raw: str) -> EventEnvelope:
    data = json.loads(raw)
    return EventEnvelope(
        event_id=str(data["event_id"]),
        topic=str(data["topic"]),
        source=str(data["source"]),
        actor_id=data.get("actor_id"),
        resource_ref=str(data.get("resource_ref", "")),
        target_ids=tuple(str(t) for t in data.get("target_ids", ())),
        dedupe_key=data.get("dedupe_key"),
        correlation_id=str(data.get("correlation_id", "")),
        causation_id=data.get("causation_id"),
        loop_depth=int(data.get("loop_depth", 0)),
        occurred_at_ns=int(data.get("occurred_at_ns", 0)),
        payload=dict(data.get("payload", {})),
    )


class _DbapiCursor(Protocol):
    def execute(self, sql: str) -> object: ...
    def close(self) -> object: ...


class _DbapiConnection(Protocol):
    def cursor(self) -> _DbapiCursor: ...


class SqlEventStreamStore:
    """SQLAlchemy 2.0 Core persistence backing SqlEventTransport & NATS event_outbox."""

    def __init__(self, database_url: str) -> None:
        self._url = database_url
        is_sqlite = database_url.startswith("sqlite:")
        is_mem = ":memory:" in database_url
        kwargs: dict[str, Any] = {"future": True}
        if is_sqlite and is_mem:
            kwargs["poolclass"] = StaticPool
            kwargs["connect_args"] = {"check_same_thread": False}
        self._engine: Engine = sa.create_engine(database_url, **kwargs)

        @sa.event.listens_for(self._engine, "handle_error")
        def _translate_db_error(ctx: sa.ExceptionContext) -> BaseException | None:
            sa_exc = ctx.sqlalchemy_exception
            if isinstance(sa_exc, IntegrityError):
                return None
            return StorageError(f"Event stream storage operation failed: {sa_exc}")

        if is_sqlite:

            @sa.event.listens_for(self._engine, "connect")
            def _on_connect(dbapi_conn: _DbapiConnection, _rec: object) -> None:
                cur = dbapi_conn.cursor()
                try:
                    cur.execute("PRAGMA busy_timeout = 5000")
                    cur.execute("PRAGMA journal_mode = WAL")
                    cur.execute("PRAGMA synchronous = FULL")
                    cur.execute("PRAGMA trusted_schema = OFF")
                finally:
                    cur.close()

        transport_metadata.create_all(self._engine)

    @classmethod
    def from_data_dir(cls, data_dir: pathlib.Path) -> SqlEventStreamStore:
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return cls(f"sqlite:///{data_dir / 'events.sqlite'}")

    def append_event(self, event: EventEnvelope) -> PublishReceipt:
        raw = serialize_envelope(event)
        try:
            with self._engine.begin() as conn:
                res = conn.execute(
                    sa.insert(event_stream_table).values(
                        event_id=event.event_id,
                        dedupe_key=event.dedupe_key,
                        topic=event.topic,
                        envelope_json=raw,
                        created_at_ns=event.occurred_at_ns,
                    )
                )
                seq = int(res.inserted_primary_key[0]) if res.inserted_primary_key else None
            return PublishReceipt(event_id=event.event_id, duplicate=False, sequence=seq)
        except IntegrityError:
            with self._engine.connect() as conn:
                existing = conn.execute(
                    sa.select(event_stream_table.c.event_id, event_stream_table.c.seq).where(
                        sa.or_(
                            event_stream_table.c.event_id == event.event_id,
                            event_stream_table.c.dedupe_key == event.dedupe_key
                            if event.dedupe_key is not None
                            else sa.false(),
                        )
                    )
                ).first()
            return PublishReceipt(
                event_id=str(existing[0]) if existing else event.event_id,
                duplicate=True,
                sequence=int(existing[1]) if existing else None,
            )

    def fetch_pending(
        self,
        *,
        consumer_name: str,
        matcher: Callable[[str], bool],
        batch_size: int,
    ) -> tuple[int, list[EventEnvelope]]:
        """Return (max_scanned_seq, matched_envelopes) strictly after consumer's acked offset."""
        with self._engine.connect() as conn:
            row = conn.execute(
                sa.select(event_consumer_offsets_table.c.last_seq).where(
                    event_consumer_offsets_table.c.consumer_name == consumer_name
                )
            ).first()
            last_seq = int(row[0]) if row is not None else 0
            scan_limit = max(batch_size * 4, 64)
            rows = conn.execute(
                sa.select(
                    event_stream_table.c.seq,
                    event_stream_table.c.topic,
                    event_stream_table.c.envelope_json,
                )
                .where(event_stream_table.c.seq > last_seq)
                .order_by(event_stream_table.c.seq.asc())
                .limit(scan_limit)
            ).all()

        matched: list[EventEnvelope] = []
        max_seq = last_seq
        for seq_val, topic_val, env_json in rows:
            seq_int = int(seq_val)
            if matcher(str(topic_val)):
                matched.append(deserialize_envelope(str(env_json)))
                max_seq = seq_int
                if len(matched) >= batch_size:
                    break
            elif not matched:
                # Safe to skip non-matching prefix so consumer never stalls on unrelated topics.
                max_seq = seq_int
        return max_seq, matched

    def ack_offset(self, consumer_name: str, last_seq: int) -> None:
        with self._engine.begin() as conn:
            updated = conn.execute(
                sa.update(event_consumer_offsets_table)
                .where(
                    event_consumer_offsets_table.c.consumer_name == consumer_name,
                    event_consumer_offsets_table.c.last_seq < last_seq,
                )
                .values(last_seq=last_seq)
            )
            if updated.rowcount == 0:
                exists = conn.execute(
                    sa.select(event_consumer_offsets_table.c.consumer_name).where(
                        event_consumer_offsets_table.c.consumer_name == consumer_name
                    )
                ).first()
                if exists is None:
                    conn.execute(
                        sa.insert(event_consumer_offsets_table).values(
                            consumer_name=consumer_name, last_seq=last_seq
                        )
                    )

    def enqueue_outbox(self, event: EventEnvelope) -> bool:
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    sa.insert(event_outbox_table).values(
                        event_id=event.event_id,
                        envelope_json=serialize_envelope(event),
                        dispatched_at_ns=None,
                    )
                )
        except IntegrityError:
            return False
        else:
            return True

    def list_pending_outbox(self, *, limit: int = 50) -> list[tuple[int, EventEnvelope]]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                sa.select(event_outbox_table.c.outbox_seq, event_outbox_table.c.envelope_json)
                .where(event_outbox_table.c.dispatched_at_ns.is_(None))
                .order_by(event_outbox_table.c.outbox_seq.asc())
                .limit(limit)
            ).all()
        return [(int(seq), deserialize_envelope(str(raw))) for seq, raw in rows]

    def mark_outbox_dispatched(self, seqs: Sequence[int], *, dispatched_at_ns: int) -> None:
        if not seqs:
            return
        with self._engine.begin() as conn:
            conn.execute(
                sa.update(event_outbox_table)
                .where(event_outbox_table.c.outbox_seq.in_(list(seqs)))
                .values(dispatched_at_ns=dispatched_at_ns)
            )

    def close(self) -> None:
        self._engine.dispose()
