"""Publishing on the observed current version on the server metadata backends.

Scenarios: ``StalePublishDoesNotHideNewerVersion`` and ``StaleCopyRollbackDeleteRetry`` on
PostgreSQL and MongoDB, plus retry exhaustion when the current version moves before every attempt and ``ConcurrentCreateBothSucceed``; the SQLite leg is in ``tests/unit/test_boundary_hardening.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from tests.integration._mongo import mongo_database
from tests.integration._postgres import migrated_database
from tests.publish_contract import (
    CREATE_OPERATIONS,
    PUBLISH_OPERATIONS,
    check_concurrent_create_lands_as_next_version,
    check_create_race_with_expected_version_raises_destination_exists,
    check_current_version_moved_before_every_attempt_exhausts,
    check_expected_version_ahead_of_the_read_conflicts,
    check_expected_version_publish_after_move_conflicts,
    check_publish_after_displacing_move_lands_on_the_path_owner,
    check_rollback_to_tombstone_after_move_conflicts,
    check_stale_publish_does_not_hide_newer_version,
    check_write_after_move_lands_at_named_path,
    check_write_after_move_onto_new_owner,
)

from vfs.config import VFSConfig
from vfs.vfs import VFS


@pytest_asyncio.fixture(params=["postgres", "mongo"])
async def backend_vfs(request, tmp_path) -> AsyncIterator[VFS]:
    provision = migrated_database if request.param == "postgres" else mongo_database
    async with provision("observed_current") as uri:
        vfs = VFS(
            VFSConfig(
                metadata_store_uri=uri,
                blob_store_uri=f"file://{tmp_path / 'blobs'}/",
                otel_enabled=False,
            )
        )
        await vfs.initialize()
        try:
            yield vfs
        finally:
            await vfs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", PUBLISH_OPERATIONS)
async def test_stale_publish_does_not_hide_newer_version(backend_vfs, operation):
    await check_stale_publish_does_not_hide_newer_version(
        backend_vfs, operation=operation, namespace_name=f"stale-{operation}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", PUBLISH_OPERATIONS)
async def test_current_version_moved_before_every_attempt_exhausts(backend_vfs, operation):
    await check_current_version_moved_before_every_attempt_exhausts(
        backend_vfs, operation=operation, namespace_name=f"moved-{operation}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", CREATE_OPERATIONS)
async def test_concurrent_create_lands_as_next_version(backend_vfs, operation):
    await check_concurrent_create_lands_as_next_version(
        backend_vfs, operation=operation, namespace_name=f"create-{operation}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", CREATE_OPERATIONS)
async def test_create_race_with_expected_version_raises_destination_exists(backend_vfs, operation):
    await check_create_race_with_expected_version_raises_destination_exists(
        backend_vfs, operation=operation, namespace_name=f"create-cas-{operation}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", PUBLISH_OPERATIONS)
async def test_publish_after_displacing_move_lands_on_the_path_owner(backend_vfs, operation):
    await check_publish_after_displacing_move_lands_on_the_path_owner(
        backend_vfs, operation=operation, namespace_name=f"displaced-{operation}"
    )


@pytest.mark.asyncio
async def test_write_after_move_lands_at_named_path(backend_vfs):
    await check_write_after_move_lands_at_named_path(backend_vfs, namespace_name="moved-away")


@pytest.mark.asyncio
async def test_write_after_move_onto_new_owner(backend_vfs):
    await check_write_after_move_onto_new_owner(backend_vfs, namespace_name="new-owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", CREATE_OPERATIONS)
async def test_expected_version_ahead_of_the_read_conflicts(backend_vfs, operation):
    await check_expected_version_ahead_of_the_read_conflicts(
        backend_vfs, operation=operation, namespace_name=f"cas-ahead-{operation}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", CREATE_OPERATIONS)
async def test_expected_version_publish_after_move_conflicts(backend_vfs, operation):
    await check_expected_version_publish_after_move_conflicts(
        backend_vfs, operation=operation, namespace_name=f"cas-moved-{operation}"
    )


@pytest.mark.asyncio
async def test_rollback_to_tombstone_after_move_conflicts(backend_vfs):
    await check_rollback_to_tombstone_after_move_conflicts(backend_vfs, namespace_name="tombstone-moved")
