"""remove rows whose parent is gone from SQLite databases

SQLite only applies ON DELETE rules on connections that ask for it, and
the server's did not, so rows could outlive the channel, package or user
they refer to. This applies the rules once to what is left behind.
Postgres has always enforced them.

Only a row that refers to a missing parent is touched. SQLite can give the
id of a deleted row to a later one, and a leftover row that refers to such
an id has a parent again: it cannot be told from a genuine one and stays.

Revision ID: c2f86d0b71e9
Revises: a4c7e1f08b35
Create Date: 2026-12-24 09:00:00.000000

"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from alembic import context, op

revision: str = "c2f86d0b71e9"
down_revision: str | None = "a4c7e1f08b35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.orphans")

# (table, column, parent table). Packages come before their versions, so
# that the versions of a package removed here go too.
CASCADE = (
    ("api_keys", "user_id", "users"),
    ("channel_members", "channel_id", "channels"),
    ("channel_members", "user_id", "users"),
    ("import_jobs", "channel_id", "channels"),
    ("maintenance_jobs", "channel_id", "channels"),
    ("packages", "channel_id", "channels"),
    ("package_versions", "package_id", "packages"),
)
SET_NULL = (
    ("audit_log", "actor_id", "users"),
    ("import_jobs", "user_id", "users"),
    ("maintenance_jobs", "user_id", "users"),
)


def _apply(statement: str, table: str, column: str, parent: str) -> int:
    """Run ``statement`` on the rows whose parent is missing; how many there were."""
    sql = (
        f"{statement} WHERE {column} IS NOT NULL"
        f" AND NOT EXISTS (SELECT 1 FROM {parent} WHERE {parent}.id = {table}.{column})"
    )
    if context.is_offline_mode():
        op.execute(sql)
        return 0
    return op.get_bind().exec_driver_sql(sql).rowcount


def upgrade() -> None:
    if op.get_context().dialect.name != "sqlite":
        return
    for table, column, parent in CASCADE:
        if count := _apply(f"DELETE FROM {table}", table, column, parent):
            log.warning("%s: deleted %d row(s) whose %s refers to nothing", table, count, column)
    for table, column, parent in SET_NULL:
        if count := _apply(f"UPDATE {table} SET {column} = NULL", table, column, parent):
            log.warning("%s: cleared %s in %d row(s)", table, column, count)


def downgrade() -> None:
    """Nothing to undo: the rows referred to nothing."""
