"""Publishing on the observed current version, checked against a VFS on any metadata backend.

A writer that read an old current version must not make a newer current version
disappear when GC has reclaimed the version number it will reuse
(``StalePublishDoesNotHideNewerVersion``, ``StaleCopyRollbackDeleteRetry``), and a
current version that moves before every attempt exhausts the retry budget (``PublishCollisionRetriesExhausted``).
Two writers that both find a path free and create it both succeed (``ConcurrentCreateBothSucceed``),
unless the second passed ``expected_version``, which then raises ``DestinationExistsError``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
import contextlib
from typing import Any

import pytest
from tests.vfs_world import self_admin

from vfs.errors import ConflictError, DestinationExistsError, VersionCollisionError
from vfs.vfs import VFS

#: The publishing operations the stale-current-version check covers.
PUBLISH_OPERATIONS = ("write", "copy", "rollback", "delete")

#: The publishing operations that can create a file at a free path.
CREATE_OPERATIONS = ("write", "copy")


@contextlib.contextmanager
def _get_file_serves(vfs: VFS, *, path: str, value: Any, first_only: bool) -> Iterator[list[str]]:
    """Make ``get_file`` return ``value`` for ``path`` (its first read only, with ``first_only``).

    Yields a list that gains an entry each time ``value`` is served.
    """
    real_get_file = vfs._meta.get_file
    served: list[str] = []
    target = path

    async def get_file(*, namespace_id, path):
        if path == target and not (first_only and served):
            served.append(path)
            return value
        return await real_get_file(namespace_id=namespace_id, path=path)

    vfs._meta.get_file = get_file
    try:
        yield served
    finally:
        vfs._meta.get_file = real_get_file


async def _publish(
    vfs: VFS,
    *,
    operation: str,
    ns: str,
    principal_id: str,
    path: str,
    content: bytes,
    expected_version: int | None = None,
) -> None:
    """Run ``operation`` onto ``path``; copy reads ``/src.txt`` and rollback restores version 1."""
    if operation == "write":
        await vfs.write(
            path, namespace_id=ns, data=content, principal_id=principal_id, expected_version=expected_version
        )
    elif operation == "copy":
        await vfs.copy(
            namespace_id=ns, src="/src.txt", dst=path, principal_id=principal_id, expected_version=expected_version
        )
    elif operation == "rollback":
        await vfs.rollback(path, namespace_id=ns, target_version=1, principal_id=principal_id)
    elif operation == "delete":
        await vfs.delete(path, namespace_id=ns, principal_id=principal_id)
    else:
        raise ValueError(f"unknown publish operation: {operation}")


async def check_stale_publish_does_not_hide_newer_version(vfs: VFS, *, operation: str, namespace_name: str) -> None:
    """A publish that read version 2 lands as version 5 after 3 and 4 were published and 2 and 3 reclaimed."""
    namespace, principal = await self_admin(
        vfs,
        operations={"read", "write", "delete"},
        admin_name=f"{namespace_name}-admin",
        namespace_name=namespace_name,
    )
    ns = namespace.id
    for content in (b"v1", b"v2"):
        await vfs.write("/f.txt", namespace_id=ns, data=content, principal_id=principal.id)
    stale = await vfs._meta.get_file(namespace_id=ns, path="/f.txt")
    for content in (b"v3", b"v4"):
        await vfs.write("/f.txt", namespace_id=ns, data=content, principal_id=principal.id)
    reclaimed = [await vfs._meta.get_version(file_id=stale.id, version_number=number) for number in (2, 3)]
    await vfs._meta.delete_versions(version_ids=[version.id for version in reclaimed])
    if operation == "copy":
        await vfs.write("/src.txt", namespace_id=ns, data=b"copied", principal_id=principal.id)

    with _get_file_serves(vfs, path="/f.txt", value=stale, first_only=True) as served:
        await _publish(vfs, operation=operation, ns=ns, principal_id=principal.id, path="/f.txt", content=b"stale")

    assert served
    current = await vfs._meta.get_file_by_id(file_id=stale.id)
    assert current.current_version_number == 5
    history, _ = await vfs._meta.list_versions(file_id=stale.id, limit=10)
    assert [version.version_number for version in history] == [5, 4, 1]


async def check_current_version_moved_before_every_attempt_exhausts(
    vfs: VFS, *, operation: str, namespace_name: str
) -> None:
    """A publish that reads a stale current version on every attempt raises VersionCollisionError and changes nothing.

    Version 2, the number the stale publish reuses, is reclaimed, so only the current-version check
    can stop it.
    """
    namespace, principal = await self_admin(
        vfs,
        operations={"read", "write", "delete"},
        admin_name=f"{namespace_name}-admin",
        namespace_name=namespace_name,
    )
    ns = namespace.id
    await vfs.write("/f.txt", namespace_id=ns, data=b"v1", principal_id=principal.id)
    stale = await vfs._meta.get_file(namespace_id=ns, path="/f.txt")
    for content in (b"v2", b"v3"):
        await vfs.write("/f.txt", namespace_id=ns, data=content, principal_id=principal.id)
    reclaimed = await vfs._meta.get_version(file_id=stale.id, version_number=2)
    await vfs._meta.delete_versions(version_ids=[reclaimed.id])
    if operation == "copy":
        await vfs.write("/src.txt", namespace_id=ns, data=b"copied", principal_id=principal.id)

    with _get_file_serves(vfs, path="/f.txt", value=stale, first_only=False), pytest.raises(VersionCollisionError):
        await _publish(vfs, operation=operation, ns=ns, principal_id=principal.id, path="/f.txt", content=b"stale")

    current = await vfs._meta.get_file_by_id(file_id=stale.id)
    assert current.current_version_number == 3
    history, _ = await vfs._meta.list_versions(file_id=stale.id, limit=10)
    assert [version.version_number for version in history] == [3, 1]


async def check_concurrent_create_lands_as_next_version(vfs: VFS, *, operation: str, namespace_name: str) -> None:
    """A publish that found the path free, after another writer created it, lands as version 2 of that file."""
    namespace, principal = await self_admin(
        vfs, operations={"read", "write"}, admin_name=f"{namespace_name}-admin", namespace_name=namespace_name
    )
    ns = namespace.id
    if operation == "copy":
        await vfs.write("/src.txt", namespace_id=ns, data=b"copied", principal_id=principal.id)
    first = await vfs.write("/new.txt", namespace_id=ns, data=b"first", principal_id=principal.id)

    with _get_file_serves(vfs, path="/new.txt", value=None, first_only=True) as served:
        await _publish(vfs, operation=operation, ns=ns, principal_id=principal.id, path="/new.txt", content=b"second")

    assert served
    current = await vfs._meta.get_file(namespace_id=ns, path="/new.txt")
    assert current.id == first.file_id
    assert current.current_version_number == 2
    history, _ = await vfs._meta.list_versions(file_id=first.file_id, limit=10)
    assert [version.version_number for version in history] == [2, 1]


async def check_create_race_with_expected_version_raises_destination_exists(
    vfs: VFS, *, operation: str, namespace_name: str
) -> None:
    """A create with ``expected_version=0`` that loses the race raises DestinationExistsError and changes nothing."""
    namespace, principal = await self_admin(
        vfs, operations={"read", "write"}, admin_name=f"{namespace_name}-admin", namespace_name=namespace_name
    )
    ns = namespace.id
    if operation == "copy":
        await vfs.write("/src.txt", namespace_id=ns, data=b"copied", principal_id=principal.id)
    first = await vfs.write("/new.txt", namespace_id=ns, data=b"first", principal_id=principal.id)

    with _get_file_serves(vfs, path="/new.txt", value=None, first_only=False), pytest.raises(DestinationExistsError):
        await _publish(
            vfs,
            operation=operation,
            ns=ns,
            principal_id=principal.id,
            path="/new.txt",
            content=b"second",
            expected_version=0,
        )

    current = await vfs._meta.get_file(namespace_id=ns, path="/new.txt")
    assert current.id == first.file_id
    assert current.current_version_number == 1


@contextlib.contextmanager
def _after_first_read(vfs: VFS, *, path: str, interleave: Callable[[], Awaitable[Any]]) -> Iterator[list[str]]:
    """Run ``interleave`` right after the first ``get_file`` of ``path``, before that read returns.

    The operation under test then publishes from a read that ``interleave`` has made stale.
    Yields a list that gains an entry when ``interleave`` has run.
    """
    real_get_file = vfs._meta.get_file
    ran: list[str] = []
    target = path

    async def get_file(*, namespace_id, path):
        result = await real_get_file(namespace_id=namespace_id, path=path)
        if path == target and not ran:
            ran.append(path)
            await interleave()
        return result

    vfs._meta.get_file = get_file
    try:
        yield ran
    finally:
        vfs._meta.get_file = real_get_file


async def check_publish_after_displacing_move_lands_on_the_path_owner(
    vfs: VFS, *, operation: str, namespace_name: str
) -> None:
    """WriteDoesNotFollowFileIntoTrash, and the same race for copy, rollback, and delete.

    The operation resolves file G at ``/b.md``; a ``replace`` move then displaces G to the trash
    and puts file F at ``/b.md``.  G in the trash is unchanged.  A write, copy, or delete lands on
    F; a rollback, which names a version of G, raises ``ConflictError``.
    """
    namespace, principal = await self_admin(
        vfs,
        operations={"read", "write", "delete"},
        admin_name=f"{namespace_name}-admin",
        namespace_name=namespace_name,
    )
    scope = {"namespace_id": namespace.id, "principal_id": principal.id}
    await vfs.write("/src.txt", data=b"copied", **scope)
    displaced = await vfs.write("/b.md", data=b"G1", **scope)
    await vfs.write("/b.md", data=b"G2", **scope)
    owner = await vfs.write("/a.md", data=b"F", **scope)

    async def displace() -> None:
        await vfs.move(src="/a.md", dst="/b.md", replace=True, **scope)

    publish = {"vfs": vfs, "operation": operation, "ns": namespace.id, "principal_id": principal.id, "path": "/b.md"}
    with _after_first_read(vfs, path="/b.md", interleave=displace) as ran:
        if operation == "rollback":
            with pytest.raises(ConflictError):
                await _publish(**publish, content=b"")
        else:
            await _publish(**publish, content=b"written")

    assert ran
    trashed = await vfs._meta.get_file_by_id(file_id=displaced.file_id)
    assert trashed.path.startswith("/.trash/") and trashed.current_version_number == 2
    holder = await vfs._meta.get_file_by_id(file_id=owner.file_id)
    assert holder.path == "/b.md"
    expected = {"write": (2, False), "copy": (2, False), "delete": (2, True), "rollback": (1, False)}[operation]
    assert (holder.current_version_number, holder.is_deleted) == expected
    if operation in ("write", "copy"):
        assert await vfs.read("/b.md", **scope) == (b"written" if operation == "write" else b"copied")


async def check_write_after_move_lands_at_named_path(vfs: VFS, *, namespace_name: str) -> None:
    """WriteAfterConcurrentMoveLandsAtNamedPath: the write creates a new file at the path it named."""
    namespace, principal = await self_admin(
        vfs,
        operations={"read", "write", "delete"},
        admin_name=f"{namespace_name}-admin",
        namespace_name=namespace_name,
    )
    scope = {"namespace_id": namespace.id, "principal_id": principal.id}
    moved = await vfs.write("/a.md", data=b"F", **scope)

    with _after_first_read(vfs, path="/a.md", interleave=lambda: vfs.move(src="/a.md", dst="/b.md", **scope)) as ran:
        written = await vfs.write("/a.md", data=b"new", **scope)

    assert ran
    assert written.file_id != moved.file_id and written.version_number == 1
    assert await vfs.read("/a.md", **scope) == b"new"
    unchanged = await vfs._meta.get_file_by_id(file_id=moved.file_id)
    assert (unchanged.path, unchanged.current_version_number) == ("/b.md", 1)


async def check_write_after_move_onto_new_owner(vfs: VFS, *, namespace_name: str) -> None:
    """WriteAfterMoveOntoNewOwner: the write lands on the file that took the path."""
    namespace, principal = await self_admin(
        vfs,
        operations={"read", "write", "delete"},
        admin_name=f"{namespace_name}-admin",
        namespace_name=namespace_name,
    )
    scope = {"namespace_id": namespace.id, "principal_id": principal.id}
    moved = await vfs.write("/a.md", data=b"F", **scope)
    taker = await vfs.write("/h.md", data=b"H", **scope)

    async def replace_owner() -> None:
        await vfs.move(src="/a.md", dst="/b.md", **scope)
        await vfs.move(src="/h.md", dst="/a.md", **scope)

    with _after_first_read(vfs, path="/a.md", interleave=replace_owner) as ran:
        written = await vfs.write("/a.md", data=b"new", **scope)

    assert ran
    assert (written.file_id, written.version_number) == (taker.file_id, 2)
    assert (await vfs._meta.get_file_by_id(file_id=moved.file_id)).current_version_number == 1


async def check_expected_version_publish_after_move_conflicts(
    vfs: VFS, *, operation: str, namespace_name: str
) -> None:
    """ExpectedVersionWriteAfterMoveConflicts: a write or copy with ``expected_version`` does not follow the moved file."""
    namespace, principal = await self_admin(
        vfs,
        operations={"read", "write", "delete"},
        admin_name=f"{namespace_name}-admin",
        namespace_name=namespace_name,
    )
    scope = {"namespace_id": namespace.id, "principal_id": principal.id}
    await vfs.write("/src.txt", data=b"copied", **scope)
    moved = await vfs.write("/a.md", data=b"F", **scope)

    move_away = _after_first_read(vfs, path="/a.md", interleave=lambda: vfs.move(src="/a.md", dst="/b.md", **scope))
    with move_away as ran, pytest.raises(ConflictError):
        await _publish(
            vfs,
            operation=operation,
            ns=namespace.id,
            principal_id=principal.id,
            path="/a.md",
            content=b"new",
            expected_version=1,
        )

    assert ran
    assert await vfs._meta.get_file(namespace_id=namespace.id, path="/a.md") is None
    unchanged = await vfs._meta.get_file_by_id(file_id=moved.file_id)
    assert (unchanged.path, unchanged.current_version_number) == ("/b.md", 1)


async def check_expected_version_ahead_of_the_read_conflicts(vfs: VFS, *, operation: str, namespace_name: str) -> None:
    """OptimisticConcurrency: a publish whose ``expected_version`` is not the version it read raises ConflictError.

    The operation reads ``/a.md`` at version 5.  Before it publishes, other writes make version 7
    current and GC deletes version 6, so a version numbered from the read would take the free
    number 6 and the compare-and-swap on 7 would move the file back from 7 to 6.
    """
    namespace, principal = await self_admin(
        vfs,
        operations={"read", "write", "delete"},
        admin_name=f"{namespace_name}-admin",
        namespace_name=namespace_name,
    )
    scope = {"namespace_id": namespace.id, "principal_id": principal.id}
    await vfs.write("/src.txt", data=b"copied", **scope)
    for number in range(1, 6):
        await vfs.write("/a.md", data=f"v{number}".encode(), **scope)

    async def publish_two_then_reclaim_the_first() -> None:
        sixth = await vfs.write("/a.md", data=b"v6", **scope)
        await vfs.write("/a.md", data=b"v7", **scope)
        assert await vfs._meta.delete_versions(version_ids=[sixth.id]) == 1

    with (
        _after_first_read(vfs, path="/a.md", interleave=publish_two_then_reclaim_the_first) as ran,
        pytest.raises(ConflictError),
    ):
        await _publish(
            vfs,
            operation=operation,
            ns=namespace.id,
            principal_id=principal.id,
            path="/a.md",
            content=b"stale",
            expected_version=7,
        )

    assert ran
    current = await vfs._meta.get_file(namespace_id=namespace.id, path="/a.md")
    assert current.current_version_number == 7
    assert await vfs.read("/a.md", **scope) == b"v7"


async def check_rollback_to_tombstone_after_move_conflicts(vfs: VFS, *, namespace_name: str) -> None:
    """OptimisticConcurrency: a rollback to a tombstone version is anchored to its file, so a move first raises ConflictError.

    The rollback resolves F at ``/b.md``; a move then takes F to ``/c.md``.  F stays live at ``/c.md``
    and nothing is published at ``/b.md``.
    """
    namespace, principal = await self_admin(
        vfs,
        operations={"read", "write", "delete"},
        admin_name=f"{namespace_name}-admin",
        namespace_name=namespace_name,
    )
    scope = {"namespace_id": namespace.id, "principal_id": principal.id}
    moved = await vfs.write("/b.md", data=b"F1", **scope)
    await vfs.delete("/b.md", **scope)
    await vfs.write("/b.md", data=b"F3", **scope)

    with (
        _after_first_read(vfs, path="/b.md", interleave=lambda: vfs.move(src="/b.md", dst="/c.md", **scope)) as ran,
        pytest.raises(ConflictError),
    ):
        await vfs.rollback("/b.md", target_version=2, **scope)

    assert ran
    current = await vfs._meta.get_file_by_id(file_id=moved.file_id)
    assert (current.path, current.current_version_number, current.is_deleted) == ("/c.md", 3, False)
    assert await vfs._meta.get_file(namespace_id=namespace.id, path="/b.md") is None
