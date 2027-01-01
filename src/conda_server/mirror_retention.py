"""Delete what a mirror channel has kept for longer than its retention.

A mirror keeps every package it has fetched. With ``mirror_retention_days``
set on the channel, a file goes that many days after it was fetched, however
often it was used since; the next request for it fetches it from the upstream
again. What the upstream has removed in the meantime is gone then.

Only what a mirror can fetch again is touched: package files and index shards
in the channel's conda subdirs. The index itself is refreshed in place.

A sweep can take minutes, and what it deletes may be gone for good. So the
channel is read again right before each delete: a changed retention holds at
once, and the sweep of a channel ends when its retention is switched off or
the channel is gone.
"""

from __future__ import annotations

import asyncio
import re
import time

from sqlalchemy import select

from conda_server.channel_storage import prefixes_overlap
from conda_server.db import get_sessionmaker
from conda_server.issue_report import report_exception
from conda_server.logging import get_logger
from conda_server.models import Channel
from conda_server.publish import channel_is_gone, is_same_channel
from conda_server.storage import Storage, get_storage

log = get_logger(__name__)

_DAY = 86400

_FETCHED = re.compile(
    r"(noarch|linux-64|linux-aarch64|linux-ppc64le|osx-64|osx-arm64|win-64)/"
    r"([^/]+\.(conda|tar\.bz2)|(shards/)?[0-9a-f]{64}\.msgpack\.zst)"
)

_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)


def _fetched_before(days: int) -> float:
    return time.time() - days * _DAY


async def prune_mirrors() -> tuple[int, bool]:
    """Prune every mirror channel that has a retention.

    Returns the number of files deleted, and whether anything failed that
    the next sweep should try again. Each channel has its own error
    boundary: one that fails is reported, once, and doesn't keep the others
    from theirs.
    """
    async with get_sessionmaker()() as session:
        channels = list((await session.execute(select(Channel))).scalars())
    storage = get_storage()
    total = 0
    any_failed = False
    for channel in channels:
        if not channel.mirror_url or not channel.mirror_retention_days:
            continue
        # Channels from before overlapping prefixes were refused may share
        # one, and an upload to the other channel can't be fetched again.
        if any(
            prefixes_overlap(channel.storage_prefix, other.storage_prefix)
            for other in channels
            if other.id != channel.id
        ):
            log.warning("mirror.prune_skipped", channel=channel.name, reason="shared prefix")
            continue
        error: Exception | None
        try:
            deleted, error = await _prune(channel, storage)
            total += deleted
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = exc
        if error is None or await channel_is_gone(channel.name):
            continue
        any_failed = True
        report_exception(error, kind="job", where="mirror retention sweep")
        log.error("mirror.prune_failed", channel=channel.name, exc_info=error)
    return total, any_failed


async def _retention_now(channel: Channel) -> int | None:
    """The channel's retention in days as it is now.

    ``None`` if nothing of it may be deleted (any more): it is gone, no
    mirror, or keeps its packages for good. The session is closed on return,
    so no connection is kept while storage is asked.
    """
    async with get_sessionmaker()() as session:
        found = await session.get(Channel, channel.id)
    if found is None or not is_same_channel(found, channel) or not found.mirror_url:
        return None
    return found.mirror_retention_days or None


async def _prune(channel: Channel, storage: Storage) -> tuple[int, Exception | None]:
    """Returns the files deleted and, if some couldn't be, one error for them all."""
    days = await _retention_now(channel)
    if days is None:
        return 0, None
    prefix = channel.storage_prefix.strip("/") + "/"
    deleted = freed = failed = 0
    first: tuple[str, Exception] | None = None
    # Whether storage was waited for since the channel was read.
    stale = True
    async for meta in storage.list(prefix):
        if not _FETCHED.fullmatch(meta.key.removeprefix(prefix)) or meta.last_modified is None:
            continue
        # Always before a delete. A file that is too young is no reason to
        # read the channel, except once after a wait, to hear of a lower number.
        if stale or meta.last_modified < _fetched_before(days):
            now_days = await _retention_now(channel)
            if now_days is None:
                log.info("mirror.prune_stopped", channel=channel.name)
                break
            days, stale = now_days, False
        before = _fetched_before(days)
        if meta.last_modified >= before:
            continue
        stale = True
        try:
            # The listing may be minutes old: the file may have been fetched again.
            now = await storage.head(meta.key)
            if now is None or now.last_modified is None or now.last_modified >= before:
                continue
            await storage.delete(meta.key)
        except FileNotFoundError:
            continue
        except Exception as exc:
            failed += 1
            first = first or (meta.key, exc)
            log.warning("mirror.prune_file_failed", key=meta.key, error=str(exc))
            continue
        deleted += 1
        freed += meta.size or 0
    if deleted or failed:
        log.info(
            "mirror.pruned",
            channel=channel.name,
            older_than_days=days,
            deleted=deleted,
            freed_bytes=freed,
            failed=failed,
        )
    return deleted, _not_deleted(failed, *first) if first else None


def _not_deleted(count: int, key: str, first: Exception) -> Exception:
    """One error to report for ``count`` files; ``first`` is that of ``key``.

    Without the key, in full or in a URL: it names the channel and a package.
    What ``first`` says is in a note and not in the message, which has to stay
    the same for repeats to be recognised: storage errors contain durations.
    """
    error = RuntimeError(f"old files not deleted: {count}, first error: {type(first).__name__}")
    error.add_note(_URL.sub("<url>", str(first).replace(key, "<key>")))
    return error
