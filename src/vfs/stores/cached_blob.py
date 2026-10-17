"""Caching blob store wrapper using diskcache."""

from __future__ import annotations

import asyncio
from typing import AsyncIterator

from diskcache import Cache

from vfs.protocols.blob import BlobStore


class CachedBlobStore:
    """Wraps a ``BlobStore`` with a size-limited, least-recently-used disk cache.

    The cache lives in ``cache_dir`` and holds up to ``max_size_mb`` megabytes.  The wrapped store
    stays the source of truth.  Call ``close()`` to close both the wrapped store and the cache.
    """

    def __init__(
        self,
        inner: BlobStore,
        *,
        cache_dir: str,
        max_size_mb: int = 1024,
    ) -> None:
        self._inner = inner
        self._cache = Cache(
            cache_dir,
            size_limit=max_size_mb * 1024 * 1024,
            eviction_policy="least-recently-used",
        )

    async def put(self, *, content_hash: str, data: bytes) -> None:
        """Store the blob in the wrapped store, then in the cache, as ``BlobStore.put``."""
        await self._inner.put(content_hash=content_hash, data=data)
        await asyncio.to_thread(self._cache.set, content_hash, data)

    async def get(self, *, content_hash: str) -> bytes:
        """Return the cached bytes, or read them from the wrapped store and cache them.

        Raises:
            NotFoundError: the cache misses and the wrapped store has no blob under ``content_hash``.
        """
        hit = await asyncio.to_thread(self._cache.get, content_hash)
        if hit is not None:
            return hit
        data = await self._inner.get(content_hash=content_hash)
        await asyncio.to_thread(self._cache.set, content_hash, data)
        return data

    async def delete(self, *, content_hash: str) -> None:
        """Remove the blob from the wrapped store, then from the cache, as ``BlobStore.delete``."""
        await self._inner.delete(content_hash=content_hash)
        await asyncio.to_thread(self._cache.delete, content_hash)

    async def exists(self, *, content_hash: str) -> bool:
        """Return ``True`` when the cache holds the blob; otherwise ask the wrapped store.

        A cache hit answers without a call to the wrapped store.
        """
        hit = await asyncio.to_thread(self._cache.get, content_hash)
        if hit is not None:
            return True
        return await self._inner.exists(content_hash=content_hash)

    async def put_stream(self, *, content_hash: str, stream: AsyncIterator[bytes]) -> None:
        """Raise ``NotImplementedError``."""
        raise NotImplementedError

    async def get_stream(self, *, content_hash: str) -> AsyncIterator[bytes]:
        """Raise ``NotImplementedError``."""
        raise NotImplementedError
        yield b""  # pragma: no cover

    async def list_hashes(self) -> AsyncIterator[str]:
        """Yield the hashes the wrapped store lists; the cache is not consulted."""
        async for h in self._inner.list_hashes():
            yield h

    async def close(self) -> None:
        """Close the wrapped store, then the disk cache.

        The cache is closed even when the wrapped store's ``close`` raises.
        """
        try:
            await self._inner.close()
        finally:
            self._cache.close()
