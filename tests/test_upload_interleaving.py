"""Overlapping writes to one filename leave a record that matches the bytes.

Each test forces one interleaving with events: a request is held at a
known point, the other operation runs to its end, and the first goes on.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import typer
from sqlalchemy import select

from conda_server import cli, import_job, publish
from conda_server.api import channels as channels_api
from conda_server.api import prefix_compat
from conda_server.auth import hash_token
from conda_server.config import get_settings
from conda_server.db import get_sessionmaker
from conda_server.metrics import REINDEX_RUNS, UPLOADS_TOTAL
from conda_server.models import ApiKey, AuditLog, ImportJob, PackageVersion, User
from conda_server.publish import channel_write_lock

from .test_channel_write_lock import (  # noqa: F401 - autouse fixture
    _fresh_process_locks,
    _listed,
    _row_filenames,
    _seed,
    _upload,
)
from .test_reindex_footprint import make_archive

FILENAME = "pkg-a-1.0.0-h0.conda"
KEY = f"ch/linux-64/{FILENAME}"
TOKEN = "cs_interleaving_test_token"

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("file_database")]


class _Gate:
    """Holds the first caller that reaches it until ``release`` is set."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def hold_first(self) -> None:
        if not self.reached.is_set():
            self.reached.set()
            await self.release.wait()


@pytest.fixture
def before_lock(monkeypatch):
    """A gate just before the first request for the channel write lock."""
    gate = _Gate()
    real = publish.channel_write_lock

    @contextlib.asynccontextmanager
    async def _gated(session, channel_id):
        await gate.hold_first()
        async with real(session, channel_id):
            yield

    for module in (publish, channels_api, prefix_compat):
        if hasattr(module, "channel_write_lock"):
            monkeypatch.setattr(module, "channel_write_lock", _gated)
    return gate


async def _prefix_upload(client, blob: bytes, *, force: bool = False):
    return await client.post(
        "/api/v1/upload/ch" + ("?force=true" if force else ""),
        files={"file": (FILENAME, blob, "application/octet-stream")},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )


async def _add_token() -> None:
    async with get_sessionmaker()() as session:
        user = (await session.execute(select(User))).scalars().first()
        session.add(ApiKey(user_id=user.id, key_hash=hash_token(TOKEN)))
        await session.commit()


async def _assert_describes(storage, blob: bytes) -> None:
    """Bytes, repodata record and row all belong to ``blob``."""
    digest = hashlib.sha256(blob).hexdigest()
    stored = hashlib.sha256(await storage.get(KEY)).hexdigest()
    index = json.loads(await storage.get("ch/linux-64/repodata.json"))
    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                select(PackageVersion.sha256).where(PackageVersion.filename == FILENAME)
            )
        ).scalars()
        rows = list(rows)
    record = index["packages.conda"][FILENAME]
    assert {
        "stored": stored,
        "record": record["sha256"],
        "size": record["size"],
        "rows": rows,
    } == {"stored": digest, "record": digest, "size": len(blob), "rows": [digest]}


async def test_two_uploads_publish_the_record_of_the_stored_bytes(
    app, client, local_storage, before_lock
):
    cookie = await _seed("ch")
    # Equal sizes: a routine reindex would not notice a mismatch.
    first, second = (make_archive("1.0.0", payload_size=256) for _ in range(2))

    held = asyncio.create_task(_upload(client, cookie, "ch", FILENAME, first))
    await before_lock.reached.wait()
    assert (await _upload(client, cookie, "ch", FILENAME, second)).status_code == 202
    before_lock.release.set()
    resp = await held

    await _assert_describes(local_storage, first)
    assert resp.json()["results"][0]["replaced"] is True


async def test_delete_during_a_reupload_leaves_no_record_without_an_object(
    app, client, local_storage, before_lock
):
    cookie = await _seed("ch")
    before_lock.reached.set()  # let the first publish through
    await _upload(client, cookie, "ch", FILENAME, make_archive("1.0.0", payload_size=256))
    before_lock.reached.clear()

    blob = make_archive("1.0.0", payload_size=300)
    held = asyncio.create_task(_upload(client, cookie, "ch", FILENAME, blob))
    await before_lock.reached.wait()
    resp = await client.delete(
        f"/api/channels/ch/packages/linux-64/{FILENAME}", cookies={"session": cookie}
    )
    assert resp.status_code == 204, resp.text
    before_lock.release.set()
    assert (await held).json()["results"][0]["status"] == "stored"

    assert await _listed(local_storage, "ch") == {FILENAME}
    assert await local_storage.head(KEY) is not None, "listed, but no object is stored"
    await _assert_describes(local_storage, blob)


async def test_two_uploads_that_may_not_replace_store_only_one(
    app, client, local_storage, monkeypatch
):
    await _seed("ch")
    await _add_token()
    gate = _Gate()
    real_head = local_storage.head

    async def _head(key):
        meta = await real_head(key)
        await gate.hold_first()
        return meta

    monkeypatch.setattr(local_storage, "head", _head)
    first, second = (make_archive("1.0.0", payload_size=256) for _ in range(2))

    held = asyncio.create_task(_prefix_upload(client, first))
    await gate.reached.wait()
    winner = await _prefix_upload(client, second)
    gate.release.set()
    loser = await held

    assert (winner.status_code, loser.status_code) == (201, 409)
    await _assert_describes(local_storage, second)


def _files_under(storage_root: Path) -> list[str]:
    """Every file on disk, including staging files that listings hide."""
    return sorted(str(p.relative_to(storage_root)) for p in storage_root.rglob("*") if p.is_file())


async def test_channel_deleted_while_an_upload_waits(
    app, client, local_storage, before_lock, tmp_path
):
    cookie = await _seed("ch")
    held = asyncio.create_task(
        _upload(client, cookie, "ch", FILENAME, make_archive("1.0.0", payload_size=11 << 20))
    )
    await before_lock.reached.wait()
    # Answers once the objects are gone: the wipe is a background task,
    # which the test transport runs before returning.
    resp = await client.delete("/api/channels/ch", cookies={"session": cookie})
    assert resp.status_code == 204, resp.text
    before_lock.release.set()
    assert (await held).status_code == 404

    assert _files_under(tmp_path / "objects") == []
    assert await _row_filenames() == set()


async def test_deleting_a_channel_waits_for_an_upload_being_published(
    app, client, local_storage, monkeypatch, tmp_path
):
    cookie = await _seed("ch")
    gate = _Gate()
    real = channels_api.record_uploads

    async def _record(*args):
        await gate.hold_first()
        await real(*args)

    monkeypatch.setattr(channels_api, "record_uploads", _record)
    upload = asyncio.create_task(
        _upload(client, cookie, "ch", FILENAME, make_archive("1.0.0", payload_size=256))
    )
    await gate.reached.wait()
    delete = asyncio.create_task(client.delete("/api/channels/ch", cookies={"session": cookie}))
    # Without the lock the delete finishes here and its wipe with it.
    done, _ = await asyncio.wait({delete}, timeout=0.3)
    assert not done
    gate.release.set()

    assert (await upload).status_code == 202
    assert (await delete).status_code == 204
    assert _files_under(tmp_path / "objects") == []
    assert await _row_filenames() == set()


@pytest.mark.parametrize("backend", ["local", "gcs"])
async def test_reindex_before_publishing_does_not_see_the_archive(
    app, client, local_storage, before_lock, monkeypatch, tmp_path, backend
):
    # "gcs" selects the index built from listings through our storage API.
    monkeypatch.setattr(get_settings().storage, "backend", backend)
    monkeypatch.setattr(get_settings().storage, "url", str(tmp_path / "objects"))
    cookie = await _seed("ch")
    before_lock.reached.set()
    other = "pkg-a-0.9.0-h0.conda"
    await _upload(client, cookie, "ch", other, make_archive("0.9.0", payload_size=256))
    before_lock.reached.clear()

    blob = make_archive("1.0.0", payload_size=11 << 20)
    held = asyncio.create_task(_upload(client, cookie, "ch", FILENAME, blob))
    await before_lock.reached.wait()
    staging = [f for f in _files_under(tmp_path / "objects") if FILENAME in f]
    assert staging == [f"{KEY}#1"], "the parts are written, the object is not there"
    await channels_api._reindex_background("ch")
    assert await _listed(local_storage, "ch") == {other}
    assert await _row_filenames() == {other}
    before_lock.release.set()

    assert (await held).json()["results"][0]["status"] == "stored"
    assert await _listed(local_storage, "ch") == {other, FILENAME}
    await _assert_describes(local_storage, blob)


@pytest.mark.parametrize("held_by", ["client", "storage"])
async def test_a_slow_transfer_does_not_block_other_uploads(
    app, client, local_storage, monkeypatch, held_by
):
    cookie = await _seed("ch")
    gate = _Gate()
    slow_blob = make_archive("1.0.0", payload_size=256)

    if held_by == "client":
        request = client.build_request(
            "POST",
            "/api/channels/ch/packages",
            files=[("files", (FILENAME, slow_blob, "application/octet-stream"))],
        )
        body = request.read()

        async def _body():
            yield body[:300]
            await gate.hold_first()
            yield body[300:]

        slow_request = client.post(
            "/api/channels/ch/packages",
            content=_body(),
            headers={"Content-Type": request.headers["Content-Type"]},
            cookies={"session": cookie},
        )
    else:
        real = local_storage.stage_stream

        async def _stage(key, chunks, **kwargs):
            async def _slow():
                async for chunk in chunks:
                    if key == KEY:
                        await gate.hold_first()
                    yield chunk

            return await real(key, _slow(), **kwargs)

        monkeypatch.setattr(local_storage, "stage_stream", _stage)
        slow_request = _upload(client, cookie, "ch", FILENAME, slow_blob)

    slow = asyncio.create_task(slow_request)
    await gate.reached.wait()
    other = "pkg-a-1.0.1-h0.conda"
    resp = await asyncio.wait_for(
        _upload(client, cookie, "ch", other, make_archive("1.0.1", payload_size=256)), 10
    )
    assert resp.json()["results"][0]["status"] == "stored"
    assert await _listed(local_storage, "ch") == {other}
    gate.release.set()
    assert (await slow).status_code == 202
    assert await _listed(local_storage, "ch") == {other, FILENAME}


@pytest.mark.parametrize("payload_size", [256, 11 << 20])
async def test_cancelled_while_waiting_for_the_lock_leaves_nothing(
    app, client, local_storage, before_lock, monkeypatch, tmp_path, payload_size
):
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(spool))
    cookie = await _seed("ch")
    channel_id = 1
    async with (
        get_sessionmaker()() as session,
        channel_write_lock(session, channel_id),
    ):
        upload = asyncio.create_task(
            _upload(
                client, cookie, "ch", FILENAME, make_archive("1.0.0", payload_size=payload_size)
            )
        )
        before_lock.release.set()
        await before_lock.reached.wait()
        while not publish._process_lock(channel_id)._waiters:
            await asyncio.sleep(0)
        upload.cancel()
        with pytest.raises(asyncio.CancelledError):
            await upload

    assert _files_under(tmp_path / "objects") == []
    assert _files_under(spool) == []
    assert await _row_filenames() == set()


@pytest.fixture
def keep_objects(monkeypatch):
    """The state while a deleted channel's prefix is still being cleared."""

    async def _not_yet(wipe_id):
        return None

    monkeypatch.setattr(channels_api, "run_wipe", _not_yet)


@pytest.mark.usefixtures("keep_objects")
@pytest.mark.parametrize("caller", ["background", "import", "cli"])
async def test_reindex_of_a_channel_deleted_while_it_waited(
    app, client, local_storage, before_lock, monkeypatch, tmp_path, caller
):
    monkeypatch.setattr(get_settings().storage, "url", str(tmp_path / "objects"))
    cookie = await _seed("ch")
    await local_storage.put(KEY, make_archive("1.0.0", payload_size=256))
    reported = []
    log = MagicMock()
    for module in (channels_api, import_job):
        monkeypatch.setattr(module, "report_exception", lambda exc, **_: reported.append(exc))
        monkeypatch.setattr(module, "log", log)
    results = {
        r: REINDEX_RUNS.labels(channel="ch", result=r) for r in ("missing", "failure", "success")
    }
    before = {r: counter._value.get() for r, counter in results.items()}

    if caller == "background":
        run = channels_api._reindex_background("ch")
    elif caller == "import":
        async with get_sessionmaker()() as session:
            job = ImportJob(
                channel_id=1, upstream_url="https://example.com/c", status="pending", total_count=0
            )
            session.add(job)
            await session.commit()
        run = import_job._run_import_job(
            job_id=job.id,
            channel_id=1,
            channel_name="ch",
            user_email=None,
            upstream_url="https://example.com/c",
            items=[],
        )
    else:

        async def _keep_engine():
            return None

        monkeypatch.setattr(cli, "dispose_engine", _keep_engine)
        run = cli._reindex("ch")

    reindex = asyncio.create_task(run)
    await before_lock.reached.wait()
    resp = await client.delete("/api/channels/ch", cookies={"session": cookie})
    assert resp.status_code == 204, resp.text
    before_lock.release.set()
    if caller == "cli":
        with pytest.raises(typer.Exit) as exit_info:
            await reindex
        assert exit_info.value.exit_code == 1
    else:
        await reindex

    assert reported == []
    log.exception.assert_not_called()
    if caller == "import":
        assert [c.args[0] for c in log.info.call_args_list] == ["import.channel_deleted"]
    assert {r: counter._value.get() - before[r] for r, counter in results.items()} == {
        "missing": 1,
        "failure": 0,
        "success": 0,
    }
    assert _files_under(tmp_path / "objects") == [KEY]
    assert await _row_filenames() == set()


@pytest.mark.usefixtures("keep_objects")
async def test_deleting_a_package_of_a_channel_deleted_meanwhile(
    app, client, local_storage, before_lock
):
    cookie = await _seed("ch")
    before_lock.reached.set()
    await _upload(client, cookie, "ch", FILENAME, make_archive("1.0.0", payload_size=256))
    before_lock.reached.clear()

    held = asyncio.create_task(
        client.delete(f"/api/channels/ch/packages/linux-64/{FILENAME}", cookies={"session": cookie})
    )
    await before_lock.reached.wait()
    resp = await client.delete("/api/channels/ch", cookies={"session": cookie})
    assert resp.status_code == 204, resp.text
    before_lock.release.set()

    assert (await held).status_code == 404
    # Left to the wipe: an index written now could outlast it.
    assert await _listed(local_storage, "ch") == {FILENAME}


# --- batches ------------------------------------------------------------


async def _upload_batch(client, cookie: str, files: list[tuple[str, bytes]]):
    return await client.post(
        "/api/channels/ch/packages",
        files=[("files", (name, blob, "application/octet-stream")) for name, blob in files],
        cookies={"session": cookie},
    )


@pytest.fixture
def index_writes(monkeypatch):
    """Subdirs whose repodata was rewritten, in order."""
    writes: list[str] = []
    real = publish.write_repodata

    async def _write(storage, prefix, subdir, entries):
        writes.append(subdir)
        await real(storage, prefix, subdir, entries)

    monkeypatch.setattr(publish, "write_repodata", _write)
    return writes


async def test_the_same_file_twice_in_a_batch_keeps_the_last(
    app, client, local_storage, index_writes
):
    cookie = await _seed("ch")
    first, second = (make_archive("1.0.0", payload_size=size) for size in (256, 300))

    resp = await _upload_batch(client, cookie, [(FILENAME, first), (FILENAME, second)])

    results = resp.json()["results"]
    assert [(r["status"], r["size"], r["replaced"]) for r in results] == [
        ("stored", len(first), False),
        ("stored", len(second), True),
    ]
    await _assert_describes(local_storage, second)
    assert index_writes == ["linux-64"]
    async with get_sessionmaker()() as session:
        audited = (await session.execute(select(AuditLog.meta))).scalars().all()
    assert [meta["replaced"] for meta in audited] == [False, True]


async def test_one_failed_object_does_not_fail_the_batch(
    app, client, local_storage, monkeypatch, index_writes
):
    cookie = await _seed("ch")
    names = [f"pkg-a-1.0.{i}-h0.conda" for i in range(4)]
    real = local_storage.stage_stream

    async def _stage(key, chunks, **kwargs):
        staged = await real(key, chunks, **kwargs)
        if key.endswith(names[1]):

            async def _fail():
                await staged.abort()
                raise OSError("backend unavailable")

            staged.publish = _fail
        return staged

    monkeypatch.setattr(local_storage, "stage_stream", _stage)
    reported = []
    monkeypatch.setattr(
        channels_api, "report_exception", lambda exc, **kwargs: reported.append((str(exc), kwargs))
    )
    files = [(n, make_archive(f"1.0.{i}", payload_size=64)) for i, n in enumerate(names)]
    files[2] = (names[2], b"not an archive")
    counter = UPLOADS_TOTAL.labels(channel="ch", subdir="linux-64")
    before = counter._value.get()

    resp = await _upload_batch(client, cookie, files)

    assert resp.status_code == 202
    results = resp.json()["results"]
    assert [r["filename"] for r in results] == names
    assert [r["status"] for r in results] == ["stored", "error", "error", "stored"]
    assert results[1] == {
        "filename": names[1],
        "status": "error",
        "error": "backend unavailable",
    }
    assert reported == [("backend unavailable", {"kind": "upload", "where": "package upload"})]
    assert await _listed(local_storage, "ch") == {names[0], names[3]}
    assert await _row_filenames() == {names[0], names[3]}
    assert index_writes == ["linux-64"]
    assert counter._value.get() == before + 2


async def test_a_batch_is_published_in_groups_of_bounded_memory(
    app, client, local_storage, monkeypatch, index_writes
):
    cookie = await _seed("ch")
    files = [
        (f"pkg-a-1.0.{i}-h0.conda", make_archive(f"1.0.{i}", payload_size=2000)) for i in range(7)
    ]
    size = len(files[0][1])
    # Reached by the third archive, whose size varies by a few bytes.
    monkeypatch.setattr(channels_api, "MAX_STAGED_MEMORY", int(size * 2.5))
    unsettled: set[str] = set()
    most = 0
    real = local_storage.stage_stream

    async def _stage(key, chunks, **kwargs):
        nonlocal most
        staged = await real(key, chunks, **kwargs)
        unsettled.add(key)
        most = max(most, len(unsettled))
        publish_object = staged.publish

        async def _publish():
            await publish_object()
            unsettled.discard(key)

        staged.publish = _publish
        return staged

    monkeypatch.setattr(local_storage, "stage_stream", _stage)
    resp = await _upload_batch(client, cookie, files)

    assert [r["status"] for r in resp.json()["results"]] == ["stored"] * 7
    assert (most, unsettled) == (3, set())
    assert index_writes == ["linux-64"] * 3
    assert await _listed(local_storage, "ch") == {name for name, _ in files}
    assert await _row_filenames() == {name for name, _ in files}


async def test_large_archives_count_their_parts_in_flight(
    app, client, local_storage, monkeypatch, index_writes
):
    cookie = await _seed("ch")
    files = [
        (f"pkg-a-1.0.{i}-h0.conda", make_archive(f"1.0.{i}", payload_size=64)) for i in range(5)
    ]
    real = local_storage.stage_stream

    async def _stage(key, chunks, **kwargs):
        staged = await real(key, chunks, **kwargs)
        staged.size = 100 << 20
        return staged

    monkeypatch.setattr(local_storage, "stage_stream", _stage)
    resp = await _upload_batch(client, cookie, files)

    assert [r["status"] for r in resp.json()["results"]] == ["stored"] * 5
    # Up to 50 MiB each, so two reach the limit of 64 MiB.
    assert index_writes == ["linux-64"] * 3
    assert await _listed(local_storage, "ch") == {name for name, _ in files}


@pytest.mark.parametrize(
    ("size", "memory"),
    [(50_000, 50_000), (12 << 20, 12 << 20), (100 << 20, 50 << 20), (1 << 30, 50 << 20)],
)
async def test_memory_counted_for_a_staged_archive(size, memory):
    item = publish.StagedPackage(
        package=MagicMock(),
        key=KEY,
        staged=MagicMock(size=size),
        replace=True,
        name="pkg-a",
        version="1.0.0",
        build="h0",
    )
    assert item.memory == memory


async def test_a_failure_after_the_objects_appeared_is_repaired_by_a_reindex(
    app, client, local_storage, monkeypatch, tmp_path
):
    monkeypatch.setattr(get_settings().storage, "url", str(tmp_path / "objects"))
    cookie = await _seed("ch")
    await _upload(client, cookie, "ch", FILENAME, make_archive("1.0.0", payload_size=256))
    blob = make_archive("1.0.0", payload_size=400)
    new = "pkg-a-1.0.1-h0.conda"
    counter = UPLOADS_TOTAL.labels(channel="ch", subdir="linux-64")
    before = counter._value.get()

    async def _fail(*args):
        raise OSError("index not written")

    with monkeypatch.context() as patched:
        patched.setattr(publish, "write_repodata", _fail)
        with pytest.raises(OSError, match="index not written"):
            await _upload_batch(
                client, cookie, [(FILENAME, blob), (new, make_archive("1.0.1", payload_size=64))]
            )
    assert await _listed(local_storage, "ch") == {FILENAME}
    assert counter._value.get() == before

    await channels_api._reindex_background("ch")
    assert await _listed(local_storage, "ch") == {FILENAME, new}
    await _assert_describes(local_storage, blob)
