"""A writer commits its rows before it gives the channel write lock back.

The next writer takes the published index and the rows for one state. If the
lock were free while the rows are still uncommitted, a reindex could insert
the same rows again, or delete rows whose record is already gone.

Each test stops one writer at the commit of its changes and starts a reindex,
which must find the lock taken. The default test database can't show this:
all its sessions share one connection, and with it their uncommitted rows. So
these tests use a SQLite file, and also Postgres when
``CONDA_SERVER_TEST_POSTGRES_URL`` holds the address of a server. On Postgres
the database's own lock lasts until the commit, so there a commit that comes
too late does no harm and only the SQLite case fails.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from conda_server import publish
from conda_server.api import channels as channels_api
from conda_server.auth import hash_token
from conda_server.config import get_settings
from conda_server.db import Base, configure_engine, dispose_engine, get_sessionmaker
from conda_server.models import ApiKey, Channel, PackageVersion, User

from .test_channel_write_lock import (  # noqa: F401 - autouse fixture
    _fresh_process_locks,
    _listed,
    _row_filenames,
    _seed,
    _upload,
)
from .test_migrations import database  # noqa: F401 - used by separate_connections
from .test_reindex_footprint import make_archive

OLD = "pkg-a-1.0.0-h0.conda"
NEW = "pkg-a-1.0.1-h0.conda"
TOKEN = "cs_commit_under_lock_test_token"

#: How long a reindex gets to go on after it asked for the lock. It needs a
#: few milliseconds if the lock is free.
GRACE = 0.5


@pytest_asyncio.fixture
async def separate_connections(database, app):  # noqa: F811 - the imported fixture
    """A database, SQLite file or Postgres, with a connection for each session."""
    await dispose_engine()
    engine = configure_engine(database)
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine.sync_engine, "connect")
        def _no_fsync(connection, _record):
            # The file is thrown away; waiting for the disk only slows tests.
            connection.execute("PRAGMA synchronous=OFF")

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield
    finally:
        await dispose_engine()


@pytest.fixture
def stopped_commit(monkeypatch):
    """Stops the first commit that has changes to write, once it is armed.

    Commits without changes only give the connection back, and pass.
    """

    class _Stop:
        def __init__(self) -> None:
            self.armed = False
            self.reached = asyncio.Event()
            self.release = asyncio.Event()

    stop = _Stop()
    real_commit = AsyncSession.commit

    def _note_changes(session, _context):
        session.info["flushed"] = True

    async def _commit(self):
        has_changes = self.new or self.dirty or self.deleted or self.info.get("flushed")
        if stop.armed and has_changes:
            stop.armed = False
            stop.reached.set()
            await stop.release.wait()
        await real_commit(self)
        self.info.pop("flushed", None)

    event.listen(Session, "after_flush", _note_changes)
    monkeypatch.setattr(AsyncSession, "commit", _commit)
    yield stop
    event.remove(Session, "after_flush", _note_changes)


async def _native_upload(client, cookie):
    resp = await _upload(client, cookie, "ch", NEW, make_archive("1.0.1", payload_size=256))
    assert resp.status_code == 202, resp.text


async def _prefix_upload(client, _cookie):
    resp = await client.post(
        "/api/v1/upload/ch",
        files={"file": (NEW, make_archive("1.0.1", payload_size=256), "application/octet-stream")},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert resp.is_success, resp.text


async def _delete_package(client, cookie):
    resp = await client.delete(
        f"/api/channels/ch/packages/linux-64/{OLD}", cookies={"session": cookie}
    )
    assert resp.status_code == 204, resp.text


async def _delete_channel(client, cookie):
    resp = await client.delete("/api/channels/ch", cookies={"session": cookie})
    assert resp.status_code == 204, resp.text


async def _reindex(_client, _cookie):
    assert await publish.run_reindex_by_name("ch", channels_api.get_storage()) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("write", "left"),
    [
        pytest.param(_native_upload, {OLD, NEW}, id="upload"),
        pytest.param(_prefix_upload, {OLD, NEW}, id="prefix upload"),
        pytest.param(_delete_package, set(), id="package delete"),
        pytest.param(_delete_channel, None, id="channel delete"),
        pytest.param(_reindex, {OLD, NEW}, id="reindex"),
    ],
)
async def test_reindex_waits_for_the_commit(
    write, left, separate_connections, client, local_storage, stopped_commit, monkeypatch
):
    """``left`` is what the index and the rows list at the end; None: no channel."""
    # The reindex that goes through our storage interface, not rattler's own.
    monkeypatch.setattr(get_settings().storage, "backend", "gcs")
    cookie = await _seed("ch")
    async with get_sessionmaker()() as session:
        user_id = await session.scalar(select(User.id))
        session.add(ApiKey(user_id=user_id, key_hash=hash_token(TOKEN)))
        await session.commit()
    resp = await _upload(client, cookie, "ch", OLD, make_archive("1.0.0", payload_size=256))
    assert resp.status_code == 202, resp.text
    if write is _reindex:
        # Something for the first reindex to add.
        await local_storage.put(f"ch/linux-64/{NEW}", make_archive("1.0.1", payload_size=256))

    stopped_commit.armed = True
    writer = asyncio.create_task(write(client, cookie))
    reached = asyncio.create_task(stopped_commit.reached.wait())
    await asyncio.wait({writer, reached}, timeout=20, return_when=asyncio.FIRST_COMPLETED)
    if not reached.done():
        reached.cancel()
        writer.cancel()
        pytest.fail("the writer never committed its changes")

    asked, has_lock = asyncio.Event(), asyncio.Event()
    real_lock = publish.channel_write_lock

    @contextlib.asynccontextmanager
    async def _watched_lock(session, channel_id):
        asked.set()
        async with real_lock(session, channel_id):
            has_lock.set()
            yield

    # Only ``run_reindex`` looks the lock up here after this point.
    monkeypatch.setattr(publish, "channel_write_lock", _watched_lock)
    reindex = asyncio.create_task(publish.run_reindex_by_name("ch", local_storage))
    await asyncio.wait_for(asked.wait(), timeout=10)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(has_lock.wait(), timeout=GRACE)
    lock_was_free = has_lock.is_set()

    stopped_commit.release.set()
    results = await asyncio.gather(writer, reindex, return_exceptions=True)
    assert not lock_was_free, "the lock was given back before the commit"
    assert not [result for result in results if isinstance(result, BaseException)]

    if left is None:
        assert results[1] is None
        async with get_sessionmaker()() as session:
            assert await session.scalar(select(func.count()).select_from(Channel)) == 0
            assert await session.scalar(select(func.count()).select_from(PackageVersion)) == 0
    else:
        assert await _listed(local_storage, "ch") == left
        assert await _row_filenames() == left
