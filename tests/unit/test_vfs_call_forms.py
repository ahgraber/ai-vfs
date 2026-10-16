"""How VFS methods refuse an argument passed by position after the first."""

from __future__ import annotations

import pytest
from tests.store_probes import record_audit_events, record_store_calls
from tests.vfs_world import self_admin


async def _world_with_file(vfs):
    namespace, principal = await self_admin(
        vfs, operations={"read", "write"}, admin_name="call-form-admin", namespace_name="call-form-namespace"
    )
    await vfs.write("/a.md", namespace_id=namespace.id, principal_id=principal.id, data=b"text")
    return namespace, principal


@pytest.mark.asyncio
async def test_second_argument_refused_by_position(vfs_instance, monkeypatch):
    """SecondArgumentRefusedByPosition: a move with the destination positional raises TypeError and changes nothing."""
    namespace, principal = await _world_with_file(vfs_instance)
    events = record_audit_events(vfs_instance, monkeypatch=monkeypatch)

    with pytest.raises(TypeError, match="positional"):
        await vfs_instance.move("/a.md", "/b.md", namespace_id=namespace.id, principal_id=principal.id)

    assert events == []
    context = {"namespace_id": namespace.id, "principal_id": principal.id}
    assert await vfs_instance.read("/a.md", **context) == b"text"
    assert await vfs_instance.lookup("/b.md", **context) is None


@pytest.mark.asyncio
async def test_namespace_refused_by_position(vfs_instance, monkeypatch):
    """NamespaceRefusedByPosition: a read with the namespace first and positional raises TypeError and reads nothing."""
    namespace, principal = await _world_with_file(vfs_instance)
    store_calls = record_store_calls(vfs_instance, monkeypatch=monkeypatch)

    with pytest.raises(TypeError, match="positional"):
        await vfs_instance.read(namespace.id, "/a.md", principal_id=principal.id)

    assert store_calls == []
