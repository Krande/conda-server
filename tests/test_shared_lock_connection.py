"""One store's trouble with the shared lock connection stays its own.

On Postgres all mirror stores of a channel rely on one connection, whose
session holds the shared advisory lock. These tests break that connection, or
cancel a store that uses it, while others are at work. They need a server at
``CONDA_SERVER_TEST_POSTGRES_URL``, because what matters is what the server
does with the lock.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from conda_server import mirror, publish
from conda_server.db import configure_engine, dispose_engine, get_engine, get_sessionmaker
from conda_server.models import Channel

from .test_commit_under_lock import separate_connections  # noqa: F401 - used by the fixtures
from .test_migrations import database  # noqa: F401 - used by separate_connections

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.parametrize("database", ["postgres"], indirect=True),
]

#: Long enough for a busy machine, and never waited for when things work.
PATIENCE = 20
#: A caller that doesn't wait for the database is back well within this.
PROMPT = 2


class _Server:
    """Looks at the channel's lock from outside, as another process would."""

    def __init__(self, engine: AsyncEngine, channel_id: int) -> None:
        self.engine = engine
        self.params = {"ns": publish.ADVISORY_LOCK_NAMESPACE, "cid": channel_id}

    async def _ask(self, statement: str, params: dict | None = None) -> list:
        async with self.engine.connect() as conn:
            return list((await conn.scalars(text(statement), params or {})).all())

    async def lock_pids(self) -> list[int]:
        """Sessions that hold the channel's advisory lock."""
        return await self._ask(
            "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted"
            " AND classid = :ns AND objid = :cid AND database ="
            " (SELECT oid FROM pg_database WHERE datname = current_database())",
            self.params,
        )

    async def exclusive_is_free(self) -> bool:
        [free] = await self._ask("SELECT pg_try_advisory_xact_lock(:ns, :cid)", self.params)
        return free

    async def terminate(self, pid: int) -> None:
        """End a session and wait until it is gone."""
        assert await self._ask("SELECT pg_terminate_backend(:pid, 10000)", {"pid": pid}) == [True]

    async def terminate_all(self) -> None:
        await self._ask(
            "SELECT pg_terminate_backend(pid, 10000) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )

    async def until_waiting(self, pid: int | None = None) -> None:
        """Until a session, or the one given, waits for a lock of another."""
        while True:
            waiting = await self._ask(
                "SELECT pid FROM pg_locks WHERE NOT granted AND database ="
                " (SELECT oid FROM pg_database WHERE datname = current_database())"
            )
            if waiting if pid is None else pid in waiting:
                return
            await asyncio.sleep(0.01)

    @contextlib.asynccontextmanager
    async def checks_hang(self) -> AsyncIterator[None]:
        """Nobody can read the channels table inside the block."""
        async with self.engine.begin() as conn:
            await conn.execute(text("LOCK TABLE channels IN ACCESS EXCLUSIVE MODE"))
            yield

    async def until_lock_free(self) -> None:
        while not await self.exclusive_is_free():
            await asyncio.sleep(0.01)

    async def until_clean(self) -> None:
        """Until no lock, connection or task is left; the test times out otherwise."""
        lock = publish._process_lock(self.params["cid"])
        while (
            await self.lock_pids()
            or get_engine().pool.checkedout()
            or getattr(lock, "_tasks", None)
            or lock._readers
        ):
            await asyncio.sleep(0.01)


@pytest_asyncio.fixture
async def channel(separate_connections) -> mirror._ChannelRef:  # noqa: F811
    async with get_sessionmaker()() as session:
        row = Channel(name="m", storage_prefix="m", mirror_url="https://up.example")
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return mirror._channel_ref(row)


@pytest_asyncio.fixture
async def server(database, channel):  # noqa: F811
    engine = create_async_engine(database)
    yield _Server(engine, channel.id)
    await engine.dispose()


class _Store:
    """One store of a file, which waits in its upload until ``release`` is set."""

    def __init__(self, key: str, on_publish: Callable[[], None] = lambda: None) -> None:
        self.key = key
        self.uploading = asyncio.Event()
        self.release = asyncio.Event()
        self.error: Exception | None = None
        self.on_publish = on_publish
        self.task: asyncio.Task[None]


@pytest.fixture
def start(local_storage, channel):
    async def _start(name: str, *, held: bool = False, **kwargs) -> _Store:
        store = _Store(f"m/linux-64/{name}", **kwargs)
        if not held:
            store.release.set()

        async def _chunks():
            yield name.encode()

        staged = await local_storage.stage_stream(store.key, _chunks())
        real_publish = staged.publish

        async def _publish() -> None:
            store.uploading.set()
            await store.release.wait()
            if store.error is not None:
                raise store.error
            await real_publish()
            store.on_publish()

        staged.publish = _publish
        store.task = asyncio.create_task(mirror._publish_for_channel(staged, channel))
        return store

    return _start


async def _cancel_promptly(store: _Store) -> None:
    store.task.cancel()
    done, _ = await asyncio.wait({store.task}, timeout=PROMPT)
    assert done, "the cancelled store still waits"
    assert store.task.cancelled()


async def test_store_succeeds_when_the_connection_dies_during_its_upload(
    channel, server, start, local_storage
):
    async with asyncio.timeout(PATIENCE):
        store = await start("a", held=True)
        await store.uploading.wait()
        [pid] = await server.lock_pids()
        await server.terminate(pid)
        store.release.set()
        await store.task
        assert await local_storage.get(store.key) == b"a"
        await server.until_clean()


async def test_failed_unlock_hides_neither_an_error_nor_a_cancellation(channel, server, start):
    async with asyncio.timeout(PATIENCE):
        store = await start("a", held=True)
        await store.uploading.wait()
        await server.terminate(*await server.lock_pids())
        store.error = OSError("disk full")
        store.release.set()
        with pytest.raises(OSError, match="disk full"):
            await store.task
        await server.until_clean()

        store = await start("b", held=True)
        await store.uploading.wait()
        await server.terminate(*await server.lock_pids())
        await _cancel_promptly(store)
        await server.until_clean()


async def test_next_stores_take_a_new_lock_when_the_connection_died(
    channel, server, start, local_storage
):
    order: list[str] = []

    async def _exclusive() -> None:
        async with (
            get_sessionmaker()() as session,
            publish.channel_write_lock(session, channel.id),
        ):
            order.append("exclusive")
            await session.commit()

    async with asyncio.timeout(PATIENCE):
        first = await start("first", held=True, on_publish=lambda: order.append("first"))
        await first.uploading.wait()
        [old] = await server.lock_pids()
        await server.terminate(old)

        stores = [await start(f"next-{i}", held=True) for i in range(8)]
        for store in stores:
            uploading = asyncio.create_task(store.uploading.wait())
            await asyncio.wait({uploading, store.task}, return_when=asyncio.FIRST_COMPLETED)
            uploading.cancel()
            assert not store.task.done(), store.task.exception()
        # They upload at once, under one new lock. The broken connection is gone.
        [new] = await server.lock_pids()
        assert new != old
        assert not await server.exclusive_is_free()
        assert get_engine().pool.checkedout() == 1

        exclusive = asyncio.create_task(_exclusive())
        while not publish._process_lock(channel.id)._waiters:
            await asyncio.sleep(0)
        for store in stores:
            store.release.set()
        await asyncio.gather(*(store.task for store in stores))
        # Only the first store is left, and the new lock is given back.
        await server.until_lock_free()
        assert order == []
        first.release.set()
        await asyncio.gather(first.task, exclusive)
        assert order == ["first", "exclusive"]
        for store in (first, *stores):
            assert await local_storage.head(store.key) is not None
        await server.until_clean()


async def test_stores_succeed_after_every_connection_died(channel, server, start):
    """The pool's idle connections died as well, so the new lock can't use those."""
    async with asyncio.timeout(PATIENCE):
        first = await start("first", held=True)
        await first.uploading.wait()
        async with contextlib.AsyncExitStack() as stack:
            for _ in range(4):
                conn = await stack.enter_async_context(get_engine().connect())
                await conn.execute(text("SELECT 1"))
        await server.terminate_all()
        stores = [await start(f"next-{i}") for i in range(8)]
        await asyncio.gather(*(store.task for store in stores))
        first.release.set()
        await first.task
        await server.until_clean()


async def test_cancelling_a_store_in_its_check_keeps_the_lock_for_the_others(
    channel, server, start, local_storage
):
    async with asyncio.timeout(PATIENCE):
        uploading = await start("uploading", held=True)
        await uploading.uploading.wait()
        [pid] = await server.lock_pids()

        async with server.checks_hang():
            cancelled = await start("cancelled")
            await server.until_waiting(pid)
            queued = await start("queued", held=True)
            await _cancel_promptly(cancelled)
            assert await server.lock_pids() == [pid]
            assert not await server.exclusive_is_free()

        waiting = asyncio.create_task(queued.uploading.wait())
        await asyncio.wait({waiting, queued.task}, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        assert not queued.task.done(), queued.task.exception()
        assert await server.lock_pids() == [pid]
        assert not await server.exclusive_is_free()

        queued.release.set()
        uploading.release.set()
        await asyncio.gather(queued.task, uploading.task)
        assert await local_storage.head(uploading.key) is not None
        assert await local_storage.head(queued.key) is not None
        assert await local_storage.head(cancelled.key) is None
        await server.until_clean()


@pytest.mark.parametrize("answers", [True, False], ids=["answers later", "never answers"])
async def test_last_store_cancelled_in_a_hanging_check_leaves_nothing(
    channel, server, start, monkeypatch, answers
):
    if not answers:
        monkeypatch.setattr(publish, "_RELEASE_SECONDS", 0.1, raising=False)
    async with asyncio.timeout(PATIENCE):
        async with server.checks_hang():
            store = await start("a")
            await server.until_waiting()
            await _cancel_promptly(store)
            if not answers:
                # Not waited for any longer: the connection is dropped.
                await server.until_clean()
        await server.until_clean()
        await (await start("b")).task
        await server.until_clean()


async def test_store_cancelled_while_it_waits_for_the_lock_leaves_nothing(channel, server, start):
    async with asyncio.timeout(PATIENCE):
        async with server.engine.begin() as other:
            await other.execute(text("SELECT pg_advisory_xact_lock(:ns, :cid)"), server.params)
            store = await start("a")
            await server.until_waiting()
            await _cancel_promptly(store)
        await server.until_clean()
        await (await start("b")).task
        await server.until_clean()


async def test_check_that_fails_on_a_working_connection_is_not_repeated(channel, server):
    calls = 0

    async def _bad_query(conn: AsyncConnection) -> None:
        nonlocal calls
        calls += 1
        await conn.execute(text("SELECT 1/0"))

    async with asyncio.timeout(PATIENCE):
        async with publish.channel_shared_lock(channel.id):
            pids = await server.lock_pids()
            with pytest.raises(SQLAlchemyError, match="division by zero"):
                async with publish.channel_shared_lock(channel.id, _bad_query):
                    pytest.fail("entered without a successful check")
            assert calls == 1
            assert await server.lock_pids() == pids
        await server.until_clean()


class _Link:
    """A way to the database that can fall silent and later deliver what it held."""

    def __init__(self, host: str, port: int) -> None:
        self.target = (host, port)
        self.open = asyncio.Event()
        self.open.set()
        self.held = asyncio.Event()
        self.writers: list[asyncio.StreamWriter] = []

    async def connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writers.append(writer)
        await self.open.wait()
        up_reader, up_writer = await asyncio.open_connection(*self.target)
        self.writers.append(up_writer)
        await asyncio.gather(self._pass(reader, up_writer), self._pass(up_reader, writer))

    async def _pass(self, source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError):
            while data := await source.read(65536):
                if not self.open.is_set():
                    self.held.set()
                    await self.open.wait()
                sink.write(data)
        sink.close()


async def test_store_cancelled_on_a_silent_network_returns_and_frees_its_connection(
    channel,
    server,
    start,
    database,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(publish, "_RELEASE_SECONDS", 0.1, raising=False)
    monkeypatch.setattr(publish, "_DROP_SECONDS", 0.1, raising=False)
    url = make_url(database)
    link = _Link(url.host or "localhost", url.port or 5432)
    proxy = await asyncio.start_server(link.connected, "127.0.0.1", 0)
    port = proxy.sockets[0].getsockname()[1]
    await dispose_engine()
    configure_engine(url.set(host="127.0.0.1", port=port).render_as_string(hide_password=False))
    try:
        async with asyncio.timeout(PATIENCE):
            uploading = await start("uploading", held=True)
            await uploading.uploading.wait()
            link.open.clear()
            checking = await start("checking")
            await link.held.wait()
            await _cancel_promptly(checking)
            uploading.release.set()
            await uploading.task
            # Nothing in this process waits for the network to come back.
            lock = publish._process_lock(channel.id)
            assert get_engine().pool.checkedout() == 0
            assert not lock._readers and not lock._releasing
            # The server can only learn that the session ended when it does.
            link.open.set()
            await server.until_clean()
    finally:
        proxy.close()
        for writer in link.writers:
            writer.close()
