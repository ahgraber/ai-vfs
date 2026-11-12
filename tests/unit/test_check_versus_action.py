"""PermissionCheck: each check an action makes raises what ``require_permission`` raises for that path and type.

The cases are written out by hand, not read from the access builders.  A builder that omits a
requirement shows up as an action that succeeds where its check refuses; a builder that adds one
shows up as an action refused although the principal holds every requirement the table lists.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import importlib.util
import uuid

import pytest
from tests.vfs_world import displace_secret, secret_reader_and_outsider, self_admin

from vfs.errors import NotFoundError, PermissionDeniedError
from vfs.session import Session
from vfs.vfs import VFS

_ALL = {"read", "write", "delete", "execute", "admin"}
HAS_MONTY = importlib.util.find_spec("pydantic_monty") is not None

#: An action, called with the VFS and, by keyword, the namespace id (``ns``) and the acting principal's id (``actor``).
Action = Callable[..., Awaitable[object]]

_ACTIONS: dict[str, Action] = {
    "stat": lambda vfs, *, ns, actor: vfs.stat("/w/a.md", namespace_id=ns, principal_id=actor),
    "read": lambda vfs, *, ns, actor: vfs.read("/w/a.md", namespace_id=ns, principal_id=actor),
    "versions": lambda vfs, *, ns, actor: vfs.versions("/w/a.md", namespace_id=ns, principal_id=actor),
    "write": lambda vfs, *, ns, actor: vfs.write("/w/a.md", namespace_id=ns, data=b"three", principal_id=actor),
    "delete": lambda vfs, *, ns, actor: vfs.delete("/w/a.md", namespace_id=ns, principal_id=actor),
    "copy": lambda vfs, *, ns, actor: vfs.copy(namespace_id=ns, src="/w/a.md", dst="/w/b.md", principal_id=actor),
    "move": lambda vfs, *, ns, actor: vfs.move(namespace_id=ns, src="/w/a.md", dst="/w/b.md", principal_id=actor),
    "rollback": lambda vfs, *, ns, actor: vfs.rollback(
        "/w/a.md", namespace_id=ns, principal_id=actor, target_version=1
    ),
    "execute": lambda vfs, *, ns, actor: vfs.execute(
        "1", namespace_id=ns, principal_id=actor, provider_name="monty", cwd="/w/"
    ),
    "grant": lambda vfs, *, ns, actor: vfs.grant(
        grantor_id=actor, grantee_id=actor, namespace_id=ns, path_prefix="/w/", operations={"read"}
    ),
    "cd": lambda vfs, *, ns, actor: Session(vfs, namespace_id=ns, principal_id=actor).cd("/w/"),
}

#: (action, path, operation type): each permission an action decides on one path.
_CASES = [
    ("stat", "/w/a.md", "read"),
    ("read", "/w/a.md", "read"),
    ("versions", "/w/a.md", "read"),
    ("write", "/w/a.md", "write"),
    ("delete", "/w/a.md", "delete"),
    ("copy", "/w/a.md", "read"),
    ("copy", "/w/b.md", "write"),
    ("move", "/w/a.md", "read"),
    ("move", "/w/a.md", "delete"),
    ("move", "/w/b.md", "write"),
    ("rollback", "/w/a.md", "write"),
    ("execute", "/w/", "execute"),
    ("execute", "/w/", "read"),
    ("grant", "/w/", "admin"),
    ("cd", "/w/", "read"),
]


async def _actor_missing(vfs: VFS, *, path: str, operation: str) -> tuple[str, str]:
    """Return a namespace and a principal that holds every operation everywhere except ``operation`` on ``path``.

    The namespace holds ``/w/a.md`` with two content versions.
    """
    namespace, admin = await self_admin(
        vfs, operations=_ALL, admin_name=f"admin-{uuid.uuid4()}", namespace_name=f"check-{uuid.uuid4()}"
    )
    for data in (b"one", b"two"):
        await vfs.write("/w/a.md", namespace_id=namespace.id, data=data, principal_id=admin.id)
    actor = await vfs.create_principal(f"actor-{uuid.uuid4()}")
    for prefix, operations in (("/", _ALL), (path, _ALL - {operation})):
        await vfs.grant(
            grantor_id=admin.id,
            grantee_id=actor.id,
            namespace_id=namespace.id,
            path_prefix=prefix,
            operations=operations,
        )
    return namespace.id, actor.id


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "path", "operation"), _CASES, ids=[f"{a}-{p}-{o}" for a, p, o in _CASES])
async def test_action_refusal_matches_check(vfs_no_audit, action, path, operation):
    """CheckMatchesOperationDecision: with only ``operation`` on ``path`` missing, the action and the check raise alike."""
    namespace_id, actor_id = await _actor_missing(vfs_no_audit, path=path, operation=operation)

    with pytest.raises((PermissionDeniedError, NotFoundError)) as by_action:
        await _ACTIONS[action](vfs_no_audit, ns=namespace_id, actor=actor_id)
    with pytest.raises((PermissionDeniedError, NotFoundError)) as by_check:
        await vfs_no_audit.require_permission(
            path, namespace_id=namespace_id, principal_id=actor_id, operation=operation
        )

    assert type(by_action.value) is type(by_check.value)
    assert str(by_action.value) == str(by_check.value)


def _granted_exactly(action: str) -> dict[str, set[str]]:
    """Return the operations ``_CASES`` lists for ``action``, by path."""
    granted: dict[str, set[str]] = {}
    for listed_action, path, operation in _CASES:
        if listed_action == action:
            granted.setdefault(path, set()).add(operation)
    return granted


@pytest.mark.asyncio
@pytest.mark.parametrize("action", sorted(_ACTIONS))
async def test_action_needs_nothing_beyond_its_listed_checks(vfs_no_audit, action):
    """CheckMatchesOperationDecision: a principal that passes every check listed for the action may perform it."""
    if action == "execute" and not HAS_MONTY:
        pytest.skip("a permitted execute reaches the provider, which needs pydantic-monty")
    namespace, admin = await self_admin(
        vfs_no_audit, operations=_ALL, admin_name=f"admin-{uuid.uuid4()}", namespace_name=f"exact-{uuid.uuid4()}"
    )
    for data in (b"one", b"two"):
        await vfs_no_audit.write("/w/a.md", namespace_id=namespace.id, data=data, principal_id=admin.id)
    actor = await vfs_no_audit.create_principal(f"actor-{uuid.uuid4()}")
    for path, operations in _granted_exactly(action).items():
        await vfs_no_audit.grant(
            grantor_id=admin.id,
            grantee_id=actor.id,
            namespace_id=namespace.id,
            path_prefix=path,
            operations=operations,
        )
        for operation in operations:
            await vfs_no_audit.require_permission(
                path, namespace_id=namespace.id, principal_id=actor.id, operation=operation
            )

    await _ACTIONS[action](vfs_no_audit, ns=namespace.id, actor=actor.id)


@pytest.mark.asyncio
async def test_rollback_to_tombstone_agrees_per_type(vfs_no_audit):
    """RollbackToTombstoneAgreesPerType: the write check passes, the delete check and the rollback refuse."""
    namespace, admin = await self_admin(
        vfs_no_audit, operations=_ALL, admin_name="tombstone-admin", namespace_name="tombstone"
    )
    await vfs_no_audit.write("/w/a.md", namespace_id=namespace.id, data=b"one", principal_id=admin.id)
    await vfs_no_audit.delete("/w/a.md", namespace_id=namespace.id, principal_id=admin.id)
    await vfs_no_audit.write("/w/a.md", namespace_id=namespace.id, data=b"three", principal_id=admin.id)
    actor = await vfs_no_audit.create_principal("write-not-delete")
    await vfs_no_audit.grant(
        grantor_id=admin.id,
        grantee_id=actor.id,
        namespace_id=namespace.id,
        path_prefix="/w/",
        operations={"read", "write"},
    )
    before = await vfs_no_audit.stat("/w/a.md", namespace_id=namespace.id, principal_id=admin.id)

    write_check = await vfs_no_audit.require_permission(
        "/w/a.md", namespace_id=namespace.id, principal_id=actor.id, operation="write"
    )
    with pytest.raises(PermissionDeniedError) as delete_check:
        await vfs_no_audit.require_permission(
            "/w/a.md", namespace_id=namespace.id, principal_id=actor.id, operation="delete"
        )
    with pytest.raises(PermissionDeniedError) as by_rollback:
        await vfs_no_audit.rollback("/w/a.md", namespace_id=namespace.id, principal_id=actor.id, target_version=2)

    assert write_check is None
    assert str(by_rollback.value) == str(delete_check.value)
    after = await vfs_no_audit.stat("/w/a.md", namespace_id=namespace.id, principal_id=admin.id)
    assert (after.current_version_number, after.is_deleted) == (before.current_version_number, False)
    assert await vfs_no_audit.read("/w/a.md", namespace_id=namespace.id, principal_id=admin.id) == b"three"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read", "delete"])
async def test_hidden_trash_entry_refusal_matches_check(vfs_no_audit, operation):
    """CheckMatchesOperationDecision: for a trash entry the principal may not use, the action and the check
    raise the same NotFoundError."""
    namespace, admin = await self_admin(
        vfs_no_audit, operations=_ALL, admin_name="hidden-admin", namespace_name="hidden-entry"
    )
    trash_path = await displace_secret(vfs_no_audit, namespace=namespace, admin=admin)
    namespace_id = namespace.id
    _reader, outsider = await secret_reader_and_outsider(
        vfs_no_audit, namespace=namespace, admin=admin, outsider_operations={"read", "delete"}
    )
    actions = {
        "read": lambda: vfs_no_audit.read(trash_path, namespace_id=namespace_id, principal_id=outsider.id),
        "delete": lambda: vfs_no_audit.delete(trash_path, namespace_id=namespace_id, principal_id=outsider.id),
    }

    with pytest.raises(NotFoundError) as by_action:
        await actions[operation]()
    with pytest.raises(NotFoundError) as by_check:
        await vfs_no_audit.require_permission(
            trash_path, namespace_id=namespace_id, principal_id=outsider.id, operation=operation
        )

    assert str(by_action.value) == str(by_check.value)
