"""Direct reads of store state that the public VFS API does not expose."""

from __future__ import annotations

import pytest

from vfs.vfs import VFS


def count_blob_reads(vfs: VFS, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the content hash of every blob ``get`` that ``vfs`` makes from now on.

    Returns the list the hashes are appended to; ``monkeypatch`` restores the blob store at teardown.
    """
    reads: list[str] = []
    original_get = vfs._blob.get

    async def record_get(content_hash: str) -> bytes:
        reads.append(content_hash)
        return await original_get(content_hash)

    monkeypatch.setattr(vfs._blob, "get", record_get)
    return reads


async def audit_operations(vfs: VFS, namespace_id: str) -> list[str]:
    """Return the operation name of every audit event recorded in ``namespace_id``."""
    rows = await vfs._meta._execute_fetchall(
        "SELECT operation FROM audit_events WHERE namespace_id=?", (namespace_id,)
    )
    return [row[0] for row in rows]
