from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from conda_server import db
from conda_server.api import health as health_api
from conda_server.issue_report.reporter import reporter

DEPLOYMENT_TEMPLATE = (
    Path(__file__).resolve().parents[1] / "deploy/helm/conda-server/templates/deployment.yaml"
)


@pytest.mark.asyncio
async def test_health(client):
    response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert "version" in body


@pytest.mark.asyncio
async def test_ready(client):
    response = await client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


@pytest.mark.asyncio
async def test_ready_returns_503_with_broken_engine(client, monkeypatch):
    broken = create_async_engine("sqlite+aiosqlite:////nonexistent-dir-conda-server/db.sqlite")
    monkeypatch.setattr(db, "_engine", broken)
    try:
        response = await client.get("/ready")
        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "not ready"
        assert "nonexistent-dir-conda-server" not in response.text
        assert reporter._queue is None or reporter._queue.empty()

        # Liveness remains dependency-free even when the database is unreachable.
        live = await client.get("/health")
        assert live.status_code == 200
        assert live.json()["status"] == "ok"
    finally:
        await broken.dispose()


@pytest.mark.asyncio
async def test_ready_returns_503_when_query_fails(client, monkeypatch):
    class FailingConn:
        async def execute(self, stmt):
            raise OperationalError("SELECT 1", {}, RuntimeError("connection dropped"))

    class FailingEngine:
        @asynccontextmanager
        async def connect(self):
            yield FailingConn()

    monkeypatch.setattr(db, "_engine", FailingEngine())

    response = await client.get("/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "not ready"
    assert "connection dropped" not in response.text
    assert reporter._queue is None or reporter._queue.empty()

    live = await client.get("/health")
    assert live.status_code == 200


@pytest.mark.asyncio
async def test_ready_returns_503_on_timeout(client, monkeypatch):
    cancelled = asyncio.Event()

    class HangingEngine:
        @asynccontextmanager
        async def connect(self):
            try:
                await asyncio.Event().wait()
                yield None
            except asyncio.CancelledError:
                cancelled.set()
                raise

    monkeypatch.setattr(db, "_engine", HangingEngine())
    monkeypatch.setattr(health_api, "READY_TIMEOUT_SECONDS", 0.05, raising=False)

    response = await asyncio.wait_for(client.get("/ready"), timeout=1.0)
    assert response.status_code == 503
    assert response.json()["status"] == "not ready"
    assert cancelled.is_set()

    live = await client.get("/health")
    assert live.status_code == 200


@pytest.mark.asyncio
async def test_ready_releases_connection_on_query_timeout(client, monkeypatch):
    released = False

    class HangingConn:
        async def execute(self, stmt):
            await asyncio.Event().wait()

    class TrackingEngine:
        @asynccontextmanager
        async def connect(self):
            nonlocal released
            try:
                yield HangingConn()
            finally:
                released = True

    monkeypatch.setattr(db, "_engine", TrackingEngine())
    monkeypatch.setattr(health_api, "READY_TIMEOUT_SECONDS", 0.05)

    response = await asyncio.wait_for(client.get("/ready"), timeout=1.0)
    assert response.status_code == 503
    assert response.json()["status"] == "not ready"
    assert released


@pytest.mark.asyncio
async def test_ready_recovers_when_database_returns(client, monkeypatch):
    real_engine = db.get_engine()
    should_fail = True

    class FlakyEngine:
        @asynccontextmanager
        async def connect(self):
            if should_fail:
                raise OperationalError("SELECT 1", {}, RuntimeError("db restarting"))
            async with real_engine.connect() as conn:
                yield conn

    monkeypatch.setattr(db, "_engine", FlakyEngine())

    down = await client.get("/ready")
    assert down.status_code == 503

    should_fail = False
    up = await client.get("/ready")
    assert up.status_code == 200
    assert up.json() == {"status": "ready"}


@pytest.mark.asyncio
async def test_health_does_not_touch_database(client, monkeypatch):
    def _fail():
        raise AssertionError("/health must not touch the database")

    monkeypatch.setattr(db, "get_engine", _fail)
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_helm_deployment_probes_use_ready_and_health():
    text = DEPLOYMENT_TEMPLATE.read_text()
    readiness = re.search(r"readinessProbe:\s*\n\s*httpGet:\s*\{\s*path:\s*(\S+?),", text)
    liveness = re.search(r"livenessProbe:\s*\n\s*httpGet:\s*\{\s*path:\s*(\S+?),", text)
    assert readiness is not None and readiness.group(1) == "/ready"
    assert liveness is not None and liveness.group(1) == "/health"


@pytest.mark.asyncio
async def test_ready_returns_503_within_timeout_when_close_hangs(client, monkeypatch):
    """A shielded close() (as in SQLAlchemy's AsyncConnection.__aexit__) must not delay /ready."""
    release_close = asyncio.Event()

    class ShieldedHungCloseConn:
        async def execute(self, stmt):
            await asyncio.Event().wait()

        async def close(self):
            await release_close.wait()

    class ShieldedConnCM:
        def __init__(self):
            self._conn = ShieldedHungCloseConn()

        async def __aenter__(self):
            return self._conn

        async def __aexit__(self, *args):
            task = asyncio.create_task(self._conn.close())
            await asyncio.shield(task)

    class ShieldedEngine:
        def connect(self):
            return ShieldedConnCM()

    monkeypatch.setattr(db, "_engine", ShieldedEngine())
    monkeypatch.setattr(health_api, "READY_TIMEOUT_SECONDS", 0.05)

    try:
        t0 = time.monotonic()
        response = await asyncio.wait_for(client.get("/ready"), timeout=0.6)
        elapsed = time.monotonic() - t0
        assert response.status_code == 503
        assert response.json()["status"] == "not ready"
        assert elapsed < 0.5
    finally:
        release_close.set()
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_ready_returns_503_within_timeout_on_locked_sqlite(client, tmp_path, monkeypatch):
    """A SQLite DB locked with an exclusive lock and large ?timeout= must still fail within /ready's deadline."""
    db_path = tmp_path / "locked.sqlite"
    blocker = sqlite3.connect(db_path)
    blocker.execute("CREATE TABLE t (x INT)")
    blocker.commit()
    blocker.execute("BEGIN EXCLUSIVE")

    await db.dispose_engine()
    db.configure_engine(f"sqlite+aiosqlite:///{db_path}?timeout=30")
    monkeypatch.setattr(health_api, "READY_TIMEOUT_SECONDS", 0.15)

    try:
        t0 = time.monotonic()
        response = await asyncio.wait_for(client.get("/ready"), timeout=1.5)
        elapsed = time.monotonic() - t0
        assert response.status_code == 503
        assert response.json()["status"] == "not ready"
        assert elapsed < 1.0
    finally:
        blocker.rollback()
        blocker.close()

    # Once the lock is released, /ready recovers.
    recovered = await client.get("/ready")
    assert recovered.status_code == 200
    assert recovered.json() == {"status": "ready"}


@pytest.mark.asyncio
async def test_ready_returns_503_within_timeout_on_hung_postgres_socket(client, monkeypatch):
    """A hung TCP endpoint (accepts without replying) must answer 503 within /ready's timeout."""
    stop = asyncio.Event()

    async def silent_server(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await stop.wait()
        finally:
            writer.close()

    server = await asyncio.start_server(silent_server, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    await db.dispose_engine()
    db.configure_engine(f"postgresql+asyncpg://user:pass@127.0.0.1:{port}/db")
    monkeypatch.setattr(health_api, "READY_TIMEOUT_SECONDS", 0.15)

    try:
        t0 = time.monotonic()
        response = await asyncio.wait_for(client.get("/ready"), timeout=1.5)
        elapsed = time.monotonic() - t0
        assert response.status_code == 503
        assert response.json()["status"] == "not ready"
        assert elapsed < 1.0

        live = await client.get("/health")
        assert live.status_code == 200
    finally:
        stop.set()
        await db.dispose_engine()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_ready_stays_200_when_all_15_pool_connections_are_busy(client, tmp_path, monkeypatch):
    """Exhausting the 15-connection application pool must not make /ready report not ready."""
    db_path = tmp_path / "busy.sqlite"
    pooled = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        poolclass=AsyncAdaptedQueuePool,
        pool_size=5,
        max_overflow=10,
        pool_timeout=0.1,
    )
    monkeypatch.setattr(db, "_engine", pooled)
    monkeypatch.setattr(health_api, "READY_TIMEOUT_SECONDS", 0.2)

    try:
        async with AsyncExitStack() as stack:
            for _ in range(15):
                await stack.enter_async_context(pooled.connect())

            # Confirm the application pool itself is completely saturated.
            with pytest.raises(SATimeoutError):
                async with pooled.connect():
                    pass

            # Three consecutive readiness probes must all succeed.
            for _ in range(3):
                resp = await client.get("/ready")
                assert resp.status_code == 200
                assert resp.json() == {"status": "ready"}
    finally:
        await db.dispose_engine()
        await pooled.dispose()


@pytest.mark.asyncio
async def test_ready_stays_200_when_all_15_postgres_connections_are_busy(client, monkeypatch):
    """Same busy-pool guarantee against a real Postgres instance when configured."""
    pg_url = os.environ.get("CONDA_SERVER_TEST_POSTGRES_URL")
    if not pg_url:
        pytest.skip("CONDA_SERVER_TEST_POSTGRES_URL not set")

    await db.dispose_engine()
    pooled = create_async_engine(pg_url, pool_size=5, max_overflow=10, pool_timeout=0.2)
    monkeypatch.setattr(db, "_engine", pooled)
    monkeypatch.setattr(health_api, "READY_TIMEOUT_SECONDS", 0.5)

    try:
        async with AsyncExitStack() as stack:
            for _ in range(15):
                await stack.enter_async_context(pooled.connect())

            with pytest.raises(SATimeoutError):
                async with pooled.connect():
                    pass

            for _ in range(3):
                resp = await client.get("/ready")
                assert resp.status_code == 200
                assert resp.json() == {"status": "ready"}
    finally:
        await db.dispose_engine()
        await pooled.dispose()


@pytest.mark.asyncio
async def test_ready_coalesces_concurrent_probes_and_caps_stuck_probes(client, monkeypatch):
    """Concurrent /ready calls share one in-flight probe, and stuck cleanups are bounded."""
    gate = asyncio.Event()
    calls = 0

    class SlowConn:
        async def execute(self, stmt):
            await gate.wait()

    class CountingEngine:
        @asynccontextmanager
        async def connect(self):
            nonlocal calls
            calls += 1
            yield SlowConn()

    monkeypatch.setattr(db, "_engine", CountingEngine())
    monkeypatch.setattr(health_api, "READY_TIMEOUT_SECONDS", 1.0)

    tasks = [asyncio.create_task(client.get("/ready")) for _ in range(5)]
    await asyncio.sleep(0.02)
    gate.set()
    responses = await asyncio.gather(*tasks)
    assert all(r.status_code == 200 for r in responses)
    assert calls == 1

    # Now verify stuck cleanups are capped by MAX_STUCK_PROBES and recover once released.
    release_stuck = asyncio.Event()
    stuck_calls = 0

    class StuckConn:
        async def execute(self, stmt):
            await asyncio.Event().wait()

        async def close(self):
            await release_stuck.wait()

    class StuckCM:
        def __init__(self):
            self._conn = StuckConn()

        async def __aenter__(self):
            return self._conn

        async def __aexit__(self, *args):
            t = asyncio.create_task(self._conn.close())
            await asyncio.shield(t)

    class StuckEngine:
        def connect(self):
            nonlocal stuck_calls
            stuck_calls += 1
            return StuckCM()

    monkeypatch.setattr(db, "_engine", StuckEngine())
    monkeypatch.setattr(health_api, "READY_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(db, "MAX_STUCK_PROBES", 2)

    try:
        # First 2 probes spawn stuck tasks; the 3rd must fail fast without spawning another.
        for _ in range(3):
            resp = await asyncio.wait_for(client.get("/ready"), timeout=0.5)
            assert resp.status_code == 503
        assert stuck_calls == 2
    finally:
        release_stuck.set()
        await asyncio.sleep(0.02)
