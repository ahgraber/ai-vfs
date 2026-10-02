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

    async def make(ns_id: str, display_name: str = "test-admin"):
        admin = await vfs_instance.create_principal(display_name)
        await vfs_instance.bootstrap_admin(admin.id, ns_id)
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
async def vfs_inst(tmp_path):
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
async def vfs_nts(vfs_inst):
    """``vfs_inst`` with SQLite FTS5 native text search; skips when the trigram tokenizer is missing."""
    if vfs_inst._meta.native_text_search() is None:
        pytest.skip("FTS5 trigram tokenizer not available (SQLite < 3.34)")
    return vfs_inst


@pytest_asyncio.fixture
async def sqlite_store():
    """Initialized in-memory SQLite metadata store."""
    store = SQLiteMetadataStore(":memory:")
    await store.initialize()
    yield store
    await store.close()
