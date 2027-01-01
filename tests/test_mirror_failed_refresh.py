"""After a failed refresh the cached repodata is served at once, and the upstream is asked rarely.

A pause ends when a test sets its length to 0. The upstream holds its answers
until the test releases them, so a request that waits for it runs into ``_get``'s timeout.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import suppress

import httpx
import pytest
from prometheus_client import REGISTRY
from sqlalchemy import update

from conda_server import db, mirror
from conda_server.config import get_settings
from conda_server.db import get_sessionmaker
from conda_server.issue_report.reporter import reporter
from conda_server.models import Channel
from tests.test_mirror_shared_fetch import (
    FAILURES,
    REPODATA,
    Body,
    _expire,
    _files,
    _seed,
    storage,  # noqa: F401
    upstream,  # noqa: F401
)

# The fixtures are used by name.
# ruff: noqa: F811

KEY = REPODATA.lstrip("/")
OVERSIZE = pytest.param(
    lambda request: httpx.Response(200, stream=Body([b"x" * 2000])), id="oversize"
)
GONE = pytest.param(lambda request: httpx.Response(410), id="410")


def _unreachable(request):
    raise httpx.ConnectTimeout("no answer")


def _new(request):
    return httpx.Response(200, content=b"new")


@pytest.fixture
def pause(monkeypatch):
    """Sets how long a pause is, for those that have begun as well."""
    return lambda seconds: monkeypatch.setattr(mirror, "_REFRESH_PAUSE", seconds, raising=False)


@pytest.fixture
def reports(monkeypatch) -> list:
    submitted: list = []
    monkeypatch.setattr(reporter, "enabled", True)
    monkeypatch.setattr(reporter, "submit", submitted.append)
    return submitted


@pytest.fixture
async def stale(storage, tmp_path):
    """An expired copy, and the channel it belongs to."""
    await _seed()
    await storage.put(KEY, b"stale")
    _expire(tmp_path, REPODATA)


def _counted(result: str) -> float:
    labels = {"channel": "ch", "kind": "repodata", "result": result}
    return REGISTRY.get_sample_value("conda_server_mirror_upstream_fetches_total", labels) or 0


async def _get(client, path: str = REPODATA) -> tuple[int, bytes]:
    async with asyncio.timeout(5):
        response = await client.get(path)
    return response.status_code, response.content


async def _tries_ended() -> None:
    if tasks := [fetch.task for fetch in mirror._fetches.values()]:
        await asyncio.wait(tasks, timeout=5)
        await asyncio.sleep(0)
    assert mirror._fetches == {}


async def _joined() -> None:
    """Until a request waits for the unwatched try."""
    [fetch] = mirror._fetches.values()
    async with asyncio.timeout(5):
        while fetch.waiters < 2:
            await asyncio.sleep(0.001)


async def _fail_once(client, upstream) -> None:
    upstream.respond = _unreachable
    upstream.release.set()
    assert await _get(client) == (200, b"stale")
    assert len(upstream.calls) == 1


# -------- the pause ------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [*FAILURES, GONE, OVERSIZE])
async def test_requests_after_a_failed_refresh_do_not_ask_again(
    client, upstream, stale, monkeypatch, failure
):
    monkeypatch.setattr(get_settings().mirror, "max_file_bytes", 1000)
    before = _counted("stale_fallback")
    upstream.respond = failure
    upstream.release.set()
    assert [await _get(client) for _ in range(4)] == [(200, b"stale")] * 4
    assert len(upstream.calls) == 1
    assert _counted("stale_fallback") == before + 1


@pytest.mark.asyncio
async def test_after_the_pause_nobody_waits_for_the_new_try(client, upstream, stale, pause):
    await _fail_once(client, upstream)
    upstream.release.clear()
    pause(0)
    # The second one arrives while the try is in progress.
    assert [await _get(client) for _ in range(2)] == [(200, b"stale")] * 2
    await upstream.called(2)

    before = _counted("stale_fallback")
    pause(60)
    upstream.release.set()
    await _tries_ended()
    assert _counted("stale_fallback") == before + 1
    assert await _get(client) == (200, b"stale")
    await _tries_ended()
    assert len(upstream.calls) == 2  # the failed try began another pause


@pytest.mark.asyncio
async def test_a_successful_try_ends_the_state(client, upstream, stale, pause, tmp_path):
    await _fail_once(client, upstream)
    upstream.respond = _new
    pause(0)
    assert await _get(client) == (200, b"stale")
    await _tries_ended()
    assert await _get(client) == (200, b"new")
    assert len(upstream.calls) == 2

    # The next expiry is an ordinary one: its request waits and gets the new file.
    _expire(tmp_path, REPODATA)
    upstream.respond = lambda request: httpx.Response(200, content=b"newer")
    assert await _get(client) == (200, b"newer")


@pytest.mark.asyncio
async def test_an_old_failure_no_longer_counts(client, upstream, stale, pause, monkeypatch):
    await _fail_once(client, upstream)
    pause(0)
    monkeypatch.setattr(mirror, "_FAILED_REFRESH_AGE", 0)
    upstream.respond = _new
    assert await _get(client) == (200, b"new")
    assert len(upstream.calls) == 2


@pytest.mark.asyncio
async def test_each_failed_try_renews_the_failure(client, upstream, stale, pause):
    await _fail_once(client, upstream)
    [first] = mirror._failed_refreshes.values()
    pause(0)
    assert await _get(client) == (200, b"stale")
    await _tries_ended()
    [second] = mirror._failed_refreshes.values()
    assert second.at > first.at


@pytest.mark.asyncio
async def test_without_a_cache_time_every_request_asks_while_the_upstream_works(
    client, storage, upstream, pause
):
    await _seed(cache_seconds=0)
    upstream.release.set()
    for count in (1, 2):
        assert await _get(client) == (200, b"body")
        assert len(upstream.calls) == count

    upstream.respond = _unreachable
    assert [await _get(client) for _ in range(3)] == [(200, b"body")] * 3
    assert len(upstream.calls) == 3

    upstream.respond = _new
    pause(0)
    assert await _get(client) == (200, b"body")
    await _tries_ended()
    for count in (5, 6):
        assert await _get(client) == (200, b"new")
        assert len(upstream.calls) == count


@pytest.mark.asyncio
async def test_the_new_try_holds_no_database_connection(
    file_database, client, storage, upstream, pause, tmp_path
):
    await _seed()
    await storage.put(KEY, b"stale")
    _expire(tmp_path, REPODATA)
    await _fail_once(client, upstream)
    upstream.release.clear()
    pause(0)
    assert await _get(client) == (200, b"stale")
    await upstream.called(2)
    assert db.get_engine().pool.checkedout() == 0
    upstream.release.set()
    await _tries_ended()


# -------- what the pause doesn't hold for --------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_without_a_copy_every_request_asks(client, storage, upstream, failure):
    await _seed()
    upstream.respond = failure
    upstream.release.set()
    statuses = {(await _get(client))[0] for _ in range(3)}
    assert statuses <= {404, 502} and len(statuses) == 1
    assert len(upstream.calls) == 3

    upstream.respond = _new
    assert await _get(client) == (200, b"new")


@pytest.mark.asyncio
async def test_a_copy_removed_during_the_pause_is_fetched(client, storage, upstream, stale):
    await _fail_once(client, upstream)
    await storage.delete(KEY)
    assert (await _get(client))[0] == 502
    assert len(upstream.calls) == 2
    upstream.respond = _new
    assert await _get(client) == (200, b"new")


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "status"), [(_unreachable, 502), (FAILURES[0].values[0], 404)])
async def test_a_copy_removed_during_a_try_is_not_promised(
    client, storage, upstream, stale, pause, failure, status
):
    await _fail_once(client, upstream)
    upstream.release.clear()
    pause(0)
    assert await _get(client) == (200, b"stale")
    await upstream.called(2)
    await storage.delete(KEY)

    stale_before, failed_before = _counted("stale_fallback"), _counted("failure")
    request = asyncio.create_task(_get(client))
    await _joined()
    upstream.respond = failure
    upstream.release.set()
    assert (await request)[0] == status
    assert len(upstream.calls) == 2  # it joined the try
    assert _counted("stale_fallback") == stale_before
    assert _counted("failure") == failed_before + 1


@pytest.mark.asyncio
async def test_a_copy_that_was_replaced_meanwhile_expires_as_usual(
    client, storage, upstream, stale, tmp_path
):
    """Another process that shares the storage may have refreshed it."""
    await _fail_once(client, upstream)
    await storage.put(KEY, b"replaced")
    os.utime(tmp_path / KEY, (2, 2))
    upstream.respond = _new
    assert await _get(client) == (200, b"new")


@pytest.mark.asyncio
async def test_a_changed_upstream_address_is_asked_at_once(client, upstream, stale):
    await _fail_once(client, upstream)
    async with get_sessionmaker()() as session:
        await session.execute(update(Channel).values(mirror_url="https://new.example"))
        await session.commit()
    upstream.respond = _new
    assert await _get(client) == (200, b"new")
    assert httpx.URL(upstream.calls[-1]).host == "new.example"


@pytest.mark.asyncio
async def test_only_the_latest_failures_are_remembered(
    client, storage, upstream, tmp_path, monkeypatch
):
    monkeypatch.setattr(mirror, "_MAX_FAILED_REFRESHES", 2, raising=False)
    await _seed()
    upstream.respond = _unreachable
    upstream.release.set()
    paths = [REPODATA.replace("linux-64", subdir) for subdir in ("linux-64", "noarch", "win-64")]
    for path in paths:
        await storage.put(path.lstrip("/"), b"stale")
        _expire(tmp_path, path)
        assert await _get(client, path) == (200, b"stale")
    for path in reversed(paths):
        assert await _get(client, path) == (200, b"stale")
    assert len(mirror._failed_refreshes) == 2
    assert [httpx.URL(url).path for url in upstream.calls[3:]] == ["/linux-64/repodata.json"]


# -------- storage failures -----------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_store_serves_the_copy_and_is_reported_once_per_try(
    client, storage, upstream, stale, pause, reports, tmp_path
):
    before = _counted("stale_fallback")
    storage.put_error = OSError("disk full")
    upstream.release.set()
    assert [await _get(client) for _ in range(3)] == [(200, b"stale")] * 3
    assert len(upstream.calls) == len(reports) == 1

    storage.put_error = OSError("disk full")  # one exception is reported once
    pause(0)
    assert await _get(client) == (200, b"stale")
    await _tries_ended()
    assert len(upstream.calls) == len(reports) == 2
    assert _counted("stale_fallback") == before + 2
    assert _files(tmp_path) == [KEY]


@pytest.mark.asyncio
async def test_a_failed_store_without_a_copy_is_an_error(client, storage, upstream, reports):
    await _seed()
    upstream.release.set()
    for count in (1, 2):
        storage.put_error = OSError("disk full")
        with pytest.raises(OSError, match="disk full"):  # a 500 from a real server
            await _get(client)
        assert len(upstream.calls) == len(reports) == count


@pytest.mark.asyncio
async def test_an_error_that_only_the_unwatched_try_meets_is_reported(
    client, storage, upstream, stale, pause, reports, monkeypatch
):
    await _fail_once(client, upstream)
    pause(0)
    head = storage.head

    async def fails_in_the_try(key):
        if asyncio.current_task() in [fetch.task for fetch in mirror._fetches.values()]:
            raise OSError("storage is away")
        return await head(key)

    monkeypatch.setattr(storage, "head", fails_in_the_try)
    assert await _get(client) == (200, b"stale")
    await _tries_ended()
    assert len(reports) == 1


# -------- cancellation ---------------------------------------------------


@pytest.mark.asyncio
async def test_shutdown_ends_an_unwatched_try(client, upstream, stale, pause, tmp_path):
    await _fail_once(client, upstream)
    upstream.release.clear()
    pause(0)
    assert await _get(client) == (200, b"stale")
    await upstream.called(2)
    [task] = [fetch.task for fetch in mirror._fetches.values()]
    async with asyncio.timeout(5):
        await mirror.shutdown()
    assert task.cancelled()
    assert _files(tmp_path) == [KEY]
    assert (tmp_path / KEY).read_bytes() == b"stale"


@pytest.mark.asyncio
async def test_a_request_that_joined_and_was_cancelled_leaves_the_try_running(
    client, storage, upstream, stale, pause
):
    await _fail_once(client, upstream)
    upstream.release.clear()
    pause(0)
    assert await _get(client) == (200, b"stale")
    await upstream.called(2)
    await storage.delete(KEY)
    request = asyncio.create_task(_get(client))
    await _joined()
    request.cancel()
    with suppress(asyncio.CancelledError):
        await request

    upstream.respond = _new
    upstream.release.set()
    await _tries_ended()
    assert await storage.get(KEY) == b"new"
    assert len(upstream.calls) == 2
