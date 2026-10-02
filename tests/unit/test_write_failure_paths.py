"""How VFS.write fails when a retry budget runs out or a search provider breaks its contract."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from tests.vfs_world import self_admin

from vfs import vfs as vfs_module
from vfs.errors import ConflictError, NotFoundError, VersionCollisionError


async def _bootstrap(vfs):
    return await self_admin(vfs, {"read", "write"}, admin_name="write-admin", namespace_name="write-namespace")


@pytest.mark.asyncio
async def test_write_gives_up_when_the_fence_never_clears(vfs_instance, monkeypatch):
    """A hash fenced on every attempt fails the write with ConflictError after the retry budget."""
    namespace, principal = await _bootstrap(vfs_instance)
    put = AsyncMock(wraps=vfs_instance._blob.put)
    monkeypatch.setattr(vfs_instance._blob, "put", put)
    monkeypatch.setattr(vfs_instance._meta, "retouch_blob_in_txn", AsyncMock(return_value=False))

    with pytest.raises(ConflictError, match="remained fenced") as excinfo:
        await vfs_instance.write(namespace.id, "/file.txt", b"content", principal_id=principal.id)

    assert isinstance(excinfo.value.__cause__, vfs_module._BlobFenceConflictError)
    assert put.await_count == vfs_module._MAX_WRITE_RETRIES
    with pytest.raises(NotFoundError):
        await vfs_instance.stat(namespace.id, "/file.txt", principal_id=principal.id)


@pytest.mark.asyncio
async def test_failed_re_upload_after_a_fence_fails_the_write(vfs_instance, monkeypatch):
    """When the re-upload after a fence conflict fails, the blob store's error ends the write and no version exists."""
    namespace, principal = await _bootstrap(vfs_instance)
    original_put = vfs_instance._blob.put
    puts = 0

    async def fail_second_put(content_hash, data):
        nonlocal puts
        puts += 1
        if puts == 2:
            raise OSError("blob store unavailable")
        await original_put(content_hash, data)

    monkeypatch.setattr(vfs_instance._blob, "put", fail_second_put)
    monkeypatch.setattr(vfs_instance._meta, "retouch_blob_in_txn", AsyncMock(return_value=False))

    with pytest.raises(OSError, match="blob store unavailable"):
        await vfs_instance.write(namespace.id, "/file.txt", b"content", principal_id=principal.id)

    assert puts == 2
    with pytest.raises(NotFoundError):
        await vfs_instance.stat(namespace.id, "/file.txt", principal_id=principal.id)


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
async def test_write_retries_a_collision_then_raises_it(vfs_instance, monkeypatch):
    """A write without expected_version retries a collision up to the budget, then raises it."""
    namespace, principal = await _bootstrap(vfs_instance)
    put_version = AsyncMock(side_effect=VersionCollisionError("taken"))
    monkeypatch.setattr(vfs_instance._meta, "put_version", put_version)

    with pytest.raises(VersionCollisionError):
        await vfs_instance.write(namespace.id, "/file.txt", b"content", principal_id=principal.id)

    assert put_version.await_count == vfs_module._MAX_WRITE_RETRIES


@pytest.mark.asyncio
async def test_write_rejects_a_provider_that_returns_the_wrong_type(vfs_instance, monkeypatch):
    """A search provider whose index() returns neither SearchArtifact nor None fails the write with TypeError."""
    namespace, principal = await _bootstrap(vfs_instance)
    monkeypatch.setattr(vfs_instance._search, "index", AsyncMock(return_value={"raw": "dict"}))

    with pytest.raises(TypeError, match=r"DefaultSearchProvider.*returned 'dict'"):
        await vfs_instance.write(namespace.id, "/file.txt", b"content", principal_id=principal.id)

    with pytest.raises(NotFoundError):
        await vfs_instance.stat(namespace.id, "/file.txt", principal_id=principal.id)
