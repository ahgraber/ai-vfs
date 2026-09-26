"""Tests for SQLiteMetadataStore."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from pyleak import no_task_leaks
import pytest
import pytest_asyncio
from tests import store_collection_contract

from vfs.errors import ConflictError, DestinationExistsError
from vfs.models import (
    AuditEvent,
    FileMeta,
    Permission,
    RetentionPolicy,
    VersionMeta,
)
from vfs.protocols.metadata import MetadataStore
from vfs.stores import sql_metadata as sql_metadata_module
from vfs.stores.sqlite_metadata import SQLiteMetadataStore


@pytest_asyncio.fixture
async def sqlite_store():
    store = SQLiteMetadataStore(":memory:")
    await store.initialize()
    yield store
    await store.close()


def _now():
    return datetime.now(timezone.utc)


def _version(
    ns: str, file_id: str, num: int, *, content_hash: str = "hash1", is_tombstone: bool = False
) -> VersionMeta:
    from ulid import ULID

    return VersionMeta(
        id=str(ULID()),
        file_id=file_id,
        namespace_id=ns,
        version_number=num,
        content_hash=content_hash,
        size=42,
        created_at=_now(),
        created_by="principal1",
        is_tombstone=is_tombstone,
    )


async def _create_file(store, ns: str, path: str) -> FileMeta:
    """Create the file row that versions attach to, before its first version."""
    now = _now()
    file_meta = FileMeta(
        namespace_id=ns,
        path=path,
        current_version_id="",
        current_version_number=0,
        created_at=now,
        updated_at=now,
    )
    await store.put_file(file_meta)
    return file_meta


class TestSQLiteMetadataStoreSchema:
    """Task 6: schema and initialization."""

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
    """Task 7: file and version operations with CAS."""

    @pytest.mark.asyncio
    async def test_put_and_get_file(self, sqlite_store):
        now = _now()
        meta = FileMeta(
            namespace_id="ns1",
            path="/src/a.py",
            current_version_id="v1",
            current_version_number=1,
            created_at=now,
            updated_at=now,
        )
        await sqlite_store.put_file(meta)
        result = await sqlite_store.get_file("ns1", "/src/a.py")
        assert result is not None
        assert result.path == "/src/a.py"

    @pytest.mark.asyncio
    async def test_get_file_missing(self, sqlite_store):
        result = await sqlite_store.get_file("ns1", "/nonexistent")
        assert result is None

    @pytest.mark.asyncio
    async def test_versions_keyed_by_file_identity(self, sqlite_store):
        now = _now()
        file_meta = FileMeta(
            namespace_id="ns1",
            path="/before.py",
            current_version_id="",
            current_version_number=0,
            created_at=now,
            updated_at=now,
        )
        await sqlite_store.put_file(file_meta)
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
        await sqlite_store.put_version(version)

        await sqlite_store.rename_file(file_meta.id, "/before.py", "/after.py")

        fetched = await sqlite_store.get_version(file_meta.id, 1)
        assert fetched is not None
        assert fetched.file_id == file_meta.id

    @pytest.mark.asyncio
    async def test_path_owned_by_one_file(self, sqlite_store):
        now = _now()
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
        await sqlite_store.put_file(first)

        with pytest.raises(DestinationExistsError):
            await sqlite_store.put_file(second)

        assert (await sqlite_store.get_file("ns1", "/owned.py")).id == first.id

    @pytest.mark.asyncio
    async def test_rename_cas_on_source_path(self, sqlite_store):
        now = _now()
        file_meta = FileMeta(
            namespace_id="ns1",
            path="/a.py",
            current_version_id="v1",
            current_version_number=1,
            created_at=now,
            updated_at=now,
        )
        await sqlite_store.put_file(file_meta)
        await sqlite_store.rename_file(file_meta.id, "/a.py", "/c.py")

        with pytest.raises(ConflictError):
            await sqlite_store.rename_file(file_meta.id, "/a.py", "/b.py")

        assert (await sqlite_store.get_file_by_id(file_meta.id)).path == "/c.py"

    @pytest.mark.asyncio
    async def test_rename_onto_owned_path_raises_destination_exists(self, sqlite_store):
        now = _now()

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
        await sqlite_store.put_file(source)
        await sqlite_store.put_file(destination)

        with pytest.raises(DestinationExistsError):
            await sqlite_store.rename_file(source.id, source.path, destination.path)

        assert (await sqlite_store.get_file_by_id(source.id)).path == source.path

    @pytest.mark.asyncio
    async def test_list_dir_non_recursive(self, sqlite_store):
        now = _now()
        for p in ["/src/a.py", "/src/b.py", "/src/sub/c.py"]:
            await sqlite_store.put_file(
                FileMeta(
                    namespace_id="ns1",
                    path=p,
                    current_version_id="v1",
                    current_version_number=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        results, _ = await sqlite_store.list_dir("ns1", "/src/", recursive=False, limit=10_000)
        paths = {r.path for r in results}
        assert paths == {"/src/a.py", "/src/b.py"}

    @pytest.mark.asyncio
    async def test_list_dir_recursive(self, sqlite_store):
        now = _now()
        for p in ["/src/a.py", "/src/b.py", "/src/sub/c.py"]:
            await sqlite_store.put_file(
                FileMeta(
                    namespace_id="ns1",
                    path=p,
                    current_version_id="v1",
                    current_version_number=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        results, _ = await sqlite_store.list_dir("ns1", "/src/", recursive=True, limit=10_000)
        paths = {r.path for r in results}
        assert paths == {"/src/a.py", "/src/b.py", "/src/sub/c.py"}

    @pytest.mark.asyncio
    async def test_list_dir_paged_250_by_100(self, sqlite_store):
        now = _now()
        for index in range(250):
            await sqlite_store.put_file(
                FileMeta(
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
            entries, has_more = await sqlite_store.list_dir("ns1", "/src/", recursive=False, after=after, limit=100)
            paths.extend(entry.path for entry in entries)
            if not has_more:
                break
            after = entries[-1].path

        assert paths == [f"/src/{index:03}.py" for index in range(250)]
        assert len(paths) == len(set(paths))

    @pytest.mark.asyncio
    async def test_list_dir_non_recursive_uses_parent_path(self, sqlite_store):
        now = _now()
        for path in ["/src/a.py", "/src/sub/b.py"]:
            await sqlite_store.put_file(
                FileMeta(
                    namespace_id="ns1",
                    path=path,
                    current_version_id="v1",
                    current_version_number=1,
                    created_at=now,
                    updated_at=now,
                )
            )

        entries, has_more = await sqlite_store.list_dir("ns1", "/src/", limit=100)
        plan = await sqlite_store._execute_fetchall(
            "EXPLAIN QUERY PLAN SELECT * FROM files WHERE namespace_id=? AND parent_path=?",
            ("ns1", "/src"),
        )

        assert [entry.path for entry in entries] == ["/src/a.py"]
        assert has_more is False
        assert any("idx_files_ns_parent" in str(row[-1]) for row in plan)

    @pytest.mark.asyncio
    async def test_put_version_first(self, sqlite_store):
        file_meta = await _create_file(sqlite_store, "ns1", "/a.py")
        v = _version("ns1", file_meta.id, 1)
        await sqlite_store.put_version(v, expected_version=None)
        f = await sqlite_store.get_file("ns1", "/a.py")
        assert f is not None
        assert f.current_version_number == 1

    @pytest.mark.asyncio
    async def test_put_version_cas_ok(self, sqlite_store):
        file_meta = await _create_file(sqlite_store, "ns1", "/a.py")
        v1 = _version("ns1", file_meta.id, 1)
        await sqlite_store.put_version(v1, expected_version=None)
        v2 = _version("ns1", file_meta.id, 2)
        await sqlite_store.put_version(v2, expected_version=1)
        f = await sqlite_store.get_file("ns1", "/a.py")
        assert f.current_version_number == 2

    @pytest.mark.asyncio
    async def test_put_version_cas_conflict(self, sqlite_store):
        file_meta = await _create_file(sqlite_store, "ns1", "/a.py")
        v1 = _version("ns1", file_meta.id, 1)
        await sqlite_store.put_version(v1, expected_version=None)
        v2 = _version("ns1", file_meta.id, 2)
        with pytest.raises(ConflictError):
            await sqlite_store.put_version(v2, expected_version=99)

    @pytest.mark.asyncio
    async def test_put_version_cas_conflict_no_orphan(self, sqlite_store):
        """Failed CAS must not leave an orphaned version row."""
        file_meta = await _create_file(sqlite_store, "ns1", "/a.py")
        v1 = _version("ns1", file_meta.id, 1)
        await sqlite_store.put_version(v1, expected_version=None)
        v2 = _version("ns1", file_meta.id, 2)
        with pytest.raises(ConflictError):
            await sqlite_store.put_version(v2, expected_version=99)
        # Trigger an auto-commit via an unrelated operation to confirm the
        # failed insert was never staged.
        await sqlite_store.get_file("ns1", "/a.py")
        versions = (await sqlite_store.list_versions(file_meta.id, limit=10_000))[0]
        assert len(versions) == 1
        assert versions[0].version_number == 1

    @pytest.mark.asyncio
    async def test_put_version_cas_conflict_at_write_site(self, sqlite_store):
        """MetadataCASSemantics/CASConflictDetected: a file at version 5 rejects an
        expected_version=3 write at the `WHERE current_version_number = ?` write site,
        leaving the pointer at 5 and inserting no orphan version row."""
        file_meta = await _create_file(sqlite_store, "ns1", "/a.py")
        for i in range(1, 6):
            v = _version("ns1", file_meta.id, i, content_hash=f"h{i}")
            await sqlite_store.put_version(v, expected_version=None if i == 1 else i - 1)
        stale = _version("ns1", file_meta.id, 6, content_hash="h6")
        with pytest.raises(ConflictError):
            await sqlite_store.put_version(stale, expected_version=3)
        # Pointer unchanged and the rejected write left no version row behind.
        f = await sqlite_store.get_file("ns1", "/a.py")
        assert f.current_version_number == 5
        versions = (await sqlite_store.list_versions(file_meta.id, limit=100))[0]
        assert len(versions) == 5
        assert stale.id not in {v.id for v in versions}

    @pytest.mark.asyncio
    async def test_list_dir_excludes_deleted(self, sqlite_store):
        """list_dir must not return files with is_deleted=True."""
        now = _now()
        await sqlite_store.put_file(
            FileMeta(
                namespace_id="ns1",
                path="/src/live.py",
                current_version_id="v1",
                current_version_number=1,
                created_at=now,
                updated_at=now,
            )
        )
        await sqlite_store.put_file(
            FileMeta(
                namespace_id="ns1",
                path="/src/gone.py",
                current_version_id="v2",
                current_version_number=2,
                created_at=now,
                updated_at=now,
                is_deleted=True,
            )
        )
        results, _ = await sqlite_store.list_dir("ns1", "/src/", limit=10_000)
        paths = {r.path for r in results}
        assert paths == {"/src/live.py"}

    @pytest.mark.asyncio
    async def test_get_version_latest(self, sqlite_store):
        file_meta = await _create_file(sqlite_store, "ns1", "/a.py")
        v1 = _version("ns1", file_meta.id, 1, content_hash="h1")
        v2 = _version("ns1", file_meta.id, 2, content_hash="h2")
        await sqlite_store.put_version(v1, expected_version=None)
        await sqlite_store.put_version(v2, expected_version=1)
        latest = await sqlite_store.get_version(file_meta.id)
        assert latest is not None
        assert latest.version_number == 2

    @pytest.mark.asyncio
    async def test_get_version_by_number(self, sqlite_store):
        file_meta = await _create_file(sqlite_store, "ns1", "/a.py")
        v1 = _version("ns1", file_meta.id, 1, content_hash="h1")
        v2 = _version("ns1", file_meta.id, 2, content_hash="h2")
        await sqlite_store.put_version(v1, expected_version=None)
        await sqlite_store.put_version(v2, expected_version=1)
        result = await sqlite_store.get_version(file_meta.id, 1)
        assert result.content_hash == "h1"

    @pytest.mark.asyncio
    async def test_list_versions(self, sqlite_store):
        file_meta = await _create_file(sqlite_store, "ns1", "/a.py")
        for i in range(1, 4):
            v = _version("ns1", file_meta.id, i, content_hash=f"h{i}")
            ev = None if i == 1 else i - 1
            await sqlite_store.put_version(v, expected_version=ev)
        versions = (await sqlite_store.list_versions(file_meta.id, limit=10_000))[0]
        assert len(versions) == 3
        assert versions[0].version_number == 3  # newest first

        # Test before cursor
        versions, _ = await sqlite_store.list_versions(file_meta.id, version_before=3, limit=10_000)
        assert len(versions) == 2
        assert versions[0].version_number == 2


class TestPermissions:
    """Task 8: permissions."""

    @pytest.mark.asyncio
    async def test_check_permission_no_rules(self, sqlite_store):
        result = await sqlite_store.check_permission("p1", "ns1", "/any/path", "read")
        assert result is False

    @pytest.mark.asyncio
    async def test_check_permission_matching_prefix(self, sqlite_store):
        perm = Permission(
            id="perm1",
            principal_id="p1",
            namespace_id="ns1",
            path_prefix="/",
            operations={"read"},
            created_at=_now(),
        )
        await sqlite_store.set_permission(perm)
        assert await sqlite_store.check_permission("p1", "ns1", "/any/path", "read") is True

    @pytest.mark.asyncio
    async def test_check_permission_most_specific(self, sqlite_store):
        # Broad read on /
        await sqlite_store.set_permission(
            Permission(
                id="perm1",
                principal_id="p1",
                namespace_id="ns1",
                path_prefix="/",
                operations={"read"},
                created_at=_now(),
            )
        )
        # Narrow write on /workspace/
        await sqlite_store.set_permission(
            Permission(
                id="perm2",
                principal_id="p1",
                namespace_id="ns1",
                path_prefix="/workspace/",
                operations={"write"},
                created_at=_now(),
            )
        )
        # write on /workspace/file.txt → True (matches /workspace/ prefix)
        assert await sqlite_store.check_permission("p1", "ns1", "/workspace/file.txt", "write") is True
        # write on /other/ → False (matches / prefix, which only has read)
        assert await sqlite_store.check_permission("p1", "ns1", "/other/file.txt", "write") is False

    @pytest.mark.asyncio
    async def test_set_and_get_permission(self, sqlite_store):
        perm = Permission(
            id="perm1",
            principal_id="p1",
            namespace_id="ns1",
            path_prefix="/",
            operations={"read", "write"},
            created_at=_now(),
        )
        await sqlite_store.set_permission(perm)
        assert await sqlite_store.check_permission("p1", "ns1", "/file", "read") is True
        assert await sqlite_store.check_permission("p1", "ns1", "/file", "write") is True

    @pytest.mark.asyncio
    async def test_set_permission_replaces_same_scope(self, sqlite_store):
        """set_permission on an existing (principal, namespace, prefix) must update, not append."""
        await sqlite_store.set_permission(
            Permission(
                id="perm1",
                principal_id="p1",
                namespace_id="ns1",
                path_prefix="/",
                operations={"read"},
                created_at=_now(),
            )
        )
        # Same scope, different id — should replace, not add a second row
        await sqlite_store.set_permission(
            Permission(
                id="perm2",
                principal_id="p1",
                namespace_id="ns1",
                path_prefix="/",
                operations={"write"},
                created_at=_now(),
            )
        )
        rows = await sqlite_store._execute_fetchall(
            "SELECT id FROM permissions WHERE principal_id='p1' AND namespace_id='ns1' AND path_prefix='/'"
        )
        assert len(rows) == 1
        # The replacement operations take effect
        assert await sqlite_store.check_permission("p1", "ns1", "/file", "write") is True
        assert await sqlite_store.check_permission("p1", "ns1", "/file", "read") is False

    @pytest.mark.asyncio
    async def test_namespace_isolation(self, sqlite_store):
        perm = Permission(
            id="perm1",
            principal_id="p1",
            namespace_id="nsA",
            path_prefix="/",
            operations={"read"},
            created_at=_now(),
        )
        await sqlite_store.set_permission(perm)
        assert await sqlite_store.check_permission("p1", "nsA", "/file", "read") is True
        assert await sqlite_store.check_permission("p1", "nsB", "/file", "read") is False


class TestAuditSearchNamesGC:
    """Task 9: audit, search meta, names, GC."""

    @pytest.mark.asyncio
    async def test_append_audit_event(self, sqlite_store):
        event = AuditEvent(
            event_id="evt1",
            timestamp=_now(),
            namespace_id="ns1",
            principal_id="p1",
            operation="write",
            path="/a.py",
        )
        await sqlite_store.append_audit_event(event)
        # Append a second
        event2 = AuditEvent(
            event_id="evt2",
            timestamp=_now(),
            namespace_id="ns1",
            principal_id="p1",
            operation="delete",
            path="/b.py",
        )
        await sqlite_store.append_audit_event(event2)
        rows = await sqlite_store._execute_fetchall("SELECT event_id FROM audit_events WHERE namespace_id='ns1'")
        assert len(rows) == 2

    def test_audit_not_updatable(self, sqlite_store):
        assert not hasattr(sqlite_store, "update_audit_event")

    @pytest.mark.asyncio
    async def test_update_search_meta(self, sqlite_store):
        file_meta = await _create_file(sqlite_store, "ns1", "/a.py")
        v = _version("ns1", file_meta.id, 1)
        await sqlite_store.put_version(v, expected_version=None)
        await sqlite_store.update_search_meta(v.id, {"key": "value"})
        fetched = await sqlite_store.get_version(file_meta.id, 1)
        assert fetched.search_meta == {"key": "value"}

    @pytest.mark.asyncio
    async def test_set_and_resolve_name(self, sqlite_store):
        await sqlite_store.set_name("namespace", "ulid123", "my-workspace")
        result = await sqlite_store.resolve_name("namespace", "my-workspace")
        assert result == "ulid123"

    @pytest.mark.asyncio
    async def test_resolve_name_missing(self, sqlite_store):
        result = await sqlite_store.resolve_name("namespace", "unknown")
        assert result is None

    @pytest.mark.asyncio
    async def test_set_name_duplicate_raises_conflict_and_store_stays_usable(self, sqlite_store):
        """A different entity claiming an existing display name raises ConflictError, the
        store stays usable after the aborted statement, and same-entity rename still works."""
        await sqlite_store.set_name("namespace", "id_A", "shared")

        # A different entity of the same type claiming "shared" is rejected cleanly.
        with pytest.raises(ConflictError):
            await sqlite_store.set_name("namespace", "id_B", "shared")

        # After the rejected write the store is still usable: the original mapping holds,
        # and a fresh, non-conflicting write succeeds.
        assert await sqlite_store.resolve_name("namespace", "shared") == "id_A"
        await sqlite_store.set_name("namespace", "id_C", "other")
        assert await sqlite_store.resolve_name("namespace", "other") == "id_C"

        # The legitimate same-entity rename still works.
        await sqlite_store.set_name("namespace", "id_A", "renamed")
        assert await sqlite_store.resolve_name("namespace", "renamed") == "id_A"

    @pytest.mark.asyncio
    async def test_list_reclaimable_versions(self, sqlite_store):
        file_meta = await _create_file(sqlite_store, "ns1", "/a.py")
        for i in range(1, 4):
            v = _version("ns1", file_meta.id, i, content_hash=f"h{i}")
            ev = None if i == 1 else i - 1
            await sqlite_store.put_version(v, expected_version=ev)
        policy = RetentionPolicy(max_recent_versions=1)
        reclaimable = await sqlite_store.list_reclaimable_versions(policy, "ns1")
        # version 1 kept (keep_first_version=True), version 3 kept (most recent)
        # version 2 is reclaimable
        assert len(reclaimable) == 1
        assert reclaimable[0].version_number == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("deleted", "keep_current", "expected"),
        [(False, True, [2]), (True, True, [2]), (False, False, [2, 3])],
        ids=["live-file", "deleted-file", "keep-current-off"],
    )
    async def test_zero_recent_versions_still_keeps_the_current_version(
        self, sqlite_store, deleted, keep_current, expected
    ):
        """RetentionPolicyModel: the first and current versions are preserved whatever
        ``max_recent_versions`` is; for a deleted file the last content version stands in
        for the tombstone, as on the tier path."""
        file_meta = await _create_file(sqlite_store, "ns1", "/a.md")
        for number in (1, 2, 3):
            await sqlite_store.put_version(
                _version("ns1", file_meta.id, number, content_hash=f"a-{number}"),
                expected_version=None if number == 1 else number - 1,
            )
        if deleted:
            await sqlite_store.put_version(
                _version("ns1", file_meta.id, 4, content_hash="tombstone", is_tombstone=True), expected_version=3
            )
        policy = RetentionPolicy(max_recent_versions=0, keep_current_version=keep_current)

        reclaimable = await sqlite_store.list_reclaimable_versions(policy, "ns1")

        assert sorted(version.version_number for version in reclaimable) == expected

    @pytest.mark.asyncio
    async def test_list_reclaimable_versions_bounds_a_page_within_one_long_history(self, sqlite_store):
        """VersionGarbageCollection: a page holds at most ``limit`` versions even when one
        file's history alone exceeds it, and the pages together hold exactly the excess."""
        file_meta = await _create_file(sqlite_store, "ns1", "/log.txt")
        for number in range(1, 10):
            await sqlite_store.put_version(
                _version("ns1", file_meta.id, number, content_hash=f"log-{number}"),
                expected_version=None if number == 1 else number - 1,
            )
        policy = RetentionPolicy(max_recent_versions=2)

        pages = []
        cursor = None
        while True:
            page, cursor = await sqlite_store.list_reclaimable_versions(policy, "ns1", after=cursor, limit=3)
            pages.append([version.version_number for version in page])
            if cursor is None:
                break

        assert all(len(page) <= 3 for page in pages)
        assert sorted(number for page in pages for number in page) == [2, 3, 4, 5, 6, 7]

    @pytest.mark.asyncio
    async def test_list_reclaimable_versions_pages_by_file_identity(self, sqlite_store):
        for path in ("/a.py", "/b.py", "/c.py"):
            file_meta = await _create_file(sqlite_store, "ns1", path)
            for version_number in range(1, 4):
                await sqlite_store.put_version(
                    _version("ns1", file_meta.id, version_number, content_hash=f"{path}-{version_number}"),
                    expected_version=None if version_number == 1 else version_number - 1,
                )

        first, cursor = await sqlite_store.list_reclaimable_versions(
            RetentionPolicy(max_recent_versions=1),
            "ns1",
            after=None,
            limit=2,
        )
        second, final_cursor = await sqlite_store.list_reclaimable_versions(
            RetentionPolicy(max_recent_versions=1),
            "ns1",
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
        file_meta = await _create_file(sqlite_store, "ns1", "/a.py")
        v1 = _version("ns1", file_meta.id, 1)
        v2 = _version("ns1", file_meta.id, 2)
        await sqlite_store.put_version(v1, expected_version=None)
        await sqlite_store.put_version(v2, expected_version=1)
        await sqlite_store.delete_versions([v1.id])
        versions = (await sqlite_store.list_versions(file_meta.id, limit=10_000))[0]
        assert len(versions) == 1
        assert versions[0].id == v2.id

    @pytest.mark.asyncio
    async def test_conforms_to_protocol(self, sqlite_store):
        assert isinstance(sqlite_store, MetadataStore)


class TestConcurrencyAndIsolation:
    """Findings 1 & 2: the single connection is serialized by an asyncio.Lock, transactions
    are exclusive per task, and reads commit so the connection is never idle-in-transaction.
    """

    @pytest.mark.asyncio
    async def test_concurrent_put_version_no_corruption(self, sqlite_store):
        """Concurrent operations on the one shared connection must not corrupt or raise:
        the lock serializes them. All 20 writes land and are readable afterward."""
        files = [await _create_file(sqlite_store, "ns", f"/f{i}.py") for i in range(20)]
        async with no_task_leaks(action="raise"):
            await asyncio.gather(
                *[sqlite_store.put_version(_version("ns", files[i].id, 1), expected_version=None) for i in range(20)]
            )
        for i in range(20):
            f = await sqlite_store.get_file("ns", f"/f{i}.py")
            assert f is not None
            assert f.current_version_number == 1
            v = await sqlite_store.get_version(files[i].id)
            assert v is not None

    @pytest.mark.asyncio
    async def test_transaction_isolation_across_tasks(self, sqlite_store):
        """A transaction() in task A is exclusive: a concurrent write in task B does not join
        A's transaction. When A rolls back, B's committed write survives and A's does not."""
        b_started = asyncio.Event()

        def _file(path: str) -> FileMeta:
            now = _now()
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
                await sqlite_store.put_file(_file("/X.py"))
                # Release control so task B contends for the lock while A holds the txn.
                b_started.set()
                await asyncio.sleep(0.05)
                raise RuntimeError("force rollback")

        async def task_b() -> None:
            # Ensure A has the lock/txn before B attempts its write (B blocks on the lock).
            await b_started.wait()
            await sqlite_store.put_file(_file("/Y.py"))

        async with no_task_leaks(action="raise"):
            results = await asyncio.gather(task_a(), task_b(), return_exceptions=True)

        # Task A raised (and rolled back); task B succeeded.
        assert isinstance(results[0], RuntimeError)
        assert results[1] is None

        # B's write is committed independently; A's write was rolled back, not committed by B.
        assert await sqlite_store.get_file("ns1", "/Y.py") is not None
        assert await sqlite_store.get_file("ns1", "/X.py") is None

    @pytest.mark.asyncio
    async def test_read_leaves_no_open_transaction(self, sqlite_store):
        """A read commits inside _operation(), so the connection is not idle-in-transaction
        afterward (the portable assertion for the Finding 2 fix)."""
        await sqlite_store.put_file(
            FileMeta(
                namespace_id="ns1",
                path="/a.py",
                current_version_id="v1",
                current_version_number=1,
                created_at=_now(),
                updated_at=_now(),
            )
        )
        result = await sqlite_store.get_file("ns1", "/a.py")
        assert result is not None
        assert sqlite_store._db.in_transaction() is False

    @pytest.mark.asyncio
    async def test_transaction_binds_connection_to_task(self, sqlite_store):
        """Concurrent task transactions use independent boundaries and complete."""
        first_written = asyncio.Event()
        release_first = asyncio.Event()

        def _file(path: str) -> FileMeta:
            now = _now()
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
                await sqlite_store.put_file(_file("/first.py"))
                first_written.set()
                await release_first.wait()

        async def second() -> None:
            await first_written.wait()
            async with sqlite_store.transaction():
                await sqlite_store.put_file(_file("/second.py"))

        first_task = asyncio.create_task(first())
        second_task = asyncio.create_task(second())
        await first_written.wait()
        assert not second_task.done()
        release_first.set()
        async with no_task_leaks(action="raise"):
            await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=1)

        assert await sqlite_store.get_file("ns1", "/first.py") is not None
        assert await sqlite_store.get_file("ns1", "/second.py") is not None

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


def _skew_store_clock(monkeypatch, skew: timedelta) -> None:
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
            created = await _create_file(other, "ns1", "/b.md")

        assert (await other.get_file("ns1", "/b.md")).id == created.id
        assert await sqlite_store.get_file("ns1", "/b.md") is None
    finally:
        await other.close()


@pytest.mark.asyncio
async def test_restore_from_trash_refuses_a_source_moved_concurrently(sqlite_store):
    """The restore compares against the trash path the caller observed, so a move that ran
    in between raises ConflictError instead of being overridden."""
    occupant = await _create_file(sqlite_store, "ns1", "/b.md")
    trashed = await sqlite_store.displace_to_trash(occupant.id)
    await sqlite_store.rename_file(occupant.id, trashed.path, "/elsewhere/b.md")

    with pytest.raises(ConflictError):
        await sqlite_store.restore_from_trash(occupant.id, trashed.path, "/restored/b.md")

    current = await sqlite_store.get_file_by_id(occupant.id)
    assert (current.path, current.former_path) == ("/elsewhere/b.md", "/b.md")


@pytest.mark.asyncio
async def test_rename_prefix_refuses_an_occupied_destination_and_moves_nothing(sqlite_store):
    """The occupancy check runs before any rename, so a free destination that sorts first
    is not taken before the occupied one fails."""
    free = await _create_file(sqlite_store, "ns1", "/a/w.md")
    moving = await _create_file(sqlite_store, "ns1", "/a/x.md")
    occupant = await _create_file(sqlite_store, "ns1", "/b/x.md")

    with pytest.raises(DestinationExistsError):
        await sqlite_store.rename_prefix("ns1", "/a/", "/b/")

    assert (await sqlite_store.get_file_by_id(free.id)).path == "/a/w.md"
    assert (await sqlite_store.get_file_by_id(moving.id)).path == "/a/x.md"
    assert (await sqlite_store.get_file_by_id(occupant.id)).path == "/b/x.md"


@pytest.mark.asyncio
async def test_root_child_listing_hides_the_trash_prefix(sqlite_store):
    await _create_file(sqlite_store, "ns1", "/c.md")
    displaced = await _create_file(sqlite_store, "ns1", "/d.md")
    await sqlite_store.displace_to_trash(displaced.id)

    children, has_more = await sqlite_store.list_children("ns1", "/", limit=100)

    assert [child.path for child in children] == ["/c.md"]
    assert has_more is False


class TestBlobRegistryAndCoordination:
    @pytest.mark.asyncio
    async def test_get_current_versions_chunks_file_ids(self, sqlite_store):
        files = []
        for index in range(501):
            file_meta = FileMeta(
                namespace_id="ns1",
                path=f"/file-{index:03}.txt",
                current_version_id="",
                current_version_number=0,
                created_at=_now(),
                updated_at=_now(),
            )
            await sqlite_store.put_file(file_meta)
            await sqlite_store.put_version(
                VersionMeta(
                    id=f"version-{index}",
                    file_id=file_meta.id,
                    namespace_id="ns1",
                    version_number=1,
                    content_hash=f"hash-{index}",
                    size=1,
                    created_at=_now(),
                    created_by="principal1",
                )
            )
            files.append(file_meta)

        current = await sqlite_store.get_current_versions("ns1", [file.id for file in files])

        assert len(current) == 501
        assert current[files[0].id].id == "version-0"
        assert current[files[-1].id].id == "version-500"

    @pytest.mark.asyncio
    async def test_reclaimable_blobs_without_blob_enumeration(self, sqlite_store):
        await sqlite_store.touch_blob("orphan")
        await sqlite_store.touch_blob("referenced")
        file_meta = FileMeta(
            namespace_id="ns1",
            path="/referenced.txt",
            current_version_id="",
            current_version_number=0,
            created_at=_now(),
            updated_at=_now(),
        )
        await sqlite_store.put_file(file_meta)
        await sqlite_store.put_version(
            VersionMeta(
                id="referenced-version",
                file_id=file_meta.id,
                namespace_id=file_meta.namespace_id,
                version_number=1,
                content_hash="referenced",
                size=1,
                created_at=_now(),
                created_by="principal1",
            )
        )

        candidates = await sqlite_store.list_reclaimable_blobs(
            timedelta(seconds=-1),
            after=None,
            limit=100,
        )

        assert candidates == ["orphan"]

    @pytest.mark.asyncio
    async def test_gc_lease_refused_while_held_and_acquirable_after_expiry(self, sqlite_store):
        assert await sqlite_store.acquire_gc_lease("sweep", "worker-a", timedelta(minutes=5)) is True
        assert await sqlite_store.acquire_gc_lease("sweep", "worker-b", timedelta(minutes=5)) is False

        await sqlite_store.release_gc_lease("sweep", "worker-a")
        assert await sqlite_store.acquire_gc_lease("sweep", "worker-a", timedelta(seconds=-1)) is True
        assert await sqlite_store.acquire_gc_lease("sweep", "worker-b", timedelta(minutes=5)) is True

    @pytest.mark.asyncio
    async def test_skewed_replica_clock_cannot_take_a_live_lease(self, sqlite_store, monkeypatch):
        """design.md Risks: lease expiry is judged on the database clock, not the caller's."""
        assert await sqlite_store.acquire_gc_lease("sweep", "worker-a", timedelta(minutes=5)) is True
        _skew_store_clock(monkeypatch, timedelta(hours=1))

        assert await sqlite_store.acquire_gc_lease("sweep", "worker-b", timedelta(minutes=5)) is False

    @pytest.mark.asyncio
    async def test_skewed_replica_clock_cannot_claim_a_freshly_touched_blob(self, sqlite_store, monkeypatch):
        """design.md Risks: the grace window is measured on the database clock."""
        assert await sqlite_store.touch_blob("hash") is True
        _skew_store_clock(monkeypatch, timedelta(days=2))

        claimed = await sqlite_store.claim_blob_for_reclaim(
            "hash", "gc-worker", timedelta(minutes=5), grace=timedelta(hours=24)
        )
        reclaimable = await sqlite_store.list_reclaimable_blobs(timedelta(hours=24), after=None, limit=10)

        assert claimed is False
        assert reclaimable == []

    @pytest.mark.asyncio
    async def test_skewed_writer_clock_cannot_take_over_a_live_fence(self, sqlite_store, monkeypatch):
        """design.md Risks: fence expiry is judged on the database clock."""
        assert await sqlite_store.touch_blob("hash") is True
        assert await sqlite_store.claim_blob_for_reclaim(
            "hash", "gc-worker", timedelta(minutes=5), grace=timedelta(seconds=-1)
        )
        _skew_store_clock(monkeypatch, timedelta(hours=1))

        assert await sqlite_store.touch_blob("hash") is False
        async with sqlite_store.transaction():
            assert await sqlite_store.retouch_blob_in_txn("hash") is False

    @pytest.mark.asyncio
    async def test_index_profile_serving_and_accepted_round_trip(self, sqlite_store):
        await sqlite_store.set_index_profile("provider", "new", {"new", "old"})
        assert await sqlite_store.get_index_profile("provider") == ("new", {"new", "old"})

        await sqlite_store.set_index_profile("provider", "new", {"new"})
        assert await sqlite_store.get_index_profile("provider") == ("new", {"new"})

    @pytest.mark.asyncio
    async def test_blob_claim_fence_blocks_touch_until_expiry(self, sqlite_store):
        assert await sqlite_store.touch_blob("hash") is True
        assert (
            await sqlite_store.claim_blob_for_reclaim(
                "hash",
                "worker",
                timedelta(seconds=-1),
                grace=timedelta(seconds=-1),
            )
            is True
        )
        assert await sqlite_store.touch_blob("hash") is True

        assert (
            await sqlite_store.claim_blob_for_reclaim(
                "hash",
                "worker",
                timedelta(minutes=5),
                grace=timedelta(seconds=-1),
            )
            is True
        )
        assert await sqlite_store.touch_blob("hash") is False


async def _page_through_list_dir(store, ns: str, prefix: str) -> list[str]:
    """Follow ``list_dir`` one entry per page, so every page after the first uses the keyset."""
    paths: list[str] = []
    after = None
    while True:
        entries, has_more = await store.list_dir(ns, prefix, after=after, limit=1)
        paths.extend(entry.path for entry in entries)
        if not has_more:
            return paths
        after = entries[-1].path


@pytest.mark.asyncio
async def test_path_order_is_byte_order(sqlite_store):
    """ListDirectoryContents/PathOrderIsByteOrder: paths page in byte (code-point) order."""
    for path in ("/d/a.txt", "/d/B.txt", "/d/_x.txt", "/p/é.txt", "/p/z.txt", "/p/Z.txt"):
        await _create_file(sqlite_store, "ns1", path)

    assert await _page_through_list_dir(sqlite_store, "ns1", "/d/") == ["/d/B.txt", "/d/_x.txt", "/d/a.txt"]
    assert await _page_through_list_dir(sqlite_store, "ns1", "/p/") == ["/p/Z.txt", "/p/z.txt", "/p/é.txt"]


# --- Collection-query contract (shared with the other store suites) ---


@pytest.mark.asyncio
async def test_list_dir_paged(sqlite_store):
    await store_collection_contract.check_list_dir_paged(sqlite_store)


@pytest.mark.asyncio
async def test_list_versions_paged(sqlite_store):
    await store_collection_contract.check_list_versions_paged(sqlite_store)


@pytest.mark.asyncio
async def test_page_bound_counts_visible_entries(sqlite_store):
    await store_collection_contract.check_page_bound_counts_visible_entries(sqlite_store)


@pytest.mark.asyncio
async def test_search_selection_paged(sqlite_store):
    await store_collection_contract.check_search_selection_paged(sqlite_store)


@pytest.mark.asyncio
async def test_list_search_files_excludes_tombstoned_current_version(sqlite_store):
    await store_collection_contract.check_list_search_files_excludes_tombstoned_current_version(sqlite_store)


@pytest.mark.asyncio
async def test_search_files_respect_parent_path(sqlite_store):
    await store_collection_contract.check_search_files_respect_parent_path(sqlite_store)


@pytest.mark.asyncio
async def test_visible_occurrences_paged(sqlite_store):
    await store_collection_contract.check_visible_occurrences_paged(sqlite_store)


@pytest.mark.asyncio
async def test_list_children_paged_and_ordered(sqlite_store):
    await store_collection_contract.check_list_children_paged_and_ordered(sqlite_store)


@pytest.mark.asyncio
async def test_count_stragglers_respects_parent_path(sqlite_store):
    await store_collection_contract.check_count_stragglers_respects_parent_path(sqlite_store)


@pytest.mark.asyncio
async def test_search_files_byte_order(sqlite_store):
    await store_collection_contract.check_search_files_byte_order(sqlite_store)
