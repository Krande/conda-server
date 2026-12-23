"""Repodata of a user-supplied upstream, as a source for ``rattler.solve``.

Given a channel URL, rattler fetches repodata with an HTTP client of its own,
which accepts no address check. This source fetches it through
``conda_server.upstream_client`` instead and hands rattler the records.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
import msgpack
import rattler
import zstandard

from conda_server.upstream_client import UpstreamNotAllowed, get_upstream_client

_CONCURRENT_SHARDS = 16
# Hashes are binary in a shard and hexadecimal in repodata.json.
_HASH_SIZES = {"sha256": 32, "md5": 16, "legacy_bz2_md5": 16}


@dataclass
class _Shards:
    """A CEP-16 index: package name to shard hash, and where the shards are."""

    base_url: str
    hashes: dict[bytes, bytes]


def _decode(blob: bytes) -> Any:
    return msgpack.unpackb(zstandard.ZstdDecompressor().decompressobj().decompress(blob), raw=True)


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
        # rattler turns an exception raised here into text, so the caller
        # looks here to tell a refused address from a failed solve.
        self.refused: UpstreamNotAllowed | None = None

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
        if key not in self._records:
            try:
                self._records[key] = await self._fetch_records(key[0], name)
            except UpstreamNotAllowed as exc:
                self.refused = exc
                raise
        return self._records[key]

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
            url = urljoin(index.base_url, f"{digest.hex()}.msgpack.zst")
            resp = await get_upstream_client().get(url)
            resp.raise_for_status()
            return await asyncio.to_thread(self._parse_shard, subdir, name, resp.content)

    def _parse_shard(
        self, subdir: str, name: rattler.PackageName, blob: bytes
    ) -> list[rattler.RepoDataRecord]:
        shard = _to_json(_decode(blob))
        repodata = {k: shard.get(k) or {} for k in ("packages", "packages.conda")}
        # rattler parses records from a repodata file only.
        with tempfile.TemporaryDirectory(dir=self._tmp.name) as tmp:
            path = Path(tmp) / "repodata.json"
            path.write_text(json.dumps({"info": {"subdir": subdir}, **repodata}))
            with rattler.SparseRepoData(self._channel, subdir, path) as sparse:
                return sparse.load_records(name)

    async def _fetch_index(self, subdir: str) -> _Shards | rattler.SparseRepoData | None:
        base = f"{self._url}/{subdir}/"
        url = f"{base}repodata_shards.msgpack.zst"
        resp = await get_upstream_client().get(url)
        if resp.status_code < 400:
            index = _decode(resp.content)
            shards_base = index[b"info"].get(b"shards_base_url") or b""
            shards_url = urljoin(url, shards_base.decode())
            return _Shards(shards_url.rstrip("/") + "/" if shards_base else base, index[b"shards"])

        path = Path(self._tmp.name) / f"{subdir}.json"
        for filename in ("repodata.json.zst", "repodata.json"):
            if await self._download(base + filename, path):
                return await asyncio.to_thread(rattler.SparseRepoData, self._channel, subdir, path)
        if subdir == "noarch":
            # Every channel has this one, so the URL isn't a channel's.
            raise RuntimeError(f"no repodata at {self._url}")
        return None

    async def _download(self, url: str, path: Path) -> bool:
        """Stream ``url`` to ``path``, unpacked. False when it doesn't exist."""
        unpack = zstandard.ZstdDecompressor().decompressobj() if url.endswith(".zst") else None
        async with get_upstream_client().stream("GET", url) as resp:
            if resp.status_code in (httpx.codes.FORBIDDEN, httpx.codes.NOT_FOUND):
                return False
            resp.raise_for_status()
            with path.open("wb") as f:
                async for chunk in resp.aiter_bytes(1024 * 1024):
                    f.write(unpack.decompress(chunk) if unpack else chunk)
        return True
