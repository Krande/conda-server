"""Which part of object storage belongs to which channel, and clearing it.

A channel owns every object under its storage prefix, and deleting the
channel removes them all. That is only safe while no two channels
overlap, so a new prefix is refused when it equals, contains or lies
inside one that is taken. A prefix stays taken until its objects are
gone: deleting a channel records a :class:`ChannelStorageWipe` in the
same transaction, and the row is removed when the wipe has finished. An
interrupted or failed wipe keeps its row and is picked up again by the
cleanup loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import unicodedata
from collections.abc import AsyncIterator, Sequence

from sqlalchemy import delete, literal, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from conda_server.db import get_engine, get_sessionmaker
from conda_server.issue_report import report_exception
from conda_server.logging import get_logger
from conda_server.mirror import cancel_fetches
from conda_server.models import Channel, ChannelStorageWipe
from conda_server.storage import get_storage, names_ignore_case

log = get_logger(__name__)

MAX_PREFIX_LENGTH = 512

#: First keys of the Postgres advisory locks taken here; they must differ
#: from each other and from ``publish.ADVISORY_LOCK_NAMESPACE``.
PREFIX_LOCK_NAMESPACE = 0x63707266  # "cprf"
WIPE_LOCK_NAMESPACE = 0x63776970  # "cwip"

_prefix_lock = asyncio.Lock()
# One wipe at a time per process: each holds a database connection for as
# long as it runs, and many at once would drain the pool.
_wipe_lock = asyncio.Lock()


class PrefixTaken(Exception):
    """The prefix overlaps one that is in use or still being cleared."""


def normalize_prefix(raw: str) -> str:
    """``raw`` without outer slashes. Raises ``ValueError`` if it is unusable."""
    prefix = raw.strip("/")
    if any(segment in ("", ".", "..") for segment in prefix.split("/")):
        raise ValueError("storage prefix must not have empty, '.' or '..' segments")
    if any(c == "\\" or unicodedata.category(c) in ("Cc", "Cs") for c in prefix):
        raise ValueError("storage prefix must not contain backslashes or control characters")
    if len(prefix) > MAX_PREFIX_LENGTH:
        raise ValueError(f"storage prefix must be at most {MAX_PREFIX_LENGTH} characters")
    return prefix


def _segments(path: str) -> tuple[str, ...]:
    """Path segments for comparing; the storage root has none."""
    path = path.strip("/")
    if names_ignore_case():
        path = path.casefold()
    return tuple(path.split("/")) if path else ()


def _contains(outer: tuple[str, ...], inner: tuple[str, ...]) -> bool:
    return inner[: len(outer)] == outer


def prefixes_overlap(a: str, b: str) -> bool:
    """Whether one prefix equals, contains or lies inside the other."""
    first, second = _segments(a), _segments(b)
    return _contains(first, second) or _contains(second, first)


@contextlib.asynccontextmanager
async def storage_prefix_lock(session: AsyncSession) -> AsyncIterator[None]:
    """Hold the right to claim or give up a storage prefix.

    Commit inside the block. Like ``publish.channel_write_lock``: an
    in-process lock, plus on Postgres an advisory lock that orders this
    process against others until the transaction ends.
    """
    async with _prefix_lock:
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:namespace, 0)"),
                {"namespace": PREFIX_LOCK_NAMESPACE},
            )
        yield


async def ensure_prefix_free(session: AsyncSession, prefix: str) -> None:
    """Raise :class:`PrefixTaken` if ``prefix`` overlaps a taken one.

    The caller holds :func:`storage_prefix_lock` until it has committed.
    """
    # One statement, so a channel cannot turn into a pending wipe between
    # reading the two tables.
    taken = await session.execute(
        select(Channel.storage_prefix, literal(0)).union_all(
            select(ChannelStorageWipe.storage_prefix, literal(1))
        )
    )
    wanted = _segments(prefix)
    being_wiped = False
    for other, is_wipe in taken.all():
        segments = _segments(other)
        if _contains(segments, wanted) or _contains(wanted, segments):
            if not is_wipe:
                raise PrefixTaken("storage prefix overlaps one that is already in use")
            being_wiped = True
    if being_wiped:
        raise PrefixTaken(
            "objects of a deleted channel are still being removed from this storage prefix; "
            "try again later"
        )


async def warn_about_overlapping_prefixes() -> None:
    """Log each pair of channels whose prefixes overlap. Changes nothing."""
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(Channel.name, Channel.storage_prefix))).all()
    seen: dict[tuple[str, ...], list[str]] = {}
    # Shortest first, so whatever contains a prefix has been seen before it.
    for name, prefix in sorted(rows, key=lambda row: len(_segments(row.storage_prefix))):
        segments = _segments(prefix)
        for length in range(len(segments) + 1):
            for other in seen.get(segments[:length], ()):
                log.warning(
                    "channel.storage_prefix_overlap",
                    channel=name,
                    prefix=prefix,
                    overlaps_channel=other,
                )
        seen.setdefault(segments, []).append(name)


async def run_pending_wipes() -> None:
    """Run every recorded wipe that no other process is running."""
    async with get_sessionmaker()() as session:
        wipe_ids = list(
            (
                await session.execute(select(ChannelStorageWipe.id).order_by(ChannelStorageWipe.id))
            ).scalars()
        )
    for wipe_id in wipe_ids:
        await run_wipe(wipe_id)


async def run_wipe(wipe_id: int) -> None:
    """Run one recorded wipe, unless it is done or running elsewhere.

    Errors are logged, not raised: nobody is waiting, and the row that
    stays behind reserves the prefix and brings the wipe back later.

    On Postgres a session-level advisory lock on a connection of its own
    keeps other processes off this wipe. The database releases it when
    the holder dies, and with autocommit no transaction stays open. On
    SQLite, a single-process deployment, the in-process lock is enough.
    """
    try:
        async with _wipe_lock:
            engine = get_engine()
            if engine.dialect.name != "postgresql":
                await _wipe(wipe_id, None)
                return
            async with engine.connect() as conn:
                try:
                    await conn.execution_options(isolation_level="AUTOCOMMIT")
                    locked = await conn.scalar(
                        text("SELECT pg_try_advisory_lock(:namespace, :wipe_id)"),
                        {"namespace": WIPE_LOCK_NAMESPACE, "wipe_id": wipe_id},
                    )
                    if locked:
                        await _wipe(wipe_id, conn)
                finally:
                    # Close it rather than return it to the pool: the lock
                    # lives as long as the connection.
                    await conn.invalidate()
    except Exception as exc:
        report_exception(exc, kind="job", where="channel storage wipe")
        log.exception("channel.storage_wipe_failed", wipe_id=wipe_id, error=str(exc))


async def _wipe(wipe_id: int, lock_conn: AsyncConnection | None) -> None:
    """Delete the objects, then the row. The caller has excluded other wipers.

    ``lock_conn`` is the connection holding the Postgres lock. If it
    breaks, the lock is gone and another process may finish this wipe and
    free the prefix, so it is checked right before every batch of deletes,
    and the row is removed through it. A wipe that loses the lock therefore
    deletes at most the one batch already under way.
    """
    sm = get_sessionmaker()
    async with sm() as session:
        wipe = await session.get(ChannelStorageWipe, wipe_id)
        if wipe is None:
            return
        live = [
            _segments(p) for p in (await session.execute(select(Channel.storage_prefix))).scalars()
        ]

    async def may_delete(keys: Sequence[str]) -> Sequence[str]:
        if lock_conn is not None:
            await lock_conn.execute(text("SELECT 1"))
        if not inside:
            return keys
        return [
            key for key in keys if not any(_contains(other, _segments(key)) for other in inside)
        ]

    # No new channel can overlap a recorded wipe, but channels that
    # overlapped before that was enforced can, and they keep their objects.
    prefix = wipe.storage_prefix.strip("/")
    own = _segments(prefix)
    inside = [other for other in live if _contains(own, other)]
    deleted = 0
    if any(_contains(other, own) for other in live):
        log.warning("channel.storage_wipe_skipped", channel=wipe.channel_name, reason="in use")
    elif any(segment in ("", ".", "..") for segment in prefix.split("/")):
        # The root is not any one channel's to clear, and storage refuses
        # keys with such segments, so nothing was ever stored there.
        log.warning("channel.storage_wipe_skipped", channel=wipe.channel_name, reason="invalid")
    else:
        await cancel_fetches(prefix)
        deleted = await get_storage().delete_prefix(prefix + "/", may_delete=may_delete)

    done = delete(ChannelStorageWipe).where(ChannelStorageWipe.id == wipe_id)
    if lock_conn is not None:
        await lock_conn.execute(done)
    else:
        async with sm.begin() as session:
            await session.execute(done)
    log.info(
        "channel.storage_wiped", channel=wipe.channel_name, prefix=prefix + "/", deleted=deleted
    )
