"""Local filesystem blob store with prefix directory structure."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import AsyncIterator, Iterator
import uuid

import aiofiles

from vfs.errors import NotFoundError


def _fsync_directory(directory: Path) -> None:
    """Sync ``directory`` so a rename into it survives a power loss."""
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sorted_subdirs(directory: Path) -> Iterator[Path]:
    """Yield the subdirectories of ``directory`` in sorted order, checking each one as it is reached."""
    return (child for child in sorted(directory.iterdir()) if child.is_dir())


class LocalFSBlobStore:
    """Content-addressed blob storage on the local filesystem.

    Blobs are stored at ``{base_path}/{hash[0:2]}/{hash[2:4]}/{hash}``.
    """

    def __init__(self, base_path: str | Path) -> None:
        self._base = Path(base_path)

    def _path(self, content_hash: str) -> Path:
        return self._base / content_hash[0:2] / content_hash[2:4] / content_hash

    async def put(self, *, content_hash: str, data: bytes) -> None:
        """Write the blob file, creating its prefix directories; do nothing when the file exists.

        The bytes go to a temporary file in the same directory, which is synced to disk and then
        renamed onto the blob's path; the directory is synced after the rename.  A rename within
        one directory is atomic, so the blob path holds either no file or every byte, also after
        a power loss.  A temporary file's name starts with ``.`` and :meth:`list_hashes` skips
        it.  A failed put removes its temporary file, except when the put is cancelled while the
        file is still being opened.
        """
        p = self._path(content_hash)
        if p.exists():
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        temporary = p.with_name(f".{p.name}.{uuid.uuid4().hex}")
        try:
            async with aiofiles.open(temporary, "wb") as f:
                await f.write(data)
                await f.flush()
                await asyncio.to_thread(os.fsync, f.fileno())
            os.replace(temporary, p)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        await asyncio.to_thread(_fsync_directory, p.parent)

    async def get(self, *, content_hash: str) -> bytes:
        """Return the content of the blob file.

        Raises:
            NotFoundError: no file exists for ``content_hash``.
        """
        p = self._path(content_hash)
        if not p.exists():
            raise NotFoundError(f"blob {content_hash!r} not found")
        async with aiofiles.open(p, "rb") as f:
            return await f.read()

    async def delete(self, *, content_hash: str) -> None:
        """Remove the blob file; no-op if it does not exist."""
        self._path(content_hash).unlink(missing_ok=True)

    async def exists(self, *, content_hash: str) -> bool:
        """Return True if the blob file is present on disk."""
        return self._path(content_hash).exists()

    async def put_stream(self, *, content_hash: str, stream: AsyncIterator[bytes]) -> None:
        """Not implemented for the local filesystem store."""
        raise NotImplementedError

    async def get_stream(self, *, content_hash: str) -> AsyncIterator[bytes]:
        """Not implemented for the local filesystem store."""
        raise NotImplementedError
        yield b""  # make this an async generator  # pragma: no cover

    async def list_hashes(self) -> AsyncIterator[str]:
        """Yield the name of each file two directory levels below the base path, in sorted order.

        Yield nothing when the base path does not exist.  Skip names that start with ``.``, the
        temporary files of puts in progress or interrupted.  The method does not check that a file
        name matches its prefix directories.
        """
        if not self._base.exists():
            return
        for prefix1 in _sorted_subdirs(self._base):
            for prefix2 in _sorted_subdirs(prefix1):
                for blob_file in sorted(prefix2.iterdir()):
                    if blob_file.is_file() and not blob_file.name.startswith("."):
                        yield blob_file.name

    async def close(self) -> None:
        """Do nothing: the store holds no open resource."""
