from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Annotated, Any

from fastapi import Depends
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool

from conda_server.config import DatabaseSettings, get_settings


class Base(DeclarativeBase):
    pass


_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None
_readiness_engine: AsyncEngine | None = None
_readiness_key: tuple[AsyncEngine, float] | None = None
_active_probe: tuple[object, asyncio.Task[None]] | None = None
_cancelling_probes: set[asyncio.Task[None]] = set()

MAX_STUCK_PROBES = 4


def _build_engine(settings: DatabaseSettings) -> AsyncEngine:
    kwargs: dict[str, object] = {"echo": settings.echo}
    if settings.url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs["pool_size"] = settings.pool_size
        kwargs["max_overflow"] = settings.max_overflow
    engine = create_async_engine(settings.url, **kwargs)
    if engine.dialect.name == "sqlite":
        event.listen(engine.sync_engine, "connect", _enforce_foreign_keys)
    return engine


def _enforce_foreign_keys(dbapi_connection: Any, _record: object) -> None:
    """Make SQLite apply the ON DELETE rules, which it ignores by default.

    The setting belongs to the connection, so each new one needs it. How
    long to wait for a locked database is left to the driver: 5 seconds,
    or what ``?timeout=`` in the URL says, which a PRAGMA would override.
    The journal mode is left alone too. WAL gains one writing process a
    few milliseconds per commit, but cannot be used on a network file
    system, and a copy of the database file alone could then miss commits.
    """
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def configure_engine(url: str) -> AsyncEngine:
    """Use the database at ``url`` from now on, set up as the server sets it up.

    For callers that don't take the URL from the settings. Dispose of an
    engine already in use first, with :func:`dispose_engine`.
    """
    global _engine, _sessionmaker, _readiness_engine, _readiness_key, _active_probe
    _engine = _build_engine(DatabaseSettings(url=url))
    _sessionmaker = None
    _readiness_engine = None
    _readiness_key = None
    _active_probe = None
    return _engine


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = _build_engine(get_settings().database)
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(get_engine(), expire_on_commit=False)
    return _sessionmaker


def _uses_default_connect(engine: Any) -> bool:
    if not isinstance(engine, AsyncEngine):
        return False
    connect = getattr(engine, "connect", None)
    return getattr(connect, "__func__", None) is AsyncEngine.connect


def _build_readiness_engine(engine: AsyncEngine, timeout: float) -> AsyncEngine:
    """Build an unpooled engine for readiness probes.

    Using ``NullPool`` isolates ``/ready`` from the application's connection
    pool so pool saturation cannot falsely mark a healthy pod unready, and
    bounds driver-level connect and command timeouts to ``timeout``.
    """
    url = engine.url
    driver = engine.dialect.driver
    connect_args: dict[str, object] = {}
    if driver == "aiosqlite":
        url = url.difference_update_query(["timeout"])
        connect_args = {"check_same_thread": False, "timeout": timeout}
    elif driver == "asyncpg":
        url = url.difference_update_query(["timeout", "command_timeout"])
        connect_args = {"timeout": timeout, "command_timeout": timeout}
    kwargs: dict[str, object] = {"poolclass": NullPool}
    if connect_args:
        kwargs["connect_args"] = connect_args
    return create_async_engine(url, **kwargs)


def _get_readiness_engine(engine: AsyncEngine, timeout: float) -> AsyncEngine:
    global _readiness_engine, _readiness_key
    key = (engine, timeout)
    if _readiness_engine is None or _readiness_key != key:
        _readiness_engine = _build_readiness_engine(engine, timeout)
        _readiness_key = key
    return _readiness_engine


async def _run_select_one(engine: Any, timeout: float) -> None:
    target = _get_readiness_engine(engine, timeout) if _uses_default_connect(engine) else engine
    async with target.connect() as conn:
        await conn.execute(text("SELECT 1"))


def _consume_task_result(task: asyncio.Task[None]) -> None:
    _cancelling_probes.discard(task)
    if not task.cancelled():
        with suppress(BaseException):
            task.exception()


async def check_database_ready(timeout: float) -> None:
    """Verify the database responds to ``SELECT 1`` within ``timeout`` seconds.

    Runs on a dedicated unpooled engine so an exhausted application pool does
    not cause false 503s, coalesces concurrent probes, and enforces a hard
    outer deadline with ``asyncio.wait`` so a hung driver close or shielded
    ``__aexit__`` cannot delay the caller past ``timeout``.
    """
    global _active_probe
    loop = asyncio.get_running_loop()
    engine = get_engine()

    stale = {t for t in _cancelling_probes if t.done() or t.get_loop() is not loop}
    _cancelling_probes.difference_update(stale)
    if _active_probe is not None:
        probe_engine, probe_task = _active_probe
        if probe_task.done() or probe_task.get_loop() is not loop or probe_engine is not engine:
            _active_probe = None

    if _active_probe is not None:
        task = _active_probe[1]
    else:
        if len(_cancelling_probes) >= MAX_STUCK_PROBES:
            raise TimeoutError("too many stuck readiness probes")
        task = asyncio.create_task(_run_select_one(engine, timeout))
        task.add_done_callback(_consume_task_result)
        _active_probe = (engine, task)

    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        if _active_probe is not None and _active_probe[1] is task:
            _active_probe = None
        task.cancel()
        # Allow prompt asyncio cancellations to unwind immediately without
        # blocking on hung I/O or a shielded AsyncConnection.__aexit__.
        await asyncio.sleep(0)
        if not task.done():
            _cancelling_probes.add(task)
        raise TimeoutError("database readiness check timed out")

    if _active_probe is not None and _active_probe[1] is task:
        _active_probe = None
    if task.cancelled():
        raise TimeoutError("database readiness check timed out")
    task.result()


async def dispose_engine() -> None:
    global _engine, _sessionmaker, _readiness_engine, _readiness_key, _active_probe
    loop = asyncio.get_running_loop()
    tasks_to_cancel: list[asyncio.Task[None]] = []
    if _active_probe is not None:
        if _active_probe[1].get_loop() is loop and not _active_probe[1].done():
            tasks_to_cancel.append(_active_probe[1])
        _active_probe = None
    for task in list(_cancelling_probes):
        if task.get_loop() is loop and not task.done():
            tasks_to_cancel.append(task)
    _cancelling_probes.clear()
    for task in tasks_to_cancel:
        task.cancel()
    if _readiness_engine is not None:
        await _readiness_engine.dispose()
    _readiness_engine = None
    _readiness_key = None
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]
