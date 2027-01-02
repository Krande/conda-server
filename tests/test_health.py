from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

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
