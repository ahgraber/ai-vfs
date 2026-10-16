"""Blob-registry fencing at VFS write boundaries."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from tests.vfs_world import self_admin

from vfs import vfs as vfs_module
from vfs.errors import ConflictError, NotFoundError


async def _bootstrap(vfs):
    return await self_admin(
        vfs, operations={"read", "write"}, admin_name="blob-admin", namespace_name="blob-namespace"
    )


@pytest.mark.asyncio
async def test_blob_registered_before_bytes_stored(vfs_instance, monkeypatch):
    namespace, principal = await _bootstrap(vfs_instance)
    original_put = vfs_instance._blob.put

    async def assert_registered(*, content_hash, data):
        row = await vfs_instance._meta._execute_fetchone(
            "SELECT content_hash FROM blobs WHERE content_hash = ?",
            params=(content_hash,),
        )
        assert row is not None
        await original_put(content_hash=content_hash, data=data)

    monkeypatch.setattr(vfs_instance._blob, "put", assert_registered)

    await vfs_instance.write("/file.txt", namespace_id=namespace.id, data=b"content", principal_id=principal.id)


@pytest.mark.asyncio
async def test_write_restarts_from_touch_when_retouch_fails(vfs_instance, monkeypatch):
    namespace, principal = await _bootstrap(vfs_instance)
    original_touch = vfs_instance._meta.touch_blob
    original_retouch = vfs_instance._meta.retouch_blob_in_txn
    original_put = vfs_instance._blob.put
    touch = AsyncMock(wraps=original_touch)
    put = AsyncMock(wraps=original_put)
    retouch_calls = 0

    async def fail_first_retouch(*, content_hash):
        nonlocal retouch_calls
        retouch_calls += 1
        if retouch_calls == 1:
            return False
        return await original_retouch(content_hash=content_hash)

    monkeypatch.setattr(vfs_instance._meta, "touch_blob", touch)
    monkeypatch.setattr(vfs_instance._meta, "retouch_blob_in_txn", fail_first_retouch)
    monkeypatch.setattr(vfs_instance._blob, "put", put)

    version = await vfs_instance.write(
        "/file.txt",
        namespace_id=namespace.id,
        data=b"content",
        principal_id=principal.id,
    )

    assert version.version_number == 1
    assert touch.await_count == 2
    assert put.await_count == 2
    assert retouch_calls == 2


@pytest.mark.asyncio
async def test_write_waits_on_live_fence_then_takes_over_after_expiry(vfs_instance, monkeypatch):
    namespace, principal = await _bootstrap(vfs_instance)
    original_touch = vfs_instance._meta.touch_blob
    calls = 0

    async def fence_then_expire(*, content_hash):
        nonlocal calls
        calls += 1
        if calls == 1:
            return False
        return await original_touch(content_hash=content_hash)

    monkeypatch.setattr(vfs_instance._meta, "touch_blob", fence_then_expire)

    await vfs_instance.write("/file.txt", namespace_id=namespace.id, data=b"content", principal_id=principal.id)

    assert calls == 2


def _record_sleeps(monkeypatch) -> list[float]:
    """Replace the VFS module's sleep with a recorder so a wait budget costs no real time."""
    slept: list[float] = []

    async def record(delay):
        slept.append(delay)

    monkeypatch.setattr(vfs_module.asyncio, "sleep", record)
    return slept


@pytest.mark.asyncio
async def test_write_keeps_waiting_on_a_live_fence_for_the_wait_budget(vfs_instance, monkeypatch):
    """BlobClaimFence: a writer waits out a GC finishing the hash, not ~0.3 s."""
    namespace, principal = await _bootstrap(vfs_instance)
    original_touch = vfs_instance._meta.touch_blob
    calls = 0

    async def fenced_for_ten_attempts(*, content_hash):
        nonlocal calls
        calls += 1
        if calls <= 10:
            return False
        return await original_touch(content_hash=content_hash)

    monkeypatch.setattr(vfs_instance._meta, "touch_blob", fenced_for_ten_attempts)
    _record_sleeps(monkeypatch)

    await vfs_instance.write("/file.txt", namespace_id=namespace.id, data=b"content", principal_id=principal.id)

    assert await vfs_instance.read("/file.txt", namespace_id=namespace.id, principal_id=principal.id) == b"content"


@pytest.mark.asyncio
async def test_write_raises_conflict_after_the_wait_budget(vfs_instance, monkeypatch):
    namespace, principal = await _bootstrap(vfs_instance)
    monkeypatch.setattr(vfs_instance._meta, "touch_blob", AsyncMock(return_value=False))
    slept = _record_sleeps(monkeypatch)

    with pytest.raises(ConflictError):
        await vfs_instance.write("/file.txt", namespace_id=namespace.id, data=b"content", principal_id=principal.id)

    assert sum(slept) >= vfs_module._FENCE_WAIT_BUDGET_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["copy", "rollback"])
async def test_copy_and_rollback_restart_from_touch_when_retouch_fails(vfs_instance, monkeypatch, operation):
    namespace, principal = await _bootstrap(vfs_instance)
    await vfs_instance.write("/a.txt", namespace_id=namespace.id, data=b"one", principal_id=principal.id)
    await vfs_instance.write("/a.txt", namespace_id=namespace.id, data=b"two", principal_id=principal.id)
    original_retouch = vfs_instance._meta.retouch_blob_in_txn
    retouch_calls = 0

    async def fail_first_retouch(*, content_hash):
        nonlocal retouch_calls
        retouch_calls += 1
        if retouch_calls == 1:
            return False
        return await original_retouch(content_hash=content_hash)

    monkeypatch.setattr(vfs_instance._meta, "retouch_blob_in_txn", fail_first_retouch)

    if operation == "copy":
        await vfs_instance.copy(namespace_id=namespace.id, src="/a.txt", dst="/b.txt", principal_id=principal.id)
        result_path, expected = "/b.txt", b"two"
    else:
        await vfs_instance.rollback("/a.txt", namespace_id=namespace.id, target_version=1, principal_id=principal.id)
        result_path, expected = "/a.txt", b"one"

    assert await vfs_instance.read(result_path, namespace_id=namespace.id, principal_id=principal.id) == expected
    assert retouch_calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["copy", "rollback"])
async def test_copy_and_rollback_refuse_to_publish_content_gc_deleted_before_the_touch(
    vfs_instance, monkeypatch, operation
):
    """GC may reclaim the source content between the version read and the touch; the touch
    then re-registers the hash, but copy and rollback hold no bytes to store again."""
    namespace, principal = await _bootstrap(vfs_instance)
    await vfs_instance.write("/a.txt", namespace_id=namespace.id, data=b"one", principal_id=principal.id)
    await vfs_instance.write("/a.txt", namespace_id=namespace.id, data=b"two", principal_id=principal.id)
    original_touch = vfs_instance._meta.touch_blob

    async def touch_after_gc_deleted_bytes(*, content_hash):
        await vfs_instance._blob.delete(content_hash=content_hash)
        return await original_touch(content_hash=content_hash)

    monkeypatch.setattr(vfs_instance._meta, "touch_blob", touch_after_gc_deleted_bytes)

    with pytest.raises(NotFoundError):
        if operation == "copy":
            await vfs_instance.copy(namespace_id=namespace.id, src="/a.txt", dst="/b.txt", principal_id=principal.id)
        else:
            await vfs_instance.rollback(
                "/a.txt", namespace_id=namespace.id, target_version=1, principal_id=principal.id
            )

    assert (
        await vfs_instance.stat("/a.txt", namespace_id=namespace.id, principal_id=principal.id)
    ).current_version_number == 2
    assert await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/b.txt") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["copy", "rollback"])
async def test_copy_and_rollback_raise_conflict_when_hash_stays_fenced(vfs_instance, monkeypatch, operation):
    namespace, principal = await _bootstrap(vfs_instance)
    await vfs_instance.write("/a.txt", namespace_id=namespace.id, data=b"one", principal_id=principal.id)
    monkeypatch.setattr(vfs_instance._meta, "retouch_blob_in_txn", AsyncMock(return_value=False))
    _record_sleeps(monkeypatch)

    with pytest.raises(ConflictError):
        if operation == "copy":
            await vfs_instance.copy(namespace_id=namespace.id, src="/a.txt", dst="/b.txt", principal_id=principal.id)
        else:
            await vfs_instance.rollback(
                "/a.txt", namespace_id=namespace.id, target_version=1, principal_id=principal.id
            )


@pytest.mark.asyncio
async def test_write_gives_up_when_the_fence_never_clears(vfs_instance, monkeypatch):
    """A hash fenced on every attempt fails the write with ConflictError after the retry budget."""
    namespace, principal = await _bootstrap(vfs_instance)
    put = AsyncMock(wraps=vfs_instance._blob.put)
    monkeypatch.setattr(vfs_instance._blob, "put", put)
    monkeypatch.setattr(vfs_instance._meta, "retouch_blob_in_txn", AsyncMock(return_value=False))

    with pytest.raises(ConflictError, match="remained fenced") as excinfo:
        await vfs_instance.write("/file.txt", namespace_id=namespace.id, data=b"content", principal_id=principal.id)

    assert isinstance(excinfo.value.__cause__, vfs_module._BlobFenceConflictError)
    assert put.await_count == vfs_module._MAX_PUBLISH_ATTEMPTS
    with pytest.raises(NotFoundError):
        await vfs_instance.stat("/file.txt", namespace_id=namespace.id, principal_id=principal.id)


@pytest.mark.asyncio
async def test_failed_re_upload_after_a_fence_fails_the_write(vfs_instance, monkeypatch):
    """When the re-upload after a fence conflict fails, the blob store's error ends the write and no version exists."""
    namespace, principal = await _bootstrap(vfs_instance)
    original_put = vfs_instance._blob.put
    puts = 0

    async def fail_second_put(*, content_hash, data):
        nonlocal puts
        puts += 1
        if puts == 2:
            raise OSError("blob store unavailable")
        await original_put(content_hash=content_hash, data=data)

    monkeypatch.setattr(vfs_instance._blob, "put", fail_second_put)
    monkeypatch.setattr(vfs_instance._meta, "retouch_blob_in_txn", AsyncMock(return_value=False))

    with pytest.raises(OSError, match="blob store unavailable"):
        await vfs_instance.write("/file.txt", namespace_id=namespace.id, data=b"content", principal_id=principal.id)

    assert puts == 2
    with pytest.raises(NotFoundError):
        await vfs_instance.stat("/file.txt", namespace_id=namespace.id, principal_id=principal.id)
