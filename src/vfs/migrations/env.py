"""Alembic environment for the ai-vfs SQL metadata schema.

Targets both SQLite (aiosqlite at runtime; pysqlite for migrations) and PostgreSQL.
The shared Core schema in :mod:`vfs.stores.schema` is the autogenerate target, so the
JSON columns carry their JSONB-on-PostgreSQL variant into generated migrations.

The scripts ship inside the package (``vfs:migrations``).  Operators run ``ai-vfs-migrate``
(:mod:`vfs.migrate`), which passes the database URL as the ``database_url`` config attribute.
Developers running ``alembic`` from a checkout set the URL via the ``ALEMBIC_DB_URL``
environment variable or ``sqlalchemy.url`` in ``alembic.ini``.  A synchronous driver URL runs on a synchronous engine; an async driver
URL (``postgresql+asyncpg://``, the only PostgreSQL driver the ``postgres`` extra installs, or
``sqlite+aiosqlite://``) runs on an async engine, so no extra sync driver is needed to migrate.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig
import os

from alembic import context
from sqlalchemy import Connection, create_engine, pool
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from vfs.stores.schema import metadata as target_metadata

config = context.config

if config.config_file_name is not None:
    # Keep loggers that already exist: a process that migrates in-process must not lose the
    # library's own logging for the rest of its life.
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def _database_url() -> str:
    # ``ai-vfs-migrate`` passes its URL as an attribute; it wins so a stray ``ALEMBIC_DB_URL``
    # cannot point the command at a database other than the one the store opens.
    return (
        config.attributes.get("database_url")
        or os.environ.get("ALEMBIC_DB_URL")
        or config.get_main_option("sqlalchemy.url")
    )


def run_migrations_offline() -> None:
    """Emit migration SQL without a live connection (``alembic upgrade --sql``)."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def _run_migrations_async(url: str) -> None:
    engine = create_async_engine(url, poolclass=pool.NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run_migrations)
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    """Run migrations against a live database connection."""
    url = _database_url()
    if make_url(url).get_dialect().is_async:
        asyncio.run(_run_migrations_async(url))
        return
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        _run_migrations(connection)
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
