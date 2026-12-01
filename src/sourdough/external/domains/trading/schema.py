"""Declarative STRICT SQLite schema pack for the pure Trading Domain plugin."""

from __future__ import annotations

TRADING_SCHEMA_PACK: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS trading_book (
        book_id         TEXT PRIMARY KEY,
        company_id      TEXT NOT NULL,
        name            TEXT NOT NULL,
        environment     TEXT NOT NULL CHECK (environment IN ('sandbox', 'external_test', 'live')),
        currency        TEXT NOT NULL DEFAULT 'USD',
        cash_minor      INTEGER NOT NULL DEFAULT 0,
        status          TEXT NOT NULL CHECK (status IN ('open', 'closed')) DEFAULT 'open',
        created_by      TEXT NOT NULL,
        created_at_ns   INTEGER NOT NULL,
        updated_at_ns   INTEGER NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS trading_order (
        order_id          TEXT PRIMARY KEY,
        company_id        TEXT NOT NULL,
        book_id           TEXT NOT NULL REFERENCES trading_book(book_id),
        instrument_id     TEXT NOT NULL,
        side              TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
        quantity          INTEGER NOT NULL CHECK (quantity > 0),
        limit_price_minor INTEGER,
        status            TEXT NOT NULL CHECK (status IN ('prepared', 'filled', 'rejected', 'cancelled')),
        idempotency_key   TEXT NOT NULL,
        external_ref      TEXT,
        submitted_by      TEXT NOT NULL,
        created_at_ns     INTEGER NOT NULL,
        updated_at_ns     INTEGER NOT NULL,
        UNIQUE (company_id, idempotency_key)
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS trading_fill (
        fill_id                   TEXT PRIMARY KEY,
        company_id                TEXT NOT NULL,
        book_id                   TEXT NOT NULL REFERENCES trading_book(book_id),
        order_id                  TEXT NOT NULL REFERENCES trading_order(order_id),
        instrument_id             TEXT NOT NULL,
        side                      TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
        quantity                  INTEGER NOT NULL DEFAULT 0 CHECK (quantity >= 0),
        quantity_scaled           INTEGER NOT NULL CHECK (quantity_scaled > 0),
        quantity_scale            INTEGER NOT NULL DEFAULT 100000000 CHECK (quantity_scale > 0),
        fill_price_minor          INTEGER NOT NULL CHECK (fill_price_minor > 0),
        notional_minor            INTEGER NOT NULL CHECK (notional_minor > 0),
        fee_minor                 INTEGER NOT NULL DEFAULT 0 CHECK (fee_minor >= 0),
        currency                  TEXT NOT NULL DEFAULT 'USD',
        commission_breakdown_json TEXT NOT NULL DEFAULT '[]',
        filled_at_ns              INTEGER NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS trading_position (
        company_id          TEXT NOT NULL,
        book_id             TEXT NOT NULL REFERENCES trading_book(book_id),
        instrument_id       TEXT NOT NULL,
        net_quantity        INTEGER NOT NULL DEFAULT 0,
        net_quantity_scaled INTEGER NOT NULL DEFAULT 0,
        quantity_scale      INTEGER NOT NULL DEFAULT 100000000 CHECK (quantity_scale > 0),
        avg_cost_minor      INTEGER NOT NULL DEFAULT 0,
        cost_basis_minor    INTEGER NOT NULL DEFAULT 0,
        updated_at_ns       INTEGER NOT NULL,
        PRIMARY KEY (company_id, book_id, instrument_id)
    ) STRICT
    """,
)

TRADING_TABLE_OWNERS: dict[str, frozenset[str]] = {
    "trading_book": frozenset({"external/domains/trading/plugin.py"}),
    "trading_order": frozenset({"external/domains/trading/plugin.py"}),
    "trading_fill": frozenset({"external/domains/trading/plugin.py"}),
    "trading_position": frozenset({"external/domains/trading/plugin.py"}),
}

__all__ = ["TRADING_SCHEMA_PACK", "TRADING_TABLE_OWNERS"]
