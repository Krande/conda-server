"""One build of a package published both as ``.conda`` and as ``.tar.bz2``.

The two files share name, version, build and subdir and differ in nothing
but their extension, so everything that tells files apart has to do it by
file name: storage, the index, the rows and the constraint on them.
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import zipfile
from types import SimpleNamespace

import pytest
import zstandard
from sqlalchemy import select

from conda_server.auth import hash_token
from conda_server.backfill import backfill_about_batch, count_pending
from conda_server.config import get_settings
from conda_server.db import get_sessionmaker
from conda_server.models import ApiKey, AuditLog, Channel, Package, PackageVersion, User
from conda_server.publish import run_reindex_by_name

from .test_channel_write_lock import (  # noqa: F401 - autouse fixture
    _fresh_process_locks,
    _seed,
)
from .test_package_about import FULL_ABOUT, _add
from .test_upstream import (  # noqa: F401 - fixture
    _await_import_jobs,
    stub_upstream,
)

CONDA = "pkg-a-1.0-h0.conda"
BZ2 = "pkg-a-1.0-h0.tar.bz2"
ORDERS = [(BZ2, CONDA), (CONDA, BZ2)]
TOKEN = "cs_two_formats_test_token"

pytestmark = pytest.mark.usefixtures("file_database")


def archive(
    filename: str,
    *,
    name: str = "pkg-a",
    version: str = "1.0",
    build: str = "h0",
    payload: bytes = b"payload",
) -> bytes:
    """A real package in the format ``filename`` asks for."""
    index = {
        "name": name,
        "version": version,
        "build": build,
        "build_number": 0,
        "subdir": "linux-64",
        "depends": [],
    }
    info = {
        "info/index.json": json.dumps(index).encode(),
        "info/about.json": json.dumps(FULL_ABOUT).encode(),
    }
    content = {"lib/file.bin": payload}
    if filename.endswith(".tar.bz2"):
        return _tar({**info, **content}, "w:bz2")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("metadata.json", json.dumps({"conda_pkg_format_version": 2}))
        for part, files in (("info", info), ("pkg", content)):
            member = f"{part}-{name}-{version}-{build}.tar.zst"
            zf.writestr(member, zstandard.compress(_tar(files, "w")))
    return buf.getvalue()


def _tar(files: dict[str, bytes], mode: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as tf:
        for path, data in files.items():
            _add(tf, path, data)
    return buf.getvalue()


@pytest.fixture(params=["local", "gcs"])
def backend(request, monkeypatch, local_storage, tmp_path):
    """The objects as a reindex sees them: rattler's indexer, or our own."""
    monkeypatch.setattr(get_settings().storage, "backend", request.param)
    monkeypatch.setattr(get_settings().storage, "url", str(tmp_path / "objects"))
    return local_storage


@pytest.fixture(params=["native", "prefix"])
def upload(request, app, client):
    """Upload one archive through either route; returns (status, error)."""

    async def _native(filename: str, blob: bytes):
        resp = await client.post(
            "/api/channels/ch/packages",
            files=[("files", (filename, blob, "application/octet-stream"))],
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        assert resp.status_code == 202, resp.text
        result = resp.json()["results"][0]
        return result["status"], result.get("error")

    async def _prefix(filename: str, blob: bytes):
        resp = await client.post(
            "/api/v1/upload/ch?force=true",
            files={"file": (filename, blob, "application/octet-stream")},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        if resp.status_code == 201:
            return "stored", None
        assert resp.status_code == 422, resp.text
        return "error", resp.json()["detail"]

    return _native if request.param == "native" else _prefix


async def _setup() -> dict[str, str]:
    """A channel ``ch`` and its admin; returns the admin's cookies."""
    cookie = await _seed("ch")
    async with get_sessionmaker()() as session:
        user = (await session.execute(select(User))).scalar_one()
        session.add(ApiKey(user_id=user.id, key_hash=hash_token(TOKEN)))
        await session.commit()
    return {"session": cookie}


async def _state(storage) -> SimpleNamespace:
    """The files in storage, in the index and in the database, with hashes."""
    stored = {}
    async for meta in storage.list("ch/"):
        subdir, _, filename = meta.key.removeprefix("ch/").partition("/")
        if filename.endswith((".conda", ".tar.bz2")):
            assert subdir == "linux-64"
            stored[filename] = hashlib.sha256(await storage.get(meta.key)).hexdigest()
    index = {}
    if await storage.head("ch/linux-64/repodata.json") is not None:
        data = json.loads(await storage.get("ch/linux-64/repodata.json"))
        for section, suffix in (("packages", ".tar.bz2"), ("packages.conda", ".conda")):
            for filename, record in data[section].items():
                assert filename.endswith(suffix)
                index[filename] = record["sha256"]
    async with get_sessionmaker()() as session:
        result = await session.execute(
            select(Package.name, PackageVersion.filename, PackageVersion.sha256).join(Package)
        )
        rows = sorted(tuple(row) for row in result)
        packages = sorted((await session.execute(select(Package.name))).scalars())
    return SimpleNamespace(stored=stored, index=index, rows=rows, packages=packages)


async def _assert_holds(storage, blobs: dict[str, bytes], name: str = "pkg-a") -> None:
    """Storage, index and rows all list exactly ``blobs``."""
    expected = {f: hashlib.sha256(blob).hexdigest() for f, blob in blobs.items()}
    state = await _state(storage)
    assert state.stored == expected
    assert state.index == expected
    assert state.rows == sorted((name, f, digest) for f, digest in expected.items())
    assert state.packages == ([name] if blobs else [])


async def _reindex(storage):
    return await run_reindex_by_name("ch", storage)


# --- publishing both ---------------------------------------------------


@pytest.mark.parametrize("order", ORDERS)
async def test_both_formats_of_a_build_can_be_uploaded(backend, upload, order):
    await _setup()
    blobs = {f: archive(f) for f in order}
    for filename, blob in blobs.items():
        assert await upload(filename, blob) == ("stored", None)
    await _assert_holds(backend, blobs)

    outcome = await _reindex(backend)
    assert (outcome.added, outcome.updated, outcome.removed, outcome.repaired) == (0, 0, 0, 0)
    await _assert_holds(backend, blobs)


@pytest.mark.parametrize("order", ORDERS)
async def test_both_formats_in_one_batch(backend, client, order):
    cookies = await _setup()
    blobs = {f: archive(f) for f in order}
    resp = await client.post(
        "/api/channels/ch/packages",
        files=[("files", (f, blob, "application/octet-stream")) for f, blob in blobs.items()],
        cookies=cookies,
    )
    assert resp.status_code == 202, resp.text
    assert [(r["status"], r["replaced"]) for r in resp.json()["results"]] == [("stored", False)] * 2
    await _assert_holds(backend, blobs)
    await _reindex(backend)
    await _assert_holds(backend, blobs)


@pytest.mark.parametrize("deleted", [CONDA, BZ2])
async def test_deleting_one_format_keeps_the_other(backend, upload, client, deleted):
    cookies = await _setup()
    blobs = {f: archive(f) for f in (CONDA, BZ2)}
    for filename, blob in blobs.items():
        await upload(filename, blob)

    # Its background reindex has run when the client returns.
    url = f"/api/channels/ch/packages/linux-64/{deleted}"
    assert (await client.delete(url, cookies=cookies)).status_code == 204
    del blobs[deleted]
    await _assert_holds(backend, blobs)
    (kept,) = blobs
    assert (await client.get(f"/ch/linux-64/{kept}", cookies=cookies)).content == blobs[kept]
    assert (await client.get(f"/ch/linux-64/{deleted}", cookies=cookies)).status_code == 404

    url = f"/api/channels/ch/packages/linux-64/{kept}"
    assert (await client.delete(url, cookies=cookies)).status_code == 204
    await _assert_holds(backend, {})


async def test_replacing_one_format_leaves_the_other(backend, upload):
    await _setup()
    blobs = {f: archive(f) for f in (CONDA, BZ2)}
    for filename, blob in blobs.items():
        await upload(filename, blob)
    blobs[BZ2] = archive(BZ2, payload=b"rebuilt" * 50)
    assert await upload(BZ2, blobs[BZ2]) == ("stored", None)
    await _assert_holds(backend, blobs)


@pytest.mark.parametrize("order", ORDERS)
async def test_a_reindex_adds_the_row_that_is_missing(backend, upload, client, order):
    """Both files stored and listed, and a row for the first one only."""
    cookies = await _setup()
    blobs = {f: archive(f) for f in order}
    for filename, blob in blobs.items():
        await upload(filename, blob)
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(PackageVersion).where(PackageVersion.filename == order[1])
        )
        await session.delete(rows.scalar_one())
        await session.commit()

    outcome = await _reindex(backend)
    assert (outcome.added, outcome.updated, outcome.removed) == (1, 0, 0)
    await _assert_holds(backend, blobs)
    url = f"/api/channels/ch/packages/linux-64/{order[1]}"
    assert (await client.delete(url, cookies=cookies)).status_code == 204


@pytest.mark.parametrize("order", ORDERS)
async def test_the_second_format_can_be_imported(
    backend,
    client,
    stub_upstream,  # noqa: F811
    order,
):
    cookies = await _setup()
    blobs = {f: archive(f) for f in order}
    for filename, blob in blobs.items():
        stub_upstream.objects[f"/linux-64/{filename}"] = blob

    async def _import(*filenames: str) -> dict:
        resp = await client.post(
            "/api/channels/ch/import",
            json={
                "upstream_url": "https://up.example",
                "packages": [{"subdir": "linux-64", "filename": f} for f in filenames],
            },
            cookies=cookies,
        )
        assert resp.status_code == 202, resp.text
        await _await_import_jobs()
        job = await client.get(resp.json()["status_url"], cookies=cookies)
        return job.json()

    job = await _import(order[0])
    assert (job["status"], job["completed_count"]) == ("completed", 1)
    # The first one is there already, the second is not.
    job = await _import(*order)
    assert (job["status"], job["completed_count"], job["failed_count"]) == ("completed", 1, 1)
    errors = {r["filename"]: r.get("error") for r in job["results"]}
    assert errors == {order[0]: "already present in this channel", order[1]: None}
    await _assert_holds(backend, blobs)


# --- reading them ------------------------------------------------------


@pytest.mark.parametrize("order", ORDERS)
async def test_listings_with_two_files_for_a_build(backend, upload, client, order):
    cookies = await _setup()
    for filename in order:
        await upload(filename, archive(filename))
    old = "pkg-a-0.9-h0.tar.bz2"
    await upload(old, archive(old, version="0.9"))

    page = (await client.get("/api/channels/ch/packages/pkg-a", cookies=cookies)).json()
    # The same order whichever was uploaded first.
    assert [(v["filename"], v["version_order"]) for v in page["versions"]] == [
        (CONDA, 0),
        (BZ2, 0),
        (old, 1),
    ]
    assert page["doc_url"] == FULL_ABOUT["doc_url"]
    assert (await client.get("/api/channels/ch/packages", cookies=cookies)).json() == [page]

    recent = (await client.get("/api/search/recent", cookies=cookies)).json()
    assert [(r["name"], r["version"]) for r in recent] == [("pkg-a", "1.0")]
    found = (await client.get("/api/search?q=pkg-a", cookies=cookies)).json()
    assert [p["name"] for p in found["packages"]] == ["pkg-a"]
    stats = (await client.get("/api/about", cookies=cookies)).json()["stats"]
    assert (stats["packages"], stats["package_versions"]) == (1, 3)


async def test_the_metadata_backfill_reads_both_files(backend, upload):
    await _setup()
    for filename in (CONDA, BZ2):
        await upload(filename, archive(filename))
    async with get_sessionmaker()() as session:
        rows = list((await session.execute(select(PackageVersion))).scalars())
        for row in rows:
            row.doc_url = row.about_fetched_at = None
        await session.commit()
        channel = (await session.execute(select(Channel))).scalar_one()
        assert await count_pending(session, channel) == 2
        stats = await backfill_about_batch(session, backend, channel, limit=10)
        assert (stats.inspected, stats.with_metadata, stats.failed) == (2, 2, 0)
        assert [row.doc_url for row in rows] == [FULL_ABOUT["doc_url"]] * 2


# --- file names --------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "error"),
    [
        ("pkg-b-1.0-h0", "archive name='pkg-a' disagrees with filename 'pkg-b'"),
        ("pkg-a-1.0.0-h0", "archive version='1.0' disagrees with filename '1.0.0'"),
        ("pkg-a-1.0-h1", "archive build='h0' disagrees with filename 'h1'"),
        ("pkg-a-1.0-H0", "archive build='h0' disagrees with filename 'H0'"),
        ("pkg-a-1.0-h0 (1)", "archive build='h0' disagrees with filename 'h0 (1)'"),
        ("pkg-a-1.0-h0.tar.bz2", "archive build='h0' disagrees with filename 'h0.tar.bz2'"),
        ("pkg-a-1.0-h0.conda", "archive build='h0' disagrees with filename 'h0.conda'"),
    ],
)
async def test_an_archive_under_another_name_is_refused(local_storage, upload, filename, error):
    await _setup()
    for suffix in (".conda", ".tar.bz2"):
        assert await upload(filename + suffix, archive(suffix)) == ("error", error)
    assert [meta.key async for meta in local_storage.list("ch/")] == []
    await _assert_holds(local_storage, {})


async def test_a_refused_archive_does_not_stop_its_batch(local_storage, client):
    cookies = await _setup()
    blobs = {f: archive(f) for f in (CONDA, BZ2)}
    files = [("pkg-b-1.0-h0.conda", blobs[CONDA]), *blobs.items()]
    resp = await client.post(
        "/api/channels/ch/packages",
        files=[("files", (f, blob, "application/octet-stream")) for f, blob in files],
        cookies=cookies,
    )
    assert [r["status"] for r in resp.json()["results"]] == ["error", "stored", "stored"]
    await _assert_holds(local_storage, blobs)


@pytest.mark.parametrize(
    ("name", "version", "build"),
    [
        ("pkg-a-b", "1.0", "h0"),
        ("Pkg_A.b", "1.0", "h0"),
        ("_pkg-a", "1.0", "py312H0_1"),
        ("pkg-a", "01.02", "0"),
        ("pkg-a", "2024.01.05", "0"),
        ("pkg-a", "1.0RC1", "0"),
        ("pkg-a", "1!2.0+local.1", "0"),
        ("pkg-a", "1.0_1", "0"),
        # Not what the tools write, but the name matches all the same.
        ("pkg-a", "1.0", "h0-1"),
        ("pkg-a", "1.0", "h0.tar.bz2"),
        ("pkg-a", "1.0", "h0.conda"),
    ],
)
async def test_an_unusual_name_that_matches_is_accepted(
    local_storage, upload, name, version, build
):
    await _setup()
    blobs = {}
    for suffix in (".conda", ".tar.bz2"):
        filename = f"{name}-{version}-{build}{suffix}"
        blobs[filename] = archive(filename, name=name, version=version, build=build)
        assert await upload(filename, blobs[filename]) == ("stored", None)
    await _assert_holds(local_storage, blobs, name=name)


async def test_a_version_with_a_dash_is_refused(local_storage, upload):
    """py-rattler doesn't read such an archive, so its name is never compared."""
    await _setup()
    for suffix in (".conda", ".tar.bz2"):
        filename = f"pkg-a-1.0-1-0{suffix}"
        status, error = await upload(filename, archive(filename, version="1.0-1", build="0"))
        assert status == "error"
        assert "cannot parse archive" in error
    await _assert_holds(local_storage, {})


async def test_the_case_of_a_package_name_may_differ(local_storage, upload):
    await _setup()
    blob = archive(CONDA, name="Pkg-A")
    assert await upload(CONDA, blob) == ("stored", None)
    await _assert_holds(local_storage, {CONDA: blob}, name="Pkg-A")


# --- rows of a file under the wrong package ----------------------------


async def _misfile(filename: str, *, keep: bool) -> None:
    """Give ``filename`` a row under a package it does not belong to.

    Left by servers that did not compare an archive with its file name:
    an archive of ``pkg-b`` stored as ``filename``, then replaced by the
    right one, whose row was looked for under ``pkg-a`` only.
    """
    async with get_sessionmaker()() as session:
        channel = (await session.execute(select(Channel))).scalar_one()
        wrong = Package(channel_id=channel.id, name="pkg-b")
        session.add(wrong)
        await session.flush()
        row = (await session.execute(select(PackageVersion))).scalar_one()
        if keep:
            session.add(
                PackageVersion(
                    package_id=wrong.id,
                    version="2.0",
                    build="h0",
                    subdir="linux-64",
                    filename=filename,
                )
            )
        else:
            row.package_id = wrong.id
            await session.flush()
            await session.delete(await session.get(Package, wrong.id - 1))
        await session.commit()


@pytest.mark.parametrize("repair", ["reindex", "upload"])
@pytest.mark.parametrize("keep", [True, False])
async def test_a_file_ends_up_with_one_row_under_its_own_package(
    backend, upload, client, keep, repair
):
    cookies = await _setup()
    blob = archive(CONDA)
    await upload(CONDA, blob)
    await _misfile(CONDA, keep=keep)

    if repair == "reindex":
        await _reindex(backend)
    else:
        assert await upload(CONDA, blob) == ("stored", None)
    await _assert_holds(backend, {CONDA: blob})
    assert (await client.get(f"/ch/linux-64/{CONDA}", cookies=cookies)).content == blob


@pytest.mark.parametrize("wrong_higher", [True, False])
async def test_reindex_reads_archive_when_file_has_two_rows(backend, client, wrong_higher):
    """Neither id order lets a stale duplicate row with the same size win."""
    cookies = await _setup()
    blob = archive(CONDA)
    resp = await client.post(
        "/api/channels/ch/packages",
        files=[("files", (CONDA, blob, "application/octet-stream"))],
        cookies=cookies,
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["results"][0]["status"] == "stored"

    wrong_sha = "0" * 64
    wrong_info = {
        "name": "pkg-b",
        "version": "2.0",
        "build": "h0",
        "build_number": 0,
        "subdir": "linux-64",
        "size": len(blob),
        "sha256": wrong_sha,
        "depends": [],
        "constrains": [],
    }
    async with get_sessionmaker()() as session:
        channel = (await session.execute(select(Channel))).scalar_one()
        wrong_pkg = Package(channel_id=channel.id, name="pkg-b")
        session.add(wrong_pkg)
        await session.flush()
        right_row = (await session.execute(select(PackageVersion))).scalar_one()
        if wrong_higher:
            wrong_row = PackageVersion(
                package_id=wrong_pkg.id,
                version="2.0",
                build="h0",
                subdir="linux-64",
                filename=CONDA,
                size=len(blob),
                sha256=wrong_sha,
                info=wrong_info,
            )
            session.add(wrong_row)
            await session.flush()
            assert wrong_row.id > right_row.id
        else:
            right_copy = PackageVersion(
                package_id=right_row.package_id,
                version=right_row.version,
                build=right_row.build,
                build_number=right_row.build_number,
                subdir=right_row.subdir,
                filename=right_row.filename,
                size=right_row.size,
                sha256=right_row.sha256,
                md5=right_row.md5,
                depends=list(right_row.depends or []),
                constrains=list(right_row.constrains or []),
                info=dict(right_row.info or {}),
            )
            right_row.package_id = wrong_pkg.id
            right_row.version = "2.0"
            right_row.build = "h0"
            right_row.size = len(blob)
            right_row.sha256 = wrong_sha
            right_row.info = wrong_info
            await session.flush()
            session.add(right_copy)
            await session.flush()
            assert right_row.id < right_copy.id
        await session.commit()

    await _reindex(backend)
    await _assert_holds(backend, {CONDA: blob})


async def test_file_under_two_packages_can_be_downloaded_and_deleted_before_reindex(
    backend, upload, client
):
    cookies = await _setup()
    blob = archive(CONDA)
    assert await upload(CONDA, blob) == ("stored", None)
    await _misfile(CONDA, keep=True)

    head = await client.head(f"/ch/linux-64/{CONDA}", cookies=cookies)
    assert head.status_code == 200
    resp = await client.get(f"/ch/linux-64/{CONDA}", cookies=cookies)
    assert resp.status_code == 200
    assert resp.content == blob

    deleted = await client.delete(f"/api/channels/ch/packages/linux-64/{CONDA}", cookies=cookies)
    assert deleted.status_code == 204
    await _assert_holds(backend, {})
    async with get_sessionmaker()() as session:
        audits = list(
            (
                await session.execute(select(AuditLog).where(AuditLog.action == "package.delete"))
            ).scalars()
        )
        assert len(audits) == 1
        assert audits[0].target == CONDA


async def test_import_of_build_with_dash_uses_archive_package_name(
    backend,
    client,
    stub_upstream,  # noqa: F811
):
    cookies = await _setup()
    blobs = {
        f"pkg-a-1.0-h0-1{suffix}": archive(f"pkg-a-1.0-h0-1{suffix}", build="h0-1")
        for suffix in (".conda", ".tar.bz2")
    }
    for filename, blob in blobs.items():
        stub_upstream.objects[f"/linux-64/{filename}"] = blob

    resp = await client.post(
        "/api/channels/ch/import",
        json={
            "upstream_url": "https://up.example",
            "packages": [{"subdir": "linux-64", "filename": f} for f in blobs],
        },
        cookies=cookies,
    )
    assert resp.status_code == 202, resp.text
    await _await_import_jobs()
    job = (await client.get(resp.json()["status_url"], cookies=cookies)).json()
    assert (job["status"], job["completed_count"], job["failed_count"]) == ("completed", 2, 0)
    assert {(r["filename"], r["name"], r["version"], r["build"]) for r in job["results"]} == {
        (filename, "pkg-a", "1.0", "h0-1") for filename in blobs
    }
    await _assert_holds(backend, blobs, name="pkg-a")
