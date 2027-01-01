"""What the runners of background jobs share.

A job is a row that carries progress and an in-process task that does the
work. The task outlives the request that started it, and may outlive the
channel it works for.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conda_server.models import Channel, ImportJob, MaintenanceJob

#: Length of ``ImportJob.error`` and ``MaintenanceJob.error``. SQLite takes a
#: longer text, Postgres refuses it.
_ERROR_MAX = 2048


def error_text(exc: BaseException) -> str:
    """The reason to store for a failure: never empty, and fit for the column.

    Some exceptions have no text, a timeout for one; those give their kind.
    Characters a database refuses are written as escapes: unpaired surrogates,
    which have no UTF-8 form, and the null character, refused by Postgres.
    """
    text = str(exc).encode("utf-8", "backslashreplace").decode("utf-8")
    text = text.replace("\x00", "\\x00")
    return (text if text.strip() else type(exc).__name__)[:_ERROR_MAX]


async def _live_job[Job: (ImportJob, MaintenanceJob)](
    session: AsyncSession, model: type[Job], job_id: int, channel_name: str
) -> Job | None:
    """The job's row, or ``None`` once it has gone with its channel.

    The id alone is not enough: SQLite gives the ids of deleted rows to
    later ones, so it may by now be the job of another channel.
    """
    job: Job | None = await session.scalar(
        select(model)
        .join(Channel, Channel.id == model.channel_id)
        .where(model.id == job_id, Channel.name == channel_name)
    )
    return job
