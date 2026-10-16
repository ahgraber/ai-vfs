"""How write and copy handle version collisions and failed transactions."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from tests.vfs_world import self_admin

from vfs import vfs as vfs_module
from vfs.errors import RetryableTransactionError, VersionCollisionError


async def _bootstrap(vfs):
    return await self_admin(
        vfs, operations={"read", "write"}, admin_name="write-admin", namespace_name="write-namespace"
    )


@pytest.mark.asyncio
async def test_compare_and_swap_write_does_not_retry_a_collision(vfs_instance, monkeypatch):
    """A write with expected_version re-raises a version collision on the first attempt."""
    namespace, principal = await _bootstrap(vfs_instance)
    await vfs_instance.write("/file.txt", namespace_id=namespace.id, data=b"one", principal_id=principal.id)
    put_version = AsyncMock(side_effect=VersionCollisionError("taken"))
    monkeypatch.setattr(vfs_instance._meta, "put_version", put_version)

    with pytest.raises(VersionCollisionError):
        await vfs_instance.write(
            "/file.txt", namespace_id=namespace.id, data=b"two", principal_id=principal.id, expected_version=1
        )

    assert put_version.await_count == 1


@pytest.mark.asyncio
async def test_compare_and_swap_copy_does_not_retry_a_collision(vfs_instance, monkeypatch):
    """A copy with expected_version re-raises a version collision on the first attempt."""
    namespace, principal = await _bootstrap(vfs_instance)
    await vfs_instance.write("/src.txt", namespace_id=namespace.id, data=b"source", principal_id=principal.id)
    await vfs_instance.write("/dst.txt", namespace_id=namespace.id, data=b"one", principal_id=principal.id)
    put_version = AsyncMock(side_effect=VersionCollisionError("taken"))
    monkeypatch.setattr(vfs_instance._meta, "put_version", put_version)

    with pytest.raises(VersionCollisionError):
        await vfs_instance.copy(
            namespace_id=namespace.id, src="/src.txt", dst="/dst.txt", principal_id=principal.id, expected_version=1
        )

    assert put_version.await_count == 1


@pytest.mark.asyncio
async def test_write_retries_a_collision_then_raises_it(vfs_instance, monkeypatch):
    """A write without expected_version retries a collision up to the budget, then raises it."""
    namespace, principal = await _bootstrap(vfs_instance)
    put_version = AsyncMock(side_effect=VersionCollisionError("taken"))
    monkeypatch.setattr(vfs_instance._meta, "put_version", put_version)

    with pytest.raises(VersionCollisionError):
        await vfs_instance.write("/file.txt", namespace_id=namespace.id, data=b"content", principal_id=principal.id)

    assert put_version.await_count == vfs_module._MAX_PUBLISH_ATTEMPTS


@pytest.mark.asyncio
async def test_write_passes_a_retryable_transaction_error_through(vfs_instance, monkeypatch):
    """MetadataTransactions: a failed transaction during publish is not relabelled as a version race.

    The publish condition turns a ``ConflictError`` into ``VersionCollisionError``; the
    retry signal is a ``ConflictError`` too, and it must reach the caller as itself.
    """
    namespace, principal = await _bootstrap(vfs_instance)
    await vfs_instance.write("/file.txt", namespace_id=namespace.id, data=b"one", principal_id=principal.id)
    put_version = AsyncMock(side_effect=RetryableTransactionError("serialization failure"))
    monkeypatch.setattr(vfs_instance._meta, "put_version", put_version)

    with pytest.raises(RetryableTransactionError):
        await vfs_instance.write("/file.txt", namespace_id=namespace.id, data=b"two", principal_id=principal.id)

    assert await vfs_instance.read("/file.txt", namespace_id=namespace.id, principal_id=principal.id) == b"one"
