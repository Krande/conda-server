"""Repodata of a user-supplied upstream, as a source for ``rattler.solve``.

Given a channel URL, rattler fetches repodata with an HTTP client of its own,
which accepts no address check. This source fetches it through
``conda_server.upstream_client`` instead, within the limits of
``conda_server.upstream_limits``, and hands rattler the records.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import rattler

from conda_server import upstream_limits as limits
from conda_server.upstream_client import UpstreamNotAllowed, get_upstream_client

_CONCURRENT_SHARDS = 16
# Hashes are binary in a shard and hexadecimal in repodata.json.
_HASH_SIZES = {"sha256": 32, "md5": 16, "legacy_bz2_md5": 16}


@dataclass
class _Shards:
    """A CEP-16 index: package name to shard hash, and where the shards are."""

    base_url: str
    hashes: dict[bytes, bytes]


def _to_json(value: Any, field: str = "") -> Any:
    """msgpack's raw values as JSON ones."""
    if isinstance(value, dict):
        return {(key := _to_json(k)): _to_json(v, key) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_json(v) for v in value]
    if isinstance(value, bytes):
        if len(value) == _HASH_SIZES.get(field):
            return value.hex()
        return value.decode("utf-8", errors="replace")
    return value


def _write_repodata(out: limits.LimitedFile, subdir: str, shard: bytes, what: str) -> None:
    """Write a shard as a ``repodata.json``, one record at a time."""
    out.write(f'{{"info": {json.dumps({"subdir": subdir})}'.encode())
    current = None
    for section, filename, packed in limits.read_shard(shard, what):
        if section != current:
            out.write(f'{"}" if current else ""}, "{section}": {{'.encode())
        with limits.malformed(what):
            entry = f"{json.dumps(_to_json(filename))}: " + json.dumps(
                _to_json(limits.unpack_record(packed, what))
            )
        out.write(f"{', ' if section == current else ''}{entry}".encode())
        current = section
    out.write(b"}}" if current else b"}")


class UpstreamRepodata:
    """A ``rattler.RepoDataSource``. Use as a context manager, for one request.

    Fetches a subdir's shards index and the shards the solve asks for, or the
    whole ``repodata.json`` where the upstream has no shards. What was fetched
    is kept for later solves of the same request.
    """

    def __init__(self, url: str) -> None:
        self._url = url
        self._channel = rattler.Channel(url)
        self._tmp = tempfile.TemporaryDirectory(prefix="conda-upstream-")
        self._indexes: dict[str, _Shards | rattler.SparseRepoData | None] = {}
        self._index_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._shard_slots = asyncio.Semaphore(_CONCURRENT_SHARDS)
        self._records: dict[tuple[str, str], list[rattler.RepoDataRecord]] = {}
        self._disk = limits.Budget(
            "repodata for one preview", limits.PREVIEW_DISK_BYTES, "bytes on disk"
        )
        self._entries = limits.Budget("repodata for one preview", limits.PREVIEW_ENTRIES, "entries")
        self._shard_bytes = limits.Budget(
            "shards for one preview", limits.PREVIEW_SHARDS_BYTES, "bytes in all"
        )
        # rattler turns an exception raised here into text, so the caller
        # looks here to tell a refused address or answer from a failed solve.
        self.refused: UpstreamNotAllowed | limits.UpstreamAnswerRefused | None = None

    def __enter__(self) -> UpstreamRepodata:
        return self

    def __exit__(self, *exc_info: object) -> None:
        for index in self._indexes.values():
            if isinstance(index, rattler.SparseRepoData):
                index.close()
        self._tmp.cleanup()

    def package_names(self, platform: rattler.Platform) -> list[str]:
        """Part of the protocol; a solve looks packages up by name instead."""
        return []

    async def fetch_package_records(
        self, platform: rattler.Platform, name: rattler.PackageName
    ) -> list[rattler.RepoDataRecord]:
        key = (str(platform), name.normalized)
        if self.refused is not None:
            raise self.refused
        if key not in self._records:
            try:
                self._records[key] = await self._fetch_records(key[0], name)
            except (UpstreamNotAllowed, limits.UpstreamAnswerRefused) as exc:
                self.refused = self.refused or exc
                raise
        return self._records[key]

    async def _fetch_small_file(
        self, url: str, what: str, *, received_limit: int, limit: int
    ) -> limits.SmallFile:
        try:
            return await limits.fetch_msgpack_zst(
                get_upstream_client(), url, what, received_limit=received_limit, limit=limit
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise limits.UpstreamAnswerRefused(
                f"upstream fetch failed for {what}: {exc or type(exc).__name__}"
            ) from exc

    async def _fetch_records(
        self, subdir: str, name: rattler.PackageName
    ) -> list[rattler.RepoDataRecord]:
        async with self._index_locks[subdir]:
            if subdir not in self._indexes:
                self._indexes[subdir] = await self._fetch_index(subdir)
        index = self._indexes[subdir]
        if index is None:
            return []
        if isinstance(index, rattler.SparseRepoData):
            return await asyncio.to_thread(index.load_records, name)
        digest = index.hashes.get(name.normalized.encode())
        if digest is None:
            return []
        async with self._shard_slots:
            filename = f"{digest.hex()}.msgpack.zst"
            what = f"{subdir}/{filename}"
            shard = await self._fetch_small_file(
                f"{index.base_url}{filename}",
                what,
                received_limit=limits.SHARD_RECEIVED_BYTES,
                limit=limits.SHARD_BYTES,
            )
            if shard.status >= 400:
                raise limits.UpstreamAnswerRefused(f"upstream returned {shard.status} for {what}")
            self._shard_bytes.take(max(shard.received, len(shard.content)))
            return await asyncio.to_thread(self._parse_shard, subdir, name, shard.content, what)

    def _parse_shard(
        self, subdir: str, name: rattler.PackageName, shard: bytes, what: str
    ) -> list[rattler.RepoDataRecord]:
        # rattler parses records from a repodata file only.
        with tempfile.TemporaryDirectory(dir=self._tmp.name) as tmp:
            path = Path(tmp) / "repodata.json"
            with path.open("wb") as file:
                out = limits.LimitedFile(file, what, limits.REPODATA_BYTES, self._disk)
                _write_repodata(out, subdir, shard, what)
            with rattler.SparseRepoData(self._channel, subdir, path) as sparse:
                records = sparse.load_records(name)
        self._disk.give_back(out.written)
        return records

    async def _fetch_index(self, subdir: str) -> _Shards | rattler.SparseRepoData | None:
        base = f"{self._url}/{subdir}/"
        url = f"{base}repodata_shards.msgpack.zst"
        what = f"{subdir}/repodata_shards.msgpack.zst"
        fetched = await self._fetch_small_file(
            url,
            what,
            received_limit=limits.INDEX_BYTES,
            limit=limits.INDEX_BYTES,
        )
        if fetched.status < 400:
            index = await asyncio.to_thread(limits.read_shards_index, fetched.content, what)
            shards_url = limits.resolve_shards_base_url(self._url, subdir, index.shards_base_url)
            return _Shards(shards_url, index.shards)
        if fetched.status not in (httpx.codes.FORBIDDEN, httpx.codes.NOT_FOUND):
            raise limits.UpstreamAnswerRefused(f"upstream returned {fetched.status} for {what}")

        path = Path(self._tmp.name) / f"{subdir}.json"
        for filename in ("repodata.json.zst", "repodata.json"):
            if await self._download(base + filename, f"{subdir}/{filename}", path):
                return await asyncio.to_thread(rattler.SparseRepoData, self._channel, subdir, path)
        if subdir == "noarch":
            # Every channel has this one, so the URL isn't a channel's.
            raise RuntimeError(f"no repodata at {self._url}")
        return None

    async def _download(self, url: str, what: str, path: Path) -> bool:
        """Stream ``url`` to ``path``, unpacked. False when it doesn't exist."""
        try:
            async with limits.open_upstream(get_upstream_client(), url) as resp:
                if resp.status_code in (httpx.codes.FORBIDDEN, httpx.codes.NOT_FOUND):
                    return False
                if resp.status_code >= 400:
                    raise limits.UpstreamAnswerRefused(
                        f"upstream returned {resp.status_code} for {what}"
                    )
                await limits.download_repodata(resp, what, path, self._disk, self._entries)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise limits.UpstreamAnswerRefused(
                f"upstream fetch failed for {what}: {exc or type(exc).__name__}"
            ) from exc
        return True
