"""Integration tests for VFS versioning."""

from __future__ import annotations

import pytest
from tests.store_probes import audit_operations, set_search_meta
from tests.vfs_world import admin_and_agent


async def _agent_with_read_write_delete(vfs):
    """Return ``(namespace, admin, agent)``; the agent may read, write, and delete ``/``."""
    return await admin_and_agent(
        vfs, operations={"read", "write", "delete"}, namespace_name="test-ws", admin_name="test-admin"
    )


class TestVFSVersions:
    @pytest.mark.asyncio
    async def test_versions_returns_history(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write_delete(vfs_instance)
        for i in range(3):
            await vfs_instance.write("/a.py", namespace_id=ns.id, data=f"v{i + 1}".encode(), principal_id=p.id)
        versions = (await vfs_instance.versions("/a.py", namespace_id=ns.id, principal_id=p.id)).items
        assert len(versions) == 3
        assert versions[0].version_number == 3  # newest first

    @pytest.mark.asyncio
    async def test_versions_limit(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write_delete(vfs_instance)
        for i in range(5):
            await vfs_instance.write("/a.py", namespace_id=ns.id, data=f"v{i + 1}".encode(), principal_id=p.id)
        versions = (await vfs_instance.versions("/a.py", namespace_id=ns.id, principal_id=p.id, limit=2)).items
        assert [version.version_number for version in versions] == [5, 4]


class TestVFSRollback:
    @pytest.mark.asyncio
    async def test_rollback_creates_new_version(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write_delete(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v1 content", principal_id=p.id)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v2 content", principal_id=p.id)
        v3 = await vfs_instance.rollback("/a.py", namespace_id=ns.id, target_version=1, principal_id=p.id)
        assert v3.version_number == 3

    @pytest.mark.asyncio
    async def test_rollback_is_new_version_not_mutation(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write_delete(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v1", principal_id=p.id)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v2", principal_id=p.id)
        await vfs_instance.rollback("/a.py", namespace_id=ns.id, target_version=1, principal_id=p.id)
        versions = (await vfs_instance.versions("/a.py", namespace_id=ns.id, principal_id=p.id)).items
        nums = {v.version_number for v in versions}
        assert nums == {1, 2, 3}  # all three exist; rollback created v3, did not mutate v1 or v2

    @pytest.mark.asyncio
    async def test_rollback_read_returns_v1_content(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write_delete(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"original", principal_id=p.id)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"modified", principal_id=p.id)
        await vfs_instance.rollback("/a.py", namespace_id=ns.id, target_version=1, principal_id=p.id)
        content = await vfs_instance.read("/a.py", namespace_id=ns.id, principal_id=p.id)
        assert content == b"original"

    @pytest.mark.asyncio
    async def test_rollback_creates_audit_event(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write_delete(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v1", principal_id=p.id)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v2", principal_id=p.id)
        await vfs_instance.rollback("/a.py", namespace_id=ns.id, target_version=1, principal_id=p.id)
        ops = await audit_operations(vfs_instance, namespace_id=ns.id)
        assert "rollback" in ops

    @pytest.mark.asyncio
    async def test_rollback_permission_denied(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write_delete(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v1", principal_id=p.id)
        delete_only = await vfs_instance.create_principal("deleter")
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=delete_only.id,
            namespace_id=ns.id,
            path_prefix="/",
            operations={"delete"},
        )
        from vfs.errors import PermissionDeniedError

        with pytest.raises(PermissionDeniedError):
            await vfs_instance.rollback("/a.py", namespace_id=ns.id, target_version=1, principal_id=delete_only.id)

    @pytest.mark.asyncio
    async def test_rollback_sets_parent_version_id(self, vfs_instance):
        """RollbackCreatesNewVersion: the new version's parent_version_id points at the target."""
        ns, admin, p = await _agent_with_read_write_delete(vfs_instance)
        v1 = await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v1", principal_id=p.id)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v2", principal_id=p.id)
        v3 = await vfs_instance.rollback("/a.py", namespace_id=ns.id, target_version=1, principal_id=p.id)
        assert v3.parent_version_id == v1.id


class TestVFSVersionsPermissions:
    @pytest.mark.asyncio
    async def test_versions_permission_denied(self, vfs_instance):
        """DefaultDeny: principal with no permissions cannot list versions."""
        ns, admin, p = await _agent_with_read_write_delete(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"v1", principal_id=p.id)
        no_perm = await vfs_instance.create_principal("no-perm")
        from vfs.errors import PermissionDeniedError

        with pytest.raises(PermissionDeniedError):
            await vfs_instance.versions("/a.py", namespace_id=ns.id, principal_id=no_perm.id)


class TestVFSReindex:
    @pytest.mark.asyncio
    async def test_reindex_backfills_search_meta(self, vfs_instance):
        """SearchMetaReindex: reindex() repairs cold native-text artifacts."""
        from vfs.models import SearchArtifact

        ns, admin, p = await _agent_with_read_write_delete(vfs_instance)
        await vfs_instance.write("/a.py", namespace_id=ns.id, data=b"alpha", principal_id=p.id)
        await vfs_instance.write("/b.py", namespace_id=ns.id, data=b"beta", principal_id=p.id)

        file_a = await vfs_instance._meta.get_file(namespace_id=ns.id, path="/a.py")
        file_b = await vfs_instance._meta.get_file(namespace_id=ns.id, path="/b.py")
        ver_a = await vfs_instance._meta.get_version(file_id=file_a.id)
        ver_b = await vfs_instance._meta.get_version(file_id=file_b.id)
        await set_search_meta(vfs_instance._meta, version_id=ver_a.id, search_meta={})
        await set_search_meta(vfs_instance._meta, version_id=ver_b.id, search_meta={})

        updated = await vfs_instance.reindex(ns.id)
        assert updated == 2

        nts = vfs_instance._meta.native_text_search()
        nts_key = nts.provider_key  # "vfs.sqlite_fts5"

        ver_a = await vfs_instance._meta.get_version(file_id=file_a.id)
        ver_b = await vfs_instance._meta.get_version(file_id=file_b.id)
        assert nts_key in ver_a.search_meta
        assert SearchArtifact.from_dict(ver_a.search_meta[nts_key]).status == "ready"
        assert nts_key in ver_b.search_meta
        assert SearchArtifact.from_dict(ver_b.search_meta[nts_key]).status == "ready"
