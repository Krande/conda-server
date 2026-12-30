"""The migration that lets a build have a row for each of its formats."""

from __future__ import annotations

import contextlib
import logging
import sqlite3

import pytest
from alembic import command
from sqlalchemy.exc import OperationalError

from .test_foreign_keys import (  # noqa: F401 - fixture
    _dump,
    _execute,
    _orphans,
    migrated,
)

BEFORE = "e5b13c7a9d42"
AFTER = "e7b4a9d2c613"
CONDA = "pkg-a-1.0-h0.conda"
BZ2 = "pkg-a-1.0-h0.tar.bz2"


def _add_version(path, id_: int, filename: str, version: str = "1.0", build: str = "h0", **more):
    row = {
        "id": id_,
        "package_id": 1,
        "version": version,
        "build": build,
        "build_number": 0,
        "subdir": "noarch",
        "filename": filename,
        "depends": "[]",
        "constrains": "[]",
        "info": "{}",
        **more,
    }
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        marks = ", ".join("?" * len(row))
        db.execute(
            f"INSERT INTO package_versions ({', '.join(row)}) VALUES ({marks})",
            list(row.values()),
        )


def _shape(path) -> dict[str, list]:
    """Everything about the table except its unique constraint."""
    with contextlib.closing(sqlite3.connect(path)) as db:
        indexes = db.execute(
            "SELECT name, sql FROM sqlite_master"
            " WHERE tbl_name = 'package_versions' AND type = 'index' AND sql IS NOT NULL"
        ).fetchall()
        return {
            "columns": db.execute("PRAGMA table_info(package_versions)").fetchall(),
            "foreign keys": db.execute("PRAGMA foreign_key_list(package_versions)").fetchall(),
            "indexes": sorted((name, " ".join(sql.split())) for name, sql in indexes),
        }


def _unique(path) -> list[list[str]]:
    with contextlib.closing(sqlite3.connect(path)) as db:
        return [
            [column for _, _, column in db.execute(f"PRAGMA index_info({index[1]})")]
            for index in db.execute("PRAGMA index_list(package_versions)")
            if index[3] == "u"
        ]


def _revision(path) -> str:
    with contextlib.closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT version_num FROM alembic_version").fetchone()[0]


@pytest.fixture
def seeded(migrated):  # noqa: F811
    """A database at the revision before, with one version, all columns set."""
    path, config = migrated
    command.upgrade(config, BEFORE)
    _execute(
        path,
        "INSERT INTO channels (id, name, private, storage_prefix, mirror_cache_seconds,"
        " mirror_retention_days) VALUES (1, 'one', 0, 'one', 900, 30)",
        "INSERT INTO packages (id, channel_id, name) VALUES (1, 1, 'pkg-a'), (2, 1, 'pkg-b')",
    )
    texts = [
        "sha256",
        "md5",
        "imported_from",
        "doc_url",
        "home",
        "dev_url",
        "summary",
        "description",
    ]
    times = dict.fromkeys(("package_timestamp", "about_fetched_at"), "2026-01-02 03:04:05.000000")
    _add_version(path, 7, CONDA, size=2**40, **times, **{c: f"some {c}" for c in texts})
    return path, config


def test_everything_but_the_constraint_survives(seeded):
    path, config = seeded
    _add_version(path, 9, "pkg-a-1.1-h0.conda", version="1.1")
    shape, rows = _shape(path), _dump(path)
    assert None not in rows["package_versions"][0]
    assert len(shape["indexes"]) == 5
    assert any("WHERE about_fetched_at IS NULL" in sql for _, sql in shape["indexes"])
    assert _unique(path) == [["package_id", "version", "build", "subdir"]]

    command.upgrade(config, AFTER)
    assert _unique(path) == [["package_id", "subdir", "filename"]]
    assert (_shape(path), _dump(path), _orphans(path)) == (shape, rows, [])

    # Both formats fit now, the same file twice still doesn't.
    _add_version(path, 10, BZ2)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _add_version(path, 11, BZ2, version="2.0")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        _add_version(path, 11, "pkg-c-1.0-h0.conda", package_id=99)
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        # The default of created_at is still there, and so is the cascade.
        assert db.execute("SELECT created_at FROM package_versions WHERE id = 10").fetchone()[0]
        db.execute("DELETE FROM packages WHERE id = 1")
        assert db.execute("SELECT count(*) FROM package_versions").fetchone() == (0,)


def test_the_downgrade_restores_the_old_constraint(seeded):
    path, config = seeded
    shape, rows = _shape(path), _dump(path)
    command.upgrade(config, AFTER)
    command.downgrade(config, BEFORE)
    assert _unique(path) == [["package_id", "version", "build", "subdir"]]
    assert (_shape(path), _dump(path), _orphans(path)) == (shape, rows, [])


def test_the_downgrade_refuses_two_formats_of_a_build(seeded):
    path, config = seeded
    command.upgrade(config, AFTER)
    _add_version(path, 8, BZ2)
    shape, rows = _shape(path), _dump(path)
    with pytest.raises(RuntimeError, match=rf"1 build\(s\).*one/noarch/{CONDA}"):
        command.downgrade(config, BEFORE)
    assert _revision(path) == AFTER
    assert (_shape(path), _dump(path)) == (shape, rows)

    _execute(path, "DELETE FROM package_versions WHERE id = 8")
    command.downgrade(config, BEFORE)
    assert _revision(path) == BEFORE


def _add_clashes(path) -> None:
    """Rows that name one file twice, which the old constraint allowed."""
    # Kept: 7, which the file name describes, although 20 is later.
    _add_version(path, 20, CONDA, version="0.9")
    # Kept: 22, which the file name describes.
    _add_version(path, 21, "pkg-a-3.0-h1.tar.bz2", version="3.0", build="h0")
    _add_version(path, 22, "pkg-a-3.0-h1.tar.bz2", version="3.0", build="h1")
    # Kept: 32, the latest, as the file name describes none of them.
    for id_, version in ((30, "1"), (31, "2"), (32, "3")):
        _add_version(path, id_, "pkg-a-4.0-h0.conda", version=version)
    # No clash: another subdir, another package.
    _add_version(path, 40, CONDA, subdir="linux-64")
    _add_version(path, 41, CONDA, package_id=2)


def test_of_rows_for_one_file_the_one_it_describes_is_kept(seeded, caplog):
    path, config = seeded
    _add_clashes(path)
    before = {row[0]: row for row in _dump(path)["package_versions"]}
    with caplog.at_level(logging.WARNING, logger="alembic.package_version_file"):
        command.upgrade(config, AFTER)
    kept = _dump(path)["package_versions"]
    assert kept == [before[id_] for id_ in (7, 22, 32, 40, 41)]
    assert [r.getMessage() for r in caplog.records if r.name == "alembic.package_version_file"] == [
        "package_versions: deleted 4 row(s) for a file that has another"
    ]


def test_an_upgrade_that_fails_changes_nothing(seeded):
    path, config = seeded
    _add_clashes(path)
    # In the way of the table that the rebuild fills.
    _execute(path, "CREATE TABLE _alembic_tmp_package_versions (id INTEGER)")
    shape, rows = _shape(path), _dump(path)
    with pytest.raises(OperationalError, match="already exists"):
        command.upgrade(config, AFTER)
    assert _revision(path) == BEFORE
    assert (_shape(path), _dump(path)) == (shape, rows)

    _execute(path, "DROP TABLE _alembic_tmp_package_versions")
    command.upgrade(config, AFTER)
    assert _revision(path) == AFTER
