"""Shared test fixtures."""

from __future__ import annotations

import pytest
import pytest_asyncio

from vfs.config import VFSConfig
from vfs.stores.sqlite_metadata import SQLiteMetadataStore
from vfs.vfs import VFS


@pytest_asyncio.fixture
async def vfs_instance(tmp_path):
    db_path = str(tmp_path / "test.db")
    blob_path = str(tmp_path / "blobs")
    config = VFSConfig(
        metadata_store_uri=f"sqlite:///{db_path}",
        blob_store_uri=f"file:///{blob_path}/",
        otel_enabled=False,
        audit_log_enabled=True,
    )
    vfs = VFS(config)
    await vfs.initialize()
    yield vfs
    await vfs.close()


@pytest_asyncio.fixture
async def admin_factory(vfs_instance):
    """Return an async callable that bootstraps a fresh admin principal in a namespace."""

    async def make(namespace_id: str, *, display_name: str = "test-admin"):
        admin = await vfs_instance.create_principal(display_name)
        await vfs_instance.bootstrap_admin(principal_id=admin.id, namespace_id=namespace_id)
        return admin

    return make


@pytest_asyncio.fixture
async def otel_vfs_instance(tmp_path):
    """VFS instance with otel_enabled=True for span/metric instrumentation tests."""
    db_path = str(tmp_path / "test_otel.db")
    blob_path = str(tmp_path / "blobs_otel")
    config = VFSConfig(
        metadata_store_uri=f"sqlite:///{db_path}",
        blob_store_uri=f"file:///{blob_path}/",
        otel_enabled=True,
        audit_log_enabled=True,
    )
    vfs = VFS(config)
    await vfs.initialize()
    yield vfs
    await vfs.close()


@pytest_asyncio.fixture
async def vfs_no_audit(tmp_path):
    """SQLite + local-FS VFS with audit logging off, for tests that do not read audit rows."""
    config = VFSConfig(
        metadata_store_uri=f"sqlite:///{tmp_path / 'test.db'}",
        blob_store_uri=f"file:///{tmp_path / 'blobs'}/",
        otel_enabled=False,
        audit_log_enabled=False,
        blob_cache_enabled=False,
    )
    vfs = VFS(config)
    await vfs.initialize()
    yield vfs
    await vfs.close()


@pytest_asyncio.fixture
async def small_page_vfs(request, tmp_path):
    """SQLite VFS whose default page holds two items, so iterators and listings span pages.

    An indirect parameter replaces the page settings: a dict of ``VFSConfig`` fields such as
    ``{"page_size": 1, "page_max": 2}``.
    """
    config = VFSConfig(
        metadata_store_uri=f"sqlite:///{tmp_path / 'meta.db'}",
        blob_store_uri=f"file:///{tmp_path / 'blobs'}/",
        otel_enabled=False,
        **getattr(request, "param", {"page_size": 2}),
    )
    vfs = VFS(config)
    await vfs.initialize()
    yield vfs
    await vfs.close()


@pytest_asyncio.fixture
async def vfs_nts(vfs_no_audit):
    """``vfs_no_audit`` with SQLite FTS5 native text search; skips when the trigram tokenizer is missing."""
    if vfs_no_audit._meta.native_text_search() is None:
        pytest.skip("FTS5 trigram tokenizer not available (SQLite < 3.34)")
    return vfs_no_audit


@pytest_asyncio.fixture
async def sqlite_store():
    """Initialized in-memory SQLite metadata store."""
    store = SQLiteMetadataStore(":memory:")
    await store.initialize()
    yield store
    await store.close()
