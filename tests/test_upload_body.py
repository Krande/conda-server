"""An upload's body is read after the access checks, as a stream, within limits.

The body is an async generator that the test transport pulls from, so a
test sees how much of it the server asked for, and can hold it open. What
is on disk is measured whenever a chunk is asked for: that is when the
server has dealt with everything before it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete, select, update

from conda_server.api import channels as channels_api
from conda_server.auth import hash_token
from conda_server.config import get_settings
from conda_server.db import get_engine, get_sessionmaker
from conda_server.models import ApiKey, AuditLog, Channel, ChannelMember, User

from .conftest import make_session_cookie
from .test_channel_write_lock import (  # noqa: F401 - autouse fixture
    _fresh_process_locks,
    _listed,
    _row_filenames,
)
from .test_reindex_footprint import make_archive

MIB = 1024 * 1024
CHUNK = 64 * 1024
BOUNDARY = "bnd"
END = f"--{BOUNDARY}--\r\n".encode()
CONTENT_TYPE = f"multipart/form-data; boundary={BOUNDARY}"

pytestmark = pytest.mark.asyncio

ROUTES = {
    "native": ("/api/channels/{}/packages", "files"),
    "prefix": ("/api/v1/upload/{}?force=true", "file"),
}
both_routes = pytest.mark.parametrize("route", ROUTES)


def _name(version: str) -> str:
    return f"pkg-a-{version}-h0.conda"


def _part(name: str, data: bytes, filename: str | None = None, *, extra: str = "") -> bytes:
    disposition = f'form-data; name="{name}"'
    if filename is not None:
        disposition += f'; filename="{filename}"'
    head = f"--{BOUNDARY}\r\nContent-Disposition: {disposition}\r\n{extra}\r\n"
    return head.encode() + data + b"\r\n"


def _archive(route: str, version: str = "1.0.0", *, payload_size: int = 256) -> bytes:
    blob = make_archive(version, payload_size=payload_size)
    return _part(ROUTES[route][1], blob, _name(version))


def _files_under(root: Path) -> list[str]:
    """Every file, including staging files that a storage listing hides."""
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


class _Spool:
    """The temporary directory, and what this process keeps in it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.peak = 0

    def size(self) -> int:
        paths = [p for p in self.root.rglob("*") if p.is_file()]
        # A file that was unlinked while open shows up only here (Linux).
        with contextlib.suppress(OSError):
            for fd in os.listdir("/proc/self/fd"):
                with contextlib.suppress(OSError):
                    if os.readlink(f"/proc/self/fd/{fd}").startswith(str(self.root)):
                        paths.append(Path(f"/proc/self/fd/{fd}"))
        sizes = {}
        for path in paths:
            with contextlib.suppress(OSError):
                stat = path.stat()
                sizes[stat.st_ino] = stat.st_size
        return sum(sizes.values())

    def sample(self) -> None:
        self.peak = max(self.peak, self.size())


class _Body:
    """A request body that records what was taken of it."""

    def __init__(
        self,
        data: bytes,
        spool: _Spool,
        *,
        chunk: int = CHUNK,
        hold_at: int | None = None,
    ) -> None:
        self.data = data
        self.taken = 0
        self.held = asyncio.Event()
        self.release = asyncio.Event()
        self._spool = spool
        self._chunk = chunk
        self._hold_at = hold_at

    async def __aiter__(self):
        for start in range(0, len(self.data), self._chunk):
            self._spool.sample()
            if self._hold_at is not None and start >= self._hold_at:
                self._hold_at = None
                self.held.set()
                await self.release.wait()
            chunk = self.data[start : start + self._chunk]
            self.taken += len(chunk)
            yield chunk
        self._spool.sample()


@pytest.fixture
def spool(tmp_path, monkeypatch) -> _Spool:
    root = tmp_path / "spool"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return _Spool(root)


@pytest.fixture
def objects(local_storage, tmp_path) -> Path:
    return tmp_path / "objects"


@pytest.fixture
def limits(app, monkeypatch):
    def _set(*, file: int | None = None, total: int | None = None) -> None:
        upload = get_settings().upload
        if file is not None:
            monkeypatch.setattr(upload, "max_file_bytes", file)
        if total is not None:
            monkeypatch.setattr(upload, "max_total_bytes", total)

    return _set


async def _seed() -> None:
    async with get_sessionmaker()() as session:
        writer = User(subject="w", email="w@x", username="w", role="user")
        reader = User(subject="r", email="r@x", username="r", role="user")
        channels = [
            Channel(name="ch", storage_prefix="ch"),
            Channel(name="hidden", storage_prefix="hidden", private=True),
            Channel(name="mirror", storage_prefix="mirror", mirror_url="https://example.invalid"),
        ]
        session.add_all([writer, reader, *channels])
        await session.flush()
        for channel in channels:
            session.add(ChannelMember(channel_id=channel.id, user_id=writer.id, role="writer"))
        # Used just now: an older or missing time may be brought up to date by
        # a background task, whose connection the pool would count too.
        used = datetime.now(UTC)
        session.add(ApiKey(user_id=writer.id, key_hash=hash_token("cs_writer"), last_used_at=used))
        session.add(ApiKey(user_id=reader.id, key_hash=hash_token("cs_reader")))
        await session.commit()


async def _post(
    client,
    route: str,
    body: _Body,
    *,
    channel: str = "ch",
    token: str | None = "cs_writer",
    cookie: str | None = None,
    declare_length: bool = False,
):
    headers = {"Content-Type": CONTENT_TYPE}
    if cookie:
        headers["Cookie"] = f"session={cookie}"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if declare_length:
        headers["Content-Length"] = str(len(body.data))
    return await client.post(ROUTES[route][0].format(channel), content=aiter(body), headers=headers)


# --- before the body is read ---------------------------------------------


@both_routes
@pytest.mark.parametrize(
    ("channel", "token", "status", "detail"),
    [
        ("ch", None, 401, "Not authenticated"),
        ("ch", "cs_wrong", 401, "Not authenticated"),
        ("ch", "cs_reader", 403, "Write access required"),
        ("hidden", "cs_reader", 404, "channel not found"),
        ("missing", "cs_writer", 404, "channel not found"),
        ("mirror", "cs_writer", 400, "cannot upload to a mirror channel"),
    ],
)
async def test_refused_caller_costs_no_read_and_no_disk(
    app, client, spool, objects, route, channel, token, status, detail
):
    await _seed()
    body = _Body(_archive(route, payload_size=2 * MIB) + END, spool)

    resp = await _post(client, route, body, channel=channel, token=token)

    assert (resp.status_code, resp.json()) == (status, {"detail": detail})
    assert (body.taken, spool.peak) == (0, 0)


@both_routes
async def test_declared_length_above_the_limit_is_refused_unread(
    app, client, spool, objects, limits, route
):
    await _seed()
    limits(total=MIB)
    body = _Body(_archive(route, payload_size=4 * MIB) + END, spool)

    resp = await _post(client, route, body, declare_length=True)

    assert resp.status_code == 413
    assert resp.json() == {"detail": "request exceeds 1 MiB aggregate upload limit"}
    assert (body.taken, spool.peak) == (0, 0)


# --- limits while it arrives ---------------------------------------------


@both_routes
@pytest.mark.parametrize("declare_length", [True, False])
async def test_whole_request_limit_holds_while_writing(
    app, client, spool, objects, limits, route, declare_length
):
    await _seed()
    limits(total=2 * MIB)
    # With a length: little enough above the limit to pass for framing.
    size = 3 * MIB if declare_length else 12 * MIB
    body = _Body(_archive(route, payload_size=size) + END, spool)

    resp = await _post(client, route, body, declare_length=declare_length)

    assert resp.status_code == 413, resp.text
    assert body.taken <= 2 * MIB + 2 * CHUNK
    assert MIB < spool.peak <= 2 * MIB
    assert spool.size() == 0
    assert _files_under(objects) == []


async def test_file_above_its_limit_is_dropped_and_the_next_one_stored(
    app, client, spool, objects, limits
):
    await _seed()
    limits(file=MIB)
    data = _archive("native", "1.0.0", payload_size=4 * MIB) + _archive("native", "2.0.0") + END

    resp = await _post(client, "native", _Body(data, spool))

    assert resp.status_code == 202, resp.text
    first, second = resp.json()["results"]
    assert first == {
        "filename": _name("1.0.0"),
        "status": "error",
        "error": "file exceeds 1 MiB limit",
    }
    assert second["status"] == "stored"
    assert spool.peak <= MIB
    assert spool.size() == 0


async def test_prefix_file_above_its_limit(app, client, spool, objects, limits):
    await _seed()
    limits(file=MIB)

    resp = await _post(
        client, "prefix", _Body(_archive("prefix", payload_size=4 * MIB) + END, spool)
    )

    assert (resp.status_code, resp.json()) == (422, {"detail": "file exceeds 1 MiB limit"})
    assert spool.peak <= MIB
    assert (spool.size(), _files_under(objects)) == (0, [])


async def test_one_archive_is_on_disk_at_a_time(app, client, spool, objects):
    await _seed()
    versions = ["1.0.0", "2.0.0", "3.0.0"]
    parts = [_archive("native", v, payload_size=2 * MIB) for v in versions]

    resp = await _post(client, "native", _Body(b"".join(parts) + END, spool))

    assert [r["status"] for r in resp.json()["results"]] == ["stored"] * 3
    assert MIB < spool.peak <= max(map(len, parts))
    assert spool.size() == 0


@both_routes
@pytest.mark.parametrize(
    ("excess", "detail"),
    [
        (_part("x", b"x" * (MIB + 1)), "Part exceeded maximum size of 1024KB."),
        (_part("x", b"") * 1001, "Too many fields. Maximum number of fields is 1000."),
        (_part("x", b"", "n") * 1001, "Too many files. Maximum number of files is 1000."),
        (
            _part("x", b"", extra=f"X-Long: {'h' * MIB}\r\n"),
            "Part headers exceeded maximum size of 16KB.",
        ),
    ],
    ids=["field", "fields", "files", "headers"],
)
async def test_everything_but_the_files_is_limited_too(
    app, client, spool, objects, route, excess, detail
):
    await _seed()
    # After an archive that is already staged: it must not be published.
    body = _Body(_archive(route) + excess + END, spool)

    resp = await _post(client, route, body)

    assert (resp.status_code, resp.json()) == (400, {"detail": detail})
    assert (spool.size(), _files_under(objects)) == (0, [])


# --- broken off or malformed ---------------------------------------------


@both_routes
@pytest.mark.parametrize("broken", ["cut in the file", "no closing boundary", "bad header"])
async def test_malformed_body_leaves_nothing(app, client, spool, objects, route, broken):
    await _seed()
    # Large enough that storage writes a part of it before it is published.
    staged = _archive(route, "1.0.0", payload_size=11 * MIB)
    second = _archive(route, "2.0.0", payload_size=2 * MIB)
    tail = {
        "cut in the file": second[:MIB],
        "no closing boundary": second,
        "bad header": f"--{BOUNDARY}\r\nno colon\r\n\r\n".encode() + END,
    }[broken]

    resp = await _post(client, route, _Body(staged + tail, spool, chunk=MIB))

    assert resp.status_code == 400
    assert resp.json() == {"detail": "There was an error parsing the body"}
    assert (spool.size(), _files_under(objects)) == (0, [])


@both_routes
@pytest.mark.parametrize("end", ["disconnect", "cancel"])
async def test_client_that_goes_away_leaves_nothing(app, spool, objects, route, end):
    await _seed()
    data = _archive(route, "1.0.0", payload_size=11 * MIB)
    data += _archive(route, "2.0.0", payload_size=2 * MIB)[:MIB]
    waiting = asyncio.Event()
    gone = asyncio.Event()
    messages = [{"type": "http.request", "body": data, "more_body": True}]

    async def _receive():
        if messages:
            return messages.pop()
        waiting.set()
        await gone.wait()
        return {"type": "http.disconnect"}

    async def _send(_message) -> None:
        pass

    path, _, query = ROUTES[route][0].format("ch").partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "server": ("test", 80),
        "client": ("test", 1),
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query.encode(),
        "headers": [
            (b"content-type", CONTENT_TYPE.encode()),
            (b"authorization", b"Bearer cs_writer"),
        ],
    }
    request = asyncio.create_task(app(scope, _receive, _send))
    await waiting.wait()
    assert MIB // 2 < spool.size() <= MIB  # The second archive, so far.
    if end == "cancel":
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    else:
        gone.set()
        await request

    assert (spool.size(), _files_under(objects)) == (0, [])


async def test_error_says_what_an_earlier_group_published(app, client, spool, objects, monkeypatch):
    await _seed()
    monkeypatch.setattr(channels_api, "MAX_STAGED_MEMORY", 1)
    data = _archive("native", "1.0.0") + _archive("native", "2.0.0")[:200]

    resp = await _post(client, "native", _Body(data, spool))

    assert resp.status_code == 400
    assert resp.json()["detail"].endswith("; 1 earlier file(s) are published")
    assert f"ch/linux-64/{_name('1.0.0')}" in _files_under(objects)


# --- the database while it arrives ---------------------------------------


@both_routes
async def test_no_connection_is_held_during_the_transfer(
    app, client, file_database, spool, objects, local_storage, monkeypatch, route
):
    await _seed()
    pool = get_engine().pool
    in_storage: list[int] = []
    real = local_storage.stage_stream

    async def _stage_stream(*args, **kwargs):
        in_storage.append(pool.checkedout())
        return await real(*args, **kwargs)

    monkeypatch.setattr(local_storage, "stage_stream", _stage_stream)
    body = _Body(_archive(route, payload_size=MIB) + END, spool, hold_at=MIB // 2)

    request = asyncio.create_task(_post(client, route, body))
    await body.held.wait()
    while_reading = pool.checkedout()
    body.release.set()
    resp = await request

    assert resp.is_success, resp.text
    assert (while_reading, in_storage) == (0, [0])
    async with get_sessionmaker()() as session:
        channel = (await session.scalars(select(Channel).where(Channel.name == "ch"))).one()
        assert channel.repodata_updated_at is not None
        audit = (await session.scalars(select(AuditLog))).one()
        assert (audit.actor_email, audit.target) == ("w@x", _name("1.0.0"))


@both_routes
async def test_channel_deleted_while_the_body_arrives(
    app, client, file_database, spool, objects, route
):
    await _seed()
    body = _Body(_archive(route, payload_size=MIB) + END, spool, hold_at=MIB // 2)

    request = asyncio.create_task(_post(client, route, body))
    await body.held.wait()
    async with get_sessionmaker()() as session:
        await session.delete(
            (await session.scalars(select(Channel).where(Channel.name == "ch"))).one()
        )
        await session.commit()
    body.release.set()
    resp = await request

    assert (resp.status_code, resp.json()) == (404, {"detail": "channel not found"})
    assert (spool.size(), _files_under(objects)) == (0, [])


# --- access withdrawn while it arrives -----------------------------------

_TOKEN = ApiKey.key_hash == hash_token("cs_writer")
_WITHDRAWN = {
    "token deleted": (delete(ApiKey).where(_TOKEN), 401, "Not authenticated"),
    "token expired": (
        update(ApiKey).where(_TOKEN).values(expires_at=datetime.now(UTC) - timedelta(days=1)),
        401,
        "Not authenticated",
    ),
    "membership removed": (delete(ChannelMember), 403, "Write access required"),
    "role lowered": (update(ChannelMember).values(role="reader"), 403, "Write access required"),
}


async def _execute(statement) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(statement)
        await session.commit()


async def _post_and_withdraw(client, route: str, body: _Body, statement, **kwargs):
    """Upload ``body``, and run ``statement`` while it is held."""
    request = asyncio.create_task(_post(client, route, body, **kwargs))
    await body.held.wait()
    await _execute(statement)
    body.release.set()
    return await request


@both_routes
@pytest.mark.parametrize("what", _WITHDRAWN)
async def test_access_withdrawn_during_the_upload(
    app, client, file_database, spool, objects, route, what
):
    await _seed()
    statement, status, detail = _WITHDRAWN[what]
    # Large enough that storage writes a part of it before it is published.
    data = _archive(route, payload_size=11 * MIB) + END
    body = _Body(data, spool, hold_at=len(data) - CHUNK)

    resp = await _post_and_withdraw(client, route, body, statement)

    assert (resp.status_code, resp.json()) == (status, {"detail": detail})
    assert (spool.size(), _files_under(objects)) == (0, [])
    assert await _row_filenames() == set()


@both_routes
async def test_private_channel_is_hidden_again_once_access_is_withdrawn(
    app, client, file_database, spool, objects, route
):
    await _seed()
    body = _Body(_archive(route, payload_size=MIB) + END, spool, hold_at=MIB // 2)

    resp = await _post_and_withdraw(client, route, body, delete(ChannelMember), channel="hidden")

    assert (resp.status_code, resp.json()) == (404, {"detail": "channel not found"})
    assert (spool.size(), _files_under(objects)) == (0, [])


@both_routes
@pytest.mark.parametrize("deleted", [True, False])
async def test_session_user_is_checked_again(
    app, client, file_database, spool, objects, route, deleted
):
    await _seed()
    body = _Body(_archive(route, payload_size=MIB) + END, spool, hold_at=MIB // 2)
    # The other user is no concern of this session.
    statement = delete(User).where(User.subject == ("w" if deleted else "r"))

    resp = await _post_and_withdraw(
        client, route, body, statement, token=None, cookie=make_session_cookie("w")
    )

    if deleted:
        assert (resp.status_code, resp.json()) == (401, {"detail": "Not authenticated"})
        assert _files_under(objects) == []
    else:
        assert resp.is_success, resp.text


@pytest.mark.parametrize("what", _WITHDRAWN)
async def test_access_withdrawn_after_the_first_group(
    app, client, file_database, spool, objects, local_storage, monkeypatch, what
):
    await _seed()
    monkeypatch.setattr(channels_api, "MAX_STAGED_MEMORY", 1)
    statement, status, detail = _WITHDRAWN[what]
    first = _archive("native", "1.0.0")
    data = first + _archive("native", "2.0.0", payload_size=11 * MIB) + END
    body = _Body(data, spool, hold_at=len(first) + MIB)

    request = asyncio.create_task(_post(client, "native", body))
    await body.held.wait()
    assert await _listed(local_storage, "ch") == {_name("1.0.0")}
    assert get_engine().pool.checkedout() == 0
    before = _files_under(objects)
    await _execute(statement)
    body.release.set()
    resp = await request

    assert resp.status_code == status
    assert resp.json() == {"detail": f"{detail}; 1 earlier file(s) are published"}
    assert (spool.size(), _files_under(objects)) == (0, before)
    assert await _row_filenames() == {_name("1.0.0")}


# --- what a body may look like -------------------------------------------


@both_routes
@pytest.mark.parametrize("chunk", [1, 2, 3, 5, 7, 64, 1000])
async def test_any_split_gives_the_same_bytes(
    app, client, spool, objects, local_storage, route, chunk
):
    await _seed()
    field = ROUTES[route][1]
    # Followed by bytes that look like the start of a boundary.
    blob = make_archive("1.0.0", payload_size=64)
    data = _part("before", b"1") + _part(field, blob, _name("1.0.0"))
    data += _part("attestation", b"{}") + END + b"epilogue"

    resp = await _post(client, route, _Body(data, spool, chunk=chunk))

    assert resp.is_success, resp.text
    assert await local_storage.get(f"ch/linux-64/{_name('1.0.0')}") == blob


def _request(data: bytes, chunk: int):
    from starlette.requests import Request

    chunks = [data[i : i + chunk] for i in range(0, len(data), chunk)]

    async def _receive():
        body = chunks.pop(0) if chunks else b""
        return {"type": "http.request", "body": body, "more_body": bool(chunks)}

    headers = [(b"content-type", CONTENT_TYPE.encode())]
    return Request({"type": "http", "headers": headers}, _receive)


@pytest.mark.parametrize("chunk", [1, 2, 3, 4, 5, 6, 7, 8, 9, 10_000])
@pytest.mark.parametrize("size", [1, 4, -1])
async def test_reader_keeps_data_that_resembles_a_boundary(chunk, size):
    from conda_server.api.upload_body import UploadBody

    tricky = b"\r\n--bn\r\n--bnx\r\n--bnd-\r\r\n-\n--bnd\r"
    data = _part("a", tricky, "one") + _part("b", b"", "two") + _part("c", tricky) + END

    seen = []
    async for part in UploadBody(_request(data, chunk), max_total_bytes=1000):
        if part.name == "c":
            seen.append((part.name, part.value.encode()))
            continue
        content = b""
        while piece := await part.read(size):
            assert size < 0 or len(piece) <= size
            content += piece
        assert await part.read(size) == b""
        seen.append((part.filename, content))
    assert seen == [("one", tricky), ("two", b""), ("c", tricky)]


@pytest.mark.parametrize(
    ("parameter", "expected"),
    [
        ('filename="a b.conda"', "a b.conda"),
        (r'filename="a\"b;c.conda"', 'a"b;c.conda'),
        ('filename="é.conda"', "é.conda"),
        ("filename=plain.conda", "plain.conda"),
        ("filename*=UTF-8''%C3%A9%20x.conda", "é x.conda"),
        ("filename=plain.conda; filename*=UTF-8''other.conda", "other.conda"),
        ("filename*=UTF-8''other.conda; filename=plain.conda", "other.conda"),
        ("FileName=plain.conda; FILENAME* = UTF-8'en'other.conda", "other.conda"),
        ("filename=plain.conda; filename*=other.conda", "plain.conda"),
        ("filename*=UTF-8'other.conda; filename=plain.conda", "plain.conda"),
        ("filename=\"a; filename*=UTF-8''b.conda\"", "a; filename*=UTF-8''b.conda"),
        ('filename=""', ""),
    ],
)
async def test_reader_decodes_file_names(parameter, expected):
    from conda_server.api.upload_body import UploadBody

    head = f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="f"; {parameter}\r\n\r\n'
    body = UploadBody(_request(head.encode() + b"x\r\n" + END, 5), max_total_bytes=10)

    assert [part.filename async for part in body] == [expected]


@both_routes
async def test_extended_file_name_is_the_one_stored(app, client, spool, objects, route):
    await _seed()
    blob = make_archive("1.0.0", payload_size=64)
    disposition = (
        f'form-data; name="{ROUTES[route][1]}"; '
        f"filename=\"fallback.conda\"; filename*=UTF-8''{_name('1.0.0')}"
    )
    head = f"--{BOUNDARY}\r\nContent-Disposition: {disposition}\r\n\r\n"

    resp = await _post(client, route, _Body(head.encode() + blob + b"\r\n" + END, spool))

    assert resp.is_success, resp.text
    assert await _row_filenames() == {_name("1.0.0")}
    packages = [f for f in _files_under(objects) if ".conda" in f]
    assert packages == [f"ch/linux-64/{_name('1.0.0')}"]


async def test_prefix_route_takes_the_last_of_two_files(app, client, spool, objects):
    await _seed()
    data = _archive("prefix", "1.0.0", payload_size=11 * MIB) + _archive("prefix", "2.0.0") + END

    resp = await _post(client, "prefix", _Body(data, spool, chunk=MIB))

    assert (resp.status_code, resp.json()["filename"]) == (201, _name("2.0.0"))
    packages = [f for f in _files_under(objects) if ".conda" in f]
    assert packages == [f"ch/linux-64/{_name('2.0.0')}"]


async def test_prefix_part_headers_name_and_verify_the_file(app, client, spool, objects):
    await _seed()
    blob = make_archive("1.0.0", payload_size=64)

    async def _send(digest: str):
        extra = f"X-File-Name: {_name('1.0.0')}\r\nX-File-SHA256: {digest}\r\n"
        data = _part("file", blob, "ignored.bin", extra=extra) + END
        return await _post(client, "prefix", _Body(data, spool))

    wrong = await _send("0" * 64)
    assert wrong.status_code == 422
    assert _files_under(objects) == []
    right = await _send(hashlib.sha256(blob).hexdigest())
    assert (right.status_code, right.json()["filename"]) == (201, _name("1.0.0"))


@both_routes
async def test_request_without_a_file(app, client, spool, objects, route):
    await _seed()
    field = ROUTES[route][1]

    resp = await _post(client, route, _Body(_part("other", b"1") + END, spool))

    assert resp.status_code == 422
    missing = {"type": "missing", "loc": ["body", field], "msg": "Field required", "input": None}
    assert resp.json() == {"detail": [missing]}


@both_routes
async def test_openapi_documents_the_multipart_body(app, route):
    path, field = ROUTES[route]
    operation = app.openapi()["paths"][path.partition("?")[0].format("{name}")]["post"]

    assert operation["requestBody"]["required"] is True
    schema = operation["requestBody"]["content"]["multipart/form-data"]["schema"]
    if "$ref" in schema:
        schema = app.openapi()["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    assert schema["required"] == [field]
    file = schema["properties"][field]
    assert file.get("items", file)["contentMediaType"] == "application/octet-stream"
