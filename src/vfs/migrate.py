"""``ai-vfs-migrate``: upgrade the configured metadata database to the packaged schema head.

The command reads the database from ``AIFS_METADATA_STORE_URI``, the variable the store
itself reads, and requires it to be set: the config default is a local SQLite file, and
silently migrating that file when an operator meant PostgreSQL would hide the mistake until
the store refused to start.  There is no URL argument, so a password never reaches the
process list or shell history.

The migrations ship inside the package (``vfs:migrations``) and run in this process through
Alembic's command API; no ``alembic.ini`` or source checkout is needed.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from alembic import command
from alembic.config import Config
import sqlalchemy as sa
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from vfs.stores.schema import metadata

_SCRIPT_LOCATION = "vfs:migrations"

_URI_VARIABLE = "AIFS_METADATA_STORE_URI"


class _MigrateError(Exception):
    """A condition that stops the migration before any schema change."""


def _database_url(store_uri: str) -> URL:
    """Translate a metadata store URI into the async driver URL the store itself would use."""
    if store_uri.startswith("sqlite:///"):
        return make_url(f"sqlite+aiosqlite:///{store_uri[len('sqlite:///') :]}")
    if store_uri.startswith("postgresql://"):
        return make_url(store_uri).set(drivername="postgresql+asyncpg")
    if store_uri.startswith("mongodb://"):
        raise _MigrateError("the mongodb metadata backend has no schema migrations; nothing to do")
    raise _MigrateError(f"{_URI_VARIABLE} names an unsupported metadata backend: {store_uri.split(':', 1)[0]!r}")


async def _unversioned_tables(url: URL) -> set[str]:
    """Return the store tables present when the database has no Alembic version record."""
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            names = await connection.run_sync(lambda sync_conn: set(sa.inspect(sync_conn).get_table_names()))
    finally:
        await engine.dispose()
    if "alembic_version" in names:
        return set()
    return names & set(metadata.tables)


def _upgrade(store_uri: str) -> None:
    """Upgrade the database behind ``store_uri`` to the packaged head revision.

    Raises :class:`_MigrateError`, without changing the schema, when the backend has no
    migrations or the database holds store tables but no Alembic version record.
    """
    url = _database_url(store_uri)
    if asyncio.run(_unversioned_tables(url)):
        raise _MigrateError(
            "the database holds ai-vfs tables but no Alembic version record, so its revision is unknown. "
            "A database created by a pre-release build usually matches revision 0002_search_text_artifacts. "
            "Verify that its schema, including the PostgreSQL pg_trgm extension and trigram index, matches that "
            "revision and repair any difference; then, from a source checkout, run "
            "`alembic stamp 0002_search_text_artifacts` against it and rerun ai-vfs-migrate"
        )
    config = Config()
    config.set_main_option("script_location", _SCRIPT_LOCATION)
    # Passed as an object, not an ini option: ini interpolation rejects the ``%`` of a
    # URL-encoded password, and env.py prefers this over ``ALEMBIC_DB_URL``.
    config.attributes["database_url"] = url.render_as_string(hide_password=False)
    command.upgrade(config, "head")


def main(argv: list[str] | None = None) -> None:
    """Entry point for the ``ai-vfs-migrate`` console script; exits 0 on success, 1 on failure."""
    argparse.ArgumentParser(
        prog="ai-vfs-migrate",
        description=f"Upgrade the ai-vfs metadata database named by {_URI_VARIABLE} to the packaged schema head.",
    ).parse_args(argv)
    import setproctitle

    setproctitle.setproctitle("ai-vfs: migrate")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s [%(name)s] %(message)s")

    store_uri = os.environ.get(_URI_VARIABLE)
    if not store_uri:
        print(
            f"ai-vfs-migrate: {_URI_VARIABLE} is not set; set it to the metadata database to migrate", file=sys.stderr
        )
        sys.exit(1)
    try:
        _upgrade(store_uri)
    except _MigrateError as exc:
        print(f"ai-vfs-migrate: {exc}", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)
