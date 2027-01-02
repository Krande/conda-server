"""Mirror fetches that outlive their channel must leave nothing in storage.

Deleting a channel cancels in-process fetches for its prefix before the wipe,
and every fetch checks under the channel write lock whether its channel still
exists before making the staged object visible.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from obstore.store import LocalStore
from sqlalchemy import text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from conda_server import channel_storage, mirror, publish
from conda_server import storage as storage_module
from conda_server.db import get_engine, get_sessionmaker
from conda_server.issue_report.reporter import reporter
from conda_server.models import Channel, User
from conda_server.storage import ObstoreStorage
from tests.conftest import make_session_cookie

from .test_commit_under_lock import separate_connections  # noqa: F401 - used by postgres tests
from .test_migrations import database  # noqa: F401 - used by separate_connections

PACKAGE_PATH = "/m/linux-64/pkg-1.0-0.conda"
REPODATA_PATH = "/m/linux-64/repodata.json"
ARTIFACTS = [
    pytest.param(PACKAGE_PATH, b"OLD_PACKAGE_BYTES", id="package"),
    pytest.param(REPODATA_PATH, b'{"info":{"subdir":"linux-64"},"packages":{}}', id="repodata"),
]


class _HeldUpstream:
    """Holds an upstream response until ``release`` is set."""

    def __init__(self, body: bytes = b"UPSTREAM_BYTES") -> None:
        self.body = body
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.calls: list[str] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(str(request.url))
        self.reached.set()
        await self.release.wait()
        return httpx.Response(200, content=self.body)


@pytest.fixture
def objects_dir(tmp_path) -> Path:
    root = tmp_path / "objects"
    root.mkdir()
    return root


@pytest_asyncio.fixture
async def local_storage(app, objects_dir):
    store = ObstoreStorage(LocalStore(str(objects_dir)), supports_signing=False)
    storage_module.set_storage(store)
    yield store
    storage_module.reset_storage()


@pytest.fixture
def reports(monkeypatch) -> list:
    submitted: list = []
    monkeypatch.setattr(reporter, "enabled", True)
    monkeypatch.setattr(reporter, "submit", submitted.append)
    return submitted


@pytest_asyncio.fixture
async def admin_cookie(app) -> str:
    async with get_sessionmaker()() as session:
        user = User(
            subject="admin-sub",
            username="admin",
            email="admin@example.com",
            role="admin",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return make_session_cookie(user.subject)


def _disk_files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


async def _listed_keys(storage: ObstoreStorage, prefix: str = "") -> list[str]:
    return sorted([meta.key async for meta in storage.list(prefix)])


async def _create_channel(
    client: httpx.AsyncClient,
    cookie: str,
    *,
    name: str = "m",
    storage_prefix: str | None = None,
    mirror_url: str | None = "https://old-upstream.example",
    mirror_cache_seconds: int = 900,
) -> dict:
    payload: dict = {"name": name, "private": False}
    if storage_prefix is not None:
        payload["storage_prefix"] = storage_prefix
    if mirror_url is not None:
        payload["mirror_url"] = mirror_url
        payload["mirror_cache_seconds"] = mirror_cache_seconds
    resp = await client.post("/api/channels", json=payload, cookies={"session": cookie})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _age_channel(channel_id: int, seconds: int = 10) -> None:
    """Shift ``created_at`` earlier so a recreated SQLite row has a distinct timestamp."""
    earlier = datetime.now(UTC) - timedelta(seconds=seconds)
    async with get_sessionmaker()() as session:
        await session.execute(
            update(Channel).where(Channel.id == channel_id).values(created_at=earlier)
        )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "body"), ARTIFACTS)
async def test_delete_channel_cancels_in_flight_fetch_and_leaves_nothing(
    client, local_storage, admin_cookie, reports, objects_dir, path, body
):
    await _create_channel(client, admin_cookie)
    upstream = _HeldUpstream(body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                fetch_task = asyncio.create_task(client.get(path))
                await upstream.reached.wait()

                del_resp = await client.delete("/api/channels/m", cookies={"session": admin_cookie})
                assert del_resp.status_code == 204

                upstream.release.set()
                fetch_resp = await fetch_task
        finally:
            mirror.set_http_client(None)

    assert fetch_resp.status_code == 404
    assert await _listed_keys(local_storage, "m/") == []
    assert _disk_files(objects_dir) == []
    assert mirror._fetches == {}
    assert reports == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "body"), ARTIFACTS)
@pytest.mark.parametrize(
    "new_mirror_url",
    [
        pytest.param("https://new-upstream.example", id="new-mirror"),
        pytest.param(None, id="new-upload-channel"),
    ],
)
async def test_delete_and_recreate_same_name_gets_nothing_from_old_fetch(
    client, local_storage, admin_cookie, reports, objects_dir, path, body, new_mirror_url
):
    await _create_channel(client, admin_cookie)
    upstream = _HeldUpstream(body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                fetch_task = asyncio.create_task(client.get(path))
                await upstream.reached.wait()

                del_resp = await client.delete("/api/channels/m", cookies={"session": admin_cookie})
                assert del_resp.status_code == 204

                await _create_channel(client, admin_cookie, name="m", mirror_url=new_mirror_url)

                upstream.release.set()
                fetch_resp = await fetch_task
        finally:
            mirror.set_http_client(None)

    assert fetch_resp.status_code == 404
    assert await _listed_keys(local_storage, "m/") == []
    assert _disk_files(objects_dir) == []
    assert mirror._fetches == {}
    assert reports == []

    pkgs = await client.get("/api/channels/m/packages")
    assert pkgs.status_code == 200
    assert pkgs.json() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "body"), ARTIFACTS)
async def test_cross_process_delete_without_local_cancel_aborts_staged_object(
    client, local_storage, admin_cookie, reports, objects_dir, monkeypatch, path, body
):
    """Simulate a delete + wipe running in another process (no local cancel)."""
    await _create_channel(client, admin_cookie)

    async def _other_process_no_local_cancel(prefix: str) -> None:
        return None

    monkeypatch.setattr(
        channel_storage, "cancel_fetches", _other_process_no_local_cancel, raising=False
    )

    upstream = _HeldUpstream(body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                fetch_task = asyncio.create_task(client.get(path))
                await upstream.reached.wait()

                del_resp = await client.delete("/api/channels/m", cookies={"session": admin_cookie})
                assert del_resp.status_code == 204

                upstream.release.set()
                fetch_resp = await fetch_task
        finally:
            mirror.set_http_client(None)

    assert fetch_resp.status_code == 404
    assert await _listed_keys(local_storage, "m/") == []
    assert _disk_files(objects_dir) == []
    assert mirror._fetches == {}
    assert reports == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "body"), ARTIFACTS)
async def test_cross_process_delete_and_recreate_same_name_leaves_nothing(
    client, local_storage, admin_cookie, reports, objects_dir, monkeypatch, path, body
):
    """Another process deletes and recreates a channel with the same name and prefix."""
    old = await _create_channel(client, admin_cookie, mirror_url="https://old-upstream.example")
    await _age_channel(old["id"])

    async def _other_process_no_local_cancel(prefix: str) -> None:
        return None

    monkeypatch.setattr(
        channel_storage, "cancel_fetches", _other_process_no_local_cancel, raising=False
    )

    upstream = _HeldUpstream(body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                fetch_task = asyncio.create_task(client.get(path))
                await upstream.reached.wait()

                del_resp = await client.delete("/api/channels/m", cookies={"session": admin_cookie})
                assert del_resp.status_code == 204

                # Same name, same prefix, even same mirror_url — distinct created_at.
                await _create_channel(
                    client,
                    admin_cookie,
                    name="m",
                    mirror_url="https://old-upstream.example",
                )

                upstream.release.set()
                fetch_resp = await fetch_task
        finally:
            mirror.set_http_client(None)

    assert fetch_resp.status_code == 404
    assert await _listed_keys(local_storage, "m/") == []
    assert _disk_files(objects_dir) == []
    assert reports == []


@pytest.mark.asyncio
async def test_cross_process_old_fetch_does_not_overwrite_or_delete_new_channel_file(
    client, local_storage, admin_cookie, reports, monkeypatch
):
    """An old fetch finishing late never overwrites or removes a new channel's file."""
    old = await _create_channel(client, admin_cookie, mirror_url="https://old-upstream.example")
    await _age_channel(old["id"])

    async def _other_process_no_local_cancel(prefix: str) -> None:
        return None

    monkeypatch.setattr(
        channel_storage, "cancel_fetches", _other_process_no_local_cancel, raising=False
    )

    upstream = _HeldUpstream(b"OLD_CHANNEL_BYTES")
    key = PACKAGE_PATH.lstrip("/")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                fetch_task = asyncio.create_task(client.get(PACKAGE_PATH))
                await upstream.reached.wait()

                assert (
                    await client.delete("/api/channels/m", cookies={"session": admin_cookie})
                ).status_code == 204
                await _create_channel(
                    client, admin_cookie, name="m", mirror_url="https://new-upstream.example"
                )
                await local_storage.put(key, b"NEW_CHANNEL_BYTES")

                upstream.release.set()
                fetch_resp = await fetch_task
        finally:
            mirror.set_http_client(None)

    assert fetch_resp.status_code == 404
    assert await local_storage.get(key) == b"NEW_CHANNEL_BYTES"
    assert reports == []


@pytest.mark.asyncio
async def test_cross_process_deleted_repodata_refresh_does_not_serve_new_channel_copy(
    client, local_storage, admin_cookie, reports, objects_dir, monkeypatch
):
    """Deleting a mirror mid-refresh must not trigger stale fallback onto a new channel's file."""
    old = await _create_channel(client, admin_cookie, mirror_cache_seconds=60)
    await _age_channel(old["id"])
    key = REPODATA_PATH.lstrip("/")
    await local_storage.put(key, b'{"old":true}')
    stale_path = objects_dir / key
    expired = stale_path.stat().st_mtime - 3600
    os.utime(stale_path, (expired, expired))

    async def _other_process_no_local_cancel(prefix: str) -> None:
        return None

    monkeypatch.setattr(
        channel_storage, "cancel_fetches", _other_process_no_local_cancel, raising=False
    )

    upstream = _HeldUpstream(b'{"refreshed_old":true}')
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                fetch_task = asyncio.create_task(client.get(REPODATA_PATH))
                await upstream.reached.wait()

                assert (
                    await client.delete("/api/channels/m", cookies={"session": admin_cookie})
                ).status_code == 204
                await _create_channel(
                    client, admin_cookie, name="m", mirror_url="https://new-upstream.example"
                )
                await local_storage.put(key, b'{"new":true}')

                upstream.release.set()
                fetch_resp = await fetch_task
        finally:
            mirror.set_http_client(None)

    assert fetch_resp.status_code == 404
    assert await local_storage.get(key) == b'{"new":true}'
    assert mirror._failed_refreshes == {}
    assert reports == []


@pytest.mark.asyncio
async def test_delete_channel_cancels_unwatched_background_refresh(
    client, local_storage, admin_cookie, reports, objects_dir, monkeypatch
):
    """An unwatched background repodata refresh is cancelled and cleared before the wipe."""
    await _create_channel(client, admin_cookie, mirror_cache_seconds=60)
    key = REPODATA_PATH.lstrip("/")
    await local_storage.put(key, b'{"stale":true}')
    stale_path = objects_dir / key
    expired = stale_path.stat().st_mtime - 3600
    os.utime(stale_path, (expired, expired))

    phase = {"fail": True}
    bg_reached = asyncio.Event()
    bg_release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if phase["fail"]:
            return httpx.Response(503)
        bg_reached.set()
        await bg_release.wait()
        return httpx.Response(200, content=b'{"late_bg":true}')

    monkeypatch.setattr(mirror, "_REFRESH_PAUSE", 0.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                # First request fails refresh -> remembers failed refresh, serves stale.
                r1 = await client.get(REPODATA_PATH)
                assert r1.status_code == 200 and r1.content == b'{"stale":true}'
                assert len(mirror._failed_refreshes) == 1

                # Second request starts an unwatched background refresh and serves stale at once.
                phase["fail"] = False
                r2 = await client.get(REPODATA_PATH)
                assert r2.status_code == 200 and r2.content == b'{"stale":true}'
                await bg_reached.wait()

                del_resp = await client.delete("/api/channels/m", cookies={"session": admin_cookie})
                assert del_resp.status_code == 204
                bg_release.set()
        finally:
            mirror.set_http_client(None)

    assert await _listed_keys(local_storage, "m/") == []
    assert _disk_files(objects_dir) == []
    assert mirror._fetches == {}
    assert mirror._failed_refreshes == {}
    assert reports == []


@pytest.mark.asyncio
async def test_delete_waits_for_in_flight_publish_and_wipes_its_object(
    file_database, client, local_storage, admin_cookie, reports, objects_dir, monkeypatch
):
    """If a fetch is already publishing under the lock, delete waits and the wipe removes it."""
    ch = await _create_channel(client, admin_cookie)
    publish_entered = asyncio.Event()
    publish_release = asyncio.Event()

    real_stage = local_storage.stage_stream

    async def _gated_stage(key, chunks, **kwargs):
        staged = await real_stage(key, chunks, **kwargs)
        real_publish = staged.publish

        async def _gated_publish():
            publish_entered.set()
            await publish_release.wait()
            await real_publish()

        staged.publish = _gated_publish
        return staged

    monkeypatch.setattr(local_storage, "stage_stream", _gated_stage)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"PUBLISHED_UNDER_LOCK")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                fetch_task = asyncio.create_task(client.get(PACKAGE_PATH))
                await publish_entered.wait()

                # Start delete while the fetch holds channel_write_lock inside publish().
                del_task = asyncio.create_task(
                    client.delete("/api/channels/m", cookies={"session": admin_cookie})
                )
                lock = publish._process_lock(ch["id"])
                while not getattr(lock, "_waiters", None):
                    await asyncio.sleep(0)
                assert not del_task.done()

                publish_release.set()
                del_resp = await del_task
                await fetch_task
        finally:
            mirror.set_http_client(None)

    assert del_resp.status_code == 204
    assert await _listed_keys(local_storage, "m/") == []
    assert _disk_files(objects_dir) == []
    assert reports == []


class _PausedStream(httpx.AsyncByteStream):
    """Yields one chunk, signals ``chunk_sent``, and waits for ``release``."""

    def __init__(self, first: bytes, rest: bytes) -> None:
        self._first = first
        self._rest = rest
        self.chunk_sent = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        yield self._first
        self.chunk_sent.set()
        await self.release.wait()
        yield self._rest

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_delete_channel_mid_stream_aborts_staging_and_answers_all_waiters_404(
    client, local_storage, admin_cookie, reports, objects_dir
):
    """Cancelling a shared fetch mid-body leaves no staging files and answers every waiter 404."""
    await _create_channel(client, admin_cookie)
    stream = _PausedStream(b"A" * (2 * 1024 * 1024), b"B" * (256 * 1024))
    first_chunk_staged = asyncio.Event()
    real_stage = local_storage.stage_stream

    async def _observing_stage(key, chunks, **kwargs):
        async def _observe():
            async for chunk in chunks:
                first_chunk_staged.set()
                yield chunk

        return await real_stage(key, _observe(), **kwargs)

    local_storage.stage_stream = _observing_stage  # type: ignore[method-assign]

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                first = asyncio.create_task(client.get(PACKAGE_PATH))
                await first_chunk_staged.wait()
                # Second waiter joins the in-flight fetch.
                second = asyncio.create_task(client.get(PACKAGE_PATH))
                while not any(f.waiters >= 2 for f in mirror._fetches.values()):
                    await asyncio.sleep(0)

                del_resp = await client.delete("/api/channels/m", cookies={"session": admin_cookie})
                assert del_resp.status_code == 204

                stream.release.set()
                r1, r2 = await asyncio.gather(first, second)
        finally:
            mirror.set_http_client(None)

    assert [r1.status_code, r2.status_code] == [404, 404]
    assert stream.closed
    assert await _listed_keys(local_storage, "m/") == []
    assert _disk_files(objects_dir) == []
    assert mirror._fetches == {}
    assert reports == []


@pytest.mark.asyncio
async def test_cross_process_delete_and_recreate_custom_prefix_different_name(
    client, local_storage, admin_cookie, reports, objects_dir, monkeypatch
):
    """A new channel with a different name reusing the same storage_prefix gets nothing."""
    await _create_channel(client, admin_cookie, name="old-m", storage_prefix="shared/prefix")

    async def _other_process_no_local_cancel(prefix: str) -> None:
        return None

    monkeypatch.setattr(
        channel_storage, "cancel_fetches", _other_process_no_local_cancel, raising=False
    )

    upstream = _HeldUpstream(b"OLD_PREFIX_BYTES")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                fetch_task = asyncio.create_task(client.get("/old-m/linux-64/pkg-1.0-0.conda"))
                await upstream.reached.wait()

                assert (
                    await client.delete("/api/channels/old-m", cookies={"session": admin_cookie})
                ).status_code == 204
                await _create_channel(
                    client,
                    admin_cookie,
                    name="new-m",
                    storage_prefix="shared/prefix",
                    mirror_url="https://new-upstream.example",
                )

                upstream.release.set()
                fetch_resp = await fetch_task
        finally:
            mirror.set_http_client(None)

    assert fetch_resp.status_code == 404
    assert await _listed_keys(local_storage, "shared/prefix/") == []
    assert _disk_files(objects_dir) == []
    assert reports == []


@pytest.mark.asyncio
async def test_cancel_fetches_respects_case_insensitive_storage(
    client, local_storage, admin_cookie, reports, objects_dir, monkeypatch
):
    """On case-insensitive storage, cancelling 'M' stops in-flight fetches for 'm'."""
    monkeypatch.setattr(mirror, "names_ignore_case", lambda: True)
    await _create_channel(client, admin_cookie, name="m", storage_prefix="m")
    upstream = _HeldUpstream(b"BYTES")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                fetch_task = asyncio.create_task(client.get(PACKAGE_PATH))
                await upstream.reached.wait()

                await mirror.cancel_fetches("M")
                upstream.release.set()
                fetch_resp = await fetch_task
        finally:
            mirror.set_http_client(None)

    assert fetch_resp.status_code == 404
    assert await _listed_keys(local_storage, "m/") == []
    assert _disk_files(objects_dir) == []
    assert mirror._fetches == {}
    assert reports == []


@pytest.mark.asyncio
async def test_concurrent_mirror_stores_publish_in_parallel(
    file_database, client, local_storage, admin_cookie, reports, monkeypatch
):
    """Concurrent uncached mirror fetches for one channel must publish in parallel."""
    await _create_channel(client, admin_cookie)
    concurrency = 8
    in_publish = 0
    peak = 0
    all_in = asyncio.Event()
    real_stage = local_storage.stage_stream

    async def _barrier_stage(key, chunks, **kwargs):
        staged = await real_stage(key, chunks, **kwargs)
        real_publish = staged.publish

        async def _barrier_publish():
            nonlocal in_publish, peak
            in_publish += 1
            peak = max(peak, in_publish)
            if in_publish == concurrency:
                all_in.set()
            await all_in.wait()
            await real_publish()
            in_publish -= 1

        staged.publish = _barrier_publish
        return staged

    monkeypatch.setattr(local_storage, "stage_stream", _barrier_stage)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=f"body:{request.url.path}".encode())

    paths = [f"/m/linux-64/pkg-{i}-1.0-0.conda" for i in range(concurrency)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(5):
                responses = await asyncio.gather(*(client.get(p) for p in paths))
        finally:
            mirror.set_http_client(None)

    assert [r.status_code for r in responses] == [200] * concurrency
    assert peak == concurrency
    assert len(await _listed_keys(local_storage, "m/")) == concurrency
    assert reports == []


@pytest.mark.asyncio
async def test_delete_waits_for_concurrent_stores_and_blocks_new_ones(
    file_database, client, local_storage, admin_cookie, reports, objects_dir, monkeypatch
):
    """Delete waits for all concurrent in-flight publishes, blocks late arrivals, and wipes all."""
    ch = await _create_channel(client, admin_cookie)
    first_wave = 3
    entered: list[str] = []
    wave_entered = asyncio.Event()
    wave_release = asyncio.Event()
    real_stage = local_storage.stage_stream

    async def _gated_stage(key, chunks, **kwargs):
        staged = await real_stage(key, chunks, **kwargs)
        real_publish = staged.publish

        async def _gated_publish():
            entered.append(key)
            if len(entered) == first_wave:
                wave_entered.set()
            await wave_release.wait()
            await real_publish()

        staged.publish = _gated_publish
        return staged

    monkeypatch.setattr(local_storage, "stage_stream", _gated_stage)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"DATA")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                first_tasks = [
                    asyncio.create_task(client.get(f"/m/linux-64/pkg-{i}-1.0-0.conda"))
                    for i in range(first_wave)
                ]
                await wave_entered.wait()

                del_task = asyncio.create_task(
                    client.delete("/api/channels/m", cookies={"session": admin_cookie})
                )
                lock = publish._process_lock(ch["id"])
                while not getattr(lock, "_waiters", None):
                    await asyncio.sleep(0)
                assert not del_task.done()

                # A 4th fetch arriving while delete waits must queue behind delete,
                # never overtaking into publish().
                late_task = asyncio.create_task(client.get("/m/linux-64/pkg-late-1.0-0.conda"))
                for _ in range(10):
                    await asyncio.sleep(0)
                assert len(entered) == first_wave

                wave_release.set()
                del_resp = await del_task
                await asyncio.gather(*first_tasks)
                late_resp = await late_task
        finally:
            mirror.set_http_client(None)

    assert del_resp.status_code == 204
    assert late_resp.status_code == 404
    assert len(entered) == first_wave
    assert await _listed_keys(local_storage, "m/") == []
    assert _disk_files(objects_dir) == []
    assert reports == []


@pytest.mark.asyncio
async def test_channel_shared_lock_cancelling_waiting_writer_wakes_readers(app):
    """If a queued exclusive waiter is cancelled, queued shared readers proceed."""
    reader_in = asyncio.Event()
    release_reader = asyncio.Event()
    late_reader_done = asyncio.Event()

    async def first_reader() -> None:
        async with publish.channel_shared_lock(7):
            reader_in.set()
            await release_reader.wait()

    async def writer() -> None:
        async with publish._process_lock(7):
            pass

    async def late_reader() -> None:
        async with publish.channel_shared_lock(7):
            late_reader_done.set()

    async with asyncio.timeout(5):
        r1 = asyncio.create_task(first_reader())
        await reader_in.wait()

        w = asyncio.create_task(writer())
        while not publish._process_lock(7)._waiters:
            await asyncio.sleep(0)

        r2 = asyncio.create_task(late_reader())
        for _ in range(5):
            await asyncio.sleep(0)
        assert not late_reader_done.is_set()

        # Cancel the queued writer while r1 still holds the shared lock: r2 must wake immediately.
        w.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w
        await late_reader_done.wait()

        release_reader.set()
        await asyncio.gather(r1, r2)


def _mock_pg_engine():
    conns: list[MagicMock] = []

    async def _connect():
        conn = MagicMock()
        conn.execution_options = AsyncMock()
        conn.execute = AsyncMock()
        conn.invalidate = AsyncMock()
        conn.close = AsyncMock()
        conns.append(conn)
        return conn

    engine = MagicMock()
    engine.dialect.name = "postgresql"
    engine.connect = AsyncMock(side_effect=_connect)
    return engine, conns


@pytest.mark.asyncio
async def test_channel_shared_lock_postgres_shares_one_advisory_connection(app):
    """Concurrent shared locks on Postgres share one autocommit advisory-lock connection."""
    engine, conns = _mock_pg_engine()
    both_in = asyncio.Event()
    release = asyncio.Event()
    count = 0

    async def reader() -> None:
        nonlocal count
        async with publish.channel_shared_lock(42, engine=engine):
            count += 1
            if count == 3:
                both_in.set()
            await release.wait()

    async with asyncio.timeout(5):
        tasks = [asyncio.create_task(reader()) for _ in range(3)]
        await both_in.wait()
        assert len(conns) == 1
        lock_stmt, lock_params = conns[0].execute.await_args_list[0].args
        assert "pg_advisory_lock_shared(:namespace, :channel_id)" in str(lock_stmt)
        assert lock_params == {"namespace": publish.ADVISORY_LOCK_NAMESPACE, "channel_id": 42}
        assert len(conns[0].execute.await_args_list) == 1

        release.set()
        await asyncio.gather(*tasks)

    assert len(conns) == 1
    assert len(conns[0].execute.await_args_list) == 2
    unlock_stmt, unlock_params = conns[0].execute.await_args_list[1].args
    assert "pg_advisory_unlock_shared(:namespace, :channel_id)" in str(unlock_stmt)
    assert unlock_params == {"namespace": publish.ADVISORY_LOCK_NAMESPACE, "channel_id": 42}
    conns[0].close.assert_awaited_once()
    conns[0].invalidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_channel_shared_lock_postgres_wave_drain_unlocks_and_reacquires(app, monkeypatch):
    """After _SHARED_WAVE_SECONDS, new readers drain the current wave so deletes are not starved."""
    monkeypatch.setattr(publish, "_SHARED_WAVE_SECONDS", 0.0)
    engine, conns = _mock_pg_engine()
    r1_in = asyncio.Event()
    r1_release = asyncio.Event()
    r2_in = asyncio.Event()

    async def first() -> None:
        async with publish.channel_shared_lock(42, engine=engine):
            r1_in.set()
            await r1_release.wait()

    async def second() -> None:
        async with publish.channel_shared_lock(42, engine=engine):
            r2_in.set()

    async with asyncio.timeout(5):
        t1 = asyncio.create_task(first())
        await r1_in.wait()
        t2 = asyncio.create_task(second())
        for _ in range(5):
            await asyncio.sleep(0)
        # Second reader waits for wave 1 to drain before starting wave 2.
        assert not r2_in.is_set()
        assert len(conns) == 1

        r1_release.set()
        await asyncio.gather(t1, t2)

    assert r2_in.is_set()
    assert len(conns) == 2
    for conn in conns:
        assert len(conn.execute.await_args_list) == 2
        assert "pg_advisory_lock_shared" in str(conn.execute.await_args_list[0].args[0])
        assert "pg_advisory_unlock_shared" in str(conn.execute.await_args_list[1].args[0])
        conn.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_channel_shared_lock_postgres_recovers_if_acquire_or_unlock_fails(app):
    """A failed pg_advisory_lock_shared or unlock invalidates the conn and never wedges the lock."""
    engine, conns = _mock_pg_engine()
    fail_first = True

    async def _connect_flaky():
        nonlocal fail_first
        conn = MagicMock()
        conn.execution_options = AsyncMock()
        conn.invalidate = AsyncMock()
        conn.close = AsyncMock()
        if fail_first:
            fail_first = False
            conn.execute = AsyncMock(side_effect=OSError("db lost"))
        else:
            conn.execute = AsyncMock()
        conns.append(conn)
        return conn

    engine.connect = AsyncMock(side_effect=_connect_flaky)

    with pytest.raises(OSError, match="db lost"):
        async with publish.channel_shared_lock(42, engine=engine):
            pass

    conns[0].invalidate.assert_awaited_once()
    conns[0].close.assert_awaited_once()

    # The lock must be usable again immediately after the failure.
    async with asyncio.timeout(5), publish.channel_shared_lock(42, engine=engine):
        pass
    assert len(conns) == 2
    conns[1].close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_postgres_many_channels_concurrent_mirror_fetches_do_not_deadlock_pool(
    separate_connections,  # noqa: F811
    client,
    local_storage,
    admin_cookie,
    reports,
    monkeypatch,
):
    """20+ channels fetching concurrently on a 15-connection Postgres pool must not deadlock."""
    # Shrink pool_timeout so a nested-checkout deadlock fails fast instead of waiting 30 s.
    get_engine().pool._timeout = 5.0

    channels = 20
    files_per_channel = 10
    for ch_idx in range(channels):
        await _create_channel(
            client,
            admin_cookie,
            name=f"m{ch_idx}",
            mirror_url=f"https://upstream-{ch_idx}.example",
        )

    real_stage = local_storage.stage_stream

    async def _slow_s3_stage(key, chunks, **kwargs):
        staged = await real_stage(key, chunks, **kwargs)
        real_publish = staged.publish

        async def _slow_publish():
            await asyncio.sleep(0.05)
            await real_publish()

        staged.publish = _slow_publish
        return staged

    monkeypatch.setattr(local_storage, "stage_stream", _slow_s3_stage)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"PKG_BYTES")

    paths = [
        f"/m{ch_idx}/linux-64/pkg-{pkg_idx}-1.0-0.conda"
        for pkg_idx in range(files_per_channel)
        for ch_idx in range(channels)
    ]
    sem = asyncio.Semaphore(25)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(20):

                async def _fetch(path: str) -> int:
                    async with sem:
                        resp = await client.get(path)
                        return resp.status_code

                statuses = await asyncio.gather(*(_fetch(p) for p in paths))
        finally:
            mirror.set_http_client(None)

    assert statuses == [200] * (channels * files_per_channel)
    assert reports == []


@pytest.mark.asyncio
@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_postgres_cross_process_locks_shared_vs_exclusive(
    separate_connections,  # noqa: F811
    database,  # noqa: F811
):
    """Real Postgres advisory locks: shared holders overlap, exclusive waits for shared."""
    other_engine = create_async_engine(database)
    try:
        async with asyncio.timeout(10), publish.channel_shared_lock(77):
            # Another process's shared advisory lock succeeds immediately.
            async with other_engine.connect() as conn_shared:
                await conn_shared.execution_options(isolation_level="AUTOCOMMIT")
                got_shared = await conn_shared.scalar(
                    text("SELECT pg_try_advisory_lock_shared(:ns, :cid)"),
                    {"ns": publish.ADVISORY_LOCK_NAMESPACE, "cid": 77},
                )
                assert got_shared is True
                await conn_shared.execute(
                    text("SELECT pg_advisory_unlock_shared(:ns, :cid)"),
                    {"ns": publish.ADVISORY_LOCK_NAMESPACE, "cid": 77},
                )

            # Another process's exclusive advisory lock cannot acquire while shared is held.
            async with other_engine.connect() as conn_excl:
                got_excl = await conn_excl.scalar(
                    text("SELECT pg_try_advisory_xact_lock(:ns, :cid)"),
                    {"ns": publish.ADVISORY_LOCK_NAMESPACE, "cid": 77},
                )
                assert got_excl is False

            # Another process blocking on pg_advisory_xact_lock waits until shared exits.
            excl_acquired = asyncio.Event()
            release_excl = asyncio.Event()

            async def _other_process_delete() -> None:
                async with other_engine.begin() as conn:
                    await conn.execute(
                        text("SELECT pg_advisory_xact_lock(:ns, :cid)"),
                        {"ns": publish.ADVISORY_LOCK_NAMESPACE, "cid": 77},
                    )
                    excl_acquired.set()
                    await release_excl.wait()

            waiter = asyncio.create_task(_other_process_delete())
            await asyncio.sleep(0.05)
            assert not excl_acquired.is_set()

        # Once our shared lock exits, the other process's exclusive lock acquires immediately.
        async with asyncio.timeout(5):
            await excl_acquired.wait()
            release_excl.set()
            await waiter
    finally:
        await other_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_postgres_cross_process_delete_and_recreate_aborts_stale_fetch(
    separate_connections,  # noqa: F811
    client,
    local_storage,
    admin_cookie,
    reports,
    objects_dir,
    monkeypatch,
):
    """On real Postgres, an uncancelled fetch checks the channel on the lock connection and aborts."""
    await _create_channel(client, admin_cookie, name="m", mirror_url="https://old.example")

    async def _other_process_no_local_cancel(prefix: str) -> None:
        return None

    monkeypatch.setattr(channel_storage, "cancel_fetches", _other_process_no_local_cancel)

    upstream = _HeldUpstream(b"STALE_PG_BYTES")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                fetch_task = asyncio.create_task(client.get(PACKAGE_PATH))
                await upstream.reached.wait()

                assert (
                    await client.delete("/api/channels/m", cookies={"session": admin_cookie})
                ).status_code == 204
                await _create_channel(
                    client, admin_cookie, name="m", mirror_url="https://old.example"
                )

                upstream.release.set()
                fetch_resp = await fetch_task
        finally:
            mirror.set_http_client(None)

    assert fetch_resp.status_code == 404
    assert await _listed_keys(local_storage, "m/") == []
    assert _disk_files(objects_dir) == []
    assert reports == []


@pytest.mark.asyncio
@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_postgres_killed_lock_connection_aborts_publish_and_recovers(
    separate_connections,  # noqa: F811
    database,  # noqa: F811
    client,
    local_storage,
    admin_cookie,
    objects_dir,
    monkeypatch,
):
    """If the Postgres lock connection is terminated before the check, publish aborts and recovers."""
    ch = await _create_channel(client, admin_cookie, name="m", mirror_url="https://up.example")
    other_engine = create_async_engine(database)
    killed_once = False
    real_exists = mirror._channel_exists

    async def _kill_lock_before_check(conn, ref):
        nonlocal killed_once
        if not killed_once:
            killed_once = True
            async with other_engine.connect() as admin_conn:
                await admin_conn.execution_options(isolation_level="AUTOCOMMIT")
                ended = await admin_conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid, 10000) FROM pg_locks"
                        " WHERE locktype = 'advisory' AND classid = :ns AND objid = :cid"
                        " AND database = (SELECT oid FROM pg_database"
                        " WHERE datname = current_database())"
                    ),
                    {"ns": publish.ADVISORY_LOCK_NAMESPACE, "cid": ch["id"]},
                )
                assert ended.scalars().all() == [True]
        return await real_exists(conn, ref)

    monkeypatch.setattr(mirror, "_channel_exists", _kill_lock_before_check)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"RECOVERED_BYTES")

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            mirror.set_http_client(http)
            try:
                async with asyncio.timeout(10):
                    # First request fails cleanly because the lock connection died; nothing published.
                    with pytest.raises(SQLAlchemyError):
                        await client.get(PACKAGE_PATH)
                    assert await _listed_keys(local_storage, "m/") == []
                    assert _disk_files(objects_dir) == []

                    # Next request gets a fresh connection and succeeds.
                    resp = await client.get(PACKAGE_PATH)
                    assert resp.status_code == 200
                    assert resp.content == b"RECOVERED_BYTES"
            finally:
                mirror.set_http_client(None)
    finally:
        await other_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_postgres_single_channel_concurrent_fetches_share_one_connection(
    separate_connections,  # noqa: F811
    client,
    local_storage,
    admin_cookie,
    reports,
    monkeypatch,
):
    """Many concurrent fetches for one mirror channel share one Postgres lock connection safely."""
    await _create_channel(client, admin_cookie, name="m", mirror_url="https://up.example")
    concurrency = 20
    in_publish = 0
    peak = 0
    all_in = asyncio.Event()
    checkedout_at_peak = 0
    real_stage = local_storage.stage_stream

    async def _barrier_stage(key, chunks, **kwargs):
        staged = await real_stage(key, chunks, **kwargs)
        real_publish = staged.publish

        async def _barrier_publish():
            nonlocal in_publish, peak, checkedout_at_peak
            in_publish += 1
            peak = max(peak, in_publish)
            if in_publish == concurrency:
                checkedout_at_peak = get_engine().pool.checkedout()
                all_in.set()
            await all_in.wait()
            await real_publish()
            in_publish -= 1

        staged.publish = _barrier_publish
        return staged

    monkeypatch.setattr(local_storage, "stage_stream", _barrier_stage)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"PG_CONCURRENT")

    paths = [f"/m/linux-64/pkg-{i}-1.0-0.conda" for i in range(concurrency)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mirror.set_http_client(http)
        try:
            async with asyncio.timeout(10):
                responses = await asyncio.gather(*(client.get(p) for p in paths))
        finally:
            mirror.set_http_client(None)

    assert [r.status_code for r in responses] == [200] * concurrency
    assert peak == concurrency
    # All 20 concurrent publishes on one channel hold only 1 Postgres connection.
    assert checkedout_at_peak == 1
    assert reports == []
