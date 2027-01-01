"""A failed job, and a failed file of an import, always store a reason.

Some exceptions have no text, a timeout for one. Others have more than the
column takes, or characters that a database refuses. The databases differ in
what they take, so these tests also run on Postgres when
``CONDA_SERVER_TEST_POSTGRES_URL`` holds the address of a server.
"""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio

from conda_server import import_job
from conda_server.api import channels as channels_api
from conda_server.db import get_sessionmaker
from conda_server.models import Channel, ImportJob, MaintenanceJob

from .test_commit_under_lock import separate_connections  # noqa: F401 - used by jobs
from .test_migrations import database  # noqa: F401 - used by separate_connections

COLUMN_LENGTH = 2048

#: An exception, and the reason to store for it.
CASES = [
    pytest.param(TimeoutError(), "TimeoutError", id="no text"),
    pytest.param(RuntimeError(" \n"), "RuntimeError", id="blank text"),
    pytest.param(OSError("disk full"), "disk full", id="text"),
    pytest.param(RuntimeError("x" * 5000), "x" * COLUMN_LENGTH, id="too long"),
    pytest.param(RuntimeError("a\x00b"), "a\\x00b", id="null character"),
    pytest.param(RuntimeError("a\udcffb"), "a\\udcffb", id="unpaired surrogate"),
    pytest.param(
        RuntimeError("\x00" * 5000), ("\\x00" * 5000)[:COLUMN_LENGTH], id="escaped, too long"
    ),
    pytest.param(
        OSError("Datei fehlt: größe-λ-包-🙂"), "Datei fehlt: größe-λ-包-🙂", id="non-ASCII text"
    ),
]


@pytest_asyncio.fixture
async def jobs(separate_connections, monkeypatch):  # noqa: F811 - the imported fixture
    """An import job and a backfill job of the channel ``ch``, not started."""
    for module in (import_job, channels_api):
        monkeypatch.setattr(module, "report_exception", lambda exc, **kwargs: None)
    async with get_sessionmaker()() as session:
        channel = Channel(name="ch", storage_prefix="ch")
        session.add(channel)
        await session.flush()
        imported = ImportJob(
            channel_id=channel.id, upstream_url="https://up.example", total_count=1
        )
        backfill = MaintenanceJob(kind="about_backfill", channel_id=channel.id, total_count=1)
        session.add_all([imported, backfill])
        await session.commit()
        return channel.id, imported.id, backfill.id


def _raises(exc):
    async def _raise(*args, **kwargs):
        raise exc

    return _raise


async def _run_import(jobs) -> ImportJob:
    channel_id, job_id, _ = jobs
    await import_job._run_import_job(
        job_id=job_id,
        channel_id=channel_id,
        channel_name="ch",
        user_email=None,
        upstream_url="https://up.example",
        items=[("linux-64", "pkg-a-1.0.0-h0.conda")],
    )
    async with get_sessionmaker()() as session:
        return await session.get(ImportJob, job_id)


@pytest.mark.parametrize(("exc", "reason"), CASES)
async def test_a_failed_backfill_stores_a_reason(jobs, monkeypatch, exc, reason):
    channel_id, _, job_id = jobs
    monkeypatch.setattr(channels_api, "backfill_about_batch", _raises(exc))
    await channels_api._run_about_backfill(job_id=job_id, channel_id=channel_id, channel_name="ch")
    async with get_sessionmaker()() as session:
        job = await session.get(MaintenanceJob, job_id)
    assert (job.status, job.error) == ("failed", reason)
    assert job.finished_at is not None


@pytest.mark.parametrize(("exc", "reason"), CASES)
async def test_a_failed_file_stores_a_reason(jobs, monkeypatch, exc, reason):
    monkeypatch.setattr(import_job, "_import_one_package", _raises(exc))
    job = await _run_import(jobs)
    assert (job.status, job.failed_count) == ("completed", 1)
    assert [entry["error"] for entry in job.results] == [reason]


@pytest.mark.parametrize(("exc", "reason"), CASES)
async def test_a_failed_import_stores_a_reason(jobs, monkeypatch, exc, reason):
    monkeypatch.setattr(import_job, "_import_one_package", _raises(ValueError("refused")))
    monkeypatch.setattr(import_job, "run_reindex_by_name", _raises(exc))
    job = await _run_import(jobs)
    expected = f"packages stored but reindex failed: {reason}; run reindex"
    assert (job.status, job.error) == ("failed", expected[:COLUMN_LENGTH])
    assert job.finished_at is not None


async def test_an_import_that_fails_outside_the_reindex_stores_a_reason(jobs, monkeypatch):
    answers = iter([TimeoutError(), False])

    async def _times_out_once(channel_name):
        if isinstance(answer := next(answers), Exception):
            raise answer
        return answer

    monkeypatch.setattr(import_job, "_import_one_package", _raises(ValueError("refused")))
    monkeypatch.setattr(import_job, "channel_is_gone", _times_out_once)
    job = await _run_import(jobs)
    assert (job.status, job.error) == ("failed", "TimeoutError")


async def test_a_file_whose_upstream_times_out_names_the_timeout(jobs, monkeypatch):
    def _time_out(request):
        raise httpx.ReadTimeout("", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(_time_out))
    monkeypatch.setattr(import_job, "get_upstream_client", lambda: client)
    job = await _run_import(jobs)
    assert [entry["error"] for entry in job.results] == ["upstream fetch failed: ReadTimeout"]
