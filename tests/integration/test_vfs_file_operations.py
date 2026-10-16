"""Integration tests for VFS file operations."""

from __future__ import annotations

import pytest
from tests.store_probes import audit_operations
from tests.vfs_world import admin_and_agent

# --- Helpers ---


async def _setup_ns_principal(vfs):
    """Create a namespace, bootstrap an admin, and grant a worker principal full operations.

    Returns (namespace, agent_principal, admin_principal). Callers that ignore
    the admin handle can unpack as `ns, p, _ = ...` or `ns, p, admin = ...`.
    """
    ns, admin, p = await admin_and_agent(
        vfs,
        operations={"read", "write", "delete"},
        namespace_name="test-ws",
        admin_name="test-admin",
        agent_name="agent-alice",
    )
    return ns, p, admin


# --- stat and list ---


class TestVFSStat:
    @pytest.mark.asyncio
    async def test_stat_returns_metadata(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/src/main.py", namespace_id=ns.id, data=b"hello", principal_id=p.id)
        meta = await vfs_instance.stat("/src/main.py", namespace_id=ns.id, principal_id=p.id)
        assert meta.path == "/src/main.py"
        assert meta.current_version_number == 1

    @pytest.mark.asyncio
    async def test_stat_not_found(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        from vfs.errors import NotFoundError

        with pytest.raises(NotFoundError):
            await vfs_instance.stat("/nonexistent", namespace_id=ns.id, principal_id=p.id)

    @pytest.mark.asyncio
    async def test_stat_permission_denied(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/file", namespace_id=ns.id, data=b"data", principal_id=p.id)
        no_perm = await vfs_instance.create_principal("no-perms")
        from vfs.errors import PermissionDeniedError

        with pytest.raises(PermissionDeniedError):
            await vfs_instance.stat("/file", namespace_id=ns.id, principal_id=no_perm.id)


class TestVFSList:
    @pytest.mark.asyncio
    async def test_list_non_recursive(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        for path in ["/src/a.py", "/src/b.py", "/src/c.py", "/src/sub/d.py"]:
            await vfs_instance.write(path, namespace_id=ns.id, data=b"x", principal_id=p.id)
        results = (await vfs_instance.list("/src/", namespace_id=ns.id, principal_id=p.id, recursive=False)).items
        paths = {r.path for r in results}
        assert paths == {"/src/a.py", "/src/b.py", "/src/c.py"}

    @pytest.mark.asyncio
    async def test_list_recursive(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        for path in ["/src/a.py", "/src/b.py", "/src/sub/c.py"]:
            await vfs_instance.write(path, namespace_id=ns.id, data=b"x", principal_id=p.id)
        results = (await vfs_instance.list("/src/", namespace_id=ns.id, principal_id=p.id, recursive=True)).items
        paths = {r.path for r in results}
        assert paths == {"/src/a.py", "/src/b.py", "/src/sub/c.py"}

    @pytest.mark.asyncio
    async def test_list_invisible_pruning(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/public/a.py", namespace_id=ns.id, data=b"x", principal_id=p.id)
        await vfs_instance.write("/secret/b.py", namespace_id=ns.id, data=b"x", principal_id=p.id)
        # Create limited principal with read on /public/ only
        limited = await vfs_instance.create_principal("limited")
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=limited.id,
            namespace_id=ns.id,
            path_prefix="/public/",
            operations={"read"},
        )
        results = (await vfs_instance.list("/", namespace_id=ns.id, principal_id=limited.id, recursive=True)).items
        paths = {r.path for r in results}
        assert paths == {"/public/a.py"}

    @pytest.mark.asyncio
    async def test_list_namespace_isolation(self, vfs_instance):
        ns_a = await vfs_instance.create_namespace("ws-a", principal_id="admin")
        ns_b = await vfs_instance.create_namespace("ws-b", principal_id="admin")
        admin_a = await vfs_instance.create_principal("admin-a")
        admin_b = await vfs_instance.create_principal("admin-b")
        await vfs_instance.bootstrap_admin(principal_id=admin_a.id, namespace_id=ns_a.id)
        await vfs_instance.bootstrap_admin(principal_id=admin_b.id, namespace_id=ns_b.id)
        p = await vfs_instance.create_principal("agent")
        await vfs_instance.grant(
            grantor_id=admin_a.id,
            grantee_id=p.id,
            namespace_id=ns_a.id,
            path_prefix="/",
            operations={"read", "write"},
        )
        await vfs_instance.grant(
            grantor_id=admin_b.id,
            grantee_id=p.id,
            namespace_id=ns_b.id,
            path_prefix="/",
            operations={"read", "write"},
        )
        await vfs_instance.write("/a.py", namespace_id=ns_a.id, data=b"a", principal_id=p.id)
        await vfs_instance.write("/b.py", namespace_id=ns_b.id, data=b"b", principal_id=p.id)
        results_a = (await vfs_instance.list("/", namespace_id=ns_a.id, principal_id=p.id, recursive=True)).items
        assert len(results_a) == 1
        assert results_a[0].path == "/a.py"


# --- write ---


class TestVFSWrite:
    @pytest.mark.asyncio
    async def test_write_returns_version_meta(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        ver = await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"hello", principal_id=p.id)
        file = await vfs_instance.stat("/a.py", namespace_id=ns.id, principal_id=p.id)
        assert ver.version_number == 1
        assert ver.file_id == file.id

    @pytest.mark.asyncio
    async def test_write_creates_new_version(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        v1 = await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v1", principal_id=p.id)
        v2 = await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v2", principal_id=p.id)
        assert v1.version_number == 1
        assert v2.version_number == 2

    @pytest.mark.asyncio
    async def test_write_content_addressed(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        v1 = await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"same", principal_id=p.id)
        v2 = await vfs_instance.write("/b.py", namespace_id=ns.id, data=b"same", principal_id=p.id)
        assert v1.content_hash == v2.content_hash

    @pytest.mark.asyncio
    async def test_write_cas_conflict(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v1", principal_id=p.id)
        from vfs.errors import ConflictError

        with pytest.raises(ConflictError):
            await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v2", principal_id=p.id, expected_version=99)

    @pytest.mark.asyncio
    async def test_write_permission_denied(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        no_perm = await vfs_instance.create_principal("no-write")
        from vfs.errors import PermissionDeniedError

        with pytest.raises(PermissionDeniedError):
            await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"x", principal_id=no_perm.id)

    @pytest.mark.asyncio
    async def test_write_creates_audit_event(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"x", principal_id=p.id)
        ops = await audit_operations(vfs_instance, namespace_id=ns.id)
        assert "write" in ops


# --- read ---


class TestVFSRead:
    @pytest.mark.asyncio
    async def test_read_returns_content(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"hello world", principal_id=p.id)
        content = await vfs_instance.read("/a.py", namespace_id=ns.id, principal_id=p.id)
        assert content == b"hello world"

    @pytest.mark.asyncio
    async def test_read_specific_version(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"first", principal_id=p.id)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"second", principal_id=p.id)
        content = await vfs_instance.read("/a.py", namespace_id=ns.id, principal_id=p.id, version_number=1)
        assert content == b"first"

    @pytest.mark.asyncio
    async def test_read_deleted_file(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        await vfs_instance.delete("/a.py", namespace_id=ns.id, principal_id=p.id)
        from vfs.errors import NotFoundError

        with pytest.raises(NotFoundError):
            await vfs_instance.read("/a.py", namespace_id=ns.id, principal_id=p.id)

    @pytest.mark.asyncio
    async def test_read_permission_denied(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        no_perm = await vfs_instance.create_principal("no-read")
        from vfs.errors import PermissionDeniedError

        with pytest.raises(PermissionDeniedError):
            await vfs_instance.read("/a.py", namespace_id=ns.id, principal_id=no_perm.id)

    @pytest.mark.asyncio
    async def test_read_not_audited(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        # Clear audit events from write
        async with vfs_instance._meta._operation():
            await vfs_instance._meta._db.exec_driver_sql("DELETE FROM audit_events WHERE namespace_id=?", (ns.id,))
        # Read should not create audit
        await vfs_instance.read("/a.py", namespace_id=ns.id, principal_id=p.id)
        rows = await vfs_instance._meta._execute_fetchall(
            "SELECT * FROM audit_events WHERE namespace_id=?", params=(ns.id,)
        )
        assert len(rows) == 0


# --- delete ---


class TestVFSDelete:
    @pytest.mark.asyncio
    async def test_delete_creates_tombstone(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        await vfs_instance.delete("/a.py", namespace_id=ns.id, principal_id=p.id)
        meta = await vfs_instance.stat("/a.py", namespace_id=ns.id, principal_id=p.id)
        assert meta.is_deleted is True

    @pytest.mark.asyncio
    async def test_delete_old_versions_still_accessible(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v1 content", principal_id=p.id)
        await vfs_instance.delete("/a.py", namespace_id=ns.id, principal_id=p.id)
        # Version 1 should still be readable
        content = await vfs_instance.read("/a.py", namespace_id=ns.id, principal_id=p.id, version_number=1)
        assert content == b"v1 content"

    @pytest.mark.asyncio
    async def test_delete_permission_denied(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        read_only = await vfs_instance.create_principal("reader")
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=read_only.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read"},
        )
        from vfs.errors import PermissionDeniedError

        with pytest.raises(PermissionDeniedError):
            await vfs_instance.delete("/a.py", namespace_id=ns.id, principal_id=read_only.id)

    @pytest.mark.asyncio
    async def test_delete_creates_audit_event(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        await vfs_instance.delete("/a.py", namespace_id=ns.id, principal_id=p.id)
        ops = await audit_operations(vfs_instance, namespace_id=ns.id)
        assert "delete" in ops


# --- copy and move ---


class TestVFSCopy:
    @pytest.mark.asyncio
    async def test_copy_to_new_path(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/src/a.py", namespace_id=ns.id, data=b"content", principal_id=p.id)
        ver = await vfs_instance.copy(namespace_id=ns.id, src="/src/a.py", dst="/dst/a.py", principal_id=p.id)
        assert ver.version_number == 1
        # Source unchanged
        src = await vfs_instance.stat("/src/a.py", namespace_id=ns.id, principal_id=p.id)
        assert src.current_version_number == 1
        # Dest readable
        content = await vfs_instance.read("/dst/a.py", namespace_id=ns.id, principal_id=p.id)
        assert content == b"content"

    @pytest.mark.asyncio
    async def test_copy_to_existing_path(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"original", principal_id=p.id)
        await vfs_instance.write("/b.py", namespace_id=ns.id, data=b"source", principal_id=p.id)
        ver = await vfs_instance.copy(namespace_id=ns.id, src="/b.py", dst="/a.py", principal_id=p.id)
        assert ver.version_number == 2

    @pytest.mark.asyncio
    async def test_copy_nonexistent_source(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        from vfs.errors import NotFoundError

        with pytest.raises(NotFoundError):
            await vfs_instance.copy(namespace_id=ns.id, src="/nope", dst="/dst", principal_id=p.id)

    @pytest.mark.asyncio
    async def test_copy_no_blob_duplication(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        v1 = await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        v2 = await vfs_instance.copy(namespace_id=ns.id, src="/a.py", dst="/b.py", principal_id=p.id)
        assert v1.content_hash == v2.content_hash

    @pytest.mark.asyncio
    async def test_copy_permission_denied(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        no_perm = await vfs_instance.create_principal("no-copy")
        from vfs.errors import PermissionDeniedError

        with pytest.raises(PermissionDeniedError):
            await vfs_instance.copy(namespace_id=ns.id, src="/a.py", dst="/b.py", principal_id=no_perm.id)

    @pytest.mark.asyncio
    async def test_copy_creates_audit_event(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        await vfs_instance.copy(namespace_id=ns.id, src="/a.py", dst="/b.py", principal_id=p.id)
        ops = await audit_operations(vfs_instance, namespace_id=ns.id)
        assert "copy" in ops


class TestVFSMove:
    @pytest.mark.asyncio
    async def test_move_to_new_path(self, vfs_instance):
        from vfs.errors import NotFoundError

        ns, p, admin = await _setup_ns_principal(vfs_instance)
        original_version = await vfs_instance.write(
            "/src/a.py", namespace_id=ns.id, data=b"content", principal_id=p.id
        )
        original_file = await vfs_instance.stat("/src/a.py", namespace_id=ns.id, principal_id=p.id)

        ver = await vfs_instance.move(namespace_id=ns.id, src="/src/a.py", dst="/dst/a.py", principal_id=p.id)

        with pytest.raises(NotFoundError):
            await vfs_instance.stat("/src/a.py", namespace_id=ns.id, principal_id=p.id)
        moved_file = await vfs_instance.stat("/dst/a.py", namespace_id=ns.id, principal_id=p.id)
        versions = (await vfs_instance.versions("/dst/a.py", namespace_id=ns.id, principal_id=p.id)).items
        assert moved_file.id == original_file.id
        assert ver.id == original_version.id
        assert [version.id for version in versions] == [original_version.id]
        assert await vfs_instance.read("/dst/a.py", namespace_id=ns.id, principal_id=p.id) == b"content"

    @pytest.mark.asyncio
    async def test_move_to_existing_path_is_refused(self, vfs_instance):
        from vfs.errors import DestinationExistsError

        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"orig", principal_id=p.id)
        await vfs_instance.write("/b.py", namespace_id=ns.id, data=b"moved", principal_id=p.id)

        with pytest.raises(DestinationExistsError):
            await vfs_instance.move(namespace_id=ns.id, src="/b.py", dst="/a.py", principal_id=p.id)

        assert await vfs_instance.read("/a.py", namespace_id=ns.id, principal_id=p.id) == b"orig"
        assert await vfs_instance.read("/b.py", namespace_id=ns.id, principal_id=p.id) == b"moved"

    @pytest.mark.asyncio
    async def test_move_nonexistent_source(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        from vfs.errors import NotFoundError

        with pytest.raises(NotFoundError):
            await vfs_instance.move(namespace_id=ns.id, src="/nope", dst="/dst", principal_id=p.id)

    @pytest.mark.asyncio
    async def test_move_permission_denied(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        read_only = await vfs_instance.create_principal("reader")
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=read_only.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"read"},
        )
        from vfs.errors import PermissionDeniedError

        with pytest.raises(PermissionDeniedError):
            await vfs_instance.move(namespace_id=ns.id, src="/a.py", dst="/b.py", principal_id=read_only.id)

    @pytest.mark.asyncio
    async def test_move_atomic_on_transactional_store(self, vfs_instance, monkeypatch):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/src.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        await vfs_instance.write("/dst.py", namespace_id=ns.id, data=b"occupied", principal_id=p.id)
        src_before = await vfs_instance.stat("/src.py", namespace_id=ns.id, principal_id=p.id)
        dst_before = await vfs_instance.stat("/dst.py", namespace_id=ns.id, principal_id=p.id)

        original_rename = vfs_instance._meta.rename_file

        async def failing_rename(*, file_id, src, dst):
            await original_rename(file_id=file_id, src=src, dst=dst)
            raise RuntimeError("Simulated rename failure")

        monkeypatch.setattr(vfs_instance._meta, "rename_file", failing_rename)

        with pytest.raises(RuntimeError, match="Simulated rename failure"):
            await vfs_instance.move(namespace_id=ns.id, src="/src.py", dst="/dst.py", principal_id=p.id, replace=True)

        src_after = await vfs_instance.stat("/src.py", namespace_id=ns.id, principal_id=p.id)
        dst_after = await vfs_instance.stat("/dst.py", namespace_id=ns.id, principal_id=p.id)
        assert src_after.id == src_before.id
        assert dst_after.id == dst_before.id
        assert dst_after.former_path is None
        assert await vfs_instance.read("/src.py", namespace_id=ns.id, principal_id=p.id) == b"data"
        assert await vfs_instance.read("/dst.py", namespace_id=ns.id, principal_id=p.id) == b"occupied"

    @pytest.mark.asyncio
    async def test_move_creates_audit_event(self, vfs_instance):
        ns, p, admin = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        await vfs_instance.move(namespace_id=ns.id, src="/a.py", dst="/b.py", principal_id=p.id)
        ops = await audit_operations(vfs_instance, namespace_id=ns.id)
        assert "move" in ops


# --- CAS, dedup, lazy I/O, ULID format, immutability ---


class TestVFSCopyCAS:
    """MetadataCASSemantics — copy with expected_version exercises the CAS branch."""

    @pytest.mark.asyncio
    async def test_copy_cas_success(self, vfs_instance):
        ns, p, _ = await _setup_ns_principal(vfs_instance)
        # Establish a current version 1 at the destination so we can target it with CAS.
        await vfs_instance.write("/src.py", namespace_id=ns.id, data=b"source", principal_id=p.id)
        await vfs_instance.write("/dst.py", namespace_id=ns.id, data=b"existing", principal_id=p.id)
        v2 = await vfs_instance.copy(
            namespace_id=ns.id, src="/src.py", dst="/dst.py", principal_id=p.id, expected_version=1
        )
        assert v2.version_number == 2

    @pytest.mark.asyncio
    async def test_copy_cas_conflict(self, vfs_instance):
        ns, p, _ = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/src.py", namespace_id=ns.id, data=b"source", principal_id=p.id)
        await vfs_instance.write("/dst.py", namespace_id=ns.id, data=b"existing", principal_id=p.id)
        from vfs.errors import ConflictError

        with pytest.raises(ConflictError):
            await vfs_instance.copy(
                namespace_id=ns.id, src="/src.py", dst="/dst.py", principal_id=p.id, expected_version=99
            )


class TestVFSWriteCASSuccess:
    """OptimisticConcurrency — VFS-level happy path."""

    @pytest.mark.asyncio
    async def test_write_cas_success_at_vfs(self, vfs_instance):
        ns, p, _ = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v1", principal_id=p.id)
        v2 = await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v2", principal_id=p.id, expected_version=1)
        assert v2.version_number == 2


class TestVFSDedupAndLazyIO:
    """ContentAddressedStorage (DeduplicatedWrite) + LazyContentResolution."""

    @pytest.mark.asyncio
    async def test_write_dedup_single_blob(self, vfs_instance):
        ns, p, _ = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"same-content", principal_id=p.id)
        await vfs_instance.write("/b.py", namespace_id=ns.id, data=b"same-content", principal_id=p.id)
        hashes = [h async for h in vfs_instance._blob.list_hashes()]
        assert len(hashes) == 1, f"expected 1 deduped blob, got {len(hashes)}: {hashes}"

    @pytest.mark.asyncio
    async def test_stat_does_not_fetch_blob(self, vfs_instance):
        ns, p, _ = await _setup_ns_principal(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"hello", principal_id=p.id)
        # Spy on blob.get — stat MUST NOT trigger it.
        calls: list[str] = []
        original_get = vfs_instance._blob.get

        async def _spy_get(*, content_hash):
            calls.append(content_hash)
            return await original_get(content_hash=content_hash)

        vfs_instance._blob.get = _spy_get
        await vfs_instance.stat("/a.py", namespace_id=ns.id, principal_id=p.id)
        assert calls == [], f"stat triggered blob fetches: {calls}"

    @pytest.mark.asyncio
    async def test_list_does_not_fetch_blob(self, vfs_instance):
        ns, p, _ = await _setup_ns_principal(vfs_instance)
        for path in ("/a.py", "/b.py", "/c.py"):
            await vfs_instance.write(path, namespace_id=ns.id, data=b"x", principal_id=p.id)
        calls: list[str] = []
        original_get = vfs_instance._blob.get

        async def _spy_get(*, content_hash):
            calls.append(content_hash)
            return await original_get(content_hash=content_hash)

        vfs_instance._blob.get = _spy_get
        await vfs_instance.list("/", namespace_id=ns.id, principal_id=p.id, recursive=True)
        assert calls == [], f"list triggered blob fetches: {calls}"


class TestULIDIdentifierFormat:
    """ULIDIdentifiers — Namespace.id and VersionMeta.id are 26-character ULID strings."""

    @pytest.mark.asyncio
    async def test_namespace_id_is_ulid_format(self, vfs_instance):
        ns = await vfs_instance.create_namespace("ws-format", principal_id="admin")
        assert len(ns.id) == 26, f"expected 26-char ULID, got {len(ns.id)}: {ns.id!r}"
        # ULID base32 charset (Crockford): excludes I, L, O, U
        valid = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
        assert set(ns.id).issubset(valid), f"namespace id has non-ULID chars: {ns.id!r}"

    @pytest.mark.asyncio
    async def test_version_id_is_ulid_format(self, vfs_instance):
        ns, p, _ = await _setup_ns_principal(vfs_instance)
        ver = await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"x", principal_id=p.id)
        assert len(ver.id) == 26, f"expected 26-char ULID, got {len(ver.id)}: {ver.id!r}"
        valid = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
        assert set(ver.id).issubset(valid)


class TestImmutableVersionHistory:
    """ImmutableVersionHistory — prior versions' content fields are not mutated by later writes."""

    @pytest.mark.asyncio
    async def test_write_does_not_mutate_prior_version(self, vfs_instance):
        ns, p, _ = await _setup_ns_principal(vfs_instance)
        v1 = await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v1-content", principal_id=p.id)
        # Snapshot every immutable field.
        snapshot = {
            "id": v1.id,
            "version_number": v1.version_number,
            "content_hash": v1.content_hash,
            "size": v1.size,
            "created_at": v1.created_at,
            "created_by": v1.created_by,
            "is_tombstone": v1.is_tombstone,
            "parent_version_id": v1.parent_version_id,
        }
        # Subsequent writes must not touch v1's record.
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v2-content", principal_id=p.id)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v3-content", principal_id=p.id)
        v1_after = await vfs_instance._meta.get_version(file_id=v1.file_id, version_number=1)
        for field, value in snapshot.items():
            assert getattr(v1_after, field) == value, f"v1 {field} mutated"


class TestAbsolutePathsOnly:
    """AbsolutePathsOnly — VFS rejects any non-absolute path argument with ValueError."""

    @pytest.mark.asyncio
    async def test_relative_path_raises_valueerror(self, vfs_instance):
        ns, p, _ = await _setup_ns_principal(vfs_instance)
        # Seed an absolute file so destination/source-style checks can target it.
        await vfs_instance.write("/seed.txt", namespace_id=ns.id, data=b"x", principal_id=p.id)

        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.stat("relative/path", namespace_id=ns.id, principal_id=p.id)
        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.list("relative/", namespace_id=ns.id, principal_id=p.id)
        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.read("relative/path", namespace_id=ns.id, principal_id=p.id)
        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.write("relative/path", namespace_id=ns.id, data=b"data", principal_id=p.id)
        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.delete("relative/path", namespace_id=ns.id, principal_id=p.id)
        # copy/move: both src and dst must be absolute
        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.copy(namespace_id=ns.id, src="relative/src", dst="/dst", principal_id=p.id)
        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.copy(namespace_id=ns.id, src="/seed.txt", dst="relative/dst", principal_id=p.id)
        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.move(namespace_id=ns.id, src="relative/src", dst="/dst", principal_id=p.id)
        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.move(namespace_id=ns.id, src="/seed.txt", dst="relative/dst", principal_id=p.id)
        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.versions("relative/path", namespace_id=ns.id, principal_id=p.id)
        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.rollback("relative/path", namespace_id=ns.id, target_version=1, principal_id=p.id)
        with pytest.raises(ValueError, match="absolute"):
            from vfs.models import SearchType

            await vfs_instance.search(
                "q", namespace_id=ns.id, scope="relative/", search_type=SearchType.GLOB, principal_id=p.id
            )
        with pytest.raises(ValueError, match="absolute"):
            await vfs_instance.reindex(ns.id, scope="relative/")

    @pytest.mark.asyncio
    async def test_absolute_path_accepted(self, vfs_instance):
        """Absolute paths must pass the boundary; downstream errors are unrelated."""
        from vfs.errors import NotFoundError

        ns, p, _ = await _setup_ns_principal(vfs_instance)

        # Seed a real file for read/stat/versions/rollback to exercise non-trivial paths.
        await vfs_instance.write("/seed.txt", namespace_id=ns.id, data=b"data", principal_id=p.id)

        # write — absolute path must not raise ValueError at boundary
        await vfs_instance.write("/abs.txt", namespace_id=ns.id, data=b"x", principal_id=p.id)
        # stat / read on existing file
        await vfs_instance.stat("/seed.txt", namespace_id=ns.id, principal_id=p.id)
        await vfs_instance.read("/seed.txt", namespace_id=ns.id, principal_id=p.id)
        # list — absolute prefix accepted
        await vfs_instance.list("/", namespace_id=ns.id, principal_id=p.id)
        # delete on existing
        await vfs_instance.delete("/abs.txt", namespace_id=ns.id, principal_id=p.id)
        # copy with both absolute
        await vfs_instance.copy(namespace_id=ns.id, src="/seed.txt", dst="/copy.txt", principal_id=p.id)
        # move with both absolute
        await vfs_instance.move(namespace_id=ns.id, src="/copy.txt", dst="/moved.txt", principal_id=p.id)
        # versions / rollback
        await vfs_instance.versions("/seed.txt", namespace_id=ns.id, principal_id=p.id)
        await vfs_instance.rollback("/seed.txt", namespace_id=ns.id, target_version=1, principal_id=p.id)
        # search / reindex — absolute scope accepted
        from vfs.models import SearchType

        await vfs_instance.search("*", namespace_id=ns.id, scope="/", search_type=SearchType.GLOB, principal_id=p.id)
        await vfs_instance.reindex(ns.id, scope="/")

        # Absolute path to a missing file: NotFoundError, not ValueError
        with pytest.raises(NotFoundError):
            await vfs_instance.stat("/does/not/exist", namespace_id=ns.id, principal_id=p.id)
