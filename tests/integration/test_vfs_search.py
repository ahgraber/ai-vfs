"""Integration tests for VFS.search."""

from __future__ import annotations

import pytest
from tests.vfs_world import admin_and_agent

from vfs.models import SearchType


async def _agent_with_read_write(vfs):
    """Return ``(namespace, admin, agent)``; the agent may read and write ``/``."""
    return await admin_and_agent(vfs, operations={"read", "write"}, namespace_name="test-ws", admin_name="test-admin")


class TestVFSSearch:
    @pytest.mark.asyncio
    async def test_glob_search(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write(vfs_instance)
        await vfs_instance.write("/src/a.py", namespace_id=ns.id, data=b"x", principal_id=p.id)
        await vfs_instance.write("/src/b.txt", namespace_id=ns.id, data=b"x", principal_id=p.id)
        await vfs_instance.write("/src/c.py", namespace_id=ns.id, data=b"x", principal_id=p.id)
        results = (
            await vfs_instance.search(
                "*.py", namespace_id=ns.id, scope="/src/", search_type=SearchType.GLOB, principal_id=p.id
            )
        ).items
        paths = {r.path for r in results}
        assert paths == {"/src/a.py", "/src/c.py"}

    @pytest.mark.asyncio
    async def test_find_search(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write(vfs_instance)
        await vfs_instance.write("/a.txt", namespace_id=ns.id, data=b"x", principal_id=p.id)
        await vfs_instance.write("/sub/b.txt", namespace_id=ns.id, data=b"x", principal_id=p.id)
        await vfs_instance.write("/c.py", namespace_id=ns.id, data=b"x", principal_id=p.id)
        results = (
            await vfs_instance.search(
                "*.txt", namespace_id=ns.id, scope="/", search_type=SearchType.FIND, principal_id=p.id
            )
        ).items
        paths = {r.path for r in results}
        assert paths == {"/a.txt", "/sub/b.txt"}

    @pytest.mark.asyncio
    async def test_regex_grep(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write(vfs_instance)
        content = b"line 1\nline 2\nline 3\nline 4\n# TODO: fix\nline 6\n"
        await vfs_instance.write("/src/main.py", namespace_id=ns.id, data=content, principal_id=p.id)
        results = (
            await vfs_instance.search(
                "TODO", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=p.id
            )
        ).items
        assert len(results) >= 1
        assert results[0].line_number == 5

    @pytest.mark.asyncio
    async def test_search_scoped_to_permissions(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write(vfs_instance)
        await vfs_instance.write("/public/a.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        await vfs_instance.write("/secret/b.py", namespace_id=ns.id, data=b"data", principal_id=p.id)
        limited = await vfs_instance.create_principal("limited")
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=limited.id,
            namespace_id=ns.id,
            path_prefix="/public/",
            operations={"read"},
        )
        results = (
            await vfs_instance.search(
                "*.py", namespace_id=ns.id, scope="/", search_type=SearchType.FIND, principal_id=limited.id
            )
        ).items
        paths = {r.path for r in results}
        assert paths == {"/public/a.py"}
