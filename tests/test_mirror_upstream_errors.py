"""A mirror channel says 404 only for what its upstream doesn't have, and 502 when it can't tell."""

from __future__ import annotations

import httpx
import pytest

from conda_server import mirror
from conda_server import storage as storage_module
from conda_server.db import get_sessionmaker
from conda_server.models import Channel
from conda_server.storage import LocalStore, ObstoreStorage

PACKAGE = "/cf/linux-64/pkg-1.0-h0_0.conda"
SHARD = f"/cf/linux-64/{'a' * 64}.msgpack.zst"
INDEX = "/cf/linux-64/repodata_shards.msgpack.zst"


@pytest.fixture
async def upstream(app, tmp_path):
    """The status the upstream answers with; 0 when it can't be reached."""
    answer = {"status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        if answer["status"] == 0:
            raise httpx.ConnectError("no route", request=request)
        return httpx.Response(answer["status"], content=b"BYTES")

    mirror.set_http_client(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    storage_module.set_storage(ObstoreStorage(LocalStore(str(tmp_path)), supports_signing=False))
    async with get_sessionmaker()() as session:
        session.add(
            Channel(
                name="cf",
                storage_prefix="cf",
                mirror_url="https://upstream.example",
                mirror_cache_seconds=0,
            )
        )
        await session.commit()
    yield answer
    mirror.set_http_client(None)
    storage_module.reset_storage()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [PACKAGE, SHARD, INDEX])
@pytest.mark.parametrize(
    ("status", "expected"), [(404, 404), (410, 404), (0, 502), (500, 502), (429, 502), (403, 502)]
)
async def test_only_a_missing_file_is_a_404(client, upstream, path, status, expected):
    upstream["status"] = status
    assert (await client.get(path)).status_code == expected
    # Nothing of the failure is kept.
    upstream["status"] = 200
    response = await client.get(path)
    assert response.status_code == 200
    assert response.content == b"BYTES"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [PACKAGE, SHARD])
@pytest.mark.parametrize(("status", "expected"), [(404, 404), (0, 502), (503, 502)])
async def test_a_probe_says_the_same(client, upstream, path, status, expected):
    upstream["status"] = status
    assert (await client.head(path)).status_code == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [0, 500])
async def test_an_index_that_is_kept_is_served_while_the_upstream_is_away(client, upstream, status):
    assert (await client.get(INDEX)).status_code == 200
    upstream["status"] = status
    assert (await client.get(INDEX)).content == b"BYTES"
