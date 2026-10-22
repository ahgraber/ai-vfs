"""Tests for SQLiteMetadataStore."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import sqlite3

from pyleak import no_task_leaks
import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import update
from tests import store_collection_contract, transaction_contract
from tests.store_builders import create_file, make_version, utc_now

from vfs.errors import ConflictError, DestinationExistsError, RetryableTransactionError
from vfs.models import (
    AuditEvent,
    FileMeta,
    FullTextMatchMode,
    Permission,
    RetentionPolicy,
    VersionMeta,
)
from vfs.protocols.metadata import MetadataStore
from vfs.stores import sql_metadata as sql_metadata_module
from vfs.stores.schema import blobs, database_utc_iso
from vfs.stores.sqlite_metadata import SQLiteMetadataStore


def _version(
    ns: str, *, file_id: str, num: int, content_hash: str = "hash1", is_tombstone: bool = False
) -> VersionMeta:
    return make_version(
        ns,
        file_id=file_id,
        num=num,
        content_hash=content_hash,
        is_tombstone=is_tombstone,
        size=42,
        created_by="principal1",
    )


class TestSQLiteMetadataStoreSchema:
    """Schema and initialization."""

    @pytest.mark.asyncio
    async def test_initialize_creates_tables(self, sqlite_store):
        rows = await sqlite_store._execute_fetchall("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        table_names = {row[0] for row in rows}
        expected = {
            "namespaces",
            "principals",
            "files",
            "versions",
            "permissions",
            "audit_events",
            "names",
        }
        assert expected.issubset(table_names)


class TestFileAndVersionOps:
    """File and version operations with CAS."""

    @pytest.mark.asyncio
    async def test_put_and_get_file(self, sqlite_store):
        now = utc_now()
        meta = FileMeta(
            namespace_id="ns1",
            path="/src/a.py",
            current_version_id="v1",
            current_version_number=1,
            created_at=now,
            updated_at=now,
        )
        await sqlite_store.put_file(file=meta)
        result = await sqlite_store.get_file(namespace_id="ns1", path="/src/a.py")
        assert result is not None
        assert result.path == "/src/a.py"

    @pytest.mark.asyncio
    async def test_get_file_missing(self, sqlite_store):
        result = await sqlite_store.get_file(namespace_id="ns1", path="/nonexistent")
        assert result is None

    @pytest.mark.asyncio
    async def test_versions_keyed_by_file_identity(self, sqlite_store):
        now = utc_now()
        file_meta = FileMeta(
            namespace_id="ns1",
            path="/before.py",
            current_version_id="",
            current_version_number=0,
            created_at=now,
            updated_at=now,
        )
        await sqlite_store.put_file(file=file_meta)
        version = VersionMeta(
            id="version-1",
            file_id=file_meta.id,
            namespace_id="ns1",
            version_number=1,
            content_hash="hash-1",
            size=1,
            created_at=now,
            created_by="principal1",
        )
        await sqlite_store.put_version(version=version)

        await sqlite_store.rename_file(file_id=file_meta.id, src="/before.py", dst="/after.py")

        fetched = await sqlite_store.get_version(file_id=file_meta.id, version_number=1)
        assert fetched is not None
        assert fetched.file_id == file_meta.id

    @pytest.mark.asyncio
    async def test_path_owned_by_one_file(self, sqlite_store):
        now = utc_now()
        first = FileMeta(
            namespace_id="ns1",
            path="/owned.py",
            current_version_id="v1",
            current_version_number=1,
            created_at=now,
            updated_at=now,
            is_deleted=True,
        )
        second = first.model_copy(update={"id": "different-owner"})
        await sqlite_store.put_file(file=first)

        with pytest.raises(DestinationExistsError):
            await sqlite_store.put_file(file=second)

        assert (await sqlite_store.get_file(namespace_id="ns1", path="/owned.py")).id == first.id

    @pytest.mark.asyncio
    async def test_rename_cas_on_source_path(self, sqlite_store):
        now = utc_now()
        file_meta = FileMeta(
            namespace_id="ns1",
            path="/a.py",
            current_version_id="v1",
            current_version_number=1,
            created_at=now,
            updated_at=now,
        )
        await sqlite_store.put_file(file=file_meta)
        await sqlite_store.rename_file(file_id=file_meta.id, src="/a.py", dst="/c.py")

        with pytest.raises(ConflictError):
            await sqlite_store.rename_file(file_id=file_meta.id, src="/a.py", dst="/b.py")

        assert (await sqlite_store.get_file_by_id(file_id=file_meta.id)).path == "/c.py"

    @pytest.mark.asyncio
    async def test_rename_onto_owned_path_raises_destination_exists(self, sqlite_store):
        now = utc_now()

        def _file(path: str) -> FileMeta:
            return FileMeta(
                namespace_id="ns1",
                path=path,
                current_version_id="v1",
                current_version_number=1,
                created_at=now,
                updated_at=now,
            )

        source = _file("/source.py")
        destination = _file("/destination.py")
        await sqlite_store.put_file(file=source)
        await sqlite_store.put_file(file=destination)

        with pytest.raises(DestinationExistsError):
            await sqlite_store.rename_file(file_id=source.id, src=source.path, dst=destination.path)

        assert (await sqlite_store.get_file_by_id(file_id=source.id)).path == source.path

    @pytest.mark.asyncio
    async def test_list_dir_non_recursive(self, sqlite_store):
        now = utc_now()
        for p in ["/src/a.py", "/src/b.py", "/src/sub/c.py"]:
            await sqlite_store.put_file(
                file=FileMeta(
                    namespace_id="ns1",
                    path=p,
                    current_version_id="v1",
                    current_version_number=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        results, _ = await sqlite_store.list_dir(namespace_id="ns1", directory="/src/", recursive=False, limit=10_000)
        paths = {r.path for r in results}
        assert paths == {"/src/a.py", "/src/b.py"}

    @pytest.mark.asyncio
    async def test_list_dir_recursive(self, sqlite_store):
        now = utc_now()
        for p in ["/src/a.py", "/src/b.py", "/src/sub/c.py"]:
            await sqlite_store.put_file(
                file=FileMeta(
                    namespace_id="ns1",
                    path=p,
                    current_version_id="v1",
                    current_version_number=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        results, _ = await sqlite_store.list_dir(namespace_id="ns1", directory="/src/", recursive=True, limit=10_000)
        paths = {r.path for r in results}
        assert paths == {"/src/a.py", "/src/b.py", "/src/sub/c.py"}

    @pytest.mark.asyncio
    async def test_list_dir_paged_250_by_100(self, sqlite_store):
        now = utc_now()
        for index in range(250):
            await sqlite_store.put_file(
                file=FileMeta(
                    namespace_id="ns1",
                    path=f"/src/{index:03}.py",
                    current_version_id="v1",
                    current_version_number=1,
                    created_at=now,
                    updated_at=now,
                )
            )

        paths: list[str] = []
        after = None
        while True:
            entries, has_more = await sqlite_store.list_dir(
                namespace_id="ns1", directory="/src/", recursive=False, after=after, limit=100
            )
            paths.extend(entry.path for entry in entries)
            if not has_more:
                break
            after = entries[-1].path

        assert paths == [f"/src/{index:03}.py" for index in range(250)]
        assert len(paths) == len(set(paths))

    @pytest.mark.asyncio
    async def test_list_dir_non_recursive_uses_parent_path(self, sqlite_store):
        now = utc_now()
        for path in ["/src/a.py", "/src/sub/b.py"]:
            await sqlite_store.put_file(
                file=FileMeta(
                    namespace_id="ns1",
                    path=path,
                    current_version_id="v1",
                    current_version_number=1,
                    created_at=now,
                    updated_at=now,
                )
            )

        entries, has_more = await sqlite_store.list_dir(namespace_id="ns1", directory="/src/", limit=100)
        plan = await sqlite_store._execute_fetchall(
            "EXPLAIN QUERY PLAN SELECT * FROM files WHERE namespace_id=? AND parent_path=?",
            params=("ns1", "/src"),
        )

        assert [entry.path for entry in entries] == ["/src/a.py"]
        assert has_more is False
        assert any("idx_files_ns_parent" in str(row[-1]) for row in plan)

    @pytest.mark.asyncio
    async def test_put_version_first(self, sqlite_store):
        file_meta = await create_file(sqlite_store, ns="ns1", path="/a.py")
        v = _version("ns1", file_id=file_meta.id, num=1)
        await sqlite_store.put_version(version=v, expected_version=None)
        f = await sqlite_store.get_file(namespace_id="ns1", path="/a.py")
        assert f is not None
        assert f.current_version_number == 1

    @pytest.mark.asyncio
    async def test_put_version_cas_ok(self, sqlite_store):
        file_meta = await create_file(sqlite_store, ns="ns1", path="/a.py")
        v1 = _version("ns1", file_id=file_meta.id, num=1)
        await sqlite_store.put_version(version=v1, expected_version=None)
        v2 = _version("ns1", file_id=file_meta.id, num=2)
        await sqlite_store.put_version(version=v2, expected_version=1)
        f = await sqlite_store.get_file(namespace_id="ns1", path="/a.py")
        assert f.current_version_number == 2

    @pytest.mark.asyncio
    async def test_put_version_cas_conflict(self, sqlite_store):
        file_meta = await create_file(sqlite_store, ns="ns1", path="/a.py")
        v1 = _version("ns1", file_id=file_meta.id, num=1)
        await sqlite_store.put_version(version=v1, expected_version=None)
        v2 = _version("ns1", file_id=file_meta.id, num=2)
        with pytest.raises(ConflictError):
            await sqlite_store.put_version(version=v2, expected_version=99)

    @pytest.mark.asyncio
    async def test_put_version_cas_conflict_no_orphan(self, sqlite_store):
        """Failed CAS must not leave an orphaned version row."""
        file_meta = await create_file(sqlite_store, ns="ns1", path="/a.py")
        v1 = _version("ns1", file_id=file_meta.id, num=1)
        await sqlite_store.put_version(version=v1, expected_version=None)
        v2 = _version("ns1", file_id=file_meta.id, num=2)
        with pytest.raises(ConflictError):
            await sqlite_store.put_version(version=v2, expected_version=99)
        # Trigger an auto-commit via an unrelated operation to confirm the
        # failed insert was never staged.
        await sqlite_store.get_file(namespace_id="ns1", path="/a.py")
        versions = (await sqlite_store.list_versions(file_id=file_meta.id, limit=10_000))[0]
        assert len(versions) == 1
        assert versions[0].version_number == 1

    @pytest.mark.asyncio
    async def test_put_version_cas_conflict_at_write_site(self, sqlite_store):
        """MetadataCASSemantics/CASConflictDetected: a file at version 5 rejects an
        expected_version=3 write at the `WHERE current_version_number = ?` write site,
        leaving the pointer at 5 and inserting no orphan version row."""
        file_meta = await create_file(sqlite_store, ns="ns1", path="/a.py")
        for i in range(1, 6):
            v = _version("ns1", file_id=file_meta.id, num=i, content_hash=f"h{i}")
            await sqlite_store.put_version(version=v, expected_version=None if i == 1 else i - 1)
        stale = _version("ns1", file_id=file_meta.id, num=6, content_hash="h6")
        with pytest.raises(ConflictError):
            await sqlite_store.put_version(version=stale, expected_version=3)
        # Pointer unchanged and the rejected write left no version row behind.
        f = await sqlite_store.get_file(namespace_id="ns1", path="/a.py")
        assert f.current_version_number == 5
        versions = (await sqlite_store.list_versions(file_id=file_meta.id, limit=100))[0]
        assert len(versions) == 5
        assert stale.id not in {v.id for v in versions}

    @pytest.mark.asyncio
    async def test_list_dir_excludes_deleted(self, sqlite_store):
        await store_collection_contract.check_list_dir_excludes_deleted(sqlite_store)

    @pytest.mark.asyncio
    async def test_get_version_latest(self, sqlite_store):
        await store_collection_contract.check_get_version_latest(sqlite_store)

    @pytest.mark.asyncio
    async def test_get_version_by_number(self, sqlite_store):
        file_meta = await create_file(sqlite_store, ns="ns1", path="/a.py")
        v1 = _version("ns1", file_id=file_meta.id, num=1, content_hash="h1")
        v2 = _version("ns1", file_id=file_meta.id, num=2, content_hash="h2")
        await sqlite_store.put_version(version=v1, expected_version=None)
        await sqlite_store.put_version(version=v2, expected_version=1)
        result = await sqlite_store.get_version(file_id=file_meta.id, version_number=1)
        assert result.content_hash == "h1"

    @pytest.mark.asyncio
    async def test_list_versions(self, sqlite_store):
        file_meta = await create_file(sqlite_store, ns="ns1", path="/a.py")
        for i in range(1, 4):
            v = _version("ns1", file_id=file_meta.id, num=i, content_hash=f"h{i}")
            ev = None if i == 1 else i - 1
            await sqlite_store.put_version(version=v, expected_version=ev)
        versions = (await sqlite_store.list_versions(file_id=file_meta.id, limit=10_000))[0]
        assert len(versions) == 3
        assert versions[0].version_number == 3  # newest first

        # Resume after version 3, as a cursor does
        versions, _ = await sqlite_store.list_versions(file_id=file_meta.id, after=3, limit=10_000)
        assert len(versions) == 2
        assert versions[0].version_number == 2


class TestPermissions:
    """Permissions."""

    @pytest.mark.asyncio
    async def test_check_permission_no_rules(self, sqlite_store):
        result = await sqlite_store.check_permission(
            principal_id="p1", namespace_id="ns1", path="/any/path", operation="read"
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_check_permission_matching_prefix(self, sqlite_store):
        perm = Permission(
            id="perm1",
            principal_id="p1",
            namespace_id="ns1",
            path_prefix="/",
            operations={"read"},
            created_at=utc_now(),
        )
        await sqlite_store.set_permission(permission=perm)
        assert (
            await sqlite_store.check_permission(
                principal_id="p1", namespace_id="ns1", path="/any/path", operation="read"
            )
            is True
        )

    @pytest.mark.asyncio
    async def test_check_permission_most_specific(self, sqlite_store):
        # Broad read on /
        await sqlite_store.set_permission(
            permission=Permission(
                id="perm1",
                principal_id="p1",
                namespace_id="ns1",
                path_prefix="/",
                operations={"read"},
                created_at=utc_now(),
            )
        )
        # Narrow write on /workspace/
        await sqlite_store.set_permission(
            permission=Permission(
                id="perm2",
                principal_id="p1",
                namespace_id="ns1",
                path_prefix="/workspace/",
                operations={"write"},
                created_at=utc_now(),
            )
        )
        # write on /workspace/file.txt → True (matches /workspace/ prefix)
        assert (
            await sqlite_store.check_permission(
                principal_id="p1", namespace_id="ns1", path="/workspace/file.txt", operation="write"
            )
            is True
        )
        # write on /other/ → False (matches / prefix, which only has read)
        assert (
            await sqlite_store.check_permission(
                principal_id="p1", namespace_id="ns1", path="/other/file.txt", operation="write"
            )
            is False
        )

    @pytest.mark.asyncio
    async def test_set_and_get_permission(self, sqlite_store):
        perm = Permission(
            id="perm1",
            principal_id="p1",
            namespace_id="ns1",
            path_prefix="/",
            operations={"read", "write"},
            created_at=utc_now(),
        )
        await sqlite_store.set_permission(permission=perm)
        assert (
            await sqlite_store.check_permission(principal_id="p1", namespace_id="ns1", path="/file", operation="read")
            is True
        )
        assert (
            await sqlite_store.check_permission(principal_id="p1", namespace_id="ns1", path="/file", operation="write")
            is True
        )

    @pytest.mark.asyncio
    async def test_set_permission_replaces_same_scope(self, sqlite_store):
        """set_permission on an existing (principal, namespace, prefix) must update, not append."""
        await sqlite_store.set_permission(
            permission=Permission(
                id="perm1",
                principal_id="p1",
                namespace_id="ns1",
                path_prefix="/",
                operations={"read"},
                created_at=utc_now(),
            )
        )
        # Same scope, different id — should replace, not add a second row
        await sqlite_store.set_permission(
            permission=Permission(
                id="perm2",
                principal_id="p1",
                namespace_id="ns1",
                path_prefix="/",
                operations={"write"},
                created_at=utc_now(),
            )
        )
        rows = await sqlite_store._execute_fetchall(
            "SELECT id FROM permissions WHERE principal_id='p1' AND namespace_id='ns1' AND path_prefix='/'"
        )
        assert len(rows) == 1
        # The replacement operations take effect
        assert (
            await sqlite_store.check_permission(principal_id="p1", namespace_id="ns1", path="/file", operation="write")
            is True
        )
        assert (
            await sqlite_store.check_permission(principal_id="p1", namespace_id="ns1", path="/file", operation="read")
            is False
        )

    @pytest.mark.asyncio
    async def test_namespace_isolation(self, sqlite_store):
        perm = Permission(
            id="perm1",
            principal_id="p1",
            namespace_id="nsA",
            path_prefix="/",
            operations={"read"},
            created_at=utc_now(),
        )
        await sqlite_store.set_permission(permission=perm)
        assert (
            await sqlite_store.check_permission(principal_id="p1", namespace_id="nsA", path="/file", operation="read")
            is True
        )
        assert (
            await sqlite_store.check_permission(principal_id="p1", namespace_id="nsB", path="/file", operation="read")
            is False
        )


class TestAuditSearchNamesGC:
    """Audit, search meta, names, GC."""

    @pytest.mark.asyncio
    async def test_append_audit_event(self, sqlite_store):
        event = AuditEvent(
            event_id="evt1",
            timestamp=utc_now(),
            namespace_id="ns1",
            principal_id="p1",
            operation="write",
            path="/a.py",
        )
        await sqlite_store.append_audit_event(event=event)
        # Append a second
        event2 = AuditEvent(
            event_id="evt2",
            timestamp=utc_now(),
            namespace_id="ns1",
            principal_id="p1",
            operation="delete",
            path="/b.py",
        )
        await sqlite_store.append_audit_event(event=event2)
        rows = await sqlite_store._execute_fetchall("SELECT event_id FROM audit_events WHERE namespace_id='ns1'")
        assert len(rows) == 2

    def test_audit_not_updatable(self, sqlite_store):
        assert not hasattr(sqlite_store, "update_audit_event")

    @pytest.mark.asyncio
    async def test_set_and_resolve_name(self, sqlite_store):
        await sqlite_store.set_name(entity_type="namespace", entity_id="ulid123", display_name="my-workspace")
        result = await sqlite_store.resolve_name(entity_type="namespace", display_name="my-workspace")
        assert result == "ulid123"

    @pytest.mark.asyncio
    async def test_resolve_name_missing(self, sqlite_store):
        result = await sqlite_store.resolve_name(entity_type="namespace", display_name="unknown")
        assert result is None

    @pytest.mark.asyncio
    async def test_set_name_duplicate_raises_conflict_and_store_stays_usable(self, sqlite_store):
        await store_collection_contract.check_set_name_duplicate_raises_conflict_and_store_stays_usable(sqlite_store)

    @pytest.mark.asyncio
    async def test_list_reclaimable_versions(self, sqlite_store):
        file_meta = await create_file(sqlite_store, ns="ns1", path="/a.py")
        for i in range(1, 4):
            v = _version("ns1", file_id=file_meta.id, num=i, content_hash=f"h{i}")
            ev = None if i == 1 else i - 1
            await sqlite_store.put_version(version=v, expected_version=ev)
        policy = RetentionPolicy(max_recent_versions=1)
        reclaimable, cursor = await sqlite_store.list_reclaimable_versions(policy=policy, namespace_id="ns1", limit=10)
        assert cursor is None
        # version 1 kept (keep_first_version=True), version 3 kept (most recent)
        # version 2 is reclaimable
        assert len(reclaimable) == 1
        assert reclaimable[0].version_number == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("deleted", "expected"),
        [(False, [2]), (True, [2])],
        ids=["live-file", "deleted-file"],
    )
    async def test_zero_recent_versions_still_keeps_the_current_version(self, sqlite_store, deleted, expected):
        """RetentionPolicyModel: the first and current versions are preserved whatever
        ``max_recent_versions`` is; for a deleted file the last content version stands in
        for the tombstone, as on the tier path."""
        file_meta = await create_file(sqlite_store, ns="ns1", path="/a.md")
        for number in (1, 2, 3):
            await sqlite_store.put_version(
                version=_version("ns1", file_id=file_meta.id, num=number, content_hash=f"a-{number}"),
                expected_version=None if number == 1 else number - 1,
            )
        if deleted:
            await sqlite_store.put_version(
                version=_version("ns1", file_id=file_meta.id, num=4, content_hash="tombstone", is_tombstone=True),
                expected_version=3,
            )
        policy = RetentionPolicy(max_recent_versions=0)

        reclaimable, cursor = await sqlite_store.list_reclaimable_versions(policy=policy, namespace_id="ns1", limit=10)
        assert cursor is None

        assert sorted(version.version_number for version in reclaimable) == expected

    @pytest.mark.asyncio
    async def test_list_reclaimable_versions_bounds_a_page_within_one_long_history(self, sqlite_store):
        await store_collection_contract.check_list_reclaimable_versions_bounds_a_page_within_one_long_history(
            sqlite_store
        )

    @pytest.mark.asyncio
    async def test_delete_versions_keeps_current_and_newest_content(self, sqlite_store):
        await store_collection_contract.check_delete_versions_keeps_current_and_newest_content(sqlite_store)

    @pytest.mark.asyncio
    async def test_list_reclaimable_versions_pages_by_file_identity(self, sqlite_store):
        for path in ("/a.py", "/b.py", "/c.py"):
            file_meta = await create_file(sqlite_store, ns="ns1", path=path)
            for version_number in range(1, 4):
                await sqlite_store.put_version(
                    version=_version(
                        "ns1", file_id=file_meta.id, num=version_number, content_hash=f"{path}-{version_number}"
                    ),
                    expected_version=None if version_number == 1 else version_number - 1,
                )

        first, cursor = await sqlite_store.list_reclaimable_versions(
            policy=RetentionPolicy(max_recent_versions=1),
            namespace_id="ns1",
            after=None,
            limit=2,
        )
        second, final_cursor = await sqlite_store.list_reclaimable_versions(
            policy=RetentionPolicy(max_recent_versions=1),
            namespace_id="ns1",
            after=cursor,
            limit=2,
        )

        assert len(first) == 2
        assert len(second) == 1
        assert cursor is not None
        assert final_cursor is None
        assert len({version.file_id for version in first + second}) == 3

    @pytest.mark.asyncio
    async def test_delete_versions(self, sqlite_store):
        file_meta = await create_file(sqlite_store, ns="ns1", path="/a.py")
        v1 = _version("ns1", file_id=file_meta.id, num=1)
        v2 = _version("ns1", file_id=file_meta.id, num=2)
        await sqlite_store.put_version(version=v1, expected_version=None)
        await sqlite_store.put_version(version=v2, expected_version=1)
        await sqlite_store.delete_versions(version_ids=[v1.id])
        versions = (await sqlite_store.list_versions(file_id=file_meta.id, limit=10_000))[0]
        assert len(versions) == 1
        assert versions[0].id == v2.id

    @pytest.mark.asyncio
    async def test_conforms_to_protocol(self, sqlite_store):
        assert isinstance(sqlite_store, MetadataStore)


class TestConcurrencyAndIsolation:
    """The single connection is serialized by an asyncio.Lock, transactions
    are exclusive per task, and reads commit so the connection is never idle-in-transaction.
    """

    @pytest.mark.asyncio
    async def test_concurrent_put_version_no_corruption(self, sqlite_store):
        """Concurrent operations on the one shared connection must not corrupt or raise:
        the lock serializes them. All 20 writes land and are readable afterward."""
        files = [await create_file(sqlite_store, ns="ns", path=f"/f{i}.py") for i in range(20)]
        async with no_task_leaks(action="raise"):
            await asyncio.gather(
                *[
                    sqlite_store.put_version(version=_version("ns", file_id=files[i].id, num=1), expected_version=None)
                    for i in range(20)
                ]
            )
        for i in range(20):
            f = await sqlite_store.get_file(namespace_id="ns", path=f"/f{i}.py")
            assert f is not None
            assert f.current_version_number == 1
            v = await sqlite_store.get_version(file_id=files[i].id)
            assert v is not None

    @pytest.mark.asyncio
    async def test_transaction_isolation_across_tasks(self, sqlite_store):
        """A transaction() in task A is exclusive: a concurrent write in task B does not join
        A's transaction. When A rolls back, B's committed write survives and A's does not."""
        b_started = asyncio.Event()

        def _file(path: str) -> FileMeta:
            now = utc_now()
            return FileMeta(
                namespace_id="ns1",
                path=path,
                current_version_id="v1",
                current_version_number=1,
                created_at=now,
                updated_at=now,
            )

        async def task_a() -> None:
            async with sqlite_store.transaction():
                await sqlite_store.put_file(file=_file("/X.py"))
                # Release control so task B contends for the lock while A holds the txn.
                b_started.set()
                await asyncio.sleep(0.05)
                raise RuntimeError("force rollback")

        async def task_b() -> None:
            # Ensure A has the lock/txn before B attempts its write (B blocks on the lock).
            await b_started.wait()
            await sqlite_store.put_file(file=_file("/Y.py"))

        async with no_task_leaks(action="raise"):
            results = await asyncio.gather(task_a(), task_b(), return_exceptions=True)

        # Task A raised (and rolled back); task B succeeded.
        assert isinstance(results[0], RuntimeError)
        assert results[1] is None

        # B's write is committed independently; A's write was rolled back, not committed by B.
        assert await sqlite_store.get_file(namespace_id="ns1", path="/Y.py") is not None
        assert await sqlite_store.get_file(namespace_id="ns1", path="/X.py") is None

    @pytest.mark.asyncio
    async def test_read_leaves_no_open_transaction(self, sqlite_store):
        await store_collection_contract.check_sql_read_leaves_no_open_transaction(sqlite_store)

    @pytest.mark.asyncio
    async def test_transaction_binds_connection_to_task(self, sqlite_store):
        """Concurrent task transactions use independent boundaries and complete."""
        first_written = asyncio.Event()
        release_first = asyncio.Event()

        def _file(path: str) -> FileMeta:
            now = utc_now()
            return FileMeta(
                namespace_id="ns1",
                path=path,
                current_version_id="v1",
                current_version_number=1,
                created_at=now,
                updated_at=now,
            )

        async def first() -> None:
            async with sqlite_store.transaction():
                await sqlite_store.put_file(file=_file("/first.py"))
                first_written.set()
                await release_first.wait()

        async def second() -> None:
            await first_written.wait()
            async with sqlite_store.transaction():
                await sqlite_store.put_file(file=_file("/second.py"))

        first_task = asyncio.create_task(first())
        second_task = asyncio.create_task(second())
        await first_written.wait()
        assert not second_task.done()
        release_first.set()
        async with no_task_leaks(action="raise"):
            await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=1)

        assert await sqlite_store.get_file(namespace_id="ns1", path="/first.py") is not None
        assert await sqlite_store.get_file(namespace_id="ns1", path="/second.py") is not None

    @pytest.mark.asyncio
    async def test_child_task_does_not_inherit_parent_transaction(self, sqlite_store):
        """A child with copied context checks out its own connection after the parent exits."""
        parent_connection = None
        child_connection = None
        child_started = asyncio.Event()

        async def child() -> None:
            nonlocal child_connection
            child_started.set()
            async with sqlite_store._operation():
                child_connection = sqlite_store._db

        async with sqlite_store.transaction():
            parent_connection = sqlite_store._db
            child_task = asyncio.create_task(child())
            await child_started.wait()
            await asyncio.sleep(0)
            assert not child_task.done()

        await asyncio.wait_for(child_task, timeout=1)
        assert child_connection is not None
        assert child_connection is not parent_connection


@pytest_asyncio.fixture
async def two_sqlite_stores(tmp_path):
    """Two initialized SQLite stores over one database file, as two VFS processes would hold them."""
    db_path = str(tmp_path / "shared.db")
    first, second = SQLiteMetadataStore(db_path), SQLiteMetadataStore(db_path)
    await first.initialize()
    await second.initialize()
    try:
        yield first, second
    finally:
        try:
            await first.close()
        finally:
            await second.close()


async def _version_hashes(store: SQLiteMetadataStore, *, file_id: str) -> list[str]:
    """Return the content hash of each version of the file, oldest first."""
    page, _ = await store.list_versions(file_id=file_id, limit=10)
    return [version.content_hash for version in reversed(page)]


@pytest.mark.asyncio
async def test_second_writer_waits_for_an_open_transaction(two_sqlite_stores):
    """SecondSqliteWriterWaits: a transaction that has read F holds the database against a second store's write."""
    first, second = two_sqlite_stores
    file_meta = await create_file(first, ns="ns", path="/f.md")
    block_has_read = asyncio.Event()
    release_block = asyncio.Event()
    other_began = asyncio.Event()

    def note_begin(_conn, _cursor, statement, *_args) -> None:
        # Fires before the statement runs, so the event is set before the second writer's BEGIN waits.
        if statement.startswith("BEGIN"):
            other_began.set()

    sa.event.listen(second._engine.sync_engine, "before_cursor_execute", note_begin)

    async def write_next_version(store: SQLiteMetadataStore, *, content_hash: str) -> None:
        current = await store.get_file(namespace_id="ns", path="/f.md")
        number = current.current_version_number
        await store.put_version(
            version=_version("ns", file_id=file_meta.id, num=number + 1, content_hash=content_hash),
            expected_version=number,
        )

    async def block() -> None:
        async with first.transaction():
            await first.get_file(namespace_id="ns", path="/f.md")
            block_has_read.set()
            await release_block.wait()
            await write_next_version(first, content_hash="block")

    async def other_writer() -> None:
        await block_has_read.wait()
        async with second.transaction():
            await write_next_version(second, content_hash="other")

    async with no_task_leaks(action="raise"):
        block_task = asyncio.create_task(block())
        other_task = asyncio.create_task(other_writer())
        await other_began.wait()
        await asyncio.sleep(0.2)
        other_waited = not other_task.done()
        release_block.set()
        await asyncio.wait_for(asyncio.gather(block_task, other_task), timeout=5)

    assert other_waited
    assert await _version_hashes(first, file_id=file_meta.id) == ["block", "other"]


@pytest.mark.asyncio
async def test_read_only_calls_do_not_wait_for_a_writer(two_sqlite_stores):
    """Every store call marked read-only completes while another store holds the write lock."""
    first, second = two_sqlite_stores
    file_meta = await create_file(first, ns="ns", path="/f.md")
    await first.put_version(version=_version("ns", file_id=file_meta.id, num=1), expected_version=0)
    search = first.native_text_search()
    assert search is not None
    writer_holds_lock = asyncio.Event()
    release_writer = asyncio.Event()

    async def writer() -> None:
        async with second.transaction():
            await create_file(second, ns="ns", path="/locked.md")
            writer_holds_lock.set()
            await release_writer.wait()

    async def every_read_only_call() -> None:
        await first.get_file(namespace_id="ns", path="/f.md")
        await first.get_file_by_id(file_id=file_meta.id)
        await first.list_dir(namespace_id="ns", directory="/", limit=10)
        await first.list_children(namespace_id="ns", directory="/", limit=10)
        await first.list_search_files(namespace_id="ns", scope="/", limit=10)
        await first.get_version(file_id=file_meta.id)
        await first.list_versions(file_id=file_meta.id, limit=10)
        await first.get_current_versions(namespace_id="ns", file_ids=[file_meta.id])
        await first.list_files_for_reindex(namespace_id="ns", scope="/", after=None, limit=10)
        await first.get_permissions(principal_id="p", namespace_id="ns")
        await first.check_permission(principal_id="p", namespace_id="ns", path="/f.md", operation="read")
        await first.has_any_admin(namespace_id="ns")
        await first.resolve_name(entity_type="principal", display_name="nobody")
        await first.list_reclaimable_versions(policy=RetentionPolicy(), limit=10)
        await first.list_files_for_gc(namespace_id="ns", after=None, limit=10)
        async for _ in first.iter_versions_for_gc(namespace_id="ns", file_id=file_meta.id):
            pass
        await first.has_version_references(content_hash="hash1")
        await first.list_reclaimable_blobs(grace=timedelta(0), after=None, limit=10)
        await first.list_registered_blob_hashes()
        await first.get_gc_cursor(key="gc")
        await first.get_reindex_cursor(key="reindex")
        await first.get_index_profile(provider_key=search.provider_key)
        await search.accepted_params_hashes()
        await search.regex_candidates(namespace_id="ns", scope="/", literal="text", limit=10)
        await search.fulltext_candidates(
            namespace_id="ns", scope="/", query="text", match_mode=FullTextMatchMode.ALL, limit=10
        )
        await search.visible_occurrences(namespace_id="ns", scope="/", content_hashes=["hash1"], limit=10)
        await search.count_search_stragglers(
            namespace_id="ns", scope="/", read_rules=[], accepted_params_hashes={search.params_hash}
        )

    async with no_task_leaks(action="raise"):
        writer_task = asyncio.create_task(writer())
        await writer_holds_lock.wait()
        reads_task = asyncio.create_task(every_read_only_call())
        done, _ = await asyncio.wait({reads_task}, timeout=2)
        release_writer.set()
        await asyncio.wait_for(asyncio.gather(writer_task, reads_task), timeout=10)

    assert reads_task in done


@pytest.mark.asyncio
async def test_stale_snapshot_write_is_retryable(two_sqlite_stores):
    """A read-only call that writes over a snapshot another connection changed raises RetryableTransactionError."""
    first, second = two_sqlite_stores
    file_meta = await create_file(first, ns="ns", path="/f.md")

    with pytest.raises(RetryableTransactionError) as raised:
        async with first._operation(read_only=True):
            await first.get_file(namespace_id="ns", path="/f.md")
            await second.put_version(
                version=_version("ns", file_id=file_meta.id, num=1, content_hash="other"), expected_version=0
            )
            await first.put_version(
                version=_version("ns", file_id=file_meta.id, num=1, content_hash="stale"), expected_version=0
            )

    cause = raised.value.__cause__
    assert isinstance(cause, sa.exc.DBAPIError)
    assert cause.orig.sqlite_errorcode == sqlite3.SQLITE_BUSY_SNAPSHOT
    assert await _version_hashes(first, file_id=file_meta.id) == ["other"]


@pytest.mark.asyncio
async def test_transaction_rollback_on_error(sqlite_store):
    """TransactionRollbackOnError: a write inside a block that raises is not visible afterward."""
    await transaction_contract.check_transaction_atomicity(sqlite_store)


@pytest.mark.asyncio
async def test_contract_no_lost_update_on_locked_record(two_sqlite_stores):
    first, second = two_sqlite_stores
    await transaction_contract.check_no_lost_update_on_locked_record(first, other_store=second)


def _skew_store_clock(skew: timedelta, *, monkeypatch) -> None:
    """Make the SQL store module's application clock read ``skew`` ahead of real time.

    This is the view of a replica whose host clock has drifted; coordination state must
    not change because of it.
    """

    class _SkewedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + skew

    monkeypatch.setattr(sql_metadata_module, "datetime", _SkewedDatetime)


@pytest.mark.asyncio
async def test_a_transaction_on_one_store_does_not_capture_another_stores_operations(sqlite_store):
    """PooledConnections: a task's open transaction belongs to its store, so a call to a
    second store from inside it runs on the second store's own database."""
    other = SQLiteMetadataStore(":memory:")
    await other.initialize()
    try:
        async with sqlite_store.transaction():
            created = await create_file(other, ns="ns1", path="/b.md")

        assert (await other.get_file(namespace_id="ns1", path="/b.md")).id == created.id
        assert await sqlite_store.get_file(namespace_id="ns1", path="/b.md") is None
    finally:
        await other.close()


@pytest.mark.asyncio
async def test_restore_from_trash_refuses_a_source_moved_concurrently(sqlite_store):
    await store_collection_contract.check_restore_from_trash_refuses_a_source_moved_concurrently(sqlite_store)


@pytest.mark.asyncio
async def test_displacement_cas_on_path_and_state(sqlite_store):
    await store_collection_contract.check_displacement_cas_on_path_and_state(sqlite_store)


@pytest.mark.asyncio
async def test_rename_refuses_a_deleted_file(sqlite_store):
    await store_collection_contract.check_rename_refuses_a_deleted_file(sqlite_store)


@pytest.mark.asyncio
async def test_rename_dir_into_an_ancestor_with_a_shadowed_name(sqlite_store):
    await store_collection_contract.check_rename_dir_into_an_ancestor_with_a_shadowed_name(sqlite_store)


@pytest.mark.asyncio
async def test_publish_conditioned_on_path_ownership(sqlite_store):
    await store_collection_contract.check_publish_conditioned_on_path_ownership(sqlite_store)


@pytest.mark.asyncio
async def test_every_argument_by_name(sqlite_store):
    await store_collection_contract.check_every_argument_by_name(sqlite_store)


@pytest.mark.asyncio
async def test_optional_argument_is_keyword_only(sqlite_store):
    await store_collection_contract.check_optional_argument_is_keyword_only(sqlite_store)


@pytest.mark.asyncio
async def test_rename_dir_refuses_an_occupied_destination_and_moves_nothing(sqlite_store):
    await store_collection_contract.check_rename_dir_refuses_an_occupied_destination_and_moves_nothing(sqlite_store)


@pytest.mark.asyncio
async def test_root_child_listing_hides_the_trash_prefix(sqlite_store):
    await create_file(sqlite_store, ns="ns1", path="/c.md")
    displaced = await create_file(sqlite_store, ns="ns1", path="/d.md")
    await sqlite_store.displace_to_trash(file_id=displaced.id, src=displaced.path, is_deleted=displaced.is_deleted)

    children, has_more = await sqlite_store.list_children(namespace_id="ns1", directory="/", limit=100)

    assert [child.path for child in children] == ["/c.md"]
    assert has_more is False


async def _backdate_blob_touches(store: SQLiteMetadataStore, *, content_hashes: list[str], age: timedelta) -> None:
    """Set the registry touch time of ``content_hashes`` to ``age`` ago, which no store method does."""
    async with store._operation():
        await store._db.execute(
            update(blobs)
            .where(blobs.c.content_hash.in_(content_hashes))
            .values(last_touched_at=database_utc_iso(-age))
        )


class TestBlobRegistryAndCoordination:
    @pytest.mark.asyncio
    async def test_reclaimable_blobs_without_blob_enumeration(self, sqlite_store):
        """OrphanEnumerationDoesNotListBlobStore: of a referenced hash, a hash held by an
        in-progress write (touched inside the grace window), and a hash that is neither, only the
        last is reclaimable, from the metadata store alone (no blob store exists here to enumerate)."""
        await sqlite_store.touch_blob(content_hash="orphan")
        await sqlite_store.touch_blob(content_hash="referenced")
        await sqlite_store.touch_blob(content_hash="in-progress")
        await _backdate_blob_touches(sqlite_store, content_hashes=["orphan", "referenced"], age=timedelta(days=2))
        file_meta = FileMeta(
            namespace_id="ns1",
            path="/referenced.txt",
            current_version_id="",
            current_version_number=0,
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        await sqlite_store.put_file(file=file_meta)
        await sqlite_store.put_version(
            version=VersionMeta(
                id="referenced-version",
                file_id=file_meta.id,
                namespace_id=file_meta.namespace_id,
                version_number=1,
                content_hash="referenced",
                size=1,
                created_at=utc_now(),
                created_by="principal1",
            )
        )

        candidates = await sqlite_store.list_reclaimable_blobs(
            grace=timedelta(hours=24),
            after=None,
            limit=100,
        )

        assert candidates == ["orphan"]

    @pytest.mark.asyncio
    async def test_hash_referenced_in_another_namespace_is_not_reclaimable(self, sqlite_store):
        """ReferencedHashIsNotReclaimable: a version in any namespace keeps its hash, not only the first namespace's."""
        hashes = ["first", "second", "orphan"]
        for content_hash in hashes:
            await sqlite_store.touch_blob(content_hash=content_hash)
        await _backdate_blob_touches(sqlite_store, content_hashes=hashes, age=timedelta(days=2))
        for namespace_id, content_hash in (("ns1", "first"), ("ns2", "second")):
            owner = await create_file(sqlite_store, ns=namespace_id, path=f"/{content_hash}.txt")
            await sqlite_store.put_version(
                version=make_version(namespace_id, file_id=owner.id, num=1, content_hash=content_hash),
                expected_version=None,
            )

        candidates = await sqlite_store.list_reclaimable_blobs(grace=timedelta(hours=24), after=None, limit=100)

        assert candidates == ["orphan"]

    @pytest.mark.asyncio
    async def test_gc_lease_refused_while_held_and_acquirable_after_expiry(self, sqlite_store):
        assert await sqlite_store.acquire_gc_lease(key="sweep", owner="worker-a", ttl=timedelta(minutes=5)) is True
        assert await sqlite_store.acquire_gc_lease(key="sweep", owner="worker-b", ttl=timedelta(minutes=5)) is False

        await sqlite_store.release_gc_lease(key="sweep", owner="worker-a")
        assert await sqlite_store.acquire_gc_lease(key="sweep", owner="worker-a", ttl=timedelta(seconds=-1)) is True
        assert await sqlite_store.acquire_gc_lease(key="sweep", owner="worker-b", ttl=timedelta(minutes=5)) is True

    @pytest.mark.asyncio
    async def test_skewed_replica_clock_cannot_take_a_live_lease(self, sqlite_store, monkeypatch):
        """Lease expiry is judged on the database clock, not the caller's."""
        assert await sqlite_store.acquire_gc_lease(key="sweep", owner="worker-a", ttl=timedelta(minutes=5)) is True
        _skew_store_clock(timedelta(hours=1), monkeypatch=monkeypatch)

        assert await sqlite_store.acquire_gc_lease(key="sweep", owner="worker-b", ttl=timedelta(minutes=5)) is False

    @pytest.mark.asyncio
    async def test_skewed_replica_clock_cannot_claim_a_freshly_touched_blob(self, sqlite_store, monkeypatch):
        """The grace window is measured on the database clock."""
        assert await sqlite_store.touch_blob(content_hash="hash") is True
        _skew_store_clock(timedelta(days=2), monkeypatch=monkeypatch)

        claimed = await sqlite_store.claim_blob_for_reclaim(
            content_hash="hash", owner="gc-worker", ttl=timedelta(minutes=5), grace=timedelta(hours=24)
        )
        reclaimable = await sqlite_store.list_reclaimable_blobs(grace=timedelta(hours=24), after=None, limit=10)

        assert claimed is False
        assert reclaimable == []

    @pytest.mark.asyncio
    async def test_skewed_writer_clock_cannot_take_over_a_live_fence(self, sqlite_store, monkeypatch):
        """Fence expiry is judged on the database clock."""
        assert await sqlite_store.touch_blob(content_hash="hash") is True
        assert await sqlite_store.claim_blob_for_reclaim(
            content_hash="hash", owner="gc-worker", ttl=timedelta(minutes=5), grace=timedelta(seconds=-1)
        )
        _skew_store_clock(timedelta(hours=1), monkeypatch=monkeypatch)

        assert await sqlite_store.touch_blob(content_hash="hash") is False
        async with sqlite_store.transaction():
            assert await sqlite_store.retouch_blob_in_txn(content_hash="hash") is False

    @pytest.mark.asyncio
    async def test_index_profile_serving_and_accepted_round_trip(self, sqlite_store):
        await sqlite_store.set_index_profile(provider_key="provider", serving="new", accepted={"new", "old"})
        assert await sqlite_store.get_index_profile(provider_key="provider") == ("new", {"new", "old"})

        await sqlite_store.set_index_profile(provider_key="provider", serving="new", accepted={"new"})
        assert await sqlite_store.get_index_profile(provider_key="provider") == ("new", {"new"})

    @pytest.mark.asyncio
    async def test_blob_claim_fence_blocks_touch_until_expiry(self, sqlite_store):
        assert await sqlite_store.touch_blob(content_hash="hash") is True
        assert (
            await sqlite_store.claim_blob_for_reclaim(
                content_hash="hash",
                owner="worker",
                ttl=timedelta(seconds=-1),
                grace=timedelta(seconds=-1),
            )
            is True
        )
        assert await sqlite_store.touch_blob(content_hash="hash") is True

        assert (
            await sqlite_store.claim_blob_for_reclaim(
                content_hash="hash",
                owner="worker",
                ttl=timedelta(minutes=5),
                grace=timedelta(seconds=-1),
            )
            is True
        )
        assert await sqlite_store.touch_blob(content_hash="hash") is False


@pytest.mark.asyncio
async def test_path_order_is_byte_order(sqlite_store):
    await store_collection_contract.check_path_order_is_byte_order(sqlite_store)


# --- Collection-query contract (shared with the other store suites) ---


@pytest.mark.asyncio
async def test_list_dir_paged(sqlite_store):
    await store_collection_contract.check_list_dir_paged(sqlite_store)


@pytest.mark.asyncio
async def test_list_versions_paged(sqlite_store):
    await store_collection_contract.check_list_versions_paged(sqlite_store)


@pytest.mark.asyncio
async def test_list_versions_resumes_after_position(sqlite_store):
    await store_collection_contract.check_list_versions_resumes_after_position(sqlite_store)


@pytest.mark.asyncio
async def test_page_bound_counts_visible_entries(sqlite_store):
    await store_collection_contract.check_page_bound_counts_visible_entries(sqlite_store)


@pytest.mark.asyncio
async def test_children_page_bound_counts_visible_entries(sqlite_store):
    await store_collection_contract.check_children_page_bound_counts_visible_entries(sqlite_store)


@pytest.mark.asyncio
async def test_search_selection_paged(sqlite_store):
    await store_collection_contract.check_search_selection_paged(sqlite_store)


@pytest.mark.asyncio
async def test_list_search_files_excludes_tombstoned_current_version(sqlite_store):
    await store_collection_contract.check_list_search_files_excludes_tombstoned_current_version(sqlite_store)


@pytest.mark.asyncio
async def test_search_files_respect_parent_dir(sqlite_store):
    await store_collection_contract.check_search_files_respect_parent_dir(sqlite_store)


@pytest.mark.asyncio
async def test_list_children_paged(sqlite_store):
    await store_collection_contract.check_list_children_paged(sqlite_store)


@pytest.mark.asyncio
async def test_list_children_order(sqlite_store):
    await store_collection_contract.check_list_children_order(sqlite_store)


@pytest.mark.asyncio
async def test_search_files_byte_order(sqlite_store):
    await store_collection_contract.check_search_files_byte_order(sqlite_store)


@pytest.mark.asyncio
async def test_get_current_versions(sqlite_store):
    await store_collection_contract.check_get_current_versions(sqlite_store)


@pytest.mark.asyncio
async def test_artifact_update_keeps_other_provider_keys(sqlite_store):
    await store_collection_contract.check_artifact_update_keeps_other_provider_keys(sqlite_store)


@pytest.mark.asyncio
async def test_sqlite_older_than_3_45_refused(monkeypatch):
    """The store refuses to start on a SQLite library older than 3.45, naming both versions.

    Older releases end a quoted JSON path label at the first ``"`` and ignore backslash
    escapes, so a provider key holding either character would fail or land under another key.
    """
    import sqlite3

    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 40, 1))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.40.1")
    store = SQLiteMetadataStore(":memory:")

    with pytest.raises(RuntimeError, match=r"3\.40\.1.*3\.45"):
        await store.initialize()


@pytest.mark.asyncio
async def test_artifact_key_kept_exactly(sqlite_store):
    await store_collection_contract.check_artifact_key_kept_exactly(sqlite_store)


@pytest.mark.asyncio
async def test_offset_timestamp_stored_as_utc(sqlite_store):
    await store_collection_contract.check_offset_timestamp_stored_as_utc(sqlite_store)


@pytest.mark.asyncio
async def test_returned_timestamps_are_utc(vfs_instance):
    await store_collection_contract.check_returned_timestamps_are_utc(vfs_instance)


@pytest.mark.asyncio
async def test_stored_timestamp_without_offset_reads_as_utc(sqlite_store):
    await store_collection_contract.check_stored_timestamp_without_offset_reads_as_utc(sqlite_store)


@pytest.mark.asyncio
async def test_gc_position_timestamp_held_to_utc(sqlite_store):
    await store_collection_contract.check_gc_position_timestamp_held_to_utc(sqlite_store)


@pytest.mark.asyncio
async def test_rename_conflict_in_transaction_not_retryable(sqlite_store):
    await store_collection_contract.check_rename_conflict_in_transaction_not_retryable(sqlite_store)


@pytest.mark.asyncio
async def test_concurrent_artifact_updates_keep_every_key(sqlite_store):
    await store_collection_contract.check_concurrent_artifact_updates_keep_every_key(sqlite_store)


@pytest.mark.asyncio
async def test_contract_path_owned_by_one_file(sqlite_store):
    await store_collection_contract.check_path_owned_by_one_file(sqlite_store)


@pytest.mark.asyncio
async def test_contract_concurrent_creates_of_one_path_refused(sqlite_store):
    await store_collection_contract.check_concurrent_creates_of_one_path_refused(sqlite_store)


@pytest.mark.asyncio
async def test_contract_file_record_cannot_change_path(sqlite_store):
    await store_collection_contract.check_file_record_cannot_change_path(sqlite_store)


@pytest.mark.asyncio
async def test_contract_file_record_cannot_take_another_files_path(sqlite_store):
    await store_collection_contract.check_file_record_cannot_take_another_files_path(sqlite_store)


@pytest.mark.asyncio
async def test_contract_grant_identity_not_reused(sqlite_store):
    await store_collection_contract.check_grant_identity_not_reused(sqlite_store)


@pytest.mark.asyncio
async def test_contract_regrant_replaces_grant(sqlite_store):
    await store_collection_contract.check_regrant_replaces_grant(sqlite_store)


@pytest.mark.asyncio
async def test_contract_recursive_list_matches_whole_segments(vfs_instance):
    await store_collection_contract.check_recursive_list_matches_whole_segments(vfs_instance)


@pytest.mark.asyncio
async def test_contract_non_recursive_list_slash_forms_equal(vfs_instance):
    await store_collection_contract.check_non_recursive_list_slash_forms_equal(vfs_instance)


@pytest.mark.asyncio
async def test_contract_recursive_trash_list_excludes_lookalike_directory(vfs_instance):
    await store_collection_contract.check_recursive_trash_list_excludes_lookalike_directory(vfs_instance)
