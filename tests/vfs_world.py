"""Namespace and principal bootstrap recipes shared by the VFS test suites."""

from __future__ import annotations

from collections.abc import Mapping, Set

from tests.store_builders import utc_now

from vfs.models import Namespace, Permission, Principal
from vfs.vfs import VFS

TRASH_WRITE_REFUSAL = (
    "The trash holds only deleted files and cannot be written to. To edit a deleted file, restore it "
    "by moving it out of the trash, then edit it at the path you restored it to."
)
"""The refusal of a write into the trash, as the file-operations spec quotes it."""


async def self_admin(
    vfs: VFS, *, operations: Set[str], admin_name: str, namespace_name: str
) -> tuple[Namespace, Principal]:
    """Create a principal that owns a new namespace and holds ``operations`` on ``/``.

    The principal is also the namespace's bootstrap admin.
    """
    principal = await vfs.create_principal(admin_name)
    namespace = await vfs.create_namespace(namespace_name, principal_id=principal.id)
    await vfs.bootstrap_admin(principal_id=principal.id, namespace_id=namespace.id)
    await vfs.grant(
        grantor_id=principal.id,
        grantee_id=principal.id,
        namespace_id=namespace.id,
        path_prefix="/",
        operations=set(operations),
    )
    return namespace, principal


async def admin_and_reader(
    vfs: VFS,
    *,
    grants: Mapping[str, Set[str]],
    namespace_name: str,
    admin_name: str = "admin",
    reader_name: str = "reader",
) -> tuple[Namespace, Principal, Principal]:
    """Create a ``self_admin`` namespace whose admin may admin, read, and write ``/``, and a reader.

    The reader holds ``grants``: the operations granted on each path prefix, applied in order.
    Returns ``(namespace, admin, reader)``.
    """
    namespace, admin = await self_admin(
        vfs, operations={"admin", "read", "write"}, admin_name=admin_name, namespace_name=namespace_name
    )
    reader = await vfs.create_principal(reader_name)
    for prefix, operations in grants.items():
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=reader.id,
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
            grantor_id=admin.id,
            grantee_id=principal.id,
            namespace_id=namespace.id,
            path_prefix=prefix,
            operations=operations,
        )
    return reader, outsider


async def displace_secret(vfs: VFS, *, namespace: Namespace, admin: Principal, content: bytes = b"secret") -> str:
    """Write ``/secret/plan.md`` holding ``content`` and displace it into the trash with a replacing move.

    ``admin`` must hold read, write, and delete on ``/``.  Returns the entry's trash path.
    """
    await vfs.write("/source.md", namespace_id=namespace.id, data=b"source", principal_id=admin.id)
    await vfs.write("/secret/plan.md", namespace_id=namespace.id, data=content, principal_id=admin.id)
    occupant = await vfs.stat("/secret/plan.md", namespace_id=namespace.id, principal_id=admin.id)
    await vfs.move(
        namespace_id=namespace.id, src="/source.md", dst="/secret/plan.md", principal_id=admin.id, replace=True
    )
    return f"/.trash/{occupant.id}/plan.md"


async def store_rule(vfs: VFS, *, principal_id: str, namespace_id: str, prefix: str, operations: Set[str]) -> None:
    """Write a permission rule straight to the metadata store, bypassing the VFS's refusal of trash grants."""
    await vfs._meta.set_permission(
        permission=Permission(
            id=f"stored:{principal_id}:{prefix}",
            principal_id=principal_id,
            namespace_id=namespace_id,
            path_prefix=prefix,
            operations=set(operations),
            created_at=utc_now(),
        )
    )


async def admin_and_agent(
    vfs: VFS,
    *,
    operations: Set[str],
    namespace_name: str = "ns",
    admin_name: str = "admin",
    agent_name: str = "agent",
) -> tuple[Namespace, Principal, Principal]:
    """Create a namespace with a bootstrap admin and an agent holding ``operations`` on ``/``.

    Returns ``(namespace, admin, agent)``.
    """
    namespace = await vfs.create_namespace(namespace_name, principal_id="admin")
    admin = await vfs.create_principal(admin_name)
    await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=namespace.id)
    agent = await vfs.create_principal(agent_name)
    await vfs.grant(
        grantor_id=admin.id,
        grantee_id=agent.id,
        namespace_id=namespace.id,
        path_prefix="/",
        operations=set(operations),
    )
    return namespace, admin, agent
