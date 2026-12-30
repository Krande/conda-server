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
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import rattler
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from conda_server.db import get_sessionmaker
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
from conda_server.mirror_listing import parse_conda_filename, strip_archive_suffix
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

_PROCESS_LOCKS: dict[int, asyncio.Lock] = {}


def _process_lock(channel_id: int) -> asyncio.Lock:
    lock = _PROCESS_LOCKS.get(channel_id)
    if lock is None:
        lock = _PROCESS_LOCKS[channel_id] = asyncio.Lock()
    return lock


@contextlib.asynccontextmanager
async def channel_write_lock(session: AsyncSession, channel_id: int) -> AsyncIterator[None]:
    """Hold the right to rewrite one channel's index.

    Two layers, because writers come from two places. Inside one server
    process an :class:`asyncio.Lock` orders the coroutines. On Postgres a
    transaction-scoped advisory lock also orders this process against
    the others that can write the same channel: other replicas, and the
    CLI reindex. That lock is released when ``session``'s transaction
    ends, so callers should commit or roll back promptly after leaving
    the block; until then another process waits, which is the point.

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

        name, version, build = check_archive_name(index, filename)
        subdir = index.subdir
        if subdir not in VALID_SUBDIRS:
            raise ValueError(f"archive declares subdir={subdir!r}, not a known conda subdir")
        check_package_values(name, index, filename)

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
                name=name,
                version=version,
                build=build,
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
    as the caller has the lock. More than the id is compared because
    SQLite gives the id of a deleted row to the next one.
    """
    columns = (Channel.name, Channel.storage_prefix, Channel.created_at)
    row = (await session.execute(select(*columns).where(Channel.id == channel.id))).one_or_none()
    if row is None or tuple(row) != (channel.name, channel.storage_prefix, channel.created_at):
        raise ChannelGone(f"channel {channel.name!r} was deleted")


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


def check_archive_name(index: Any, filename: str) -> tuple[str, str, str]:
    """The archive's own name, version and build, if ``filename`` says the same.

    Raises ``ValueError`` if not. Storage, the index and the rows know a
    file by its name, and clients read name, version and build out of it.

    The parts are joined and compared as a whole, because splitting a file
    name is a guess when the version or the build has a dash in it. The
    split only serves to say which part is wrong. The case of the package
    name may differ, as conda compares names in lower case.
    """
    name, version = package_name_str(index.name), str(index.version)
    # A BuildString never equals a str, whatever its text.
    build = str(index.build)
    stem = strip_archive_suffix(filename)
    tail = f"-{version}-{build}"
    if stem is not None and stem.endswith(tail) and stem.removesuffix(tail).lower() == name.lower():
        return name, version, build

    parsed = parse_conda_filename(filename)
    if parsed is None:
        raise ValueError("filename must be <name>-<version>-<build>.<conda|tar.bz2>")
    fn_name, fn_version, fn_build = parsed
    if name.lower() != fn_name.lower():
        raise ValueError(f"archive name={name!r} disagrees with filename {fn_name!r}")
    if version != fn_version:
        raise ValueError(f"archive version={version!r} disagrees with filename {fn_version!r}")
    raise ValueError(f"archive build={build!r} disagrees with filename {fn_build!r}")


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
