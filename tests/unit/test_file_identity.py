"""Stable file identity across write, delete, revive, and copy."""

from __future__ import annotations

from typing import Any

from pyleak import no_task_leaks
import pytest
from tests.armed_race_store import PATH, racing_world
from tests.vfs_world import self_admin
from ulid import ULID

from vfs.errors import NotFoundError


async def _admin_with_read_write_delete(vfs):
    return await self_admin(
        vfs, operations={"read", "write", "delete"}, admin_name="identity-admin", namespace_name="identity-namespace"
    )


@pytest.mark.asyncio
async def test_write_new_path_mints_identity(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)

    version = await vfs_instance.write(
        "/new.md", namespace_id=namespace.id, data=b"content", principal_id=principal.id
    )
    file = await vfs_instance.stat("/new.md", namespace_id=namespace.id, principal_id=principal.id)

    assert str(ULID.from_str(file.id)) == file.id
    assert version.file_id == file.id
    assert version.version_number == 1


@pytest.mark.asyncio
async def test_write_revives_tombstoned_file(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/x.md", namespace_id=namespace.id, data=b"v1", principal_id=principal.id)
    await vfs_instance.write("/x.md", namespace_id=namespace.id, data=b"v2", principal_id=principal.id)
    original = await vfs_instance.stat("/x.md", namespace_id=namespace.id, principal_id=principal.id)
    await vfs_instance.delete("/x.md", namespace_id=namespace.id, principal_id=principal.id)

    revived_version = await vfs_instance.write(
        "/x.md",
        namespace_id=namespace.id,
        data=b"v4",
        principal_id=principal.id,
    )

    revived = await vfs_instance.stat("/x.md", namespace_id=namespace.id, principal_id=principal.id)
    assert revived.id == original.id
    assert revived.is_deleted is False
    assert revived_version.version_number == 4
    assert [
        version.version_number
        for version in (
            await vfs_instance.versions("/x.md", namespace_id=namespace.id, principal_id=principal.id)
        ).items
    ] == [4, 3, 2, 1]


@pytest.mark.asyncio
async def test_delete_keeps_identity_and_path(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/x.md", namespace_id=namespace.id, data=b"content", principal_id=principal.id)
    original = await vfs_instance.stat("/x.md", namespace_id=namespace.id, principal_id=principal.id)

    await vfs_instance.delete("/x.md", namespace_id=namespace.id, principal_id=principal.id)

    deleted = await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/x.md")
    assert deleted is not None
    assert deleted.id == original.id
    assert deleted.path == "/x.md"
    assert deleted.is_deleted is True
    with pytest.raises(NotFoundError):
        await vfs_instance.read("/x.md", namespace_id=namespace.id, principal_id=principal.id)


@pytest.mark.asyncio
async def test_delete_of_a_path_with_no_file_raises_not_found(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)

    with pytest.raises(NotFoundError):
        await vfs_instance.delete("/nothing.md", namespace_id=namespace.id, principal_id=principal.id)


async def _history(vfs, *, namespace_id: str, principal_id: str) -> list[tuple[int, bool]]:
    page = await vfs.versions("/x.md", namespace_id=namespace_id, principal_id=principal_id)
    return [(version.version_number, version.is_tombstone) for version in page.items]


@pytest.mark.asyncio
async def test_delete_of_deleted_file_refused(vfs_instance):
    """DeleteOfDeletedFileRefused: a second delete raises NotFoundError and adds no version."""
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    ids: dict[str, Any] = {"namespace_id": namespace.id, "principal_id": principal.id}
    await vfs_instance.write("/x.md", data=b"content", **ids)
    await vfs_instance.delete("/x.md", **ids)

    with pytest.raises(NotFoundError):
        await vfs_instance.delete("/x.md", **ids)

    assert await _history(vfs_instance, **ids) == [(2, True), (1, False)]


@pytest.mark.asyncio
async def test_delete_that_loses_to_a_concurrent_delete_refused(tmp_path):
    """Of two deletes of one live file, the one whose publish loses retries, finds the file deleted, and raises NotFoundError."""
    async with racing_world(tmp_path) as (vfs, ns, agent, _admin):
        ids: dict[str, Any] = {"namespace_id": ns, "principal_id": agent}
        await vfs.write(PATH, data=b"content", **ids)
        vfs._meta.competitor_is_tombstone = True

        async with no_task_leaks(action="raise"):
            with pytest.raises(NotFoundError):
                await vfs.delete(PATH, **ids)

        assert vfs._meta.lost_publishes == 1
        history = (await vfs.versions(PATH, **ids)).items
        assert [(version.version_number, version.is_tombstone) for version in history] == [(2, True), (1, False)]


@pytest.mark.asyncio
async def test_history_of_a_deleted_file_is_its_complete_history(vfs_instance):
    """VersionHistoryQuery: a deleted file still owns its path, so versions returns its history, tombstone first."""
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/x.md", namespace_id=namespace.id, data=b"content", principal_id=principal.id)
    await vfs_instance.delete("/x.md", namespace_id=namespace.id, principal_id=principal.id)

    history = (await vfs_instance.versions("/x.md", namespace_id=namespace.id, principal_id=principal.id)).items

    assert [(version.version_number, version.is_tombstone) for version in history] == [(2, True), (1, False)]


@pytest.mark.asyncio
async def test_copy_creates_new_identity(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    for index in range(1, 4):
        await vfs_instance.write(
            "/src/a.py",
            namespace_id=namespace.id,
            data=f"v{index}".encode(),
            principal_id=principal.id,
        )
    source = await vfs_instance.stat("/src/a.py", namespace_id=namespace.id, principal_id=principal.id)
    source_version = (
        await vfs_instance.versions("/src/a.py", namespace_id=namespace.id, principal_id=principal.id)
    ).items

    copied_version = await vfs_instance.copy(
        namespace_id=namespace.id,
        src="/src/a.py",
        dst="/dst/a.py",
        principal_id=principal.id,
    )

    copied = await vfs_instance.stat("/dst/a.py", namespace_id=namespace.id, principal_id=principal.id)
    assert copied.id != source.id
    assert copied_version.file_id == copied.id
    assert copied_version.version_number == 1
    assert copied_version.content_hash == source_version[0].content_hash
    assert (await vfs_instance.stat("/src/a.py", namespace_id=namespace.id, principal_id=principal.id)).id == source.id
