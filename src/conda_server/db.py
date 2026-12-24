from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import Depends
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from conda_server.config import DatabaseSettings, get_settings


class Base(DeclarativeBase):
    pass


_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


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
    global _engine, _sessionmaker
    _engine = _build_engine(DatabaseSettings(url=url))
    _sessionmaker = None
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


async def dispose_engine() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]
