"""channel storage wipes: prefixes of deleted channels still being cleared

Revision ID: a4c7e1f08b35
Revises: 6d1f0c9a2e57
Create Date: 2026-12-23 09:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4c7e1f08b35"
down_revision: str | None = "6d1f0c9a2e57"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "channel_storage_wipes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("channel_name", sa.String(length=128), nullable=False),
        sa.Column("storage_prefix", sa.String(length=512), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("channel_storage_wipes")
