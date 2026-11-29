"""Trading domain canonical v1 SQLite schema-pack descriptor and table ownership registry."""

from __future__ import annotations

from pathlib import Path

from ..storage.contracts import SchemaPackDescriptor

_TRADING_SCHEMA_DIR = Path(__file__).resolve().parent / "schema" / "v1"

TRADING_SEPARATE_DB_MODULES: frozenset[str] = frozenset(
    {
        "trading/venue.py",
        "trading/market_worker.py",
        "trading/nautilus_paper.py",
    }
)

TRADING_TABLE_OWNERS: dict[str, frozenset[str]] = {
    # Canonical opt-in Trading domain tables (company store)
    "execution_environment_binding": frozenset(
        {"trading/accounts.py", "trading/migration.py"}
    ),
    "trading_book_order": frozenset({"trading/ledger.py"}),
    "trading_book_fill": frozenset({"trading/ledger.py"}),
    "trading_book_position": frozenset({"trading/ledger.py"}),
    "trading_book_valuation": frozenset({"trading/ledger.py", "trading/valuation.py"}),
    "venue_qualification_receipt": frozenset({"trading/accounts.py"}),
    "environment_promotion_record": frozenset({"trading/accounts.py"}),
    "trading_live_migration_record": frozenset({"trading/migration.py"}),
    "trading_operating_window": frozenset({"trading/window.py"}),
    "trading_statement": frozenset({"trading/statement_store.py"}),
    "trading_funding_settlement": frozenset({"trading/funding.py"}),
    "trading_fee_delivery": frozenset({"trading/fee_bridge.py"}),
    "trading_pit_catalog_manifest": frozenset({"trading/strategy_comparison.py"}),
    "trading_strategy_release": frozenset({"trading/strategy_comparison.py"}),
    "trading_challenger_trial": frozenset({"trading/strategy_comparison.py"}),
    "trading_strategy_deployment": frozenset({"trading/strategy_comparison.py"}),
    # Separate venue / market / paper sandbox SQLite databases (outside company store)
    "replay_decision_cut": frozenset({"trading/nautilus_paper.py"}),
    "venue_account": frozenset({"trading/venue.py"}),
    "venue_execution": frozenset({"trading/venue.py"}),
    "venue_fee_policy": frozenset({"trading/venue.py"}),
    "venue_fill_fee": frozenset({"trading/venue.py"}),
    "spot_instrument_terms": frozenset(
        {
            "trading/venue.py",
            "trading/nautilus_paper.py",
            "trading/market_worker.py",
        }
    ),
    "market_scope": frozenset({"trading/market_worker.py"}),
    "market_trade": frozenset({"trading/market_worker.py"}),
    "sandbox_identity": frozenset({"trading/nautilus_paper.py"}),
    "sandbox_config": frozenset({"trading/nautilus_paper.py"}),
    "sandbox_activation": frozenset({"trading/nautilus_paper.py"}),
    "sandbox_quote": frozenset({"trading/nautilus_paper.py"}),
    "sandbox_order": frozenset({"trading/nautilus_paper.py"}),
    "sandbox_fill_observation": frozenset({"trading/nautilus_paper.py"}),
    "sandbox_fill_time": frozenset({"trading/nautilus_paper.py"}),
    "sandbox_cancellation": frozenset({"trading/nautilus_paper.py"}),
    "sandbox_account_observation": frozenset({"trading/nautilus_paper.py"}),
}


def load_trading_v1_schema_pack() -> SchemaPackDescriptor:
    """Return the canonical v1 schema-pack descriptor for the Trading domain."""
    return SchemaPackDescriptor(
        domain="trading",
        schema_dir=_TRADING_SCHEMA_DIR,
        aliases=("paper",),
    )


__all__ = [
    "TRADING_SEPARATE_DB_MODULES",
    "TRADING_TABLE_OWNERS",
    "load_trading_v1_schema_pack",
]
