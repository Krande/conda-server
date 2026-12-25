"""What the runners of background jobs share.

A job is a row that carries progress and an in-process task that does the
work. The task outlives the request that started it, and may outlive the
channel it works for.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conda_server.models import Channel, ImportJob, MaintenanceJob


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
