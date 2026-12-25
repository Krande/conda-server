"""channels: how long a mirror keeps what it fetched

Revision ID: e5b13c7a9d42
Revises: c2f86d0b71e9
Create Date: 2026-12-25 10:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5b13c7a9d42"
down_revision: str | None = "c2f86d0b71e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("channels") as batch_op:
        batch_op.add_column(sa.Column("mirror_retention_days", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("channels") as batch_op:
        batch_op.drop_column("mirror_retention_days")
