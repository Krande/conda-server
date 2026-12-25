"""What a download holds on to while its body is on its way to the client.

The app is called as an ASGI callable rather than through httpx, whose
in-process transport collects the whole body before it returns. Here
``send`` blocks on the first piece of the body, as a server does when the
client reads slowly.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from itertools import cycle, islice

import httpx
import pytest
import pytest_asyncio

from conda_server import mirror
from conda_server.db import Base, configure_engine, dispose_engine, get_engine, get_sessionmaker
from conda_server.models import Channel, ChannelMember, Package, PackageVersion, User
from conda_server.storage import STREAM_CHUNK, get_storage, reset_storage
from tests.conftest import make_session_cookie

# One more than the pool gives out by default: 5, and 10 of overflow.
DOWNLOADS = 16
# Only a failure waits this long. The pool itself would wait 30 seconds.
PATIENCE = 5

BODY = bytes(range(256)) * (3 * STREAM_CHUNK // 256)
SHARD = "a" * 64 + ".msgpack.zst"
PACKAGE = "pkg-1.0-0.conda"
FILES = ["repodata.json", "repodata.json.zst", "repodata_shards.msgpack.zst", SHARD, PACKAGE]


class Download:
    """One GET whose client takes nothing of the body until ``resume``."""

    def __init__(self, app, path: str, cookie: str | None = None) -> None:
        self.body_started = asyncio.Event()
        self.resume = asyncio.Event()
        self.status = 0
        self.body = b""
        headers = [(b"host", b"test")]
        if cookie:
            headers.append((b"cookie", f"session={cookie}".encode()))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
        }
        self.task = asyncio.create_task(app(scope, self._receive, self._send))

    async def _receive(self):
        await asyncio.Event().wait()

    async def _send(self, message) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            return
        self.body_started.set()
        await self.resume.wait()
        self.body += message.get("body", b"")


@pytest_asyncio.fixture
async def app(tmp_path, monkeypatch) -> AsyncIterator:
    """The app on a database file, which has a real pool; in memory there is none."""
    from conda_server.app import create_app
    from conda_server.config import reset_settings

    monkeypatch.setenv("CONDA_SERVER_STORAGE__URL", str(tmp_path / "store"))
    reset_settings()
    reset_storage()
    engine = configure_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with get_sessionmaker()() as session:
        local = Channel(name="local", storage_prefix="local")
        private = Channel(name="private", storage_prefix="private", private=True)
        proxy = Channel(name="proxy", storage_prefix="proxy", mirror_url="https://up.test/c")
        user = User(subject="reader", email="reader@example.test")
        session.add_all([local, private, proxy, user])
        await session.flush()
        session.add(ChannelMember(channel_id=private.id, user_id=user.id, role="reader"))
        for channel in (local, private):
            package = Package(channel_id=channel.id, name="pkg")
            session.add(package)
            await session.flush()
            session.add(
                PackageVersion(
                    package_id=package.id,
                    version="1.0",
                    build="0",
                    build_number=0,
                    subdir="noarch",
                    filename=PACKAGE,
                    sha256="0" * 64,
                    size=len(BODY),
                )
            )
        await session.commit()
    try:
        yield create_app()
    finally:
        await dispose_engine()
        reset_storage()
        monkeypatch.undo()
        reset_settings()


async def _finish(held: list[Download]) -> None:
    for download in held:
        download.resume.set()
    await asyncio.gather(*(d.task for d in held))


async def _cancel(held: list[Download]) -> None:
    for download in held:
        download.task.cancel()
    await asyncio.gather(*(d.task for d in held), return_exceptions=True)


@pytest.mark.parametrize("filename", FILES)
async def test_unfinished_downloads_hold_no_connection(app, filename):
    cookies = {"local": None, "private": make_session_cookie("reader"), "proxy": None}
    for channel in cookies:
        await get_storage().put(f"{channel}/noarch/{filename}", BODY)
    held = [
        Download(app, f"/{channel}/noarch/{filename}", cookie)
        for channel, cookie in islice(cycle(cookies.items()), DOWNLOADS)
    ]
    try:
        async with asyncio.timeout(PATIENCE):
            for download in held:
                await download.body_started.wait()
            assert get_engine().pool.checkedout() == 0
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                assert (await client.get("/api/channels")).status_code == 200
            assert not any(d.task.done() for d in held)
            await _finish(held)
        assert all(d.status == 200 and d.body == BODY for d in held)
    finally:
        await _cancel(held)


@pytest.mark.parametrize("filename", FILES)
async def test_waiting_for_the_upstream_holds_no_connection(app, filename):
    asked, answer = asyncio.Event(), asyncio.Event()

    async def upstream(request: httpx.Request) -> httpx.Response:
        asked.set()
        await answer.wait()
        return httpx.Response(200, content=BODY)

    download = Download(app, f"/proxy/noarch/{filename}")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        mirror.set_http_client(client)
        try:
            async with asyncio.timeout(PATIENCE):
                await asked.wait()
                assert get_engine().pool.checkedout() == 0
                answer.set()
                await _finish([download])
            assert download.status == 200
            assert download.body == BODY
        finally:
            mirror.set_http_client(None)
            await _cancel([download])
