"""Programmatic Alembic migration runner for SQLite and PostgreSQL StateStore."""

from __future__ import annotations

import pathlib

from alembic import command
from alembic.config import Config
from sqlalchemy.engine import Connection

ALEMBIC_DIR = pathlib.Path(__file__).resolve().parent / "alembic"


def build_alembic_config(database_url: str) -> Config:
    """Create an Alembic Config pointing at the packaged storage/alembic directory."""
    cfg = Config()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def upgrade_to_head(database_url: str, *, connection: Connection | None = None) -> None:
    """Apply all versioned Alembic migrations up to head."""
    cfg = build_alembic_config(database_url)
    if connection is not None:
        cfg.attributes["connection"] = connection
    command.upgrade(cfg, "head")
