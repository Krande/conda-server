"""Backfill must skip versions deleted mid-run instead of aborting the pass.

``backfill_about_batch`` selects a batch of versions, reads their archives
from storage, and commits in chunks. While archives are being read, another
request or a reindex can delete one or more of those versions. The run must
skip the gone rows, save the surviving ones, and continue with the rest of
the batch — identically on SQLite and Postgres, whether one row or several
are in the chunk.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from sqlalchemy import Connection, delete, make_url, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from conda_server.backfill import _COMMIT_EVERY, BackfillStats, backfill_about_batch
from conda_server.config import DatabaseSettings, StorageSettings
from conda_server.db import Base, _build_engine
from conda_server.indexer import PACKAGE_SUFFIXES
from conda_server.models import Channel, Package, PackageVersion
from conda_server.storage import Storage, build_storage
from tests.test_package_about import FULL_ABOUT, make_conda

POSTGRES_URL = "CONDA_SERVER_TEST_POSTGRES_URL"
DOCS = FULL_ABOUT["doc_url"]


async def _run_admin(server: str, sql: str) -> None:
    engine = create_async_engine(server, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(sql)
    finally:
        await engine.dispose()


def _create_tables(conn: Connection) -> None:
    Base.metadata.create_all(conn)


@pytest.fixture(params=["sqlite", "postgres"])
async def db_sessionmaker(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[tuple[str, async_sessionmaker[AsyncSession]]]:
    """Two-connection-capable sessionmaker on SQLite (file) or Postgres."""
    kind: str = request.param
    server = db_name = None
    engine: AsyncEngine
    if kind == "sqlite":
        url = f"sqlite+aiosqlite:///{tmp_path / 'backfill.sqlite'}"
        engine = _build_engine(DatabaseSettings(url=url))
    else:
        address = os.environ.get(POSTGRES_URL)
        if not address:
            pytest.skip(f"{POSTGRES_URL} is not set")
        parsed = make_url(address).set(drivername="postgresql+asyncpg")
        server = parsed.render_as_string(hide_password=False)
        db_name = f"conda_server_test_{uuid.uuid4().hex}"
        url = parsed.set(database=db_name).render_as_string(hide_password=False)
        await _run_admin(server, f"CREATE DATABASE {db_name} TEMPLATE template0")
        engine = _build_engine(DatabaseSettings(url=url))

    try:
        async with engine.begin() as conn:
            await conn.run_sync(_create_tables)
        yield kind, async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        if server and db_name:
            await _run_admin(server, f"DROP DATABASE {db_name} WITH (FORCE)")


class _HookedStorage:
    """Runs an async hook before a chosen archive open."""

    def __init__(self, inner: Storage) -> None:
        self._inner = inner
        self._hooks: dict[int, Callable[[], object]] = {}
        self.archive_opens = 0

    def __getattr__(self, item: str):
        return getattr(self._inner, item)

    def on_open(self, n: int, hook: Callable[[], object]) -> None:
        """Schedule ``hook`` to run before the ``n``-th (1-based) archive open."""
        self._hooks[n] = hook

    async def _maybe_hook(self, key: str) -> None:
        if not key.endswith(PACKAGE_SUFFIXES):
            return
        self.archive_opens += 1
        hook = self._hooks.pop(self.archive_opens, None)
        if hook is not None:
            res = hook()
            if asyncio.iscoroutine(res):
                await res

    async def head(self, key: str):
        await self._maybe_hook(key)
        return await self._inner.head(key)

    def stream(self, key: str):
        async def _gen():
            await self._maybe_hook(key)
            async for chunk in self._inner.stream(key):
                yield chunk

        return _gen()


async def _seed(
    sm: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    count: int,
    *,
    name: str = "example",
) -> tuple[_HookedStorage, int, list[int]]:
    storage = _HookedStorage(
        build_storage(StorageSettings(backend="local", url=str(tmp_path / "sto")))
    )
    archive_bytes = make_conda(tmp_path / "template.conda", FULL_ABOUT).read_bytes()

    async with sm() as session:
        channel = Channel(name=name, storage_prefix=name)
        session.add(channel)
        await session.flush()
        pkg = Package(channel_id=channel.id, name="pkg-a")
        session.add(pkg)
        await session.flush()

        version_ids: list[int] = []
        for i in range(count):
            filename = f"pkg-a-1.{i}.0-h0.conda"
            await storage.put(f"{name}/linux-64/{filename}", archive_bytes)
            pv = PackageVersion(
                package_id=pkg.id,
                version=f"1.{i}.0",
                build="h0",
                build_number=0,
                subdir="linux-64",
                filename=filename,
                size=len(archive_bytes),
            )
            session.add(pv)
            await session.flush()
            version_ids.append(pv.id)
        await session.commit()
        return storage, channel.id, version_ids


@pytest.mark.asyncio
async def test_single_row_deleted_mid_run_is_skipped(db_sessionmaker, tmp_path):
    """Deleting the only row in a batch must not raise StaleDataError."""
    _kind, sm = db_sessionmaker
    storage, channel_id, version_ids = await _seed(sm, tmp_path, 1)

    async def delete_only_row() -> None:
        async with sm() as other:
            await other.execute(delete(PackageVersion).where(PackageVersion.id == version_ids[0]))
            await other.commit()

    storage.on_open(1, delete_only_row)

    async with sm() as session:
        chan = await session.get(Channel, channel_id)
        assert chan is not None
        stats = await backfill_about_batch(session, storage, chan, limit=10, concurrency=1)

    assert stats.inspected == 0
    assert stats.with_metadata == 0
    assert stats.failed == 0

    async with sm() as session:
        remaining = list((await session.execute(select(PackageVersion))).scalars())
        assert remaining == []


@pytest.mark.asyncio
async def test_one_of_several_rows_deleted_mid_run_saves_the_rest(db_sessionmaker, tmp_path):
    """Deleting one version in a multi-row batch must skip it and save the rest."""
    _kind, sm = db_sessionmaker
    storage, channel_id, version_ids = await _seed(sm, tmp_path, 3)
    deleted_id = version_ids[1]

    async def delete_middle_row() -> None:
        async with sm() as other:
            await other.execute(delete(PackageVersion).where(PackageVersion.id == deleted_id))
            await other.commit()

    storage.on_open(1, delete_middle_row)

    async with sm() as session:
        chan = await session.get(Channel, channel_id)
        assert chan is not None
        stats = await backfill_about_batch(session, storage, chan, limit=10, concurrency=1)

    assert stats.inspected == 2
    assert stats.with_metadata == 2
    assert stats.failed == 0

    async with sm() as session:
        rows = list(
            (await session.execute(select(PackageVersion).order_by(PackageVersion.id))).scalars()
        )
        assert [r.id for r in rows] == [version_ids[0], version_ids[2]]
        assert all(r.doc_url == DOCS for r in rows)
        assert all(r.about_fetched_at is not None for r in rows)


@pytest.mark.asyncio
async def test_all_rows_in_multi_row_batch_deleted_mid_run(db_sessionmaker, tmp_path):
    """Deleting every row in a multi-row batch finishes cleanly with zero inspected."""
    _kind, sm = db_sessionmaker
    storage, channel_id, version_ids = await _seed(sm, tmp_path, 3)

    async def delete_all_rows() -> None:
        async with sm() as other:
            await other.execute(delete(PackageVersion).where(PackageVersion.id.in_(version_ids)))
            await other.commit()

    storage.on_open(1, delete_all_rows)

    async with sm() as session:
        chan = await session.get(Channel, channel_id)
        assert chan is not None
        stats = await backfill_about_batch(session, storage, chan, limit=10, concurrency=1)

    assert stats.inspected == 0
    assert stats.with_metadata == 0
    assert stats.failed == 0


@pytest.mark.asyncio
async def test_deleted_row_in_first_chunk_does_not_stop_later_chunks(db_sessionmaker, tmp_path):
    """A deletion in chunk 1 must keep the rest of chunk 1 AND process chunk 2."""
    _kind, sm = db_sessionmaker
    total = _COMMIT_EVERY + 3
    storage, channel_id, version_ids = await _seed(sm, tmp_path, total)
    deleted_id = version_ids[0]

    async def delete_first_row() -> None:
        async with sm() as other:
            await other.execute(delete(PackageVersion).where(PackageVersion.id == deleted_id))
            await other.commit()

    storage.on_open(1, delete_first_row)

    progress_snapshots: list[tuple[int, int]] = []

    async def on_progress(s: BackfillStats) -> None:
        progress_snapshots.append((s.inspected, s.failed))

    async with sm() as session:
        chan = await session.get(Channel, channel_id)
        assert chan is not None
        stats = await backfill_about_batch(
            session,
            storage,
            chan,
            limit=total + 5,
            concurrency=1,
            on_progress=on_progress,
        )

    assert stats.inspected == total - 1
    assert stats.with_metadata == total - 1
    assert stats.failed == 0
    assert progress_snapshots == [(_COMMIT_EVERY - 1, 0), (total - 1, 0)]

    async with sm() as session:
        rows = list(
            (await session.execute(select(PackageVersion).order_by(PackageVersion.id))).scalars()
        )
        assert len(rows) == total - 1
        assert deleted_id not in {r.id for r in rows}
        assert all(r.doc_url == DOCS for r in rows)
        assert all(r.about_fetched_at is not None for r in rows)


@pytest.mark.asyncio
async def test_deleted_row_with_removed_archive_is_skipped_not_failed(db_sessionmaker, tmp_path):
    """Deleting a version and its archive skips it, while a live missing archive still fails."""
    _kind, sm = db_sessionmaker
    storage, channel_id, version_ids = await _seed(sm, tmp_path, 3)

    # Make row 2 a genuinely live row whose archive is missing from storage.
    await storage.delete("example/linux-64/pkg-a-1.2.0-h0.conda")

    # While reading row 0, delete row 1 from both DB and storage.
    async def delete_row_and_object() -> None:
        await storage.delete("example/linux-64/pkg-a-1.1.0-h0.conda")
        async with sm() as other:
            await other.execute(delete(PackageVersion).where(PackageVersion.id == version_ids[1]))
            await other.commit()

    storage.on_open(1, delete_row_and_object)

    async with sm() as session:
        chan = await session.get(Channel, channel_id)
        assert chan is not None
        stats = await backfill_about_batch(session, storage, chan, limit=10, concurrency=1)

    assert stats.inspected == 1
    assert stats.with_metadata == 1
    assert stats.failed == 1

    async with sm() as session:
        rows = {r.id: r for r in (await session.execute(select(PackageVersion))).scalars()}
        assert set(rows) == {version_ids[0], version_ids[2]}
        assert rows[version_ids[0]].doc_url == DOCS
        assert rows[version_ids[0]].about_fetched_at is not None
        assert rows[version_ids[2]].about_fetched_at is None


@pytest.mark.asyncio
async def test_sqlite_reused_version_id_is_not_overwritten(tmp_path):
    """On SQLite, a new row reusing a deleted row's id must not inherit its metadata."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'reuse.sqlite'}"
    engine = _build_engine(DatabaseSettings(url=url))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(_create_tables)
        sm = async_sessionmaker(engine, expire_on_commit=False)
        storage, channel_id, version_ids = await _seed(sm, tmp_path, 1)
        old_id = version_ids[0]

        async def replace_with_new_package_same_id() -> None:
            async with sm() as other:
                await other.execute(delete(PackageVersion).where(PackageVersion.id == old_id))
                new_pkg = Package(channel_id=channel_id, name="pkg-b")
                other.add(new_pkg)
                await other.flush()
                other.add(
                    PackageVersion(
                        id=old_id,
                        package_id=new_pkg.id,
                        version="2.0.0",
                        build="h0",
                        build_number=0,
                        subdir="linux-64",
                        filename="pkg-b-2.0.0-h0.conda",
                        size=10,
                    )
                )
                await other.commit()

        storage.on_open(1, replace_with_new_package_same_id)

        async with sm() as session:
            chan = await session.get(Channel, channel_id)
            assert chan is not None
            stats = await backfill_about_batch(session, storage, chan, limit=10, concurrency=1)

        assert stats.inspected == 0
        assert stats.with_metadata == 0
        assert stats.failed == 0

        async with sm() as session:
            replacement = await session.get(PackageVersion, old_id)
            assert replacement is not None
            assert replacement.filename == "pkg-b-2.0.0-h0.conda"
            assert replacement.doc_url is None
            assert replacement.about_fetched_at is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_unknown_update_rowcount_reconciles_live_rows(tmp_path):
    """When the driver reports rowcount == -1 (asyncpg executemany), counts stay exact."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'unknown_rc.sqlite'}"
    engine = _build_engine(DatabaseSettings(url=url))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(_create_tables)
        sm = async_sessionmaker(engine, expire_on_commit=False)
        storage, channel_id, version_ids = await _seed(sm, tmp_path, 3)

        async def delete_second() -> None:
            async with sm() as other:
                await other.execute(
                    delete(PackageVersion).where(PackageVersion.id == version_ids[1])
                )
                await other.commit()

        storage.on_open(1, delete_second)

        async with sm() as session:
            orig_execute = session.execute

            async def wrapped_execute(stmt, *args, **kwargs):
                res = await orig_execute(stmt, *args, **kwargs)
                if getattr(stmt, "is_update", False):

                    class _UnknownRowcount:
                        rowcount = -1

                    return _UnknownRowcount()
                return res

            session.execute = wrapped_execute  # type: ignore[method-assign]
            chan = await session.get(Channel, channel_id)
            assert chan is not None
            stats = await backfill_about_batch(session, storage, chan, limit=10, concurrency=1)

        assert stats.inspected == 2
        assert stats.with_metadata == 2
        assert stats.failed == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_deleted_package_cascade_mid_run_saves_other_packages(db_sessionmaker, tmp_path):
    """Deleting a whole package mid-run cascades its versions without stopping other packages."""
    _kind, sm = db_sessionmaker
    storage = _HookedStorage(
        build_storage(StorageSettings(backend="local", url=str(tmp_path / "sto")))
    )
    archive_bytes = make_conda(tmp_path / "template.conda", FULL_ABOUT).read_bytes()

    async with sm() as session:
        channel = Channel(name="example", storage_prefix="example")
        session.add(channel)
        await session.flush()
        pkg_gone = Package(channel_id=channel.id, name="pkg-gone")
        pkg_kept = Package(channel_id=channel.id, name="pkg-kept")
        session.add_all([pkg_gone, pkg_kept])
        await session.flush()

        for pkg in (pkg_gone, pkg_kept):
            filename = f"{pkg.name}-1.0.0-h0.conda"
            await storage.put(f"example/linux-64/{filename}", archive_bytes)
            session.add(
                PackageVersion(
                    package_id=pkg.id,
                    version="1.0.0",
                    build="h0",
                    build_number=0,
                    subdir="linux-64",
                    filename=filename,
                    size=len(archive_bytes),
                )
            )
        await session.commit()
        channel_id = channel.id
        gone_pkg_id = pkg_gone.id

    async def delete_package() -> None:
        async with sm() as other:
            await other.execute(delete(Package).where(Package.id == gone_pkg_id))
            await other.commit()

    storage.on_open(1, delete_package)

    async with sm() as session:
        chan = await session.get(Channel, channel_id)
        assert chan is not None
        stats = await backfill_about_batch(session, storage, chan, limit=10, concurrency=1)

    assert stats.inspected == 1
    assert stats.with_metadata == 1
    assert stats.failed == 0

    async with sm() as session:
        rows = list((await session.execute(select(PackageVersion))).scalars())
        assert len(rows) == 1
        assert rows[0].filename == "pkg-kept-1.0.0-h0.conda"
        assert rows[0].doc_url == DOCS
        assert rows[0].about_fetched_at is not None
