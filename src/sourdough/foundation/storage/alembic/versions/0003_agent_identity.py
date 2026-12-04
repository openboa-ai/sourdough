"""Migrate agents table to canonical 4-field identity (name, role, avatar_type, avatar_color).

Revision ID: 0003_agent_identity
Revises: 0002_usage_peak_context
Create Date: 2026-12-04
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_agent_identity"
down_revision = "0002_usage_peak_context"
branch_labels = None
depends_on = None

# Deterministic Tier-1 maximal-spread fallback sequence for in-place DB upgrades (15 distinct
# silhouette families x distinct hue families, zero cross-tier imports).
_BACKFILL_AVATARS: tuple[tuple[str, str], ...] = (
    ("kai-top", "slate.300"),
    ("sol-bottom", "blue.300"),
    ("wide-oval-top", "indigo.300"),
    ("low-dome-bottom", "violet.300"),
    ("round-triangle-bottom", "purple.400"),
    ("tall-capsule-top", "magenta.300"),
    ("round-diamond-left", "rose.300"),
    ("wide-base-top", "red.400"),
    ("wide-crown-top", "terracotta.300"),
    ("tilted-oval-top", "orange.400"),
    ("drop-bottom", "earth.300"),
    ("round-star-right", "ochre.300"),
    ("bean-top", "yellow.300"),
    ("round-pentagon-bottom", "lime.300"),
    ("round-heart-right", "teal.300"),
)

_FOUNDING_ROLES: dict[str, str] = {
    "ceo": "Executive Lead",
    "finance": "Finance & Accounting",
}


def _dedupe_active_name(base: str, used_lower: set[str]) -> str:
    clean = base.strip() or "Employee"
    if clean.lower() not in used_lower:
        used_lower.add(clean.lower())
        return clean
    idx = 2
    while f"{clean} {idx}".lower() in used_lower:
        idx += 1
    candidate = f"{clean} {idx}"
    used_lower.add(candidate.lower())
    return candidate


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("agents")}

    with op.batch_alter_table("agents") as batch_op:
        if "name" not in cols:
            batch_op.add_column(sa.Column("name", sa.Text, nullable=False, server_default=""))
        if "role" not in cols:
            batch_op.add_column(sa.Column("role", sa.Text, nullable=False, server_default=""))
        if "avatar_type" not in cols:
            batch_op.add_column(
                sa.Column("avatar_type", sa.Text, nullable=False, server_default="")
            )
        if "avatar_color" not in cols:
            batch_op.add_column(
                sa.Column("avatar_color", sa.Text, nullable=False, server_default="")
            )

    has_legacy = "display_name" in cols
    select_col = "display_name" if has_legacy else "name"
    rows = (
        bind.execute(
            sa.text(
                f"SELECT agent_id, {select_col} AS src_name, name, role, avatar_type, "
                "avatar_color, status FROM agents ORDER BY created_at_ns ASC, agent_id ASC"
            )
        )
        .mappings()
        .all()
    )

    used_active_lower: set[str] = set()
    for idx, row in enumerate(rows):
        aid = str(row["agent_id"])
        raw_name = str(row["name"] or row["src_name"] or aid).strip() or aid
        if str(row["status"]) == "active":
            final_name = _dedupe_active_name(raw_name, used_active_lower)
        else:
            final_name = raw_name
        final_role = str(row["role"] or "").strip() or _FOUNDING_ROLES.get(aid, "")
        av_type = str(row["avatar_type"] or "").strip()
        av_color = str(row["avatar_color"] or "").strip()
        if not av_type or not av_color:
            av_type, av_color = _BACKFILL_AVATARS[idx % len(_BACKFILL_AVATARS)]
        bind.execute(
            sa.text(
                "UPDATE agents SET name = :name, role = :role, "
                "avatar_type = :av_type, avatar_color = :av_color "
                "WHERE agent_id = :aid"
            ),
            {
                "name": final_name,
                "role": final_role,
                "av_type": av_type,
                "av_color": av_color,
                "aid": aid,
            },
        )

    if has_legacy:
        with op.batch_alter_table("agents") as batch_op:
            batch_op.drop_column("display_name")

    op.execute(
        sa.text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_agents_active_name_lower "
            "ON agents (LOWER(name)) WHERE status = 'active'"
        )
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    op.execute(sa.text("DROP INDEX IF EXISTS uq_agents_active_name_lower"))

    cols = {c["name"] for c in inspector.get_columns("agents")}
    if "display_name" not in cols:
        with op.batch_alter_table("agents") as batch_op:
            batch_op.add_column(
                sa.Column("display_name", sa.Text, nullable=False, server_default="")
            )
    if "name" in cols:
        bind.execute(sa.text("UPDATE agents SET display_name = name"))
    with op.batch_alter_table("agents") as batch_op:
        for col in ("name", "role", "avatar_type", "avatar_color"):
            if col in cols:
                batch_op.drop_column(col)
