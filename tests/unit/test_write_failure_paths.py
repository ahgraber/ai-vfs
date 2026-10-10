"""How write and copy handle version collisions, and how write fails when a search provider breaks its contract."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from tests.vfs_world import self_admin

from vfs import vfs as vfs_module
from vfs.errors import NotFoundError, RetryableTransactionError, VersionCollisionError


async def _bootstrap(vfs):
    return await self_admin(vfs, {"read", "write"}, admin_name="write-admin", namespace_name="write-namespace")


@pytest.mark.asyncio
async def test_compare_and_swap_write_does_not_retry_a_collision(vfs_instance, monkeypatch):
    """A write with expected_version re-raises a version collision on the first attempt."""
    namespace, principal = await _bootstrap(vfs_instance)
    await vfs_instance.write(namespace.id, "/file.txt", b"one", principal_id=principal.id)
    put_version = AsyncMock(side_effect=VersionCollisionError("taken"))
    monkeypatch.setattr(vfs_instance._meta, "put_version", put_version)

    with pytest.raises(VersionCollisionError):
        await vfs_instance.write(namespace.id, "/file.txt", b"two", principal_id=principal.id, expected_version=1)

    assert put_version.await_count == 1


@pytest.mark.asyncio
async def test_compare_and_swap_copy_does_not_retry_a_collision(vfs_instance, monkeypatch):
    """A copy with expected_version re-raises a version collision on the first attempt."""
    namespace, principal = await _bootstrap(vfs_instance)
    await vfs_instance.write(namespace.id, "/src.txt", b"source", principal_id=principal.id)
    await vfs_instance.write(namespace.id, "/dst.txt", b"one", principal_id=principal.id)
    put_version = AsyncMock(side_effect=VersionCollisionError("taken"))
    monkeypatch.setattr(vfs_instance._meta, "put_version", put_version)

    with pytest.raises(VersionCollisionError):
        await vfs_instance.copy(namespace.id, "/src.txt", "/dst.txt", principal_id=principal.id, expected_version=1)

    assert put_version.await_count == 1


@pytest.mark.asyncio
async def test_write_retries_a_collision_then_raises_it(vfs_instance, monkeypatch):
    """A write without expected_version retries a collision up to the budget, then raises it."""
    namespace, principal = await _bootstrap(vfs_instance)
    put_version = AsyncMock(side_effect=VersionCollisionError("taken"))
    monkeypatch.setattr(vfs_instance._meta, "put_version", put_version)

    with pytest.raises(VersionCollisionError):
        await vfs_instance.write(namespace.id, "/file.txt", b"content", principal_id=principal.id)

    assert put_version.await_count == vfs_module._MAX_PUBLISH_ATTEMPTS


@pytest.mark.asyncio
async def test_write_rejects_a_provider_that_returns_the_wrong_type(vfs_instance, monkeypatch):
    """A search provider whose index() returns neither SearchArtifact nor None fails the write with TypeError."""
    namespace, principal = await _bootstrap(vfs_instance)
    monkeypatch.setattr(vfs_instance._search, "index", AsyncMock(return_value={"raw": "dict"}))

    with pytest.raises(TypeError, match=r"DefaultSearchProvider.*returned 'dict'"):
        await vfs_instance.write(namespace.id, "/file.txt", b"content", principal_id=principal.id)

    with pytest.raises(NotFoundError):
        await vfs_instance.stat(namespace.id, "/file.txt", principal_id=principal.id)


@pytest.mark.asyncio
async def test_write_passes_a_retryable_transaction_error_through(vfs_instance, monkeypatch):
    """MetadataTransactions: a failed transaction during publish is not relabelled as a version race.

    The publish condition turns a ``ConflictError`` into ``VersionCollisionError``; the
    retry signal is a ``ConflictError`` too, and it must reach the caller as itself.
    """
    namespace, principal = await _bootstrap(vfs_instance)
    await vfs_instance.write(namespace.id, "/file.txt", b"one", principal_id=principal.id)
    put_version = AsyncMock(side_effect=RetryableTransactionError("serialization failure"))
    monkeypatch.setattr(vfs_instance._meta, "put_version", put_version)

    with pytest.raises(RetryableTransactionError):
        await vfs_instance.write(namespace.id, "/file.txt", b"two", principal_id=principal.id)

    assert put_version.await_count == 1
    assert await vfs_instance.read(namespace.id, "/file.txt", principal_id=principal.id) == b"one"
