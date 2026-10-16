"""Integration tests for Session proxy operations against a real VFS; one test forwards to a mocked VFS."""

from __future__ import annotations

import pytest
from tests.integration._mongo import mongo_database
from tests.vfs_world import admin_and_agent

from vfs.config import VFSConfig
from vfs.models import SearchType
from vfs.session import Session
from vfs.vfs import VFS


async def _setup_session(vfs, *, cwd: str = "/workspace") -> tuple[Session, str, str]:
    """Bootstrap a namespace + principal with full perms; return (session, ns_id, principal_id).

    Optionally pre-positions the session at ``cwd``.
    """
    ns, _, p = await admin_and_agent(
        vfs, operations={"read", "write", "delete"}, namespace_name="test-ws", admin_name="test-admin"
    )
    session = Session(vfs, namespace_id=ns.id, principal_id=p.id)
    if cwd != "/":
        await session.cd(cwd)
    return session, ns.id, p.id


class TestSessionProxiesVFS:
    """SessionProxiesVFS — every proxy method resolves path args through cwd before delegating."""

    @pytest.mark.asyncio
    async def test_session_read_relative(self, vfs_instance):
        session, ns_id, p_id = await _setup_session(vfs_instance)
        await vfs_instance.write("/workspace/file.txt", namespace_id=ns_id, data=b"hello", principal_id=p_id)
        content = await session.read("file.txt")
        assert content == b"hello"

    @pytest.mark.asyncio
    async def test_session_write_relative(self, vfs_instance):
        session, ns_id, p_id = await _setup_session(vfs_instance)
        await session.write("output.txt", data=b"data")
        meta = await vfs_instance.stat("/workspace/output.txt", namespace_id=ns_id, principal_id=p_id)
        assert meta.path == "/workspace/output.txt"

    @pytest.mark.asyncio
    async def test_session_list_relative(self, vfs_instance):
        """AllPathArgsResolved: a relative listing returns the files under the path resolved against cwd."""
        session, ns_id, p_id = await _setup_session(vfs_instance)
        for path in ("/workspace/src/a.py", "/workspace/src/b.py"):
            await vfs_instance.write(path, namespace_id=ns_id, data=b"x", principal_id=p_id)
        results = (await session.list("src/")).items
        paths = {r.path for r in results}
        assert paths == {"/workspace/src/a.py", "/workspace/src/b.py"}

    @pytest.mark.asyncio
    async def test_session_iter_list_relative(self, vfs_instance):
        session, ns_id, p_id = await _setup_session(vfs_instance)
        for path in ("/workspace/src/b.py", "/workspace/src/a.py", "/workspace/srcs/c.py", "/src/d.py"):
            await vfs_instance.write(path, namespace_id=ns_id, data=b"x", principal_id=p_id)
        paths = [meta.path async for meta in session.iter_list("src/", recursive=True)]
        assert paths == ["/workspace/src/a.py", "/workspace/src/b.py"]

    @pytest.mark.asyncio
    async def test_session_stat_relative(self, vfs_instance):
        session, ns_id, p_id = await _setup_session(vfs_instance)
        await vfs_instance.write("/workspace/src/main.py", namespace_id=ns_id, data=b"x", principal_id=p_id)
        meta = await session.stat("src/main.py")
        assert meta.path == "/workspace/src/main.py"

    @pytest.mark.asyncio
    async def test_session_delete_relative(self, vfs_instance):
        session, ns_id, p_id = await _setup_session(vfs_instance)
        await vfs_instance.write("/workspace/old.txt", namespace_id=ns_id, data=b"x", principal_id=p_id)
        await session.delete("old.txt")
        meta = await vfs_instance.stat("/workspace/old.txt", namespace_id=ns_id, principal_id=p_id)
        assert meta.is_deleted is True

    @pytest.mark.asyncio
    async def test_session_copy_relative_both(self, vfs_instance):
        """CopyBothPathsResolved: both relative paths of a copy resolve against cwd."""
        session, ns_id, p_id = await _setup_session(vfs_instance)
        await vfs_instance.write("/workspace/a.py", namespace_id=ns_id, data=b"data", principal_id=p_id)
        await session.copy(src="a.py", dst="../archive/a.py")
        src_content = await vfs_instance.read("/workspace/a.py", namespace_id=ns_id, principal_id=p_id)
        assert src_content == b"data"
        dst_content = await vfs_instance.read("/archive/a.py", namespace_id=ns_id, principal_id=p_id)
        assert dst_content == b"data"

    @pytest.mark.asyncio
    async def test_session_move_relative_both(self, vfs_instance):
        from vfs.errors import NotFoundError

        session, ns_id, p_id = await _setup_session(vfs_instance)
        await vfs_instance.write("/workspace/a.py", namespace_id=ns_id, data=b"data", principal_id=p_id)
        src_meta = await vfs_instance.stat("/workspace/a.py", namespace_id=ns_id, principal_id=p_id)

        await session.move(src="a.py", dst="../archive/a.py")

        with pytest.raises(NotFoundError):
            await vfs_instance.stat("/workspace/a.py", namespace_id=ns_id, principal_id=p_id)
        dst_meta = await vfs_instance.stat("/archive/a.py", namespace_id=ns_id, principal_id=p_id)
        assert dst_meta.id == src_meta.id
        dst_content = await vfs_instance.read("/archive/a.py", namespace_id=ns_id, principal_id=p_id)
        assert dst_content == b"data"

    @pytest.mark.asyncio
    async def test_session_search_relative(self, vfs_instance):
        session, ns_id, p_id = await _setup_session(vfs_instance)
        await vfs_instance.write("/workspace/src/main.py", namespace_id=ns_id, data=b"x", principal_id=p_id)
        await vfs_instance.write("/workspace/src/util.py", namespace_id=ns_id, data=b"x", principal_id=p_id)
        await vfs_instance.write("/workspace/other/note.txt", namespace_id=ns_id, data=b"x", principal_id=p_id)
        results = (await session.search("*.py", scope="src/", search_type=SearchType.GLOB)).items
        paths = {r.path for r in results}
        assert paths == {"/workspace/src/main.py", "/workspace/src/util.py"}

    @pytest.mark.asyncio
    async def test_session_search_forwards_match_mode(self):
        """Session.search(match_mode=ANY) delegates to vfs.search with match_mode=ANY intact."""
        from unittest.mock import AsyncMock

        from vfs.models import FullTextMatchMode

        mock_vfs = AsyncMock()
        mock_vfs.search.return_value = []
        session = Session(mock_vfs, namespace_id="ns-id", principal_id="p-id")

        await session.search("hello s3", scope="/", search_type=SearchType.FULLTEXT, match_mode=FullTextMatchMode.ANY)

        mock_vfs.search.assert_awaited_once()
        assert mock_vfs.search.call_args.kwargs["match_mode"] == FullTextMatchMode.ANY

    @pytest.mark.asyncio
    async def test_session_versions_relative(self, vfs_instance):
        session, ns_id, p_id = await _setup_session(vfs_instance)
        await vfs_instance.write("/workspace/file.txt", namespace_id=ns_id, data=b"v1", principal_id=p_id)
        await vfs_instance.write("/workspace/file.txt", namespace_id=ns_id, data=b"v2", principal_id=p_id)
        history = (await session.versions("file.txt")).items
        file = await session.stat("file.txt")
        assert {v.version_number for v in history} == {1, 2}
        assert all(v.file_id == file.id for v in history)

    @pytest.mark.asyncio
    async def test_session_rollback_relative(self, vfs_instance):
        session, ns_id, p_id = await _setup_session(vfs_instance)
        await vfs_instance.write("/workspace/file.txt", namespace_id=ns_id, data=b"v1", principal_id=p_id)
        await vfs_instance.write("/workspace/file.txt", namespace_id=ns_id, data=b"v2", principal_id=p_id)
        new_ver = await session.rollback("file.txt", target_version=1)
        file = await session.stat("file.txt")
        assert new_ver.file_id == file.id
        assert new_ver.version_number == 3
        content = await vfs_instance.read("/workspace/file.txt", namespace_id=ns_id, principal_id=p_id)
        assert content == b"v1"


class TestSessionCdScopedGrant:
    """CdDotDot under a directory-prefix grant — cd must produce a cwd that the
    permission check (``path.startswith(prefix)``) actually matches.
    """

    @pytest.mark.asyncio
    async def test_cd_dotdot_under_scoped_grant(self, vfs_instance):
        ns = await vfs_instance.create_namespace("scoped-ws", principal_id="admin")
        admin = await vfs_instance.create_principal("scoped-admin")
        await vfs_instance.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
        p = await vfs_instance.create_principal("scoped-agent")
        # Grant scoped strictly to the workspace prefix (with trailing slash) — not root.
        await vfs_instance.grant(
            grantor_id=admin.id,
            grantee_id=p.id,
            namespace_id=ns.id,
            path_prefix="/workspace/",
            operations={"read", "write", "delete"},
        )

        session = Session(vfs_instance, namespace_id=ns.id, principal_id=p.id)
        await session.cd("/workspace/src/")
        assert session.pwd() == "/workspace/src/"

        # cd("..") must produce a cwd that the /workspace/ grant covers; otherwise
        # _require_perm raises PermissionDeniedError.
        await session.cd("..")
        assert session.pwd() == "/workspace/"


@pytest.mark.asyncio
async def test_subtree_move_partial_on_mongo_is_never_lossy(tmp_path, monkeypatch):
    """SubtreeMovePartialOnBestEffortStore end to end on standalone MongoDB.

    The second rename fails after the first persisted.  Every file stays reachable, at its
    source or its destination, with its history, and the audit event lists what completed.
    """
    async with mongo_database("partial_move") as uri:
        vfs = VFS(
            VFSConfig(metadata_store_uri=uri, blob_store_uri=f"file:///{tmp_path / 'blobs'}/", otel_enabled=False)
        )
        await vfs.initialize()
        try:
            session, _namespace_id, principal_id = await _setup_session(vfs, cwd="/")
            for name in ("1", "2"):
                await session.write(f"/src/{name}.md", data=f"{name}-v1".encode())
                await session.write(f"/src/{name}.md", data=f"{name}-v2".encode())
            second = await session.stat("/src/2.md")
            original_rename = vfs._meta.rename_file

            async def fail_on_second(*, file_id, src, dst):
                if file_id == second.id:
                    raise RuntimeError("store failed mid-move")
                await original_rename(file_id=file_id, src=src, dst=dst)

            monkeypatch.setattr(vfs._meta, "rename_file", fail_on_second)
            with pytest.raises(RuntimeError, match="mid-move"):
                await session.move(src="/src/", dst="/dst/")

            moved_history = (await session.versions("/dst/1.md")).items
            unmoved_history = (await session.versions("/src/2.md")).items
            move_events = [doc async for doc in vfs._meta._db.audit_events.find({"operation": "move"})]
        finally:
            await vfs.close()

    assert [version.version_number for version in moved_history] == [2, 1]
    assert [version.version_number for version in unmoved_history] == [2, 1]
    [move_event] = move_events
    assert move_event["principal_id"] == principal_id
    assert move_event["detail"]["partial"] is True
    assert [entry["dst"] for entry in move_event["detail"]["moved"]] == ["/dst/1.md"]
