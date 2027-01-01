"""The package summaries say what the full package list does, in far less.

They also run on Postgres when ``CONDA_SERVER_TEST_POSTGRES_URL`` holds the
address of a server: the databases differ in the order they return rows in.
"""

from __future__ import annotations

import asyncio
import os
import random
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select

from conda_server import mirror_listing, package_summary
from conda_server.auth import hash_token
from conda_server.db import get_engine, get_sessionmaker
from conda_server.models import ApiKey, Channel, ChannelMember, Package, PackageVersion, User
from conda_server.storage import ObjectMeta

from .conftest import make_session_cookie
from .test_commit_under_lock import separate_connections  # noqa: F401 - a fixture
from .test_migrations import database  # noqa: F401 - used by separate_connections

pytestmark = pytest.mark.asyncio

ODD_VERSIONS = [
    "not a version",
    "0.9.dev1",
    "1.0rc1",
    "1.0.dev3",
    "1.0+local.1",
    "1",
    "1.0",
    "1.0.0",
    "1.0.post1",
    "1.9",
    "1.10",
    "1!0.1",
]
SUBDIRS = ["noarch", "linux-64", "osx-arm64", "win-64"]

#: version, build number, subdir
File = tuple[str, int, str]

#: Per package its files in the order they are stored, and its summary.
CASES: dict[str, tuple[list[File], tuple[str | None, list[str]]]] = {
    "by-number": (
        [("1.9", 0, "linux-64"), ("1.10", 0, "win-64"), ("1.2", 0, "noarch")],
        ("1.10", ["win-64", "linux-64", "noarch"]),
    ),
    "before-release": (
        [("1.0rc1", 0, "noarch"), ("1.0.dev3", 0, "noarch"), ("0.9", 0, "noarch")],
        ("1.0.dev3", ["noarch"]),
    ),
    "after-release": (
        [("1.0.post1", 0, "noarch"), ("1.0", 5, "noarch")],
        ("1.0.post1", ["noarch"]),
    ),
    "local": ([("1.0+local.1", 0, "noarch"), ("0.9", 0, "linux-64")], ("1.0+local.1", SUBDIRS[:2])),
    "epoch": ([("2024.1", 0, "noarch"), ("1!0.1", 0, "noarch")], ("1!0.1", ["noarch"])),
    "build-decides": (
        [("1.0.0", 1, "noarch"), ("1", 3, "win-64"), ("1.0", 2, "linux-64")],
        ("1", ["win-64", "linux-64", "noarch"]),
    ),
    "first-stored": (
        [("1.0.0", 0, "noarch"), ("1", 0, "noarch"), ("1.0", 0, "noarch")],
        ("1.0.0", ["noarch"]),
    ),
    "no-version": ([("zzz?", 0, "noarch"), ("0.1", 0, "noarch")], ("0.1", ["noarch"])),
    "only-no-version": ([("a b", 0, "noarch"), ("a c", 0, "noarch")], ("a c", ["noarch"])),
    "everywhere": ([("1.0", 0, s) for s in SUBDIRS], ("1.0", sorted(SUBDIRS))),
    "empty": ([], (None, [])),
}


def _shown(full: list[dict]) -> list[dict]:
    """What a page derives from the full list."""
    return [
        {
            "name": p["name"],
            "latest_version": p["versions"][0]["version"] if p["versions"] else None,
            "subdirs": list(dict.fromkeys(v["subdir"] for v in p["versions"])),
            "version_count": len(p["versions"]),
        }
        for p in full
    ]


async def _seed(packages: dict[str, list[File]], name: str = "ch") -> None:
    async with get_sessionmaker()() as session:
        channel = Channel(name=name, storage_prefix=name)
        session.add(channel)
        await session.flush()
        for package, files in packages.items():
            row = Package(channel_id=channel.id, name=package)
            session.add(row)
            await session.flush()
            for version, number, subdir in files:
                session.add(
                    PackageVersion(
                        package_id=row.id,
                        version=version,
                        build=f"h_{number}",
                        build_number=number,
                        subdir=subdir,
                        filename=f"{package}-{version}-h_{number}.conda",
                        sha256="5a" * 32,
                        md5="6b" * 16,
                        depends=["needed >=1"],
                        constrains=["limited <2"],
                        info={"depends": ["needed >=1"], "license": "MIT"},
                    )
                )
                # One at a time, so that the ids follow the order given here.
                await session.flush()
        await session.commit()


async def _both(client, channel: str = "ch") -> tuple[list[dict], list[dict]]:
    full = await client.get(f"/api/channels/{channel}/packages")
    summary = await client.get(f"/api/channels/{channel}/package-summaries")
    assert full.status_code == summary.status_code == 200
    return full.json(), summary.json()


async def test_odd_versions(client, separate_connections):  # noqa: F811
    await _seed({name: files for name, (files, _) in CASES.items()})
    full, summary = await _both(client)
    assert summary == _shown(full)
    assert {p["name"]: (p["latest_version"], p["subdirs"]) for p in summary} == {
        name: expected for name, (_, expected) in CASES.items()
    }
    assert {p["name"]: p["version_count"] for p in summary} == {
        name: len(files) for name, (files, _) in CASES.items()
    }


@pytest.mark.parametrize("rows_per_part", [7, 1000])
async def test_random_packages(client, separate_connections, monkeypatch, rows_per_part):  # noqa: F811
    monkeypatch.setattr(package_summary, "_ROWS_PER_PART", rows_per_part)
    rng = random.Random(1)
    every = [(v, n, s) for v in ODD_VERSIONS for n in range(2) for s in SUBDIRS]
    await _seed({f"pkg-{i}": rng.sample(every, rng.randint(0, 20)) for i in range(60)})
    full, summary = await _both(client)
    assert len(summary) == 60
    assert summary == _shown(full)


async def test_a_changed_row_keeps_its_place(client, separate_connections):  # noqa: F811
    """Postgres stores a row anew, behind the others, when an index must change.

    A metadata backfill does that to every row it fills in.
    """
    await _seed({"pkg": CASES["first-stored"][0]})
    before = await _both(client)
    async with get_sessionmaker()() as session:
        first = await session.scalar(select(PackageVersion).order_by(PackageVersion.id).limit(1))
        first.about_fetched_at = datetime.now(UTC)
        await session.commit()
    full, summary = await _both(client)
    assert summary == _shown(full) == before[1]
    assert [v["version"] for v in full[0]["versions"]] == ["1.0.0", "1", "1.0"]


async def test_mirror(app, client, local_storage):
    async with get_sessionmaker()() as session:
        session.add(Channel(name="m", storage_prefix="m", mirror_url="https://up.example"))
        await session.commit()
    rng = random.Random(2)
    versions = [v for v in ODD_VERSIONS if " " not in v]
    for i in range(200):
        version, number, subdir = rng.choice(versions), rng.randint(0, 2), rng.choice(SUBDIRS)
        extension = rng.choice(["conda", "tar.bz2"])
        await local_storage.put(f"m/{subdir}/pkg-{i % 9}-{version}-h_{number}.{extension}", b"")
    for other in ("linux-64/repodata.json", "other/pkg-1-9-0.conda", "linux-64/odd.conda", "x"):
        await local_storage.put(f"m/{other}", b"{}")
    full, summary = await _both(client, "m")
    assert [p["name"] for p in summary] == [f"pkg-{i}" for i in range(9)]
    assert summary == _shown(full)


async def test_a_long_listing_lets_others_run(monkeypatch):
    class _Listing:
        async def list(self, prefix):
            for i in range(100):
                yield ObjectMeta(key=f"{prefix}noarch/pkg-{i}-1.0-0.conda", size=1)

    monkeypatch.setattr(mirror_listing, "_FILES_PER_TURN", 10)
    turns = 0

    async def other():
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    task = asyncio.create_task(other())
    channel = Channel(name="m", storage_prefix="m")
    assert len(await package_summary.summarize_mirror(_Listing(), channel)) == 100
    task.cancel()
    assert turns == 10


async def test_statements_dont_grow_with_the_packages(client, separate_connections):  # noqa: F811
    files = [("1.0", 0, "noarch"), ("1.1", 0, "noarch")]
    await _seed({"pkg": files}, "small")
    # The full list asks again for every 500 packages.
    await _seed({f"pkg-{i}": files[: i % 2] for i in range(1001)}, "large")
    statements: list[str] = []

    @event.listens_for(get_engine().sync_engine, "before_cursor_execute")
    def _note(_connection, _cursor, statement, *_rest):
        statements.append(statement)

    counts = {}
    for name in ("small", "large"):
        statements.clear()
        answer = await client.get(f"/api/channels/{name}/package-summaries")
        assert answer.status_code == 200
        counts[name] = len(statements)
        for column in ("depends", "constrains", "sha256", "info", "filename"):
            assert f"package_versions.{column}" not in " ".join(statements)
    assert counts["small"] == counts["large"] > 0


async def test_answer_holds_nothing_else(app, client):
    await _seed({"pkg": [("1.0", 0, "noarch")], "q": []})
    answer = await client.get("/api/channels/ch/package-summaries")
    assert answer.text == (
        '[{"name":"pkg","latest_version":"1.0","subdirs":["noarch"],"version_count":1},'
        '{"name":"q","latest_version":null,"subdirs":[],"version_count":0}]'
    )


async def test_a_package_may_have_the_name_of_the_route(app, client):
    await _seed({"package-summaries": [("1.0", 0, "noarch")]})
    package = await client.get("/api/channels/ch/packages/package-summaries")
    assert package.json()["name"] == "package-summaries"


async def test_is_described(app):
    operation = app.openapi()["paths"]["/api/channels/{channel_name}/package-summaries"]["get"]
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema["items"] == {"$ref": "#/components/schemas/PackageSummary"}


TOKEN = "cs_package_summaries_"


async def _headers(caller: str) -> dict[str, str]:
    if caller == "anonymous":
        return {}
    who, _, how = caller.partition(" by ")
    if how:
        return {"Authorization": f"Bearer {TOKEN}{who}"}
    return {"Cookie": f"session={make_session_cookie(who)}"}


@pytest.mark.parametrize(
    "caller, sees_private",
    [
        ("anonymous", False),
        ("outsider", False),
        ("reader", True),
        ("admin", True),
        ("outsider by token", False),
        ("reader by token", True),
        ("admin by token", True),
        ("expired by token", False),
    ],
)
@pytest.mark.parametrize("channel", ["public", "private", "missing"])
@pytest.mark.parametrize("path", ["packages", "package-summaries"])
async def test_who_may_read(app, client, channel, caller, sees_private, path):
    async with get_sessionmaker()() as session:
        rows = {
            name: Channel(name=name, storage_prefix=name, private=name == "private")
            for name in ("public", "private")
        }
        users = {
            name: User(
                subject=name,
                email=f"{name}@example.com",
                role="admin" if name == "admin" else "user",
            )
            for name in ("outsider", "reader", "admin", "expired")
        }
        session.add_all([*rows.values(), *users.values()])
        await session.flush()
        for name in ("reader", "expired"):
            session.add(
                ChannelMember(channel_id=rows["private"].id, user_id=users[name].id, role="reader")
            )
        for name, user in users.items():
            ends = datetime.now(UTC) - timedelta(days=1) if name == "expired" else None
            session.add(ApiKey(user_id=user.id, key_hash=hash_token(TOKEN + name), expires_at=ends))
        await session.commit()

    answer = await client.get(f"/api/channels/{channel}/{path}", headers=await _headers(caller))
    if channel == "public" or (channel == "private" and sees_private):
        assert (answer.status_code, answer.json()) == (200, [])
    else:
        assert (answer.status_code, answer.text) == (404, '{"detail":"channel not found"}')


async def test_the_full_list_stays_as_it_is(app, client, local_storage, tmp_path):
    """Scripts read it: every field, in this order."""
    async with get_sessionmaker()() as session:
        channel = Channel(name="ch", storage_prefix="ch")
        session.add(channel)
        session.add(Channel(name="m", storage_prefix="m", mirror_url="https://up.example"))
        await session.flush()
        package = Package(channel_id=channel.id, name="pkg", description="Of the package.")
        session.add_all([package, Package(channel_id=channel.id, name="empty")])
        await session.flush()
        for version in ("1.9", "1.10"):
            session.add(
                PackageVersion(
                    package_id=package.id,
                    version=version,
                    build="h_0",
                    build_number=0,
                    subdir="noarch",
                    filename=f"pkg-{version}-h_0.conda",
                    size=3,
                    sha256="5a",
                    md5="6b",
                    depends=["needed >=1"],
                    constrains=["limited <2"],
                    info={"license": "MIT", "timestamp": 1},
                    imported_from=None,
                    home="https://home.example" if version == "1.9" else None,
                    created_at=datetime(2030, 1, 2, tzinfo=UTC),
                )
            )
        await session.commit()
    await local_storage.put("m/noarch/pkg-1.0-h_2.conda", b"abc")
    os.utime(next(tmp_path.rglob("pkg-1.0-h_2.conda")), (1893542400, 1893542400))

    def version(number: str, order: int) -> str:
        return (
            f'{{"version":"{number}","build":"h_0","build_number":0,"subdir":"noarch",'
            f'"filename":"pkg-{number}-h_0.conda","size":3,"sha256":"5a","md5":"6b",'
            '"depends":["needed >=1"],"constrains":["limited <2"],"license":"MIT","timestamp":1,'
            f'"imported_from":null,"created_at":"2030-01-02T00:00:00","version_order":{order}}}'
        )

    assert (await client.get("/api/channels/ch/packages")).text == (
        '[{"name":"empty","description":null,"summary":null,"doc_url":null,"home":null,'
        '"dev_url":null,"versions":[]},'
        '{"name":"pkg","description":"Of the package.","summary":null,"doc_url":null,'
        '"home":"https://home.example","dev_url":null,'
        f'"versions":[{version("1.10", 0)},{version("1.9", 1)}]}}]'
    )
    assert (await client.get("/api/channels/m/packages")).text == (
        '[{"name":"pkg","description":null,"summary":null,"doc_url":null,"home":null,'
        '"dev_url":null,"versions":[{"version":"1.0","build":"h_2","build_number":2,'
        '"subdir":"noarch","filename":"pkg-1.0-h_2.conda","size":3,"sha256":null,"md5":null,'
        '"depends":[],"constrains":[],"license":null,"timestamp":null,"imported_from":null,'
        '"created_at":"2030-01-02T00:00:00Z","version_order":0}]}]'
    )
