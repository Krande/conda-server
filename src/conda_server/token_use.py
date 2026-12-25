"""Record when an API token was last used, without holding up the request.

The bearer check calls :func:`note_token_use` with the key it has just read.
Only a key whose ``last_used_at`` is missing or older than ``INTERVAL`` goes
further: its id is handed to a task that updates the row in a transaction of
its own. The request neither waits for that nor learns whether it worked.

There is one such task per process, which updates one key at a time, so
however many tokens are in use it takes no more than one connection from the
pool. It never waits for a connection while it holds another.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, update
from sqlalchemy.pool import StaticPool

from conda_server.db import get_engine
from conda_server.logging import get_logger
from conda_server.models import ApiKey

log = get_logger(__name__)

#: How far ``last_used_at`` may lag behind the actual use.
INTERVAL = timedelta(minutes=5)

#: Seconds until an update is given up, so that a connection that no longer
#: answers doesn't stop the recording for every other token. Longer than
#: SQLite waits for a locked database, which has a better error to log.
_TIMEOUT = 10

#: Key id -> time of use, for the keys the task has yet to finish. A key stays
#: in here during its update, so requests arriving meanwhile don't add another.
_pending: dict[int, datetime] = {}
_recorder: asyncio.Task[None] | None = None


def note_token_use(key: ApiKey) -> None:
    """Have the use of ``key`` recorded, unless a recent one already is."""
    global _recorder
    now = datetime.now(UTC)
    last = key.last_used_at
    if last is not None:
        # SQLite strips timezone info; assume any naive datetime in the DB is UTC.
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        if last > now - INTERVAL:
            return
    if isinstance(get_engine().pool, StaticPool):
        # An in-memory SQLite database: every session shares one connection,
        # so a commit here would commit whatever a request has in progress.
        return
    if _recorder is None or _recorder.done():
        _pending.clear()  # left by a task that was cancelled
        _recorder = asyncio.create_task(_record_pending())
    _pending.setdefault(key.id, now)


async def stop_recording() -> None:
    """Cancel an update in progress. For shutdown, before the engine goes."""
    if _recorder is not None:
        _recorder.cancel()
        with suppress(asyncio.CancelledError):
            await _recorder


async def _record_pending() -> None:
    while _pending:
        key_id, used_at = next(iter(_pending.items()))
        try:
            async with asyncio.timeout(_TIMEOUT):
                await _record(key_id, used_at)
        except Exception as exc:
            # repr() leaves out the statement and its parameters.
            log.warning("token_use.not_recorded", key_id=key_id, error=repr(exc))
        finally:
            del _pending[key_id]


async def _record(key_id: int, used_at: datetime) -> None:
    # The condition is repeated in the statement because another process may
    # have recorded a use since the request read the row.
    async with get_engine().begin() as conn:
        await conn.execute(
            update(ApiKey)
            .where(
                ApiKey.id == key_id,
                or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at <= used_at - INTERVAL),
            )
            .values(last_used_at=used_at)
        )
