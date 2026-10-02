"""Child spans on the server metadata backends.

Scenario: ``ChildSpansSameOnEveryBackend`` on PostgreSQL and MongoDB; the SQLite leg is
``tests/unit/test_observability.py::TestWriteSpan::test_write_child_spans``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from tests.integration._mongo import mongo_database
from tests.integration._postgres import migrated_database
from tests.otel_capture import children_of, install_sdk_exporter, spans_named
from tests.vfs_world import admin_and_agent

from vfs.config import VFSConfig
from vfs.vfs import VFS


@pytest_asyncio.fixture(params=["postgres", "mongo"])
async def backend_vfs(request, tmp_path) -> AsyncIterator[VFS]:
    provision = migrated_database if request.param == "postgres" else mongo_database
    async with provision("otel_backends") as uri:
        vfs = VFS(
            VFSConfig(
                metadata_store_uri=uri,
                blob_store_uri=f"file:///{tmp_path / 'blobs'}/",
                otel_enabled=True,
            )
        )
        await vfs.initialize()
        try:
            yield vfs
        finally:
            await vfs.close()


@pytest.mark.asyncio
async def test_write_child_spans_on_backend(backend_vfs):
    """ChildSpansSameOnEveryBackend: metadata.get_file and blob.put are children of vfs.write."""
    ns, _, agent = await admin_and_agent(backend_vfs, {"read", "write"}, namespace_name="otel-backend")
    exporter, restore = install_sdk_exporter()
    try:
        await backend_vfs.write(ns.id, "/a.txt", b"hello", principal_id=agent.id)
    finally:
        restore()
    [write_span] = spans_named(exporter, "vfs.write")
    assert {"metadata.get_file", "blob.put"} <= {s.name for s in children_of(exporter, write_span)}
