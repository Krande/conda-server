"""Populate ``info/about.json`` metadata for versions already indexed.

The indexer opens an archive only for a version it just added or whose
bytes just changed (see ``conda_server.indexer``), which keeps a routine
reindex from downloading the whole channel. The cost of that bound is
that versions indexed before metadata capture existed stay blank
forever: nothing about them ever changes, so nothing ever re-reads them.

This module is the deliberate pass that opens the rest. It is shared by
three callers so they cannot drift:

* the ``backfill-about`` CLI command,
* the admin-triggered background job behind the channel endpoints,
* the optional low-rate sweep in ``conda_server.cleanup``.

Two properties make it safe to run repeatedly from any of them:

* **Idempotent.** Every row inspected is stamped with
  ``about_fetched_at`` whether or not the archive had an ``about.json``,
  so a second pass skips it instead of paying for the download again.
  Rows whose *fetch* failed are left unstamped on purpose — a transient
  storage error should be retried, not remembered as "no metadata".
* **Resumable at batch granularity.** Progress is committed every
  ``_COMMIT_EVERY`` rows rather than once at the end, so a run killed
  partway keeps the archives it already paid to download. That matters
  more than it looks: these runs are long, and the whole point of the
  stamp is defeated if a restart discards it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import cast

from sqlalchemy import Table, bindparam, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from conda_server.indexer import capture_about
from conda_server.logging import get_logger
from conda_server.models import Channel, Package, PackageVersion
from conda_server.storage import Storage

log = get_logger(__name__)

_PV = cast(Table, PackageVersion.__table__)

#: Core UPDATE rather than ORM flush so a version deleted between the initial
#: SELECT and commit is silently skipped on both SQLite and Postgres instead of
#: raising ``StaleDataError``. Matching ``package_id``, ``subdir``, and
#: ``filename`` alongside ``id`` also guards against SQLite reusing a deleted
#: primary key for a different version before commit.
_UPDATE_ABOUT = (
    update(_PV)
    .where(
        _PV.c.id == bindparam("b_id"),
        _PV.c.package_id == bindparam("b_package_id"),
        _PV.c.subdir == bindparam("b_subdir"),
        _PV.c.filename == bindparam("b_filename"),
    )
    .values(
        doc_url=bindparam("b_doc_url"),
        home=bindparam("b_home"),
        dev_url=bindparam("b_dev_url"),
        summary=bindparam("b_summary"),
        description=bindparam("b_description"),
        about_fetched_at=bindparam("b_about_fetched_at"),
    )
)

#: Rows to process before committing. Small enough that a killed run
#: loses only a few archive reads, large enough that the commit itself
#: is not the dominant cost of a pass.
_COMMIT_EVERY = 25

#: ``.conda`` archives are read through byte ranges and cost a fixed few
#: KB each, so they no longer constrain this. Legacy ``.tar.bz2``
#: archives are still spooled to a temporary file first, and N workers
#: can hold up to N times ``MAX_ABOUT_ARCHIVE_BYTES`` on local disk at
#: once — so on a channel carrying legacy artifacts the limit on
#: parallelism is free disk, not CPU or bandwidth, and containers often
#: run with a modest ephemeral-storage allowance. Two is a conservative
#: default that still overlaps network waits; raise it only if you know
#: the host has room.
DEFAULT_CONCURRENCY = 2


@dataclass
class BackfillStats:
    """Outcome of one pass. Counts rows, not bytes."""

    #: Rows whose archive was opened (or skipped by the size cap) and
    #: stamped. These will not be revisited.
    inspected: int = 0
    #: Subset of ``inspected`` that yielded at least one usable field.
    with_metadata: int = 0
    #: Rows whose archive could not be fetched. Left unstamped, so a
    #: later pass retries them.
    failed: int = 0
    #: True when the pass stopped because it hit ``limit`` rather than
    #: because it ran out of work — i.e. there is more to do.
    hit_limit: bool = False

    @property
    def touched(self) -> int:
        return self.inspected + self.failed


@dataclass(frozen=True, slots=True)
class _Target:
    id: int
    package_id: int
    subdir: str
    filename: str
    size: int | None

    @property
    def identity(self) -> tuple[int, int, str, str]:
        return (self.id, self.package_id, self.subdir, self.filename)


def _has_metadata(row: PackageVersion) -> bool:
    return any((row.doc_url, row.home, row.dev_url, row.summary, row.description))


async def _live_identities(
    session: AsyncSession, targets: list[_Target]
) -> set[tuple[int, int, str, str]]:
    """Return the ``(id, package_id, subdir, filename)`` keys that still exist."""
    if not targets:
        return set()
    rows = (
        await session.execute(
            select(
                PackageVersion.id,
                PackageVersion.package_id,
                PackageVersion.subdir,
                PackageVersion.filename,
            ).where(PackageVersion.id.in_([t.id for t in targets]))
        )
    ).all()
    return {(r.id, r.package_id, r.subdir, r.filename) for r in rows}


async def count_pending(session: AsyncSession, channel: Channel) -> int:
    """How many of a channel's versions have never been inspected.

    Cheap enough to call before starting a job so the UI can show a
    real denominator instead of counting up from zero.
    """
    return (
        await session.scalar(
            select(func.count(PackageVersion.id))
            .join(Package, PackageVersion.package_id == Package.id)
            .where(
                Package.channel_id == channel.id,
                PackageVersion.about_fetched_at.is_(None),
            )
        )
        or 0
    )


async def backfill_about_batch(
    session: AsyncSession,
    storage: Storage,
    channel: Channel,
    *,
    limit: int,
    force: bool = False,
    concurrency: int = DEFAULT_CONCURRENCY,
    on_progress: Callable[[BackfillStats], Awaitable[None]] | None = None,
) -> BackfillStats:
    """Open up to ``limit`` of a channel's un-inspected archives.

    ``force`` re-reads rows that were already stamped, which is what you
    want after fixing the parser — otherwise the stamp correctly hides
    them. ``on_progress`` is awaited after each committed batch so a job
    row can be updated; it is not called per row, because that would put
    a database write in front of every archive read.

    Versions deleted while the pass is running are skipped rather than
    aborting the batch, so surviving rows in the same and later chunks are
    still saved.

    Returns what the pass did. ``hit_limit`` tells the caller whether
    running again would find more work.
    """
    channel_name = channel.name
    prefix = channel.storage_prefix.strip("/")
    stmt = (
        select(
            PackageVersion.id,
            PackageVersion.package_id,
            PackageVersion.subdir,
            PackageVersion.filename,
            PackageVersion.size,
        )
        .join(Package, PackageVersion.package_id == Package.id)
        .where(Package.channel_id == channel.id)
        .order_by(PackageVersion.id)
        .limit(limit)
    )
    if not force:
        stmt = stmt.where(PackageVersion.about_fetched_at.is_(None))

    targets = [
        _Target(r.id, r.package_id, r.subdir, r.filename, r.size)
        for r in (await session.execute(stmt)).all()
    ]
    stats = BackfillStats(hit_limit=len(targets) == limit)
    if not targets:
        return stats

    sem = asyncio.Semaphore(max(1, concurrency))

    async def _one(target: _Target) -> tuple[_Target, PackageVersion | None]:
        # Transient instance, never attached to `session`: capture_about writes
        # the parsed fields onto it, and we persist via Core UPDATE below.
        scratch = PackageVersion(
            id=target.id,
            package_id=target.package_id,
            subdir=target.subdir,
            filename=target.filename,
            size=target.size,
        )
        async with sem:
            if await capture_about(storage, prefix, scratch):
                return target, scratch
            return target, None

    # Chunked rather than one big gather: the commit boundary is what
    # makes the pass resumable, and gathering everything would put that
    # boundary at the end again.
    for start in range(0, len(targets), _COMMIT_EVERY):
        chunk = targets[start : start + _COMMIT_EVERY]
        results = await asyncio.gather(*(_one(target) for target in chunk))

        stamped = [(t, scratch) for t, scratch in results if scratch is not None]
        failed = [t for t, scratch in results if scratch is None]

        updated_all = False
        updated_none = False
        if stamped:
            params = [
                {
                    "b_id": t.id,
                    "b_package_id": t.package_id,
                    "b_subdir": t.subdir,
                    "b_filename": t.filename,
                    "b_doc_url": s.doc_url,
                    "b_home": s.home,
                    "b_dev_url": s.dev_url,
                    "b_summary": s.summary,
                    "b_description": s.description,
                    "b_about_fetched_at": s.about_fetched_at,
                }
                for t, s in stamped
            ]
            res = await session.execute(
                _UPDATE_ABOUT,
                params[0] if len(params) == 1 else params,
            )
            rowcount = getattr(res, "rowcount", None)
            if rowcount == len(stamped):
                updated_all = True
            elif rowcount == 0:
                updated_none = True

        # Only query surviving rows when needed: failed fetches (to distinguish
        # a live missing archive from a deleted version) or a partial/unknown
        # UPDATE rowcount (deleted rows in a SQLite chunk, or asyncpg
        # executemany where rowcount is -1).
        need_live: list[_Target] = []
        if stamped and not updated_all and not updated_none:
            need_live.extend(t for t, _ in stamped)
        if failed:
            need_live.extend(failed)

        live = await _live_identities(session, need_live) if need_live else set()

        for t, s in stamped:
            if updated_all or (not updated_none and t.identity in live):
                stats.inspected += 1
                if _has_metadata(s):
                    stats.with_metadata += 1

        for t in failed:
            if t.identity in live:
                stats.failed += 1

        await session.commit()
        if on_progress is not None:
            await on_progress(stats)

    log.info(
        "about.backfill_batch",
        channel=channel_name,
        inspected=stats.inspected,
        with_metadata=stats.with_metadata,
        failed=stats.failed,
        hit_limit=stats.hit_limit,
    )
    return stats
