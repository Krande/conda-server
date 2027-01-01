"""Cache-Control on answers that carry channel data.

A shared cache (reverse proxy, CDN) may store an answer marked ``public``
even when the request carried credentials, and one without the header by its
own heuristics. Answers for a private channel therefore say ``private``;
those for a public channel are pinned here in full.
"""

from __future__ import annotations

import httpx
import pytest
from obstore.store import MemoryStore

from conda_server import mirror
from conda_server import storage as storage_module
from conda_server.auth import generate_token, hash_token
from conda_server.db import get_sessionmaker
from conda_server.models import ApiKey, Channel, ChannelMember, Package, PackageVersion, User
from conda_server.storage import ObstoreStorage
from tests.conftest import make_session_cookie

BODY = b"0123456789"
SHARD = "a" * 64 + ".msgpack.zst"
PACKAGE = "demo-1.0-0.conda"
PRESIGNED = "https://objects.example/signed"

REPODATA = {
    "repodata.json": "application/json",
    "repodata.json.zst": "application/zstd",
    "current_repodata.json": "application/json",
    "current_repodata.json.zst": "application/zstd",
    "repodata_shards.msgpack.zst": "application/x-msgpack",
}
CONTENT = {
    SHARD: "application/x-msgpack",
    f"shards/{SHARD}": "application/x-msgpack",
    PACKAGE: "application/octet-stream",
}

# channel, path below it. "stored" has every file in storage; "mirror" has
# none, so GET fetches from upstream first and HEAD is forwarded.
FILES = [
    *((name, f"linux-64/{f}") for name in ("stored", "mirror") for f in (*REPODATA, *CONTENT)),
    # Nothing stored for this subdir: rendered from the database.
    ("stored", "noarch/repodata.json"),
]
every_file = pytest.mark.parametrize(("name", "path"), FILES)
every_method = pytest.mark.parametrize("method", ["GET", "HEAD"])


class PresigningStorage(ObstoreStorage):
    async def presign_get(self, key: str, expires_in: int) -> str:
        return PRESIGNED


@pytest.fixture(params=["streamed", "presigned"])
def storage(request):
    cls = PresigningStorage if request.param == "presigned" else ObstoreStorage
    store = cls(MemoryStore(), supports_signing=False)
    storage_module.set_storage(store)
    upstream = httpx.MockTransport(lambda _: httpx.Response(200, content=BODY))
    mirror.set_http_client(httpx.AsyncClient(transport=upstream))
    yield store
    mirror.set_http_client(None)
    storage_module.reset_storage()


async def _seed(storage, *, private: bool) -> None:
    async with get_sessionmaker()() as session:
        stored = Channel(name="stored", storage_prefix="stored", private=private)
        mirrored = Channel(
            name="mirror",
            storage_prefix="mirror",
            private=private,
            mirror_url="https://upstream.example",
        )
        member = User(subject="member", email="member@example.org", username="member")
        outsider = User(subject="outsider", email="outsider@example.org", username="outsider")
        session.add_all([stored, mirrored, member, outsider])
        await session.flush()
        for channel in (stored, mirrored):
            session.add(ChannelMember(channel_id=channel.id, user_id=member.id, role="reader"))
        package = Package(channel_id=stored.id, name="demo")
        session.add(package)
        await session.flush()
        session.add(
            PackageVersion(
                package_id=package.id,
                version="1.0",
                build="0",
                build_number=0,
                subdir="linux-64",
                filename=PACKAGE,
                size=len(BODY),
            )
        )
        await session.commit()
    for filename in (*REPODATA, *CONTENT):
        await storage.put(f"stored/linux-64/{filename}", BODY)


async def _credentials(subject: str, how: str) -> dict[str, str]:
    """Request headers that sign ``subject`` in by session cookie or bearer token."""
    if how == "cookie":
        return {"Cookie": f"session={make_session_cookie(subject)}"}
    token = generate_token()
    async with get_sessionmaker()() as session:
        user = (await session.execute(User.__table__.select().where(User.subject == subject))).one()
        session.add(ApiKey(user_id=user.id, key_hash=hash_token(token)))
        await session.commit()
    return {"Authorization": f"Bearer {token}"}


def _directives(response: httpx.Response) -> set[str]:
    value = response.headers.get("cache-control", "")
    return {directive.strip() for directive in value.split(",") if directive.strip()}


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["cookie", "bearer"])
@every_method
@every_file
async def test_private_channel_file_is_private(app, client, storage, name, path, method, how):
    await _seed(storage, private=True)
    resp = await client.request(
        method, f"/{name}/{path}", headers=await _credentials("member", how)
    )

    filename = path.split("/", 1)[1]
    redirected = method == "GET" and filename in CONTENT and isinstance(storage, PresigningStorage)
    assert resp.status_code == (302 if redirected else 200)
    # The client's own cache may still keep repodata for a minute.
    fresh = {"max-age=60"} if method == "GET" and filename in REPODATA else set()
    assert _directives(resp) == {"private"} | fresh


def _public_headers(storage, name: str, path: str, method: str) -> dict[str, str]:
    subdir, filename = path.split("/", 1)
    size = str(len(BODY))
    if filename in REPODATA:
        headers = {"content-type": REPODATA[filename]}
        if subdir == "noarch":
            size = "83"  # the rendered, empty repodata
        if method == "GET":
            channel_id = {"stored": 1, "mirror": 2}[name]
            headers["cache-control"] = "public, max-age=60"
            headers["etag"] = f'W/"{channel_id}-{subdir}-{filename}-0-{size}"'
            if subdir == "noarch":
                headers["content-length"] = size
        elif name == "mirror" or subdir == "noarch":
            headers["content-length"] = "0"
        else:
            headers["content-length"] = size
    elif method == "HEAD":
        headers = {"content-type": "application/octet-stream", "content-length": size}
    elif isinstance(storage, PresigningStorage):
        headers = {"location": PRESIGNED, "content-length": "0"}
    else:
        headers = {"content-type": CONTENT[filename], "content-length": size}
        if filename == PACKAGE:
            headers["content-disposition"] = f'attachment; filename="{PACKAGE}"'
    return {**headers, "vary": "Cookie"}


@pytest.mark.asyncio
@every_method
@every_file
async def test_public_channel_file_headers_are_pinned(app, client, storage, name, path, method):
    await _seed(storage, private=False)
    resp = await client.request(method, f"/{name}/{path}")
    assert dict(resp.headers) == _public_headers(storage, name, path, method)


@pytest.mark.asyncio
@every_method
async def test_missing_file_is_private_only_in_a_private_channel(app, client, storage, method):
    """To a member the 404 reads "package not found", so it tells that the channel exists."""
    await _seed(storage, private=True)
    async with get_sessionmaker()() as session:
        session.add(Channel(name="open", storage_prefix="open"))
        await session.commit()
    headers = await _credentials("member", "cookie")

    for path in ("linux-64/other-1.0-0.conda", "linux-64/repodata.json.sig"):
        resp = await client.request(method, f"/stored/{path}", headers=headers)
        assert (resp.status_code, _directives(resp)) == (404, {"private"})
        resp = await client.request(method, f"/open/{path}", headers=headers)
        assert (resp.status_code, _directives(resp)) == (404, set())


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["anonymous", "cookie", "bearer"])
@every_method
async def test_hidden_and_missing_channel_answer_alike(app, client, storage, method, how):
    await _seed(storage, private=True)
    headers = {} if how == "anonymous" else await _credentials("outsider", how)

    paths = [f"/{{}}/linux-64/{f}" for f in ("repodata.json", SHARD, PACKAGE, "other.txt")]
    if method == "GET":
        paths += [f"/api/channels/{{}}{rest}" for rest in ("", "/packages", "/package-summaries")]
    for path in paths:
        hidden, missing = [
            await client.request(method, path.format(name), headers=headers)
            for name in ("stored", "absent")
        ]
        assert hidden.status_code == missing.status_code == 404
        assert hidden.headers.raw == missing.headers.raw
        assert hidden.content == missing.content


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["cookie", "bearer"])
async def test_api_answers_are_private(app, client, storage, how):
    await _seed(storage, private=True)
    headers = await _credentials("member", how)

    listing = await client.get("/api/channels", headers=headers)
    assert [c["name"] for c in listing.json()] == ["mirror", "stored"]
    assert _directives(listing) == {"private"}
    # Errors, and the login routes that are mounted with a prefix of their own.
    assert _directives(await client.get("/api/channels/absent", headers=headers)) == {"private"}
    assert _directives(await client.get("/api/auth/me", headers=headers)) == {"private"}


@pytest.mark.asyncio
async def test_public_channel_named_api_is_not_an_api_answer(app, client, storage):
    async with get_sessionmaker()() as session:
        session.add(Channel(name="api", storage_prefix="api"))
        await session.commit()
    await storage.put(f"api/linux-64/{SHARD}", BODY)
    resp = await client.get(f"/api/linux-64/{SHARD}")
    assert resp.status_code in (200, 302)
    assert "cache-control" not in resp.headers


@pytest.mark.asyncio
async def test_metrics_are_not_stored(app, client):
    """The series are labelled with the names of all channels, private ones too."""
    assert (await client.get("/metrics")).headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/health", "/ready"])
async def test_probes_carry_no_cache_control(app, client, path):
    resp = await client.get(path)
    assert resp.status_code == 200
    assert "cache-control" not in resp.headers
