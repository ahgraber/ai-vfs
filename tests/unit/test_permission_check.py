"""``VFS.require_permission`` decides as the operations do (access-control ``PermissionCheck``)."""

from __future__ import annotations

import posixpath

import pytest
from tests.store_probes import record_store_calls
from tests.vfs_world import admin_and_reader, self_admin

from vfs.errors import NotFoundError, PermissionDeniedError


@pytest.mark.asyncio
async def test_permitted_check_returns_none(vfs_no_audit):
    """PermittedCheckReturns."""
    namespace, _admin, reader = await admin_and_reader(vfs_no_audit, {"/workspace/": {"read"}}, namespace_name="ok")

    result = await vfs_no_audit.require_permission(
        namespace.id, "/workspace/", principal_id=reader.id, operation="read"
    )

    assert result is None


async def _operation_outcome(vfs, operation: str, namespace_id: str, principal_id: str) -> type | None:
    """Run the VFS operation of type ``operation`` on ``/w/a.md`` and return the permission error it raised, if any."""
    calls = {
        "read": lambda: vfs.read(namespace_id, "/w/a.md", principal_id=principal_id),
        "write": lambda: vfs.write(namespace_id, "/w/a.md", b"new", principal_id=principal_id),
        "delete": lambda: vfs.delete(namespace_id, "/w/a.md", principal_id=principal_id),
        # An unknown provider name is refused after the check, so it shows the check passed.
        "execute": lambda: vfs.execute(
            "1", namespace_id, principal_id=principal_id, provider_name="none", cwd="/w/a.md"
        ),
        "admin": lambda: vfs.grant(
            granter_id=principal_id,
            target_principal_id=principal_id,
            namespace_id=namespace_id,
            path_prefix="/w/a.md",
            operations={"read"},
        ),
    }
    try:
        await calls[operation]()
    except (PermissionDeniedError, NotFoundError) as exc:
        return type(exc)
    except ValueError as exc:
        assert operation == "execute" and "Unknown execution provider" in str(exc), exc
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False], ids=["granted", "denied"])
@pytest.mark.parametrize("operation", ["read", "write", "delete", "execute", "admin"])
async def test_check_matches_operation_decision(vfs_no_audit, operation, granted):
    """CheckMatchesOperationDecision: the check raises what the operation raises, or nothing when it passes."""
    grants = {"/w/": {operation}} if granted else {}
    namespace, admin, principal = await admin_and_reader(
        vfs_no_audit,
        grants,
        namespace_name=f"{operation}-{granted}",
        admin_name=f"a-{operation}-{granted}",
        reader_name=f"p-{operation}-{granted}",
    )
    await vfs_no_audit.write(namespace.id, "/w/a.md", b"old", principal_id=admin.id)

    try:
        await vfs_no_audit.require_permission(namespace.id, "/w/a.md", principal_id=principal.id, operation=operation)
        checked: type | None = None
    except (PermissionDeniedError, NotFoundError) as exc:
        checked = type(exc)

    assert checked == (None if granted else PermissionDeniedError)
    assert await _operation_outcome(vfs_no_audit, operation, namespace.id, principal.id) == checked


async def _displaced_secret(vfs):
    """Displace ``/secret/plan.md`` into the trash; return the namespace, its admin, and the trash path."""
    namespace, admin = await self_admin(
        vfs, {"admin", "read", "write", "delete"}, admin_name="trash-admin", namespace_name="trash-ns"
    )
    await vfs.write(namespace.id, "/source.md", b"source", principal_id=admin.id)
    await vfs.write(namespace.id, "/secret/plan.md", b"secret", principal_id=admin.id)
    occupant = await vfs.stat(namespace.id, "/secret/plan.md", principal_id=admin.id)
    await vfs.move(namespace.id, "/source.md", "/secret/plan.md", principal_id=admin.id, replace=True)
    return namespace, admin, f"/.trash/{occupant.id}/plan.md"


async def _reader_of(vfs, namespace, admin, prefix: str, name: str):
    principal = await vfs.create_principal(name)
    await vfs.grant(
        granter_id=admin.id,
        target_principal_id=principal.id,
        namespace_id=namespace.id,
        path_prefix=prefix,
        operations={"read"},
    )
    return principal


@pytest.mark.asyncio
async def test_hidden_trash_entry_check_not_found(vfs_no_audit):
    """HiddenTrashEntryCheckNotFound: a hidden trash entry and a trash path no file holds raise the same error."""
    namespace, admin, trash_path = await _displaced_secret(vfs_no_audit)
    trash_reader = await _reader_of(vfs_no_audit, namespace, admin, "/.trash/", "trash-reader")
    missing = "/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/plan.md"

    for path in (trash_path, missing):
        with pytest.raises(NotFoundError):
            await vfs_no_audit.require_permission(namespace.id, path, principal_id=trash_reader.id, operation="read")


@pytest.mark.asyncio
async def test_trash_directory_check_follows_readable_entry(vfs_no_audit):
    """PermissionCheck: a trash directory passes when it holds an entry the principal may read."""
    namespace, admin, trash_path = await _displaced_secret(vfs_no_audit)
    entry_dir = posixpath.dirname(trash_path) + "/"
    former_path_reader = await _reader_of(vfs_no_audit, namespace, admin, "/secret/", "former-path-reader")
    trash_reader = await _reader_of(vfs_no_audit, namespace, admin, "/.trash/", "trash-reader")

    assert (
        await vfs_no_audit.require_permission(
            namespace.id, entry_dir, principal_id=former_path_reader.id, operation="read"
        )
        is None
    )
    with pytest.raises(NotFoundError):
        await vfs_no_audit.require_permission(namespace.id, entry_dir, principal_id=trash_reader.id, operation="read")


@pytest.mark.asyncio
async def test_unknown_operation_refused_before_storage(vfs_no_audit, monkeypatch):
    """UnknownOperationRefused: an operation outside the operation types fails before any store call."""
    namespace, _admin, reader = await admin_and_reader(vfs_no_audit, {"/": {"read"}}, namespace_name="unknown-op")
    calls = record_store_calls(vfs_no_audit, monkeypatch)

    with pytest.raises(ValueError, match="rename"):
        await vfs_no_audit.require_permission(namespace.id, "/a.md", principal_id=reader.id, operation="rename")

    assert calls == []


@pytest.mark.asyncio
async def test_non_canonical_path_refused(vfs_no_audit, monkeypatch):
    """PermissionCheck: a non-canonical path raises ``ValueError`` before any store call."""
    namespace, _admin, reader = await admin_and_reader(vfs_no_audit, {"/": {"read"}}, namespace_name="non-canonical")
    calls = record_store_calls(vfs_no_audit, monkeypatch)

    with pytest.raises(ValueError, match="canonical"):
        await vfs_no_audit.require_permission(namespace.id, "/a/../b.md", principal_id=reader.id, operation="read")

    assert calls == []
