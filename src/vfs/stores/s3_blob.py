"""S3-backed blob store, implemented with aiobotocore's async client.

Importable only when the ``s3`` extra (``aiobotocore``) is installed; the URI resolver
guards the import and raises an actionable error otherwise. ``aiobotocore`` is imported
at module scope, so this module must not be imported unless the driver is present.

It meets the same ``BlobStore`` contract as ``LocalFSBlobStore``, except that ``list_hashes``
skips keys outside the sharded layout.

Construction opens no connection.  The first call opens an ``aiobotocore`` client, which the
store holds until ``close()``.

Credentials, region, and endpoint URL come from the standard botocore environment
(``AWS_ACCESS_KEY_ID``, ``AWS_SECRET_ACCESS_KEY``, ``AWS_REGION``,
``AWS_ENDPOINT_URL_S3`` for MinIO/test setups, and the rest of the botocore config
chain). This store does not parse any custom env vars or accept overrides — callers
choose region/endpoint via the environment, matching botocore's documented contract.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

from aiobotocore.session import get_session
from botocore.exceptions import ClientError

from vfs.errors import NotFoundError

#: ClientError ``Error.Code`` values that mean "object not present".
#: ``head_object`` returns ``404`` / ``NotFound``; ``get_object`` returns ``NoSuchKey``.
_NOT_FOUND_CODES = frozenset({"404", "NoSuchKey", "NotFound"})


def _is_not_found(exc: ClientError) -> bool:
    """Return ``True`` when the error code means the object is absent."""
    code = exc.response.get("Error", {}).get("Code")
    return code in _NOT_FOUND_CODES


def _content_hash_from_key(key: str | None) -> str | None:
    """Return the content hash a blob key ``.../ab/cd/<hash>`` names, or ``None`` for any other key.

    ``ab`` and ``cd`` are two-character names, and the hash starts with them joined.
    """
    if not key:
        return None
    segments = key.split("/")
    if len(segments) < 3:
        return None
    ab, cd, content_hash = segments[-3:]
    if len(ab) != 2 or len(cd) != 2 or not content_hash.startswith(ab + cd):
        return None
    return content_hash


class S3BlobStore:
    """Blob store backed by S3, or an S3-compatible service, through aiobotocore.

    Keys are ``{prefix}/{hash[0:2]}/{hash[2:4]}/{hash}``.  See the module docstring for the connection
    model and the credential and endpoint settings.
    """

    def __init__(self, uri: str) -> None:
        """Parse the ``s3://bucket[/prefix]`` URI; open no connection.

        The prefix may be empty or contain slashes.

        Raises:
            ValueError: the URI has no bucket.
        """
        parts = urlsplit(uri)
        if not parts.netloc:
            raise ValueError(f"s3 URI must include a bucket: {uri!r}")
        self._bucket = parts.netloc
        # ``urlsplit`` leaves a leading slash on the path; strip it so the prefix joins
        # cleanly with the sharded key layout and an empty path yields an empty prefix.
        self._prefix = parts.path.lstrip("/")
        self._session = get_session()
        self._client: Any | None = None
        # AsyncExitStack owns the lifetime of the aiobotocore client async context
        # manager so close() can release it deterministically without re-implementing
        # the __aenter__ / __aexit__ pairing by hand.
        self._exit_stack: AsyncExitStack | None = None
        # Serializes the first-open path so concurrent first-use callers never both enter
        # the aiobotocore client context manager and leak one of the resulting aiohttp
        # connection pools. Lock binds to the running loop on first acquisition, so it is
        # safe to instantiate here.
        self._open_lock = asyncio.Lock()

    # --- Key layout ---

    def _key(self, content_hash: str) -> str:
        """Return the object key, without the prefix segment when the prefix is empty."""
        sharded = f"{content_hash[0:2]}/{content_hash[2:4]}/{content_hash}"
        return f"{self._prefix}/{sharded}" if self._prefix else sharded

    # --- Lifecycle ---

    async def _ensure_client(self) -> Any:
        """Open the aiobotocore client on first use; return the cached client otherwise.

        At most one client (and its ``aiohttp`` pool) is created per store instance, even
        under concurrent first use.
        """
        if self._client is not None:
            return self._client
        async with self._open_lock:
            if self._client is None:
                self._exit_stack = AsyncExitStack()
                client_cm = self._session.create_client("s3")
                self._client = await self._exit_stack.enter_async_context(client_cm)
        return self._client

    async def close(self) -> None:
        """Release the aiobotocore client; do nothing when the store never opened one."""
        if self._exit_stack is not None:
            await self._exit_stack.aclose()
            self._exit_stack = None
        self._client = None

    # --- BlobStore protocol ---

    async def put(self, *, content_hash: str, data: bytes) -> None:
        """Upload ``data``, unless a ``head_object`` call finds the key present.

        The check and the upload are separate calls.  Two concurrent puts of one hash can both upload.
        """
        client = await self._ensure_client()
        key = self._key(content_hash)
        try:
            await client.head_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if not _is_not_found(exc):
                raise
        else:
            return  # Already present; idempotent put is a no-op.
        await client.put_object(Bucket=self._bucket, Key=key, Body=data)

    async def get(self, *, content_hash: str) -> bytes:
        """Return the object bytes.

        Raises:
            NotFoundError: the key is absent.
        """
        client = await self._ensure_client()
        key = self._key(content_hash)
        try:
            response = await client.get_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if _is_not_found(exc):
                raise NotFoundError(f"blob {content_hash!r} not found") from exc
            raise
        async with response["Body"] as body:
            return await body.read()

    async def delete(self, *, content_hash: str) -> None:
        """Delete the object; do nothing when the key is absent."""
        client = await self._ensure_client()
        key = self._key(content_hash)
        try:
            # Some S3-compatible backends report NoSuchKey / 404 for a missing key.
            await client.delete_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if not _is_not_found(exc):
                raise

    async def exists(self, *, content_hash: str) -> bool:
        """Return ``True`` when ``head_object`` succeeds, ``False`` on a not-found error."""
        client = await self._ensure_client()
        key = self._key(content_hash)
        try:
            await client.head_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if _is_not_found(exc):
                return False
            raise
        return True

    async def put_stream(self, *, content_hash: str, stream: AsyncIterator[bytes]) -> None:
        """Not implemented for the S3 store."""
        raise NotImplementedError

    async def get_stream(self, *, content_hash: str) -> AsyncIterator[bytes]:
        """Not implemented for the S3 store."""
        raise NotImplementedError
        yield b""  # make this an async generator  # pragma: no cover

    async def list_hashes(self) -> AsyncIterator[str]:
        """Yield the hash of each object under the prefix, using the ``list_objects_v2`` paginator.

        The method skips a key unless its last three ``/``-separated segments are two 2-character names
        and a hash that starts with those two names joined.
        """
        client = await self._ensure_client()
        paginator = client.get_paginator("list_objects_v2")
        kwargs: dict[str, Any] = {"Bucket": self._bucket}
        if self._prefix:
            kwargs["Prefix"] = self._prefix
        async for page in paginator.paginate(**kwargs):
            for obj in page.get("Contents") or []:
                content_hash = _content_hash_from_key(obj.get("Key"))
                if content_hash is not None:
                    yield content_hash
