"""``last_used_at`` of an API token: when it is written, and what that may cost.

The database is a file, as the recording needs a connection of its own. Where
two things have to overlap, events hold one of them until the other is there.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import create_async_engine
from structlog.testing import CapturingLogger

from conda_server import db, token_use
from conda_server.auth import current_user, hash_token
from conda_server.db import (
    Base,
    SessionDep,
    configure_engine,
    dispose_engine,
    get_engine,
    get_sessionmaker,
)
from conda_server.models import ApiKey, User
from tests.conftest import make_session_cookie

TOKEN = "cs_test-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


@pytest_asyncio.fixture
async def path(app, tmp_path):
    """Put ``app`` on a database file, with one user and one unused token."""
    path = tmp_path / "db.sqlite"
    await _use_engine(configure_engine(f"sqlite+aiosqlite:///{path}"))
    async with get_engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with get_sessionmaker()() as session:
        user = User(subject="u1", username="u", role="user")
        user.api_keys.append(ApiKey(key_hash=hash_token(TOKEN)))
        session.add(user)
        await session.commit()
    yield path
    await token_use.stop_recording()


async def _use_engine(engine) -> None:
    """Make ``engine`` the server's, in place of the one it has now."""
    await dispose_engine()
    db._engine = engine


@contextlib.contextmanager
def _statements():
    """Collect ``(statement, rows changed)`` of everything the engine runs."""
    seen: list[tuple[str, int]] = []

    def after(_conn, cursor, statement, *_):
        seen.append((statement, cursor.rowcount))

    engine = get_engine().sync_engine
    event.listen(engine, "after_cursor_execute", after)
    try:
        yield seen
    finally:
        event.remove(engine, "after_cursor_execute", after)


def _updates(seen) -> list[int]:
    return [rows for statement, rows in seen if statement.startswith("UPDATE api_keys")]


async def _settle() -> None:
    """Wait until everything noted so far is recorded or given up."""
    if token_use._recorder is not None:
        await token_use._recorder


async def _last_used() -> datetime | None:
    async with get_sessionmaker()() as session:
        value = (await session.execute(select(ApiKey.last_used_at))).scalar_one()
    return value and value.replace(tzinfo=UTC)


async def _set(**values) -> None:
    async with get_sessionmaker()() as session:
        key = (await session.execute(select(ApiKey))).scalar_one()
        for name, value in values.items():
            setattr(key, name, value)
        await session.commit()


@pytest.fixture
def log(monkeypatch) -> CapturingLogger:
    log = CapturingLogger()
    monkeypatch.setattr(token_use, "log", log)
    return log


@pytest.fixture
def gate(monkeypatch):
    """Hold the update back: ``reached`` when it is about to run, ``open`` to let it."""
    gate = SimpleNamespace(reached=asyncio.Event(), open=asyncio.Event())
    record = token_use._record

    async def gated(*args):
        gate.reached.set()
        await gate.open.wait()
        await record(*args)

    monkeypatch.setattr(token_use, "_record", gated)
    return gate


@contextlib.asynccontextmanager
async def _writing_route():
    """A client for a route that adds a user, and stops before and after that."""
    app = FastAPI()
    at = SimpleNamespace(
        signed_in=asyncio.Event(), write=asyncio.Event(), wrote=asyncio.Event(), end=asyncio.Event()
    )

    @app.post("/{outcome}", dependencies=[Depends(current_user)])
    async def write(outcome: str, session: SessionDep) -> None:
        at.signed_in.set()
        await at.write.wait()
        session.add(User(subject="added", role="user"))
        await session.flush()
        at.wrote.set()
        await at.end.wait()
        await (session.commit() if outcome == "commit" else session.rollback())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c, at


def _subjects(path) -> list[str]:
    """The committed users, as another process sees them."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return [s for (s,) in conn.execute("SELECT subject FROM users ORDER BY id")]


async def test_first_use_is_recorded_and_listed(path, client):
    before = datetime.now(UTC)
    assert (await client.get("/api/auth/me", headers=BEARER)).status_code == 200
    await _settle()
    assert before <= await _last_used() <= datetime.now(UTC)

    listed = await client.get("/api/auth/tokens", headers=BEARER)
    assert datetime.fromisoformat(listed.json()[0]["last_used_at"]) == await _last_used()


async def test_a_use_within_the_interval_costs_no_query(path, client):
    recent = datetime.now(UTC) - token_use.INTERVAL + timedelta(seconds=30)
    await _set(last_used_at=recent)
    with _statements() as seen:
        assert (await client.get("/api/auth/me", headers=BEARER)).status_code == 200
        await _settle()
    assert [s.split()[0] for s, _ in seen] == ["SELECT", "SELECT"]  # the key, its user
    assert await _last_used() == recent


async def test_a_use_after_the_interval_is_recorded(path, client):
    before = datetime.now(UTC)
    await _set(last_used_at=before - token_use.INTERVAL)
    await client.get("/api/auth/me", headers=BEARER)
    await _settle()
    assert await _last_used() >= before


async def test_concurrent_requests_update_once(path, client, gate):
    with _statements() as seen:
        # Every request is answered while the first one's update is held back.
        responses = await asyncio.gather(
            *(client.get("/api/auth/me", headers=BEARER) for _ in range(20))
        )
        assert {r.status_code for r in responses} == {200}
        await gate.reached.wait()
        assert await _last_used() is None
        gate.open.set()
        await _settle()
    assert _updates(seen) == [1]


async def test_only_one_of_several_processes_updates(path):
    """Each process found the token unused, and gets to its update."""
    now = datetime.now(UTC)
    with _statements() as seen:
        await asyncio.gather(*(token_use._record(1, now + timedelta(seconds=n)) for n in range(5)))
    assert sorted(_updates(seen)) == [0, 0, 0, 0, 1]


@pytest.mark.parametrize("case", ["expired", "unknown", "cookie"])
async def test_no_other_sign_in_is_recorded(path, client, case):
    headers = BEARER
    if case == "expired":
        await _set(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    elif case == "unknown":
        headers = {"Authorization": "Bearer cs_other"}
    else:
        headers = {"Cookie": f"session={make_session_cookie('u1')}"}
    with _statements() as seen:
        response = await client.get("/api/auth/me", headers=headers)
        await _settle()
    assert response.status_code == (200 if case == "cookie" else 401)
    assert _updates(seen) == []
    assert await _last_used() is None


@pytest.mark.parametrize("case", ["locked", "read-only"])
async def test_a_failed_update_is_logged_and_the_request_succeeds(path, client, log, case):
    url = f"sqlite+aiosqlite:///{path}?timeout=0"
    if case == "read-only":
        url = f"sqlite+aiosqlite:///file:{path}?mode=ro&uri=true"
    await _use_engine(configure_engine(url))
    with contextlib.closing(sqlite3.connect(path)) as other:
        if case == "locked":
            other.execute("BEGIN IMMEDIATE")
        assert (await client.get("/api/auth/me", headers=BEARER)).status_code == 200
        await _settle()
    (entry,) = log.calls
    assert entry.args == ("token_use.not_recorded",)
    assert ("locked" if case == "locked" else "readonly") in entry.kwargs["error"]
    assert TOKEN not in str(entry) and hash_token(TOKEN) not in str(entry)

    # The next use tries again.
    await _use_engine(configure_engine(f"sqlite+aiosqlite:///{path}"))
    await client.get("/api/auth/me", headers=BEARER)
    await _settle()
    assert await _last_used() is not None


async def test_a_request_is_answered_while_the_update_hangs(path, client, gate, log, monkeypatch):
    assert (await client.get("/api/auth/me", headers=BEARER)).status_code == 200
    await gate.reached.wait()
    assert not token_use._recorder.done()

    # And the update is given up in the end.
    await token_use.stop_recording()
    monkeypatch.setattr(token_use, "_TIMEOUT", 0.05)
    await client.get("/api/auth/me", headers=BEARER)
    await _settle()
    (entry,) = log.calls
    assert entry.kwargs["error"] == "TimeoutError()"


async def test_a_rollback_of_the_request_keeps_the_recorded_use(path):
    async with _writing_route() as (client, at):
        request = asyncio.create_task(client.post("/rollback", headers=BEARER))
        await at.signed_in.wait()
        await _settle()
        used = await _last_used()
        assert used is not None
        at.write.set()
        at.end.set()
        assert (await request).status_code == 200
    assert await _last_used() == used
    assert _subjects(path) == ["u1"]


@pytest.mark.parametrize("outcome", ["commit", "rollback"])
async def test_the_update_leaves_a_writing_request_alone(path, gate, outcome):
    """The request holds SQLite's write lock when the update asks for it."""
    loop = asyncio.get_running_loop()
    asked = asyncio.Event()

    def before(_conn, _cursor, statement, *_):
        if statement.startswith("UPDATE api_keys"):
            loop.call_soon(asked.set)

    event.listen(get_engine().sync_engine, "before_cursor_execute", before)
    async with _writing_route() as (client, at):
        request = asyncio.create_task(client.post(f"/{outcome}", headers=BEARER))
        at.write.set()
        await at.wrote.wait()
        gate.open.set()
        await asked.wait()
        assert _subjects(path) == ["u1"]
        assert not token_use._recorder.done()
        at.end.set()
        assert (await request).status_code == 200
    await _settle()
    assert _subjects(path) == (["u1", "added"] if outcome == "commit" else ["u1"])
    assert await _last_used() is not None


async def test_a_request_holding_the_last_connection_finishes(path, gate):
    await _use_engine(
        create_async_engine(f"sqlite+aiosqlite:///{path}", pool_size=1, max_overflow=0)
    )
    gate.open.set()
    async with _writing_route() as (client, at), asyncio.timeout(5):
        request = asyncio.create_task(client.post("/commit", headers=BEARER))
        await at.signed_in.wait()
        await gate.reached.wait()
        at.write.set()
        at.end.set()
        assert (await request).status_code == 200
        assert _subjects(path) == ["u1", "added"]
        await _settle()
    assert await _last_used() is not None


async def test_shutdown_ends_an_update_in_progress(path, app, client, gate):
    unhandled: list[dict] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: unhandled.append(context))
    async with asyncio.timeout(5):
        async with app.router.lifespan_context(app):
            await client.get("/api/auth/me", headers=BEARER)
            await gate.reached.wait()
    assert token_use._recorder.cancelled()
    assert db._engine is None  # not opened again by the update
    token_use._recorder = None
    assert unhandled == []


async def test_a_shared_in_memory_connection_is_left_alone(app, client):
    async with get_sessionmaker()() as session:
        session.add(User(id=1, subject="u1", role="user"))
        await session.flush()
        session.add(ApiKey(user_id=1, key_hash=hash_token(TOKEN)))
        await session.commit()
    with _statements() as seen:
        assert (await client.get("/api/auth/me", headers=BEARER)).status_code == 200
        await _settle()
    assert _updates(seen) == []
