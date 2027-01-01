"""Object storage abstraction backed by obstore.

Supports local filesystem, S3 (and S3-compatible like MinIO), Azure Blob, and GCS
through a single :class:`ObstoreStorage` wrapper. The :class:`Storage` ABC is kept
so tests can substitute in-memory or fake implementations.
"""

from __future__ import annotations

import asyncio
import random
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from itertools import batched
from typing import Any

import obstore
from obstore.store import AzureStore, GCSStore, LocalStore, ObjectStore, S3Store

from conda_server.config import StorageSettings, resolve_path
from conda_server.logging import get_logger

log = get_logger(__name__)

#: Most objects :meth:`Storage.delete_prefix` deletes at once. A caller that
#: loses its right to delete still deletes the one batch already under way,
#: so this stays well below the 1000 that one S3 request takes.
DELETE_BATCH = 250

#: Failures in a row after which :meth:`Storage.delete_prefix` stops trying
#: objects one by one. Each may already be the end of the backend's own retries.
DELETE_FAILURES_IN_A_ROW = 10


@dataclass(frozen=True)
class ObjectMeta:
    key: str
    size: int
    last_modified: float | None = None
    etag: str | None = None


class StagedObject(ABC):
    """A complete object that is not visible at its key yet.

    Exactly one of :meth:`publish` and :meth:`abort` has to follow. Until
    then nothing shows it: not ``head``, not ``list``, not a read.
    """

    #: Bytes the object will have.
    size: int

    @abstractmethod
    async def publish(self) -> None:
        """Make the object appear at its key, replacing what is there.

        If this raises or is cancelled, the object may or may not have
        appeared, but never a part of it. It cannot be tried again.
        """

    @abstractmethod
    async def abort(self) -> None:
        """Discard the object. Does nothing after ``publish`` or ``abort``."""


class Storage(ABC):
    """Abstract object storage."""

    #: Whether names that differ only in case may mean the same object.
    names_ignore_case = False

    @abstractmethod
    async def put(self, key: str, data: bytes, content_type: str | None = None) -> None: ...

    @abstractmethod
    async def stage_stream(
        self,
        key: str,
        chunks: AsyncIterator[bytes],
        *,
        content_type: str | None = None,
        content_disposition: str | None = None,
        expected_size: int | None = None,
    ) -> StagedObject:
        """The first half of :meth:`put_stream`: take the bytes, show nothing.

        For a caller that must not hold a lock during the transfer but
        needs the object to appear under it. Arguments and failures are
        those of ``put_stream``; a failure leaves nothing to abort.
        """

    async def put_stream(
        self,
        key: str,
        chunks: AsyncIterator[bytes],
        *,
        content_type: str | None = None,
        content_disposition: str | None = None,
        expected_size: int | None = None,
    ) -> int:
        """Stream chunks straight into storage; returns total bytes written.

        Prefer this over ``put`` when the upload is large (client uploads,
        mirror fetches) so the full payload never needs to fit in memory.

        The object appears at ``key`` only once it is complete. If
        ``chunks`` raises, a write fails or the task is cancelled, the key
        keeps what it held before: nothing, or the earlier object. (A
        cancellation after the last chunk may come too late to stop the
        complete object from appearing; a partial one never does.)
        ``expected_size``, when set, makes any other total a failure of the
        same kind, raised as ``ValueError``.

        ``content_type`` and ``content_disposition``, when set, are stored
        on the object so subsequent GETs (including presigned redirects)
        return them as response headers. Essential for .conda / .tar.bz2
        downloads — without Content-Disposition, browsers sniff the
        bytes and rename .conda files to .zip based on their ZIP magic.
        """
        staged = await self.stage_stream(
            key,
            chunks,
            content_type=content_type,
            content_disposition=content_disposition,
            expected_size=expected_size,
        )
        await staged.publish()
        return staged.size

    @abstractmethod
    async def get(self, key: str) -> bytes: ...

    @abstractmethod
    def stream(self, key: str) -> AsyncIterator[bytes]:
        """Yield the object's bytes in chunks. For large artifacts, prefer this
        over ``get()`` so the full payload never needs to fit in memory at
        once."""

    @abstractmethod
    async def get_range(self, key: str, *, start: int, length: int) -> bytes:
        """Return ``length`` bytes of the object beginning at ``start``.

        This is the difference between reading a few kilobytes out of a
        package and moving the package: a ``.conda`` is a zip, and the
        central directory at its tail says exactly where the small
        metadata member sits, so two ranged reads replace a whole-object
        download. See ``conda_server.package_about.read_conda_about_ranged``.

        Semantics follow an HTTP range request: a range running past the
        end of the object yields the remainder rather than failing, and a
        non-positive ``length`` yields ``b""``. ``start`` is expected to
        be inside the object — callers learn its size from ``head`` — and
        a backend may reject a start at or past the end. Missing objects
        raise the same way ``get`` does.
        """

    @abstractmethod
    async def delete(self, key: str) -> None: ...

    async def delete_many(self, keys: Sequence[str]) -> None:
        """Delete all of ``keys``, in any order.

        If this raises or is cancelled, each of them may or may not be gone.
        """
        for key in keys:
            await self.delete(key)

    async def delete_prefix(
        self,
        prefix: str,
        *,
        may_delete: Callable[[Sequence[str]], Awaitable[Sequence[str]]] | None = None,
    ) -> int:
        """Remove every object under ``prefix``. Returns the count deleted.

        ``may_delete`` is given the keys of each batch right before they are
        deleted and returns those that may go. An exception from it stops
        everything.

        A batch that fails doesn't tell which of its objects are left. The
        other batches still go, then the prefix is listed again and what is
        left is deleted one by one. An object that fails then too is logged
        with its reason and skipped; after ``DELETE_FAILURES_IN_A_ROW`` the
        storage is taken to refuse everything, and the rest isn't tried. If
        anything is left, ``RuntimeError`` is raised at the end. An object
        that is already gone counts as deleted.
        """
        attempted = 0
        batch_failed = False
        for batch in batched([meta.key async for meta in self.list(prefix)], DELETE_BATCH):
            keys = batch if may_delete is None else await may_delete(batch)
            if not keys:
                continue
            attempted += len(keys)
            try:
                await self.delete_many(keys)
            except Exception as exc:
                batch_failed = True
                log.warning(
                    "storage.delete_batch_failed", prefix=prefix, keys=len(keys), error=str(exc)
                )
        if not batch_failed:
            return attempted

        remaining = [meta.key async for meta in self.list(prefix)]
        # In a fixed order, the same few undeletable objects at the front
        # would keep every later run from reaching the ones behind them.
        random.shuffle(remaining)
        failed = in_a_row = 0
        for key in remaining:
            if may_delete is not None and not await may_delete([key]):
                continue
            try:
                await self.delete(key)
            except FileNotFoundError:
                pass
            except Exception as exc:
                failed += 1
                in_a_row += 1
                log.warning("storage.delete_failed", key=key, prefix=prefix, error=str(exc))
                if in_a_row == DELETE_FAILURES_IN_A_ROW:
                    raise RuntimeError(
                        f"deleting under {prefix!r} was given up after {in_a_row} failures in a row"
                    ) from None
                continue
            in_a_row = 0
        if failed:
            raise RuntimeError(
                f"{failed} of {attempted} objects under {prefix!r} could not be deleted"
            )
        return attempted

    @abstractmethod
    def list(self, prefix: str = "") -> AsyncIterator[ObjectMeta]: ...

    @abstractmethod
    async def head(self, key: str) -> ObjectMeta | None:
        """Return metadata for a single object, or None if it doesn't exist."""

    @abstractmethod
    async def presign_get(self, key: str, expires_in: int) -> str: ...


#: A smaller object is held in memory whole and sent when it is published;
#: a larger one goes out in parts of this size as it is written.
WRITER_BUFFER = 10 * 1024 * 1024

#: Parts of one object sent at once. They go out in the background, each
#: in memory until it has been sent, and nothing but closing the writer
#: waits for them: flush() does not.
WRITER_CONCURRENCY = 4

#: Most a writer keeps in memory, and so most that is still to be sent
#: when its object is published: the parts in flight and the next one.
WRITER_MEMORY = WRITER_BUFFER * (1 + WRITER_CONCURRENCY)


class _ObstoreStagedObject(StagedObject):
    """An obstore writer that has all its bytes. Closing it is publishing."""

    def __init__(self, key: str, writer: Any, size: int) -> None:
        self.size = size
        self._key = key
        self._writer: Any | None = writer

    async def publish(self) -> None:
        writer, self._writer = self._writer, None
        if writer is None:
            raise RuntimeError(f"{self._key} was already published or aborted")
        await writer.close()

    async def abort(self) -> None:
        writer, self._writer = self._writer, None
        if writer is not None:
            await _abort_writer(self._key, writer, RuntimeError("write aborted"))


async def _abort_writer(key: str, writer: Any, exc: BaseException) -> None:
    """Drop an unfinished writer. Logs a failure rather than raising it.

    close() is what publishes the object, however little of it was
    written, so it must not run here. Leaving the writer's context with
    an error is obstore's abort: it removes LocalStore's staging file and
    the parts of an S3 multipart upload.
    """
    try:
        await writer.__aexit__(type(exc), exc, exc.__traceback__)
    except Exception as abort_exc:
        # Nothing was published either way; what broke the write off is
        # the error the caller has to see.
        log.warning("storage.abort_failed", key=key, error=str(abort_exc))


#: Least that :meth:`ObstoreStorage.stream` hands on at once, except at the
#: end of the object. Each download has one or two chunks in memory for as
#: long as it runs, so obstore's default of 10 MiB adds up over concurrent
#: clients. Much smaller chunks cost throughput: each is a trip through the
#: event loop.
STREAM_CHUNK = 256 * 1024


class ObstoreStorage(Storage):
    """Unified wrapper over any obstore ObjectStore (S3, Azure, GCS, Local, Memory)."""

    def __init__(self, store: ObjectStore, *, supports_signing: bool) -> None:
        self._store = store
        self._supports_signing = supports_signing
        # A local directory may be on a case-insensitive file system, where
        # ``A`` and ``a`` are the same place. Object stores tell them apart.
        self.names_ignore_case = isinstance(store, LocalStore)

    async def put(self, key: str, data: bytes, content_type: str | None = None) -> None:
        # obstore handles content-type via extension; explicit override not wired yet.
        await obstore.put_async(self._store, key, data)

    async def stage_stream(
        self,
        key: str,
        chunks: AsyncIterator[bytes],
        *,
        content_type: str | None = None,
        content_disposition: str | None = None,
        expected_size: int | None = None,
    ) -> StagedObject:
        # LocalStore doesn't implement put_opts with attributes (the error
        # doesn't surface until .close()); skip them there. The repodata
        # router sets the right headers on StreamingResponse for local
        # backends anyway, so the download experience matches S3.
        pass_attributes = not isinstance(self._store, LocalStore)
        kwargs: dict[str, Any] = {}
        if pass_attributes and (content_type or content_disposition):
            attributes: dict[str, str] = {}
            if content_type:
                attributes["Content-Type"] = content_type
            if content_disposition:
                attributes["Content-Disposition"] = content_disposition
            kwargs["attributes"] = attributes
        writer = obstore.open_writer_async(
            self._store,
            key,
            buffer_size=WRITER_BUFFER,
            max_concurrency=WRITER_CONCURRENCY,
            **kwargs,
        )
        total = 0
        try:
            async for chunk in chunks:
                await writer.write(chunk)
                total += len(chunk)
            if expected_size is not None and total != expected_size:
                raise ValueError(f"storage accepted {total} of {expected_size} bytes")
        except (Exception, asyncio.CancelledError) as exc:
            await _abort_writer(key, writer, exc)
            raise
        return _ObstoreStagedObject(key, writer, total)

    async def get(self, key: str) -> bytes:
        result = await obstore.get_async(self._store, key)
        buf = await result.bytes_async()
        return bytes(buf)

    async def stream(self, key: str) -> AsyncIterator[bytes]:
        result = await obstore.get_async(self._store, key)
        async for chunk in result.stream(min_chunk_size=STREAM_CHUNK):
            yield bytes(chunk)

    async def get_range(self, key: str, *, start: int, length: int) -> bytes:
        # obstore rejects a zero-length range outright, so short-circuit
        # rather than making the callers guard every arithmetic result.
        if length <= 0:
            return b""
        buf = await obstore.get_range_async(self._store, key, start=start, length=length)
        return bytes(buf)

    async def delete(self, key: str) -> None:
        await obstore.delete_async(self._store, key)

    async def delete_many(self, keys: Sequence[str]) -> None:
        # S3 and Azure take many keys in one request. For the others obstore
        # deletes one by one, several at a time, and stops at the first error.
        await obstore.delete_async(self._store, keys)

    async def list(self, prefix: str = "") -> AsyncIterator[ObjectMeta]:
        stream = obstore.list(self._store, prefix=prefix or None)
        batches = await stream.collect_async()
        for entry in batches:
            ts = entry.get("last_modified")
            yield ObjectMeta(
                key=entry["path"],
                size=entry["size"],
                last_modified=ts.timestamp() if ts is not None else None,
                etag=entry.get("e_tag"),
            )

    async def head(self, key: str) -> ObjectMeta | None:
        try:
            entry = await obstore.head_async(self._store, key)
        except FileNotFoundError:
            return None
        ts = entry.get("last_modified")
        return ObjectMeta(
            key=entry["path"],
            size=entry["size"],
            last_modified=ts.timestamp() if ts is not None else None,
            etag=entry.get("e_tag"),
        )

    async def presign_get(self, key: str, expires_in: int) -> str:
        if not self._supports_signing:
            raise NotImplementedError("this storage backend does not support presigned URLs")
        return await obstore.sign_async(self._store, "GET", key, timedelta(seconds=expires_in))


def build_storage(settings: StorageSettings) -> Storage:
    backend = settings.backend
    if backend == "local":
        root = resolve_path(settings.url)
        root.mkdir(parents=True, exist_ok=True)
        # LocalStore requires an existing directory path as a string.
        return ObstoreStorage(LocalStore(str(root)), supports_signing=False)
    if backend == "s3":
        return ObstoreStorage(_build_s3(settings), supports_signing=True)
    if backend == "azure":
        return ObstoreStorage(_build_azure(settings), supports_signing=True)
    if backend == "gcs":
        return ObstoreStorage(_build_gcs(settings), supports_signing=True)
    raise ValueError(f"unknown storage backend: {backend!r}")


def _build_s3(s: StorageSettings) -> S3Store:
    """Construct an S3Store from settings.

    `s.url` must be an ``s3://bucket[/prefix]`` URL. Credentials fall back to the
    standard AWS environment variables / instance profile if not set explicitly.
    """
    kwargs: dict[str, Any] = {}
    if s.region:
        kwargs["region"] = s.region
    if s.access_key_id:
        kwargs["access_key_id"] = s.access_key_id
    if s.secret_access_key:
        kwargs["secret_access_key"] = s.secret_access_key
    if s.endpoint:
        kwargs["endpoint"] = s.endpoint
        if s.endpoint.startswith("http://"):
            kwargs["client_options"] = {"allow_http": True}
    return S3Store.from_url(s.url, **kwargs)


def _build_azure(s: StorageSettings) -> AzureStore:
    """Construct an AzureStore from settings.

    `s.url` should be ``az://container[/prefix]``. Credentials:
    - `access_key_id` maps to Azure storage account name
    - `secret_access_key` maps to account access key
    If either is empty, obstore falls back to `AZURE_STORAGE_*` env vars and
    default credential chain (managed identity / CLI).
    """
    kwargs: dict[str, Any] = {}
    if s.access_key_id:
        kwargs["account_name"] = s.access_key_id
    if s.secret_access_key:
        kwargs["access_key"] = s.secret_access_key
    return AzureStore.from_url(s.url, **kwargs)


def _build_gcs(s: StorageSettings) -> GCSStore:
    """Construct a GCSStore from settings.

    `s.url` should be ``gs://bucket[/prefix]``. Credentials come from
    `GOOGLE_APPLICATION_CREDENTIALS` or instance metadata by default.
    """
    kwargs: dict[str, Any] = {}
    if s.secret_access_key:
        # Treated as inline service-account JSON; obstore also accepts a path via env.
        kwargs["service_account_key"] = s.secret_access_key
    return GCSStore.from_url(s.url, **kwargs)


_storage: Storage | None = None


def get_storage() -> Storage:
    from conda_server.config import get_settings

    global _storage
    if _storage is None:
        _storage = build_storage(get_settings().storage)
    return _storage


def names_ignore_case() -> bool:
    """:attr:`Storage.names_ignore_case` of the configured storage.

    Doesn't open a storage that isn't open yet: comparing names must also
    work while that fails.
    """
    from conda_server.config import get_settings

    if _storage is not None:
        return _storage.names_ignore_case
    return get_settings().storage.backend == "local"


def reset_storage() -> None:
    global _storage
    _storage = None


def set_storage(storage: Storage) -> None:
    """Explicit override — for tests."""
    global _storage
    _storage = storage
