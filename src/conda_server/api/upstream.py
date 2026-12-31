"""Upstream-channel browsing for the import-from-upstream flow.

Two endpoints, both authenticated (we don't want to expose an open
conda-forge proxy):

- ``GET /api/upstream/search`` — substring match on package names from
  the upstream's CEP-16 shards index. Returns the matching names and a
  signal whether each is available locally.
- ``GET /api/upstream/versions`` — fetch a single name's shard and
  enumerate its versions, ready to be passed to ``import``.

Why two endpoints rather than one fat search-with-versions: a
substring match for "py" against conda-forge linux-64 hits thousands
of shards. Listing names is cheap (one ~1 MB shards index decode);
listing every version of every match would mean pulling thousands of
small shards. Splitting lets the UI show a compact first page and pull
detail only for whatever the operator actually wants to import.

Sharded repodata only — no fallback to the monolithic 400 MB
``repodata.json``. CEP-16 has been the canonical conda-forge format
for a while, and a non-sharded upstream is an explicit out-of-scope
case for now (we'd add ijson stream-parsing if a real user hits it).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import select

from conda_server import upstream_limits as limits
from conda_server.auth import current_user, visible_channel_or_404, visible_channels_stmt
from conda_server.db import SessionDep
from conda_server.logging import get_logger
from conda_server.models import Package, PackageVersion, User
from conda_server.upstream_client import get_upstream_client
from conda_server.versions import sort_versions

router = APIRouter(prefix="/upstream", tags=["upstream"])
log = get_logger(__name__)

VALID_SUBDIRS = {
    "noarch",
    "linux-64",
    "linux-aarch64",
    "linux-ppc64le",
    "osx-64",
    "osx-arm64",
    "win-64",
}

_MAX_SEARCH_RESULTS = 50
_MAX_VERSIONS_PER_PACKAGE = 200
_SHARDS_INDEX_TTL_SECONDS = 600  # 10 min — same ballpark as our mirror cache.


class UpstreamPackageHit(BaseModel):
    """One upstream package name + a signal whether we already have it locally."""

    name: str
    # Names of locally-visible non-mirror channels that already index
    # this package (any version). Empty list = not yet imported anywhere.
    in_channels: list[str] = []


class UpstreamSearchResult(BaseModel):
    upstream_url: str
    subdir: str
    matched: int
    truncated: bool
    packages: list[UpstreamPackageHit]


class UpstreamVersion(BaseModel):
    name: str
    version: str
    build: str
    build_number: int = 0
    subdir: str
    filename: str
    size: int | None = None
    sha256: str | None = None
    md5: str | None = None
    depends: list[str] = []
    constrains: list[str] = []
    # True when this exact filename already lives in the channel the
    # operator is importing into. Lets the UI grey out duplicates.
    in_target_channel: bool = False


class UpstreamVersionsResult(BaseModel):
    upstream_url: str
    subdir: str
    name: str
    versions: list[UpstreamVersion]
    truncated: bool


class _ShardsCache:
    """In-process cache of shards indexes, by upstream URL and subdir.

    Entries expire after ``_SHARDS_INDEX_TTL_SECONDS``. All together are
    limited to ``INDEX_CACHE_BYTES``: the oldest are dropped for new ones.
    """

    # Counted for each entry on top of its index and URL.
    _OVERHEAD = 1024

    def __init__(self) -> None:
        # Time of the fetch, size, index. Oldest first.
        self._entries: dict[tuple[str, str], tuple[float, int, limits.ShardsIndex]] = {}
        self._size = 0

    def __len__(self) -> int:
        self._drop_expired()
        return len(self._entries)

    def get(self, key: tuple[str, str]) -> limits.ShardsIndex | None:
        self._drop_expired()
        entry = self._entries.get(key)
        return entry[2] if entry else None

    def put(self, key: tuple[str, str], index: limits.ShardsIndex, size: int) -> None:
        self._drop_expired()
        self._drop(key)
        size += len(key[0]) + self._OVERHEAD
        self._entries[key] = (time.monotonic(), size, index)
        self._size += size
        while self._size > limits.INDEX_CACHE_BYTES:
            self._drop(next(iter(self._entries)))

    def clear(self) -> None:
        self._entries.clear()
        self._size = 0

    def _drop(self, key: tuple[str, str]) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._size -= entry[1]

    def _drop_expired(self) -> None:
        oldest = time.monotonic() - _SHARDS_INDEX_TTL_SECONDS
        for key, (fetched, _, _) in list(self._entries.items()):
            if fetched > oldest:
                break
            self._drop(key)


# Each pod has its own.
_shards_cache = _ShardsCache()


@dataclass(slots=True)
class _Build:
    """A shard's record, still packed, with what it is sorted by."""

    version: str
    build: str
    build_number: int
    subdir: str
    section: str
    filename: bytes
    packed: bytes


def _normalize_url(url: str) -> str:
    """The upstream URL as used in requests and answers; 400 unless http(s)."""
    upstream_url = url.strip().rstrip("/")
    if not upstream_url.startswith(("http://", "https://")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="upstream url must be http(s)://",
        )
    return upstream_url


def _shards_index_url(upstream_url: str, subdir: str) -> str:
    return f"{upstream_url}/{subdir}/repodata_shards.msgpack.zst"


def _shard_url(upstream_url: str, subdir: str, shards_base_url: Any, sha_hex: str) -> str:
    """URL of a shard, given the index's ``info.shards_base_url``.

    That one is relative to the index, so to the subdir, or absolute, possibly
    on another host. Absent or empty means the subdir itself. As in rattler, it
    names a directory with or without a trailing slash.

    It comes from the upstream, so only http(s) is accepted. Whether the host
    may be contacted is up to the upstream client.
    """
    subdir_url = f"{upstream_url}/{subdir}/"
    try:
        parts = urlsplit(urljoin(subdir_url, (shards_base_url or b"").decode("utf-8")))
        netloc = parts.netloc
        if netloc != urlsplit(subdir_url).netloc:
            # Credentials are only ever the ones in the user's own URL.
            netloc = netloc.rpartition("@")[2]
        path = f"{parts.path.removesuffix('/')}/{sha_hex}.msgpack.zst"
        url = httpx.URL(urlunsplit((parts.scheme, netloc, path, "", "")))
        usable = url.scheme in ("http", "https") and bool(url.host)
    except (AttributeError, ValueError, httpx.InvalidURL):
        usable = False
    if not usable:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="upstream shards index has an invalid shards_base_url",
        )
    return str(url)


async def _fetch_small_file(
    url: str, what: str, received_limit: int, limit: int
) -> limits.SmallFile:
    try:
        return await limits.fetch_msgpack_zst(
            get_upstream_client(), url, what, received_limit=received_limit, limit=limit
        )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"upstream fetch failed: {exc}",
        ) from exc


async def _fetch_shards_index(upstream_url: str, subdir: str) -> limits.ShardsIndex:
    """Cached fetch of an upstream's CEP-16 shards index.

    Cache TTL bounds drift; on miss we fetch fresh.
    """
    key = (upstream_url, subdir)
    cached = _shards_cache.get(key)
    if cached is not None:
        return cached

    url = _shards_index_url(upstream_url, subdir)
    what = f"{subdir}/repodata_shards.msgpack.zst"
    fetched = await _fetch_small_file(url, what, limits.INDEX_BYTES, limits.INDEX_BYTES)
    if fetched.status == 404:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                "upstream doesn't expose CEP-16 sharded repodata for this subdir "
                f"({url}); only sharded upstreams are supported for now"
            ),
        )
    if fetched.status >= 400:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"upstream returned {fetched.status} for shards index",
        )

    index = await asyncio.to_thread(limits.read_shards_index, fetched.content, what)
    _shards_cache.put(key, index, len(fetched.content))
    return index


async def _fetch_shard(url: str, what: str) -> bytes | None:
    """Fetch one per-name shard, unpacked. Returns None on 404."""
    fetched = await _fetch_small_file(url, what, limits.SHARD_RECEIVED_BYTES, limits.SHARD_BYTES)
    if fetched.status == 404:
        return None
    if fetched.status >= 400:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"upstream returned {fetched.status} for shard",
        )
    return fetched.content


def _newest_versions(
    shard: bytes, what: str, name: str, subdir: str
) -> tuple[list[UpstreamVersion], bool]:
    """The newest versions in a shard, and whether there are more.

    Only what they are sorted by is unpacked for all of them.
    """
    builds: list[_Build] = []
    with limits.malformed(what):
        for section, filename, packed in limits.read_shard(shard, what):
            info = limits.unpack_record(packed, what)
            if isinstance(info, dict):
                builds.append(
                    _Build(
                        version=_str(info.get(b"version")) or "",
                        build=_str(info.get(b"build")) or "",
                        build_number=int(info.get(b"build_number") or 0),
                        subdir=_str(info.get(b"subdir")) or subdir,
                        section=section,
                        filename=filename,
                        packed=packed,
                    )
                )
        # Of two archives of one build, the ".conda" comes first.
        builds.sort(key=lambda build: build.section != "packages.conda")
        builds = sort_versions(builds)
        versions = [
            _upstream_version(build, limits.unpack_record(build.packed, what), name)
            for build in builds[:_MAX_VERSIONS_PER_PACKAGE]
        ]
    return versions, len(builds) > len(versions)


def _upstream_version(build: _Build, info: dict[bytes, Any], name: str) -> UpstreamVersion:
    return UpstreamVersion(
        name=_str(info.get(b"name")) or name,
        version=build.version,
        build=build.build,
        build_number=build.build_number,
        subdir=build.subdir,
        filename=build.filename.decode("utf-8", errors="replace"),
        size=_int_or_none(info.get(b"size")),
        sha256=_str_or_none(info.get(b"sha256")),
        md5=_str_or_none(info.get(b"md5")),
        depends=_str_list(info.get(b"depends")),
        constrains=_str_list(info.get(b"constrains")),
    )


@router.get("/search", response_model=UpstreamSearchResult)
async def upstream_search(
    session: SessionDep,
    user: Annotated[User, Depends(current_user)],
    url: str = Query(
        ..., description="Upstream channel URL, e.g. https://conda.anaconda.org/conda-forge"
    ),
    subdir: str = Query(..., description="Subdir to search, e.g. linux-64"),
    name: str = Query(
        ..., min_length=1, max_length=128, description="Substring to match against package names"
    ),
) -> UpstreamSearchResult:
    """Substring-match upstream package names from the CEP-16 shards index."""
    if subdir not in VALID_SUBDIRS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid subdir")
    upstream_url = _normalize_url(url)

    shards = (await _fetch_shards_index(upstream_url, subdir)).shards
    needle = name.strip().lower().encode("utf-8")

    matched_names: list[str] = []
    total_matches = 0
    for shard_name in shards:
        if needle in shard_name.lower():
            total_matches += 1
            if len(matched_names) < _MAX_SEARCH_RESULTS:
                matched_names.append(shard_name.decode("utf-8", errors="replace"))

    # Cross-reference with the local non-mirror channels the caller may see,
    # so the UI can signal duplicates ("already in: my-channel, other-channel").
    in_channels_by_name: dict[str, list[str]] = {n: [] for n in matched_names}
    if matched_names:
        visible = visible_channels_stmt(user).subquery()
        result = await session.execute(
            select(Package.name, visible.c.name.label("channel_name"))
            .join(visible, visible.c.id == Package.channel_id)
            .where(
                Package.name.in_(matched_names),
                visible.c.mirror_url.is_(None),
            )
        )
        for pkg_name, channel_name in result:
            if pkg_name in in_channels_by_name:
                in_channels_by_name[pkg_name].append(channel_name)

    return UpstreamSearchResult(
        upstream_url=upstream_url,
        subdir=subdir,
        matched=total_matches,
        truncated=total_matches > len(matched_names),
        packages=[
            UpstreamPackageHit(name=n, in_channels=sorted(set(in_channels_by_name[n])))
            for n in matched_names
        ],
    )


@router.get("/versions", response_model=UpstreamVersionsResult)
async def upstream_versions(
    session: SessionDep,
    user: Annotated[User, Depends(current_user)],
    url: str = Query(...),
    subdir: str = Query(...),
    name: str = Query(..., min_length=1, max_length=128),
    target_channel: str | None = Query(
        None,
        description="Channel name the import is targeting; sets in_target_channel on each result.",
    ),
) -> UpstreamVersionsResult:
    """Enumerate every published version + build of a single upstream package."""
    if subdir not in VALID_SUBDIRS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid subdir")
    upstream_url = _normalize_url(url)
    # Resolved before any upstream request, so that the answer for a hidden or
    # missing channel doesn't depend on the package or the upstream.
    target = await visible_channel_or_404(session, target_channel, user) if target_channel else None

    index = await _fetch_shards_index(upstream_url, subdir)
    sha_bytes = index.shards.get(name.encode("utf-8"))
    if sha_bytes is None:
        return UpstreamVersionsResult(
            upstream_url=upstream_url,
            subdir=subdir,
            name=name,
            versions=[],
            truncated=False,
        )
    what = f"{subdir}/{sha_bytes.hex()}.msgpack.zst"
    shard = await _fetch_shard(
        _shard_url(upstream_url, subdir, index.shards_base_url, sha_bytes.hex()), what
    )
    if shard is None:
        return UpstreamVersionsResult(
            upstream_url=upstream_url,
            subdir=subdir,
            name=name,
            versions=[],
            truncated=False,
        )

    # Shard contains both old-style ".tar.bz2" entries under "packages"
    # and modern ".conda" entries under "packages.conda". Surface both.
    out, truncated = await asyncio.to_thread(_newest_versions, shard, what, name, subdir)

    if target is not None and out:
        existing = await session.execute(
            select(PackageVersion.filename, PackageVersion.subdir)
            .join(Package, Package.id == PackageVersion.package_id)
            .where(Package.channel_id == target.id, Package.name == name)
        )
        owned = {(s, f) for f, s in existing}
        for v in out:
            if (v.subdir, v.filename) in owned:
                v.in_target_channel = True

    return UpstreamVersionsResult(
        upstream_url=upstream_url,
        subdir=subdir,
        name=name,
        versions=out,
        truncated=truncated,
    )


def _str(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return str(v)


def _str_or_none(v: Any) -> str | None:
    s = _str(v)
    return s if s else None


def _int_or_none(v: Any) -> int | None:
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _str_list(v: Any) -> list[str]:
    if not isinstance(v, list):
        return []
    return [_str(x) or "" for x in v]
