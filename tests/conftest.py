from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event

os.environ.setdefault("CONDA_SERVER_DATABASE__URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("CONDA_SERVER_STORAGE__BACKEND", "local")
os.environ.setdefault("CONDA_SERVER_STORAGE__URL", "./data-test")
os.environ.setdefault("CONDA_SERVER_AUTH__SESSION_SECRET", "test-secret-not-for-production-use")
os.environ.setdefault("CONDA_SERVER_AUTH__SESSION_HTTPS_ONLY", "false")


@pytest_asyncio.fixture
async def app():
    from conda_server import mirror, publish
    from conda_server.app import create_app
    from conda_server.config import reset_settings
    from conda_server.db import Base, configure_engine, dispose_engine
    from conda_server.issue_report.reporter import reporter
    from conda_server.storage import reset_storage

    reset_settings()
    reset_storage()
    # The channels of every test have the same ids.
    mirror._failed_refreshes.clear()
    publish._PROCESS_LOCKS.clear()
    # Its queue stays bound to the event loop of the test that last ran its worker.
    reporter.reset()
    # Each test gets a fresh in-memory SQLite engine so schema state doesn't leak.
    engine = configure_engine("sqlite+aiosqlite:///:memory:")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    app = create_app()
    try:
        yield app
    finally:
        await dispose_engine()


@pytest_asyncio.fixture
async def client(app) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest_asyncio.fixture
async def file_database(app, tmp_path):
    """A SQLite file instead of the shared in-memory database.

    The in-memory engine hands every session the same connection, so one
    session sees another's uncommitted rows and the race a lock exists
    for cannot happen. A file gives each session its own connection, as
    a deployment has.
    """
    from conda_server.db import Base, configure_engine, dispose_engine

    await dispose_engine()
    engine = configure_engine(f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}")

    @event.listens_for(engine.sync_engine, "connect")
    def _no_fsync(connection, _record):
        # The file is thrown away; waiting for the disk only slows tests.
        connection.execute("PRAGMA synchronous=OFF")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield
    finally:
        await dispose_engine()


@pytest.fixture
def local_storage(tmp_path):
    from conda_server import storage as storage_module
    from conda_server.config import StorageSettings
    from conda_server.storage import build_storage

    storage = build_storage(StorageSettings(backend="local", url=str(tmp_path / "objects")))
    storage_module.set_storage(storage)
    try:
        yield storage
    finally:
        storage_module.reset_storage()


class LocalServer:
    """HTTP server on 127.0.0.1 that records the paths it is asked for."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.redirects: dict[str, str] = {}
        self.requests: list[str] = []
        # Seconds between the bytes of a body.
        self.pause = 0.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.requests.append(self.path)
                body = outer.objects.get(self.path, b"")
                if self.path in outer.redirects:
                    self.send_response(302)
                    self.send_header("Location", outer.redirects[self.path])
                else:
                    self.send_response(200 if self.path in outer.objects else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command == "GET":
                    with suppress(ConnectionError):
                        for part in (body,) if not outer.pause else map(bytes, zip(body)):
                            self.wfile.write(part)
                            time.sleep(outer.pause)

            do_HEAD = do_GET

            def log_message(self, *args: object) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_port
        threading.Thread(target=self._httpd.serve_forever, args=(0.01,), daemon=True).start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def local_server():
    server = LocalServer()
    yield server
    server.close()


@pytest.fixture
def allow(app, monkeypatch):
    """Let users' upstreams lead to these hosts and networks."""
    from conda_server.config import UpstreamSettings, get_settings

    def _allow(*entries: str) -> None:
        checked = UpstreamSettings(allowed_internal=list(entries))
        monkeypatch.setattr(get_settings(), "upstream", checked)

    return _allow


@pytest.fixture
def preview_patches(monkeypatch):
    """Makes patched limits and names hold in the process of a preview, too.

    They are read when it starts. See ``tests/preview_launcher.py``.
    """
    from conda_server import import_preview, upstream_limits

    patches: dict = {"names": None, "connected": None}
    environment = import_preview._environment

    def _with_patches(directory: str) -> dict[str, str]:
        limits = {
            name: value
            for name, value in vars(upstream_limits).items()
            if name.isupper() and isinstance(value, int | float)
        }
        text = json.dumps({**patches, "limits": limits})
        return environment(directory) | {"TEST_PREVIEW_PATCHES": text}

    launcher = str(Path(__file__).with_name("preview_launcher.py"))
    monkeypatch.setattr(import_preview, "_COMMAND", (sys.executable, "-P", launcher))
    monkeypatch.setattr(import_preview, "_environment", _with_patches)
    return patches


@pytest.fixture(autouse=True)
def _silence_warnings():
    import warnings

    warnings.filterwarnings("ignore", category=DeprecationWarning)


def make_session_cookie(subject: str) -> str:
    """Build a Starlette-compatible session cookie for the given OIDC subject.

    Mirrors SessionMiddleware's encoding (base64 JSON signed with itsdangerous)
    so tests can act as a logged-in user without driving the OIDC flow.
    """
    import base64
    import json

    from itsdangerous import TimestampSigner

    from conda_server.config import get_settings

    signer = TimestampSigner(get_settings().auth.session_secret)
    payload = base64.b64encode(json.dumps({"sub": subject}).encode()).decode()
    return signer.sign(payload).decode()
