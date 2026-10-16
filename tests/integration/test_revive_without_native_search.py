"""WriteRevivesTombstonedFile on the write path for stores without native text search.

MongoDB has no ``NativeTextSearch`` capability, so its writes take the non-native branch of
``VFS.write``; SQLite with the capability switched off takes the same branch without a server.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from tests.integration._mongo import mongo_database

from vfs.config import VFSConfig
from vfs.vfs import VFS


@pytest_asyncio.fixture(params=["mongo", "sqlite-without-native"])
async def vfs_without_native(request, tmp_path, monkeypatch) -> AsyncIterator[VFS]:
    blob_uri = f"file:///{tmp_path / 'blobs'}/"
    if request.param == "mongo":
        async with mongo_database("revive") as uri:
            vfs = VFS(VFSConfig(metadata_store_uri=uri, blob_store_uri=blob_uri, otel_enabled=False))
            await vfs.initialize()
            try:
                yield vfs
            finally:
                await vfs.close()
        return
    vfs = VFS(
        VFSConfig(metadata_store_uri=f"sqlite:///{tmp_path / 'meta.db'}", blob_store_uri=blob_uri, otel_enabled=False)
    )
    await vfs.initialize()
    monkeypatch.setattr(vfs._meta, "native_text_search", lambda: None)
    try:
        yield vfs
    finally:
        await vfs.close()


@pytest.mark.asyncio
async def test_write_revives_a_tombstoned_file_with_its_identity_and_history(vfs_without_native):
    vfs = vfs_without_native
    principal = await vfs.create_principal("revive-admin")
    namespace = await vfs.create_namespace("revive", principal_id=principal.id)
    await vfs.bootstrap_admin(principal_id=principal.id, namespace_id=namespace.id)
    await vfs.grant(
        grantor_id=principal.id,
        grantee_id=principal.id,
        namespace_id=namespace.id,
        path_prefix="/",
        operations={"admin", "read", "write", "delete"},
    )
    await vfs.write("/x.md", namespace_id=namespace.id, data=b"one", principal_id=principal.id)
    before = await vfs.stat("/x.md", namespace_id=namespace.id, principal_id=principal.id)
    await vfs.delete("/x.md", namespace_id=namespace.id, principal_id=principal.id)

    revived = await vfs.write("/x.md", namespace_id=namespace.id, data=b"three", principal_id=principal.id)

    after = await vfs.stat("/x.md", namespace_id=namespace.id, principal_id=principal.id)
    history = (await vfs.versions("/x.md", namespace_id=namespace.id, principal_id=principal.id)).items
    assert (after.id, after.is_deleted, revived.version_number) == (before.id, False, 3)
    assert [version.version_number for version in history] == [3, 2, 1]
    assert await vfs.read("/x.md", namespace_id=namespace.id, principal_id=principal.id) == b"three"
