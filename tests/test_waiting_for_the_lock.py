"""Work that waits for the channel write lock leaves its connection to others.

The wait lasts as long as the writer that holds the lock, minutes for the
reindex of a large channel. Work that kept its database connection meanwhile
could use up the pool, and then every request that needs the database, for
any channel, would fail once the pool's timeout is over.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from sqlalchemy import select

from conda_server import publish
from conda_server.api import channels as channels_api
from conda_server.config import DatabaseSettings, get_settings
from conda_server.db import get_engine, get_sessionmaker
from conda_server.models import Channel, ChannelMember, User
from tests.conftest import make_session_cookie

from .test_channel_write_lock import (  # noqa: F401 - autouse fixture
    _fresh_process_locks,
    _seed,
    _upload,
)
from .test_commit_under_lock import (  # noqa: F401 - fixtures
    OLD,
    _delete_channel,
    _delete_package,
    _reindex,
    database,
    separate_connections,
)
from .test_reindex_footprint import make_archive


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "work",
    [
        pytest.param(_delete_package, id="package delete"),
        pytest.param(_delete_channel, id="channel delete"),
        pytest.param(_reindex, id="reindex"),
    ],
)
async def test_waiting_work_leaves_the_last_connection_free(
    work,
    separate_connections,  # noqa: F811 - the imported fixture
    client,
    local_storage,
    monkeypatch,
):
    # The reindex that goes through our storage interface, not rattler's own.
    monkeypatch.setattr(get_settings().storage, "backend", "gcs")
    await _seed("ch")
    async with get_sessionmaker()() as session:
        session.add(Channel(name="other", storage_prefix="other"))
        # Not an admin, so that the access check reads the membership as well.
        owner = User(subject="own", email="own@x", username="own")
        session.add(owner)
        await session.flush()
        channel_id = await session.scalar(select(Channel.id).where(Channel.name == "ch"))
        session.add(ChannelMember(channel_id=channel_id, user_id=owner.id, role="owner"))
        await session.commit()
    cookie = make_session_cookie("own")
    resp = await _upload(client, cookie, "ch", OLD, make_archive("1.0.0", payload_size=256))
    assert resp.status_code == 202, resp.text

    asked = asyncio.Event()
    real_lock = publish.channel_write_lock

    @contextlib.asynccontextmanager
    async def _watched_lock(session, channel_id):
        asked.set()
        async with real_lock(session, channel_id):
            yield

    for module in (publish, channels_api):
        monkeypatch.setattr(module, "channel_write_lock", _watched_lock)

    limits = DatabaseSettings()
    async with contextlib.AsyncExitStack() as in_use:
        # All connections but one are busy with something else.
        for _ in range(limits.pool_size + limits.max_overflow - 1):
            await in_use.enter_async_context(get_engine().connect())
        async with publish._process_lock(channel_id):
            waiting = asyncio.create_task(work(client, cookie))
            await asyncio.wait_for(asked.wait(), timeout=10)
            try:
                async with asyncio.timeout(5):
                    resp = await client.get("/api/channels/other", cookies={"session": cookie})
            except TimeoutError:
                resp = None
            assert not waiting.done()
    # Whatever it read before the wait, the work still ends as it should.
    await waiting
    assert resp is not None, "the waiting work kept the last connection"
    assert resp.status_code == 200, resp.text
