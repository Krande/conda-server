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
"""

from __future__ import annotations

import asyncio
import ipaddress
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx

from conda_server.config import get_settings
from conda_server.issue_report import report_exception
from conda_server.logging import get_logger
from conda_server.metrics import (
    MIRROR_CACHE_HITS,
    MIRROR_UPSTREAM_BYTES,
    MIRROR_UPSTREAM_FETCHES,
)
from conda_server.models import Channel
from conda_server.storage import ObjectMeta, ObstoreStorage, Storage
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


# Seconds a stopping server gives cancelled fetches to abort their write.
_SHUTDOWN_GRACE = 5.0

log = get_logger(__name__)

# What an upstream answers for a file it doesn't have.
_MISSING = (404, 410)


@dataclass
class _Fetch:
    task: asyncio.Task[bool]
    waiters: int = 0


# Fetches in progress by (channel id, storage key, upstream URL).
_FetchId = tuple[int, str, str]
_fetches: dict[_FetchId, _Fetch] = {}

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


async def _share_fetch(
    fetch_id: _FetchId, start: Callable[[], Coroutine[None, None, bool]]
) -> bool:
    """Wait for the fetch in progress under ``fetch_id``, starting it if there is none.

    The fetch is a task of its own, so it outlives the request that started
    it. All waiters get its result or its exception.

    It is cancelled once every waiter has been. The server doesn't cancel a
    request whose client disconnects, so that fetch still completes and
    fills the cache for the client's next try; a request is cancelled when
    the server stops, and then nobody is left to fetch for.
    """
    fetch = _fetches.get(fetch_id)
    # Without waiters it has been cancelled; done, it is about to be removed.
    if fetch is None or not fetch.waiters or fetch.task.done():
        fetch = _Fetch(asyncio.create_task(start()))
        _fetches[fetch_id] = fetch

        def _ended(task: asyncio.Task[bool]) -> None:
            current = _fetches.get(fetch_id)
            if current is not None and current.task is task:
                del _fetches[fetch_id]
            if not task.cancelled():
                task.exception()  # seen, even if no waiter is left to raise it

        fetch.task.add_done_callback(_ended)

    fetch.waiters += 1
    try:
        await asyncio.wait({fetch.task})
    finally:
        fetch.waiters -= 1
        if not fetch.waiters and not fetch.task.done():
            fetch.task.cancel()
            # Until the write is aborted.
            await asyncio.wait({fetch.task})
    return fetch.task.result()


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


async def _stream_upstream_to_storage(
    url: str, storage: Storage, key: str, filename: str
) -> int | None:
    """Pipe an upstream response straight into object storage.

    Returns the number of bytes written, or None when the upstream doesn't
    have the file (404 or 410). Raises ``UpstreamUnavailable`` on any other
    status than 200, on a transport error and on a refused redirect, and
    ``UpstreamAnswerRefused`` for an answer that ``read_body`` doesn't take,
    such as one over ``mirror.max_file_bytes``. All of these are the upstream's
    trouble: logged, not reported. Any other exception is a failure to store
    the file, and is reported.

    Memory usage is bounded to a few ``upstream_limits.CHUNK`` per in-flight
    request, whatever the size of the file.
    """
    limit = get_settings().mirror.max_file_bytes
    content_type, content_disposition = _upstream_headers_for(filename)
    try:
        async with _open_mirror("GET", url) as response:
            if response.status_code in _MISSING:
                return None
            if response.status_code != 200:
                log.warning("mirror.fetch_status", url=url, status=response.status_code)
                raise UpstreamUnavailable(url)

            chunks = read_body(response, filename, limit)
            # put_stream keeps peak memory at a chunk regardless of
            # backend and attaches the Content-Type/Disposition so Garage
            # (S3) returns them on every GET, including presigned URLs.
            if isinstance(storage, ObstoreStorage):
                return await storage.put_stream(
                    key,
                    chunks,
                    content_type=content_type,
                    content_disposition=content_disposition,
                )
            # Test fakes / in-memory Storage: buffered path.
            buffer = bytearray()
            async for chunk in chunks:
                buffer.extend(chunk)
            await storage.put(key, bytes(buffer))
            return len(buffer)
    except UpstreamAnswerRefused as exc:
        log.warning("mirror.fetch_refused", url=url, error=str(exc))
        raise
    except httpx.HTTPError as exc:
        log.warning("mirror.fetch_error", url=url, error=str(exc))
        raise UpstreamUnavailable(url) from exc
    except UpstreamUnavailable:
        raise
    except Exception as exc:
        # Storing what the upstream sent failed. Reported as a mirror
        # fetch (the request that triggered it then won't report it again).
        report_exception(exc, kind="mirror", where="mirror fetch")
        raise


async def fetch_package(storage: Storage, channel: Channel, subdir: str, filename: str) -> bool:
    """Fetch a package from upstream, caching forever. Returns True on success,
    False when the upstream doesn't have it; raises ``UpstreamUnavailable`` when
    the fetch failed and ``UpstreamAnswerRefused`` when the file is over the limit.
    Concurrent calls for the same file share one fetch and its outcome.

    The bytes never land in memory as a single blob — they're streamed from
    httpx straight into obstore. The caller is expected to serve them via
    ``storage.stream`` (local backend) or a presigned redirect (S3/Azure).
    """
    url = _mirror_url(channel, subdir, filename)
    if url is None:
        return False
    key = _mirror_key(channel, subdir, filename)
    # The fetch may outlive the caller's database session: only plain values.
    channel_name = channel.name
    return await _share_fetch(
        (channel.id, key, url),
        lambda: _download_package(storage, channel_name, url, key, filename),
    )


async def _download_package(
    storage: Storage, channel_name: str, url: str, key: str, filename: str
) -> bool:
    # A fetch may have ended between the caller's look at the cache and now.
    if await storage.head(key) is not None:
        return True
    kind = _package_kind(filename)
    try:
        written = await _stream_upstream_to_storage(url, storage, key, filename)
    except (UpstreamUnavailable, UpstreamAnswerRefused):
        MIRROR_UPSTREAM_FETCHES.labels(channel=channel_name, kind=kind, result="failure").inc()
        raise
    if written is None:
        MIRROR_UPSTREAM_FETCHES.labels(channel=channel_name, kind=kind, result="failure").inc()
        return False
    MIRROR_UPSTREAM_FETCHES.labels(channel=channel_name, kind=kind, result="success").inc()
    MIRROR_UPSTREAM_BYTES.labels(channel=channel_name, kind=kind).inc(written)
    log.info("mirror.package_cached", channel=channel_name, key=key, size=written)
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
    file, ``UpstreamUnavailable`` when it couldn't be fetched and
    ``UpstreamAnswerRefused`` when it is over the limit. Concurrent calls for the
    same file share one fetch and its outcome.

    Cache freshness is keyed on the object's ``last_modified`` timestamp.
    When the cached file is older than ``channel.mirror_cache_seconds``, we
    refetch upstream. When that yields no file, for any of these reasons, and a
    stale copy is present, we fall back to it (better to serve stale than to fail).
    """
    url = _mirror_url(channel, subdir, filename)
    if url is None:
        return False
    key = _mirror_key(channel, subdir, filename)
    channel_name, cache_seconds = channel.name, channel.mirror_cache_seconds

    if _is_fresh(await storage.head(key), cache_seconds):
        MIRROR_CACHE_HITS.labels(channel=channel_name, kind="repodata").inc()
        return True
    return await _share_fetch(
        (channel.id, key, url),
        lambda: _refresh_repodata(storage, channel_name, url, key, filename, cache_seconds),
    )


async def _refresh_repodata(
    storage: Storage, channel_name: str, url: str, key: str, filename: str, cache_seconds: int
) -> bool:
    # A fetch may have ended between the caller's look at the cache and now.
    meta = await storage.head(key)
    if _is_fresh(meta, cache_seconds):
        return True

    try:
        written = await _stream_upstream_to_storage(url, storage, key, filename)
    except (UpstreamUnavailable, UpstreamAnswerRefused):
        if meta is None:
            MIRROR_UPSTREAM_FETCHES.labels(
                channel=channel_name, kind="repodata", result="failure"
            ).inc()
            raise
        written = None
    if written is None:
        if meta is not None:
            MIRROR_UPSTREAM_FETCHES.labels(
                channel=channel_name, kind="repodata", result="stale_fallback"
            ).inc()
            log.info("mirror.repodata_stale_fallback", channel=channel_name, key=key)
            return True
        MIRROR_UPSTREAM_FETCHES.labels(
            channel=channel_name, kind="repodata", result="failure"
        ).inc()
        return False

    MIRROR_UPSTREAM_FETCHES.labels(channel=channel_name, kind="repodata", result="success").inc()
    MIRROR_UPSTREAM_BYTES.labels(channel=channel_name, kind="repodata").inc(written)
    log.info("mirror.repodata_refreshed", channel=channel_name, key=key, size=written)
    return True
