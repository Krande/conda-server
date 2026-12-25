"""Delete what a mirror channel has kept for longer than its retention.

A mirror keeps every package it has fetched. With ``mirror_retention_days``
set on the channel, a file goes that many days after it was fetched, however
often it was used since; the next request for it fetches it from the upstream
again. What the upstream has removed in the meantime is gone then.

Only what a mirror can fetch again is touched: package files and index shards
in the channel's conda subdirs. The index itself is refreshed in place.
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
from conda_server.publish import channel_is_gone
from conda_server.storage import Storage, get_storage

log = get_logger(__name__)

_DAY = 86400

_FETCHED = re.compile(
    r"(noarch|linux-64|linux-aarch64|linux-ppc64le|osx-64|osx-arm64|win-64)/"
    r"([^/]+\.(conda|tar\.bz2)|(shards/)?[0-9a-f]{64}\.msgpack\.zst)"
)


async def prune_mirrors() -> int:
    """Prune every mirror channel that has a retention. Returns the files deleted.

    Each channel has its own error boundary: one that fails is tried again
    with the next sweep and doesn't keep the others from theirs.
    """
    async with get_sessionmaker()() as session:
        channels = list((await session.execute(select(Channel))).scalars())
    storage = get_storage()
    total = 0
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
        try:
            total += await _prune(channel, storage)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if await channel_is_gone(channel.name):
                continue
            report_exception(exc, kind="job", where="mirror retention sweep")
            log.exception("mirror.prune_failed", channel=channel.name)
    return total


async def _prune(channel: Channel, storage: Storage) -> int:
    assert channel.mirror_retention_days is not None
    before = time.time() - channel.mirror_retention_days * _DAY
    prefix = channel.storage_prefix.strip("/") + "/"
    deleted = freed = failed = 0
    async for meta in storage.list(prefix):
        if not _FETCHED.fullmatch(meta.key.removeprefix(prefix)):
            continue
        if meta.last_modified is None or meta.last_modified >= before:
            continue
        try:
            # The listing may be minutes old: the file may have been fetched again.
            now = await storage.head(meta.key)
            if now is None or now.last_modified is None or now.last_modified >= before:
                continue
            await storage.delete(meta.key)
        except FileNotFoundError:
            continue
        except Exception:
            failed += 1
            log.warning("mirror.prune_file_failed", key=meta.key, exc_info=True)
            continue
        deleted += 1
        freed += meta.size or 0
    if deleted or failed:
        log.info(
            "mirror.pruned",
            channel=channel.name,
            older_than_days=channel.mirror_retention_days,
            deleted=deleted,
            freed_bytes=freed,
            failed=failed,
        )
    return deleted
