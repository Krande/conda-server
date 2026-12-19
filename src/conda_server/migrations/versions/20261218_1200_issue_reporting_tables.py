"""issue reporting: app settings, failure fingerprints, post outcomes

Revision ID: 6d1f0c9a2e57
Revises: 3b9e7d2a6c41
Create Date: 2026-12-18 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6d1f0c9a2e57"
down_revision: str | None = "3b9e7d2a6c41"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.JSON(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("key"),
    )

    op.create_table(
        "failure_fingerprints",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("fingerprint", sa.String(length=32), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("where", sa.String(length=255), nullable=False),
        sa.Column("error_type", sa.String(length=255), nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False),
        sa.Column("total_count", sa.Integer(), nullable=False),
        sa.Column("unreported_count", sa.Integer(), nullable=False),
        sa.Column("last_message", sa.Text(), nullable=True),
        sa.Column("last_traceback", sa.Text(), nullable=True),
        sa.Column("issue_number", sa.Integer(), nullable=True),
        sa.Column("issue_url", sa.String(length=512), nullable=True),
        sa.Column("issue_target", sa.String(length=512), nullable=True),
        sa.Column("last_posted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_until", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_failure_fingerprints_fingerprint",
        "failure_fingerprints",
        ["fingerprint"],
        unique=True,
    )

    op.create_table(
        "issue_report_posts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("fingerprint", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("issue_number", sa.Integer(), nullable=True),
        sa.Column("issue_url", sa.String(length=512), nullable=True),
        sa.Column("error", sa.String(length=2048), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_issue_report_posts_fingerprint", "issue_report_posts", ["fingerprint"])
    op.create_index("ix_issue_report_posts_outcome", "issue_report_posts", ["outcome"])
    op.create_index("ix_issue_report_posts_created_at", "issue_report_posts", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_issue_report_posts_created_at", table_name="issue_report_posts")
    op.drop_index("ix_issue_report_posts_outcome", table_name="issue_report_posts")
    op.drop_index("ix_issue_report_posts_fingerprint", table_name="issue_report_posts")
    op.drop_table("issue_report_posts")
    op.drop_index("ix_failure_fingerprints_fingerprint", table_name="failure_fingerprints")
    op.drop_table("failure_fingerprints")
    op.drop_table("app_settings")
