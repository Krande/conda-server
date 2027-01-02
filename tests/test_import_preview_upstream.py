"""Upstream failures during import preview: status codes, truncated zstd, bad shards_base_url."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import msgpack
import pytest
import pytest_asyncio
import zstandard

from conda_server import import_preview
from conda_server import upstream_limits as limits
from conda_server.api import channel_imports
from tests.conftest import make_session_cookie
from tests.test_upstream import _seed_channel, _seed_user, _shard_for, _shards_index


class _StatusServer:
    """Local HTTP server that can serve status codes and raw bytes per path."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.statuses: dict[str, int] = {}
        self.default_status: int = 404
        self.requests: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.requests.append(self.path)
                if self.path in outer.statuses:
                    status = outer.statuses[self.path]
                    body = outer.objects.get(self.path, b"")
                elif self.path in outer.objects:
                    status = 200
                    body = outer.objects[self.path]
                else:
                    status = outer.default_status
                    body = b""
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command == "GET" and body:
                    with suppress(ConnectionError):
                        self.wfile.write(body)

            do_HEAD = do_GET

            def log_message(self, *args: object) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_port
        threading.Thread(target=self._httpd.serve_forever, args=(0.01,), daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def upstream_server():
    server = _StatusServer()
    yield server
    server.close()


@pytest.fixture
def reported(monkeypatch) -> list[Exception]:
    seen: list[Exception] = []
    monkeypatch.setattr(channel_imports, "report_exception", lambda exc, **_: seen.append(exc))
    monkeypatch.setattr(
        "conda_server.issue_report.middleware.report_exception", lambda exc, **_: seen.append(exc)
    )
    return seen


@pytest_asyncio.fixture
async def preview_client(app, client, allow, monkeypatch):
    monkeypatch.setattr(import_preview, "_slot", asyncio.Lock())
    allow("127.0.0.1")
    await _seed_channel("target", owner=await _seed_user())
    client.cookies.set("session", make_session_cookie("u-user"))

    async def _call(url: str, filename: str = "demo-1.0-0.conda", subdir: str = "linux-64"):
        return await client.post(
            "/api/channels/target/import/preview",
            json={
                "upstream_url": url,
                "packages": [{"subdir": subdir, "filename": filename}],
            },
        )

    return _call


def _repodata_json(depends: list[str] | None = None) -> bytes:
    return json.dumps(
        {
            "info": {"subdir": "linux-64"},
            "packages": {},
            "packages.conda": {
                "demo-1.0-0.conda": {
                    "name": "demo",
                    "version": "1.0",
                    "build": "0",
                    "build_number": 0,
                    "subdir": "linux-64",
                    "size": 10,
                    "depends": depends or [],
                }
            },
        }
    ).encode()


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_preview_upstream_unreachable(preview_client, reported):
    port = _unused_port()
    resp = await preview_client(f"http://127.0.0.1:{port}")
    assert resp.status_code == 502, resp.text
    assert "upstream" in resp.json()["detail"].lower()
    assert reported == []


async def test_preview_upstream_503_for_everything(preview_client, upstream_server, reported):
    upstream_server.default_status = 503
    resp = await preview_client(upstream_server.url)
    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"]
    assert "upstream" in detail.lower()
    assert "503" in detail
    assert reported == []


async def test_preview_upstream_503_for_shard(preview_client, upstream_server, reported):
    shard = _shard_for("demo", [{"version": "1.0", "build": "0", "subdir": "linux-64", "size": 10}])
    index_blob, shards_by_sha = _shards_index({"demo": shard})
    empty_index, _ = _shards_index({})
    upstream_server.objects["/linux-64/repodata_shards.msgpack.zst"] = index_blob
    upstream_server.objects["/noarch/repodata_shards.msgpack.zst"] = empty_index
    for sha_hex in shards_by_sha:
        upstream_server.statuses[f"/linux-64/{sha_hex}.msgpack.zst"] = 503

    resp = await preview_client(upstream_server.url)
    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"]
    assert "upstream" in detail.lower()
    assert "503" in detail
    assert reported == []


@pytest.mark.parametrize("cut", [-5, 5, 0])
async def test_preview_upstream_truncated_repodata_zst(
    preview_client, upstream_server, reported, cut
):
    compressed = zstandard.compress(_repodata_json())
    upstream_server.objects["/linux-64/repodata.json.zst"] = compressed[:cut]
    upstream_server.objects["/noarch/repodata.json"] = b'{"packages": {}, "packages.conda": {}}'

    resp = await preview_client(upstream_server.url)
    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"].lower()
    assert "upstream" in detail
    assert "zstd" in detail or "malformed" in detail
    assert reported == []


@pytest.mark.parametrize(
    "base",
    [b"\xff", 7, "ftp://files.example/", "file:///srv/", "http://[bad/"],
)
async def test_preview_upstream_invalid_shards_base_url(
    preview_client, upstream_server, reported, base
):
    raw_index = {
        "info": {"shards_base_url": base},
        "shards": {"demo": b"\x01" * 32},
    }
    upstream_server.objects["/linux-64/repodata_shards.msgpack.zst"] = zstandard.compress(
        msgpack.packb(raw_index, use_bin_type=True)
    )
    upstream_server.objects["/noarch/repodata_shards.msgpack.zst"] = _shards_index({})[0]

    resp = await preview_client(upstream_server.url)
    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"]
    assert "upstream" in detail.lower()
    assert "shards_base_url" in detail
    assert reported == []
    # Only shards index files were fetched, never a shard or monolithic repodata.
    assert all(p.endswith("repodata_shards.msgpack.zst") for p in upstream_server.requests)


@pytest.mark.parametrize("error_status", [429, 500, 502, 503])
async def test_preview_upstream_shards_index_transient_error_skips_monolithic(
    preview_client, upstream_server, reported, error_status
):
    upstream_server.statuses["/linux-64/repodata_shards.msgpack.zst"] = error_status
    upstream_server.objects["/linux-64/repodata.json"] = _repodata_json()
    upstream_server.objects["/noarch/repodata.json"] = b'{"packages": {}, "packages.conda": {}}'

    resp = await preview_client(upstream_server.url)
    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"]
    assert "upstream" in detail.lower()
    assert str(error_status) in detail
    assert reported == []
    assert "/linux-64/repodata.json" not in upstream_server.requests
    assert "/linux-64/repodata.json.zst" not in upstream_server.requests


@pytest.mark.parametrize("missing_status", [403, 404])
async def test_preview_upstream_shards_index_missing_falls_back(
    preview_client, upstream_server, reported, missing_status
):
    upstream_server.statuses["/linux-64/repodata_shards.msgpack.zst"] = missing_status
    upstream_server.statuses["/noarch/repodata_shards.msgpack.zst"] = missing_status
    upstream_server.objects["/linux-64/repodata.json.zst"] = zstandard.compress(_repodata_json())
    upstream_server.objects["/noarch/repodata.json"] = b'{"packages": {}, "packages.conda": {}}'

    resp = await preview_client(upstream_server.url)
    assert resp.status_code == 200, resp.text
    assert [p["filename"] for p in resp.json()["direct_requested"]] == ["demo-1.0-0.conda"]
    assert reported == []


async def test_preview_upstream_503_for_repodata_json_zst(
    preview_client, upstream_server, reported
):
    upstream_server.statuses["/linux-64/repodata.json.zst"] = 503
    upstream_server.objects["/linux-64/repodata.json"] = _repodata_json()
    upstream_server.objects["/noarch/repodata.json"] = b'{"packages": {}, "packages.conda": {}}'

    resp = await preview_client(upstream_server.url)
    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"]
    assert "upstream" in detail.lower()
    assert "503" in detail
    assert reported == []
    assert "/linux-64/repodata.json" not in upstream_server.requests


async def test_preview_unsolvable_spec_still_returns_422(preview_client, upstream_server, reported):
    shard = _shard_for(
        "demo",
        [
            {
                "version": "1.0",
                "build": "0",
                "subdir": "linux-64",
                "size": 10,
                "depends": ["nonexistent-pkg >=99"],
            }
        ],
    )
    index_blob, shards_by_sha = _shards_index({"demo": shard})
    empty_index, _ = _shards_index({})
    upstream_server.objects["/linux-64/repodata_shards.msgpack.zst"] = index_blob
    for sha_hex, shard_bytes in shards_by_sha.items():
        upstream_server.objects[f"/linux-64/{sha_hex}.msgpack.zst"] = shard_bytes
    upstream_server.objects["/noarch/repodata_shards.msgpack.zst"] = empty_index

    resp = await preview_client(upstream_server.url)
    assert resp.status_code == 422, resp.text
    assert "solve failed" in resp.json()["detail"].lower()
    assert reported == []


def test_zstd_writer_detects_truncation_at_every_offset():
    raw_json = _repodata_json()
    streamed = io.BytesIO()
    with zstandard.ZstdCompressor().stream_writer(streamed, closefd=False) as cw:
        cw.write(raw_json)
    first_frame = zstandard.ZstdCompressor().compress(raw_json[:20])
    second_frame = zstandard.ZstdCompressor().compress(raw_json[20:])
    incompressible = os.urandom(128)
    samples = [
        (raw_json, zstandard.ZstdCompressor().compress(raw_json), None),
        (raw_json, zstandard.ZstdCompressor(write_checksum=True).compress(raw_json), None),
        (raw_json, streamed.getvalue(), None),
        (raw_json, first_frame + second_frame, len(first_frame)),
        (incompressible, zstandard.ZstdCompressor().compress(incompressible), None),
    ]
    for expected, compressed, valid_boundary in samples:
        buf = io.BytesIO()
        writer = limits._ZstdWriter(buf)
        writer.write(compressed)
        writer.finish("linux-64/repodata.json.zst")
        assert buf.getvalue() == expected

        for cut in range(len(compressed)):
            if cut == valid_boundary:
                continue
            buf = io.BytesIO()
            writer = limits._ZstdWriter(buf)
            with (
                pytest.raises(limits.UpstreamAnswerRefused),
                limits.malformed("linux-64/repodata.json.zst"),
            ):
                writer.write(compressed[:cut])
                writer.finish("linux-64/repodata.json.zst")


def test_resolve_shards_base_url_strips_cross_host_credentials():
    same_host = limits.resolve_shards_base_url("https://user:pw@up.example", "linux-64", b"shards/")
    assert same_host == "https://user:pw@up.example/linux-64/shards/"

    other_host = limits.resolve_shards_base_url(
        "https://user:pw@up.example", "linux-64", b"https://other:secret@cdn.example/s"
    )
    assert other_host == "https://cdn.example/s/"

    for bad in (0, False, [], b"\xff", b"ftp://cdn.example/", b"http://[bad/"):
        with pytest.raises(limits.UpstreamAnswerRefused, match="shards_base_url"):
            limits.resolve_shards_base_url("https://up.example", "linux-64", bad)
