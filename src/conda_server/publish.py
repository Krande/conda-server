"""Every write to a channel's published index, behind one lock.

A channel's repodata.json is rewritten by several actors: an upload
merges its records in, a delete takes one out, and a reindex replaces
the whole file from what it finds in storage. Each of them reads the
index, changes it and writes it back, so any two running at once can
lose work: a reindex that listed storage just before an upload landed
writes back an index without that upload, and then deletes its row
because the index no longer lists it. Taking :func:`channel_write_lock`
around every such read-modify-write is what makes them safe to overlap.

An archive becomes visible at its key under the same lock, because the
record describes its bytes: written outside, the bytes of one upload could
end up under the record of another. :func:`publish_staged` does it all in
one hold. Only the transfer to storage happens before, into an object
nothing can see yet (:func:`stage_one_package`), so a slow client or a
large archive does not keep other writers waiting.

Nothing here depends on the web framework, so the CLI reindex goes
through the same lock and the same metrics as the server does.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as _dt
import hashlib
import os
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import rattler
from sqlalchemy import Row, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from conda_server.db import get_engine, get_sessionmaker
from conda_server.indexer import (
    IndexResult,
    apply_about,
    invalidate_sharded_index,
    load_repodata_entries,
    reindex_channel,
    repodata_entry,
    upsert_version,
    write_repodata,
)
from conda_server.logging import get_logger
from conda_server.metrics import REINDEX_DURATION, REINDEX_RUNS, UPLOAD_BYTES, UPLOADS_TOTAL
from conda_server.mirror_listing import parse_conda_filename
from conda_server.models import Channel
from conda_server.package_about import PackageAbout, read_package_about
from conda_server.package_values import check_package_values
from conda_server.storage import WRITER_MEMORY, StagedObject, Storage

log = get_logger(__name__)

VALID_SUBDIRS = {
    "noarch",
    "linux-64",
    "linux-aarch64",
    "linux-ppc64le",
    "osx-64",
    "osx-arm64",
    "win-64",
}

# 1 MiB — balances write-call overhead against peak memory per upload.
UPLOAD_CHUNK = 1 * 1024 * 1024

#: A batch is published once the archives staged for it may keep this much
#: in memory (see ``StagedPackage.memory``). Several hundred small archives
#: fit, so their batch rewrites each index once; large ones go in pairs.
MAX_STAGED_MEMORY = 64 * 1024 * 1024

#: Objects made visible at once. The channel lock is held meanwhile, and a
#: small archive's bytes are only sent then.
_PUBLISH_CONCURRENCY = 8

#: First half of the two-key Postgres advisory lock taken per channel, so
#: these locks cannot collide with advisory locks taken by anything else
#: sharing the database. The second key is the channel id. ("cidx")
ADVISORY_LOCK_NAMESPACE = 0x63696478

#: How long one shared Postgres advisory-lock hold lets new in-process readers
#: piggyback before briefly draining to 0 so an exclusive waiter in another
#: process (such as ``delete_channel``) cannot be starved by steady traffic.
_SHARED_WAVE_SECONDS = 1.0

#: How long giving a shared lock back may take. That includes waiting for the
#: statement of a cancelled caller. After it the connection is dropped, which
#: ends its session on the server and with it the lock.
_RELEASE_SECONDS = 5.0

#: How long one step of dropping a connection may take before it is cut off.
_DROP_SECONDS = 2.0


async def _stop(task: asyncio.Task[Any]) -> None:
    """Cancel ``task`` and wait for its end.

    A cancelled statement first asks the server to end it, and only another
    cancellation makes it give up on a server that doesn't answer.
    """
    while not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=_DROP_SECONDS)


async def _bounded(work: Coroutine[Any, Any, None], seconds: float) -> None:
    """Run ``work`` for at most ``seconds``, plus the time it takes to stop it."""
    task = asyncio.create_task(work)
    try:
        await asyncio.wait({task}, timeout=seconds)
    finally:
        late = not task.done()
        await _stop(task)
    if late:
        raise TimeoutError(f"the database did not answer within {seconds:g} s")
    task.result()


async def _drop(conn: AsyncConnection) -> None:
    """End the session of ``conn`` and give its place in the pool back."""
    try:
        with contextlib.suppress(Exception):
            await _bounded(conn.invalidate(), _DROP_SECONDS)
    finally:
        with contextlib.suppress(Exception):
            await _bounded(conn.close(), _DROP_SECONDS)


async def _is_broken(conn: AsyncConnection) -> bool:
    """Whether the session of ``conn`` is gone, asked after a statement failed.

    The error alone doesn't tell: the one a terminated session sends can
    arrive before the driver notices that the connection is closed.
    """
    if conn.invalidated:
        return True
    try:
        await conn.execute(text("SELECT 1"))
    except Exception:
        return True
    return False


class _LockLost(Exception):
    """The connection with the shared lock broke before the check succeeded.

    ``error`` is what the caller's own check failed with, ``None`` if another
    caller found out while this one waited for its turn.
    """

    def __init__(self, error: Exception | None = None) -> None:
        super().__init__("the connection holding the shared channel lock is gone")
        self.error = error


class _SharedHold:
    """One connection with the shared advisory lock, and who relies on it."""

    def __init__(self) -> None:
        self.opening: asyncio.Task[None] | None = None
        #: Set once the lock is held.
        self.conn: AsyncConnection | None = None
        self.acquired_at = 0.0
        self.holders = 1
        self.broken = False
        #: Held while a statement runs on ``conn``, even if its caller is gone.
        self.query_lock = asyncio.Lock()
        self.statement: asyncio.Task[Any] | None = None
        #: Gives ``conn`` back, or drops it if it broke.
        self.closing: asyncio.Task[None] | None = None


class _ChannelLock:
    """In-process reader-writer lock for one channel.

    Multiple shared holders (mirror stores) run concurrently. Exclusive
    holders (uploads, package deletes, reindexes, channel deletion) wait for
    active shared holders and block new shared acquisitions while waiting so
    deletes are not starved by steady mirror traffic.

    On Postgres, active shared holders share one dedicated autocommit
    connection holding ``pg_advisory_lock_shared`` for the channel so
    concurrent stores neither serialize nor consume a pool connection each.
    Their checks run on that same connection, one at a time, so checking
    never requests a second connection from the pool. If steady traffic keeps
    the connection in use for ``_SHARED_WAVE_SECONDS``, new arrivals wait for
    the current wave to drain so a cross-process exclusive lock cannot be
    starved.

    The connection belongs to none of the holders. Opening it, each check and
    giving it back run in tasks of their own, because cancelling a statement
    ends the session, and the lock with it, for everyone. Once it is known to
    be broken it is dropped at once and nobody joins it any more: the next
    holder opens another. Those that began under it still count as active, so
    exclusive callers of this process wait for them too.

    State only changes between two awaits, so it needs no lock of its own;
    :meth:`_notify` wakes everyone who waits for a change.
    """

    def __init__(self, channel_id: int) -> None:
        self._params = {"namespace": ADVISORY_LOCK_NAMESPACE, "channel_id": channel_id}
        self._changed = asyncio.Event()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0
        #: The hold new shared callers join, if there is one.
        self._hold: _SharedHold | None = None
        self._releasing = False
        #: The event loop keeps only weak references to tasks.
        self._tasks: set[asyncio.Task[Any]] = set()

    @property
    def _waiters(self) -> int:
        """Truthy while an exclusive caller is queued."""
        return self._waiting_writers

    def _notify(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    def _spawn[T](self, work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def __aenter__(self) -> None:
        self._waiting_writers += 1
        try:
            while self._writer or self._readers or self._releasing:
                await self._changed.wait()
            self._writer = True
        finally:
            self._waiting_writers -= 1
            if not self._writer:
                self._notify()

    async def __aexit__(self, *_exc: object) -> None:
        self._writer = False
        self._notify()

    @contextlib.asynccontextmanager
    async def shared[T](
        self, engine: AsyncEngine, check: Callable[[AsyncConnection], Awaitable[T]] | None
    ) -> AsyncIterator[T | None]:
        failures = 0
        while True:
            hold = await self._join(engine)
            try:
                result = await self._run_check(hold, engine, check)
                break
            except _LockLost as lost:
                error = lost.error
                await self._leave(hold)
            except BaseException as exc:
                await self._leave(hold, exc)
                raise
            if error is not None:
                failures += 1
                if failures == 2:
                    raise error
        try:
            yield result
        except BaseException as exc:
            await self._leave(hold, exc)
            raise
        await self._leave(hold)

    def _must_wait(self) -> bool:
        """Whether a new shared caller may neither join a hold nor open one."""
        if self._writer or self._waiting_writers or self._releasing:
            return True
        hold = self._hold
        return hold is not None and (
            hold.conn is None or time.monotonic() - hold.acquired_at >= _SHARED_WAVE_SECONDS
        )

    async def _join(self, engine: AsyncEngine) -> _SharedHold | None:
        """Count the caller as active, on Postgres under a held advisory lock."""
        while self._must_wait():
            await self._changed.wait()
        self._readers += 1
        if engine.dialect.name != "postgresql":
            return None
        hold = self._hold
        if hold is not None:
            hold.holders += 1
            return hold
        hold = self._hold = _SharedHold()
        hold.opening = self._spawn(self._open(hold, engine))
        try:
            await asyncio.shield(hold.opening)
        except BaseException as exc:
            await self._leave(hold, exc)
            raise
        return hold

    async def _open(self, hold: _SharedHold, engine: AsyncEngine) -> None:
        # A connection that waited in the pool may have broken there. The
        # first failure makes the pool replace those, so the second is real.
        for last in (False, True):
            conn = await engine.connect()
            try:
                await conn.execution_options(isolation_level="AUTOCOMMIT")
                await conn.execute(
                    text("SELECT pg_advisory_lock_shared(:namespace, :channel_id)"), self._params
                )
            except BaseException as exc:
                try:
                    stale = not last and isinstance(exc, SQLAlchemyError) and await _is_broken(conn)
                finally:
                    await _drop(conn)
                if not stale:
                    raise
            else:
                hold.conn = conn
                hold.acquired_at = time.monotonic()
                self._notify()
                return

    async def _run_check[T](
        self,
        hold: _SharedHold | None,
        engine: AsyncEngine,
        check: Callable[[AsyncConnection], Awaitable[T]] | None,
    ) -> T | None:
        if check is None:
            return None
        if hold is None:
            async with engine.connect() as conn:
                return await check(conn)
        await hold.query_lock.acquire()
        if hold.broken:
            hold.query_lock.release()
            raise _LockLost
        statement = self._spawn(self._check_on(hold, check))
        statement.add_done_callback(lambda _task: hold.query_lock.release())
        hold.statement = statement
        return await asyncio.shield(statement)

    async def _check_on[T](
        self, hold: _SharedHold, check: Callable[[AsyncConnection], Awaitable[T]]
    ) -> T:
        assert hold.conn is not None
        try:
            return await check(hold.conn)
        except Exception as exc:
            if not await _is_broken(hold.conn):
                raise
            log.warning("publish.shared_lock_lost", **self._params, error=str(exc))
            hold.broken = True
            if self._hold is hold:
                self._hold = None
            if hold.closing is None:
                hold.closing = self._spawn(_drop(hold.conn))
            self._notify()
            raise _LockLost(exc) from exc

    async def _leave(self, hold: _SharedHold | None, exc: BaseException | None = None) -> None:
        """Stop counting the caller as active; the last one gives the lock back.

        Waits until that is done, and never raises because it failed. A
        cancelled caller (``exc``) doesn't wait: it goes on in the background.
        """
        self._readers -= 1
        if hold is not None:
            hold.holders -= 1
            if hold.holders == 0 and hold.closing is None:
                self._hold = None
                self._releasing = True
                hold.closing = self._spawn(self._release(hold))
        self._notify()
        if (
            hold is not None
            and hold.closing is not None
            and not isinstance(exc, asyncio.CancelledError)
        ):
            await asyncio.wait({hold.closing})

    async def _release(self, hold: _SharedHold) -> None:
        try:
            if hold.opening is not None:
                await _stop(hold.opening)
            if hold.conn is None:
                return  # never opened, and _open cleaned up
            returned = False
            try:
                await _bounded(self._unlock(hold, hold.conn), _RELEASE_SECONDS)
                returned = True
            except Exception as exc:
                log.warning("publish.shared_unlock_failed", **self._params, error=str(exc))
            finally:
                if not returned:
                    if hold.statement is not None:
                        await _stop(hold.statement)
                    await _drop(hold.conn)
        finally:
            self._releasing = False
            self._notify()

    async def _unlock(self, hold: _SharedHold, conn: AsyncConnection) -> None:
        # The statement of a cancelled caller may still run.
        async with hold.query_lock:
            await conn.execute(
                text("SELECT pg_advisory_unlock_shared(:namespace, :channel_id)"), self._params
            )
            await conn.close()


_PROCESS_LOCKS: dict[int, _ChannelLock] = {}


def _process_lock(channel_id: int) -> _ChannelLock:
    lock = _PROCESS_LOCKS.get(channel_id)
    if lock is None:
        lock = _PROCESS_LOCKS[channel_id] = _ChannelLock(channel_id)
    return lock


@contextlib.asynccontextmanager
async def channel_write_lock(session: AsyncSession, channel_id: int) -> AsyncIterator[None]:
    """Hold the exclusive right to rewrite or delete one channel.

    Two layers, because writers come from two places. Inside one server
    process a per-channel reader-writer lock orders coroutines: exclusive
    callers wait for active shared holders (see :func:`channel_shared_lock`)
    and other exclusive callers. On Postgres a transaction-scoped advisory
    lock also orders this process against other replicas and the CLI reindex.
    That lock is released when ``session``'s transaction ends, so callers
    should commit or roll back promptly after leaving the block; until then
    another process waits, which is the point.

    The wait can be long, so callers end the transaction of their earlier
    reads first: an open one keeps a connection of the pool all the while.

    SQLite has no advisory locks and is a single-process deployment, so
    there the in-process lock is the whole story.
    """
    async with _process_lock(channel_id):
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:namespace, :channel_id)"),
                {"namespace": ADVISORY_LOCK_NAMESPACE, "channel_id": channel_id},
            )
        yield


@contextlib.asynccontextmanager
async def channel_shared_lock[T](
    channel_id: int,
    check: Callable[[AsyncConnection], Awaitable[T]] | None = None,
    *,
    engine: AsyncEngine | None = None,
) -> AsyncIterator[T | None]:
    """Hold a shared lock on ``channel_id`` so channel deletion waits for this work.

    Multiple callers may hold it at once (for example concurrent mirror stores
    making staged objects visible), while :func:`channel_write_lock` waits for
    all active shared holders to finish and blocks new ones until it releases.

    ``check`` is a short read query, run under the lock before the block is
    entered; the block gets its result. On Postgres it runs on the connection
    already holding the advisory lock (avoiding a second pool checkout), and
    on SQLite on a short connection closed before the caller's I/O. If that
    shared connection turns out to be broken, ``check`` runs once more under a
    new lock, and a second failure is raised. So the block never starts
    without a check that succeeded while the lock was held. ``check`` may go
    on for a while after its caller was cancelled, and so must not rely on it.

    Leaving the block doesn't fail because the lock can't be given back: that
    is logged, and the connection dropped, which releases the lock.

    What this can't repair: if the connection dies while the block runs, the
    block goes on without the lock between processes, because the server
    releases it with the session. Exclusive callers of this process still wait
    for the block, those of another process no longer do.
    """
    async with _process_lock(channel_id).shared(engine or get_engine(), check) as result:
        yield result


class Readable(Protocol):
    """What :func:`stage_one_package` needs from an upload: chunked reads."""

    async def read(self, size: int = -1) -> bytes: ...


class PackageExists(Exception):
    """An upload that may not replace would have overwritten an archive."""


class ChannelGone(Exception):
    """The channel was deleted while work for it waited or ran."""


class MirrorChannel(Exception):
    """A mirror was asked for something only a channel with its own index can do."""


@dataclass(frozen=True)
class StoredPackage:
    """One archive on its way into the index, and what publishing it needs.

    Everything here is read from the spooled file while it is still on
    disk, because that is the only moment the bytes are local. Doing it
    then means publishing never has to fetch the archive back — which is
    what keeps an upload's cost proportional to the upload.
    """

    subdir: str
    filename: str
    size: int
    #: The repodata.json record, ready to merge into the subdir's index.
    record: dict[str, Any]
    about: PackageAbout


@dataclass(eq=False)
class StagedPackage:
    """An archive whose bytes are in storage but not visible at ``key`` yet.

    :func:`publish_staged` settles it and fills in the outcome.
    """

    package: StoredPackage
    key: str
    staged: StagedObject
    #: False: an archive already at the key is an error, not replaced.
    replace: bool
    name: str
    version: str
    build: str
    #: Whether an archive was at the key before.
    replaced: bool = False
    #: Why this one was not published; ``None`` if it was.
    error: Exception | None = None

    @property
    def memory(self) -> int:
        """Most its writer may keep in memory until this is settled."""
        return min(self.staged.size, WRITER_MEMORY)

    def outcome(self) -> dict[str, Any]:
        """The response fields of a published archive."""
        return {
            "status": "stored",
            "subdir": self.package.subdir,
            "size": self.package.size,
            "name": self.name,
            "version": self.version,
            "build": self.build,
            "replaced": self.replaced,
        }


async def stage_one_package(
    upload: Readable,
    channel: Channel,
    storage: Storage,
    filename: str,
    *,
    max_file_bytes: int,
    max_total_bytes: int,
    replace: bool = True,
    expected_sha256: str | None = None,
) -> StagedPackage:
    """Spool upload → temp file → read metadata via rattler → stream into storage.

    The archive is not visible afterwards: pass the result to
    :func:`publish_staged`, or abort ``staged``. Call this without the
    channel lock, it takes as long as the transfer. The temp file is
    always cleaned up, and only one exists at a time.

    Hashes are computed during the spool rather than by re-reading the
    file: repodata records carry sha256 and md5, the bytes are already
    streaming past, and the alternative is a second full pass over an
    archive that can be a gigabyte.

    Enforces two caps: ``max_file_bytes`` for this single file, and
    ``max_total_bytes`` as the remaining budget within the batch. Whichever
    fires first aborts the spool before the tmpfile grows further.

    ``replace=False`` refuses to overwrite an archive already at the key.
    :func:`publish_staged` decides that; raising :class:`PackageExists`
    here only saves the transfer when the archive is there already.
    ``expected_sha256`` rejects bytes that don't match the client's
    declared digest, before anything is written to storage.
    """
    if "/" in filename or ".." in filename or not filename:
        raise ValueError("invalid filename")
    if not filename.endswith((".conda", ".tar.bz2")):
        raise ValueError("unsupported format (expected .conda or .tar.bz2)")
    if parse_conda_filename(filename) is None:
        raise ValueError("filename must be <name>-<version>-<build>.<conda|tar.bz2>")

    # rattler reads from a filesystem path, so the upload has to be spooled
    # somewhere local. Keeps us off the memory path and lets us stream the
    # same file into object storage once the subdir is known.
    #
    # Deliberately the platform temp directory rather than a hardcoded
    # "/tmp": that honours TMPDIR, which is how a deployment points this at
    # a mounted volume instead of the container's own writable layer. Where
    # those bytes land is the operator's decision, and hardcoding the path
    # took it away from them.
    suffix = ".conda" if filename.endswith(".conda") else ".tar.bz2"
    fd, tmp_path = tempfile.mkstemp(suffix=suffix)
    try:
        spooled = 0
        sha = hashlib.sha256()
        md5 = hashlib.md5(usedforsecurity=False)
        with os.fdopen(fd, "wb") as tmp:
            while True:
                chunk = await upload.read(UPLOAD_CHUNK)
                if not chunk:
                    break
                spooled += len(chunk)
                if spooled > max_file_bytes:
                    raise ValueError(f"file exceeds {max_file_bytes // (1024 * 1024)} MiB limit")
                if spooled > max_total_bytes:
                    raise ValueError("request exceeds aggregate upload limit")
                sha.update(chunk)
                md5.update(chunk)
                tmp.write(chunk)

        if expected_sha256 is not None and sha.hexdigest() != expected_sha256.strip().lower():
            raise ValueError("sha256 of received bytes does not match the declared digest")

        try:
            index = rattler.IndexJson.from_package_archive(tmp_path)
        except Exception as exc:
            raise ValueError(f"cannot parse archive: {exc}") from exc

        subdir = index.subdir
        if subdir not in VALID_SUBDIRS:
            raise ValueError(f"archive declares subdir={subdir!r}, not a known conda subdir")
        check_package_values(package_name_str(index.name), index, filename)

        key = f"{channel.storage_prefix.strip('/')}/{subdir}/{filename}"

        async def _chunks():
            # Python file IO is sync but fast; using a plain loop keeps the
            # deps minimal (no aiofiles).
            with open(tmp_path, "rb") as f:
                while True:
                    c = f.read(UPLOAD_CHUNK)
                    if not c:
                        break
                    yield c

        if not replace and await storage.head(key) is not None:
            raise _exists_error(channel, subdir, filename)

        content_type = "application/x-conda" if filename.endswith(".conda") else "application/x-tar"
        staged = await storage.stage_stream(
            key,
            _chunks(),
            content_type=content_type,
            content_disposition=f'attachment; filename="{filename}"',
            # The record about to be published carries the hash of the
            # bytes we spooled; a different length in storage would mean it
            # describes an object that isn't there. Refused before the
            # object is published, so an archive already at the key stays.
            expected_size=spooled,
        )
        try:
            return StagedPackage(
                package=StoredPackage(
                    subdir=subdir,
                    filename=filename,
                    size=spooled,
                    record=repodata_entry(
                        index=index,
                        filename=filename,
                        size=spooled,
                        sha256=sha.hexdigest(),
                        md5=md5.hexdigest(),
                    ),
                    # Free here and expensive later: the archive is on local
                    # disk for exactly this long, and reading about.json now
                    # is what spares the backfill sweep from fetching it back
                    # out of object storage to render a homepage link.
                    about=read_package_about(tmp_path),
                ),
                key=key,
                staged=staged,
                replace=replace,
                name=package_name_str(index.name),
                version=str(index.version),
                build=str(index.build),
            )
        except BaseException:
            await staged.abort()
            raise
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)


def _exists_error(channel: Channel, subdir: str, filename: str) -> PackageExists:
    return PackageExists(f"{subdir}/{filename} already exists in {channel.name}")


async def publish_staged(
    session: AsyncSession,
    storage: Storage,
    channel: Channel,
    items: Sequence[StagedPackage],
    *,
    before_commit: Callable[[list[StagedPackage]], Awaitable[None]],
) -> None:
    """Publish staged archives and commit, in one hold of the channel lock.

    One file's failure is not the others': it is left in ``item.error``
    and the rest is published. ``before_commit`` gets the published ones,
    under the lock, to add rows of its own to the same transaction. Raises
    :class:`ChannelGone` if the channel was deleted meanwhile; its prefix
    is being cleared, or belongs to another channel by now. Whatever
    happens, no item is left unfinished.

    A failure after the archives became visible (the index write, the
    commit, a crash) leaves them stored under an index that lacks them or
    lists the ones they replaced. A reindex repairs that, with ``verify``
    if a replaced archive has the size of the old one.
    """
    try:
        async with channel_write_lock(session, channel.id):
            await require_channel(session, channel)
            await _make_visible(storage, channel, items)
            published = [item for item in items if item.error is None]
            if published:
                await publish_uploads(
                    session, storage, channel, [item.package for item in published]
                )
            await before_commit(published)
            await session.commit()
    except BaseException:
        # Ends the transaction, and with it the Postgres lock, now rather
        # than when the request is torn down.
        await session.rollback()
        raise
    finally:
        for item in items:
            await item.staged.abort()

    for item in published:
        UPLOADS_TOTAL.labels(channel=channel.name, subdir=item.package.subdir).inc()
        UPLOAD_BYTES.labels(channel=channel.name).inc(item.package.size)


async def require_channel(session: AsyncSession, channel: Channel) -> None:
    """Raise :class:`ChannelGone` unless ``channel`` still exists.

    Deleting a channel takes its write lock, so the answer holds as long
    as the caller has the lock.
    """
    columns = (Channel.id, Channel.name, Channel.storage_prefix, Channel.created_at)
    row = (await session.execute(select(*columns).where(Channel.id == channel.id))).one_or_none()
    if row is None or not is_same_channel(row, channel):
        raise ChannelGone(f"channel {channel.name!r} was deleted")


def is_same_channel(found: Channel | Row[Any], channel: Channel) -> bool:
    """Whether ``found``, read later, is still ``channel`` and not a new one.

    More than the id is compared because SQLite gives the id of a deleted
    row to the next one.
    """
    return (found.id, found.name, found.storage_prefix, found.created_at) == (
        channel.id,
        channel.name,
        channel.storage_prefix,
        channel.created_at,
    )


async def _make_visible(storage: Storage, channel: Channel, items: Sequence[StagedPackage]) -> None:
    """Publish the objects, or set ``item.error``. The caller holds the lock."""
    # The same file twice in one batch goes in order: the last one stays,
    # in storage as in the index, and reports that it replaced the first.
    by_key: dict[str, list[StagedPackage]] = {}
    for item in items:
        by_key.setdefault(item.key, []).append(item)
    limit = asyncio.Semaphore(_PUBLISH_CONCURRENCY)

    async def _publish_in_order(same_key: list[StagedPackage]) -> None:
        async with limit:
            for item in same_key:
                try:
                    # A re-upload replaces, which is worth reporting: CI
                    # that rebuilds a package under a stable version and
                    # build string does it on every run, and the response
                    # should tell that apart from a first publish.
                    item.replaced = await storage.head(item.key) is not None
                    if item.replaced and not item.replace:
                        raise _exists_error(channel, item.package.subdir, item.package.filename)
                    await item.staged.publish()
                except Exception as exc:
                    item.error = exc

    await asyncio.gather(*(_publish_in_order(same_key) for same_key in by_key.values()))


async def publish_uploads(
    session: AsyncSession,
    storage: Storage,
    channel: Channel,
    stored: list[StoredPackage],
) -> None:
    """Merge stored archives into repodata and the database.

    Cost is the size of the affected subdirs' indexes — a few hundred
    kilobytes of JSON — and no artifact is fetched, so publishing a small
    package stays a small operation no matter how large the channel has
    grown.

    Object storage is written before the database because it is what
    clients read. A crash between the two leaves a package listed and
    installable but missing from the server's own listing, which the next
    reindex repairs; the reverse order would leave the row claiming a
    package that no client can find.

    **A filename that already exists is replaced, record and row
    together.** The record is keyed by filename and is rewritten
    wholesale, so the index describes the bytes this upload just stored
    rather than the ones it displaced — an archive rebuilt under the same
    version+build-string has a genuinely different hash, and any handling
    that keeps the old record while taking the new bytes publishes a
    hash no client can reproduce.

    The caller holds :func:`channel_write_lock` until it has committed
    ``session``. Released earlier, a reindex could read the new records
    and insert the same rows itself, and this caller's commit would then
    fail on them.
    """
    prefix = channel.storage_prefix.strip("/")
    by_subdir: dict[str, list[StoredPackage]] = {}
    for item in stored:
        by_subdir.setdefault(item.subdir, []).append(item)

    for subdir, items in by_subdir.items():
        entries = await load_repodata_entries(storage, prefix, subdir)
        for item in items:
            entries[item.filename] = item.record
        await write_repodata(storage, prefix, subdir, entries)
        # repodata.json is not the only index in the subdir. The
        # sharded one a reindex leaves behind still advertises what
        # this upload just replaced, and it is the one pixi reads
        # first.
        await invalidate_sharded_index(storage, prefix, subdir)

    for item in stored:
        row = await upsert_version(session, channel, item.subdir, item.filename, item.record)
        apply_about(row, item.about)
    channel.repodata_updated_at = _dt.datetime.now(_dt.UTC)


def package_name_str(name: Any) -> str:
    """Extract the bare package-name string from a rattler PackageName.

    ``str(rattler.PackageName("foo"))`` returns ``'PackageName("foo")'``
    — its repr — not the underlying name. Use the explicit ``.source``
    accessor instead (it preserves the recipe's casing; ``.normalized``
    would lowercase, which is fine when comparing but loses the original
    spelling for display).
    """
    if hasattr(name, "source"):
        return name.source
    if hasattr(name, "normalized"):
        return name.normalized
    return str(name)


async def remove_records(
    storage: Storage, prefix: str, subdir: str, filenames: Iterable[str]
) -> int:
    """Drop records from one subdir's index. Returns how many were listed.

    The caller holds :func:`channel_write_lock` until it has committed.
    An index that does not
    list any of ``filenames`` is left untouched rather than rewritten.
    """
    entries = await load_repodata_entries(storage, prefix, subdir)
    removed = sum(1 for f in set(filenames) if entries.pop(f, None) is not None)
    if removed:
        await write_repodata(storage, prefix, subdir, entries)
        await invalidate_sharded_index(storage, prefix, subdir)
    return removed


async def run_reindex(
    session: AsyncSession,
    storage: Storage,
    channel: Channel,
    *,
    verify: bool = False,
) -> IndexResult:
    """Reindex a channel under its write lock, commit, and record metrics.

    The lock spans the whole pass (the index step, the database sync and
    the drift repair) and the commit, so no upload or delete can change
    the index between the moment it is read and the moment its rows are
    written. Failures are counted and re-raised: whoever asked for the
    reindex decides what a failure means for them. A deleted channel is not
    a failure: the run is counted as missing and raises :class:`ChannelGone`,
    before anything is written if the channel went while this waited for
    the lock.

    A mirror is refused with :class:`MirrorChannel` before anything is read,
    written or counted. Its index is the upstream's; one built here would
    list only the archives that happen to be cached, and look fresh.
    """
    if channel.mirror_url:
        raise MirrorChannel("cannot reindex a mirror channel")
    name = channel.name
    with REINDEX_DURATION.labels(channel=name).time():
        try:
            # Gives the connection back to the pool during the wait.
            await session.commit()
            async with channel_write_lock(session, channel.id):
                await require_channel(session, channel)
                outcome = await reindex_channel(session, storage, channel, verify=verify)
                await session.commit()
        except Exception as exc:
            await session.rollback()
            if isinstance(exc, ChannelGone) or await channel_is_gone(name):
                _count_missing(name)
                raise ChannelGone(f"channel {name!r} was deleted") from exc
            REINDEX_RUNS.labels(channel=name, result="failure").inc()
            raise
    REINDEX_RUNS.labels(channel=name, result="success").inc()
    log.info(
        "reindex.finished",
        channel=outcome.channel,
        added=outcome.added,
        updated=outcome.updated,
        removed=outcome.removed,
        repaired=outcome.repaired,
    )
    return outcome


def _count_missing(channel_name: str) -> None:
    log.warning("reindex.channel_missing", channel=channel_name)
    REINDEX_RUNS.labels(channel=channel_name, result="missing").inc()


async def run_reindex_by_name(
    channel_name: str, storage: Storage, *, verify: bool = False
) -> IndexResult | None:
    """:func:`run_reindex` in a session of its own. ``None`` if the channel is gone."""
    sm = get_sessionmaker()
    async with sm() as session:
        result = await session.execute(select(Channel).where(Channel.name == channel_name))
        channel = result.scalar_one_or_none()
        if channel is None:
            _count_missing(channel_name)
            return None
        try:
            return await run_reindex(session, storage, channel, verify=verify)
        except ChannelGone:
            return None


async def channel_is_gone(channel_name: str) -> bool:
    """Whether the channel was deleted, for work that failed while it ran.

    :func:`require_channel` keeps work that holds the write lock from
    starting on a deleted channel. This one tells afterwards why something
    failed that runs without the lock, or whose rows went some other way.

    By name, because SQLite gives the id of a deleted channel to a new one.
    ``False`` if the database can't say: the caller then handles the failure
    it has, which this one must not replace.
    """
    try:
        async with get_sessionmaker()() as session:
            found = await session.scalar(select(Channel.id).where(Channel.name == channel_name))
    except Exception as exc:
        log.warning("channel.lookup_failed", channel=channel_name, error=str(exc))
        return False
    return found is None
