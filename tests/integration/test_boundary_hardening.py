"""Integration tests: VersionCollisionError translation on Postgres and Mongo adapters.

These tests verify that inserting a duplicate no-CAS version number on real Postgres and Mongo
stores raises VersionCollisionError (not a raw IntegrityError / DuplicateKeyError), as it does
for SQLite in tests/unit/test_boundary_hardening.py.

The SQLite leg is included here for cross-adapter completeness; it requires no Docker.
The Postgres and Mongo legs skip cleanly when their driver or service is unavailable.

Run just the SQLite leg:
    uv run pytest tests/integration/test_boundary_hardening.py -k sqlite -q

Run all legs (requires Docker):
    docker compose -f tests/integration/docker-compose.yaml up -d postgres mongo
    AIVFS_TEST_POSTGRES_DSN=postgresql://aivfs:aivfs@localhost:5432/aivfs \\
    AIVFS_TEST_MONGO_URI=mongodb://localhost:27017/aivfs \\
    uv run pytest tests/integration/test_boundary_hardening.py -q
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from tests.integration._mongo import mongo_database
from tests.integration._postgres import migrated_database
from tests.store_builders import make_version, utc_now
from ulid import ULID

from vfs.errors import VersionCollisionError
from vfs.models import FileMeta, VersionMeta

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def postgres_store():
    async with migrated_database("boundary") as dsn:
        from vfs.stores.postgres_metadata import PostgresMetadataStore

        store = PostgresMetadataStore(dsn)
        await store.initialize()
        try:
            yield store
        finally:
            await store.close()


@pytest_asyncio.fixture
async def mongo_store():
    async with mongo_database("boundary") as uri:
        from vfs.stores.mongo_metadata import MongoMetadataStore

        store = MongoMetadataStore(uri)
        try:
            await store.initialize()
            yield store
        finally:
            await store.close()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def _assert_version_collision_translation(store) -> None:
    """Seed a file at version 1, insert version 2, then attempt to insert
    another version 2 — verifying the store translates the unique-constraint
    violation into VersionCollisionError, not a raw driver exception."""
    file_meta = FileMeta(
        namespace_id="ns",
        path="/a.txt",
        current_version_id="",
        current_version_number=0,
        created_at=utc_now(),
        updated_at=utc_now(),
    )
    await store.put_file(file=file_meta)
    await store.put_version(
        version=make_version("ns", file_id=file_meta.id, num=1, content_hash="h1"), expected_version=None
    )
    await store.put_version(
        version=make_version("ns", file_id=file_meta.id, num=2, content_hash="h2"), expected_version=None
    )

    duplicate = VersionMeta(
        id=str(ULID()),
        file_id=file_meta.id,
        namespace_id="ns",
        version_number=2,
        content_hash="h_dup",
        size=4,
        created_at=utc_now(),
        created_by="racer",
    )
    with pytest.raises(VersionCollisionError):
        await store.put_version(version=duplicate, expected_version=None)


@pytest.mark.asyncio
async def test_version_collision_translation_sqlite(sqlite_store):
    """SQLite: duplicate no-CAS version_number raises VersionCollisionError."""
    await _assert_version_collision_translation(sqlite_store)


@pytest.mark.asyncio
async def test_version_collision_translation_postgres(postgres_store):
    """Postgres: duplicate no-CAS version_number raises VersionCollisionError.

    Requires AIVFS_TEST_POSTGRES_DSN and the ``postgres`` extra.
    """
    await _assert_version_collision_translation(postgres_store)


@pytest.mark.asyncio
async def test_version_collision_translation_mongo(mongo_store):
    """Mongo: duplicate no-CAS version_number raises VersionCollisionError.

    Requires AIVFS_TEST_MONGO_URI and the ``mongo`` extra.
    """
    await _assert_version_collision_translation(mongo_store)
