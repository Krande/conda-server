"""Channels never lose objects to the deletion of another channel.

Deleting a channel removes everything under its storage prefix in the
background. That is only safe while no other channel stores anything
there: neither one with an equal or nested prefix, nor one created under
the same prefix before the removal has finished.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from conda_server import channel_storage, cleanup
from conda_server import db as db_module
from conda_server import storage as storage_module
from conda_server.channel_storage import (
    PREFIX_LOCK_NAMESPACE,
    WIPE_LOCK_NAMESPACE,
    run_pending_wipes,
    run_wipe,
    storage_prefix_lock,
    warn_about_overlapping_prefixes,
)
from conda_server.config import StorageSettings, get_settings, reset_settings
from conda_server.db import Base, get_sessionmaker
from conda_server.models import Channel, ChannelStorageWipe, User
from conda_server.publish import ADVISORY_LOCK_NAMESPACE
from conda_server.storage import build_storage
from tests.conftest import make_session_cookie


class _GatedWipe:
    """Delegates to a real storage; ``delete_prefix`` waits for ``release``."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def __getattr__(self, item):
        return getattr(self._inner, item)

    async def delete_prefix(self, *args, **kwargs):
        self.started.set()
        await self.release.wait()
        return await self._inner.delete_prefix(*args, **kwargs)


@pytest.fixture(autouse=True)
def _fresh_locks(monkeypatch):
    """An asyncio.Lock binds to the loop it was first contended on."""
    monkeypatch.setattr(channel_storage, "_prefix_lock", asyncio.Lock())
    monkeypatch.setattr(channel_storage, "_wipe_lock", asyncio.Lock())


@pytest_asyncio.fixture
async def file_database(app, tmp_path, monkeypatch):
    """A SQLite file, so that each session has a connection of its own."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(db_module, "_engine", engine)
    monkeypatch.setattr(
        db_module, "_sessionmaker", async_sessionmaker(engine, expire_on_commit=False)
    )
    yield
    await engine.dispose()


@pytest.fixture
def local_storage(tmp_path):
    storage = build_storage(StorageSettings(backend="local", url=str(tmp_path / "objects")))
    storage_module.set_storage(storage)
    try:
        yield storage
    finally:
        storage_module.reset_storage()


@pytest_asyncio.fixture
async def admin(app, client):
    """The API client, logged in as a server admin."""
    async with get_sessionmaker()() as session:
        session.add(User(subject="adm", email="adm@x", username="adm", role="admin"))
        await session.commit()
    client.cookies.set("session", make_session_cookie("adm"))
    return client


async def _create(client, name: str, prefix: str | None = None):
    return await client.post("/api/channels", json={"name": name, "storage_prefix": prefix})


async def _seed(*rows) -> None:
    async with get_sessionmaker()() as session:
        session.add_all(rows)
        await session.commit()


async def _pending() -> list[str]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(ChannelStorageWipe.storage_prefix))).scalars())


async def _keys(storage) -> set[str]:
    return {meta.key async for meta in storage.list("")}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"), [("data", "data"), ("data", "data/sub"), ("data/sub", "data")]
)
async def test_deleting_a_channel_keeps_objects_of_an_overlapping_one(
    admin, local_storage, first, second
):
    assert (await _create(admin, "one", first)).status_code == 201
    created = await _create(admin, "two", second)
    key = "data/sub/linux-64/pkg-1.0-0.conda"
    await local_storage.put(key, b"two")

    assert (await admin.delete("/api/channels/one")).status_code == 204

    if created.status_code == 201:
        assert await local_storage.head(key) is not None, "the other channel's object is gone"
    assert created.status_code == 409


@pytest.mark.asyncio
async def test_recreating_a_channel_during_its_wipe_keeps_new_objects(admin, local_storage):
    gated = _GatedWipe(local_storage)
    storage_module.set_storage(gated)
    key = "again/linux-64/pkg-1.0-0.conda"
    assert (await _create(admin, "again")).status_code == 201
    await local_storage.put(key, b"old")

    delete = asyncio.create_task(admin.delete("/api/channels/again"))
    await gated.started.wait()
    during = await _create(admin, "again")
    if during.status_code == 201:
        await local_storage.put(key, b"new")
    gated.release.set()
    assert (await delete).status_code == 204

    if during.status_code == 201:
        assert await local_storage.head(key) is not None, "the new channel's object is gone"
    assert during.status_code == 409
    assert "still being removed" in during.json()["detail"]

    # Once the wipe is done the name is free, and nothing deletes from it.
    assert await local_storage.head(key) is None
    assert (await _create(admin, "again")).status_code == 201


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"),
    [("a", "ab"), ("ab", "a"), ("a_c", "abc"), ("abc", "a_c"), ("a%", "ab"), ("x/a", "x/ab")],
)
async def test_lookalike_prefixes_are_separate(admin, local_storage, first, second):
    assert (await _create(admin, "one", first)).status_code == 201
    assert (await _create(admin, "two", second)).status_code == 201
    await local_storage.put(f"{first}/noarch/x.conda", b"1")
    await local_storage.put(f"{second}/noarch/x.conda", b"2")
    assert (await admin.delete("/api/channels/one")).status_code == 204
    assert await _keys(local_storage) == {f"{second}/noarch/x.conda"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix",
    [
        "/",
        "a//b",
        ".",
        "a/./b",
        "..",
        "a/../b",
        "/../a",
        "a\\b",
        "a\nb",
        "a\x00",
        "a\x7f",
        "a" * 513,
    ],
)
async def test_invalid_prefix_is_refused(admin, prefix):
    resp = await _create(admin, "one", prefix)
    assert resp.status_code == 422, resp.text
    assert "storage prefix" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_outer_slashes_are_dropped(admin):
    resp = await _create(admin, "one", "/" + "a" * 512 + "/")
    assert resp.status_code == 201
    assert resp.json()["storage_prefix"] == "a" * 512
    assert (await _create(admin, "two", "//" + "a" * 512)).status_code == 409


@pytest.mark.asyncio
async def test_default_prefix_is_checked_and_the_other_channel_not_named(admin):
    assert (await _create(admin, "hidden-name", "two/sub")).status_code == 201
    resp = await _create(admin, "two")
    assert resp.status_code == 409
    assert "hidden-name" not in resp.text


@pytest.mark.asyncio
async def test_letter_case_matters_only_in_object_stores(admin, monkeypatch):
    """A local directory may be on a case-insensitive file system."""
    assert (await _create(admin, "one", "data")).status_code == 201
    assert (await _create(admin, "two", "Data")).status_code == 409
    monkeypatch.setattr(get_settings().storage, "backend", "s3")
    assert (await _create(admin, "two", "Data")).status_code == 201


@pytest.mark.asyncio
async def test_only_one_of_two_concurrent_creates_passes(file_database, admin, monkeypatch):
    check = channel_storage.ensure_prefix_free

    async def slow_check(session, prefix):
        # Let the other request reach its own check before this one inserts.
        await check(session, prefix)
        await asyncio.sleep(0.1)

    monkeypatch.setattr("conda_server.api.channels.ensure_prefix_free", slow_check)
    responses = await asyncio.gather(
        _create(admin, "one", "data"), _create(admin, "two", "data/sub")
    )
    assert sorted(r.status_code for r in responses) == [201, 409]


@pytest.mark.asyncio
async def test_interrupted_wipe_is_resumed_by_the_cleanup_loop(
    file_database, admin, local_storage, monkeypatch
):
    """Also with every configurable sweep switched off."""
    gated = _GatedWipe(local_storage)
    storage_module.set_storage(gated)
    await _seed(ChannelStorageWipe(channel_name="old", storage_prefix="old"))
    await local_storage.put("old/noarch/x.conda", b"1")

    first = asyncio.create_task(run_pending_wipes())
    await gated.started.wait()
    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    assert await _pending() == ["old"]
    assert (await _create(admin, "new", "old")).status_code == 409

    storage_module.set_storage(local_storage)
    monkeypatch.setattr(get_settings().cleanup, "import_job_ttl_days", 0)
    monkeypatch.setattr(get_settings().cleanup, "about_backfill_per_sweep", 0)
    loop = asyncio.create_task(cleanup.cleanup_loop())
    async with asyncio.timeout(10):
        while await _pending():
            await asyncio.sleep(0.01)
    loop.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await loop
    assert await _keys(local_storage) == set()
    assert (await _create(admin, "new", "old")).status_code == 201


@pytest.mark.asyncio
async def test_failed_wipe_keeps_the_prefix_and_is_retried(admin, local_storage, monkeypatch):
    """One object that cannot be deleted is enough: the prefix is not empty."""
    assert (await _create(admin, "one")).status_code == 201
    for name in ("x", "y", "z"):
        await local_storage.put(f"one/noarch/{name}.conda", b"1")
    real_delete = local_storage.delete

    async def flaky_delete(key):
        if key.endswith("y.conda"):
            raise OSError("backend unavailable")
        await real_delete(key)

    monkeypatch.setattr(local_storage, "delete", flaky_delete)
    assert (await admin.delete("/api/channels/one")).status_code == 204
    assert await _keys(local_storage) == {"one/noarch/y.conda"}
    assert await _pending() == ["one"]
    assert (await _create(admin, "one")).status_code == 409

    monkeypatch.setattr(local_storage, "delete", real_delete)
    await run_pending_wipes()
    assert await _keys(local_storage) == set()
    assert await _pending() == []
    assert (await _create(admin, "one")).status_code == 201


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deleted", "live", "survivors"),
    [
        ("data", "data", {"data/noarch/x", "data/sub/noarch/x", "database/noarch/x"}),
        ("data/sub", "/data/", {"data/noarch/x", "data/sub/noarch/x", "database/noarch/x"}),
        ("data", "data/sub", {"data/sub/noarch/x", "database/noarch/x"}),
        ("/", "data/sub", {"data/noarch/x", "data/sub/noarch/x", "database/noarch/x"}),
        ("data//sub", "other", {"data/noarch/x", "data/sub/noarch/x", "database/noarch/x"}),
    ],
)
async def test_existing_overlap_spares_the_live_channel(
    admin, local_storage, deleted, live, survivors
):
    await _seed(
        Channel(name="one", storage_prefix=deleted), Channel(name="two", storage_prefix=live)
    )
    for prefix in ("data", "data/sub", "database"):
        await local_storage.put(f"{prefix}/noarch/x", b"1")
    assert (await admin.delete("/api/channels/one")).status_code == 204
    assert await _keys(local_storage) == survivors
    assert await _pending() == []


@pytest.mark.asyncio
async def test_existing_overlaps_are_logged(app, monkeypatch):
    await _seed(
        *(
            Channel(name=name, storage_prefix=prefix)
            for name, prefix in [
                ("n", "a/b"),
                ("o", "/a/"),
                ("p", "a/c"),
                ("q", "a/b"),
                ("r", "ab"),
            ]
        )
    )
    log = MagicMock()
    monkeypatch.setattr(channel_storage, "log", log)
    await warn_about_overlapping_prefixes()
    pairs = [call.kwargs for call in log.warning.call_args_list]
    assert {frozenset((p["channel"], p["overlaps_channel"])) for p in pairs} == {
        frozenset(pair) for pair in ("on", "op", "oq", "nq")
    }


@pytest.mark.asyncio
async def test_prefix_lock_on_postgres():
    """The suite runs on SQLite, so this checks the statement, not its effect."""
    assert len({PREFIX_LOCK_NAMESPACE, WIPE_LOCK_NAMESPACE, ADVISORY_LOCK_NAMESPACE}) == 3
    session = MagicMock(execute=AsyncMock())
    session.get_bind.return_value.dialect.name = "postgresql"
    async with storage_prefix_lock(session):
        stmt, params = session.execute.await_args.args
    assert "pg_advisory_xact_lock(:namespace, 0)" in str(stmt)
    assert params == {"namespace": PREFIX_LOCK_NAMESPACE}


def _postgres_engine(locked: bool, execute=None) -> MagicMock:
    conn = MagicMock(
        execution_options=AsyncMock(),
        scalar=AsyncMock(return_value=locked),
        execute=AsyncMock(side_effect=execute),
        invalidate=AsyncMock(),
    )
    engine = MagicMock()
    engine.dialect.name = "postgresql"
    engine.connect.return_value.__aenter__ = AsyncMock(return_value=conn)
    engine.connect.return_value.__aexit__ = AsyncMock(return_value=False)
    return engine


@pytest.mark.asyncio
@pytest.mark.parametrize("held_elsewhere", [True, False])
async def test_wipe_stops_without_the_postgres_lock(
    app, local_storage, monkeypatch, held_elsewhere
):
    """Neither a lock another process holds nor one that was lost allows a delete."""
    wipe = ChannelStorageWipe(channel_name="one", storage_prefix="one")
    await _seed(wipe)
    await local_storage.put("one/noarch/x.conda", b"1")
    engine = _postgres_engine(not held_elsewhere, execute=ConnectionError("connection lost"))
    monkeypatch.setattr(channel_storage, "get_engine", lambda: engine)
    await run_wipe(wipe.id)
    assert await _keys(local_storage) == {"one/noarch/x.conda"}
    assert await _pending() == ["one"]


def test_migration_up_and_down_with_overlapping_prefixes(tmp_path, monkeypatch):
    path = tmp_path / "db.sqlite"
    monkeypatch.setenv("CONDA_SERVER_DATABASE__URL", f"sqlite+aiosqlite:///{path}")
    reset_settings()
    config = Config()
    config.set_main_option("script_location", "conda_server:migrations")
    try:
        command.upgrade(config, "6d1f0c9a2e57")
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.executemany(
                "INSERT INTO channels (name, private, storage_prefix, mirror_cache_seconds)"
                " VALUES (?, 0, ?, 900)",
                [("one", "a"), ("two", "a"), ("three", "a/b")],
            )
        for step, present in ((command.upgrade, 1), (command.downgrade, 0), (command.upgrade, 1)):
            step(config, "a4c7e1f08b35" if present else "6d1f0c9a2e57")
            with contextlib.closing(sqlite3.connect(path)) as db:
                tables = "SELECT count(*) FROM sqlite_master WHERE name = 'channel_storage_wipes'"
                assert db.execute(tables).fetchone() == (present,)
                rows = db.execute("SELECT storage_prefix FROM channels ORDER BY id").fetchall()
                assert rows == [("a",), ("a",), ("a/b",)]
    finally:
        reset_settings()
