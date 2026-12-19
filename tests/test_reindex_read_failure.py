"""A reindex must not mistake an unreadable index for an empty one.

Syncing the database from repodata.json deletes every row the index no
longer lists. That is right when a subdir's index is genuinely absent,
and catastrophic when it exists but a read failed: the subdir looks
empty, every row in it is deleted, and the about metadata captured from
the archives goes with it. So an absent index still reads as empty, and
a present one that cannot be read or parsed stops the reindex before any
row is touched.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from conda_server.db import get_sessionmaker
from conda_server.indexer import (
    _reindex_via_metadata,
    _sync_db_from_repodata,
    reindex_channel,
)
from conda_server.models import Channel, PackageVersion

from .test_reindex_footprint import make_archive, watched  # noqa: F401

_FILENAMES = ("pkg-a-1.0.0-h0.conda", "pkg-a-1.0.1-h0.conda")


class _FlakyStorage:
    """Delegates to a real storage, but ``get`` fails for chosen keys."""

    def __init__(self, inner, unreadable: set[str]) -> None:
        self._inner = inner
        self.unreadable = unreadable

    def __getattr__(self, item):
        return getattr(self._inner, item)

    async def get(self, key: str) -> bytes:
        if key in self.unreadable:
            raise OSError("backend unavailable")
        return await self._inner.get(key)


async def _seed(storage, name: str) -> Channel:
    """Two published versions, with rows and about metadata captured."""
    for i, filename in enumerate(_FILENAMES):
        await storage.put(f"{name}/linux-64/{filename}", make_archive(f"1.0.{i}", payload_size=256))

    sm = get_sessionmaker()
    async with sm() as session:
        channel = Channel(name=name, storage_prefix=name)
        session.add(channel)
        await session.commit()
        await _reindex_via_metadata(session, storage, channel)
        await _sync_db_from_repodata(session, storage, channel)
        await session.commit()
        return channel


async def _rows() -> dict[str, tuple]:
    sm = get_sessionmaker()
    async with sm() as session:
        result = await session.execute(select(PackageVersion))
        return {
            r.filename: (r.sha256, r.summary, r.home, r.description, r.about_fetched_at)
            for r in result.scalars()
        }


@pytest.mark.asyncio
async def test_unreadable_repodata_aborts_reindex_and_keeps_every_row(app, watched):  # noqa: F811
    storage, _ = watched
    channel = await _seed(storage, "flaky")
    before = await _rows()
    assert set(before) == set(_FILENAMES)
    # The about metadata is captured for the newest version only; it is
    # what a wrongful delete would lose for good.
    latest = before[_FILENAMES[-1]]
    assert latest[1] and latest[4] is not None

    flaky = _FlakyStorage(storage, {"flaky/linux-64/repodata.json"})
    sm = get_sessionmaker()
    async with sm() as session:
        channel = await session.merge(channel)
        with pytest.raises(OSError):
            await _sync_db_from_repodata(session, flaky, channel)
        # Nothing may have been staged for the caller to commit by mistake.
        assert not session.new and not session.deleted and not session.dirty

    assert await _rows() == before


@pytest.mark.asyncio
async def test_unreadable_repodata_fails_the_whole_reindex(app, watched, monkeypatch):  # noqa: F811
    storage, _ = watched

    async def _noop(settings, chan):
        return None

    monkeypatch.setattr("conda_server.indexer._reindex_local", _noop)

    channel = await _seed(storage, "whole")
    before = await _rows()

    flaky = _FlakyStorage(storage, {"whole/linux-64/repodata.json"})
    sm = get_sessionmaker()
    async with sm() as session:
        channel = await session.merge(channel)
        with pytest.raises(OSError):
            await reindex_channel(session, flaky, channel)

    assert await _rows() == before


@pytest.mark.asyncio
async def test_unparseable_repodata_aborts_without_deleting(app, watched):  # noqa: F811
    storage, _ = watched
    channel = await _seed(storage, "garbled")
    before = await _rows()

    await storage.put("garbled/linux-64/repodata.json", b"{not json")
    sm = get_sessionmaker()
    async with sm() as session:
        channel = await session.merge(channel)
        with pytest.raises(ValueError):
            await _sync_db_from_repodata(session, storage, channel)

    assert await _rows() == before


@pytest.mark.asyncio
async def test_absent_repodata_still_reads_as_an_empty_subdir(app, watched):  # noqa: F811
    """A channel nobody has indexed yet syncs to nothing, without error."""
    storage, _ = watched
    sm = get_sessionmaker()
    async with sm() as session:
        channel = Channel(name="fresh", storage_prefix="fresh")
        session.add(channel)
        await session.commit()
        stats = await _sync_db_from_repodata(session, storage, channel)
        await session.commit()

    assert stats == {"added": 0, "updated": 0, "removed": 0}
    assert await _rows() == {}
