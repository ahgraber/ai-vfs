"""``VFS.require_permission`` decides as the operations do (access-control ``PermissionCheck``)."""

from __future__ import annotations

import importlib.util
import posixpath

import pytest
from tests.store_probes import record_store_calls
from tests.vfs_world import admin_and_reader, displace_secret, secret_reader_and_outsider, self_admin

from vfs.errors import NotFoundError, PermissionDeniedError

HAS_MONTY = importlib.util.find_spec("pydantic_monty") is not None


@pytest.mark.asyncio
async def test_permitted_check_returns_none(vfs_no_audit):
    """PermittedCheckReturns: a principal with read on ``/workspace/`` passes the read check, which returns ``None``."""
    namespace, _admin, reader = await admin_and_reader(
        vfs_no_audit, grants={"/workspace/": {"read"}}, namespace_name="ok"
    )

    result = await vfs_no_audit.require_permission(
        "/workspace/", namespace_id=namespace.id, principal_id=reader.id, operation="read"
    )

    assert result is None


async def _operation_outcome(vfs, *, operation: str, namespace_id: str, principal_id: str) -> type | None:
    """Run the VFS operation of type ``operation`` on ``/w/a.md`` and return the permission error it raised, if any."""
    calls = {
        "read": lambda: vfs.read("/w/a.md", namespace_id=namespace_id, principal_id=principal_id),
        "write": lambda: vfs.write("/w/a.md", namespace_id=namespace_id, data=b"new", principal_id=principal_id),
        "delete": lambda: vfs.delete("/w/a.md", namespace_id=namespace_id, principal_id=principal_id),
        "execute": lambda: vfs.execute(
            "1", namespace_id=namespace_id, principal_id=principal_id, provider_name="monty", cwd="/w/a.md"
        ),
        "admin": lambda: vfs.grant(
            grantor_id=principal_id,
            grantee_id=principal_id,
            namespace_id=namespace_id,
            path_prefix="/w/a.md",
            operations={"read"},
        ),
    }
    try:
        await calls[operation]()
    except (PermissionDeniedError, NotFoundError) as exc:
        return type(exc)
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False], ids=["granted", "denied"])
@pytest.mark.parametrize("operation", ["read", "write", "delete", "execute", "admin"])
async def test_check_matches_operation_decision(vfs_no_audit, operation, granted):
    """CheckMatchesOperationDecision: the check raises what the operation raises, or nothing when it passes."""
    if operation == "execute" and granted and not HAS_MONTY:
        pytest.skip("a permitted execute reaches the provider, which needs pydantic-monty")
    # A run reads its cwd, so granting execute alone would not let the run start.
    needed = {operation, "read"} if operation == "execute" else {operation}
    grants = {"/w/": needed} if granted else {}
    namespace, admin, principal = await admin_and_reader(
        vfs_no_audit,
        grants=grants,
        namespace_name=f"{operation}-{granted}",
        admin_name=f"a-{operation}-{granted}",
        reader_name=f"p-{operation}-{granted}",
    )
    await vfs_no_audit.write("/w/a.md", namespace_id=namespace.id, data=b"old", principal_id=admin.id)

    try:
        await vfs_no_audit.require_permission(
            "/w/a.md", namespace_id=namespace.id, principal_id=principal.id, operation=operation
        )
        checked: type | None = None
    except (PermissionDeniedError, NotFoundError) as exc:
        checked = type(exc)

    assert checked == (None if granted else PermissionDeniedError)
    assert (
        await _operation_outcome(
            vfs_no_audit, operation=operation, namespace_id=namespace.id, principal_id=principal.id
        )
        == checked
    )


@pytest.mark.asyncio
async def test_execute_check_requires_read_on_cwd(vfs_no_audit):
    """CheckMatchesOperationDecision: a run also reads its ``cwd``, so ``execute`` without ``read`` fails
    the check as it fails the run."""
    namespace, _admin, principal = await admin_and_reader(
        vfs_no_audit, grants={"/w/": {"execute"}}, namespace_name="execute-only"
    )

    with pytest.raises(PermissionDeniedError):
        await vfs_no_audit.require_permission(
            "/w/", namespace_id=namespace.id, principal_id=principal.id, operation="execute"
        )
    with pytest.raises(PermissionDeniedError):
        await vfs_no_audit.execute(
            "1", namespace_id=namespace.id, principal_id=principal.id, provider_name="monty", cwd="/w/"
        )


@pytest.mark.asyncio
async def test_grant_refusal_matches_admin_check(vfs_no_audit):
    """CheckMatchesOperationDecision: a principal without ``admin`` gets the same refusal from
    ``grant`` as from the ``admin`` check on the same path."""
    namespace, _admin, principal = await admin_and_reader(
        vfs_no_audit, grants={"/w/": {"read", "write"}}, namespace_name="no-admin"
    )

    with pytest.raises(PermissionDeniedError) as checked:
        await vfs_no_audit.require_permission(
            "/w/", namespace_id=namespace.id, principal_id=principal.id, operation="admin"
        )
    with pytest.raises(PermissionDeniedError) as granted:
        await vfs_no_audit.grant(
            grantor_id=principal.id,
            grantee_id=principal.id,
            namespace_id=namespace.id,
            path_prefix="/w/",
            operations={"delete"},
        )

    assert str(granted.value) == str(checked.value)
    with pytest.raises(PermissionDeniedError):
        await vfs_no_audit.require_permission(
            "/w/a.md", namespace_id=namespace.id, principal_id=principal.id, operation="delete"
        )


async def _displaced_secret(vfs):
    """Displace ``/secret/plan.md`` into the trash; return the namespace, its admin, and the trash path."""
    namespace, admin = await self_admin(
        vfs, operations={"admin", "read", "write", "delete"}, admin_name="trash-admin", namespace_name="trash-ns"
    )
    return namespace, admin, await displace_secret(vfs, namespace=namespace, admin=admin)


@pytest.mark.asyncio
async def test_hidden_trash_entry_check_not_found(vfs_no_audit):
    """HiddenTrashEntryCheckNotFound: a hidden trash entry and a trash path no file holds raise the same error."""
    namespace, admin, trash_path = await _displaced_secret(vfs_no_audit)
    _reader, outsider = await secret_reader_and_outsider(vfs_no_audit, namespace=namespace, admin=admin)
    missing = "/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/plan.md"

    for path in (trash_path, missing):
        with pytest.raises(NotFoundError):
            await vfs_no_audit.require_permission(
                path, namespace_id=namespace.id, principal_id=outsider.id, operation="read"
            )


@pytest.mark.asyncio
async def test_trash_directory_check_follows_readable_entry(vfs_no_audit):
    """TrashDirectoryCheckFollowsReadableEntry: a trash directory passes when it holds an entry the principal may read."""
    namespace, admin, trash_path = await _displaced_secret(vfs_no_audit)
    entry_dir = posixpath.dirname(trash_path) + "/"
    former_path_reader, outsider = await secret_reader_and_outsider(vfs_no_audit, namespace=namespace, admin=admin)

    assert (
        await vfs_no_audit.require_permission(
            entry_dir, namespace_id=namespace.id, principal_id=former_path_reader.id, operation="read"
        )
        is None
    )
    with pytest.raises(NotFoundError):
        await vfs_no_audit.require_permission(
            entry_dir, namespace_id=namespace.id, principal_id=outsider.id, operation="read"
        )


@pytest.mark.asyncio
async def test_unknown_operation_refused_before_storage(vfs_no_audit, monkeypatch):
    """UnknownOperationRefused: an operation outside the operation types fails before any store call."""
    namespace, _admin, reader = await admin_and_reader(
        vfs_no_audit, grants={"/": {"read"}}, namespace_name="unknown-op"
    )
    calls = record_store_calls(vfs_no_audit, monkeypatch=monkeypatch)

    with pytest.raises(ValueError, match="rename"):
        await vfs_no_audit.require_permission(
            "/a.md", namespace_id=namespace.id, principal_id=reader.id, operation="rename"
        )

    assert calls == []


@pytest.mark.asyncio
async def test_non_canonical_path_refused(vfs_no_audit, monkeypatch):
    """PermissionCheck: a non-canonical path raises ``ValueError`` before any store call."""
    namespace, _admin, reader = await admin_and_reader(
        vfs_no_audit, grants={"/": {"read"}}, namespace_name="non-canonical"
    )
    calls = record_store_calls(vfs_no_audit, monkeypatch=monkeypatch)

    with pytest.raises(ValueError, match="canonical"):
        await vfs_no_audit.require_permission(
            "/a/../b.md", namespace_id=namespace.id, principal_id=reader.id, operation="read"
        )

    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "operation"),
    [("write", "write"), ("rollback", "write"), ("grant", "admin"), ("execute", "execute")],
)
async def test_trash_check_refuses_as_the_operation_does(vfs_no_audit, monkeypatch, action, operation):
    """TrashCheckMatchesRefusal: an action refused on a trash entry is refused by the check with the same error."""
    namespace, admin, trash_path = await _displaced_secret(vfs_no_audit)
    actions = {
        "write": lambda: vfs_no_audit.write(
            trash_path, namespace_id=namespace.id, data=b"edit", principal_id=admin.id
        ),
        "rollback": lambda: vfs_no_audit.rollback(
            trash_path, namespace_id=namespace.id, target_version=1, principal_id=admin.id
        ),
        "grant": lambda: vfs_no_audit.grant(
            grantor_id=admin.id,
            grantee_id=admin.id,
            namespace_id=namespace.id,
            path_prefix=trash_path,
            operations={"read"},
        ),
        "execute": lambda: vfs_no_audit.execute(
            "1", namespace_id=namespace.id, principal_id=admin.id, provider_name="monty", cwd=trash_path
        ),
    }
    with pytest.raises(ValueError) as by_operation:
        await actions[action]()
    calls = record_store_calls(vfs_no_audit, monkeypatch=monkeypatch)

    with pytest.raises(ValueError) as by_check:
        await vfs_no_audit.require_permission(
            trash_path, namespace_id=namespace.id, principal_id=admin.id, operation=operation
        )

    assert str(by_check.value) == str(by_operation.value)
    assert calls == []


@pytest.mark.asyncio
async def test_trash_read_check_passes_where_read_works(vfs_no_audit):
    """CheckMatchesOperationDecision: for a holder of the former path, the read check on a trash entry
    passes and reading the entry returns its content."""
    namespace, admin, trash_path = await _displaced_secret(vfs_no_audit)

    assert (
        await vfs_no_audit.require_permission(
            trash_path, namespace_id=namespace.id, principal_id=admin.id, operation="read"
        )
        is None
    )
    assert await vfs_no_audit.read(trash_path, namespace_id=namespace.id, principal_id=admin.id) == b"secret"


@pytest.mark.asyncio
async def test_trash_delete_check_passes_where_delete_works(vfs_no_audit):
    """CheckMatchesOperationDecision: for a holder of the former path, the delete check on a trash entry
    passes and deleting the entry removes it."""
    namespace, admin, trash_path = await _displaced_secret(vfs_no_audit)

    assert (
        await vfs_no_audit.require_permission(
            trash_path, namespace_id=namespace.id, principal_id=admin.id, operation="delete"
        )
        is None
    )
    await vfs_no_audit.delete(trash_path, namespace_id=namespace.id, principal_id=admin.id)
    with pytest.raises(NotFoundError):
        await vfs_no_audit.read(trash_path, namespace_id=namespace.id, principal_id=admin.id)
