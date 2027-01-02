"""Mirror / proxy fetch helpers.

When a Channel has ``mirror_url`` set, requests for files not present in
local storage are resolved against the upstream channel. Packages are kept, as
a file never changes under its name, for good or for the channel's
``mirror_retention_days`` (see ``conda_server.mirror_retention``). Repodata artifacts are cached for
``channel.mirror_cache_seconds`` seconds.

Whatever address the mirror's own host has is accepted, since an admin
entered it. When a redirect leaves that host, the next one has to pass the
checks of ``conda_server.upstream_client``. Both cases have a module-level
``httpx.AsyncClient``, shared across requests. They are separate because the
checks run while connecting: an open connection that skipped them must not
serve a request that needs them. ``set_http_client`` overrides the client for
the own hosts, for tests.

Concurrent requests for the same missing or expired object share one fetch
(see ``_share_fetch``). That holds within a process: several processes may
each fetch the object once.

When a refresh of cached repodata fails, the cached copy is served at once for
a while, and then again while one new try runs that no request waits for (see
``fetch_repodata``). This too is known to one process only.
"""

from __future__ import annotations

import asyncio
import ipaddress
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from conda_server.config import get_settings
from conda_server.issue_report import report_exception
from conda_server.logging import get_logger
from conda_server.metrics import (
    MIRROR_CACHE_HITS,
    MIRROR_UPSTREAM_BYTES,
    MIRROR_UPSTREAM_FETCHES,
)
from conda_server.models import Channel
from conda_server.publish import ChannelGone, channel_shared_lock
from conda_server.storage import ObjectMeta, StagedObject, Storage, names_ignore_case
from conda_server.upstream_client import UpstreamNotAllowed, new_checked_client
from conda_server.upstream_limits import (
    CONNECTIONS,
    MAX_REDIRECTS,
    TIMEOUT,
    UpstreamAnswerRefused,
    discard_body,
    open_upstream,
    read_body,
)


class UpstreamUnavailable(Exception):
    """The upstream couldn't be asked, or answered with something else than the file or "not found".

    Kept apart from a missing file: a client that is told 404 gives the file up,
    while a 502 makes it try the next mirror or try again.
    """


def _package_kind(filename: str) -> str:
    """Classify a package-path filename for metric labels."""
    if filename.endswith((".conda", ".tar.bz2")):
        return "package"
    if filename.endswith(".msgpack.zst"):
        return "shard"
    return "other"


# Seconds after a failed refresh in which the upstream isn't asked for that file again.
_REFRESH_PAUSE = 60.0

# Seconds after which a failed refresh no longer counts: a copy that nobody asked
# for that long is refreshed before it is served, as after any expiry.
_FAILED_REFRESH_AGE = 3600.0

# Failed refreshes to remember, the latest ones. One that is forgotten costs a
# request the wait for the upstream, nothing else.
_MAX_FAILED_REFRESHES = 1000

# Seconds a stopping server gives cancelled fetches to abort their write.
_SHUTDOWN_GRACE = 5.0

log = get_logger(__name__)

# What an upstream answers for a file it doesn't have.
_MISSING = (404, 410)


@dataclass(frozen=True)
class _ChannelRef:
    """Plain identity of a mirror channel, safe to keep past the caller's session."""

    id: int
    name: str
    storage_prefix: str
    created_at: datetime | None


def _channel_ref(channel: Channel) -> _ChannelRef:
    return _ChannelRef(
        id=channel.id,
        name=channel.name,
        storage_prefix=channel.storage_prefix,
        created_at=channel.created_at,
    )


def _prefix_key(prefix: str) -> str:
    norm = prefix.strip("/")
    return norm.casefold() if names_ignore_case() else norm


@dataclass
class _Fetch:
    task: asyncio.Task[bool]
    storage_prefix: str
    waiters: int = 0
    channel_deleted: bool = False


# Fetches in progress by (channel id, storage key, upstream URL).
_FetchId = tuple[int, str, str]
_fetches: dict[_FetchId, _Fetch] = {}


@dataclass(frozen=True)
class _FailedRefresh:
    at: float  # time.monotonic()
    # Of the copy that is served instead. A copy with another time was stored
    # since, maybe by another process, and expires as usual.
    last_modified: float | None
    storage_prefix: str


# Repodata whose last refresh failed while there was a cached copy, oldest failure first.
_failed_refreshes: dict[_FetchId, _FailedRefresh] = {}

# For the mirrors' own hosts, and for the other hosts they redirect to.
_client: httpx.AsyncClient | None = None
_redirect_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            follow_redirects=True,
            max_redirects=MAX_REDIRECTS,
            timeout=TIMEOUT,
            limits=CONNECTIONS,
        )
    return _client


def _get_redirect_client() -> httpx.AsyncClient:
    global _redirect_client
    if _redirect_client is None:
        _redirect_client = new_checked_client()
    return _redirect_client


def set_http_client(client: httpx.AsyncClient | None) -> None:
    """Override the client for the mirrors' own hosts. Tests inject an httpx.MockTransport here.

    A redirect to another host is still checked, and leaves through the real client.
    """
    global _client
    _client = client


async def shutdown() -> None:
    """Stop the fetches still in progress and close the clients."""
    global _client, _redirect_client
    tasks = [fetch.task for fetch in _fetches.values()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=_SHUTDOWN_GRACE)
    clients = (_client, _redirect_client)
    _client = _redirect_client = None
    for client in clients:
        if client is not None:
            await client.aclose()


async def cancel_fetches(storage_prefix: str) -> None:
    """Stop fetches in progress for ``storage_prefix`` and wait for them to abort.

    Called before a deleted channel's storage prefix is wiped so no in-process
    fetch can keep writing into it.
    """
    target = _prefix_key(storage_prefix)
    for fetch_id, entry in list(_failed_refreshes.items()):
        if _prefix_key(entry.storage_prefix) == target:
            _failed_refreshes.pop(fetch_id, None)
    tasks: list[asyncio.Task[bool]] = []
    for fetch in list(_fetches.values()):
        if _prefix_key(fetch.storage_prefix) == target:
            fetch.channel_deleted = True
            fetch.task.cancel()
            tasks.append(fetch.task)
    if tasks:
        await asyncio.wait(tasks, timeout=_SHUTDOWN_GRACE)


def _fetch_in_progress(fetch_id: _FetchId) -> _Fetch | None:
    fetch = _fetches.get(fetch_id)
    # Without waiters it has been cancelled; done, it is about to be removed.
    if fetch is None or not fetch.waiters or fetch.task.done() or fetch.channel_deleted:
        return None
    return fetch


def _start_fetch(
    fetch_id: _FetchId,
    storage_prefix: str,
    start: Callable[[], Coroutine[None, None, bool]],
) -> _Fetch:
    """Start a fetch. The caller has to count a waiter before it awaits anything."""
    fetch = _Fetch(asyncio.create_task(start()), storage_prefix=storage_prefix)
    _fetches[fetch_id] = fetch

    def _ended(task: asyncio.Task[bool]) -> None:
        current = _fetches.get(fetch_id)
        if current is not None and current.task is task:
            del _fetches[fetch_id]
        if not task.cancelled():
            task.exception()  # seen, even if no waiter is left to raise it

    fetch.task.add_done_callback(_ended)
    return fetch


async def _share_fetch(
    fetch_id: _FetchId,
    storage_prefix: str,
    start: Callable[[], Coroutine[None, None, bool]],
) -> bool:
    """Wait for the fetch in progress under ``fetch_id``, starting it if there is none.

    The fetch is a task of its own, so it outlives the request that started
    it. All waiters get its result or its exception.

    It is cancelled once every waiter has been. The server doesn't cancel a
    request whose client disconnects, so that fetch still completes and
    fills the cache for the client's next try; a request is cancelled when
    the server stops, and then nobody is left to fetch for.
    """
    fetch = _fetch_in_progress(fetch_id) or _start_fetch(fetch_id, storage_prefix, start)
    fetch.waiters += 1
    try:
        await asyncio.wait({fetch.task})
    finally:
        fetch.waiters -= 1
        if not fetch.waiters and not fetch.task.done():
            fetch.task.cancel()
            # Until the write is aborted.
            await asyncio.wait({fetch.task})
    if fetch.channel_deleted and fetch.task.cancelled():
        return False
    return fetch.task.result()


def _fetch_unwatched(
    fetch_id: _FetchId,
    storage_prefix: str,
    start: Callable[[], Coroutine[None, None, bool]],
) -> None:
    """Start the fetch unless it is in progress, and don't wait for it.

    Requests may still join it. It runs until it ends or ``shutdown`` cancels it.
    """
    if _fetch_in_progress(fetch_id) is not None:
        return

    async def reporting() -> bool:
        try:
            return await start()
        except (UpstreamUnavailable, UpstreamAnswerRefused):
            raise  # logged where it was raised
        except Exception as exc:
            # No request is there to fail with it.
            log.error("mirror.unwatched_fetch_failed", key=fetch_id[1], error=str(exc))
            report_exception(exc, kind="mirror", where="mirror fetch")
            raise

    # A waiter that never leaves: without one the fetch would count as cancelled.
    _start_fetch(fetch_id, storage_prefix, reporting).waiters += 1


def _mirror_key(channel: Channel, subdir: str, filename: str) -> str:
    return f"{channel.storage_prefix.strip('/')}/{subdir}/{filename}"


def _mirror_url(channel: Channel, subdir: str, filename: str) -> str | None:
    if not channel.mirror_url:
        return None
    return f"{channel.mirror_url.rstrip('/')}/{subdir}/{filename}"


def _host_of(url: httpx.URL) -> str:
    """The URL's host in one spelling; httpx has lowercased and IDNA-encoded it."""
    host = url.raw_host.decode("ascii").rstrip(".")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return host


@asynccontextmanager
async def _open_mirror(method: str, url: str) -> AsyncIterator[httpx.Response]:
    """Request a mirror's URL and follow its redirects. The body is left to be read.

    The host of ``url`` is the mirror's own, whatever the port or scheme. Each
    hop to another host goes through the checked client. A refusal is the
    upstream's trouble, so it raises ``UpstreamUnavailable``.
    """
    own_host = _host_of(httpx.URL(url))

    def client_for(hop: httpx.URL) -> httpx.AsyncClient:
        return _get_client() if _host_of(hop) == own_host else _get_redirect_client()

    try:
        async with open_upstream(client_for, url, method) as response:
            yield response
    except UpstreamNotAllowed as exc:
        # The message names the host and the setting that would allow it.
        log.warning("mirror.redirect_refused", url=url, error=str(exc))
        raise UpstreamUnavailable(url) from exc


async def head_upstream(url: str) -> httpx.Response | None:
    """Send a HEAD to a mirror's URL.

    Returns the response when the file is there, None when the upstream
    doesn't have it. Raises ``UpstreamUnavailable`` when it can't be told.
    """
    try:
        async with _open_mirror("HEAD", url) as response:
            await discard_body(response)  # empty, but unread it would cost the connection
    except httpx.HTTPError as exc:
        log.warning("mirror.head_error", url=url, error=str(exc))
        raise UpstreamUnavailable(url) from exc
    if response.status_code in _MISSING:
        return None
    if response.status_code != 200:
        log.warning("mirror.head_status", url=url, status=response.status_code)
        raise UpstreamUnavailable(url)
    return response


def _upstream_headers_for(filename: str) -> tuple[str | None, str | None]:
    """Pick Content-Type / Content-Disposition to persist on the cached object.

    Anything a client would download to disk gets ``attachment; filename=...``
    so the browser uses the proper name — otherwise Garage returns the
    object with no headers and Chrome sniffs .conda's ZIP magic to rename
    it .zip. Repodata artifacts are consumed inline (parsed in memory),
    so they get a content-type but no attachment header.
    """
    if filename.endswith(".conda"):
        return "application/x-conda", f'attachment; filename="{filename}"'
    if filename.endswith(".tar.bz2"):
        return "application/x-tar", f'attachment; filename="{filename}"'
    if filename.endswith(".msgpack.zst"):
        return "application/x-msgpack", None
    if filename.endswith(".json.zst"):
        return "application/zstd", None
    if filename.endswith(".json"):
        return "application/json", None
    return None, None


async def _channel_exists(conn: AsyncConnection, ref: _ChannelRef) -> bool:
    """Whether ``ref`` still names the same channel row in the database."""
    columns = (Channel.id, Channel.name, Channel.storage_prefix, Channel.created_at)
    row = (await conn.execute(select(*columns).where(Channel.id == ref.id))).one_or_none()
    if row is None:
        return False
    return (row.id, row.name, row.storage_prefix, row.created_at) == (
        ref.id,
        ref.name,
        ref.storage_prefix,
        ref.created_at,
    )


async def _publish_for_channel(staged: StagedObject, channel: _ChannelRef) -> None:
    """Make ``staged`` visible only if ``channel`` still exists.

    Holds a shared channel lock across the check and ``publish()`` so
    concurrent mirror stores for the same channel upload in parallel, while a
    concurrent channel delete either commits first (this raises ``ChannelGone``
    and leaves nothing at the key) or waits until ``publish()`` finishes (the
    wipe then removes the published object).

    The channel check runs on the connection already holding the Postgres
    advisory lock (via ``use_conn``) so holding shared locks across many
    channels never requests a second connection from the pool.
    """
    async with channel_shared_lock(channel.id) as use_conn:
        async with use_conn() as conn:
            exists = await _channel_exists(conn, channel)
        if not exists:
            raise ChannelGone(f"channel {channel.name!r} was deleted")
        await staged.publish()


async def _stream_upstream_to_storage(
    url: str, storage: Storage, channel: _ChannelRef, key: str, filename: str
) -> int | None:
    """Pipe an upstream response straight into object storage.

    Returns the number of bytes written, or None when the upstream doesn't
    have the file (404 or 410). Raises ``UpstreamUnavailable`` on any other
    status than 200, on a transport error and on a refused redirect,
    ``UpstreamAnswerRefused`` for an answer that ``read_body`` doesn't take,
    such as one over ``mirror.max_file_bytes``, and ``ChannelGone`` if the
    channel was deleted before the staged object could be published. All of
    these are logged or handled without reporting. Any other exception is a
    failure to store the file, and is reported.

    Memory usage is bounded to a few ``upstream_limits.CHUNK`` per in-flight
    request, whatever the size of the file.
    """
    limit = get_settings().mirror.max_file_bytes
    content_type, content_disposition = _upstream_headers_for(filename)
    staged: StagedObject | None = None
    try:
        try:
            async with _open_mirror("GET", url) as response:
                if response.status_code in _MISSING:
                    return None
                if response.status_code != 200:
                    log.warning("mirror.fetch_status", url=url, status=response.status_code)
                    raise UpstreamUnavailable(url)

                chunks = read_body(response, filename, limit)
                # stage_stream keeps peak memory at a chunk regardless of
                # backend and attaches the Content-Type/Disposition so Garage
                # (S3) returns them on every GET, including presigned URLs.
                # The object stays invisible until _publish_for_channel confirms
                # under the shared channel lock that the channel still exists.
                staged = await storage.stage_stream(
                    key,
                    chunks,
                    content_type=content_type,
                    content_disposition=content_disposition,
                )
        except UpstreamAnswerRefused as exc:
            log.warning("mirror.fetch_refused", url=url, error=str(exc))
            raise
        except httpx.HTTPError as exc:
            log.warning("mirror.fetch_error", url=url, error=str(exc))
            raise UpstreamUnavailable(url) from exc
        except UpstreamUnavailable:
            raise

        await _publish_for_channel(staged, channel)
        size = staged.size
        staged = None
        return size
    except BaseException as exc:
        if staged is not None:
            await staged.abort()
        if isinstance(exc, Exception) and not isinstance(
            exc, (UpstreamUnavailable, UpstreamAnswerRefused, ChannelGone)
        ):
            # Storing what the upstream sent failed. Reported as a mirror
            # fetch (the request that triggered it then won't report it again).
            report_exception(exc, kind="mirror", where="mirror fetch")
        raise


async def fetch_package(storage: Storage, channel: Channel, subdir: str, filename: str) -> bool:
    """Fetch a package from upstream, caching forever. Returns True on success,
    False when the upstream doesn't have it or the channel was deleted; raises
    ``UpstreamUnavailable`` when the fetch failed and ``UpstreamAnswerRefused``
    when the file is over the limit. Concurrent calls for the same file share
    one fetch and its outcome.

    The bytes never land in memory as a single blob — they're streamed from
    httpx straight into obstore. The caller is expected to serve them via
    ``storage.stream`` (local backend) or a presigned redirect (S3/Azure).
    """
    url = _mirror_url(channel, subdir, filename)
    if url is None:
        return False
    key = _mirror_key(channel, subdir, filename)
    # The fetch may outlive the caller's database session: only plain values.
    ref = _channel_ref(channel)
    return await _share_fetch(
        (ref.id, key, url),
        ref.storage_prefix,
        lambda: _download_package(storage, ref, url, key, filename),
    )


async def _download_package(
    storage: Storage, channel: _ChannelRef, url: str, key: str, filename: str
) -> bool:
    # A fetch may have ended between the caller's look at the cache and now.
    if await storage.head(key) is not None:
        return True
    kind = _package_kind(filename)
    try:
        written = await _stream_upstream_to_storage(url, storage, channel, key, filename)
    except ChannelGone:
        log.info("mirror.fetch_channel_deleted", channel=channel.name, key=key)
        return False
    except (UpstreamUnavailable, UpstreamAnswerRefused):
        MIRROR_UPSTREAM_FETCHES.labels(channel=channel.name, kind=kind, result="failure").inc()
        raise
    if written is None:
        MIRROR_UPSTREAM_FETCHES.labels(channel=channel.name, kind=kind, result="failure").inc()
        return False
    MIRROR_UPSTREAM_FETCHES.labels(channel=channel.name, kind=kind, result="success").inc()
    MIRROR_UPSTREAM_BYTES.labels(channel=channel.name, kind=kind).inc(written)
    log.info("mirror.package_cached", channel=channel.name, key=key, size=written)
    return True


def _is_fresh(meta: ObjectMeta | None, cache_seconds: int) -> bool:
    if meta is None or meta.last_modified is None:
        return False
    return time.time() - meta.last_modified < max(cache_seconds, 0)


async def fetch_repodata(storage: Storage, channel: Channel, subdir: str, filename: str) -> bool:
    """Ensure a fresh-enough repodata artifact exists in storage.

    Returns True when a usable cached object is available after the call
    (either already within TTL, just refreshed, or a stale fallback worth
    serving). Without a cached copy: False when the upstream doesn't have the
    file or the channel was deleted, ``UpstreamUnavailable`` when it couldn't
    be fetched and ``UpstreamAnswerRefused`` when it is over the limit.
    Concurrent calls for the same file share one fetch and its outcome.

    Cache freshness is keyed on the object's ``last_modified`` timestamp.
    When the cached file is older than ``channel.mirror_cache_seconds``, we
    refetch upstream. When that yields no file, for any of these reasons or
    because it couldn't be stored, and a stale copy is present, we fall back to
    it (better to serve stale than to fail).

    From then on, until a refresh succeeds, no request waits for the upstream
    while the copy is there: for ``_REFRESH_PAUSE`` seconds after each failure
    the upstream isn't asked, and the next request after that starts a new try
    in the background. A failure counts for ``_FAILED_REFRESH_AGE`` seconds; a
    request after that waits again.
    """
    url = _mirror_url(channel, subdir, filename)
    if url is None:
        return False
    key = _mirror_key(channel, subdir, filename)
    ref = _channel_ref(channel)
    cache_seconds = channel.mirror_cache_seconds

    meta = await storage.head(key)
    if _is_fresh(meta, cache_seconds):
        MIRROR_CACHE_HITS.labels(channel=ref.name, kind="repodata").inc()
        return True

    fetch_id = (ref.id, key, url)

    def refresh() -> Coroutine[None, None, bool]:
        return _refresh_repodata(storage, ref, fetch_id, filename, cache_seconds)

    failed = _failed_refreshes.get(fetch_id)
    if failed is None or meta is None or meta.last_modified != failed.last_modified:
        return await _share_fetch(fetch_id, ref.storage_prefix, refresh)
    age = time.monotonic() - failed.at
    if age >= _FAILED_REFRESH_AGE:
        return await _share_fetch(fetch_id, ref.storage_prefix, refresh)
    if age >= _REFRESH_PAUSE:
        _fetch_unwatched(fetch_id, ref.storage_prefix, refresh)
    MIRROR_CACHE_HITS.labels(channel=ref.name, kind="repodata").inc()
    return True


async def _refresh_repodata(
    storage: Storage, channel: _ChannelRef, fetch_id: _FetchId, filename: str, cache_seconds: int
) -> bool:
    _, key, url = fetch_id
    # A fetch may have ended between the caller's look at the cache and now.
    meta = await storage.head(key)
    if _is_fresh(meta, cache_seconds):
        return True

    def count(result: str) -> None:
        MIRROR_UPSTREAM_FETCHES.labels(channel=channel.name, kind="repodata", result=result).inc()

    async def fell_back() -> bool:
        if meta is None:
            return False
        _remember_failed_refresh(fetch_id, meta, channel.storage_prefix)
        if await storage.head(key) is None:  # removed while the upstream was asked
            return False
        count("stale_fallback")
        log.info("mirror.repodata_stale_fallback", channel=channel.name, key=key)
        return True

    try:
        written = await _stream_upstream_to_storage(url, storage, channel, key, filename)
    except ChannelGone:
        _failed_refreshes.pop(fetch_id, None)
        log.info("mirror.fetch_channel_deleted", channel=channel.name, key=key)
        return False
    except Exception as exc:
        from_upstream = isinstance(exc, (UpstreamUnavailable, UpstreamAnswerRefused))
        if await fell_back():
            if not from_upstream:  # no request fails that would show it in the log
                log.error("mirror.repodata_store_failed", key=key, error=str(exc))
            return True
        if from_upstream:
            count("failure")
        raise
    if written is None:
        if await fell_back():
            return True
        count("failure")
        return False

    _failed_refreshes.pop(fetch_id, None)
    count("success")
    MIRROR_UPSTREAM_BYTES.labels(channel=channel.name, kind="repodata").inc(written)
    log.info("mirror.repodata_refreshed", channel=channel.name, key=key, size=written)
    return True


def _remember_failed_refresh(fetch_id: _FetchId, copy: ObjectMeta, storage_prefix: str) -> None:
    _failed_refreshes.pop(fetch_id, None)  # to the end of the order
    _failed_refreshes[fetch_id] = _FailedRefresh(
        time.monotonic(), copy.last_modified, storage_prefix
    )
    while len(_failed_refreshes) > _MAX_FAILED_REFRESHES:
        del _failed_refreshes[next(iter(_failed_refreshes))]
