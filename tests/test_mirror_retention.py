"""A mirror channel's retention: what it deletes, and above all what it doesn't."""

from __future__ import annotations

import asyncio
import os
import time
import traceback
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import pytest_asyncio
from sqlalchemy import delete, update

from conda_server import cleanup, mirror_retention
from conda_server import storage as storage_module
from conda_server.config import get_settings
from conda_server.db import get_engine, get_sessionmaker
from conda_server.models import Channel, User
from conda_server.storage import LocalStore, ObstoreStorage
from tests.conftest import make_session_cookie

from .test_commit_under_lock import separate_connections  # noqa: F401 - used by name
from .test_migrations import database  # noqa: F401 - used by separate_connections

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

    assert await mirror_retention.prune_mirrors() == (len(FETCHED), False)
    assert _kept(tmp_path) == {f"cf/{n}" for n in OTHERS} | {"cf/linux-64/new-1.0-h0_0.conda"}


@pytest.mark.asyncio
async def test_other_channels_keep_everything(storage, tmp_path):
    await _channel("forever", days=None)
    await _channel("uploads", days=90, mirror=False)
    for name in ("forever", "uploads"):
        _write(tmp_path, f"{name}/linux-64/pkg-1.0-h0_0.conda", age_days=4000)
    before = _kept(tmp_path)

    assert await mirror_retention.prune_mirrors() == (0, False)
    assert _kept(tmp_path) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["shared", "shared/linux-64", "shared/sub"])
async def test_a_prefix_that_another_channel_shares_is_left_alone(storage, tmp_path, other):
    await _channel("cf", days=1, prefix="shared")
    await _channel("uploads", days=None, prefix=other, mirror=False)
    _write(tmp_path, "shared/linux-64/pkg-1.0-h0_0.conda", age_days=30)

    assert await mirror_retention.prune_mirrors() == (0, False)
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
    assert await mirror_retention.prune_mirrors() == (0, False)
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
    assert await mirror_retention.prune_mirrors() == (1, True)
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


# What changes while a sweep runs. In a database with a connection for each
# session, SQLite and Postgres, as the sweep must see what others commit.


@pytest.fixture
def during(storage, monkeypatch):
    """Lists in the order of the keys, and runs ``during.change`` after the first delete."""
    hook = SimpleNamespace(change=None, listed=[])
    real_list, real_delete = storage.list, storage.delete

    async def in_order(prefix=""):
        hook.listed.append(prefix)
        for meta in sorted([m async for m in real_list(prefix)], key=lambda m: m.key):
            yield meta

    async def delete_then_change(key):
        await real_delete(key)
        change, hook.change = hook.change, None
        if change is not None:
            await change(key)

    monkeypatch.setattr(storage, "list", in_order)
    monkeypatch.setattr(storage, "delete", delete_then_change)
    return hook


@pytest.fixture
def reported(monkeypatch):
    found: list[BaseException] = []
    monkeypatch.setattr(mirror_retention, "report_exception", lambda exc, **_: found.append(exc))
    return found


def _old(root, channel: str, **ages: float) -> None:
    for name, age in ages.items():
        _write(root, f"{channel}/linux-64/{name}-1.0-h0_0.conda", age_days=age)


def _left(root, channel: str) -> str:
    """The names ``_old`` gave to the files that are still there."""
    return "".join(sorted(p.name[0] for p in (root / channel).rglob("*.conda")))


async def _set(name: str, **values) -> None:
    async with get_sessionmaker().begin() as session:
        await session.execute(update(Channel).where(Channel.name == name).values(**values))


@pytest.mark.asyncio
@pytest.mark.usefixtures("separate_connections")
@pytest.mark.parametrize(
    ("values", "left"),
    [
        pytest.param({"mirror_retention_days": None}, "bcde", id="switched off"),
        pytest.param({"mirror_retention_days": 92}, "bce", id="raised"),
        pytest.param({"mirror_retention_days": 30}, "e", id="lowered"),
        pytest.param({"mirror_url": None}, "bcde", id="no mirror any more"),
    ],
)
async def test_a_change_during_the_sweep_holds_at_once(during, reported, tmp_path, values, left):
    await _channel("cf", days=90)
    _old(tmp_path, "cf", a=91, b=50, c=91, d=93, e=20)

    async def change(_key):
        await _set("cf", **values)

    during.change = change
    _, failed = await mirror_retention.prune_mirrors()
    assert _left(tmp_path, "cf") == left
    assert not failed
    assert reported == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("separate_connections")
async def test_a_change_before_a_channels_turn_holds(during, tmp_path):
    """Whichever channel comes first switches the retention of the other off."""
    for name in ("one", "two"):
        await _channel(name, days=90)
        _old(tmp_path, name, a=91)

    async def change(key):
        await _set("two" if key.startswith("one/") else "one", mirror_retention_days=None)

    during.change = change
    assert await mirror_retention.prune_mirrors() == (1, False)
    assert len(during.listed) == 1


BORN = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.usefixtures("separate_connections")
@pytest.mark.parametrize(
    "new",
    [
        pytest.param(None, id="none"),
        pytest.param({"id": 8}, id="another id"),
        pytest.param({"name": "new"}, id="another name"),
        pytest.param({"storage_prefix": "new"}, id="another prefix"),
        pytest.param({"created_at": datetime(2026, 1, 2, tzinfo=UTC)}, id="created later"),
    ],
)
async def test_the_sweep_ends_with_its_channel(during, reported, tmp_path, new):
    """A new channel may have all but one value of the deleted one."""
    row = {
        "id": 7,
        "name": "cf",
        "storage_prefix": "cf",
        "mirror_url": "https://upstream.example",
        "mirror_retention_days": 90,
        "created_at": BORN,
    }
    async with get_sessionmaker().begin() as session:
        session.add(Channel(**row))
    _old(tmp_path, "cf", a=91, b=91, c=91)

    async def change(_key):
        async with get_sessionmaker().begin() as session:
            await session.execute(delete(Channel))
            if new is not None:
                session.add(Channel(**row | new))

    during.change = change
    assert await mirror_retention.prune_mirrors() == (1, False)
    assert _left(tmp_path, "cf") == "bc"
    assert reported == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("separate_connections")
async def test_two_sweeps_at_once_end_well(storage, reported, tmp_path):
    await _channel("cf", days=90)
    for i in range(30):
        _write(tmp_path, f"cf/linux-64/pkg-{i}-h0_0.conda", age_days=91)
    _old(tmp_path, "cf", n=89)

    sweeps = await asyncio.gather(*(mirror_retention.prune_mirrors() for _ in range(2)))
    assert [failed for _, failed in sweeps] == [False, False]
    assert _left(tmp_path, "cf") == "n"
    assert reported == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("separate_connections")
async def test_no_database_connection_is_kept_while_storage_is_asked(
    storage, tmp_path, monkeypatch
):
    await _channel("cf", days=90)
    _old(tmp_path, "cf", a=91)
    in_use = []
    real_list, head, real_delete = storage.list, storage.head, storage.delete

    def note():
        in_use.append(get_engine().pool.checkedout())

    async def noting_list(prefix=""):
        note()
        async for meta in real_list(prefix):
            yield meta

    async def noting_head(key):
        note()
        return await head(key)

    async def noting_delete(key):
        note()
        await real_delete(key)

    monkeypatch.setattr(storage, "list", noting_list)
    monkeypatch.setattr(storage, "head", noting_head)
    monkeypatch.setattr(storage, "delete", noting_delete)
    assert await mirror_retention.prune_mirrors() == (1, False)
    assert in_use == [0, 0, 0]


# Failures


def _refuse(monkeypatch, storage, operation: str, refused: str) -> None:
    """``operation`` fails for the files of channel ``cf`` with a name in ``refused``."""
    real = getattr(storage, operation)

    async def refuse(key):
        if key.startswith("cf/") and key.split("/")[-1][0] in refused:
            url = f"https://storage.example/bucket/{quote(key, safe='/')}"
            raise PermissionError(f"no right to change {key}: {url} answered 403 Forbidden")
        return await real(key)

    monkeypatch.setattr(storage, operation, refuse)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["head", "delete"])
@pytest.mark.parametrize("refused", ["b", "abc"])
async def test_files_that_cant_be_deleted_are_reported_once_per_channel(
    storage, reported, tmp_path, monkeypatch, operation, refused
):
    await _channel("cf", days=90)
    await _channel("other", days=90)
    for channel in ("cf", "other"):
        for name in "abc":
            # Characters that a URL has in another form.
            _write(tmp_path, f"{channel}/linux-64/{name}-1!2+x-h0_0.conda", age_days=91)
    _refuse(monkeypatch, storage, operation, refused)

    assert await mirror_retention.prune_mirrors() == (6 - len(refused), True)
    assert _left(tmp_path, "cf") == refused
    assert _left(tmp_path, "other") == ""

    (exc,) = reported
    assert str(exc) == f"old files not deleted: {len(refused)}, first error: PermissionError"
    text = "".join(traceback.format_exception(exc))
    assert "403 Forbidden" in text
    for part in ("cf/", "-1!2", "-1%21", "h0_0"):
        assert part not in text


@pytest.mark.asyncio
async def test_a_channel_that_cant_be_listed_counts_as_failed(
    storage, reported, tmp_path, monkeypatch
):
    await _channel("cf", days=90)
    await _channel("other", days=90)
    _old(tmp_path, "other", a=91)
    real_list = storage.list

    async def refuse(prefix=""):
        if prefix == "cf/":
            raise RuntimeError("503")
        async for meta in real_list(prefix):
            yield meta

    monkeypatch.setattr(storage, "list", refuse)
    assert await mirror_retention.prune_mirrors() == (1, True)
    assert [str(exc) for exc in reported] == ["503"]


@pytest.mark.asyncio
async def test_failures_of_a_deleted_channel_are_none(storage, reported, tmp_path, monkeypatch):
    await _channel("cf", days=90)
    _old(tmp_path, "cf", a=91, b=91)

    async def gone(_key):
        async with get_sessionmaker().begin() as session:
            await session.execute(delete(Channel))
        raise RuntimeError("503")

    monkeypatch.setattr(storage, "delete", gone)
    assert await mirror_retention.prune_mirrors() == (0, False)
    assert reported == []


# When the loop sweeps again

HOUR = 3600


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("interval", "outcomes", "starts"),
    [
        pytest.param(600, [False, False], [0, DAY], id="good"),
        pytest.param(600, [True, False, False], [0, HOUR, HOUR + DAY], id="failed"),
        pytest.param(
            600, [OSError("down"), True, False], [0, HOUR, 2 * HOUR], id="raised, then failed"
        ),
        pytest.param(HOUR, [True, False], [0, HOUR], id="rounds of an hour"),
        pytest.param(2 * HOUR, [True, False], [0, 2 * HOUR], id="longer rounds"),
    ],
)
async def test_a_failed_sweep_is_tried_again_after_an_hour(
    app, monkeypatch, interval, outcomes, starts
):
    clock = SimpleNamespace(now=0)
    started: list[int] = []
    remaining = list(outcomes)

    async def prune():
        started.append(clock.now)
        outcome = remaining.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return 0, outcome

    async def sleep(seconds):
        clock.now += seconds
        if not remaining or clock.now > 3 * DAY:
            raise asyncio.CancelledError

    async def nothing(**_):
        return 0

    monkeypatch.setattr(get_settings().cleanup, "interval_seconds", interval)
    monkeypatch.setattr(cleanup, "prune_mirrors", prune)
    monkeypatch.setattr(cleanup, "run_pending_wipes", nothing)
    monkeypatch.setattr(cleanup, "prune_import_jobs", nothing)
    monkeypatch.setattr(cleanup, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(
        cleanup, "asyncio", SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError)
    )
    with pytest.raises(asyncio.CancelledError):
        await cleanup.cleanup_loop()
    assert started == starts
