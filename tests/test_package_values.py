"""Package values that no row can hold are refused before anything is written.

The archive and the index are written before the rows. A value the database
refuses must therefore be found first, or the archive stays listed without a
row and every later reindex of the channel fails on it. Postgres enforces the
column limits and SQLite does not, so the app tests run on both: the caller
gets the same answer, and only Postgres shows what a missed value does.
"""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
import zipfile
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
import rattler
import zstandard
from rattler.exceptions import IoError
from sqlalchemy import select

from conda_server import upstream_client
from conda_server.api import channels as channels_api
from conda_server.auth import hash_token
from conda_server.backfill import backfill_about_batch
from conda_server.config import reset_settings
from conda_server.db import Base, configure_engine, dispose_engine, get_sessionmaker
from conda_server.models import ApiKey, Channel, Package, PackageVersion, User
from conda_server.package_about import parse_about_json
from conda_server.package_values import check_package_values
from conda_server.publish import run_reindex_by_name
from conda_server.storage import get_storage, reset_storage

from .test_migrations import database  # noqa: F401 - fixture

TOKEN = "cs_package_values_test_token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
GOOD = "good-1.0-0.conda"
BAD = "demo-1.0-0.conda"

LONG_VERSION = "1" + ".1" * 32  # 65 characters
LATE = 253402300800000  # ms: the first instant of the year 10000


def _archive(about: dict | None = None, **index) -> bytes:
    """A minimal ``.conda`` with ``index`` over the defaults in its index.json."""
    record = {"name": "demo", "version": "1.0", "build": "0", "build_number": 0}
    record |= {"subdir": "noarch", "depends": []} | index
    members = {"info/index.json": record}
    if about is not None:
        members["info/about.json"] = about
    info = io.BytesIO()
    with tarfile.open(fileobj=info, mode="w") as tar:
        for name, content in members.items():
            body = json.dumps(content).encode()
            entry = tarfile.TarInfo(name)
            entry.size = len(body)
            tar.addfile(entry, io.BytesIO(body))
    payload = io.BytesIO()
    tarfile.open(fileobj=payload, mode="w").close()
    out = io.BytesIO()
    compress = zstandard.ZstdCompressor().compress
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("metadata.json", '{"conda_pkg_format_version": 2}')
        archive.writestr("info-demo.tar.zst", compress(info.getvalue()))
        archive.writestr("pkg-demo.tar.zst", compress(payload.getvalue()))
    return out.getvalue()


# --- the checks, without a database -------------------------------------


def _check(filename: str = BAD, **values) -> None:
    defaults = {"version": "1.0", "build": "0", "build_number": 0, "timestamp": None}
    name = values.pop("name", "demo")
    check_package_values(name, SimpleNamespace(**(defaults | values)), filename)


@pytest.mark.parametrize(
    ("field", "fits", "too_long", "message"),
    [
        ("name", "a" * 255, "a" * 256, "package name is longer than 255 characters"),
        ("version", "1" * 64, "1" * 65, "version is longer than 64 characters"),
        ("build", "b" * 128, "b" * 129, "build is longer than 128 characters"),
        ("filename", "f" * 512, "f" * 513, "file name is longer than 512 characters"),
        ("build_number", 2**31 - 1, 2**31, "build number is not between 0 and 2147483647"),
        ("build_number", 0, -1, "build number is not between 0 and 2147483647"),
    ],
    ids=["name", "version", "build", "file-name", "build-number", "negative-build-number"],
)
def test_each_value_at_its_limit_and_one_over(field, fits, too_long, message):
    _check(**{field: fits})
    with pytest.raises(ValueError, match=message):
        _check(**{field: too_long})


@pytest.mark.parametrize("field", ["name", "version", "build", "filename"])
def test_a_nul_character_is_refused(field):
    with pytest.raises(ValueError, match="contains a NUL character"):
        _check(**{field: "a\x00b"})


def test_a_build_that_is_not_a_str_is_measured_by_its_text():
    class _Build:
        """Has a text form and, unlike a ``str``, no length."""

        def __init__(self, text: str) -> None:
            self._text = text

        def __str__(self) -> str:
            return self._text

    _check(build=_Build("b" * 128))
    with pytest.raises(ValueError, match="build is longer than 128 characters"):
        _check(build=_Build("b" * 129))
    with pytest.raises(ValueError, match="build contains a NUL character"):
        _check(build=_Build("a\x00b"))


def test_a_timestamp_no_datetime_can_hold_is_refused():
    def _index(timestamp: int):
        record = {"name": "demo", "version": "1.0", "build": "0", "build_number": 0}
        record |= {"subdir": "noarch", "depends": [], "timestamp": timestamp}
        return rattler.IndexJson.from_str(json.dumps(record))

    check_package_values("demo", _index(1700000000000), BAD)
    # Newer versions of py-rattler refuse it while parsing, in their own words.
    with pytest.raises((ValueError, IoError), match="timestamp"):
        check_package_values("demo", _index(LATE), BAD)


def test_about_values_are_cut_or_dropped():
    base = "https://example.org/"
    fits = base + "a" * (1024 - len(base))
    about = parse_about_json(
        json.dumps(
            {
                "home": fits,
                "doc_url": fits + "a",
                "dev_url": [fits + "a", base],
                "summary": "s\x00" * 3000,
                "description": "\x00",
            }
        ).encode()
    )
    assert about.home == fits
    assert about.doc_url is None
    assert about.dev_url == base
    assert about.summary is not None and len(about.summary) == 2048
    assert "\x00" not in about.summary
    assert about.description is None


# --- through the app ----------------------------------------------------


@pytest_asyncio.fixture
async def server(app, database, tmp_path, monkeypatch):  # noqa: F811
    """The app on a database of its own, with one channel ``ch`` and a token."""
    monkeypatch.setenv("CONDA_SERVER_STORAGE__URL", str(tmp_path / "objects"))
    reset_settings()
    reset_storage()
    await dispose_engine()
    engine = configure_engine(database)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with get_sessionmaker()() as session:
        user = User(subject="u", email="u@example.org", username="u", role="admin")
        session.add_all([user, Channel(name="ch", storage_prefix="ch")])
        await session.flush()
        session.add(ApiKey(user_id=user.id, key_hash=hash_token(TOKEN)))
        await session.commit()
    try:
        yield tmp_path / "objects"
    finally:
        await dispose_engine()
        reset_storage()


@pytest_asyncio.fixture
async def upstream():
    """An upstream channel that serves the archives put into this dict."""
    archives: dict[str, bytes] = {}

    def _respond(request: httpx.Request) -> httpx.Response:
        body = archives.get(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(404) if body is None else httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_respond)) as client:
        upstream_client.set_upstream_client(client)
        yield archives
        upstream_client.set_upstream_client(None)


async def _native(client, *files: tuple[str, bytes]) -> list[dict]:
    parts = [("files", file) for file in files]
    response = await client.post("/api/channels/ch/packages", files=parts, headers=HEADERS)
    assert response.status_code == 202, response.text
    return response.json()["results"]


async def _prefix(client, filename: str, body: bytes) -> httpx.Response:
    return await client.post(
        "/api/v1/upload/ch?force=true", files={"file": (filename, body)}, headers=HEADERS
    )


async def _import(client, *filenames: str) -> dict:
    response = await client.post(
        "/api/channels/ch/import",
        json={
            "upstream_url": "https://up.example",
            "packages": [{"subdir": "noarch", "filename": name} for name in filenames],
        },
        headers=HEADERS,
    )
    assert response.status_code == 202, response.text
    await asyncio.gather(*channels_api._RUNNING_IMPORTS)
    status = await client.get(response.json()["status_url"], headers=HEADERS)
    return status.json()


async def _state(root) -> tuple[dict[str, bytes], list[tuple], list[str]]:
    """Every object in storage, every version row and every package name."""
    objects = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    async with get_sessionmaker()() as session:
        versions = await session.execute(
            select(PackageVersion.id, PackageVersion.filename, PackageVersion.sha256)
        )
        names = await session.scalars(select(Package.name).order_by(Package.name))
        return objects, sorted(tuple(row) for row in versions), list(names)


async def _assert_reindexes(*filenames: str) -> None:
    """A reindex works, and index and rows both list exactly ``filenames``."""
    assert await run_reindex_by_name("ch", get_storage()) is not None
    index = json.loads(await get_storage().get("ch/noarch/repodata.json"))
    assert sorted(index["packages.conda"]) == sorted(filenames)
    async with get_sessionmaker()() as session:
        assert sorted(await session.scalars(select(PackageVersion.filename))) == sorted(filenames)


LONG_BUILD = "b" * 129
LONG_NAME = "n" * 256

#: File name, the values in the archive, what the refusal says, and whether
#: the file would replace a listed one. Name, version and build are the same in
#: the file name and the archive, so only values a file name doesn't carry can
#: arrive under the name of an archive that was accepted before.
#:
#: Name, version and build at their limits make a file name of 457 characters.
#: One over 512 therefore has a part that is too long, and that is named first.
#: A NUL can't be sent in a multipart file name. Both checks are tested above.
#:
#: Which check names a bad timestamp depends on the version of py-rattler: newer
#: ones refuse it while parsing the archive, so only the word is expected.
REFUSED = [
    pytest.param(
        f"demo-{LONG_VERSION}-0.conda",
        {"version": LONG_VERSION},
        "version is longer",
        False,
        id="version",
    ),
    pytest.param(
        f"demo-1.0-{LONG_BUILD}.conda", {"build": LONG_BUILD}, "build is longer", False, id="build"
    ),
    pytest.param(
        f"{LONG_NAME}-1.0-0.conda", {"name": LONG_NAME}, "package name is longer", False, id="name"
    ),
    pytest.param(
        f"demo-1.0-{'b' * 500}.conda",
        {"build": "b" * 500},
        "build is longer",
        False,
        id="file-name",
    ),
    pytest.param(BAD, {"build_number": 2**31}, "build number is not", False, id="build-number"),
    pytest.param(
        BAD, {"build_number": 2**31}, "build number is not", True, id="build-number-replacing"
    ),
    pytest.param(BAD, {"timestamp": LATE}, "timestamp", False, id="timestamp"),
    pytest.param(BAD, {"timestamp": LATE}, "timestamp", True, id="timestamp-replacing"),
]


@pytest.mark.parametrize(("filename", "values", "message", "replacing"), REFUSED)
async def test_native_upload_refuses_the_file_and_stores_the_others(
    server, client, filename, values, message, replacing
):
    listed = [GOOD]
    if replacing:
        assert (await _native(client, (filename, _archive())))[0]["status"] == "stored"
        listed.append(filename)
    before = await _state(server)

    [refused] = await _native(client, (filename, _archive(**values)))
    assert refused["status"] == "error"
    assert message in refused["error"]
    assert await _state(server) == before

    results = await _native(client, (filename, _archive(**values)), (GOOD, _archive(name="good")))
    assert [r["status"] for r in results] == ["error", "stored"]
    await _assert_reindexes(*listed)


@pytest.mark.parametrize(("filename", "values", "message", "replacing"), REFUSED)
async def test_prefix_upload_answers_422(server, client, filename, values, message, replacing):
    listed = [GOOD]
    if replacing:
        assert (await _prefix(client, filename, _archive())).status_code == 201
        listed.append(filename)
    before = await _state(server)

    refused = await _prefix(client, filename, _archive(**values))
    assert refused.status_code == 422, refused.text
    assert message in refused.json()["detail"]
    assert await _state(server) == before

    assert (await _prefix(client, GOOD, _archive(name="good"))).status_code == 201
    await _assert_reindexes(*listed)


@pytest.mark.parametrize(
    ("filename", "values", "message"),
    [
        (f"demo-{LONG_VERSION}-0.conda", {"version": LONG_VERSION}, "version is longer"),
        (f"demo-1.0-{'b' * 129}.conda", {"build": "b" * 129}, "build is longer"),
        (BAD, {"build_number": 2**31}, "build number is not"),
        (BAD, {"timestamp": LATE}, "timestamp"),
        # Longer than a local file name may be, so the store can't look it up.
        (f"{'n' * 256}-1.0-0.conda", {"name": "n" * 256}, ""),
    ],
    ids=["version", "build", "build-number", "timestamp", "name"],
)
async def test_import_fails_the_item_and_stores_the_others(
    server, client, upstream, filename, values, message
):
    upstream |= {filename: _archive(**values), GOOD: _archive(name="good")}

    job = await _import(client, filename, GOOD)

    assert (job["status"], job["completed_count"], job["failed_count"]) == ("completed", 1, 1)
    results = {r["filename"]: r for r in job["results"]}
    assert results[GOOD]["status"] == "stored"
    assert results[filename]["status"] == "error"
    assert message in results[filename]["error"]
    assert await get_storage().head(f"ch/noarch/{GOOD}") is not None
    assert not [name for name in (await _state(server))[0] if name.endswith(filename)]
    await _assert_reindexes(GOOD)


async def test_import_refuses_a_nul_in_a_file_name(server, client):
    response = await client.post(
        "/api/channels/ch/import",
        json={
            "upstream_url": "https://up.example",
            "packages": [{"subdir": "noarch", "filename": "a\x00b-1.0-0.conda"}],
        },
        headers=HEADERS,
    )
    assert response.status_code == 422


@pytest.mark.parametrize("route", ["native", "prefix", "import", "reindex"])
async def test_descriptive_values_never_fail_a_package(server, client, upstream, route):
    about = {
        "home": "https://example.org/" + "a" * 1024,
        "doc_url": "https://example.org/docs",
        "summary": "one\x00two",
        "description": "d\x00" * 9000,
    }
    body = _archive(about)
    if route == "native":
        assert (await _native(client, (BAD, body)))[0]["status"] == "stored"
    elif route == "prefix":
        assert (await _prefix(client, BAD, body)).status_code == 201
    elif route == "import":
        upstream[BAD] = body
        assert (await _import(client, BAD))["completed_count"] == 1
    else:
        await get_storage().put(f"ch/noarch/{BAD}", body)
    await _assert_reindexes(BAD)

    async with get_sessionmaker()() as session:
        channel = (await session.scalars(select(Channel))).one()
        stats = await backfill_about_batch(session, get_storage(), channel, limit=10, force=True)
        assert (stats.inspected, stats.failed) == (1, 0)
    async with get_sessionmaker()() as session:
        row = (await session.scalars(select(PackageVersion))).one()
        assert (row.home, row.doc_url) == (None, "https://example.org/docs")
        assert row.summary == "onetwo"
        assert row.description == "d" * 8191 + "…"
