"""A write to storage that breaks off leaves the key as it was.

Every streamed write (mirror fetches, imports, uploads) ends in
``put_stream``. When its source or the store fails, or the task is
cancelled, the key must keep what it held: nothing, or the complete earlier
object. The upstream here is a real socket server, because how a body that
stops early shows up is the HTTP client's doing and a mock would skip it.
"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace

import httpx
import obstore
import pytest
import pytest_asyncio
from obstore.store import LocalStore, MemoryStore

from conda_server import import_job, mirror, publish
from conda_server import storage as storage_module
from conda_server.db import get_sessionmaker
from conda_server.models import Channel
from conda_server.storage import ObstoreStorage

MIB = 1024 * 1024
KEY = "ch/linux-64/foo-1.0-0.conda"
#: Below obstore's 10 MiB write buffer (a single PUT), and above it (multipart).
SIZES = [pytest.param(2, id="buffered"), pytest.param(12, id="multipart")]


def _files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


async def _content(storage: ObstoreStorage, key: str = KEY) -> bytes | None:
    return None if await storage.head(key) is None else await storage.get(key)


@pytest.fixture(params=["local", "memory"])
def any_storage(request, tmp_path) -> ObstoreStorage:
    store = LocalStore(str(tmp_path)) if request.param == "local" else MemoryStore()
    return ObstoreStorage(store, supports_signing=False)


# -------- put_stream -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier", [None, b"earlier object"], ids=["new", "replacing"])
@pytest.mark.parametrize("mib", SIZES)
@pytest.mark.parametrize("how", ["raises", "cancelled"])
async def test_broken_off_put_stream_keeps_the_key_as_it_was(
    any_storage, tmp_path, how, mib, earlier
):
    if earlier is not None:
        await any_storage.put(KEY, earlier)
    files_before = _files(tmp_path)
    all_written = asyncio.Event()

    async def source():
        for _ in range(mib):
            yield b"x" * MIB
        # A reader meanwhile sees what was there before, too.
        assert await _content(any_storage) == earlier
        all_written.set()
        if how == "raises":
            raise ConnectionError("source broke off")
        await asyncio.Event().wait()

    task = asyncio.create_task(any_storage.put_stream(KEY, source()))
    if how == "raises":
        with pytest.raises(ConnectionError, match="source broke off"):
            await task
    else:
        await all_written.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert await _content(any_storage) == earlier
    assert _files(tmp_path) == files_before


@pytest.mark.asyncio
async def test_put_stream_reports_the_first_error_when_the_abort_fails_too(tmp_path, monkeypatch):
    storage = ObstoreStorage(LocalStore(str(tmp_path)), supports_signing=False)

    class BadWriter:
        async def write(self, chunk):
            raise OSError("write failed")

        async def __aexit__(self, *exc):
            raise OSError("abort failed")

        async def close(self):
            raise AssertionError("closing would publish the partial object")

    monkeypatch.setattr(obstore, "open_writer_async", lambda *a, **kw: BadWriter())

    async def source():
        yield b"x"

    with pytest.raises(OSError, match="write failed"):
        await storage.put_stream(KEY, source())


# -------- mirror ---------------------------------------------------------


class RawUpstream:
    """An HTTP server on a socket that gives one prepared response per request.

    Each closes its connection after the body, or what there is of it,
    except ``hangs_after``, which keeps it open without sending the rest.
    """

    def __init__(self) -> None:
        self.responses: list[tuple[bytes, bool]] = []
        self.requests = 0
        self.url = ""
        self._release = asyncio.Event()

    def full(self, body: bytes) -> None:
        self._add(body, len(body), hang=False)

    def drops_after(self, part: bytes, announced: int) -> None:
        self._add(part, announced, hang=False)

    def hangs_after(self, part: bytes, announced: int) -> None:
        self._add(part, announced, hang=True)

    def _add(self, body: bytes, announced: int, *, hang: bool) -> None:
        head = f"HTTP/1.1 200 OK\r\nContent-Length: {announced}\r\nConnection: close\r\n\r\n"
        self.responses.append((head.encode() + body, hang))

    async def _serve(self, reader, writer) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            self.requests += 1
            data, hang = self.responses.pop(0)
            writer.write(data)
            await writer.drain()
            if hang:
                await self._release.wait()
        except ConnectionError:
            pass  # the client went away first
        finally:
            writer.close()

    async def __aenter__(self) -> RawUpstream:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc) -> None:
        self._release.set()
        self._server.close()
        await self._server.wait_closed()


@pytest_asyncio.fixture
async def upstream():
    async with RawUpstream() as server, httpx.AsyncClient() as http:
        mirror.set_http_client(http)
        try:
            yield server
        finally:
            mirror.set_http_client(None)


class SignallingStorage(ObstoreStorage):
    """Tells when the first chunk of a streamed write has arrived."""

    first_chunk: asyncio.Event

    async def stage_stream(self, key, chunks, **kwargs):
        async def _signalled():
            async for chunk in chunks:
                self.first_chunk.set()
                yield chunk

        return await super().stage_stream(key, _signalled(), **kwargs)


@pytest_asyncio.fixture
async def storage(app, tmp_path):
    s = SignallingStorage(LocalStore(str(tmp_path)), supports_signing=False)
    s.first_chunk = asyncio.Event()
    storage_module.set_storage(s)
    yield s
    storage_module.reset_storage()


async def _seed_channel(**kwargs) -> Channel:
    async with get_sessionmaker()() as session:
        channel = Channel(name="ch", storage_prefix="ch", **kwargs)
        session.add(channel)
        await session.commit()
        await session.refresh(channel)
        return channel


@pytest.mark.asyncio
@pytest.mark.parametrize("mib", SIZES)
async def test_mirrored_package_cut_off_by_upstream_is_fetched_again(
    client, storage, upstream, tmp_path, mib
):
    body = bytes(range(256)) * (4096 * (mib + 1))
    upstream.drops_after(body[: mib * MIB], len(body))
    upstream.full(body)
    await _seed_channel(mirror_url=upstream.url)

    resp = await client.get(f"/{KEY}")
    assert resp.status_code == 502
    assert _files(tmp_path) == []

    resp = await client.get(f"/{KEY}")
    assert resp.status_code == 200
    assert resp.content == body
    assert upstream.requests == 2


@pytest.mark.asyncio
async def test_repodata_refresh_cut_off_by_upstream_keeps_the_earlier_copy(
    client, storage, upstream, monkeypatch
):
    key = "ch/linux-64/repodata.json"
    earlier = b'{"packages":{}}'
    upstream.drops_after(b'{"packages":', 1000)
    upstream.full(b'{"packages":{},"v":2}')
    # Nothing counts as fresh, so each request refreshes.
    await _seed_channel(mirror_url=upstream.url, mirror_cache_seconds=0)
    await storage.put(key, earlier)

    resp = await client.get(f"/{key}")
    assert resp.status_code == 200
    assert resp.content == earlier
    assert await storage.get(key) == earlier

    # Once the pause is over, the next request starts a try without waiting for it.
    monkeypatch.setattr(mirror, "_REFRESH_PAUSE", 0)
    resp = await client.get(f"/{key}")
    assert resp.content == earlier
    await asyncio.wait([fetch.task for fetch in mirror._fetches.values()], timeout=10)
    assert await storage.get(key) == b'{"packages":{},"v":2}'


@pytest.mark.asyncio
async def test_cancelled_mirror_download_leaves_nothing(client, storage, upstream, tmp_path):
    body = b"x" * (3 * MIB)
    upstream.hangs_after(body[: 2 * MIB], len(body))
    upstream.full(body)
    await _seed_channel(mirror_url=upstream.url)

    download = asyncio.create_task(client.get(f"/{KEY}"))
    await storage.first_chunk.wait()
    download.cancel()
    with pytest.raises(asyncio.CancelledError):
        await download
    assert _files(tmp_path) == []

    resp = await client.get(f"/{KEY}")
    assert resp.status_code == 200
    assert resp.content == body


# -------- import and upload ----------------------------------------------


def _index() -> SimpleNamespace:
    return SimpleNamespace(
        name="foo",
        version="1.0",
        build="0",
        subdir="linux-64",
        build_number=0,
        timestamp=None,
        depends=[],
        constrains=[],
    )


def _truncating_parse(path) -> SimpleNamespace:
    """Parse the spooled archive, which loses its second half meanwhile."""
    with open(path, "r+b") as f:
        f.truncate(MIB)
    return _index()


async def _import(storage, channel, body: bytes) -> int:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))
    async with httpx.AsyncClient(transport=transport) as http, get_sessionmaker()() as session:
        return await import_job._import_one_package(
            client=http,
            upstream_url="https://upstream.example",
            channel=channel,
            storage=storage,
            session=session,
            subdir="linux-64",
            filename="foo-1.0-0.conda",
            entry={},
            max_file_bytes=100 * MIB,
            max_total_bytes=100 * MIB,
        )


@pytest.mark.asyncio
async def test_import_into_a_failing_store_leaves_no_object(storage, tmp_path, monkeypatch):
    channel = await _seed_channel()
    monkeypatch.setattr(import_job.rattler.IndexJson, "from_package_archive", lambda path: _index())
    open_writer = obstore.open_writer_async

    class FailsOnSecondWrite:
        def __init__(self, *args, **kwargs) -> None:
            self._writer = open_writer(*args, **kwargs)
            self._writes = 0

        async def write(self, chunk):
            self._writes += 1
            if self._writes == 2:
                raise OSError("no space left")
            return await self._writer.write(chunk)

        async def close(self):
            await self._writer.close()

        async def __aexit__(self, *exc):
            await self._writer.__aexit__(*exc)

    monkeypatch.setattr(obstore, "open_writer_async", FailsOnSecondWrite)
    monkeypatch.setattr(import_job, "UPLOAD_CHUNK", MIB)

    with pytest.raises(OSError, match="no space left"):
        await _import(storage, channel, b"x" * (3 * MIB))
    assert _files(tmp_path) == []


@pytest.mark.asyncio
async def test_import_storing_fewer_bytes_than_spooled_fails(storage, tmp_path, monkeypatch):
    channel = await _seed_channel()
    monkeypatch.setattr(import_job.rattler.IndexJson, "from_package_archive", _truncating_parse)

    with pytest.raises(ValueError, match=f"{MIB} of {2 * MIB} bytes"):
        await _import(storage, channel, b"x" * (2 * MIB))
    assert _files(tmp_path) == []


@pytest.mark.asyncio
async def test_upload_storing_fewer_bytes_than_spooled_keeps_the_earlier_object(
    storage, monkeypatch
):
    channel = await _seed_channel()
    await storage.put(KEY, b"earlier object")
    monkeypatch.setattr(publish.rattler.IndexJson, "from_package_archive", _truncating_parse)

    class Upload:
        def __init__(self) -> None:
            self._body = io.BytesIO(b"x" * (2 * MIB))

        async def read(self, size: int = -1) -> bytes:
            return self._body.read(size)

    with pytest.raises(ValueError, match=f"{MIB} of {2 * MIB} bytes"):
        await publish.stage_one_package(
            Upload(),
            channel,
            storage,
            "foo-1.0-0.conda",
            max_file_bytes=100 * MIB,
            max_total_bytes=100 * MIB,
        )
    assert await storage.get(KEY) == b"earlier object"
