from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from conda_server import models  # noqa: F401  (register models on Base.metadata)
from conda_server.config import get_settings
from conda_server.db import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

settings = get_settings()
# The option is read back through configparser, where a bare % (as in a password
# with an encoded @, %40) starts an interpolation: %% stands for a literal one.
config.set_main_option("sqlalchemy.url", settings.database.url.replace("%", "%%"))

target_metadata = Base.metadata

# Any fixed number no other application on the same database uses as a lock.
MIGRATION_LOCK = 0x636F6E6461  # "conda"


def run_migrations_offline() -> None:
    context.configure(
        url=settings.database.url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=settings.database.url.startswith("sqlite"),
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_sync(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=settings.database.url.startswith("sqlite"),
    )
    with context.begin_transaction():
        # Several servers may migrate at the same time, and Alembic takes no
        # lock. The first one migrates; the others wait here, then read the
        # current revision and find nothing left to do. Released at the end
        # of the transaction, also when the process dies.
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK})
        context.run_migrations()


async def run_migrations_online_async() -> None:
    # An engine of its own, not the server's, which enforces foreign keys on
    # SQLite: batch mode drops and recreates a table to alter it, and with
    # enforcement the DROP would delete every row that refers to the table.
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
    )
    async with connectable.connect() as connection:
        await connection.run_sync(_run_sync)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_migrations_online_async())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
