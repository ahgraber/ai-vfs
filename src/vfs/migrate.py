"""``ai-vfs-migrate``: upgrade the metadata database to the schema this version of ai-vfs expects.

The command upgrades the database that ``AIFS_METADATA_STORE_URI`` names, the variable
:class:`VFSConfig` reads for ``metadata_store_uri``.  The variable must be set: the command has
no default database and takes no URL argument, so a password never appears in the process list
or shell history.  It supports ``sqlite:///`` and ``postgresql://`` URIs.

Run it before you start a new version of ai-vfs against an existing database, and before the
first start against a new PostgreSQL database.  The PostgreSQL store refuses to start until
the schema is at the expected revision.  The migrations ship inside the package, so the command
needs no ``alembic.ini`` and no source checkout.

On PostgreSQL, migration ``0006`` builds path indexes on the ``files`` table with a plain
``CREATE INDEX``, which blocks writes to ``files`` until the build finishes.  On a large
database, run that upgrade in a maintenance window.

The command exits 0 when the upgrade succeeds or the database is already current.  It exits 1,
without changing the schema, when:

- ``AIFS_METADATA_STORE_URI`` is not set, or names an unsupported backend.
- ``AIFS_METADATA_STORE_URI`` is a ``mongodb://`` URI, which has no schema migrations.
- The database holds ai-vfs tables but no Alembic version record, so its revision is unknown.
  The error message describes how to verify the schema and stamp the revision by hand.

Any other failure, such as a connection error or a failed migration, ends with a traceback and
exit status 1.  Invalid command-line arguments exit with status 2.

Examples:
    ```bash
    AIFS_METADATA_STORE_URI=postgresql://user:pw@host/db ai-vfs-migrate
    ```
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

from vfs._uris import MONGO_SCHEMES, POSTGRES_SCHEMES, SQLITE_PREFIX, scheme
from vfs.stores.schema import metadata

_SCRIPT_LOCATION = "vfs:migrations"

_URI_VARIABLE = "AIFS_METADATA_STORE_URI"


class _MigrateError(Exception):
    """A condition that stops the migration before any schema change."""


def _database_url(store_uri: str) -> URL:
    """Translate a metadata store URI into the async driver URL the store itself would use.

    Raises:
        _MigrateError: the URI names the MongoDB backend, which has no migrations, or an unsupported backend.
    """
    if store_uri.startswith(SQLITE_PREFIX):
        return make_url(f"sqlite+aiosqlite:///{store_uri[len(SQLITE_PREFIX) :]}")
    if scheme(store_uri) in POSTGRES_SCHEMES:
        return make_url(store_uri).set(drivername="postgresql+asyncpg")
    if scheme(store_uri) in MONGO_SCHEMES:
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

    Raises:
        _MigrateError: the backend has no migrations, or the database holds store tables but no Alembic version
            record.  The schema is unchanged.
    """
    url = _database_url(store_uri)
    if asyncio.run(_unversioned_tables(url)):
        raise _MigrateError(
            "the database holds ai-vfs tables but no Alembic version record, so its revision is unknown. "
            "If the schema matches revision 0002_search_text_artifacts, verify it, including the PostgreSQL "
            "pg_trgm extension and trigram index, and repair any difference; then, from a source checkout, run "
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
