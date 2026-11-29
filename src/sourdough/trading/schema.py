"""Trading domain canonical v1 SQLite schema-pack descriptor."""

from __future__ import annotations

from pathlib import Path

from ..contracts import SchemaPackDescriptor

_TRADING_SCHEMA_DIR = (
    Path(__file__).resolve().parent.parent / "storage" / "schema" / "v1" / "trading"
)


def load_trading_v1_schema_pack() -> SchemaPackDescriptor:
    """Return the canonical v1 schema-pack descriptor for the Trading domain."""
    return SchemaPackDescriptor(
        domain="trading",
        schema_dir=_TRADING_SCHEMA_DIR,
        aliases=("paper",),
    )


__all__ = ["load_trading_v1_schema_pack"]
