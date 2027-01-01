"""Limits on what upstreams send: browsing, import preview, import and mirrors.

The limits are patched to small values, so that the answers stay small too.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
import tracemalloc
import zlib
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch

import httpx
import msgpack
import pytest
import pytest_asyncio
import zstandard
from sqlalchemy import func, select

from conda_server import (
    import_job,
    import_preview,
    import_preview_process,
    mirror,
    upstream_client,
    versions,
)
from conda_server import upstream_limits as limits
from conda_server.api import upstream as upstream_api
from conda_server.config import get_settings
from conda_server.db import get_sessionmaker
from conda_server.models import Channel, PackageVersion
from conda_server.versions import compare_versions
from tests.conftest import make_session_cookie
from tests.test_upstream import (
    _await_import_jobs,
    _msgpack_zst,
    _seed_channel,
    _seed_user,
    _shard_for,
    _shards_index,
    _stub_index,
)

KIB = 1024
MIB = 1024 * KIB
URL = "https://up.example"
INDEX = "/linux-64/repodata_shards.msgpack.zst"
ARCHIVE = "/linux-64/demo-1.0-0.conda"


class Body(httpx.AsyncByteStream):
    """Sends parts, as a network does, and counts what was asked of it."""

    def __init__(self, data: bytes, pause: float | None = None) -> None:
        self._data, self._pause = data, pause
        self.read = 0
        self.closed = False

    async def __aiter__(self):
        size = 1 if self._pause else 64 * KIB
        for start in range(0, len(self._data), size):
            if self._pause:
                await asyncio.sleep(self._pause)
            part = self._data[start : start + size]
            self.read += len(part)
            yield part

    async def aclose(self) -> None:
        self.closed = True


class Upstream:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.headers: dict[str, dict[str, str]] = {}
        self.status: dict[str, int] = {}
        self.pauses: dict[str, float] = {}
        self.requests: list[httpx.Request] = []
        self.bodies: dict[str, Body] = {}
        # The same files for the process of a preview, over the network.
        self.local_url = ""

    def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path not in self.files:
            return httpx.Response(404)
        body = self.bodies[path] = Body(self.files[path], self.pauses.get(path))
        return httpx.Response(
            self.status.get(path, 200), headers=self.headers.get(path), stream=body
        )

    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer one request on a connection, for a client in another process."""
        writer.transport.set_write_buffer_limits(0)
        with suppress(ConnectionError):
            method, path, _ = (await reader.readline()).decode().split()
            headers = []
            while (line := (await reader.readline()).strip()) != b"":
                name, value = line.split(b":", 1)
                headers.append((name, value.strip()))
            resp = self.respond(httpx.Request(method, f"{URL}{path}", headers=headers))
            head = [f"HTTP/1.1 {resp.status_code} x", "Connection: close"]
            head += [f"{name}: {value}" for name, value in resp.headers.items()]
            writer.write("\r\n".join([*head, "", ""]).encode())
            async for part in resp.stream:
                writer.write(part)
                await writer.drain()
        writer.close()

    def serve_shards(self, shards: dict[str, bytes], base: str = "") -> dict[str, str]:
        """Serve an index and its shards. Returns the shards' paths by package."""
        self.files[INDEX], by_hash = _shards_index(shards, base)
        self.files["/noarch/repodata_shards.msgpack.zst"] = _shards_index({})[0]
        paths = {}
        for (name, blob), digest in zip(shards.items(), by_hash, strict=True):
            paths[name] = f"/linux-64/{digest}.msgpack.zst"
            self.files[paths[name]] = blob
        return paths


@pytest_asyncio.fixture
async def upstream(app, tmp_path, monkeypatch, local_storage, preview_patches, allow):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    upstream_api._shards_cache.clear()
    stub = Upstream()
    allow("127.0.0.1")
    server = await asyncio.start_server(stub.serve, "127.0.0.1", 0)
    stub.local_url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    async with (
        server,
        httpx.AsyncClient(
            transport=httpx.MockTransport(stub.respond), follow_redirects=True
        ) as http,
    ):
        upstream_client.set_upstream_client(http)
        mirror.set_http_client(http)
        yield stub
        upstream_client.set_upstream_client(None)
        mirror.set_http_client(None)
    upstream_api._shards_cache.clear()


@pytest_asyncio.fixture
async def signed_in(client, upstream):
    await _seed_channel("target", owner=await _seed_user())
    client.cookies.set("session", make_session_cookie("u-user"))
    client.preview_url = upstream.local_url
    return client


@pytest.fixture
def reported(monkeypatch) -> list[Exception]:
    seen: list[Exception] = []

    def _report(exc, **_kwargs) -> None:
        seen.append(exc)

    monkeypatch.setattr(import_job, "report_exception", _report)
    monkeypatch.setattr(mirror, "report_exception", _report)
    return seen


async def _search(client, url: str = URL, name: str = "demo") -> httpx.Response:
    return await client.get(
        "/api/upstream/search", params={"url": url, "subdir": "linux-64", "name": name}
    )


async def _versions(client, url: str = URL) -> httpx.Response:
    return await client.get(
        "/api/upstream/versions", params={"url": url, "subdir": "linux-64", "name": "demo"}
    )


async def _preview(client) -> httpx.Response:
    return await client.post(
        "/api/channels/target/import/preview",
        json={
            "upstream_url": client.preview_url,
            "packages": [{"subdir": "linux-64", "filename": "demo-1.0-0.conda"}],
        },
    )


async def _preview_here(client) -> httpx.Response:
    """A preview that does its process's work in this one.

    What was read of an answer can be told exactly here, and memory measured.
    Over a network, some of what nobody reads is still on its way.
    """

    async def run(_url, solves, _directory) -> import_preview._Answer:
        request = {"url": URL, "solves": solves, "memory_bytes": None}
        return import_preview._Answer(**await import_preview_process.solve(request))

    with patch.object(import_preview, "_run", run):
        return await _preview(client)


async def _import(client) -> dict:
    resp = await client.post(
        "/api/channels/target/import",
        json={
            "upstream_url": URL,
            "packages": [{"subdir": "linux-64", "filename": "demo-1.0-0.conda"}],
        },
    )
    assert resp.status_code == 202, resp.text
    with patch(
        "rattler.IndexJson.from_package_archive", return_value=_stub_index("demo", "1.0", "0")
    ):
        await _await_import_jobs()
    return (await client.get(resp.json()["status_url"])).json()


async def _add_mirror() -> None:
    async with get_sessionmaker()() as session:
        session.add(Channel(name="mirrored", storage_prefix="mirrored", mirror_url=URL))
        await session.commit()


def _stored(tmp_path: Path) -> list[str]:
    root = tmp_path / "objects"
    return [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]


def _demo(depends: list[str] | None = None, **extra) -> bytes:
    record = {"version": "1.0", "build": "0", "subdir": "linux-64", "depends": depends or []}
    return _shard_for("demo", [record | extra])


def _record(name: str = "demo", **extra) -> dict:
    return {
        "name": name,
        "version": "1.0",
        "build": "0",
        "build_number": 0,
        "subdir": "linux-64",
        "depends": [],
        **extra,
    }


def _repodata(count: int = 1, **extra) -> bytes:
    names = ["demo", *(f"other{i}" for i in range(count - 1))]
    packages = {f"{name}-1.0-0.conda": _record(name, **extra) for name in names}
    return json.dumps({"packages": {}, "packages.conda": packages}).encode()


def _refused(resp: httpx.Response, *mentioned: object) -> None:
    assert resp.status_code == 502, resp.text
    for text in mentioned:
        assert str(text) in resp.json()["detail"]


class _Peak:
    """The most memory Python had allocated at once, on top of what it had before."""

    def __enter__(self) -> _Peak:
        tracemalloc.start()
        self._before = tracemalloc.get_traced_memory()[0]
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.bytes = tracemalloc.get_traced_memory()[1] - self._before
        tracemalloc.stop()


# --- shards and their index ----------------------------------------------


@pytest.mark.parametrize("ask", [_search, _preview])
async def test_index_over_the_unpacked_limit(signed_in, upstream, monkeypatch, ask):
    upstream.serve_shards({"demo": _demo()})
    upstream.files[INDEX] = _msgpack_zst({"info": {}, "shards": {}, "padding": "x" * 100 * KIB})
    monkeypatch.setattr(limits, "INDEX_BYTES", 10 * KIB)
    assert len(upstream.files[INDEX]) < KIB
    _refused(await ask(signed_in), "linux-64/repodata_shards.msgpack.zst", 10 * KIB, "unpacked")
    assert len(upstream_api._shards_cache) == 0


@pytest.mark.parametrize("ask", [_versions, _preview])
async def test_shard_over_the_unpacked_limit(signed_in, upstream, monkeypatch, ask):
    path = upstream.serve_shards({"demo": _demo(sha256="a" * 50 * KIB)})["demo"]
    monkeypatch.setattr(limits, "SHARD_BYTES", 10 * KIB)
    assert len(upstream.files[path]) < KIB
    _refused(await ask(signed_in), path[1:], 10 * KIB, "unpacked")


@pytest.mark.parametrize("announced", [True, False])
@pytest.mark.parametrize("ask", [_versions, _preview, _preview_here])
@pytest.mark.parametrize("which", ["index", "shard"])
async def test_the_rest_is_not_received(signed_in, upstream, monkeypatch, which, ask, announced):
    shard = upstream.serve_shards({"demo": _demo()})["demo"]
    path = shard if which == "shard" else INDEX
    upstream.files[path] = b"x" * 4 * MIB
    if announced:
        upstream.headers[path] = {"Content-Length": str(4 * MIB)}
    limit = "INDEX_BYTES" if which == "index" else "SHARD_RECEIVED_BYTES"
    monkeypatch.setattr(limits, limit, 100 * KIB)
    _refused(await ask(signed_in), path[1:], 100 * KIB)
    if ask is not _preview:
        body = upstream.bodies[path]
        assert body.read <= (0 if announced else 100 * KIB + 64 * KIB)
        assert body.closed


@pytest.mark.parametrize("ask", [_versions, _preview])
async def test_number_of_records_in_a_shard(signed_in, upstream, monkeypatch, ask):
    records = {f"demo-1.{i}-0.conda": {} for i in range(200)}
    path = upstream.serve_shards({"demo": _msgpack_zst({"packages.conda": records})})["demo"]
    monkeypatch.setattr(limits, "SHARD_RECORDS", 100)
    _refused(await ask(signed_in), path[1:], "100 records")


@pytest.mark.parametrize("ask", [_versions, _preview])
async def test_size_of_one_record(signed_in, upstream, monkeypatch, ask):
    path = upstream.serve_shards({"demo": _demo(depends=["dep"] * 1000)})["demo"]
    monkeypatch.setattr(limits, "RECORD_BYTES", 1000)
    _refused(await ask(signed_in), path[1:], 1000, "one record")


async def test_many_small_records_take_little_memory(signed_in, upstream):
    records = {f"demo-1.{i}-0.conda": {} for i in range(40_000)}
    upstream.serve_shards({"demo": _msgpack_zst({"packages.conda": records})})
    with _Peak() as peak:
        resp = await _versions(signed_in)
    assert resp.status_code == 200, resp.text
    assert (len(resp.json()["versions"]), resp.json()["truncated"]) == (200, True)
    assert peak.bytes < 40 * MIB


@pytest.mark.parametrize("ask", [_versions, _preview, _preview_here])
@pytest.mark.parametrize("which", ["index", "shard"])
async def test_lengths_without_data(signed_in, upstream, which, ask):
    """Lists that declare more values than follow, one in the other."""
    size = 100_000
    lists = (b"\xdd" + (size - 1000).to_bytes(4, "big")) * 100
    key = b"info" if which == "index" else b"packages.conda"
    raw = b"\x82" + msgpack.packb(key) + b"\x81" + msgpack.packb(b"demo-1.0-0.conda") + lists
    raw += msgpack.packb(b"x" * (size - len(raw)))
    blob = zstandard.compress(raw)
    shard = upstream.serve_shards({"demo": blob})["demo"]
    path = shard if which == "shard" else INDEX
    upstream.files[path] = blob
    with _Peak() as peak:
        resp = await ask(signed_in)
    _refused(resp, path[1:], "malformed")
    assert peak.bytes < 10 * MIB


@pytest.mark.parametrize("ask", [_versions, _preview, _preview_here])
@pytest.mark.parametrize("which", ["index", "shard"])
async def test_an_answer_that_takes_too_long(signed_in, upstream, monkeypatch, which, ask):
    shard = upstream.serve_shards({"demo": _demo()})["demo"]
    path = shard if which == "shard" else INDEX
    upstream.files[path] = b"x" * 50
    upstream.pauses[path] = 0.02
    monkeypatch.setattr(limits, "SMALL_FILE_SECONDS", 0.2)
    _refused(await ask(signed_in), path[1:], "0.2 seconds")
    assert upstream.bodies[path].read < 50
    if ask is not _preview:
        assert upstream.bodies[path].closed


async def test_index_and_shard_at_their_limits(signed_in, upstream, monkeypatch):
    path = upstream.serve_shards({"demo": _demo(depends=["dep >=1"])})["demo"]
    index, shard = upstream.files[INDEX], upstream.files[path]
    monkeypatch.setattr(limits, "INDEX_BYTES", max(len(index), len(zstandard.decompress(index))))
    monkeypatch.setattr(limits, "SHARD_RECEIVED_BYTES", len(shard))
    monkeypatch.setattr(limits, "SHARD_BYTES", len(zstandard.decompress(shard)))
    monkeypatch.setattr(limits, "SHARD_RECORDS", 2)  # the section and its record
    resp = await _versions(signed_in)
    assert resp.status_code == 200, resp.text
    assert [v["depends"] for v in resp.json()["versions"]] == [["dep >=1"]]


async def test_shard_sections_may_be_nil_or_unknown(signed_in, upstream):
    entry = {"demo-1.0-0.tar.bz2": _record()}
    shard = {"other": [{"a": 1}], "packages": entry, "packages.conda": None}
    upstream.serve_shards({"demo": _msgpack_zst(shard)})
    resp = await _versions(signed_in)
    assert [v["filename"] for v in resp.json()["versions"]] == ["demo-1.0-0.tar.bz2"]
    resp = await _preview(signed_in)
    assert resp.status_code == 200, resp.text


async def test_shard_without_any_package(signed_in, upstream):
    upstream.serve_shards({"demo": _msgpack_zst({})})
    assert (await _versions(signed_in)).json()["versions"] == []
    resp = await _preview(signed_in)
    assert resp.status_code == 422
    assert "No candidates" in resp.json()["detail"]


async def test_conda_archive_is_listed_before_its_tar_bz2(signed_in, upstream):
    shard = {
        "packages": {"demo-1.0-0.tar.bz2": _record()},
        "packages.conda": {"demo-1.0-0.conda": _record()},
    }
    upstream.serve_shards({"demo": _msgpack_zst(shard)})
    names = [v["filename"] for v in (await _versions(signed_in)).json()["versions"]]
    assert names == ["demo-1.0-0.conda", "demo-1.0-0.tar.bz2"]


def test_overlong_version_sorts_below_all_others():
    assert compare_versions("9" * 300, "0.1") == -1


def test_overlong_versions_are_not_cached():
    compare_versions("0.1", "0.2")
    before = versions._parse.cache_info().currsize
    for i in range(10):
        assert compare_versions(f"{i}" * 300, "0.1") == -1
    assert versions._parse.cache_info().currsize == before


# --- the cache of indexes --------------------------------------------------


async def test_cache_drops_the_oldest_index_for_a_new_one(signed_in, upstream, monkeypatch):
    upstream.serve_shards({"demo": _demo()})
    index = upstream.files[INDEX]
    hosts = [f"https://up{i}.example" for i in range(3)]
    size = len(zstandard.decompress(index)) + len(hosts[0]) + 1024
    monkeypatch.setattr(limits, "INDEX_CACHE_BYTES", 2 * size)
    for host in [*hosts, hosts[2], hosts[1], hosts[0]]:
        assert (await _search(signed_in, host)).status_code == 200
    asked = [request.url.host for request in upstream.requests]
    assert asked == ["up0.example", "up1.example", "up2.example", "up0.example"]
    assert len(upstream_api._shards_cache) == 2


async def test_cache_drops_expired_indexes(signed_in, upstream, monkeypatch):
    upstream.serve_shards({"demo": _demo()})
    await _search(signed_in, "https://up0.example")
    await _search(signed_in, "https://up1.example")
    assert len(upstream_api._shards_cache) == 2
    monkeypatch.setattr(upstream_api, "_SHARDS_INDEX_TTL_SECONDS", 0)
    assert len(upstream_api._shards_cache) == 0


# --- repodata.json in a preview --------------------------------------------


def _serve_repodata(upstream: Upstream, data: bytes, compressed: bool = True) -> str:
    """Serve ``data`` for linux-64 and an empty noarch. Returns its path."""
    path = "/linux-64/repodata.json.zst" if compressed else "/linux-64/repodata.json"
    upstream.files[path] = zstandard.compress(data) if compressed else data
    upstream.files["/noarch/repodata.json"] = b'{"packages": {}, "packages.conda": {}}'
    return path


@pytest.mark.parametrize("compressed", [True, False])
async def test_repodata_over_its_limit(signed_in, upstream, monkeypatch, tmp_path, compressed):
    path = _serve_repodata(upstream, _repodata(license="x" * 4 * MIB), compressed)
    monkeypatch.setattr(limits, "REPODATA_BYTES", 100 * KIB)
    _refused(await _preview(signed_in), path[1:], 100 * KIB)
    assert list((tmp_path / "tmp").iterdir()) == []
    _refused(await _preview_here(signed_in), path[1:], 100 * KIB)
    assert upstream.bodies[path].read <= 100 * KIB + 64 * KIB
    assert list((tmp_path / "tmp").glob("**/conda-upstream-*")) == []


async def test_entries_in_repodata(signed_in, upstream, monkeypatch):
    path = _serve_repodata(upstream, _repodata(count=300))
    monkeypatch.setattr(limits, "RECORD_BYTES", 1000)
    monkeypatch.setattr(limits, "REPODATA_ENTRIES", 200)
    _refused(await _preview(signed_in), path[1:], "200 entries")
    monkeypatch.setattr(limits, "REPODATA_ENTRIES", 320)
    assert (await _preview(signed_in)).status_code == 200


@pytest.mark.parametrize(
    ("limit", "unit"), [("PREVIEW_DISK_BYTES", "bytes on disk"), ("PREVIEW_ENTRIES", "entries")]
)
async def test_repodata_of_a_preview_together(
    signed_in, upstream, monkeypatch, tmp_path, limit, unit
):
    data = _repodata(count=5)
    _serve_repodata(upstream, data)
    upstream.files["/noarch/repodata.json"] = data
    path = tmp_path / "repodata.json"
    path.write_bytes(data)
    needed = 2 * (len(data) if unit == "bytes on disk" else limits._count_entries(path, "x"))
    monkeypatch.setattr(limits, limit, needed)
    assert (await _preview(signed_in)).status_code == 200
    monkeypatch.setattr(limits, limit, needed - 1)
    _refused(await _preview(signed_in), "one preview", unit)


LONG = "x" * 100 * KIB


@pytest.mark.parametrize(
    "data",
    [
        {"info": {"base_url": LONG}},
        {"info": {"base_url": "\n" * 50 * KIB}},
        {"packages.conda": {"demo-1.0-0.conda": _record(license=LONG)}},
        {"packages.conda": {"demo-1.0-0.conda": _record(depends=[LONG])}},
        {"packages.conda": {f"demo-1.0-{LONG}.conda": _record()}},
        {"removed": [f"demo-1.0-{LONG}.conda"]},
    ],
    ids=["base_url", "escapes", "license", "depends", "file name", "removed"],
)
async def test_long_string_in_repodata(signed_in, upstream, data):
    """Refused in a file with few entries too."""
    ordinary = json.loads(_repodata())
    path = _serve_repodata(upstream, json.dumps(ordinary | data).encode())
    _refused(await _preview(signed_in), path[1:], 64 * KIB, "one string")


async def test_long_string_in_repodata_that_is_cut_off(signed_in, upstream):
    path = _serve_repodata(upstream, b'{"info": {"base_url": "' + LONG.encode())
    _refused(await _preview(signed_in), path[1:], 64 * KIB, "one string")


async def test_small_repodata_with_info(signed_in, upstream):
    info = {"subdir": "linux-64", "base_url": "https://files.example/" + "x" * 1000}
    data = json.loads(_repodata()) | {"info": info, "removed": ["old-1.0-0.conda"]}
    _serve_repodata(upstream, json.dumps(data).encode())
    resp = await _preview(signed_in)
    assert resp.status_code == 200, resp.text
    assert [p["filename"] for p in resp.json()["direct_requested"]] == ["demo-1.0-0.conda"]


async def test_empty_repodata_is_no_channel(signed_in, upstream):
    _serve_repodata(upstream, b"", compressed=False)
    assert (await _preview(signed_in)).status_code == 422


async def test_shards_of_a_preview_together(signed_in, upstream, monkeypatch):
    dep = _msgpack_zst({"packages.conda": {"dep-1.0-0.conda": _record("dep", license="x" * 2000)}})
    upstream.serve_shards({"demo": _demo(depends=["dep"]), "dep": dep})
    monkeypatch.setattr(limits, "PREVIEW_SHARDS_BYTES", 5000)
    resp = await _preview(signed_in)
    assert resp.status_code == 200, resp.text
    monkeypatch.setattr(limits, "PREVIEW_SHARDS_BYTES", 2000)
    _refused(await _preview(signed_in), "shards for one preview", 2000)


async def test_repodata_that_is_not_zstd(signed_in, upstream):
    path = _serve_repodata(upstream, b"")
    upstream.files[path] = b"x" * 100
    _refused(await _preview(signed_in), path[1:], "malformed")


@pytest.mark.parametrize(
    ("data", "count"),
    [
        # The outer map, the key and bracket of a section too large to be one
        # record, two brackets that close them, and the entries.
        ({"packages": {f"a-{i}-0.conda": {"depends": ["b"]} for i in range(5000)}}, 5000),
        ({"packages": {f"a-{i}-0.conda": {"x": {"y": ['"}{', "\\"]}} for i in range(5000)}}, 5000),
        ({"packages": {f"a-{i}-0.conda": 0 for i in range(9000)}}, 9000),
        (
            {"info": {"subdir": "linux-64"}, "removed": [f"a-{i}-0.conda" for i in range(9000)]},
            9000,
        ),
        ({"v3": {"whl": {f"a-{i}-0.whl": {} for i in range(9000)}}}, 9000),
    ],
)
def test_counting_entries(tmp_path, data, count):
    path = tmp_path / "repodata.json"
    path.write_text(json.dumps(data))
    assert count <= limits._count_entries(path, "repodata.json") <= count + 10


@pytest.mark.parametrize("sections", [("packages",), ("packages.conda",), ("v3", "whl")])
def test_entries_of_a_small_section_count_each(tmp_path, sections):
    data = {f"a-{i}-0.conda": {} for i in range(100)}
    for section in reversed(sections):
        data = {section: data}
    path = tmp_path / "repodata.json"
    path.write_text(json.dumps(data))
    assert 100 <= limits._count_entries(path, "repodata.json") <= 110


# What a border between two steps may fall into. Each with its number of file
# names, at least so many entries have to be counted.
STEPPED = {
    "numbers": ('{"packages": [' + "1," * 40 + '1], "removed": ["a-1-0", "b-1-0"]}', 2),
    "blanks": ('{"packages": {' + " " * 50 + '"a-1-0"' + "\n" * 50 + ":" + " " * 50 + "{}}}", 1),
    "long string": ('{"removed": ["' + "a," * 40 + '", "b-1-0", "c-1-0"]}', 3),
    "quotes": ('{"removed": ["' + '\\"' * 40 + '", "b-1-0", "c-1-0"]}', 3),
    "backslashes": ('{"removed": ["' + "\\\\" * 40 + '", "b-1-0", "c-1-0"]}', 3),
    "brackets": ('{"removed": ["' + "{[" * 20 + "]}" * 20 + '", "b-1-0", "c-1-0"]}', 3),
    "escaped text": ('{"removed": ["' + '\\", \\"' * 20 + '", "b-1-0", "c-1-0"]}', 3),
    "records": (
        '{"packages": {"a-1-0": {"x": {"y": ["\\"}{", "\\\\"]}}, "b-1-0": {}, "c-1-0": 0}}',
        3,
    ),
}


@pytest.mark.parametrize("by_record", [False, True])
@pytest.mark.parametrize(("text", "names"), STEPPED.values(), ids=STEPPED)
def test_counting_in_steps(tmp_path, monkeypatch, text, names, by_record):
    json.loads(text)
    path = tmp_path / "repodata.json"
    path.write_text(text)
    if not by_record:
        monkeypatch.setattr(limits, "_RECORD", re.compile(rb"(?!)"))
    monkeypatch.setattr(limits, "_COUNT_STEP", 10 * len(text))
    at_once = limits._count_entries(path, "repodata.json")
    assert at_once >= names
    for step in range(2, 60):
        monkeypatch.setattr(limits, "_COUNT_STEP", step)
        assert limits._count_entries(path, "repodata.json") == at_once, step


def test_info_is_found_in_steps(tmp_path, monkeypatch):
    path = tmp_path / "repodata.json"
    info = json.dumps({f"key{i}": {} for i in range(100)})
    path.write_text('{"in\\u0066o"' + " " * 100 + ":" + " " * 100 + info + "}")
    monkeypatch.setattr(limits, "RECORD_BYTES", 1000)
    for step in range(2, 60):
        monkeypatch.setattr(limits, "_COUNT_STEP", step)
        with pytest.raises(limits.UpstreamTooLarge, match="info"):
            limits._count_entries(path, "repodata.json")


@pytest.mark.parametrize("rest", ["", "   ", '"a', '"a\\', "{", "[1, 2", '{"a": "'])
def test_counting_ends_with_a_truncated_file(tmp_path, monkeypatch, rest):
    path = tmp_path / "repodata.json"
    path.write_text('{"removed": ["a-1-0", ' + rest)
    for step in range(2, 10):
        monkeypatch.setattr(limits, "_COUNT_STEP", step)
        assert limits._count_entries(path, "repodata.json") >= 1


def test_each_match_ends_after_a_step(tmp_path, monkeypatch):
    """A match holds the interpreter lock, so its length is how long others wait."""
    spans: list[int] = []

    class Spy:
        def __init__(self, pattern: re.Pattern[bytes]) -> None:
            self._pattern = pattern

        def match(self, data, start=0, end=None):
            spans.append((len(data) if end is None else min(end, len(data))) - start)
            return self._pattern.match(data, start, len(data) if end is None else end)

    for name, value in list(vars(limits).items()):
        if isinstance(value, re.Pattern):
            monkeypatch.setattr(limits, name, Spy(value))
    path = tmp_path / "repodata.json"
    for run in ("1," * MIB + "1", " " * MIB, '"' + "a," * MIB + '"', '"' + "\\n" * MIB + '"'):
        path.write_text('{"packages": [' + run + "]}")
        with suppress(limits.UpstreamTooLarge):  # a string so long is refused
            limits._count_entries(path, "repodata.json")
    assert max(spans) <= 64 * KIB


def test_info_of_repodata_is_limited(tmp_path):
    path = tmp_path / "repodata.json"
    path.write_text(json.dumps({"info": {f"key{i}": {} for i in range(9000)}, "packages": {}}))
    with pytest.raises(limits.UpstreamTooLarge, match="info"):
        limits._count_entries(path, "repodata.json")


# --- compressed transfers --------------------------------------------------


REFUSED_ENCODINGS = [
    ("gzip, gzip", lambda data: gzip.compress(gzip.compress(data))),
    ("zstd", zstandard.compress),
    ("deflate", zlib.compress),
    ("br", bytes),  # refused before the body is looked at
]


@pytest.mark.parametrize(("encoding", "compress"), REFUSED_ENCODINGS)
@pytest.mark.parametrize("ask", [_versions, _preview, _preview_here])
async def test_index_in_another_encoding(signed_in, upstream, ask, encoding, compress):
    upstream.serve_shards({"demo": _demo()})
    upstream.files[INDEX] = compress(upstream.files[INDEX])
    upstream.headers[INDEX] = {"Content-Encoding": encoding}
    _refused(await ask(signed_in), INDEX[1:], encoding)
    if ask is not _preview:
        assert upstream.bodies[INDEX].read == 0


@pytest.mark.parametrize(("encoding", "compress"), REFUSED_ENCODINGS)
async def test_mirrored_file_in_another_encoding(
    signed_in, upstream, tmp_path, reported, encoding, compress
):
    await _add_mirror()
    upstream.files[ARCHIVE] = compress(b"archive")
    upstream.headers[ARCHIVE] = {"Content-Encoding": encoding}
    _refused(await signed_in.get(f"/mirrored{ARCHIVE}"), "demo-1.0-0.conda", encoding)
    assert (_stored(tmp_path), reported) == ([], [])


@pytest.mark.parametrize(("encoding", "compress"), REFUSED_ENCODINGS)
async def test_imported_file_in_another_encoding(
    signed_in, upstream, tmp_path, reported, encoding, compress
):
    upstream.files[ARCHIVE] = compress(b"archive")
    upstream.headers[ARCHIVE] = {"Content-Encoding": encoding}
    job = await _import(signed_in)
    assert (job["completed_count"], job["failed_count"]) == (0, 1)
    assert encoding in job["results"][0]["error"]
    assert (_stored(tmp_path), reported) == ([], [])


async def test_mirrored_file_over_the_limit_in_gzip(
    signed_in, upstream, tmp_path, monkeypatch, reported
):
    await _add_mirror()
    monkeypatch.setattr(get_settings().mirror, "max_file_bytes", 2 * MIB)
    upstream.files[ARCHIVE] = gzip.compress(bytes(50 * MIB))
    upstream.headers[ARCHIVE] = {"Content-Encoding": "gzip"}
    with _Peak() as peak:
        resp = await signed_in.get(f"/mirrored{ARCHIVE}")
    _refused(resp, "demo-1.0-0.conda", 2 * MIB, "unpacked")
    assert peak.bytes < 15 * MIB
    assert (_stored(tmp_path), reported) == ([], [])


async def test_imported_file_over_the_limit_in_gzip(
    signed_in, upstream, tmp_path, monkeypatch, reported
):
    monkeypatch.setattr(get_settings().upload, "max_file_bytes", 2 * MIB)
    upstream.files[ARCHIVE] = gzip.compress(bytes(50 * MIB))
    upstream.headers[ARCHIVE] = {"Content-Encoding": "gzip"}
    with _Peak() as peak:
        job = await _import(signed_in)
    assert (job["completed_count"], job["failed_count"]) == (0, 1)
    assert str(2 * MIB) in job["results"][0]["error"]
    assert "demo-1.0-0.conda" in job["results"][0]["error"]
    assert peak.bytes < 15 * MIB
    assert (_stored(tmp_path), reported) == ([], [])
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count()).select_from(PackageVersion)) == 0


async def test_only_gzip_is_asked_for(signed_in, upstream):
    await _add_mirror()
    upstream.serve_shards({"demo": _demo()})
    upstream.files[ARCHIVE] = b"archive"
    await _versions(signed_in)
    await _preview(signed_in)
    await signed_in.get(f"/mirrored{ARCHIVE}")
    await _import(signed_in)
    assert {request.headers["accept-encoding"] for request in upstream.requests} == {"gzip"}


@pytest.mark.parametrize("encoding", [None, "identity", "gzip", "GZIP", "x-gzip"])
async def test_ordinary_answers(signed_in, upstream, tmp_path, encoding):
    await _add_mirror()
    zipped = encoding not in (None, "identity")
    archive = bytes(range(256)) * 10 * KIB  # more than one piece
    path = upstream.serve_shards({"demo": _demo()})["demo"]
    upstream.files[ARCHIVE] = archive
    for name in (INDEX, path, ARCHIVE):
        if zipped:
            upstream.files[name] = gzip.compress(upstream.files[name])
        upstream.headers[name] = {"Content-Encoding": encoding} if encoding else {}

    assert (await _versions(signed_in)).json()["versions"][0]["version"] == "1.0"
    assert (await _preview(signed_in)).status_code == 200
    assert (await signed_in.get(f"/mirrored{ARCHIVE}")).content == archive
    job = await _import(signed_in)
    assert (job["completed_count"], job["failed_count"]) == (1, 0), job
    for channel in ("mirrored", "target"):
        assert (tmp_path / "objects" / channel / ARCHIVE[1:]).read_bytes() == archive


@pytest.mark.parametrize(
    "encoding", ["x-bzip2", "bzip2", "binary", "none", "utf-8", "none, binary"]
)
@pytest.mark.parametrize("zipped", [False, True])
async def test_labels_that_name_no_compression(signed_in, upstream, tmp_path, encoding, zipped):
    """Some servers label a file by its extension. Its bytes are taken as they are."""
    await _add_mirror()
    upstream.files[ARCHIVE] = archive = bytes(range(256)) * 10 * KIB
    path = upstream.serve_shards({"demo": _demo()})["demo"]
    for name in (INDEX, path, ARCHIVE):
        upstream.headers[name] = {"Content-Encoding": encoding + (", gzip" if zipped else "")}
        if zipped:
            upstream.files[name] = gzip.compress(upstream.files[name])

    resp = await _versions(signed_in)
    assert resp.status_code == 200, resp.text
    resp = await _preview(signed_in)
    assert resp.status_code == 200, resp.text
    assert (await signed_in.get(f"/mirrored{ARCHIVE}")).content == archive
    job = await _import(signed_in)
    assert (job["completed_count"], job["failed_count"]) == (1, 0), job
    for channel in ("mirrored", "target"):
        assert (tmp_path / "objects" / channel / ARCHIVE[1:]).read_bytes() == archive


@pytest.mark.parametrize("encoding", ["none", "x-bzip2, gzip"])
async def test_labelled_repodata(signed_in, upstream, encoding):
    path = _serve_repodata(upstream, _repodata())
    upstream.headers[path] = {"Content-Encoding": encoding}
    if "gzip" in encoding:
        upstream.files[path] = gzip.compress(upstream.files[path])
    resp = await _preview(signed_in)
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("announced", [True, False])
async def test_labelled_file_is_counted(signed_in, upstream, tmp_path, monkeypatch, announced):
    await _add_mirror()
    monkeypatch.setattr(get_settings().mirror, "max_file_bytes", 100 * KIB)
    upstream.files[ARCHIVE] = bytes(4 * MIB)
    upstream.headers[ARCHIVE] = {"Content-Encoding": "x-bzip2"}
    if announced:
        upstream.headers[ARCHIVE]["Content-Length"] = str(4 * MIB)
    _refused(await signed_in.get(f"/mirrored{ARCHIVE}"), "demo-1.0-0.conda", 100 * KIB)
    assert upstream.bodies[ARCHIVE].read <= (0 if announced else 100 * KIB + 64 * KIB)
    assert _stored(tmp_path) == []


async def test_incomplete_gzip_is_not_stored(signed_in, upstream, tmp_path):
    await _add_mirror()
    upstream.files[ARCHIVE] = gzip.compress(bytes(range(256)) * 100)[:-20]
    upstream.headers[ARCHIVE] = {"Content-Encoding": "gzip"}
    _refused(await signed_in.get(f"/mirrored{ARCHIVE}"), "demo-1.0-0.conda", "gzip")
    assert _stored(tmp_path) == []


class Parts(httpx.AsyncByteStream):
    def __init__(self, parts: list[bytes]) -> None:
        self._parts = parts

    async def __aiter__(self):
        for part in self._parts:
            yield part


async def _unzipped(parts: list[bytes], limit: int = MIB) -> bytes:
    response = httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=Parts(parts))
    return b"".join([piece async for piece in limits.read_body(response, "file", limit)])


def _in_parts(body: bytes) -> list[list[bytes]]:
    """``body`` in parts of each size, and in two parts divided at each position."""
    sizes = [[body[i : i + n] for i in range(0, len(body), n)] for n in range(1, len(body) + 1)]
    return sizes + [[body[:i], body[i:]] for i in range(1, len(body))]


@pytest.mark.parametrize("contents", [(b"first", b"second"), (b"one", b"", b"three")])
@pytest.mark.parametrize(
    "rest",
    [b"", bytes(5), b"\n", bytes(5) + gzip.compress(b"no member")],
    ids=["nothing", "zeros", "newline", "zeros and more"],
)
async def test_gzip_of_several_members(contents, rest):
    """What follows the last member, and doesn't start like one, is ignored."""
    body = b"".join(gzip.compress(content) for content in contents) + rest
    for parts in _in_parts(body):
        assert await _unzipped(parts) == b"".join(contents), [len(part) for part in parts]


async def test_gzip_with_its_last_member_cut_off():
    first, last = gzip.compress(b"first"), gzip.compress(b"last")
    for size in range(1, len(last)):
        for parts in ([first + last[:size]], [first, last[:size]]):
            with pytest.raises(limits.UpstreamAnswerRefused, match="in the middle"):
                await _unzipped(parts)


async def test_limit_is_for_all_gzip_members_together():
    member = gzip.compress(bytes(1000))
    assert await _unzipped([member * 2], limit=2000) == bytes(2000)
    with pytest.raises(limits.UpstreamTooLarge, match="1999 bytes unpacked"):
        await _unzipped([member, member], limit=1999)


async def test_other_work_goes_on_during_many_gzip_members():
    turns = 0

    async def _count_turns() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    counting = asyncio.create_task(_count_turns())
    members = [gzip.compress(b""), gzip.compress(b"a")] * 5000
    assert await _unzipped([b"".join(members)]) == b"a" * 5000
    counting.cancel()
    assert turns >= 50


async def test_mirrored_file_of_several_gzip_members(signed_in, upstream, tmp_path):
    await _add_mirror()
    contents = [bytes([i]) * MIB for i in range(3)]
    upstream.files[ARCHIVE] = b"".join(gzip.compress(content) for content in contents)
    upstream.headers[ARCHIVE] = {"Content-Encoding": "gzip"}
    assert (await signed_in.get(f"/mirrored{ARCHIVE}")).content == b"".join(contents)
    assert (tmp_path / "objects/mirrored" / ARCHIVE[1:]).read_bytes() == b"".join(contents)


# --- redirects and errors --------------------------------------------------


@pytest.mark.parametrize("status", [302, 500])
@pytest.mark.parametrize("which", ["index", "mirror"])
async def test_body_of_a_redirect_or_an_error_is_not_read(signed_in, upstream, which, status):
    await _add_mirror()
    upstream.serve_shards({"demo": _demo()})
    path = INDEX if which == "index" else ARCHIVE
    upstream.files["/moved"] = upstream.files[INDEX]
    upstream.files[path] = b"x" * 4 * MIB
    upstream.status[path] = status
    upstream.headers[path] = {"Location": "/moved"}
    resp = await (_search(signed_in) if which == "index" else signed_in.get(f"/mirrored{path}"))
    assert resp.status_code == (200 if status == 302 else 502)
    assert upstream.bodies[path].read <= 128 * KIB
    assert upstream.bodies[path].closed


async def test_number_of_redirects(signed_in, upstream):
    upstream.files[INDEX] = b""
    upstream.status[INDEX] = 302
    upstream.headers[INDEX] = {"Location": INDEX}
    _refused(await _search(signed_in), "redirects")
    assert len(upstream.requests) == limits.MAX_REDIRECTS + 1


async def test_credentials_stay_with_the_host_they_are_for(signed_in, upstream):
    upstream.serve_shards({"demo": _demo()})
    upstream.files["/second"] = upstream.files["/third"] = b""
    upstream.files["/last"] = upstream.files.pop(INDEX)
    upstream.files[INDEX] = b""
    hops = {
        INDEX: "/second",
        "/second": "https://a:b@other.example/third",
        "/third": "/last",
    }
    for path, target in hops.items():
        upstream.status[path] = 302
        upstream.headers[path] = {"Location": target}
    assert (await _search(signed_in, "https://user:pass@up.example")).status_code == 200
    assert upstream.paths() == [INDEX, "/second", "/third", "/last"]
    sent = ["authorization" in request.headers for request in upstream.requests]
    assert sent == [True, True, False, False]


async def test_all_clients_have_the_same_limits():
    mirror.set_http_client(None)
    upstream_client.set_upstream_client(None)
    checked = [mirror._get_redirect_client(), upstream_client.get_upstream_client()]
    clients = [mirror._get_client(), *checked]
    try:
        for client in clients:
            assert client.timeout == limits.TIMEOUT
            assert client.max_redirects == limits.MAX_REDIRECTS
        pools = [clients[0]._transport._pool, *(c._transport._direct._pool for c in checked)]
        assert len({id(pool) for pool in pools}) == 3
        for pool in pools:
            assert pool._max_connections == limits.CONNECTIONS.max_connections
            assert pool._max_keepalive_connections == limits.CONNECTIONS.max_keepalive_connections
    finally:
        await mirror.shutdown()
        await upstream_client.shutdown()
