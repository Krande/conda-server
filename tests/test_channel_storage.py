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
from collections import Counter
from unittest.mock import AsyncMock, MagicMock

import obstore
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from obstore.store import MemoryStore
from sqlalchemy import select, text

from conda_server import channel_storage, cleanup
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
from conda_server.db import Base, configure_engine, dispose_engine, get_sessionmaker
from conda_server.models import Channel, ChannelStorageWipe, User
from conda_server.publish import ADVISORY_LOCK_NAMESPACE
from conda_server.storage import (
    DELETE_BATCH,
    DELETE_FAILURES_IN_A_ROW,
    ObstoreStorage,
    Storage,
    build_storage,
)
from tests.conftest import make_session_cookie

from .test_commit_under_lock import separate_connections  # noqa: F401 - used by a test
from .test_migrations import database  # noqa: F401 - used by separate_connections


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


class _Deletes:
    """Stands in for ``obstore.delete_async``: records the calls, can refuse keys.

    Object stores delete the other keys of a list when they refuse one. The
    local store stops at the first error, which ``stop_at_error`` imitates.
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.refuses = lambda key: False
        self.stop_at_error = False
        self.real = obstore.delete_async

    async def before(self) -> None:
        """Runs in each call once it is recorded."""

    async def __call__(self, store, paths) -> None:
        keys = [paths] if isinstance(paths, str) else list(paths)
        self.calls.append(keys)
        await self.before()
        refused = None
        for key in keys:
            if self.refuses(key):
                refused = PermissionError(f"delete of {key} refused")
                if self.stop_at_error:
                    break
            else:
                await self.real(store, key)
        if refused:
            raise refused


@pytest.fixture
def deletes(monkeypatch):
    recorder = _Deletes()
    monkeypatch.setattr(obstore, "delete_async", recorder)
    return recorder


def _list_by_file_name(storage, monkeypatch) -> None:
    """Make listings sorted by file name, so that they mix directories."""
    real_list = storage.list

    async def by_name(prefix=""):
        entries = [meta async for meta in real_list(prefix)]
        for meta in sorted(entries, key=lambda meta: meta.key.rsplit("/", 1)[1]):
            yield meta

    monkeypatch.setattr(storage, "list", by_name)


async def _wipe_of(prefix: str) -> int:
    wipe = ChannelStorageWipe(channel_name="old", storage_prefix=prefix)
    await _seed(wipe)
    return wipe.id


async def _fill(storage, prefix: str, count: int) -> set[str]:
    keys = {f"{prefix}/noarch/{number:04}.conda" for number in range(count)}
    for key in keys:
        await storage.put(key, b"1")
    return keys


@pytest.fixture(autouse=True)
def _fresh_locks(monkeypatch):
    """An asyncio.Lock binds to the loop it was first contended on."""
    monkeypatch.setattr(channel_storage, "_prefix_lock", asyncio.Lock())
    monkeypatch.setattr(channel_storage, "_wipe_lock", asyncio.Lock())


@pytest_asyncio.fixture
async def file_database(app, tmp_path):
    """A SQLite file, so that each session has a connection of its own."""
    await dispose_engine()
    engine = configure_engine(f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await dispose_engine()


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
async def test_an_open_storage_says_itself_whether_letter_case_matters(
    admin, local_storage, monkeypatch
):
    assert (await _create(admin, "one", "data")).status_code == 201
    assert (await _create(admin, "two", "Data")).status_code == 409
    monkeypatch.setattr(local_storage, "names_ignore_case", False)
    assert (await _create(admin, "two", "Data")).status_code == 201


def test_only_local_storage_ignores_case(local_storage):
    assert local_storage.names_ignore_case
    assert not ObstoreStorage(MemoryStore(), supports_signing=False).names_ignore_case


@pytest.mark.asyncio
async def test_a_storage_that_cannot_be_opened_stops_neither_startup_nor_a_create(
    file_database, admin, app, tmp_path, monkeypatch
):
    """Comparing prefixes needs to know about letter case, but not the storage."""
    (tmp_path / "file").write_bytes(b"")
    monkeypatch.setattr(get_settings().storage, "url", str(tmp_path / "file" / "objects"))
    with pytest.raises(OSError):
        storage_module.get_storage()
    await _seed(Channel(name="one", storage_prefix="a"), Channel(name="two", storage_prefix="A/b"))
    log = MagicMock()
    monkeypatch.setattr(channel_storage, "log", log)
    async with app.router.lifespan_context(app):
        assert [call.args for call in log.warning.call_args_list] == [
            ("channel.storage_prefix_overlap",)
        ]
        assert (await _create(admin, "three", "c")).status_code == 201
        assert (await _create(admin, "four", "C")).status_code == 409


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
@pytest.mark.parametrize("stop_at_error", [False, True])
async def test_failed_wipe_keeps_the_prefix_and_is_retried(
    admin, local_storage, deletes, monkeypatch, stop_at_error
):
    """One object that cannot be deleted is enough: the prefix is not empty."""
    monkeypatch.setattr(storage_module, "DELETE_BATCH", 5)
    log = MagicMock()
    monkeypatch.setattr(storage_module, "log", log)
    assert (await _create(admin, "one")).status_code == 201
    await _fill(local_storage, "one", 12)
    stuck = "one/noarch/0003.conda"
    deletes.refuses = lambda key: key == stuck
    deletes.stop_at_error = stop_at_error
    assert (await admin.delete("/api/channels/one")).status_code == 204
    assert await _keys(local_storage) == {stuck}
    assert await _pending() == ["one"]
    assert (await _create(admin, "one")).status_code == 409
    reasons = [
        call.kwargs
        for call in log.warning.call_args_list
        if call.args == ("storage.delete_failed",)
    ]
    assert reasons == [{"key": stuck, "prefix": "one/", "error": f"delete of {stuck} refused"}]

    deletes.refuses = lambda key: False
    await run_pending_wipes()
    assert await _keys(local_storage) == set()
    assert await _pending() == []
    assert (await _create(admin, "one")).status_code == 201


@pytest.mark.asyncio
async def test_a_storage_that_refuses_everything_is_not_asked_for_every_object(
    app, local_storage, deletes
):
    wipe_id = await _wipe_of("old")
    keys = await _fill(local_storage, "old", 1000)
    deletes.refuses = lambda key: True
    await run_wipe(wipe_id)
    assert len(deletes.calls) == 1000 / DELETE_BATCH + DELETE_FAILURES_IN_A_ROW
    assert await _keys(local_storage) == keys
    assert await _pending() == ["old"]

    deletes.refuses = lambda key: False
    await run_wipe(wipe_id)
    assert await _keys(local_storage) == set()
    assert await _pending() == []


@pytest.mark.asyncio
async def test_undeletable_objects_do_not_shield_those_listed_after_them(
    app, local_storage, deletes, monkeypatch
):
    """Giving up early must not leave the same deletable objects every time."""
    _list_by_file_name(local_storage, monkeypatch)
    wipe_id = await _wipe_of("old")
    count = 2 * DELETE_FAILURES_IN_A_ROW
    stuck = set(sorted(await _fill(local_storage, "old", 2 * count))[:count])
    deletes.refuses = stuck.__contains__
    deletes.stop_at_error = True
    # A run that reaches none of the others has a chance of 1 in 4000.
    for _ in range(2 * count):
        await run_wipe(wipe_id)
    assert await _keys(local_storage) == stuck
    assert await _pending() == ["old"]


@pytest.mark.asyncio
async def test_an_object_gone_after_the_listing_counts_as_deleted(
    app, local_storage, deletes, tmp_path, monkeypatch
):
    """Both in a batch and, as that one fails, among those deleted one by one."""
    wipe_id = await _wipe_of("old")
    await _fill(local_storage, "old", 20)
    real_list = local_storage.list

    async def racing_list(prefix=""):
        entries = [meta async for meta in real_list(prefix)]
        if entries:
            (tmp_path / "objects" / entries[0].key).unlink()
        for meta in entries:
            yield meta

    monkeypatch.setattr(local_storage, "list", racing_list)
    await run_wipe(wipe_id)
    assert await _keys(local_storage) == set()
    assert await _pending() == []


@pytest.mark.asyncio
async def test_a_wipe_cancelled_during_a_batch_stays_pending(
    app, local_storage, deletes, monkeypatch
):
    monkeypatch.setattr(storage_module, "DELETE_BATCH", 5)
    wipe_id = await _wipe_of("old")
    await _fill(local_storage, "old", 20)
    second = asyncio.Event()

    async def hold_the_second():
        if len(deletes.calls) == 2:
            second.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(deletes, "before", hold_the_second)
    wipe = asyncio.create_task(run_wipe(wipe_id))
    async with asyncio.timeout(10):
        await second.wait()
    wipe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await wipe
    assert len(deletes.calls) == 2
    assert len(await _keys(local_storage)) == 15
    assert await _pending() == ["old"]

    await run_wipe(wipe_id)
    assert await _keys(local_storage) == set()
    assert await _pending() == []


@pytest.mark.asyncio
async def test_a_storage_without_a_bulk_delete_deletes_one_by_one(local_storage, deletes):
    keys = await _fill(local_storage, "old", 3)
    await Storage.delete_many(local_storage, sorted(keys))
    assert deletes.calls == [[key] for key in sorted(keys)]
    assert await _keys(local_storage) == set()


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
@pytest.mark.parametrize("batch_fails", [False, True])
@pytest.mark.parametrize("ignore_case", [False, True])
@pytest.mark.parametrize(
    ("wiped", "live", "spared", "spared_ignoring_case"),
    [
        ("data", "data", {"data", "data/sub"}, {"data", "data/sub"}),
        ("data/sub", "data", {"data/sub"}, {"data/sub"}),
        ("data", "data/sub", {"data/sub"}, {"data/sub"}),
        ("data", "database", set(), set()),
        ("data", "DATA", set(), {"data", "data/sub"}),
        ("data/sub", "Data", set(), {"data/sub"}),
        ("data", "data/Sub", set(), {"data/sub"}),
        ("data", "data/up", set(), {"data/UP"}),
    ],
)
async def test_a_batch_spares_the_objects_of_a_live_channel(
    app,
    local_storage,
    deletes,
    monkeypatch,
    wiped,
    live,
    spared,
    spared_ignoring_case,
    ignore_case,
    batch_fails,
):
    """Also when what a failed batch left behind is deleted one by one."""
    monkeypatch.setattr(storage_module, "DELETE_BATCH", 7)
    monkeypatch.setattr(local_storage, "names_ignore_case", ignore_case)
    _list_by_file_name(local_storage, monkeypatch)
    objects = {
        prefix: await _fill(local_storage, prefix, 10)
        for prefix in ("data", "data/sub", "data/subway", "data/UP", "database")
    }
    everything = set().union(*objects.values())
    if batch_fails:
        deletes.stop_at_error = True
        # Only as part of a list, so that the second pass deletes it.
        deletes.refuses = lambda key: len(deletes.calls[-1]) > 1 and key.endswith("0004.conda")
    await _seed(Channel(name="live", storage_prefix=live))
    await run_wipe(await _wipe_of(wiped))

    prefixes = spared_ignoring_case if ignore_case else spared
    kept = set().union(*(objects[prefix] for prefix in prefixes))
    if wiped in prefixes:
        kept = everything  # the live channel owns all of the wiped prefix
    under_wiped = {key for key in everything if key.startswith(f"{wiped}/")}
    assert await _keys(local_storage) == everything - under_wiped | kept
    assert await _pending() == []
    assert not {key for call in deletes.calls for key in call} & kept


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


@pytest.mark.asyncio
async def test_deletes_and_lock_checks_go_in_batches(app, local_storage, deletes, monkeypatch):
    wipe_id = await _wipe_of("old")
    keys = await _fill(local_storage, "old", 1000)
    engine = _postgres_engine(True)
    monkeypatch.setattr(channel_storage, "get_engine", lambda: engine)
    await run_wipe(wipe_id)
    assert [len(call) for call in deletes.calls] == [250] * 4
    assert {key for call in deletes.calls for key in call} == keys
    conn = engine.connect.return_value.__aenter__.return_value
    statements = Counter(str(call.args[0]).split()[0] for call in conn.execute.await_args_list)
    assert statements == {"SELECT": 4, "DELETE": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_a_lock_lost_between_two_batches_stops_the_wipe(
    separate_connections,  # noqa: F811 - the imported fixture
    local_storage,
    deletes,
    monkeypatch,
):
    """The batch under way is the last one; a later run does the rest."""
    wipe_id = await _wipe_of("old")
    await _fill(local_storage, "old", 2 * DELETE_BATCH + 1)

    async def end_the_connection_with_the_lock():
        if len(deletes.calls) > 1:
            return
        async with get_sessionmaker()() as session:
            # With a timeout it returns once the connection has ended.
            ended = await session.execute(
                text(
                    "SELECT pg_terminate_backend(pid, 10000) FROM pg_locks"
                    " WHERE locktype = 'advisory' AND classid = :namespace AND objid = :wipe_id"
                    " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                ),
                {"namespace": WIPE_LOCK_NAMESPACE, "wipe_id": wipe_id},
            )
            assert ended.scalars().all() == [True]

    monkeypatch.setattr(deletes, "before", end_the_connection_with_the_lock)
    await run_wipe(wipe_id)
    assert [len(call) for call in deletes.calls] == [DELETE_BATCH]
    assert len(await _keys(local_storage)) == DELETE_BATCH + 1
    assert await _pending() == ["old"]

    await run_wipe(wipe_id)
    assert await _keys(local_storage) == set()
    assert await _pending() == []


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
