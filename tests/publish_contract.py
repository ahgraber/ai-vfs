"""Publishing on the observed head, checked against a VFS on any metadata backend.

A writer that read an old current version must not make a newer current version
disappear when GC has reclaimed the version number it will reuse
(``StalePublishDoesNotHideNewerVersion``, ``StaleCopyRollbackDeleteRetry``), and a
head that moves before every attempt exhausts the retry budget (``PublishCollisionRetriesExhausted``).
Two writers that both find a path free and create it both succeed (``ConcurrentCreateBothSucceed``).
"""

from __future__ import annotations

import pytest
from tests.vfs_world import self_admin

from vfs.errors import VersionCollisionError
from vfs.vfs import VFS

#: The publishing operations the stale-head check covers.
PUBLISH_OPERATIONS = ("write", "copy", "rollback", "delete")

#: The publishing operations that can create a file at a free path.
CREATE_OPERATIONS = ("write", "copy")


async def check_stale_publish_does_not_hide_newer_version(vfs: VFS, operation: str, *, namespace_name: str) -> None:
    """A publish that read version 2 lands as version 5 after 3 and 4 were published and 2 and 3 reclaimed."""
    namespace, principal = await self_admin(
        vfs, {"read", "write", "delete"}, admin_name=f"{namespace_name}-admin", namespace_name=namespace_name
    )
    ns = namespace.id
    for content in (b"v1", b"v2"):
        await vfs.write(ns, "/f.txt", content, principal_id=principal.id)
    stale = await vfs._meta.get_file(ns, "/f.txt")
    for content in (b"v3", b"v4"):
        await vfs.write(ns, "/f.txt", content, principal_id=principal.id)
    reclaimed = [await vfs._meta.get_version(stale.id, number) for number in (2, 3)]
    await vfs._meta.delete_versions([version.id for version in reclaimed])
    if operation == "copy":
        await vfs.write(ns, "/src.txt", b"copied", principal_id=principal.id)

    real_get_file = vfs._meta.get_file
    served_stale = False

    async def stale_first_read(namespace_id, path):
        nonlocal served_stale
        if path == "/f.txt" and not served_stale:
            served_stale = True
            return stale
        return await real_get_file(namespace_id, path)

    vfs._meta.get_file = stale_first_read
    try:
        if operation == "write":
            await vfs.write(ns, "/f.txt", b"stale", principal_id=principal.id)
        elif operation == "copy":
            await vfs.copy(ns, "/src.txt", "/f.txt", principal_id=principal.id)
        elif operation == "rollback":
            await vfs.rollback(ns, "/f.txt", 1, principal_id=principal.id)
        else:
            await vfs.delete(ns, "/f.txt", principal_id=principal.id)
    finally:
        vfs._meta.get_file = real_get_file

    assert served_stale
    current = await vfs._meta.get_file_by_id(stale.id)
    assert current.current_version_number == 5
    history, _ = await vfs._meta.list_versions(stale.id, limit=10)
    assert [version.version_number for version in history] == [5, 4, 1]


async def check_head_moved_before_every_attempt_exhausts(vfs: VFS, operation: str, *, namespace_name: str) -> None:
    """A publish that reads a stale head on every attempt raises VersionCollisionError and changes nothing.

    Version 2, the number the stale publish reuses, is reclaimed, so only the head check
    can stop it.
    """
    namespace, principal = await self_admin(
        vfs, {"read", "write", "delete"}, admin_name=f"{namespace_name}-admin", namespace_name=namespace_name
    )
    ns = namespace.id
    await vfs.write(ns, "/f.txt", b"v1", principal_id=principal.id)
    stale = await vfs._meta.get_file(ns, "/f.txt")
    for content in (b"v2", b"v3"):
        await vfs.write(ns, "/f.txt", content, principal_id=principal.id)
    reclaimed = await vfs._meta.get_version(stale.id, 2)
    await vfs._meta.delete_versions([reclaimed.id])
    if operation == "copy":
        await vfs.write(ns, "/src.txt", b"copied", principal_id=principal.id)

    real_get_file = vfs._meta.get_file

    async def always_stale(namespace_id, path):
        return stale if path == "/f.txt" else await real_get_file(namespace_id, path)

    vfs._meta.get_file = always_stale
    try:
        with pytest.raises(VersionCollisionError):
            if operation == "write":
                await vfs.write(ns, "/f.txt", b"stale", principal_id=principal.id)
            elif operation == "copy":
                await vfs.copy(ns, "/src.txt", "/f.txt", principal_id=principal.id)
            elif operation == "rollback":
                await vfs.rollback(ns, "/f.txt", 1, principal_id=principal.id)
            else:
                await vfs.delete(ns, "/f.txt", principal_id=principal.id)
    finally:
        vfs._meta.get_file = real_get_file

    current = await vfs._meta.get_file_by_id(stale.id)
    assert current.current_version_number == 3
    history, _ = await vfs._meta.list_versions(stale.id, limit=10)
    assert [version.version_number for version in history] == [3, 1]


async def check_concurrent_create_lands_as_next_version(vfs: VFS, operation: str, *, namespace_name: str) -> None:
    """A publish that found the path free, after another writer created it, lands as version 2 of that file."""
    namespace, principal = await self_admin(
        vfs, {"read", "write"}, admin_name=f"{namespace_name}-admin", namespace_name=namespace_name
    )
    ns = namespace.id
    if operation == "copy":
        await vfs.write(ns, "/src.txt", b"copied", principal_id=principal.id)
    first = await vfs.write(ns, "/new.txt", b"first", principal_id=principal.id)

    real_get_file = vfs._meta.get_file
    served_absent = False

    async def absent_first_read(namespace_id, path):
        nonlocal served_absent
        if path == "/new.txt" and not served_absent:
            served_absent = True
            return None
        return await real_get_file(namespace_id, path)

    vfs._meta.get_file = absent_first_read
    try:
        if operation == "write":
            await vfs.write(ns, "/new.txt", b"second", principal_id=principal.id)
        else:
            await vfs.copy(ns, "/src.txt", "/new.txt", principal_id=principal.id)
    finally:
        vfs._meta.get_file = real_get_file

    assert served_absent
    current = await vfs._meta.get_file(ns, "/new.txt")
    assert current.id == first.file_id
    assert current.current_version_number == 2
    history, _ = await vfs._meta.list_versions(first.file_id, limit=10)
    assert [version.version_number for version in history] == [2, 1]
