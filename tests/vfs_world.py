"""Namespace and principal bootstrap recipes shared by the VFS test suites."""

from __future__ import annotations

from collections.abc import Mapping, Set

from vfs.models import Namespace, Principal
from vfs.vfs import VFS


async def self_admin(
    vfs: VFS, operations: Set[str], *, admin_name: str, namespace_name: str
) -> tuple[Namespace, Principal]:
    """Create a principal that owns a new namespace and holds ``operations`` on ``/``.

    The principal is also the namespace's bootstrap admin.
    """
    principal = await vfs.create_principal(admin_name)
    namespace = await vfs.create_namespace(namespace_name, created_by=principal.id)
    await vfs.bootstrap_admin(principal_id=principal.id, namespace_id=namespace.id)
    await vfs.grant(
        granter_id=principal.id,
        target_principal_id=principal.id,
        namespace_id=namespace.id,
        path_prefix="/",
        operations=set(operations),
    )
    return namespace, principal


async def admin_and_reader(
    vfs: VFS,
    grants: Mapping[str, Set[str]],
    *,
    namespace_name: str,
    admin_name: str = "admin",
    reader_name: str = "reader",
) -> tuple[Namespace, Principal, Principal]:
    """Create a ``self_admin`` namespace whose admin may admin, read, and write ``/``, and a reader.

    The reader holds ``grants``: the operations granted on each path prefix, applied in order.
    Returns ``(namespace, admin, reader)``.
    """
    namespace, admin = await self_admin(
        vfs, {"admin", "read", "write"}, admin_name=admin_name, namespace_name=namespace_name
    )
    reader = await vfs.create_principal(reader_name)
    for prefix, operations in grants.items():
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=reader.id,
            namespace_id=namespace.id,
            path_prefix=prefix,
            operations=set(operations),
        )
    return namespace, admin, reader


async def secret_reader_and_outsider(
    vfs: VFS,
    *,
    namespace: Namespace,
    admin: Principal,
    outsider_operations: Set[str] = frozenset({"read"}),
) -> tuple[Principal, Principal]:
    """Create a reader of ``/secret/`` and an outsider who holds ``outsider_operations`` on ``/`` but nothing on ``/secret/``.

    A file displaced from ``/secret/`` into the trash is visible to the reader and hidden from
    the outsider, whose grants cover every other path. Returns ``(reader, outsider)``.
    """
    reader = await vfs.create_principal("former-path-reader")
    outsider = await vfs.create_principal("outsider")
    for principal, prefix, operations in (
        (reader, "/secret/", {"read"}),
        (outsider, "/", set(outsider_operations)),
        (outsider, "/secret/", set()),
    ):
        await vfs.grant(
            granter_id=admin.id,
            target_principal_id=principal.id,
            namespace_id=namespace.id,
            path_prefix=prefix,
            operations=operations,
        )
    return reader, outsider


async def admin_and_agent(
    vfs: VFS,
    operations: Set[str],
    *,
    namespace_name: str = "ns",
    admin_name: str = "admin",
    agent_name: str = "agent",
) -> tuple[Namespace, Principal, Principal]:
    """Create a namespace with a bootstrap admin and an agent holding ``operations`` on ``/``.

    Returns ``(namespace, admin, agent)``.
    """
    namespace = await vfs.create_namespace(namespace_name, created_by="admin")
    admin = await vfs.create_principal(admin_name)
    await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=namespace.id)
    agent = await vfs.create_principal(agent_name)
    await vfs.grant(
        granter_id=admin.id,
        target_principal_id=agent.id,
        namespace_id=namespace.id,
        path_prefix="/",
        operations=set(operations),
    )
    return namespace, admin, agent
