"""Stable file identity across write, delete, revive, and copy."""

from __future__ import annotations

import pytest
from tests.vfs_world import self_admin
from ulid import ULID

from vfs.errors import NotFoundError


async def _admin_with_read_write_delete(vfs):
    return await self_admin(
        vfs, {"read", "write", "delete"}, admin_name="identity-admin", namespace_name="identity-namespace"
    )


@pytest.mark.asyncio
async def test_write_new_path_mints_identity(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)

    version = await vfs_instance.write(namespace.id, "/new.md", b"content", principal_id=principal.id)
    file = await vfs_instance.stat(namespace.id, "/new.md", principal_id=principal.id)

    assert str(ULID.from_str(file.id)) == file.id
    assert version.file_id == file.id
    assert version.version_number == 1


@pytest.mark.asyncio
async def test_write_revives_tombstoned_file(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write(namespace.id, "/x.md", b"v1", principal_id=principal.id)
    await vfs_instance.write(namespace.id, "/x.md", b"v2", principal_id=principal.id)
    original = await vfs_instance.stat(namespace.id, "/x.md", principal_id=principal.id)
    await vfs_instance.delete(namespace.id, "/x.md", principal_id=principal.id)

    revived_version = await vfs_instance.write(
        namespace.id,
        "/x.md",
        b"v4",
        principal_id=principal.id,
    )

    revived = await vfs_instance.stat(namespace.id, "/x.md", principal_id=principal.id)
    assert revived.id == original.id
    assert revived.is_deleted is False
    assert revived_version.version_number == 4
    assert [
        version.version_number
        for version in (await vfs_instance.versions(namespace.id, "/x.md", principal_id=principal.id)).items
    ] == [4, 3, 2, 1]


@pytest.mark.asyncio
async def test_delete_keeps_identity_and_path(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write(namespace.id, "/x.md", b"content", principal_id=principal.id)
    original = await vfs_instance.stat(namespace.id, "/x.md", principal_id=principal.id)

    await vfs_instance.delete(namespace.id, "/x.md", principal_id=principal.id)

    deleted = await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/x.md")
    assert deleted is not None
    assert deleted.id == original.id
    assert deleted.path == "/x.md"
    assert deleted.is_deleted is True
    with pytest.raises(NotFoundError):
        await vfs_instance.read(namespace.id, "/x.md", principal_id=principal.id)


@pytest.mark.asyncio
async def test_delete_of_a_path_with_no_file_raises_not_found(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)

    with pytest.raises(NotFoundError):
        await vfs_instance.delete(namespace.id, "/nothing.md", principal_id=principal.id)


@pytest.mark.asyncio
async def test_history_of_a_deleted_file_is_its_complete_history(vfs_instance):
    """VersionHistoryQuery: a deleted file still owns its path, so versions returns its history, tombstone first."""
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write(namespace.id, "/x.md", b"content", principal_id=principal.id)
    await vfs_instance.delete(namespace.id, "/x.md", principal_id=principal.id)

    history = (await vfs_instance.versions(namespace.id, "/x.md", principal_id=principal.id)).items

    assert [(version.version_number, version.is_tombstone) for version in history] == [(2, True), (1, False)]


@pytest.mark.asyncio
async def test_copy_creates_new_identity(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    for index in range(1, 4):
        await vfs_instance.write(
            namespace.id,
            "/src/a.py",
            f"v{index}".encode(),
            principal_id=principal.id,
        )
    source = await vfs_instance.stat(namespace.id, "/src/a.py", principal_id=principal.id)
    source_version = (await vfs_instance.versions(namespace.id, "/src/a.py", principal_id=principal.id)).items

    copied_version = await vfs_instance.copy(
        namespace.id,
        "/src/a.py",
        "/dst/a.py",
        principal_id=principal.id,
    )

    copied = await vfs_instance.stat(namespace.id, "/dst/a.py", principal_id=principal.id)
    assert copied.id != source.id
    assert copied_version.file_id == copied.id
    assert copied_version.version_number == 1
    assert copied_version.content_hash == source_version[0].content_hash
    assert (await vfs_instance.stat(namespace.id, "/src/a.py", principal_id=principal.id)).id == source.id
