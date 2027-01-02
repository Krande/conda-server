"""Concurrent requests for one mirrored object share one bounded fetch.

Overlaps are forced: ``GatedStorage`` lets a set number of requests look at
the cache before any of them learns the result, and the upstream holds its
answers until the test releases them.
"""

from __future__ import annotations

import asyncio
import gc
import gzip
import os
import random
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from obstore.store import LocalStore
from sqlalchemy import delete, update

from conda_server import mirror
from conda_server import storage as storage_module
from conda_server.config import Settings, get_settings
from conda_server.db import get_sessionmaker
from conda_server.models import Channel
from conda_server.storage import ObstoreStorage

N = 8
REPODATA = "/ch/linux-64/repodata.json"
PACKAGE = "/ch/linux-64/foo-1.0-0.conda"
LIMIT = 1000


class GatedStorage(ObstoreStorage):
    """Holds back the answers of the first ``expected`` head calls until all are in."""

    expected = 0
    put_error: Exception | None = None

    def expect(self, count: int) -> None:
        self.expected = count
        self._seen = 0
        self._all_in = asyncio.Event()

    async def head(self, key):
        meta = await super().head(key)
        if self.expected and self._seen < self.expected:
            self._seen += 1
            if self._seen == self.expected:
                self._all_in.set()
            await self._all_in.wait()
        return meta

    async def stage_stream(self, key, chunks, **kwargs):
        if self.put_error is not None:
            raise self.put_error
        return await super().stage_stream(key, chunks, **kwargs)


class Body(httpx.AsyncByteStream):
    def __init__(self, chunks, error: Exception | None = None) -> None:
        self.chunks, self.error = chunks, error
        self.read = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += len(chunk)
            yield chunk
        if self.error is not None:
            raise self.error

    async def aclose(self) -> None:
        self.closed = True


class Upstream:
    """Answers with ``respond()`` once ``release`` is set; counts the calls."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.release = asyncio.Event()
        self.respond = lambda request: httpx.Response(200, content=b"body")
        self._called = asyncio.Condition()

    async def handler(self, request: httpx.Request) -> httpx.Response:
        async with self._called:
            self.calls.append(str(request.url))
            self._called.notify_all()
        await self.release.wait()
        return self.respond(request)

    async def called(self, count: int) -> None:
        async with asyncio.timeout(10), self._called:
            await self._called.wait_for(lambda: len(self.calls) >= count)


@pytest_asyncio.fixture
async def storage(app, tmp_path):
    s = GatedStorage(LocalStore(str(tmp_path)), supports_signing=False)
    storage_module.set_storage(s)
    yield s
    storage_module.reset_storage()


@pytest_asyncio.fixture
async def upstream(storage):
    stub = Upstream()
    logged: list[dict] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: logged.append(context))
    async with httpx.AsyncClient(transport=httpx.MockTransport(stub.handler)) as http:
        mirror.set_http_client(http)
        yield stub
        mirror.set_http_client(None)
    await asyncio.sleep(0)
    gc.collect()
    assert logged == []  # such as "Task exception was never retrieved"
    assert mirror._fetches == {}


@pytest.fixture
def limit(app, monkeypatch) -> int:
    monkeypatch.setattr(get_settings().mirror, "max_file_bytes", LIMIT)
    return LIMIT


async def _seed(name: str = "ch", url: str = "https://up.example", cache_seconds: int = 900):
    async with get_sessionmaker()() as session:
        session.add(
            Channel(
                name=name,
                storage_prefix=name,
                mirror_url=url,
                mirror_cache_seconds=cache_seconds,
            )
        )
        await session.commit()


def _files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def _expire(root: Path, path: str) -> None:
    os.utime(root / path.lstrip("/"), (1, 1))


def _start(client, path: str, count: int) -> list[asyncio.Task]:
    return [asyncio.create_task(client.get(path)) for _ in range(count)]


async def _round(client, storage, upstream, path: str, count: int = N) -> list:
    """``count`` requests that all miss before the upstream answers any."""
    upstream.release.clear()
    before = len(upstream.calls)
    storage.expect(count)
    requests = _start(client, path, count)
    await upstream.called(before + 1)
    upstream.release.set()
    return await asyncio.gather(*requests, return_exceptions=True)


# -------- sharing --------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [REPODATA, PACKAGE])
async def test_concurrent_misses_share_one_fetch(client, storage, upstream, path):
    await _seed()
    answers = await _round(client, storage, upstream, path)
    assert [(a.status_code, a.content) for a in answers] == [(200, b"body")] * N
    assert len(upstream.calls) == 1


@pytest.mark.asyncio
async def test_each_expiry_is_one_more_fetch(client, storage, upstream, tmp_path):
    await _seed()
    await _round(client, storage, upstream, REPODATA)
    _expire(tmp_path, REPODATA)
    upstream.respond = lambda request: httpx.Response(200, content=b"second")

    answers = await _round(client, storage, upstream, REPODATA)
    assert [a.content for a in answers] == [b"second"] * N
    assert len(upstream.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [REPODATA, PACKAGE])
async def test_a_miss_seen_before_a_fetch_ended_does_not_fetch_again(
    client, storage, upstream, monkeypatch, path
):
    await _seed()
    upstream.release.set()
    looked, resume = asyncio.Event(), asyncio.Event()
    head = storage.head

    async def slow_first_head(key):
        meta = await head(key)
        if not looked.is_set():
            looked.set()
            await resume.wait()
        return meta

    monkeypatch.setattr(storage, "head", slow_first_head)
    [late] = _start(client, path, 1)
    await looked.wait()
    assert (await client.get(path)).content == b"body"
    resume.set()
    assert (await late).content == b"body"
    assert len(upstream.calls) == 1


# -------- clients that leave, and shutdown -------------------------------


@pytest.mark.asyncio
async def test_others_are_answered_when_the_first_client_leaves(client, storage, upstream):
    await _seed()
    storage.expect(3)
    first, *others = _start(client, PACKAGE, 3)
    await upstream.called(1)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    upstream.release.set()
    assert [r.content for r in await asyncio.gather(*others)] == [b"body"] * 2
    assert len(upstream.calls) == 1


@pytest.mark.asyncio
async def test_fetch_stops_when_every_request_is_cancelled(client, storage, upstream, tmp_path):
    await _seed()
    storage.expect(3)
    requests = _start(client, PACKAGE, 3)
    await upstream.called(1)
    for request in requests:
        request.cancel()
    results = await asyncio.gather(*requests, return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in results)
    assert mirror._fetches == {}
    assert _files(tmp_path) == []

    upstream.release.set()
    assert (await client.get(PACKAGE)).content == b"body"
    assert len(upstream.calls) == 2


@pytest.mark.asyncio
async def test_shutdown_stops_a_fetch_in_progress(app, client, storage, upstream, tmp_path):
    await _seed()
    async with app.router.lifespan_context(app):
        storage.expect(2)
        requests = _start(client, PACKAGE, 2)
        await upstream.called(1)
    # The upstream never answered.
    async with asyncio.timeout(10):
        results = await asyncio.gather(*requests, return_exceptions=True)
    # Cancelled, or failing to close a session on the in-memory database that
    # the shutdown has closed: a server ends its requests before that.
    assert all(isinstance(r, BaseException) for r in results)
    assert _files(tmp_path) == []


# -------- failures -------------------------------------------------------


def _not_found(request):
    return httpx.Response(404)


def _refused(request):
    raise httpx.ConnectError("refused")


FAILURES = [
    pytest.param(_not_found, id="404"),
    pytest.param(lambda request: httpx.Response(500), id="500"),
    pytest.param(_refused, id="refused"),
    pytest.param(
        lambda request: httpx.Response(
            200, stream=Body([b"par"], error=httpx.RemoteProtocolError("cut off"))
        ),
        id="cut-off",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [REPODATA, PACKAGE])
@pytest.mark.parametrize("failure", FAILURES)
async def test_a_failure_reaches_every_waiter_and_is_not_remembered(
    client, storage, upstream, tmp_path, path, failure
):
    await _seed()
    succeed, upstream.respond = upstream.respond, failure
    answers = await _round(client, storage, upstream, path)
    expected = 404 if failure is _not_found else 502
    assert [a.status_code for a in answers] == [expected] * N
    assert len({a.content for a in answers}) == 1
    assert len(upstream.calls) == 1
    assert _files(tmp_path) == []

    upstream.respond = succeed
    answers = await _round(client, storage, upstream, path)
    assert [a.content for a in answers] == [b"body"] * N
    assert len(upstream.calls) == 2


@pytest.mark.asyncio
async def test_a_storage_failure_reaches_every_waiter(client, storage, upstream):
    await _seed()
    storage.put_error = OSError("disk full")
    answers = await _round(client, storage, upstream, PACKAGE)
    assert [str(a) for a in answers] == ["disk full"] * N  # a 500 from a real server
    assert len(upstream.calls) == 1

    storage.put_error = None
    assert (await client.get(PACKAGE)).content == b"body"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_stale_repodata_is_served_to_every_waiter(
    client, storage, upstream, tmp_path, failure
):
    await _seed()
    await storage.put(REPODATA.lstrip("/"), b"stale")
    _expire(tmp_path, REPODATA)
    upstream.respond = failure
    answers = await _round(client, storage, upstream, REPODATA)
    assert [(a.status_code, a.content) for a in answers] == [(200, b"stale")] * N
    assert len(upstream.calls) == 1


# -------- what is not shared ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "paths",
    [
        pytest.param([REPODATA, PACKAGE], id="files"),
        pytest.param([REPODATA, REPODATA.replace("linux-64", "noarch")], id="subdirs"),
        pytest.param([PACKAGE, PACKAGE.replace("/ch/", "/ch2/")], id="channels"),
    ],
)
async def test_different_objects_are_fetched_in_parallel(client, storage, upstream, paths):
    await _seed("ch", "https://up.example/a")
    await _seed("ch2", "https://up.example/b")
    upstream.respond = lambda request: httpx.Response(200, content=str(request.url).encode())
    requests = [asyncio.create_task(client.get(path)) for path in paths]
    await upstream.called(2)  # both, before either is answered
    upstream.release.set()
    answers = await asyncio.gather(*requests)
    assert {a.content.decode() for a in answers} == set(upstream.calls)
    assert len(upstream.calls) == 2


@pytest.mark.asyncio
async def test_a_changed_upstream_address_starts_its_own_fetch(client, storage, upstream):
    await _seed(url="https://old.example")
    requests = _start(client, PACKAGE, 1)
    await upstream.called(1)
    async with get_sessionmaker()() as session:
        await session.execute(update(Channel).values(mirror_url="https://new.example"))
        await session.commit()
    requests += _start(client, PACKAGE, 1)
    await upstream.called(2)
    upstream.release.set()
    assert [r.status_code for r in await asyncio.gather(*requests)] == [200, 200]
    assert [httpx.URL(u).host for u in upstream.calls] == ["old.example", "new.example"]


@pytest.mark.asyncio
async def test_channel_deleted_during_a_fetch(client, storage, upstream):
    await _seed()
    storage.expect(2)
    requests = _start(client, PACKAGE, 2)
    await upstream.called(1)
    async with get_sessionmaker()() as session:
        await session.execute(delete(Channel))
        await session.commit()
    upstream.release.set()
    assert [r.status_code for r in await asyncio.gather(*requests)] == [404] * 2
    assert await storage.head(PACKAGE.lstrip("/")) is None
    assert (await client.get(PACKAGE)).status_code == 404
    assert len(upstream.calls) == 1


# -------- size limit -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [REPODATA, PACKAGE])
async def test_announced_oversize_is_refused_before_the_transfer(
    client, storage, upstream, limit, tmp_path, path
):
    await _seed()
    body = Body([b"x" * (limit + 1)])
    upstream.respond = lambda request: httpx.Response(
        200, headers={"Content-Length": str(limit + 1)}, stream=body
    )
    answers = await _round(client, storage, upstream, path)
    assert [a.status_code for a in answers] == [502] * N
    assert str(limit) in answers[0].json()["detail"]
    assert len(upstream.calls) == 1
    assert (body.read, body.closed) == (0, True)
    assert _files(tmp_path) == []

    upstream.respond = lambda request: httpx.Response(200, content=b"x" * limit)
    assert (await client.get(path)).content == b"x" * limit


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [REPODATA, PACKAGE])
async def test_unannounced_oversize_is_cut_off(client, storage, upstream, limit, tmp_path, path):
    await _seed()
    mib = 1024 * 1024
    get_settings().mirror.max_file_bytes = 12 * mib  # past the first part of a multipart write
    body = Body(b"x" * mib for _ in range(64))
    upstream.respond = lambda request: httpx.Response(200, stream=body)
    answers = await _round(client, storage, upstream, path)
    assert [a.status_code for a in answers] == [502] * N
    assert len(upstream.calls) == 1
    assert body.read <= 14 * mib
    assert body.closed
    assert _files(tmp_path) == []


@pytest.mark.asyncio
async def test_compressed_transfer_counts_as_stored(client, storage, upstream, limit, tmp_path):
    await _seed()

    def compressed(data: bytes):
        return lambda request: httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, content=gzip.compress(data)
        )

    upstream.release.set()
    upstream.respond = compressed(b"x" * (limit + 1))  # a few bytes on the wire
    assert (await client.get(REPODATA)).status_code == 502
    assert _files(tmp_path) == []

    fits = random.Random(0).randbytes(limit)
    assert len(gzip.compress(fits)) > limit
    upstream.respond = compressed(fits)
    assert (await client.get(REPODATA)).content == fits


@pytest.mark.asyncio
@pytest.mark.parametrize("announced", [True, False])
async def test_oversized_refresh_keeps_and_serves_the_stale_repodata(
    client, storage, upstream, limit, tmp_path, announced
):
    await _seed()
    await storage.put(REPODATA.lstrip("/"), b"stale")
    _expire(tmp_path, REPODATA)
    headers = {"Content-Length": str(limit + 1)} if announced else {}
    upstream.respond = lambda request: httpx.Response(
        200, headers=headers, stream=Body([b"x" * (limit + 1)])
    )
    answers = await _round(client, storage, upstream, REPODATA)
    assert [(a.status_code, a.content) for a in answers] == [(200, b"stale")] * N
    assert len(upstream.calls) == 1
    assert _files(tmp_path) == [REPODATA.lstrip("/")]


def test_limit_is_read_from_the_prefixed_variable_only(monkeypatch):
    monkeypatch.setenv("MAX_FILE_BYTES", "7")
    assert Settings().mirror.max_file_bytes == 5 * 1024**3
    monkeypatch.setenv("CONDA_SERVER_MIRROR__MAX_FILE_BYTES", "8")
    assert Settings().mirror.max_file_bytes == 8
