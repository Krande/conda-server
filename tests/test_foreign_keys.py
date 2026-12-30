"""Rows go with their parent on SQLite, as they do on Postgres.

SQLite ignores ON DELETE rules unless each connection turns enforcement
on, and it gives the id of a deleted row to a later one, so a row that
outlives its parent ends up belonging to somebody else.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from types import SimpleNamespace

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from typer.testing import CliRunner

from conda_server import cleanup, cli, import_job
from conda_server import storage as storage_module
from conda_server.api import channels as channels_api
from conda_server.config import StorageSettings, reset_settings
from conda_server.db import Base, dispose_engine, get_engine, get_sessionmaker
from conda_server.indexer import IndexResult
from conda_server.metrics import REINDEX_RUNS
from conda_server.models import (
    ApiKey,
    AuditLog,
    Channel,
    ChannelMember,
    ImportJob,
    MaintenanceJob,
    Package,
    PackageVersion,
    User,
)
from conda_server.storage import build_storage
from tests.conftest import make_session_cookie

CLEANUP = "c2f86d0b71e9"
BEFORE_CLEANUP = "a4c7e1f08b35"


@pytest_asyncio.fixture
async def server_database(app, tmp_path, monkeypatch):
    """A SQLite file opened the way the server opens it: from its settings."""
    await dispose_engine()
    path = tmp_path / "db.sqlite"
    monkeypatch.setenv("CONDA_SERVER_DATABASE__URL", f"sqlite+aiosqlite:///{path}")
    reset_settings()
    async with get_engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield path
    finally:
        await dispose_engine()
        reset_settings()


@pytest.fixture
def local_storage(tmp_path):
    storage = build_storage(StorageSettings(backend="local", url=str(tmp_path / "objects")))
    storage_module.set_storage(storage)
    try:
        yield storage
    finally:
        storage_module.reset_storage()


@pytest.fixture
def reported(monkeypatch) -> list[BaseException]:
    """The exceptions handed to the failure reporter by background work."""
    seen: list[BaseException] = []
    for module in (channels_api, import_job, cleanup):
        monkeypatch.setattr(module, "report_exception", lambda exc, **_: seen.append(exc))
    return seen


def _version(package_id: int, filename: str = "pkg-a-1.0.0-h0.conda") -> PackageVersion:
    return PackageVersion(
        package_id=package_id,
        version=filename.split("-")[2],
        build="h0",
        subdir="linux-64",
        filename=filename,
    )


async def _seed(name: str = "one") -> SimpleNamespace:
    """A user, and a channel with one row in every table that refers to them."""
    async with get_sessionmaker()() as session:
        user = User(subject="adm", email="adm@x", username="adm", role="admin")
        channel = Channel(name=name, storage_prefix=name)
        session.add_all([user, channel])
        await session.flush()
        package = Package(channel_id=channel.id, name="pkg-a")
        session.add(package)
        await session.flush()
        imported = ImportJob(
            channel_id=channel.id, user_id=user.id, upstream_url="https://up.example"
        )
        maintained = MaintenanceJob(kind="about_backfill", channel_id=channel.id, user_id=user.id)
        session.add_all(
            [
                _version(package.id),
                ChannelMember(channel_id=channel.id, user_id=user.id, role="owner"),
                ApiKey(user_id=user.id, key_hash="hash"),
                AuditLog(actor_id=user.id, actor_email=user.email, action="channel.create"),
                imported,
                maintained,
            ]
        )
        await session.commit()
        return SimpleNamespace(
            user=user.id, channel=channel.id, imported=imported.id, maintained=maintained.id
        )


async def _count(model) -> int:
    async with get_sessionmaker()() as session:
        return await session.scalar(select(func.count()).select_from(model))


async def _delete_channel(name: str = "one") -> None:
    async with get_sessionmaker()() as session:
        await session.delete(
            (await session.execute(select(Channel).where(Channel.name == name))).scalar_one()
        )
        await session.commit()


# --- enforcement -------------------------------------------------------


async def test_every_pooled_connection_enforces_foreign_keys(server_database):
    engine = get_engine()
    async with engine.connect() as a, engine.connect() as b, engine.connect() as c:
        for conn in (a, b, c):
            assert await conn.scalar(text("PRAGMA foreign_keys")) == 1
            assert await conn.scalar(text("PRAGMA busy_timeout")) == 5000


async def test_the_busy_timeout_can_be_set_in_the_url(server_database, monkeypatch):
    await dispose_engine()
    monkeypatch.setenv(
        "CONDA_SERVER_DATABASE__URL", f"sqlite+aiosqlite:///{server_database}?timeout=20"
    )
    reset_settings()
    async with get_engine().connect() as conn:
        assert await conn.scalar(text("PRAGMA foreign_keys")) == 1
        assert await conn.scalar(text("PRAGMA busy_timeout")) == 20000


async def test_the_suite_runs_with_enforcement(app):
    async with get_sessionmaker()() as session:
        assert await session.scalar(text("PRAGMA foreign_keys")) == 1


async def test_a_row_without_its_parent_is_refused(server_database):
    async with get_sessionmaker()() as session:
        session.add(Package(channel_id=99, name="pkg-a"))
        with pytest.raises(IntegrityError):
            await session.commit()


def test_a_cli_command_enforces_foreign_keys(tmp_path, monkeypatch):
    seen = []

    async def _probe(session, name):
        seen.append(await session.scalar(text("PRAGMA foreign_keys")))
        raise cli.typer.Exit(code=1)

    monkeypatch.setenv("CONDA_SERVER_DATABASE__URL", f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setattr(cli, "_resolve_channel", _probe)
    monkeypatch.setattr(cli, "configure_logging", lambda *_, **__: None)
    reset_settings()
    try:
        CliRunner().invoke(cli.app, ["channel", "members", "one"])
    finally:
        reset_settings()
    assert seen == [1]


# --- deleting a parent -------------------------------------------------


async def test_deleting_a_channel_leaves_nothing_to_the_next_one(
    server_database, client, local_storage
):
    old = await _seed()
    cookies = {"session": make_session_cookie("adm")}
    resp = await client.delete("/api/channels/one", cookies=cookies)
    assert resp.status_code == 204, resp.text
    for model in (ImportJob, MaintenanceJob, ChannelMember, Package, PackageVersion):
        assert await _count(model) == 0, model.__tablename__

    resp = await client.post("/api/channels", json={"name": "two"}, cookies=cookies)
    assert resp.status_code == 201, resp.text
    async with get_sessionmaker()() as session:
        channel = (await session.execute(select(Channel))).scalar_one()
    # The premise: the id is used again.
    assert channel.id == old.channel
    for url in (f"import/jobs/{old.imported}", f"backfill-about/jobs/{old.maintained}"):
        assert (await client.get(f"/api/channels/two/{url}", cookies=cookies)).status_code == 404


async def test_deleting_a_user_follows_the_rule_of_each_table(server_database):
    seeded = await _seed()
    async with get_sessionmaker()() as session:
        await session.execute(delete(User).where(User.id == seeded.user))
        await session.commit()
    assert await _count(ApiKey) == 0
    assert await _count(ChannelMember) == 0
    async with get_sessionmaker()() as session:
        assert (await session.execute(select(AuditLog.actor_id, AuditLog.actor_email))).all() == [
            (None, "adm@x")
        ]
        for model in (ImportJob, MaintenanceJob):
            assert (await session.execute(select(model.user_id))).all() == [(None,)]


# --- work that is running when its channel goes ------------------------


class _DuringUpload:
    """Delegates to a real storage; runs ``action`` once, after the first upload."""

    def __init__(self, inner, action) -> None:
        self._inner = inner
        self._action = action

    def __getattr__(self, item):
        return getattr(self._inner, item)

    async def put_stream(self, *args, **kwargs):
        written = await self._inner.put_stream(*args, **kwargs)
        action, self._action = self._action, None
        if action is not None:
            await action()
        return written


class _Upstream:
    """Any file, as one chunk."""

    @contextlib.asynccontextmanager
    async def stream(self, method, url):
        async def _chunks(_size):
            yield b"archive"

        yield SimpleNamespace(status_code=200, aiter_bytes=_chunks)


async def _import_while(seeded, local_storage, monkeypatch, action) -> None:
    """Import two files, with ``action`` happening during the first."""

    def _index(path):
        return SimpleNamespace(
            name="pkg-b",
            version="1.0.0",
            build="h0",
            subdir="linux-64",
            build_number=0,
            timestamp=None,
        )

    monkeypatch.setattr(import_job.rattler.IndexJson, "from_package_archive", _index)
    monkeypatch.setattr(import_job, "_IMPORT_CONCURRENCY", 1)
    monkeypatch.setattr(import_job, "get_upstream_client", _Upstream)
    storage_module.set_storage(_DuringUpload(local_storage, action))
    suffixes = ("conda", "tar.bz2")
    await import_job._run_import_job(
        job_id=seeded.imported,
        channel_id=seeded.channel,
        channel_name="one",
        user_email="adm@x",
        upstream_url="https://up.example",
        items=[("linux-64", f"pkg-b-1.0.0-h0.{suffix}") for suffix in suffixes],
    )


async def test_an_import_ends_quietly_when_its_channel_is_deleted(
    server_database, local_storage, reported, monkeypatch
):
    await _import_while(await _seed(), local_storage, monkeypatch, _delete_channel)
    assert reported == []
    for model in (Package, PackageVersion, ImportJob):
        assert await _count(model) == 0, model.__tablename__


async def test_an_import_does_not_continue_in_a_channel_with_the_same_id(
    server_database, local_storage, reported, monkeypatch
):
    seeded = await _seed()

    async def _replace():
        await _delete_channel()
        async with get_sessionmaker()() as session:
            channel = Channel(name="two", storage_prefix="two")
            session.add(channel)
            await session.flush()
            job = ImportJob(channel_id=channel.id, upstream_url="https://other.example")
            session.add(job)
            await session.commit()
            # The premise: both ids are used again.
            assert (channel.id, job.id) == (seeded.channel, seeded.imported)

    await _import_while(seeded, local_storage, monkeypatch, _replace)
    assert reported == []
    assert await _count(Package) == 0
    async with get_sessionmaker()() as session:
        job = (await session.execute(select(ImportJob))).scalar_one()
    assert (job.status, job.completed_count, job.failed_count, job.results) == ("pending", 0, 0, [])


@pytest.mark.parametrize("sweep", [False, True])
async def test_a_backfill_ends_quietly_when_its_channel_is_deleted(
    server_database, local_storage, reported, monkeypatch, sweep
):
    seeded = await _seed()

    async def _capture(storage, prefix, row):
        await _delete_channel()
        row.summary = "text"
        return True

    monkeypatch.setattr("conda_server.backfill.capture_about", _capture)
    if sweep:
        await cleanup.trickle_about_backfill(per_channel=5)
    else:
        await channels_api._run_about_backfill(
            job_id=seeded.maintained, channel_id=seeded.channel, channel_name="one"
        )
    assert reported == []
    assert await _count(MaintenanceJob) == 0


async def test_a_reindex_ends_quietly_when_its_channel_is_deleted(
    server_database, local_storage, reported, monkeypatch
):
    seeded = await _seed()

    async def _reindex(session, storage, channel, *, verify):
        await _delete_channel()
        session.add(Package(channel_id=seeded.channel, name="pkg-b"))
        return IndexResult(channel="one", added=1, removed=0, updated=0)

    monkeypatch.setattr("conda_server.publish.reindex_channel", _reindex)
    counters = [REINDEX_RUNS.labels(channel="one", result=r) for r in ("missing", "failure")]
    before = [counter._value.get() for counter in counters]
    await channels_api._reindex_background("one")
    assert reported == []
    assert [c._value.get() - b for c, b in zip(counters, before, strict=True)] == [1, 0]
    assert await _count(Package) == 0


async def test_a_failure_in_a_channel_that_exists_is_still_reported(
    server_database, local_storage, reported, monkeypatch
):
    seeded = await _seed()

    async def _boom(*args, **kwargs):
        raise OSError("backend unavailable")

    monkeypatch.setattr("conda_server.backfill.capture_about", _boom)
    monkeypatch.setattr("conda_server.publish.reindex_channel", _boom)
    await channels_api._run_about_backfill(
        job_id=seeded.maintained, channel_id=seeded.channel, channel_name="one"
    )
    await cleanup.trickle_about_backfill(per_channel=5)
    await channels_api._reindex_background("one")
    await _import_while(seeded, local_storage, monkeypatch, _boom)
    # The import's own two: the first file, and the closing reindex.
    assert len(reported) == 5
    async with get_sessionmaker()() as session:
        assert (await session.execute(select(MaintenanceJob.status))).scalar_one() == "failed"
        assert (await session.execute(select(ImportJob.status))).scalar_one() == "failed"


async def test_a_failure_is_reported_when_the_database_fails_too(
    server_database, reported, monkeypatch
):
    def _down():
        raise OSError("database unavailable")

    monkeypatch.setattr("conda_server.publish.get_sessionmaker", _down)
    await channels_api._reindex_background("one")
    assert [str(exc) for exc in reported] == ["database unavailable"]


# --- migrations --------------------------------------------------------


@pytest.fixture
def migrated(tmp_path, monkeypatch):
    """An empty database file and the Alembic config that migrates it."""
    path = tmp_path / "db.sqlite"
    monkeypatch.setenv("CONDA_SERVER_DATABASE__URL", f"sqlite+aiosqlite:///{path}")
    reset_settings()
    config = Config()
    config.set_main_option("script_location", "conda_server:migrations")
    yield path, config
    reset_settings()


def _execute(path, *statements: str) -> None:
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        for statement in statements:
            db.execute(statement)


def _dump(path) -> dict[str, list[tuple]]:
    with contextlib.closing(sqlite3.connect(path)) as db:
        names = db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {
            name: db.execute(f"SELECT * FROM {name} ORDER BY id").fetchall()
            for (name,) in names
            if name not in ("alembic_version", "app_settings")
        }


def _orphans(path) -> list[tuple]:
    with contextlib.closing(sqlite3.connect(path)) as db:
        return db.execute("PRAGMA foreign_key_check").fetchall()


def test_there_is_one_migration_head(migrated):
    _, config = migrated
    assert len(ScriptDirectory.from_config(config).get_heads()) == 1


def test_a_migration_that_rebuilds_a_parent_keeps_its_children(migrated):
    """Batch mode drops and recreates the table, which would cascade."""
    path, config = migrated
    command.upgrade(config, "56a65a1c8d76")
    _execute(
        path,
        "INSERT INTO channels (id, name, private, storage_prefix, mirror_cache_seconds)"
        " VALUES (1, 'one', 0, 'one', 900)",
        "INSERT INTO packages (id, channel_id, name) VALUES (1, 1, 'pkg-a')",
        "INSERT INTO package_versions"
        " (id, package_id, version, build, build_number, subdir, filename,"
        "  depends, constrains, info)"
        " VALUES (1, 1, '1.0', 'h0', 0, 'noarch', 'pkg-a-1.0-h0.conda', '[]', '[]', '{}')",
    )
    before = _dump(path)
    # Drops two columns of channels, so the table is rebuilt.
    command.downgrade(config, "d85806f06ac0")
    after = _dump(path)
    assert len(after["channels"]) == 1
    assert after["packages"] == before["packages"]
    assert after["package_versions"] == before["package_versions"]


def _fill(path) -> None:
    """Rows 1 have their parents. Rows from 10 on have lost one."""
    channel = "INSERT INTO channels (id, name, private, storage_prefix, mirror_cache_seconds)"
    member = "INSERT INTO channel_members (id, channel_id, user_id, group_name, role)"
    version = (
        "INSERT INTO package_versions (id, package_id, version, build, build_number, subdir,"
        " filename, depends, constrains, info)"
    )
    rest = "'1.0', 'h0', 0, 'noarch', 'pkg-a-1.0-h0.conda', '[]', '[]', '{}'"
    imported = (
        "INSERT INTO import_jobs (id, channel_id, user_id, upstream_url, status, total_count,"
        " completed_count, failed_count, written_bytes, results)"
    )
    maintained = (
        "INSERT INTO maintenance_jobs (id, channel_id, user_id, kind, status, total_count,"
        " completed_count, failed_count, with_metadata_count)"
    )
    _execute(
        path,
        "INSERT INTO users (id, subject, role) VALUES (1, 'adm', 'admin')",
        f"{channel} VALUES (1, 'one', 0, 'one', 900)",
        "INSERT INTO api_keys (id, user_id, key_hash) VALUES (1, 1, 'a'), (10, 9, 'b')",
        f"{member} VALUES (1, 1, 1, NULL, 'owner'), (2, 1, NULL, 'team', 'reader'),"
        " (10, 9, 1, NULL, 'owner'), (11, 1, 9, NULL, 'reader'), (12, 9, NULL, 'team', 'reader'),"
        " (13, 8, 8, NULL, 'reader')",
        "INSERT INTO audit_log (id, actor_id, actor_email, action, channel_name, meta)"
        " VALUES (1, 1, 'adm@x', 'channel.create', 'one', '{}'),"
        " (2, NULL, NULL, 'channel.create', 'one', '{}'),"
        " (10, 9, 'old@x', 'channel.delete', 'old', '{}')",
        "INSERT INTO packages (id, channel_id, name) VALUES (1, 1, 'pkg-a'), (10, 9, 'pkg-a')",
        # 10: its package is there, but is itself an orphan.
        f"{version} VALUES (1, 1, {rest}), (10, 10, {rest}), (11, 99, {rest})",
        f"{imported} VALUES (1, 1, 1, 'u', 'completed', 0, 0, 0, 0, '[]'),"
        " (2, 1, NULL, 'u', 'completed', 0, 0, 0, 0, '[]'),"
        " (10, 9, 1, 'u', 'running', 0, 0, 0, 0, '[]'),"
        " (11, 1, 9, 'u', 'completed', 0, 0, 0, 0, '[]')",
        f"{maintained} VALUES (1, 1, 1, 'k', 'completed', 0, 0, 0, 0),"
        " (2, NULL, NULL, 'k', 'completed', 0, 0, 0, 0),"
        " (10, 9, 1, 'k', 'running', 0, 0, 0, 0),"
        " (11, 1, 9, 'k', 'completed', 0, 0, 0, 0)",
    )


def test_the_migration_removes_exactly_the_orphans(migrated, caplog):
    path, config = migrated
    command.upgrade(config, BEFORE_CLEANUP)
    _fill(path)
    before = _dump(path)
    assert _orphans(path)

    caplog.set_level(logging.INFO, logger="alembic")
    command.upgrade(config, CLEANUP)

    removed = {
        "api_keys": {10},
        "channel_members": {10, 11, 12, 13},
        "packages": {10},
        "package_versions": {10, 11},
        "import_jobs": {10},
        "maintenance_jobs": {10},
    }
    cleared = {"audit_log": 10, "import_jobs": 11, "maintenance_jobs": 11}
    with contextlib.closing(sqlite3.connect(path)) as db:
        for table, row_id in cleared.items():
            column = "actor_id" if table == "audit_log" else "user_id"
            position = [c[1] for c in db.execute(f"PRAGMA table_info({table})")].index(column)
            before[table] = [
                (*row[:position], None, *row[position + 1 :]) if row[0] == row_id else row
                for row in before[table]
            ]
    expected = {
        table: [row for row in rows if row[0] not in removed.get(table, ())]
        for table, rows in before.items()
    }
    assert _dump(path) == expected
    assert _orphans(path) == []

    assert [r.getMessage() for r in caplog.records if r.name == "alembic.orphans"] == [
        "api_keys: deleted 1 row(s) whose user_id refers to nothing",
        "channel_members: deleted 3 row(s) whose channel_id refers to nothing",
        "channel_members: deleted 1 row(s) whose user_id refers to nothing",
        "import_jobs: deleted 1 row(s) whose channel_id refers to nothing",
        "maintenance_jobs: deleted 1 row(s) whose channel_id refers to nothing",
        "packages: deleted 1 row(s) whose channel_id refers to nothing",
        "package_versions: deleted 2 row(s) whose package_id refers to nothing",
        "audit_log: cleared actor_id in 1 row(s)",
        "import_jobs: cleared user_id in 1 row(s)",
        "maintenance_jobs: cleared user_id in 1 row(s)",
    ]

    command.downgrade(config, BEFORE_CLEANUP)
    assert _dump(path) == expected
    caplog.clear()
    command.upgrade(config, CLEANUP)
    assert _dump(path) == expected
    assert not [r for r in caplog.records if r.name == "alembic.orphans"]


def test_the_migration_covers_every_foreign_key(migrated):
    """Whatever refers to a parent by the time enforcement starts is cleaned."""
    _, config = migrated
    module = ScriptDirectory.from_config(config).get_revision("c2f86d0b71e9").module
    cleaned = {
        (table, column, parent, rule)
        for rule, keys in (("CASCADE", module.CASCADE), ("SET NULL", module.SET_NULL))
        for table, column, parent in keys
    }
    assert cleaned == {
        (table.name, fk.parent.name, fk.column.table.name, fk.ondelete)
        for table in Base.metadata.tables.values()
        for fk in table.foreign_keys
    }
