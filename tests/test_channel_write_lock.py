"""Every writer of a channel's index goes through one per-channel lock.

A reindex replaces repodata.json with what it found when it listed
storage. An upload that lands after that listing but before the write
would be dropped from the index, and then its row deleted because the
index no longer lists it. These tests pin the writers that must wait for
each other, the delete that must unlist before it answers, and the
metrics a CLI reindex must record like any other.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from conda_server import storage as storage_module
from conda_server.config import StorageSettings, get_settings
from conda_server.db import get_sessionmaker
from conda_server.metrics import REINDEX_RUNS
from conda_server.models import Channel, PackageVersion, User
from conda_server.publish import ADVISORY_LOCK_NAMESPACE, channel_write_lock
from conda_server.storage import build_storage
from tests.conftest import make_session_cookie

from .test_reindex_footprint import make_archive


class _GatedListing:
    """Delegates to a real storage; the first listing stalls after it is taken.

    The listing is read in full before the pause, so what the reindex
    goes on to publish is the snapshot from before anything that happens
    during the pause: the window in which a concurrent upload gets lost.
    """

    def __init__(self, inner) -> None:
        self._inner = inner
        self.listing = asyncio.Event()
        self.release = asyncio.Event()

    def __getattr__(self, item):
        return getattr(self._inner, item)

    async def list(self, prefix: str):
        snapshot = [meta async for meta in self._inner.list(prefix)]
        if not self.listing.is_set():
            self.listing.set()
            await self.release.wait()
        for meta in snapshot:
            yield meta


@pytest.fixture(autouse=True)
def _fresh_process_locks():
    """An asyncio.Lock binds to the loop it was first contended on.

    Each test runs on its own loop and channel ids restart at 1, so a lock
    left over from an earlier test would fail to acquire here.
    """
    from conda_server import publish

    publish._PROCESS_LOCKS.clear()
    yield
    publish._PROCESS_LOCKS.clear()


@pytest_asyncio.fixture
async def file_database(app, tmp_path):
    """A SQLite file instead of the shared in-memory database.

    The in-memory engine hands every session the same connection, so one
    session sees another's uncommitted rows and the race a lock exists
    for cannot happen. A file gives each session its own connection, as
    a deployment has.
    """
    from conda_server import db as db_module
    from conda_server.db import Base

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    previous = db_module._engine, db_module._sessionmaker
    db_module._engine = engine
    db_module._sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield
    finally:
        db_module._engine, db_module._sessionmaker = previous
        await engine.dispose()


@pytest.fixture
def local_storage(tmp_path):
    storage = build_storage(StorageSettings(backend="local", url=str(tmp_path / "objects")))
    storage_module.set_storage(storage)
    try:
        yield storage
    finally:
        storage_module.reset_storage()


async def _seed(channel_name: str) -> str:
    """An admin and an empty channel; returns the admin's session cookie."""
    sm = get_sessionmaker()
    async with sm() as session:
        session.add(User(subject="adm", email="adm@x", username="adm", role="admin"))
        session.add(Channel(name=channel_name, storage_prefix=channel_name))
        await session.commit()
    return make_session_cookie("adm")


async def _upload(client, cookie: str, channel: str, filename: str, blob: bytes):
    return await client.post(
        f"/api/channels/{channel}/packages",
        files=[("files", (filename, blob, "application/octet-stream"))],
        cookies={"session": cookie},
    )


async def _listed(storage, channel: str) -> set[str]:
    data = json.loads(await storage.get(f"{channel}/linux-64/repodata.json"))
    return set(data.get("packages.conda") or {}) | set(data.get("packages") or {})


async def _row_filenames() -> set[str]:
    sm = get_sessionmaker()
    async with sm() as session:
        return set((await session.execute(select(PackageVersion.filename))).scalars())


@pytest.mark.asyncio
async def test_upload_during_reindex_is_kept(app, client, local_storage, monkeypatch):
    from conda_server.api.channels import _reindex_background

    # The generic path is the one that lists storage through our API, so
    # it is the one whose listing can be held open here.
    monkeypatch.setattr(get_settings().storage, "backend", "gcs")
    gated = _GatedListing(local_storage)
    storage_module.set_storage(gated)

    cookie = await _seed("race")
    await local_storage.put(
        "race/linux-64/pkg-a-1.0.0-h0.conda", make_archive("1.0.0", payload_size=256)
    )

    reindex = asyncio.create_task(_reindex_background("race"))
    await gated.listing.wait()

    upload = asyncio.create_task(
        _upload(
            client, cookie, "race", "pkg-a-1.0.1-h0.conda", make_archive("1.0.1", payload_size=256)
        )
    )
    # Give the upload every chance to finish while the reindex is paused:
    # without the lock it would, and the reindex would then drop it.
    await asyncio.wait({upload}, timeout=0.5)
    gated.release.set()
    await reindex
    resp = await upload
    assert resp.status_code == 202, resp.text
    assert resp.json()["results"][0]["status"] == "stored"

    expected = {"pkg-a-1.0.0-h0.conda", "pkg-a-1.0.1-h0.conda"}
    assert await _listed(local_storage, "race") == expected
    assert await _row_filenames() == expected


@pytest.mark.asyncio
async def test_delete_unlists_before_it_answers(app, client, local_storage):
    cookie = await _seed("del")
    filename = "pkg-a-1.0.0-h0.conda"
    resp = await _upload(client, cookie, "del", filename, make_archive("1.0.0", payload_size=256))
    assert resp.status_code == 202, resp.text
    assert await _listed(local_storage, "del") == {filename}

    # No background reindex runs, so the index must already be right.
    with patch("conda_server.api.channels._reindex_background"):
        resp = await client.delete(
            f"/api/channels/del/packages/linux-64/{filename}", cookies={"session": cookie}
        )
    assert resp.status_code == 204, resp.text
    assert await _listed(local_storage, "del") == set()
    assert await local_storage.head(f"del/linux-64/{filename}") is None
    assert await _row_filenames() == set()


@pytest.mark.asyncio
async def test_cli_reindex_is_counted(app, local_storage, monkeypatch):
    from conda_server import cli

    await _seed("cli-ch")

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr("conda_server.indexer._reindex_local", _noop)
    # The command disposes the engine on exit; the test fixture owns it.
    monkeypatch.setattr(cli, "dispose_engine", _noop)

    counter = REINDEX_RUNS.labels(channel="cli-ch", result="success")
    before = counter._value.get()
    await cli._reindex("cli-ch")
    assert counter._value.get() == before + 1


@pytest.mark.asyncio
async def test_cli_reindex_failure_is_counted_and_raised(app, local_storage, monkeypatch):
    from conda_server import cli

    await _seed("cli-bad")

    async def _boom(*args, **kwargs):
        raise OSError("backend unavailable")

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr("conda_server.indexer._reindex_local", _boom)
    monkeypatch.setattr(cli, "dispose_engine", _noop)

    counter = REINDEX_RUNS.labels(channel="cli-bad", result="failure")
    before = counter._value.get()
    with pytest.raises(OSError):
        await cli._reindex("cli-bad")
    assert counter._value.get() == before + 1


def _mock_session(dialect: str) -> MagicMock:
    session = MagicMock()
    session.get_bind.return_value.dialect.name = dialect
    session.execute = AsyncMock()
    return session


@pytest.mark.asyncio
async def test_postgres_takes_a_namespaced_advisory_xact_lock():
    """The cross-process half of the lock, checked by the SQL it issues.

    The suite runs on SQLite, which has no advisory locks, so this checks
    the statement rather than its effect.
    """
    session = _mock_session("postgresql")
    async with channel_write_lock(session, 42):
        session.execute.assert_awaited_once()
    stmt, params = session.execute.await_args.args
    assert "pg_advisory_xact_lock(:namespace, :channel_id)" in str(stmt)
    assert params == {"namespace": ADVISORY_LOCK_NAMESPACE, "channel_id": 42}


@pytest.mark.asyncio
async def test_sqlite_uses_the_in_process_lock_only():
    session = _mock_session("sqlite")
    async with channel_write_lock(session, 42):
        pass
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_writers_to_one_channel_wait_for_each_other():
    session = _mock_session("sqlite")
    order: list[str] = []

    async def writer(tag: str) -> None:
        async with channel_write_lock(session, 7):
            order.append(f"{tag}-in")
            await asyncio.sleep(0.01)
            order.append(f"{tag}-out")

    await asyncio.gather(writer("a"), writer("b"))
    assert order == ["a-in", "a-out", "b-in", "b-out"]


@pytest.mark.asyncio
async def test_reindex_waits_for_an_upload_to_commit(
    app, client, local_storage, file_database, monkeypatch
):
    """The lock covers the upload's commit, not just its index write.

    A reindex that ran between the upload publishing and committing would
    read the new record and try to insert the same row itself: whichever
    of the two commits second fails on it. Both must succeed.
    """
    from conda_server.api import channels as channels_api
    from conda_server.api.channels import _reindex_background

    monkeypatch.setattr(get_settings().storage, "backend", "gcs")
    cookie = await _seed("commit")

    in_audit = asyncio.Event()
    release_audit = asyncio.Event()
    real_record_uploads = channels_api.record_uploads

    async def _slow_record_uploads(*args, **kwargs):
        in_audit.set()
        await release_audit.wait()
        await real_record_uploads(*args, **kwargs)

    monkeypatch.setattr(channels_api, "record_uploads", _slow_record_uploads)

    filename = "pkg-a-1.0.0-h0.conda"
    upload = asyncio.create_task(
        _upload(client, cookie, "commit", filename, make_archive("1.0.0", payload_size=256))
    )
    await in_audit.wait()

    succeeded = REINDEX_RUNS.labels(channel="commit", result="success")
    failed = REINDEX_RUNS.labels(channel="commit", result="failure")
    succeeded_before, failed_before = succeeded._value.get(), failed._value.get()

    reindex = asyncio.create_task(_reindex_background("commit"))
    # Without the lock held through the commit, the reindex finishes here.
    await asyncio.wait({reindex}, timeout=0.5)
    release_audit.set()
    resp = await upload
    await reindex

    assert resp.status_code == 202, resp.text
    assert resp.json()["results"][0]["status"] == "stored"
    sm = get_sessionmaker()
    async with sm() as session:
        rows = (
            (
                await session.execute(
                    select(PackageVersion).where(PackageVersion.filename == filename)
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert await _listed(local_storage, "commit") == {filename}
    assert failed._value.get() == failed_before
    assert succeeded._value.get() == succeeded_before + 1
