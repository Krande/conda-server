"""tell package versions apart by file name

One build can be there both as .conda and as .tar.bz2, which are two files
with two rows. The old constraint allowed one row per version, build and
subdir, although storage and the index go by file name.

Of rows that name the same file of the same package, one is kept: the one
whose version and build are those of the file name, else the latest. The
rows are a copy of the index, so a reindex corrects what is left.

Postgres locks the table for the time it takes to build the new index.

Revision ID: e7b4a9d2c613
Revises: c2f86d0b71e9
Create Date: 2026-12-25 09:00:00.000000

"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from alembic import context, op

revision: str = "e7b4a9d2c613"
down_revision: str | None = "c2f86d0b71e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.package_version_file")

TABLE = "package_versions"
OLD = ("uq_packageversion_unique", ["package_id", "version", "build", "subdir"])
NEW = ("uq_package_version_file", ["package_id", "subdir", "filename"])


def _named(row: str) -> str:
    """1 if the row's version and build are those of its file name, else 0."""
    return (
        f"CASE WHEN substr({row}.filename,"
        f" length({row}.filename) - length({row}.version || {row}.build) - 7)"
        f" = '-' || {row}.version || '-' || {row}.build || '.conda'"
        f" OR substr({row}.filename,"
        f" length({row}.filename) - length({row}.version || {row}.build) - 9)"
        f" = '-' || {row}.version || '-' || {row}.build || '.tar.bz2'"
        " THEN 1 ELSE 0 END"
    )


def _remove_duplicates() -> None:
    sql = (
        f"DELETE FROM {TABLE} WHERE EXISTS (SELECT 1 FROM {TABLE} AS other"
        f" WHERE other.package_id = {TABLE}.package_id"
        f" AND other.subdir = {TABLE}.subdir AND other.filename = {TABLE}.filename"
        f" AND ({_named('other')} > {_named(TABLE)}"
        f" OR {_named('other')} = {_named(TABLE)} AND other.id > {TABLE}.id))"
    )
    if context.is_offline_mode():
        op.execute(sql)
    elif count := op.get_bind().exec_driver_sql(sql).rowcount:
        log.warning("%s: deleted %d row(s) for a file that has another", TABLE, count)


def upgrade() -> None:
    if op.get_context().dialect.name == "sqlite":
        # The delete opens the transaction, which the table is rebuilt in.
        _remove_duplicates()
        with op.batch_alter_table(TABLE) as batch_op:
            batch_op.drop_constraint(OLD[0], type_="unique")
            batch_op.create_unique_constraint(*NEW)
        return
    # The lock comes first, so that no duplicate is written after the delete.
    op.drop_constraint(OLD[0], TABLE, type_="unique")
    _remove_duplicates()
    op.create_unique_constraint(NEW[0], TABLE, NEW[1])


def downgrade() -> None:
    if not context.is_offline_mode():
        _refuse_two_formats()
    with op.batch_alter_table(TABLE) as batch_op:
        batch_op.drop_constraint(NEW[0], type_="unique")
        batch_op.create_unique_constraint(*OLD)


def _refuse_two_formats() -> None:
    """Stop before any change if the old constraint can't hold the rows."""
    columns = ", ".join(OLD[1])
    clashes = (
        op.get_bind()
        .exec_driver_sql(
            "SELECT channels.name, clash.subdir, clash.filename FROM"
            f" (SELECT package_id, subdir, min(filename) AS filename FROM {TABLE}"
            f" GROUP BY {columns} HAVING count(*) > 1) AS clash"
            " JOIN packages ON packages.id = clash.package_id"
            " JOIN channels ON channels.id = packages.channel_id"
            " ORDER BY channels.name, clash.subdir, clash.filename"
        )
        .fetchall()
    )
    if clashes:
        some = ", ".join("/".join(row) for row in clashes[:5])
        raise RuntimeError(
            f"cannot downgrade: {len(clashes)} build(s) have more than one file, which the"
            f" older schema has no room for. Delete one file of each first: {some}"
            + (", ..." if len(clashes) > 5 else "")
        )
