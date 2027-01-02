"""Limits on what upstreams send, and readers that keep to them.

The mirror's HTTP client (``conda_server.mirror``) and the one for addresses
that users give (``conda_server.upstream_client``) are separate, with a
connection pool each, but share the limits defined here. Every answer from an
upstream is limited in the bytes received and in the bytes they unpack to, and
is read piece by piece, so that memory stays bounded meanwhile.
"""

from __future__ import annotations

import asyncio
import json
import mmap
import re
import threading
import zlib
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, cast
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
import msgpack
import zstandard

_KIB = 1024
_MIB = 1024 * _KIB
_GIB = 1024 * _MIB

# --- connections, for both clients -----------------------------------------

TIMEOUT = httpx.Timeout(30.0, read=120.0)
CONNECTIONS = httpx.Limits(max_connections=32, max_keepalive_connections=16)
MAX_REDIRECTS = 20
# Seconds for a whole shards index or shard, redirects included. ``TIMEOUT``
# only limits the wait for the next bytes.
SMALL_FILE_SECONDS = 120.0

# --- sizes -----------------------------------------------------------------
#
# Based on conda-forge, the largest public channel, as of December 2026. The
# largest there is given with each limit. A mirror's files and imported
# packages are limited by ``mirror.max_file_bytes`` and
# ``upload.max_file_bytes`` instead.

# Shards index: 1.0 MB received, 1.2 MB unpacked.
INDEX_BYTES = 8 * _MIB
# Shard: 0.9 MB received, 6.3 MB unpacked, 12,801 records of up to 5 kB.
SHARD_RECEIVED_BYTES = 8 * _MIB
SHARD_BYTES = 24 * _MIB
SHARD_RECORDS = 50_000
RECORD_BYTES = 64 * _KIB  # for any string in a repodata.json too
# repodata.json: 63 MB received, 488 MB unpacked, 850,000 entries. It has grown
# by a quarter to a third every year.
REPODATA_BYTES = 1 * _GIB
REPODATA_ENTRIES = 4_000_000
# For one import preview in all. The repodata.json files of all of
# conda-forge's subdirs together are 2.1 GB with 3.6 million entries.
PREVIEW_DISK_BYTES = 3 * _GIB
PREVIEW_ENTRIES = 8_000_000
# The shards of a large solve are 17 MB.
PREVIEW_SHARDS_BYTES = 256 * _MIB
# Shards indexes kept for browsing, counted unpacked. In memory they take
# about five times as much.
INDEX_CACHE_BYTES = 32 * _MIB

# How much is unpacked, and passed on, at a time.
CHUNK = 1 * _MIB
# How much of a gzip transfer is passed to zlib at once, which copies what
# follows a member, and after how many such steps other work gets its turn.
_GZIP_STEP = 16 * _KIB
_STEPS_AT_ONCE = 100
# A body that isn't needed, such as a redirect's, is read this far and for so
# many seconds. Beyond that the connection is closed.
_DISCARDED_BYTES = 64 * _KIB
_DISCARD_SECONDS = 5.0


# Content codings of a transfer that is unpacked, and those that would have to
# be but aren't supported. Any other value of the header names no compression
# of the transfer: some servers label a ``.tar.bz2`` with ``x-bzip2``, others
# send "none" or a character set. The bytes are then the file's own.
_UNPACKED_CODINGS = frozenset({"gzip", "x-gzip"})
_UNSUPPORTED_CODINGS = frozenset({"deflate", "br", "zstd"})


class UpstreamAnswerRefused(ValueError):
    """An upstream's answer that this server doesn't take. Answered with 502.

    A ``ValueError`` like the import's other refusals: the upstream's trouble,
    not a failure to report.
    """


class UpstreamTooLarge(UpstreamAnswerRefused):
    """An upstream's answer exceeds one of the limits."""

    def __init__(self, name: str, limit: int, unit: str) -> None:
        super().__init__(f"the upstream's {name} is over the limit of {limit} {unit}")


# --- requests --------------------------------------------------------------


@asynccontextmanager
async def open_upstream(
    client: httpx.AsyncClient | Callable[[httpx.URL], httpx.AsyncClient],
    url: str,
    method: str = "GET",
) -> AsyncIterator[httpx.Response]:
    """Request ``url`` and yield the answer with its body unread: see ``read_body``.

    Follows redirects itself, as httpx would read their bodies whole. A
    function in place of ``client`` is asked for the client of each hop.
    """
    client_for = (lambda _: client) if isinstance(client, httpx.AsyncClient) else client
    request = client_for(httpx.URL(url)).build_request(
        method, url, headers={"Accept-Encoding": "gzip"}
    )
    auth: Any = httpx.USE_CLIENT_DEFAULT
    for _ in range(MAX_REDIRECTS + 1):
        response = await client_for(request.url).send(
            request, auth=auth, stream=True, follow_redirects=False
        )
        try:
            if response.next_request is None:
                yield response
                return
            request = response.next_request
            # The Authorization header stays for the same host only, and
            # credentials in the redirect's URL are not used, as in httpx.
            auth = httpx.Auth()
            await discard_body(response)
        finally:
            await response.aclose()
    raise httpx.TooManyRedirects("Exceeded maximum allowed redirects.", request=request)


async def discard_body(response: httpx.Response) -> None:
    """Read a short body that nobody needs, so that the connection can be used again."""
    received = 0
    with suppress(httpx.HTTPError, TimeoutError):
        async with asyncio.timeout(_DISCARD_SECONDS):
            async for part in _raw(response):
                received += len(part)
                if received > _DISCARDED_BYTES:
                    return


def _raw(response: httpx.Response) -> AsyncIterator[bytes]:
    """The body as it arrives, in parts of up to 64 KiB, not decoded."""
    assert isinstance(response.stream, httpx.AsyncByteStream)
    return aiter(response.stream)


class _Gunzip:
    """Unpacks a gzip transfer, which may consist of several members.

    What follows the last member and doesn't start like another is ignored.
    """

    _MAGIC = b"\x1f\x8b"

    def __init__(self) -> None:
        # The member being unpacked, None between two and after the last one.
        self._member: Any = self._new_member()
        # The first byte of a member whose second one hasn't arrived.
        self._start = b""
        self._ended = False

    @staticmethod
    def _new_member() -> Any:
        return zlib.decompressobj(wbits=zlib.MAX_WBITS | 16)

    @property
    def complete(self) -> bool:
        """Whether the transfer may end here."""
        return self._member is None and not self._start

    def unpack(self, part: bytes, name: str) -> Iterator[bytes]:
        """Yield what the next part unpacks to, up to ``CHUNK`` at a time. May be empty."""
        part, self._start = self._start + part, b""
        position = 0
        while position < len(part) and not self._ended:
            if self._member is None:
                start = part[position : position + 2]
                if start == self._MAGIC[:1]:
                    self._start = start
                    return
                if start != self._MAGIC:
                    self._ended = True
                    return
                self._member = self._new_member()
            step = part[position : position + _GZIP_STEP]
            try:
                data = self._member.decompress(step, CHUNK)
            except zlib.error as exc:
                raise UpstreamAnswerRefused(
                    f"the upstream's {name} is not valid gzip: {exc}"
                ) from exc
            if self._member.eof:
                position += len(step) - len(self._member.unused_data)
                self._member = None
            else:
                position += len(step) - len(self._member.unconsumed_tail)
            yield data


async def read_body(
    response: httpx.Response, name: str, limit: int, *, received_limit: int | None = None
) -> AsyncIterator[bytes]:
    """Yield the body in pieces of about ``CHUNK``, without its transfer compression.

    ``limit`` is for the bytes yielded, ``received_limit`` (the same if not
    given) for those received. Raises ``UpstreamTooLarge`` past either, before
    the transfer if the upstream announces the size. gzip is unpacked, once;
    another compression is refused, and any other content encoding ignored.
    ``name`` is the file's in messages.
    """
    codings = [
        coding.lower()
        for coding in response.headers.get_list("content-encoding", split_commas=True)
        if coding.lower() in _UNPACKED_CODINGS | _UNSUPPORTED_CODINGS
    ]
    if len(codings) > 1 or not _UNPACKED_CODINGS.issuperset(codings):
        raise UpstreamAnswerRefused(
            f"the upstream's {name} is sent with content encoding "
            f"{', '.join(codings)[:100]!r}; only gzip, once, is supported"
        )
    unzip = _Gunzip() if codings else None

    if received_limit is None:
        received_limit = limit
    # What can't be compressed gets a little larger as gzip.
    allowed = received_limit + (received_limit // 1024 + 1024 if unzip else 0)
    announced = response.headers.get("content-length", "")
    if announced.isdecimal() and int(announced[:20]) > allowed:
        raise UpstreamTooLarge(name, received_limit, "bytes")

    received = unpacked = steps = 0
    piece = bytearray()
    async for part in _raw(response):
        received += len(part)
        if received > allowed:
            raise UpstreamTooLarge(name, received_limit, "bytes")
        for data in unzip.unpack(part, name) if unzip else (part,):
            unpacked += len(data)
            if unpacked > limit:
                raise UpstreamTooLarge(name, limit, "bytes unpacked" if unzip else "bytes")
            piece += data
            steps += 1
            if len(piece) >= CHUNK:
                yield bytes(piece)
                piece.clear()
                steps = _STEPS_AT_ONCE
            if steps >= _STEPS_AT_ONCE:
                # One part can unpack to many pieces, or hold many members.
                steps = 0
                await asyncio.sleep(0)
    if unzip is not None and received and not unzip.complete:
        raise UpstreamAnswerRefused(f"the upstream's {name} ends in the middle of its gzip data")
    if piece:
        yield bytes(piece)


@dataclass(frozen=True)
class SmallFile:
    status: int
    # Empty for an error status, whose body isn't read.
    content: bytes
    received: int


async def fetch_msgpack_zst(
    client: httpx.AsyncClient, url: str, name: str, *, received_limit: int, limit: int
) -> SmallFile:
    """Fetch a shards index or shard and return it without its zstd compression."""
    try:
        async with asyncio.timeout(SMALL_FILE_SECONDS), open_upstream(client, url) as response:
            if response.status_code >= 400:
                return SmallFile(response.status_code, b"", 0)
            blob = b"".join([part async for part in read_body(response, name, received_limit)])
    except TimeoutError as exc:
        raise UpstreamAnswerRefused(
            f"the upstream's {name} took longer than the limit of {SMALL_FILE_SECONDS:g} seconds"
        ) from exc
    content = await asyncio.to_thread(_unpack_zst, blob, name, limit)
    return SmallFile(response.status_code, content, len(blob))


_ZSTD_END_MARKER = b"\x00conda-server-zstd-eof\xff"
_ZSTD_END_FRAME = zstandard.ZstdCompressor(write_checksum=True).compress(_ZSTD_END_MARKER)


class _ZstdSink:
    """Forwards unpacked bytes to ``target``, or into ``probe`` during the end check."""

    def __init__(self, target: IO[bytes]) -> None:
        self._target = target
        self.probe: bytearray | None = None

    def write(self, data: bytes) -> int:
        if self.probe is not None:
            if len(self.probe) + len(data) > len(_ZSTD_END_MARKER):
                raise zstandard.ZstdError("unexpected output at end of zstd stream")
            self.probe += data
            return len(data)
        return self._target.write(data)


class _ZstdWriter:
    """Unpacks a zstd stream into ``target`` and verifies at EOF that the frame finished.

    ``stream_writer`` unpacks in bounded pieces (128 KiB), unlike ``decompressobj``,
    but does not report a truncated frame on close. ``finish`` feeds a small
    valid frame with a checksum one byte at a time: at a frame boundary it
    decodes to the known marker; mid-frame it fails or produces other bytes.
    """

    def __init__(self, target: IO[bytes]) -> None:
        self._sink = _ZstdSink(target)
        self._writer = zstandard.ZstdDecompressor().stream_writer(
            cast(IO[bytes], self._sink), closefd=False
        )
        self._received = 0

    def write(self, part: bytes) -> int:
        self._received += len(part)
        return self._writer.write(part)

    def finish(self, name: str) -> None:
        if not self._received:
            raise UpstreamAnswerRefused(f"the upstream's {name} is malformed")
        self._sink.probe = bytearray()
        try:
            for i in range(len(_ZSTD_END_FRAME)):
                self._writer.write(_ZSTD_END_FRAME[i : i + 1])
        except zstandard.ZstdError as exc:
            raise UpstreamAnswerRefused(
                f"the upstream's {name} ends in the middle of its zstd data"
            ) from exc
        if bytes(self._sink.probe) != _ZSTD_END_MARKER:
            raise UpstreamAnswerRefused(
                f"the upstream's {name} ends in the middle of its zstd data"
            )


def _unpack_zst(blob: bytes, name: str, limit: int) -> bytes:
    unpacked = bytearray()

    class _BoundedBuffer:
        def write(self, data: bytes) -> int:
            if len(unpacked) + len(data) > limit:
                raise UpstreamTooLarge(name, limit, "bytes unpacked")
            unpacked.extend(data)
            return len(data)

    # Not ``decompress()``: that needs the content size in the frame header,
    # and rattler-index writes frames without it.
    writer = _ZstdWriter(cast(IO[bytes], _BoundedBuffer()))
    with malformed(name):
        writer.write(blob)
        writer.finish(name)
    return bytes(unpacked)


# --- msgpack ---------------------------------------------------------------


@contextmanager
def malformed(name: str) -> Iterator[None]:
    """Refuse an answer that can't be parsed."""
    try:
        yield
    except UpstreamAnswerRefused:
        raise
    except (
        msgpack.UnpackException,
        zstandard.ZstdError,
        ArithmeticError,
        RecursionError,
        TypeError,
        ValueError,
    ) as exc:
        raise UpstreamAnswerRefused(f"the upstream's {name} is malformed") from exc


class _Reader:
    """Walks through msgpack data without building more than one small value at a time."""

    def __init__(self, raw: bytes) -> None:
        self._raw = raw
        # Containers are entered or taken whole by ``packed``, never built here.
        self._unpacker = msgpack.Unpacker(
            raw=True, max_buffer_size=max(len(raw), 1), max_array_len=0, max_map_len=0
        )
        self._unpacker.feed(raw)

    def fields(self) -> Iterator[bytes]:
        """The keys of the map that comes next. Read or skip the value after each."""
        for _ in range(self._unpacker.read_map_header()):
            yield self.string()

    def string(self) -> bytes:
        value = self._unpacker.unpack()
        if not isinstance(value, bytes):
            raise TypeError("not a string")
        return value

    def packed(self, name: str) -> bytes:
        """The next value as it is, checked to be complete.

        Every length it declares is then covered by data, so it can be
        unpacked in memory proportional to its size.
        """
        start = self._unpacker.tell()
        self._unpacker.skip()
        end = self._unpacker.tell()
        if end - start > RECORD_BYTES:
            raise UpstreamTooLarge(name, RECORD_BYTES, "bytes for one record")
        return self._raw[start:end]

    def skip(self) -> None:
        self._unpacker.skip()

    def skip_nil(self) -> bool:
        position = self._unpacker.tell()
        if self._raw[position : position + 1] != b"\xc0":
            return False
        self._unpacker.skip()
        return True


def unpack_record(packed: bytes, name: str) -> Any:
    """A value that ``read_shard`` returned, with strings as bytes."""
    with malformed(name):
        return msgpack.unpackb(packed, raw=True)


@dataclass(frozen=True)
class ShardsIndex:
    """What is needed of a CEP-16 shards index."""

    # Package name to the 32-byte sha256 of its shard.
    shards: dict[bytes, bytes]
    # ``info.shards_base_url`` as the upstream wrote it. Unchecked: a search
    # doesn't use it, so a bad one must not fail there.
    shards_base_url: Any


def resolve_shards_base_url(upstream_url: str, subdir: str, shards_base_url: Any) -> str:
    """Base directory URL for a subdir's CEP-16 shards, ending with ``/``.

    ``shards_base_url`` is relative to the index, so to the subdir, or
    absolute, possibly on another host. Absent or empty means the subdir
    itself. As in rattler, it names a directory with or without a trailing
    slash.

    It comes from the upstream, so only http(s) with a host is accepted.
    Whether the host may be contacted is up to the upstream client.
    """
    subdir_url = f"{upstream_url.rstrip('/')}/{subdir}/"
    try:
        raw = b"" if shards_base_url is None else shards_base_url
        if not isinstance(raw, bytes):
            raise TypeError("shards_base_url must be bytes")
        parts = urlsplit(urljoin(subdir_url, raw.decode("utf-8")))
        netloc = parts.netloc
        if netloc != urlsplit(subdir_url).netloc:
            # Credentials are only ever the ones in the user's own URL.
            netloc = netloc.rpartition("@")[2]
        path = parts.path.removesuffix("/") + "/"
        url = httpx.URL(urlunsplit((parts.scheme, netloc, path, "", "")))
        usable = url.scheme in ("http", "https") and bool(url.host)
    except (AttributeError, TypeError, ValueError, httpx.InvalidURL):
        usable = False
    if not usable:
        raise UpstreamAnswerRefused("upstream shards index has an invalid shards_base_url")
    return str(url)


def shard_url(upstream_url: str, subdir: str, shards_base_url: Any, sha_hex: str) -> str:
    """URL of a shard, given the index's ``info.shards_base_url``."""
    return f"{resolve_shards_base_url(upstream_url, subdir, shards_base_url)}{sha_hex}.msgpack.zst"


def read_shards_index(raw: bytes, name: str) -> ShardsIndex:
    shards: dict[bytes, bytes] | None = None
    info: Any = None
    with malformed(name):
        reader = _Reader(raw)
        for field in reader.fields():
            if field == b"shards":
                shards = {}
                for package in reader.fields():
                    digest = reader.string()
                    if len(digest) != 32:
                        raise ValueError("not a sha256")
                    shards[package] = digest
            elif field == b"info":
                info = msgpack.unpackb(reader.packed(name), raw=True)
            else:
                reader.skip()
        if shards is None:
            raise ValueError("no shards")
    return ShardsIndex(
        shards=shards,
        shards_base_url=info.get(b"shards_base_url") if isinstance(info, dict) else None,
    )


def read_shard(raw: bytes, name: str) -> Iterator[tuple[str, bytes, bytes]]:
    """Yield section, file name and record of each package in a CEP-16 shard.

    Records come still packed, for ``unpack_record``.
    """
    records = 0
    with malformed(name):
        reader = _Reader(raw)
        for field in reader.fields():
            # Other fields count too, so that there can't be any number of them.
            records += 1
            if field not in (b"packages", b"packages.conda"):
                reader.skip()
            elif not reader.skip_nil():
                for filename in reader.fields():
                    records += 1
                    if records > SHARD_RECORDS:
                        break
                    yield field.decode(), filename, reader.packed(name)
            if records > SHARD_RECORDS:
                raise UpstreamTooLarge(name, SHARD_RECORDS, "records")


# --- repodata.json ---------------------------------------------------------


class Budget:
    """A limit that several files share. Used from several threads."""

    def __init__(self, what: str, limit: int, unit: str) -> None:
        self._what, self._limit, self._unit = what, limit, unit
        self._used = 0
        self._lock = threading.Lock()

    def take(self, amount: int) -> None:
        with self._lock:
            if self._used + amount > self._limit:
                raise UpstreamTooLarge(self._what, self._limit, self._unit)
            self._used += amount

    def give_back(self, amount: int) -> None:
        with self._lock:
            self._used -= amount


class LimitedFile:
    """Writes to a file up to a limit of its own and within a shared one."""

    def __init__(self, file: IO[bytes], name: str, limit: int, disk: Budget) -> None:
        self._file, self._name, self._limit, self._disk = file, name, limit, disk
        self.written = 0

    def write(self, data: bytes) -> int:
        if self.written + len(data) > self._limit:
            raise UpstreamTooLarge(self._name, self._limit, "bytes unpacked")
        self._disk.take(len(data))
        self.written += len(data)
        return self._file.write(data)


async def download_repodata(
    response: httpx.Response, name: str, path: Path, disk: Budget, entries: Budget
) -> None:
    """Write a ``repodata.json`` or ``repodata.json.zst`` to ``path``, unpacked."""
    with path.open("wb") as file:
        out = LimitedFile(file, name, REPODATA_BYTES, disk)
        # Passes on what it unpacks in pieces of 128 KiB.
        zstd_writer = _ZstdWriter(cast(IO[bytes], out)) if name.endswith(".zst") else None
        sink: _ZstdWriter | LimitedFile = zstd_writer if zstd_writer is not None else out
        async for part in read_body(response, name, REPODATA_BYTES):
            with malformed(name):
                await asyncio.to_thread(sink.write, part)
        if zstd_writer is not None:
            await asyncio.to_thread(zstd_writer.finish, name)
    entries.take(await asyncio.to_thread(_count_entries, path, name))


# How far one match goes, at most. ``re`` keeps the interpreter lock during a
# match, so other threads, the event loop's included, wait for its end.
_COUNT_STEP = 64 * _KIB

_FLAT = rb'[^"{}\[\]]*+'
_STRING = rb'"[^"\\]*+(?:\\.[^"\\]*+)*+"'


def _nested(inner: bytes) -> bytes:
    """A JSON map or list whose values are matched by ``inner``."""
    return rb"[{\[]" + _FLAT + rb"(?:(?:" + inner + rb")" + _FLAT + rb")*+[}\]]"


_RECORD = re.compile(
    _FLAT
    + _STRING
    + rb"\s*+:\s*+"
    + _nested(_STRING + b"|" + _nested(_STRING + b"|" + _nested(_STRING))),
    re.DOTALL,
)
_TOKEN = re.compile(_FLAT + rb"(" + _STRING + rb"|[{}\[\]])", re.DOTALL)
# What a token starts with, and what a string holds. Both can go on from
# wherever a match of theirs ended: that is never within an escape.
_PLAIN = re.compile(_FLAT)
_TEXT = re.compile(rb'[^"\\]*+(?:\\.[^"\\]*+)*+', re.DOTALL)


def _count_entries(path: Path, name: str) -> int:
    """How many entries rattler could find in a ``repodata.json``, at most.

    rattler keeps every file name in memory, whatever its record holds. Here a
    record of up to ``RECORD_BYTES`` counts as one entry. Anything larger is
    entered, and each string and bracket in it counts, as they do outside of
    records. A single string over ``RECORD_BYTES`` is refused: rattler keeps
    one or two copies of those it uses, such as the base URL or a license.
    """
    if not path.stat().st_size:
        return 0  # can't be mapped
    count = depth = position = 0
    # The last string in the outermost map: the section, once inside one.
    section: str | None = None
    section_start = 0
    with path.open("rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
        while True:
            # Packages are one level deeper in "v3", which has a map for each format.
            record = None
            if depth >= (3 if section == "v3" else 2):
                record = _RECORD.match(data, position, position + RECORD_BYTES)
            if record is not None:
                position = record.end()
            else:
                token = _next_token(data, position)
                if token is None:
                    return count
                start, position = token
                if position - start > RECORD_BYTES:
                    raise UpstreamTooLarge(name, RECORD_BYTES, "bytes for one string")
                first = data[start]
                if first in b"{[":
                    if depth == 1:
                        section_start = start
                    depth += 1
                elif first in b"}]":
                    depth -= 1
                elif depth == 1:
                    section = _short_text(data, start, position)
            count += 1
            if count > REPODATA_ENTRIES:
                raise UpstreamTooLarge(name, REPODATA_ENTRIES, "entries")
            if section == "info" and depth > 1 and position - section_start > RECORD_BYTES:
                # rattler keeps more of this one than of a package.
                raise UpstreamTooLarge(name, RECORD_BYTES, "bytes for its info")


def _next_token(data: mmap.mmap, position: int) -> tuple[int, int] | None:
    """Where the next string or bracket starts and ends, None if none is complete.

    A string over ``RECORD_BYTES`` isn't followed to its end.
    """
    token = _TOKEN.match(data, position, position + _COUNT_STEP)
    if token is not None:
        return token.span(1)
    # It ends beyond the step, or the file does.
    start = _end_of_run(_PLAIN, data, position, len(data))
    if start == len(data):
        return None
    if data[start] != ord('"'):
        return start, start + 1
    end = _end_of_run(_TEXT, data, start + 1, start + RECORD_BYTES)
    if data[end : end + 1] == b'"':
        return start, end + 1
    # The string is too long, or the file ends within it.
    return (start, end) if end - start > RECORD_BYTES else None


def _end_of_run(pattern: re.Pattern[bytes], data: mmap.mmap, position: int, enough: int) -> int:
    """Where the text that ``pattern`` matches ends, or a place beyond ``enough``."""
    while position <= enough:
        match = pattern.match(data, position, position + _COUNT_STEP)
        assert match is not None  # matches nothing, too
        if match.end() == position:
            break
        position = match.end()
    return position


def _short_text(data: mmap.mmap, start: int, end: int) -> str | None:
    """The string at ``start``, unescaped. None for one too long to be a section's name."""
    try:
        return str(json.loads(data[start:end])) if end - start < 100 else None
    except ValueError:
        return None
