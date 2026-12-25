"""A mirror channel's retention: what it deletes, and above all what it doesn't."""

from __future__ import annotations

import os
import time

import pytest
import pytest_asyncio

from conda_server import mirror_retention
from conda_server import storage as storage_module
from conda_server.db import get_sessionmaker
from conda_server.models import Channel, User
from conda_server.storage import LocalStore, ObstoreStorage
from tests.conftest import make_session_cookie

DAY = 86400
SHARD = f"{'a' * 64}.msgpack.zst"
FETCHED = [
    "linux-64/pkg-1.0-h0_0.conda",
    "noarch/pkg-1.0-py_0.tar.bz2",
    f"linux-64/{SHARD}",
    f"noarch/shards/{SHARD}",
]
OTHERS = [
    "linux-64/repodata_shards.msgpack.zst",
    "noarch/repodata.json.zst",
    "notes/pkg-1.0-h0_0.conda",
    "linux-64/deeper/pkg-1.0-h0_0.conda",
    "pkg-1.0-h0_0.conda",
]


@pytest.fixture
def storage(app, tmp_path):
    storage_module.set_storage(ObstoreStorage(LocalStore(str(tmp_path)), supports_signing=False))
    yield storage_module.get_storage()
    storage_module.reset_storage()


@pytest_asyncio.fixture
async def admin(client):
    async with get_sessionmaker()() as session:
        session.add(User(subject="a", email="a@example.com", username="a", role="admin"))
        await session.commit()
    client.cookies.set("session", make_session_cookie("a"))
    return client


async def _channel(name: str, *, days: int | None, prefix: str | None = None, mirror=True) -> None:
    async with get_sessionmaker()() as session:
        session.add(
            Channel(
                name=name,
                storage_prefix=prefix or name,
                mirror_url="https://upstream.example" if mirror else None,
                mirror_retention_days=days,
            )
        )
        await session.commit()


def _write(root, key: str, *, age_days: float) -> None:
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"BYTES")
    then = time.time() - age_days * DAY
    os.utime(path, (then, then))


def _kept(root) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


@pytest.mark.asyncio
async def test_only_old_files_that_can_be_fetched_again_go(storage, tmp_path):
    await _channel("cf", days=90)
    for name in FETCHED + OTHERS:
        _write(tmp_path, f"cf/{name}", age_days=91)
    _write(tmp_path, "cf/linux-64/new-1.0-h0_0.conda", age_days=89)

    assert await mirror_retention.prune_mirrors() == len(FETCHED)
    assert _kept(tmp_path) == {f"cf/{n}" for n in OTHERS} | {"cf/linux-64/new-1.0-h0_0.conda"}


@pytest.mark.asyncio
async def test_other_channels_keep_everything(storage, tmp_path):
    await _channel("forever", days=None)
    await _channel("uploads", days=90, mirror=False)
    for name in ("forever", "uploads"):
        _write(tmp_path, f"{name}/linux-64/pkg-1.0-h0_0.conda", age_days=4000)
    before = _kept(tmp_path)

    assert await mirror_retention.prune_mirrors() == 0
    assert _kept(tmp_path) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["shared", "shared/linux-64", "shared/sub"])
async def test_a_prefix_that_another_channel_shares_is_left_alone(storage, tmp_path, other):
    await _channel("cf", days=1, prefix="shared")
    await _channel("uploads", days=None, prefix=other, mirror=False)
    _write(tmp_path, "shared/linux-64/pkg-1.0-h0_0.conda", age_days=30)

    assert await mirror_retention.prune_mirrors() == 0
    assert _kept(tmp_path) == {"shared/linux-64/pkg-1.0-h0_0.conda"}


@pytest.mark.asyncio
async def test_a_file_fetched_again_since_the_listing_stays(storage, tmp_path, monkeypatch):
    await _channel("cf", days=90)
    key = "cf/linux-64/pkg-1.0-h0_0.conda"
    _write(tmp_path, key, age_days=91)
    head = storage.head

    async def fetched_again(k):
        _write(tmp_path, k, age_days=0)
        return await head(k)

    monkeypatch.setattr(storage, "head", fetched_again)
    assert await mirror_retention.prune_mirrors() == 0
    assert _kept(tmp_path) == {key}


@pytest.mark.asyncio
async def test_a_file_that_cant_be_deleted_doesnt_keep_the_others(storage, tmp_path, monkeypatch):
    await _channel("cf", days=90)
    for name in ("a", "b"):
        _write(tmp_path, f"cf/linux-64/{name}-1.0-h0_0.conda", age_days=91)
    delete = storage.delete

    async def flaky(key):
        if "/a-" in key:
            raise RuntimeError("503")
        await delete(key)

    monkeypatch.setattr(storage, "delete", flaky)
    assert await mirror_retention.prune_mirrors() == 1
    assert _kept(tmp_path) == {"cf/linux-64/a-1.0-h0_0.conda"}


@pytest.mark.asyncio
async def test_the_retention_is_set_changed_and_cleared(admin, storage):
    body = {"name": "cf", "mirror_url": "https://upstream.example"}
    created = await admin.post("/api/channels", json=body)
    assert created.status_code == 201
    assert created.json()["mirror_retention_days"] is None

    for days in (90, None):
        resp = await admin.patch("/api/channels/cf", json={"mirror_retention_days": days})
        assert resp.status_code == 200, resp.text
        assert resp.json()["my_role"] == "admin"
        got = await admin.get("/api/channels/cf")
        assert got.json()["mirror_retention_days"] == days

    for bad in ({"mirror_retention_days": 0}, {"mirror_retention_days": 3651}, {}, {"name": "x"}):
        assert (await admin.patch("/api/channels/cf", json=bad)).status_code == 422, bad


@pytest.mark.asyncio
async def test_only_owners_of_a_mirror_can_set_it(admin, client, storage):
    await _channel("cf", days=None)
    await _channel("uploads", days=None, mirror=False)
    body = {"mirror_retention_days": 90}
    assert (await admin.patch("/api/channels/uploads", json=body)).status_code == 400
    async with get_sessionmaker()() as session:
        session.add(User(subject="u", email="u@example.com", username="u", role="user"))
        await session.commit()
    client.cookies.set("session", make_session_cookie("u"))
    assert (await client.patch("/api/channels/cf", json=body)).status_code == 403
    client.cookies.clear()
    assert (await client.patch("/api/channels/cf", json=body)).status_code == 401
