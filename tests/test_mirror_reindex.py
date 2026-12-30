"""A mirror's index is its upstream's, so a reindex must not replace it.

Indexing the archives a mirror happens to have cached would publish an index
of only those, and its new time stamp would make it count as fresh. These
tests pin that every way to ask for a reindex refuses a mirror and leaves the
cached index and the database as they were.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import typer
import zstandard
from sqlalchemy import func, select

from conda_server import cli, publish
from conda_server.api import channels as channels_api
from conda_server.config import get_settings
from conda_server.db import get_sessionmaker
from conda_server.metrics import REINDEX_DURATION, REINDEX_RUNS
from conda_server.models import AuditLog, Channel, Package, PackageVersion
from tests.conftest import make_session_cookie

from .test_channel_acl import _add_channel, _add_user, _grant
from .test_reindex_footprint import make_archive

UPSTREAM_INDEX = json.dumps(
    {
        "info": {"subdir": "linux-64"},
        "packages": {},
        "packages.conda": {
            f"pkg-a-1.0.{i}-h0.conda": {"name": "pkg-a", "version": f"1.0.{i}", "build": "h0"}
            for i in range(3)
        },
        "repodata_version": 1,
    }
).encode()
CACHED_INDEX = {
    "repodata.json": UPSTREAM_INDEX,
    "repodata.json.zst": zstandard.ZstdCompressor().compress(UPSTREAM_INDEX),
    "repodata_shards.msgpack.zst": b"upstream shard index",
}


@pytest.fixture
def objects(app, local_storage, tmp_path, monkeypatch) -> Path:
    """The storage directory, also where the local indexer looks for it."""
    publish._PROCESS_LOCKS.clear()
    root = tmp_path / "objects"
    monkeypatch.setattr(get_settings().storage, "url", str(root))
    monkeypatch.setattr(cli, "dispose_engine", AsyncMock())
    yield root
    publish._PROCESS_LOCKS.clear()


async def _seed_mirror(storage) -> Channel:
    """A mirror with its upstream's index and one archive in the cache."""
    channel = await _add_channel("mir", private=False, mirror_url="https://upstream.example")
    for name, data in CACHED_INDEX.items():
        await storage.put(f"mir/linux-64/{name}", data)
    await storage.put("mir/linux-64/pkg-a-1.0.0-h0.conda", make_archive("1.0.0", payload_size=64))
    return channel


def _files(root: Path) -> dict[str, tuple[bytes, int]]:
    """Every stored file with its bytes and time stamp (which decides freshness)."""
    return {
        str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in root.rglob("*")
        if p.is_file()
    }


async def _assert_database_untouched() -> None:
    async with get_sessionmaker()() as session:
        for model in (Package, PackageVersion, AuditLog):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
        assert await session.scalar(select(Channel.repodata_updated_at)) is None


def _metrics(channel: str) -> list[float]:
    runs = [
        REINDEX_RUNS.labels(channel=channel, result=result)._value.get()
        for result in ("success", "failure", "missing")
    ]
    return [*runs, REINDEX_DURATION.labels(channel=channel)._sum.get()]


@pytest.mark.asyncio
async def test_run_reindex_refuses_a_mirror(objects, local_storage):
    channel = await _seed_mirror(local_storage)
    files, metrics = _files(objects), _metrics("mir")

    async with get_sessionmaker()() as session:
        with pytest.raises(Exception, match="cannot reindex a mirror channel") as refusal:
            await publish.run_reindex(session, local_storage, channel)

    assert isinstance(refusal.value, publish.MirrorChannel)
    assert _files(objects) == files
    assert _metrics("mir") == metrics
    await _assert_database_untouched()


@pytest.mark.asyncio
@pytest.mark.parametrize("verify", [False, True])
async def test_route_refuses_a_mirror(objects, client, local_storage, monkeypatch, verify):
    channel = await _seed_mirror(local_storage)
    writer = await _add_user("writer", "writer@x")
    await _grant(channel, writer, "writer")
    files = _files(objects)
    background = AsyncMock(wraps=channels_api._reindex_background)
    monkeypatch.setattr(channels_api, "_reindex_background", background)

    resp = await client.post(
        "/api/channels/mir/reindex",
        params={"verify": verify},
        cookies={"session": make_session_cookie(writer.subject)},
    )

    assert _files(objects) == files
    assert resp.status_code == 400
    assert resp.json()["detail"] == "cannot reindex a mirror channel"
    background.assert_not_called()
    await _assert_database_untouched()


@pytest.mark.asyncio
async def test_route_checks_access_before_refusing_a_mirror(objects, client, local_storage):
    channel = await _seed_mirror(local_storage)
    reader = await _add_user("reader", "reader@x")
    await _grant(channel, reader, "reader")

    assert (await client.post("/api/channels/mir/reindex")).status_code == 401
    resp = await client.post(
        "/api/channels/mir/reindex", cookies={"session": make_session_cookie(reader.subject)}
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_cli_refuses_a_mirror(objects, local_storage, capsys):
    await _seed_mirror(local_storage)
    files = _files(objects)

    exit_code = 0
    try:
        await cli._reindex("mir")
    except typer.Exit as exc:
        exit_code = exc.exit_code

    assert _files(objects) == files
    assert exit_code == 1
    assert "cannot reindex a mirror channel: mir" in capsys.readouterr().out
    await _assert_database_untouched()


@pytest.mark.asyncio
async def test_background_refusal_is_not_reported_as_a_failure(objects, local_storage, monkeypatch):
    """The channel a queued reindex finds by name can be a mirror by then."""
    await _seed_mirror(local_storage)
    files = _files(objects)
    report = MagicMock()
    monkeypatch.setattr(channels_api, "report_exception", report)

    await channels_api._reindex_background("mir")

    assert _files(objects) == files
    report.assert_not_called()


@pytest.mark.asyncio
async def test_other_channels_still_reindex(objects, client, local_storage):
    channel = await _add_channel("own")
    writer = await _add_user("writer", "writer@x")
    await _grant(channel, writer, "writer")
    archive = "pkg-a-1.0.0-h0.conda"
    await local_storage.put(f"own/linux-64/{archive}", make_archive("1.0.0", payload_size=64))

    resp = await client.post(
        "/api/channels/own/reindex", cookies={"session": make_session_cookie(writer.subject)}
    )

    assert resp.status_code == 202
    index = json.loads(await local_storage.get("own/linux-64/repodata.json"))
    assert list(index["packages.conda"]) == [archive]
    async with get_sessionmaker()() as session:
        assert list(await session.scalars(select(PackageVersion.filename))) == [archive]
