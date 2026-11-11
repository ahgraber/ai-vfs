"""Identity-preserving move behavior."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
import tempfile
from unittest.mock import AsyncMock

from hypothesis import HealthCheck, example, given, settings, strategies as st
from pyleak import no_task_leaks
import pytest
from tests.store_probes import audit_operations, record_store_calls
from tests.vfs_world import self_admin

from vfs.config import VFSConfig
from vfs.errors import (
    ConflictError,
    DestinationExistsError,
    NotFoundError,
    PathRefusedError,
    PermissionDeniedError,
    RetryableTransactionError,
)
from vfs.vfs import VFS


async def _admin_with_read_write_delete(vfs):
    return await self_admin(
        vfs, operations={"read", "write", "delete"}, admin_name="move-admin", namespace_name="move-namespace"
    )


@pytest.mark.asyncio
async def test_move_keeps_identity_history_and_version_numbers(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    for index in range(1, 6):
        await vfs_instance.write(
            "/src/a.py",
            namespace_id=namespace.id,
            data=f"version-{index}".encode(),
            principal_id=principal.id,
        )
    before = await vfs_instance.stat("/src/a.py", namespace_id=namespace.id, principal_id=principal.id)
    before_versions = (
        await vfs_instance.versions("/src/a.py", namespace_id=namespace.id, principal_id=principal.id)
    ).items

    moved = await vfs_instance.move(
        namespace_id=namespace.id,
        src="/src/a.py",
        dst="/dst/a.py",
        principal_id=principal.id,
    )

    after = await vfs_instance.stat("/dst/a.py", namespace_id=namespace.id, principal_id=principal.id)
    after_versions = (
        await vfs_instance.versions("/dst/a.py", namespace_id=namespace.id, principal_id=principal.id)
    ).items
    assert after.id == before.id
    assert after.current_version_number == 5
    assert moved.id == before.current_version_id
    assert [version.id for version in after_versions] == [version.id for version in before_versions]
    assert [version.version_number for version in after_versions] == [5, 4, 3, 2, 1]
    with pytest.raises(NotFoundError):
        await vfs_instance.stat("/src/a.py", namespace_id=namespace.id, principal_id=principal.id)

    next_version = await vfs_instance.write(
        "/dst/a.py", namespace_id=namespace.id, data=b"version-6", principal_id=principal.id
    )
    assert next_version.version_number == 6


@pytest.mark.asyncio
async def test_history_visible_under_new_path(vfs_instance):
    """HistoryVisibleUnderNewPath: versions 5 to 1 under the new path; 5 is the write made after the move."""
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    for index in range(1, 5):
        await vfs_instance.write(
            "/a.md", namespace_id=namespace.id, data=f"version-{index}".encode(), principal_id=principal.id
        )
    await vfs_instance.move(namespace_id=namespace.id, src="/a.md", dst="/b.md", principal_id=principal.id)
    after_move = await vfs_instance.write(
        "/b.md", namespace_id=namespace.id, data=b"after the move", principal_id=principal.id
    )

    history = (await vfs_instance.versions("/b.md", namespace_id=namespace.id, principal_id=principal.id)).items

    assert [version.version_number for version in history] == [5, 4, 3, 2, 1]
    assert history[0].id == after_move.id
    assert (
        await vfs_instance.read("/b.md", namespace_id=namespace.id, version_number=5, principal_id=principal.id)
        == b"after the move"
    )
    assert (
        await vfs_instance.read("/b.md", namespace_id=namespace.id, version_number=1, principal_id=principal.id)
        == b"version-1"
    )


@pytest.mark.asyncio
async def test_move_onto_live_occupant_refused(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/a.md", namespace_id=namespace.id, data=b"source", principal_id=principal.id)
    await vfs_instance.write("/b.md", namespace_id=namespace.id, data=b"occupant", principal_id=principal.id)
    source = await vfs_instance.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)
    occupant = await vfs_instance.stat("/b.md", namespace_id=namespace.id, principal_id=principal.id)

    with pytest.raises(DestinationExistsError):
        await vfs_instance.move(namespace_id=namespace.id, src="/a.md", dst="/b.md", principal_id=principal.id)

    assert (await vfs_instance.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)).id == source.id
    assert (await vfs_instance.stat("/b.md", namespace_id=namespace.id, principal_id=principal.id)).id == occupant.id


@pytest.mark.asyncio
async def test_move_replace_displaces_live_occupant_to_trash(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/a.md", namespace_id=namespace.id, data=b"source", principal_id=principal.id)
    for index in range(3):
        await vfs_instance.write(
            "/b.md",
            namespace_id=namespace.id,
            data=f"occupant-{index}".encode(),
            principal_id=principal.id,
        )
    source = await vfs_instance.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)
    occupant = await vfs_instance.stat("/b.md", namespace_id=namespace.id, principal_id=principal.id)

    await vfs_instance.move(
        namespace_id=namespace.id, src="/a.md", dst="/b.md", principal_id=principal.id, replace=True
    )

    assert (await vfs_instance.stat("/b.md", namespace_id=namespace.id, principal_id=principal.id)).id == source.id
    trash_path = f"/.trash/{occupant.id}/b.md"
    displaced = await vfs_instance.stat(trash_path, namespace_id=namespace.id, principal_id=principal.id)
    assert displaced.id == occupant.id
    assert displaced.former_path == "/b.md"
    assert displaced.is_deleted is False
    assert (
        len((await vfs_instance.versions(trash_path, namespace_id=namespace.id, principal_id=principal.id)).items) == 3
    )


@pytest.mark.asyncio
async def test_move_onto_tombstoned_path_displaces_without_replace(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/a.md", namespace_id=namespace.id, data=b"source", principal_id=principal.id)
    await vfs_instance.write("/b.md", namespace_id=namespace.id, data=b"occupant", principal_id=principal.id)
    occupant = await vfs_instance.stat("/b.md", namespace_id=namespace.id, principal_id=principal.id)
    await vfs_instance.delete("/b.md", namespace_id=namespace.id, principal_id=principal.id)

    await vfs_instance.move(namespace_id=namespace.id, src="/a.md", dst="/b.md", principal_id=principal.id)

    trash_path = f"/.trash/{occupant.id}/b.md"
    displaced = await vfs_instance._meta.get_file(namespace_id=namespace.id, path=trash_path)
    assert displaced is not None
    assert displaced.id == occupant.id
    assert displaced.is_deleted is True
    assert displaced.former_path == "/b.md"
    assert (
        len((await vfs_instance.versions(trash_path, namespace_id=namespace.id, principal_id=principal.id)).items) == 2
    )


@pytest.mark.asyncio
async def test_subtree_move(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    source_paths = ["/notes/a.md", "/notes/b.md", "/notes/deep/c.md"]
    identities = {}
    for path in source_paths:
        await vfs_instance.write(path, namespace_id=namespace.id, data=b"v1", principal_id=principal.id)
        await vfs_instance.write(path, namespace_id=namespace.id, data=b"v2", principal_id=principal.id)
        identities[path] = (await vfs_instance.stat(path, namespace_id=namespace.id, principal_id=principal.id)).id

    await vfs_instance.move(namespace_id=namespace.id, src="/notes/", dst="/archive/notes/", principal_id=principal.id)

    for source_path in source_paths:
        destination = "/archive/notes/" + source_path.removeprefix("/notes/")
        moved = await vfs_instance.stat(destination, namespace_id=namespace.id, principal_id=principal.id)
        assert moved.id == identities[source_path]
        assert [
            version.version_number
            for version in (
                await vfs_instance.versions(destination, namespace_id=namespace.id, principal_id=principal.id)
            ).items
        ] == [2, 1]
        with pytest.raises(NotFoundError):
            await vfs_instance.stat(source_path, namespace_id=namespace.id, principal_id=principal.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("small_page_vfs", [{"page_size": 1, "page_max": 2}], indirect=True)
async def test_subtree_move_spanning_several_listing_pages(small_page_vfs):
    """A subtree larger than ``page_max`` is listed page by page, so an occupant under a late page is displaced."""
    vfs = small_page_vfs
    namespace, principal = await _admin_with_read_write_delete(vfs)
    names = ["a.md", "b.md", "c.md", "d/e.md", "f.md"]
    for name in names:
        await vfs.write(f"/src/{name}", namespace_id=namespace.id, data=name.encode(), principal_id=principal.id)
    await vfs.write("/dst/f.md", namespace_id=namespace.id, data=b"occupant", principal_id=principal.id)

    await vfs.move(namespace_id=namespace.id, src="/src/", dst="/dst/", principal_id=principal.id, replace=True)

    trash = [
        file.path
        async for file in vfs.iter_list(
            "/.trash/", namespace_id=namespace.id, recursive=True, principal_id=principal.id
        )
    ]
    assert len(trash) == 1
    assert await vfs.read(trash[0], namespace_id=namespace.id, principal_id=principal.id) == b"occupant"
    for name in names:
        assert await vfs.read(f"/dst/{name}", namespace_id=namespace.id, principal_id=principal.id) == name.encode()
        with pytest.raises(NotFoundError):
            await vfs.stat(f"/src/{name}", namespace_id=namespace.id, principal_id=principal.id)


@pytest.mark.asyncio
async def test_subtree_move_refused_by_one_occupant_changes_nothing(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/notes/a.md", namespace_id=namespace.id, data=b"a", principal_id=principal.id)
    await vfs_instance.write("/notes/b.md", namespace_id=namespace.id, data=b"b", principal_id=principal.id)
    await vfs_instance.write(
        "/archive/notes/b.md", namespace_id=namespace.id, data=b"occupied", principal_id=principal.id
    )

    with pytest.raises(DestinationExistsError):
        await vfs_instance.move(
            namespace_id=namespace.id, src="/notes/", dst="/archive/notes/", principal_id=principal.id
        )

    assert await vfs_instance.read("/notes/a.md", namespace_id=namespace.id, principal_id=principal.id) == b"a"
    assert await vfs_instance.read("/notes/b.md", namespace_id=namespace.id, principal_id=principal.id) == b"b"
    assert (
        await vfs_instance.read("/archive/notes/b.md", namespace_id=namespace.id, principal_id=principal.id)
        == b"occupied"
    )


@pytest.mark.asyncio
async def test_move_atomic_on_failure(vfs_instance, monkeypatch):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/notes/a.md", namespace_id=namespace.id, data=b"a", principal_id=principal.id)
    await vfs_instance.write("/notes/b.md", namespace_id=namespace.id, data=b"b", principal_id=principal.id)

    async def fail_after_first_rename(*, namespace_id, src, dst):
        source = await vfs_instance._meta.get_file(namespace_id=namespace_id, path="/notes/a.md")
        await vfs_instance._meta.rename_file(file_id=source.id, src=source.path, dst="/archive/a.md")
        raise RuntimeError("injected rename failure")

    monkeypatch.setattr(vfs_instance._meta, "rename_dir", fail_after_first_rename)

    with pytest.raises(RuntimeError, match="injected rename failure"):
        await vfs_instance.move(namespace_id=namespace.id, src="/notes/", dst="/archive/", principal_id=principal.id)

    assert await vfs_instance.read("/notes/a.md", namespace_id=namespace.id, principal_id=principal.id) == b"a"
    assert await vfs_instance.read("/notes/b.md", namespace_id=namespace.id, principal_id=principal.id) == b"b"
    assert await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/archive/a.md") is None


@pytest.mark.asyncio
async def test_concurrent_moves_on_one_sqlite_file(tmp_path):
    """ConcurrentMovesOnOneSqliteFile: two instances move one file at once; the second acts as if it ran after."""

    def instance() -> VFS:
        return VFS(
            VFSConfig(
                metadata_store_uri=f"sqlite:///{tmp_path / 'shared.db'}",
                blob_store_uri=f"file://{tmp_path / 'blobs'}/",
                otel_enabled=False,
            )
        )

    first, second = instance(), instance()
    await first.initialize()
    await second.initialize()
    try:
        namespace, principal = await _admin_with_read_write_delete(first)
        scope = {"namespace_id": namespace.id, "principal_id": principal.id}
        for index in range(1, 4):
            await first.write("/a.md", data=f"version-{index}".encode(), **scope)
        before = await first.stat("/a.md", **scope)
        history = [version.id for version in (await first.versions("/a.md", **scope)).items]

        # Record when each instance enters and leaves a transaction, to show the moves overlapped.
        events: list[str] = []
        for vfs in (first, second):
            transaction = vfs._meta.transaction

            @contextlib.asynccontextmanager
            async def recorded(transaction=transaction):
                events.append("enter")
                try:
                    async with transaction():
                        yield
                finally:
                    events.append("exit")

            vfs._meta.transaction = recorded

        async with no_task_leaks(action="raise"):
            outcomes = await asyncio.gather(
                first.move(src="/a.md", dst="/b.md", **scope),
                second.move(src="/a.md", dst="/c.md", **scope),
                return_exceptions=True,
            )

        failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
        assert len(failures) == 1
        assert isinstance(failures[0], NotFoundError), repr(failures[0])
        assert str(failures[0]).endswith(":/a.md"), repr(failures[0])
        assert events[:2] == ["enter", "enter"], events
        destination = "/b.md" if outcomes[1] is failures[0] else "/c.md"
        loser = "/c.md" if destination == "/b.md" else "/b.md"
        after = await second.stat(destination, **scope)
        assert (after.id, after.current_version_number) == (before.id, 3)
        assert [version.id for version in (await second.versions(destination, **scope)).items] == history
        assert await second._meta.get_file(namespace_id=namespace.id, path="/a.md") is None
        assert await second._meta.get_file(namespace_id=namespace.id, path=loser) is None
    finally:
        await first.close()
        await second.close()


@pytest.mark.asyncio
async def test_move_source_concurrently_renamed(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/a.md", namespace_id=namespace.id, data=b"source", principal_id=principal.id)
    source = await vfs_instance.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)
    await vfs_instance._meta.rename_file(file_id=source.id, src="/a.md", dst="/c.md")

    with pytest.raises(NotFoundError):
        await vfs_instance.move(namespace_id=namespace.id, src="/a.md", dst="/b.md", principal_id=principal.id)

    assert await vfs_instance.read("/c.md", namespace_id=namespace.id, principal_id=principal.id) == b"source"
    assert await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/b.md") is None


@pytest.mark.asyncio
async def test_move_nonexistent_source(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)

    with pytest.raises(NotFoundError):
        await vfs_instance.move(
            namespace_id=namespace.id, src="/missing.md", dst="/destination.md", principal_id=principal.id
        )

    assert await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/destination.md") is None


@pytest.mark.asyncio
async def test_untranslated_driver_error_not_retried(vfs_instance, monkeypatch):
    """UntranslatedDriverErrorNotRetried: an error carrying SQLSTATE 40001 that no store translated runs once."""
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/a.md", namespace_id=namespace.id, data=b"source", principal_id=principal.id)

    class SerializationError(RuntimeError):
        sqlstate = "40001"

    rename = AsyncMock(side_effect=SerializationError("untranslated"))
    monkeypatch.setattr(vfs_instance._meta, "rename_file", rename)

    with pytest.raises(SerializationError):
        await vfs_instance.move(namespace_id=namespace.id, src="/a.md", dst="/b.md", principal_id=principal.id)

    assert rename.await_count == 1


@pytest.mark.asyncio
async def test_move_retry_attempts_run_out(vfs_instance, monkeypatch):
    """MoveRetryAttemptsRunOut: a move that fails retryably every time raises the error after a bounded number
    of attempts, more than one, and leaves the file where it was with no move audited."""
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/a.md", namespace_id=namespace.id, data=b"source", principal_id=principal.id)
    rename = AsyncMock(side_effect=RetryableTransactionError("deadlock"))
    monkeypatch.setattr(vfs_instance._meta, "rename_file", rename)

    with pytest.raises(RetryableTransactionError):
        await vfs_instance.move(namespace_id=namespace.id, src="/a.md", dst="/b.md", principal_id=principal.id)

    assert rename.await_count > 1
    assert await vfs_instance.read("/a.md", namespace_id=namespace.id, principal_id=principal.id) == b"source"
    assert await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/b.md") is None
    assert "move" not in await audit_operations(vfs_instance, namespace_id=namespace.id)


@pytest.mark.asyncio
async def test_third_party_store_gets_move_retry(tmp_path):
    """ThirdPartyStoreGetsMoveRetry: a store outside the SQL family that raises the protocol error gets the retry."""
    from tests.protocol_only_stores import protocol_only_vfs

    vfs = await protocol_only_vfs(tmp_path)
    store = vfs._meta
    try:
        namespace, principal = await _admin_with_read_write_delete(vfs)
        await vfs.write("/a.md", namespace_id=namespace.id, data=b"one", principal_id=principal.id)
        await vfs.write("/a.md", namespace_id=namespace.id, data=b"two", principal_id=principal.id)
        file_id = (await vfs.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)).id
        real_rename = store.rename_file
        attempts = 0

        async def fail_first_attempt(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RetryableTransactionError("serialization failure")
            await real_rename(*args, **kwargs)

        store.rename_file = fail_first_attempt

        await vfs.move(namespace_id=namespace.id, src="/a.md", dst="/b.md", principal_id=principal.id)

        moved = await vfs.stat("/b.md", namespace_id=namespace.id, principal_id=principal.id)
        history = (await vfs.versions("/b.md", namespace_id=namespace.id, principal_id=principal.id)).items
        assert (attempts, moved.id) == (2, file_id)
        assert [version.version_number for version in history] == [2, 1]
        operations = await audit_operations(vfs, namespace_id=namespace.id, store=store._inner)
        assert operations.count("move") == 1
    finally:
        await vfs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("src", "dst"),
    [("/a.md", "/dir/"), ("/notes/", "/archive")],
    ids=["file-onto-directory-form", "directory-onto-file-form"],
)
async def test_move_rejects_mismatched_source_and_destination_forms(vfs_instance, src, dst):
    """MoveFile: a file moves to a file path and a directory prefix to a directory prefix.

    A mismatch would store a trailing slash in a file path, or splice ``/archive`` and
    ``a.md`` into ``/archivea.md``.
    """
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/a.md", namespace_id=namespace.id, data=b"a", principal_id=principal.id)
    await vfs_instance.write("/notes/a.md", namespace_id=namespace.id, data=b"a", principal_id=principal.id)

    with pytest.raises(PathRefusedError, match="directory"):
        await vfs_instance.move(namespace_id=namespace.id, src=src, dst=dst, principal_id=principal.id)

    listed, _ = await vfs_instance._meta.list_dir(
        namespace_id=namespace.id, directory="/", recursive=True, limit=10_000
    )
    assert {file.path for file in listed} == {"/a.md", "/notes/a.md"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("src", "dst"),
    [("/", "/x/"), ("/x/", "/x/y/"), ("/x/", "/x/")],
    ids=["root-into-child", "directory-into-own-child", "directory-onto-itself"],
)
async def test_move_rejects_a_destination_inside_its_own_source(vfs_instance, monkeypatch, src, dst):
    """MoveFile: a directory cannot move into its own subtree; from ``/`` that would also
    carry the reserved trash out of ``/.trash/``."""
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/x/a.md", namespace_id=namespace.id, data=b"a", principal_id=principal.id)
    await vfs_instance.write("/b.md", namespace_id=namespace.id, data=b"b", principal_id=principal.id)
    await vfs_instance.move(
        namespace_id=namespace.id, src="/x/a.md", dst="/b.md", principal_id=principal.id, replace=True
    )
    before = {(file.path, file.former_path) for file in await _all_files(vfs_instance, namespace_id=namespace.id)}
    check_permission = AsyncMock(side_effect=AssertionError("permission check must not run"))
    monkeypatch.setattr(vfs_instance, "_require_perm", check_permission)

    with pytest.raises(PathRefusedError, match="inside its own source"):
        await vfs_instance.move(namespace_id=namespace.id, src=src, dst=dst, principal_id=principal.id)

    check_permission.assert_not_awaited()
    assert {
        (file.path, file.former_path) for file in await _all_files(vfs_instance, namespace_id=namespace.id)
    } == before


async def _admin_with_admin_read_write_delete(vfs):
    return await self_admin(
        vfs, operations={"admin", "read", "write", "delete"}, admin_name="move-owner", namespace_name="owned-namespace"
    )


async def _restricted_agent(vfs, *, namespace_id, admin_id, grants):
    agent = await vfs.create_principal("restricted-agent")
    for prefix, operations in grants.items():
        await vfs.grant(
            grantor_id=admin_id,
            grantee_id=agent.id,
            namespace_id=namespace_id,
            path_prefix=prefix,
            operations=operations,
        )
    return agent


_FULL = {"read", "write", "delete"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("grants", "restricted_file"),
    [
        ({"/notes/": _FULL, "/notes/private/": {"write"}, "/out/": _FULL}, "/notes/private/s.md"),
        ({"/notes/": _FULL, "/notes/private/": {"read", "write"}, "/out/": _FULL}, "/notes/private/s.md"),
        ({"/notes/": _FULL, "/notes/private/": {"write"}, "/out/": _FULL}, None),
        ({"/notes/": _FULL, "/out/": _FULL, "/out/private/": {"read"}}, None),
    ],
    ids=["source-member-unreadable", "source-member-undeletable", "restricted-area-empty", "destination-unwritable"],
)
async def test_subtree_move_refused_unless_grants_are_uniform_over_both_subtrees(
    vfs_instance, grants, restricted_file
):
    """MoveFile: a directory move needs read and delete across the whole source subtree and
    write across the whole destination subtree. The decision reads only the principal's
    grants, so it refuses even when the restricted area holds no file, and the error names
    no restricted path."""
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write("/notes/a.md", namespace_id=namespace.id, data=b"a", principal_id=admin.id)
    if restricted_file is not None:
        await vfs_instance.write(restricted_file, namespace_id=namespace.id, data=b"secret", principal_id=admin.id)
    before = {(file.path, file.id) for file in await _all_files(vfs_instance, namespace_id=namespace.id)}
    agent = await _restricted_agent(vfs_instance, namespace_id=namespace.id, admin_id=admin.id, grants=grants)

    with pytest.raises(PermissionDeniedError) as raised:
        await vfs_instance.move(namespace_id=namespace.id, src="/notes/", dst="/out/", principal_id=agent.id)

    assert "private" not in str(raised.value)
    assert {(file.path, file.id) for file in await _all_files(vfs_instance, namespace_id=namespace.id)} == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "grants",
    [{"/notes/": {"read", "write"}, "/out/": _FULL}, {"/notes/": _FULL, "/out/": {"read"}}],
    ids=["source-fails", "destination-fails"],
)
async def test_subtree_move_refusal_names_both_prefixes_from_one_grants_read(vfs_instance, monkeypatch, grants):
    """MoveFile: one refusal covers both subtrees, whichever side the grants fail on, and the
    decision reads the principal's grants once."""
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write("/notes/a.md", namespace_id=namespace.id, data=b"a", principal_id=admin.id)
    agent = await _restricted_agent(vfs_instance, namespace_id=namespace.id, admin_id=admin.id, grants=grants)
    calls = record_store_calls(vfs_instance, monkeypatch=monkeypatch)

    with pytest.raises(PermissionDeniedError) as raised:
        await vfs_instance.move(namespace_id=namespace.id, src="/notes/", dst="/out/", principal_id=agent.id)

    assert str(raised.value) == (
        f"Principal {agent.id!r} lacks read and delete across {namespace.id}:/notes/ "
        f"or write across {namespace.id}:/out/"
    )
    assert [name for name, _inside in calls] == ["metadata.get_permissions"]


@pytest.mark.asyncio
async def test_subtree_move_allowed_when_narrower_grants_keep_the_needed_operations(vfs_instance):
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write("/notes/private/s.md", namespace_id=namespace.id, data=b"s", principal_id=admin.id)
    agent = await _restricted_agent(
        vfs_instance,
        namespace_id=namespace.id,
        admin_id=admin.id,
        grants={"/notes/": _FULL, "/notes/private/": {"read", "delete"}, "/out/": {"read", "write"}},
    )

    await vfs_instance.move(namespace_id=namespace.id, src="/notes/", dst="/out/", principal_id=agent.id)

    assert await vfs_instance.read("/out/private/s.md", namespace_id=namespace.id, principal_id=agent.id) == b"s"


async def _all_files(vfs, *, namespace_id):
    listed, _ = await vfs._meta.list_dir(
        namespace_id=namespace_id, directory="/", recursive=True, include_trash=True, limit=10_000
    )
    return listed


@pytest.mark.asyncio
async def test_subtree_replace_move_displaces_each_occupied_destination(vfs_instance):
    """MoveFile subtree + replace: every occupied destination's owner goes to the trash."""
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/src/a.md", namespace_id=namespace.id, data=b"new-a", principal_id=principal.id)
    await vfs_instance.write("/src/b.md", namespace_id=namespace.id, data=b"new-b", principal_id=principal.id)
    await vfs_instance.write("/dst/a.md", namespace_id=namespace.id, data=b"old-a", principal_id=principal.id)
    occupant = await vfs_instance.stat("/dst/a.md", namespace_id=namespace.id, principal_id=principal.id)

    await vfs_instance.move(
        namespace_id=namespace.id, src="/src/", dst="/dst/", principal_id=principal.id, replace=True
    )

    trashed = await vfs_instance.stat(
        f"/.trash/{occupant.id}/a.md", namespace_id=namespace.id, principal_id=principal.id
    )
    assert await vfs_instance.read("/dst/a.md", namespace_id=namespace.id, principal_id=principal.id) == b"new-a"
    assert await vfs_instance.read("/dst/b.md", namespace_id=namespace.id, principal_id=principal.id) == b"new-b"
    assert (trashed.id, trashed.former_path) == (occupant.id, "/dst/a.md")


@pytest.mark.asyncio
async def test_subtree_move_onto_live_occupant_without_replace_changes_nothing(vfs_instance):
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    await vfs_instance.write("/src/a.md", namespace_id=namespace.id, data=b"new-a", principal_id=principal.id)
    await vfs_instance.write("/dst/a.md", namespace_id=namespace.id, data=b"old-a", principal_id=principal.id)

    with pytest.raises(DestinationExistsError):
        await vfs_instance.move(namespace_id=namespace.id, src="/src/", dst="/dst/", principal_id=principal.id)

    assert await vfs_instance.read("/src/a.md", namespace_id=namespace.id, principal_id=principal.id) == b"new-a"
    assert await vfs_instance.read("/dst/a.md", namespace_id=namespace.id, principal_id=principal.id) == b"old-a"


# Segments mix case variants and SQL ``LIKE`` wildcards so a store prefix match that folds
# case or treats ``_``/``%`` as wildcards moves a file the caller did not select.
_MOVE_SEGMENTS = st.sampled_from(["a", "A", "b", "a_", "a%", "ab"])
_MOVE_PATHS = st.lists(_MOVE_SEGMENTS, min_size=1, max_size=3).map(lambda segments: "/" + "/".join(segments) + ".md")
_MOVE_DESTINATION = "/moved/"


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    paths=st.sets(_MOVE_PATHS, min_size=1, max_size=10),
    source_prefix=st.lists(_MOVE_SEGMENTS, min_size=1, max_size=2).map(
        lambda segments: "/" + "/".join(segments) + "/"
    ),
)
@example(paths={"/a/x.md", "/A/y.md"}, source_prefix="/a/")
@pytest.mark.asyncio
async def test_subtree_move_relocates_exactly_the_files_under_the_source_prefix(paths, source_prefix):
    """MoveFile: a subtree move renames every file whose path starts with the source prefix,
    byte-for-byte, and no other file."""
    selected = {path for path in paths if path.startswith(source_prefix)}
    expected = {_MOVE_DESTINATION + path[len(source_prefix) :] if path in selected else path for path in paths}
    with tempfile.TemporaryDirectory() as tmp:
        vfs = VFS(
            VFSConfig(
                metadata_store_uri=f"sqlite:///{Path(tmp) / 'meta.db'}",
                blob_store_uri=f"file://{Path(tmp) / 'blobs'}/",
                otel_enabled=False,
            )
        )
        await vfs.initialize()
        try:
            namespace, principal = await _admin_with_read_write_delete(vfs)
            for path in paths:
                await vfs.write(path, namespace_id=namespace.id, data=b"x", principal_id=principal.id)

            if selected:
                await vfs.move(
                    namespace_id=namespace.id, src=source_prefix, dst=_MOVE_DESTINATION, principal_id=principal.id
                )
            else:
                with pytest.raises(NotFoundError):
                    await vfs.move(
                        namespace_id=namespace.id, src=source_prefix, dst=_MOVE_DESTINATION, principal_id=principal.id
                    )

            listed, _ = await vfs._meta.list_dir(
                namespace_id=namespace.id, directory="/", recursive=True, limit=10_000
            )
        finally:
            await vfs.close()

    assert {file.path for file in listed} == expected


def test_retryable_transaction_error_is_a_conflict_error():
    """MetadataTransactions: the retry signal is a ``ConflictError`` that callers import from ``vfs``."""
    import vfs
    from vfs.errors import RetryableTransactionError

    assert issubclass(RetryableTransactionError, ConflictError)
    assert vfs.RetryableTransactionError is RetryableTransactionError
    assert "RetryableTransactionError" in vfs.__all__


@pytest.mark.asyncio
@pytest.mark.parametrize(("src", "dst"), [("/a/", "/b"), ("/a", "/b/")])
async def test_move_with_mismatched_slash_forms_refused(vfs_no_audit, src, dst):
    """MoveFile: a source and destination that differ in a trailing slash are refused before any permission check."""
    with pytest.raises(PathRefusedError, match="both be directory prefixes"):
        await vfs_no_audit.move(namespace_id="ns", src=src, dst=dst, principal_id="p")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("src", "dst", "rival_src", "occupied"),
    [
        ("/a.md", "/b.md", "/c.md", "/b.md"),
        ("/a.md", "/b.md", "/a.md", "/b.md"),
        ("/src/", "/dst/", "/other/", "/dst/x.md"),
        ("/src/", "/dst/", "/src/", "/dst/x.md"),
    ],
    ids=["file", "file-same-source", "directory", "directory-same-source"],
)
async def test_refused_move_does_not_audit_a_rival_move(vfs_instance, monkeypatch, src, dst, rival_src, occupied):
    """MoveFile: a move refused for a live destination audits nothing, even when a rival replace move then lands.

    The rival ``replace`` move lands the first time the refused move reads the store after
    refusing.  A refused move that reads nothing more sees the same store as one that returned
    before the rival, so the rival then runs after it.  Either way, only the rival's move is audited.
    """
    namespace, principal = await _admin_with_read_write_delete(vfs_instance)
    source_file = f"{src}x.md" if src.endswith("/") else src
    rival_file = f"{rival_src}x.md" if rival_src.endswith("/") else rival_src
    for path in (source_file, occupied, rival_file):
        await vfs_instance.write(path, namespace_id=namespace.id, data=path.encode(), principal_id=principal.id)
    real_get_file_by_id = vfs_instance._meta.get_file_by_id
    rival_moved = False

    async def rival_move() -> None:
        nonlocal rival_moved
        rival_moved = True
        await vfs_instance.move(
            namespace_id=namespace.id, src=rival_src, dst=dst, principal_id=principal.id, replace=True
        )

    async def rival_moves_first(*, file_id):
        if not rival_moved:
            await rival_move()
        return await real_get_file_by_id(file_id=file_id)

    monkeypatch.setattr(vfs_instance._meta, "get_file_by_id", rival_moves_first)

    with pytest.raises(DestinationExistsError):
        await vfs_instance.move(namespace_id=namespace.id, src=src, dst=dst, principal_id=principal.id)
    if not rival_moved:
        await rival_move()

    assert (await audit_operations(vfs_instance, namespace_id=namespace.id)).count("move") == 1
