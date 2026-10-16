"""Child spans on the server metadata backends.

Scenario: ``ChildSpansSameOnEveryBackend`` on PostgreSQL and MongoDB; the SQLite leg is
``tests/unit/test_observability.py::TestWriteSpan::test_write_child_spans``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import contextlib

import pytest
import pytest_asyncio
from tests.integration._mongo import mongo_database
from tests.integration._postgres import migrated_database
from tests.otel_capture import captured_spans, children_of, spans_named
from tests.store_probes import assert_store_calls_traced, record_store_calls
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
async def test_write_child_spans_on_backend(backend_vfs, monkeypatch):
    """ChildSpansSameOnEveryBackend: a metadata store call, the blob write, and the native index call are children of vfs.write.

    PostgreSQL also indexes the text natively; MongoDB has no native search.
    """
    ns, _, agent = await admin_and_agent(backend_vfs, operations={"read", "write"}, namespace_name="otel-backend")
    native_search = backend_vfs._meta.native_text_search() is not None
    calls = record_store_calls(backend_vfs, monkeypatch=monkeypatch)
    with captured_spans() as exporter:
        await backend_vfs.write("/a.txt", namespace_id=ns.id, data=b"hello", principal_id=agent.id)
    [write_span] = spans_named(exporter, name="vfs.write")
    children = {s.name for s in children_of(exporter, parent=write_span)}
    expected = {"blob.put"}
    if native_search:
        expected.add("search.index_text")
    assert any(name.startswith("metadata.") for name in children), children
    assert expected <= children, children
    assert [name for name, inside in calls if not inside] == []
    assert_store_calls_traced(calls, spans=exporter.get_finished_spans())


@pytest.mark.asyncio
async def test_write_child_span_names_same_on_every_backend(tmp_path):
    """ChildSpansSameOnEveryBackend: a write traces the same metadata store calls on SQLite and PostgreSQL, which both
    have native text search, and MongoDB, which has not, makes no store call they do not."""
    names = {}
    stores = {
        "sqlite": contextlib.nullcontext(f"sqlite:///{tmp_path / 'same.db'}"),
        "postgres": migrated_database("otel_same_names"),
        "mongo": mongo_database("otel_same_names"),
    }
    for backend, provision in stores.items():
        async with provision as uri:
            vfs = VFS(
                VFSConfig(metadata_store_uri=uri, blob_store_uri=f"file:///{tmp_path / backend}/", otel_enabled=True)
            )
            await vfs.initialize()
            try:
                ns, _, agent = await admin_and_agent(vfs, operations={"read", "write"}, namespace_name="otel-same")
                with captured_spans() as exporter:
                    await vfs.write("/a.txt", namespace_id=ns.id, data=b"hello", principal_id=agent.id)
                [write_span] = spans_named(exporter, name="vfs.write")
                names[backend] = {
                    s.name for s in children_of(exporter, parent=write_span) if s.name.startswith("metadata.")
                }
            finally:
                await vfs.close()

    assert names["sqlite"] == names["postgres"], names
    assert names["mongo"] <= names["sqlite"], names
