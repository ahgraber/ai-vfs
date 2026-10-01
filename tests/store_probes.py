"""Direct reads of store state that the public VFS API does not expose."""

from __future__ import annotations

from vfs.vfs import VFS


async def audit_operations(vfs: VFS, namespace_id: str) -> list[str]:
    """Return the operation name of every audit event recorded in ``namespace_id``."""
    rows = await vfs._meta._execute_fetchall(
        "SELECT operation FROM audit_events WHERE namespace_id=?", (namespace_id,)
    )
    return [row[0] for row in rows]
