"""Integration tests for VFS.search."""

from __future__ import annotations

import pytest
from tests.vfs_world import admin_and_agent

from vfs.models import SearchType


async def _agent_with_read_write(vfs):
    """Return ``(namespace, admin, agent)``; the agent may read and write ``/``."""
    return await admin_and_agent(vfs, {"read", "write"}, namespace_name="test-ws", admin_name="test-admin")


class TestVFSSearch:
    @pytest.mark.asyncio
    async def test_glob_search(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write(vfs_instance)
        await vfs_instance.write(ns.id, "/src/a.py", b"x", principal_id=p.id)
        await vfs_instance.write(ns.id, "/src/b.txt", b"x", principal_id=p.id)
        await vfs_instance.write(ns.id, "/src/c.py", b"x", principal_id=p.id)
        results = (
            await vfs_instance.search(ns.id, "*.py", scope="/src/", search_type=SearchType.GLOB, principal_id=p.id)
        ).items
        paths = {r.path for r in results}
        assert paths == {"/src/a.py", "/src/c.py"}

    @pytest.mark.asyncio
    async def test_find_search(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write(vfs_instance)
        await vfs_instance.write(ns.id, "/a.txt", b"x", principal_id=p.id)
        await vfs_instance.write(ns.id, "/sub/b.txt", b"x", principal_id=p.id)
        await vfs_instance.write(ns.id, "/c.py", b"x", principal_id=p.id)
        results = (
            await vfs_instance.search(ns.id, "*.txt", scope="/", search_type=SearchType.FIND, principal_id=p.id)
        ).items
        paths = {r.path for r in results}
        assert paths == {"/a.txt", "/sub/b.txt"}

    @pytest.mark.asyncio
    async def test_regex_grep(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write(vfs_instance)
        content = b"line 1\nline 2\nline 3\nline 4\n# TODO: fix\nline 6\n"
        await vfs_instance.write(ns.id, "/src/main.py", content, principal_id=p.id)
        results = (
            await vfs_instance.search(ns.id, "TODO", scope="/", search_type=SearchType.REGEX, principal_id=p.id)
        ).items
        assert len(results) >= 1
        assert results[0].line_number == 5

    @pytest.mark.asyncio
    async def test_search_scoped_to_permissions(self, vfs_instance):
        ns, admin, p = await _agent_with_read_write(vfs_instance)
        await vfs_instance.write(ns.id, "/public/a.py", b"data", principal_id=p.id)
        await vfs_instance.write(ns.id, "/secret/b.py", b"data", principal_id=p.id)
        limited = await vfs_instance.create_principal("limited")
        await vfs_instance.grant(
            granter_id=admin.id,
            target_principal_id=limited.id,
            namespace_id=ns.id,
            path_prefix="/public/",
            operations={"read"},
        )
        results = (
            await vfs_instance.search(ns.id, "*.py", scope="/", search_type=SearchType.FIND, principal_id=limited.id)
        ).items
        paths = {r.path for r in results}
        assert paths == {"/public/a.py"}

    @pytest.mark.asyncio
    async def test_unknown_capability_rejected(self, vfs_instance):
        """UnknownCapabilityRejected: a search type the VFS does not serve raises ValueError naming those it does."""
        ns, admin, p = await _agent_with_read_write(vfs_instance)
        with pytest.raises(ValueError, match="semantic") as raised:
            await vfs_instance.search(
                ns.id, "meaning of life", scope="/", search_type=SearchType.SEMANTIC, principal_id=p.id
            )
        assert all(name in str(raised.value) for name in ("find", "fulltext", "glob", "regex"))
