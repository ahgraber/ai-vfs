"""PostgreSQL provisioning shared by the integration suites.

``PostgresMetadataStore.initialize()`` refuses a database that is not at the Alembic head, so a
test database is brought to head the way an operator would: ``alembic upgrade head``.  Running
the real migrations also gives the tests the PostgreSQL-only indexes (trigram, ``tsvector``,
``COLLATE "C"`` path) that ``metadata.create_all`` cannot express.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import importlib.util
import os
from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy.engine import make_url

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: ``CREATE DATABASE`` options for a non-C collation that orders ``_x`` before ``a`` before
#: ``B``.  The test image's default collation (musl ``en_US.utf8``) already compares bytes,
#: so a byte-order check passes there even without ``COLLATE "C"``.
ICU_COLLATION = "TEMPLATE template0 LOCALE_PROVIDER icu ICU_LOCALE 'en-US' LOCALE 'C'"


def _upgrade_to_head(dsn: str) -> None:
    url = make_url(dsn).set(drivername="postgresql+asyncpg")
    config = Config(str(_REPO_ROOT / "alembic.ini"))
    # ``%`` is ConfigParser interpolation syntax; a password may contain it.
    config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    command.upgrade(config, "head")


async def migrate_to_head(dsn: str) -> None:
    """Run ``alembic upgrade head`` against ``dsn`` from inside a running event loop.

    The Alembic environment starts its own event loop for async drivers, so it runs on a
    worker thread rather than nested in the caller's loop.
    """
    await asyncio.to_thread(_upgrade_to_head, dsn)


@asynccontextmanager
async def migrated_database(suite: str, *, migrate: bool = True, create_options: str = "") -> AsyncIterator[str]:
    """Create ``aivfs_<suite>_<worker>``, migrate it to head, yield a ``postgresql://`` DSN, drop it.

    With ``migrate=False`` the database is yielded empty.  ``create_options`` is appended to
    ``CREATE DATABASE``, for example to give the database a non-C collation.

    Skips the calling test when ``asyncpg`` or the server is unavailable; once the server is
    reachable, a migration failure is a test failure.
    """
    base_dsn = os.environ.get("AIVFS_TEST_POSTGRES_DSN")
    if importlib.util.find_spec("asyncpg") is None or not base_dsn:
        pytest.skip("requires asyncpg and AIVFS_TEST_POSTGRES_DSN")
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.ext.asyncio import create_async_engine

    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    database = f"aivfs_{suite}_{worker}"
    base_url = make_url(base_dsn).set(drivername="postgresql+asyncpg")
    maintenance = create_async_engine(base_url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        async with maintenance.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
            await conn.execute(text(f'CREATE DATABASE "{database}" {create_options}'))
    except (SQLAlchemyError, OSError) as exc:
        await maintenance.dispose()
        pytest.skip(f"cannot provision PostgreSQL database {database}: {exc}")
    # The plain ``postgresql://`` form is what ``VFSConfig.metadata_store_uri`` accepts.
    dsn = base_url.set(drivername="postgresql", database=database).render_as_string(hide_password=False)
    try:
        if migrate:
            await migrate_to_head(dsn)
        yield dsn
    finally:
        try:
            async with maintenance.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
        except (SQLAlchemyError, OSError):
            pass  # best-effort teardown; the next run recreates it
        finally:
            await maintenance.dispose()
