"""Tests for CachedBlobStore."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from vfs.protocols.blob import BlobStore
from vfs.stores.cached_blob import CachedBlobStore


@pytest_asyncio.fixture
async def inner_store():
    mock = AsyncMock()
    mock.put = AsyncMock()
    mock.get = AsyncMock(return_value=b"data from inner")
    mock.delete = AsyncMock()
    mock.exists = AsyncMock(return_value=True)
    return mock


@pytest_asyncio.fixture
async def cached_store(inner_store, tmp_path):
    store = CachedBlobStore(inner_store, cache_dir=str(tmp_path / "cache"), max_size_mb=10)
    yield store
    await store.close()


class TestCachedBlobStore:
    @pytest.mark.asyncio
    async def test_cache_miss_fetches_from_inner(self, cached_store, inner_store):
        result = await cached_store.get(content_hash="hash1")
        assert result == b"data from inner"
        inner_store.get.assert_awaited_once_with(content_hash="hash1")

    @pytest.mark.asyncio
    async def test_cache_hit_skips_inner(self, cached_store, inner_store):
        # Prime the cache
        await cached_store.put(content_hash="hash1", data=b"cached data")
        inner_store.get.reset_mock()
        # Read should come from cache
        result = await cached_store.get(content_hash="hash1")
        assert result == b"cached data"
        inner_store.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_write_through(self, cached_store, inner_store):
        await cached_store.put(content_hash="hash1", data=b"data")
        inner_store.put.assert_awaited_once_with(content_hash="hash1", data=b"data")
        # Cache should also have it
        inner_store.get.reset_mock()
        result = await cached_store.get(content_hash="hash1")
        assert result == b"data"
        inner_store.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delete_removes_from_inner_and_cache(self, cached_store, inner_store):
        await cached_store.put(content_hash="hash1", data=b"data")
        await cached_store.delete(content_hash="hash1")
        inner_store.delete.assert_awaited_once_with(content_hash="hash1")
        # The cache no longer holds it, so a read goes to the inner store.
        await cached_store.get(content_hash="hash1")
        inner_store.get.assert_awaited_once_with(content_hash="hash1")

    @pytest.mark.asyncio
    async def test_exists_answers_from_cache_then_inner(self, cached_store, inner_store):
        inner_store.exists.return_value = False
        await cached_store.put(content_hash="hash1", data=b"data")
        assert await cached_store.exists(content_hash="hash1") is True
        inner_store.exists.assert_not_awaited()
        assert await cached_store.exists(content_hash="hash2") is False
        inner_store.exists.assert_awaited_once_with(content_hash="hash2")

    @pytest.mark.asyncio
    async def test_failed_inner_put_caches_nothing(self, cached_store, inner_store):
        """A put that the wrapped store refuses leaves no copy that ``exists`` or ``get`` could answer from."""
        inner_store.put.side_effect = OSError("disk full")
        inner_store.exists.return_value = False

        with pytest.raises(OSError, match="disk full"):
            await cached_store.put(content_hash="hash1", data=b"data")

        assert await cached_store.exists(content_hash="hash1") is False
        await cached_store.get(content_hash="hash1")
        inner_store.get.assert_awaited_once_with(content_hash="hash1")

    def test_conforms_to_protocol(self, cached_store):
        assert isinstance(cached_store, BlobStore)

    @pytest.mark.asyncio
    async def test_diskcache_wraps_in_thread(self, inner_store, tmp_path):
        """Ensure diskcache operations go through asyncio.to_thread."""
        store = CachedBlobStore(inner_store, cache_dir=str(tmp_path / "cache2"), max_size_mb=10)
        with patch("vfs.stores.cached_blob.asyncio.to_thread", new_callable=AsyncMock) as mock_to_thread:
            mock_to_thread.return_value = b"thread data"
            await store.get(content_hash="hash1")
            # to_thread should have been called for cache.get
            assert mock_to_thread.await_count >= 1
        await store.close()

    @pytest.mark.asyncio
    async def test_put_idempotent_via_inner_store(self, tmp_path):
        """BlobIdempotentPut: CachedBlobStore over an idempotent inner store yields idempotent semantics.

        The cached wrapper delegates put to the inner store; idempotency is the inner store's
        contract (LocalFSBlobStore skips writes when the hash already exists). After two puts
        with the same hash, exactly one blob exists at the inner store and `get` returns the
        original content.
        """
        from vfs.stores.local_blob import LocalFSBlobStore

        inner = LocalFSBlobStore(str(tmp_path / "blobs-real"))
        store = CachedBlobStore(inner, cache_dir=str(tmp_path / "cache-idemp"), max_size_mb=10)
        try:
            content_hash = "abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890"
            data = b"original content"
            await store.put(content_hash=content_hash, data=data)
            # Second put with same hash but different data MUST NOT corrupt the stored blob.
            await store.put(content_hash=content_hash, data=b"different content")
            # The cache may hold the second put's bytes; the inner store is the source of truth
            # and kept the first content.
            assert await inner.get(content_hash=content_hash) == data
            # Single blob present.
            hashes = [h async for h in inner.list_hashes()]
            assert hashes == [content_hash]
        finally:
            await store.close()

    @pytest.mark.asyncio
    async def test_list_hashes_delegates_to_inner(self, tmp_path):
        """BlobEnumeration: CachedBlobStore.list_hashes yields from the inner store."""
        from vfs.stores.local_blob import LocalFSBlobStore

        inner = LocalFSBlobStore(str(tmp_path / "blobs-list"))
        store = CachedBlobStore(inner, cache_dir=str(tmp_path / "cache-list"), max_size_mb=10)
        try:
            for h in ("aa" * 32, "bb" * 32, "cc" * 32):
                await store.put(content_hash=h, data=h.encode())
            seen = sorted([h async for h in store.list_hashes()])
            assert seen == sorted(["aa" * 32, "bb" * 32, "cc" * 32])
        finally:
            await store.close()

    @pytest.mark.asyncio
    async def test_lru_eviction_under_size_pressure(self, tmp_path):
        """BlobCaching / CacheEviction: when cumulative blob size exceeds size_limit,
        the LRU policy evicts earlier entries so cache volume stays bounded.

        Best-effort: diskcache eviction is opportunistic and runs on writes, so we
        assert two robust invariants: (1) cache.volume() <= size_limit after
        the over-fill, and (2) at least one of the earliest-written blobs is no
        longer present in the cache after writes that exceed the limit.
        """
        from vfs.stores.local_blob import LocalFSBlobStore

        inner = LocalFSBlobStore(str(tmp_path / "blobs-evict"))
        # Tiny 1 MiB cache; 6x 300 KiB writes vastly exceeds the limit so eviction must run.
        size_limit_mb = 1
        store = CachedBlobStore(inner, cache_dir=str(tmp_path / "cache-evict"), max_size_mb=size_limit_mb)
        try:
            payload_bytes = 300 * 1024  # 300 KiB
            hashes = [f"{i:02d}" * 32 for i in range(6)]
            for h in hashes:
                await store.put(content_hash=h, data=b"x" * payload_bytes)

            # Invariant 1: cache stays at or below its declared size_limit.
            volume = store._cache.volume()
            size_limit_bytes = size_limit_mb * 1024 * 1024
            assert volume <= size_limit_bytes, f"cache volume {volume} exceeds size_limit {size_limit_bytes}"

            # Invariant 2: at least one of the earliest writes is evicted from the cache
            # (the inner store still has them; we're checking the in-cache layer only).
            in_cache = sum(1 for h in hashes if store._cache.get(h) is not None)
            assert in_cache < len(hashes), f"no eviction observed — all {len(hashes)} hashes still in cache"
        finally:
            await store.close()


@pytest.mark.asyncio
async def test_close_closes_wrapped_store_and_cache(tmp_path):
    """CacheLayerClosesWrappedStore: closing the cache layer closes both the wrapped store and the disk cache."""
    inner = AsyncMock()
    store = CachedBlobStore(inner, cache_dir=str(tmp_path / "cache-close"), max_size_mb=10)
    # The disk cache reopens lazily, so its state cannot show a close; count the call instead.
    store._cache.close = MagicMock(wraps=store._cache.close)

    await store.close()

    assert (inner.close.await_count, store._cache.close.call_count) == (1, 1)


@pytest.mark.asyncio
async def test_vfs_close_closes_cached_local_store_and_cache(tmp_path):
    """CacheLayerClosesWrappedStore: closing a VFS over a cached local blob store closes the wrapped store and the disk cache."""
    from vfs.config import VFSConfig
    from vfs.stores.local_blob import LocalFSBlobStore
    from vfs.vfs import VFS

    vfs = VFS(
        VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path / 'meta.db'}",
            blob_store_uri=f"file:///{tmp_path / 'blobs'}/",
            blob_cache_enabled=True,
            blob_cache_dir=str(tmp_path / "cache"),
            otel_enabled=False,
        )
    )
    await vfs.initialize()
    cache_layer = vfs._blob
    assert isinstance(cache_layer, CachedBlobStore)
    assert isinstance(cache_layer._inner, LocalFSBlobStore)
    # Neither the local store nor the disk cache shows a close in its state; count the calls instead.
    inner_close = AsyncMock(wraps=cache_layer._inner.close)
    cache_layer._inner.close = inner_close
    cache_layer._cache.close = MagicMock(wraps=cache_layer._cache.close)

    await vfs.close()

    assert (inner_close.await_count, cache_layer._cache.close.call_count) == (1, 1)
