"""Blob store: the protocol a store implements to hold file content.

The VFS keeps file content apart from its records.  A metadata store holds the records; a blob
store holds the bytes.  The VFS calls the blob store, and a store author implements
:class:`BlobStore`.  The protocol is structural: a class needs no base class, only the methods.
The package ships a local-directory store, an S3 store,
and a caching wrapper that fronts another blob store.

A blob store is content-addressed.  The VFS names each blob by its content hash, the BLAKE3
hex digest of the bytes, so two writes of the same bytes share one blob.  The store treats the
hash as a hex string key.  The store keeps no record of which files use a blob: the metadata store
tracks that, and garbage collection calls ``delete`` for a blob that nothing references.

Start with :class:`BlobStore`.

Notes:
    The VFS never calls ``put_stream`` or ``get_stream``.  Every shipped store raises
    ``NotImplementedError`` from both.  A class that omits either method does not
    satisfy ``BlobStore``.

See Also:
    protocols.metadata: the protocol for the records.
    stores: the shipped implementations and the store URI schemes.
"""

from __future__ import annotations

from typing import AsyncIterator, Protocol, runtime_checkable


@runtime_checkable
class BlobStore(Protocol):
    """Stores file content as bytes under a content hash.

    The VFS creates one blob store from ``VFSConfig.blob_store_uri`` and closes it in
    :meth:`VFS.close`.  A blob stays in the store until ``delete`` removes it.
    """

    async def put(self, *, content_hash: str, data: bytes) -> None:
        """Store ``data`` under ``content_hash``.

        A call for a hash that is already stored changes nothing, because the same hash names
        the same bytes.
        """
        ...

    async def get(self, *, content_hash: str) -> bytes:
        """Return the bytes stored under ``content_hash``.

        Raises:
            NotFoundError: no blob is stored under ``content_hash``.
        """
        ...

    async def delete(self, *, content_hash: str) -> None:
        """Remove the blob stored under ``content_hash``.

        A call for a hash that is not stored does nothing.
        """
        ...

    async def exists(self, *, content_hash: str) -> bool:
        """Return ``True`` when a blob is stored under ``content_hash``."""
        ...

    async def put_stream(self, *, content_hash: str, stream: AsyncIterator[bytes]) -> None:
        """Store the chunks of ``stream`` under ``content_hash``.

        The VFS never calls this method.  A store may raise ``NotImplementedError``, as the
        shipped stores do.
        """
        ...

    async def get_stream(self, *, content_hash: str) -> AsyncIterator[bytes]:
        """Yield the bytes stored under ``content_hash`` in chunks.

        The VFS never calls this method.  A store may raise ``NotImplementedError``, as the
        shipped stores do.
        """
        ...

    def list_hashes(self) -> AsyncIterator[str]:
        """Yield the content hash of every blob in the store, in no required order.

        Call it with ``async for``.  :meth:`VFS.repair_blob_registry` compares the result with
        the metadata store's registry of hashes.

        Notes:
            The call reads the whole store, so its cost grows with the number of blobs.
        """
        ...

    async def close(self) -> None:
        """Release the connections and other resources the store holds; a store that holds none does nothing.

        A store that wraps another blob store closes the wrapped store.
        """
        ...
