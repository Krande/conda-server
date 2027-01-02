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

import httpx
import pytest
import pytest_asyncio
from obstore.store import LocalStore
from sqlalchemy import update

from conda_server import channel_storage, mirror, publish
from conda_server import storage as storage_module
from conda_server.db import get_sessionmaker
from conda_server.issue_report.reporter import reporter
from conda_server.models import Channel, User
from conda_server.storage import ObstoreStorage
from tests.conftest import make_session_cookie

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
