"""Reserved trash-prefix behavior for displaced files."""

from __future__ import annotations

from datetime import datetime, timezone
import posixpath
import re
from unittest.mock import AsyncMock

import pytest
from tests import access_search_contract
from tests.store_probes import record_store_calls
from tests.vfs_world import secret_reader_and_outsider, self_admin

from vfs.errors import NotFoundError
from vfs.models import Permission, SearchType
from vfs.session import Session


async def _admin_with_admin_read_write_delete(vfs):
    return await self_admin(
        vfs, {"admin", "read", "write", "delete"}, admin_name="trash-admin", namespace_name="trash-namespace"
    )


async def _displace(vfs, namespace_id: str, principal_id: str):
    await vfs.write(namespace_id, "/a.md", b"source", principal_id=principal_id)
    await vfs.write(namespace_id, "/b.md", b"occupant", principal_id=principal_id)
    occupant = await vfs.stat(namespace_id, "/b.md", principal_id=principal_id)
    await vfs.move(namespace_id, "/a.md", "/b.md", principal_id=principal_id, replace=True)
    return occupant, f"/.trash/{occupant.id}/b.md"


@pytest.mark.asyncio
async def test_direct_write_and_move_into_trash_rejected(vfs_instance, monkeypatch):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write(namespace.id, "/a.md", b"source", principal_id=principal.id)
    check_permission = AsyncMock(side_effect=AssertionError("permission check must not run"))
    monkeypatch.setattr(vfs_instance, "_require_perm", check_permission)

    with pytest.raises(ValueError, match=re.escape(_WRITE_REFUSAL)):
        await vfs_instance.write(
            namespace.id,
            "/.trash/direct.md",
            b"forbidden",
            principal_id=principal.id,
        )
    with pytest.raises(ValueError, match=re.escape(_WRITE_REFUSAL)):
        await vfs_instance.move(
            namespace.id,
            "/a.md",
            "/.trash/x/a.md",
            principal_id=principal.id,
        )
    with pytest.raises(ValueError, match=re.escape(_WRITE_REFUSAL)):
        await vfs_instance.copy(
            namespace.id,
            "/a.md",
            "/.trash/x/copy.md",
            principal_id=principal.id,
        )

    check_permission.assert_not_awaited()
    assert await vfs_instance._meta.get_file(namespace.id, "/.trash/direct.md") is None
    assert await vfs_instance._meta.get_file(namespace.id, "/.trash/x/a.md") is None


@pytest.mark.asyncio
async def test_subtree_move_that_would_land_a_member_in_trash_rejected(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write(namespace.id, "/x/.trash/f.md", b"nested", principal_id=principal.id)
    await vfs_instance.write(namespace.id, "/x/keep.md", b"keep", principal_id=principal.id)

    with pytest.raises(ValueError, match=re.escape(_WRITE_REFUSAL)):
        await vfs_instance.move(namespace.id, "/x/", "/", principal_id=principal.id)

    assert await vfs_instance._meta.get_file(namespace.id, "/.trash/f.md") is None
    assert (await vfs_instance._meta.get_file(namespace.id, "/x/.trash/f.md")) is not None
    assert (await vfs_instance._meta.get_file(namespace.id, "/x/keep.md")) is not None


@pytest.mark.asyncio
async def test_trash_excluded_from_root_listing_and_search(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    _occupant, trash_path = await _displace(vfs_instance, namespace.id, principal.id)
    await vfs_instance.write(namespace.id, "/c.md", b"live", principal_id=principal.id)

    listed = (await vfs_instance.list(namespace.id, "/", principal_id=principal.id, recursive=True)).items
    searched = (
        await vfs_instance.search(
            namespace.id,
            "*.md",
            scope="/",
            search_type=SearchType.GLOB,
            principal_id=principal.id,
        )
    ).items

    assert trash_path not in {file.path for file in listed}
    assert trash_path not in {result.path for result in searched}
    assert "/c.md" in {file.path for file in listed}
    assert "/c.md" in {result.path for result in searched}


@pytest.mark.asyncio
async def test_trash_listed_when_scoped_with_former_path(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    occupant, trash_path = await _displace(vfs_instance, namespace.id, principal.id)

    listed = (await vfs_instance.list(namespace.id, "/.trash/", principal_id=principal.id, recursive=True)).items

    assert [(file.id, file.path, file.former_path) for file in listed] == [(occupant.id, trash_path, "/b.md")]


@pytest.mark.asyncio
async def test_trash_entry_readable_and_versions_queryable(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write(namespace.id, "/a.md", b"source", principal_id=principal.id)
    for index in range(1, 4):
        await vfs_instance.write(
            namespace.id,
            "/b.md",
            f"occupant-{index}".encode(),
            principal_id=principal.id,
        )
    occupant = await vfs_instance.stat(namespace.id, "/b.md", principal_id=principal.id)
    await vfs_instance.move(namespace.id, "/a.md", "/b.md", principal_id=principal.id, replace=True)
    trash_path = f"/.trash/{occupant.id}/b.md"

    assert await vfs_instance.read(namespace.id, trash_path, principal_id=principal.id) == b"occupant-3"
    versions = (await vfs_instance.versions(namespace.id, trash_path, principal_id=principal.id)).items
    assert [version.version_number for version in versions] == [3, 2, 1]


@pytest.mark.asyncio
async def test_restore_from_trash_clears_former_path(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    occupant, trash_path = await _displace(vfs_instance, namespace.id, principal.id)

    await vfs_instance.move(
        namespace.id,
        trash_path,
        "/restored/b.md",
        principal_id=principal.id,
    )

    restored = await vfs_instance.stat(namespace.id, "/restored/b.md", principal_id=principal.id)
    assert restored.id == occupant.id
    assert restored.former_path is None
    with pytest.raises(NotFoundError):
        await vfs_instance.stat(namespace.id, trash_path, principal_id=principal.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["entry-directory", "trash-root"])
async def test_directory_form_move_out_of_trash_rejected(vfs_instance, monkeypatch, source):
    """TrashPrefix: entries are restored one file at a time. A directory-form source would
    be authorized against its trash path, not each entry's former path."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    occupant, trash_path = await _displace(vfs_instance, namespace.id, principal.id)
    src = trash_path.rsplit("/", 1)[0] + "/" if source == "entry-directory" else "/.trash/"
    check_permission = AsyncMock(side_effect=AssertionError("permission check must not run"))
    monkeypatch.setattr(vfs_instance, "_require_perm", check_permission)

    with pytest.raises(ValueError, match="one file at a time"):
        await vfs_instance.move(namespace.id, src, "/restored/", principal_id=principal.id)

    check_permission.assert_not_awaited()
    entry = await vfs_instance._meta.get_file_by_id(occupant.id)
    assert (entry.path, entry.former_path) == (trash_path, "/b.md")


@pytest.mark.asyncio
async def test_tombstoned_trash_entry_moves_out_and_revives_with_history(vfs_instance):
    """TrashPrefix: every trash entry is movable out, including a displaced tombstone."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write(namespace.id, "/a.md", b"source", principal_id=principal.id)
    await vfs_instance.write(namespace.id, "/b.md", b"old-1", principal_id=principal.id)
    await vfs_instance.write(namespace.id, "/b.md", b"old-2", principal_id=principal.id)
    occupant = await vfs_instance.stat(namespace.id, "/b.md", principal_id=principal.id)
    await vfs_instance.delete(namespace.id, "/b.md", principal_id=principal.id)
    await vfs_instance.move(namespace.id, "/a.md", "/b.md", principal_id=principal.id)
    trash_path = f"/.trash/{occupant.id}/b.md"

    await vfs_instance.move(namespace.id, trash_path, "/restored/b.md", principal_id=principal.id)
    await vfs_instance.write(namespace.id, "/restored/b.md", b"revived", principal_id=principal.id)

    restored = await vfs_instance.stat(namespace.id, "/restored/b.md", principal_id=principal.id)
    history = (await vfs_instance.versions(namespace.id, "/restored/b.md", principal_id=principal.id)).items
    assert restored.id == occupant.id
    assert restored.former_path is None
    assert await vfs_instance._meta.get_file(namespace.id, trash_path) is None
    assert [version.version_number for version in history] == [4, 3, 2, 1]
    assert await vfs_instance.read(namespace.id, "/restored/b.md", principal_id=principal.id) == b"revived"


@pytest.mark.asyncio
async def test_trash_visibility_follows_former_path(vfs_instance):
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write(namespace.id, "/source.md", b"source", principal_id=admin.id)
    await vfs_instance.write(namespace.id, "/secret/b.md", b"secret", principal_id=admin.id)
    await vfs_instance.move(
        namespace.id,
        "/source.md",
        "/secret/b.md",
        principal_id=admin.id,
        replace=True,
    )
    former_path_reader, outsider = await secret_reader_and_outsider(vfs_instance, namespace=namespace, admin=admin)

    visible = (
        await vfs_instance.list(
            namespace.id,
            "/.trash/",
            principal_id=former_path_reader.id,
            recursive=True,
        )
    ).items
    invisible = (
        await vfs_instance.list(
            namespace.id,
            "/.trash/",
            principal_id=outsider.id,
            recursive=True,
        )
    ).items

    assert len(visible) == 1
    assert visible[0].former_path == "/secret/b.md"
    assert invisible == []


async def _displace_secret_with_readers(vfs):
    namespace, admin = await _admin_with_admin_read_write_delete(vfs)
    await vfs.write(namespace.id, "/source.md", b"source", principal_id=admin.id)
    await vfs.write(namespace.id, "/secret/plan.md", b"secret", principal_id=admin.id)
    occupant = await vfs.stat(namespace.id, "/secret/plan.md", principal_id=admin.id)
    await vfs.move(namespace.id, "/source.md", "/secret/plan.md", principal_id=admin.id, replace=True)
    former_path_reader, outsider = await secret_reader_and_outsider(
        vfs, namespace=namespace, admin=admin, outsider_operations={"read", "write", "delete"}
    )
    return namespace, former_path_reader, outsider, f"/.trash/{occupant.id}/plan.md"


@pytest.mark.asyncio
async def test_outsider_cannot_stat_read_or_list_versions_of_entry(vfs_instance):
    namespace, _reader, trash_user, trash_path = await _displace_secret_with_readers(vfs_instance)

    with pytest.raises(NotFoundError):
        await vfs_instance.stat(namespace.id, trash_path, principal_id=trash_user.id)
    with pytest.raises(NotFoundError):
        await vfs_instance.read(namespace.id, trash_path, principal_id=trash_user.id)
    with pytest.raises(NotFoundError):
        await vfs_instance.versions(namespace.id, trash_path, principal_id=trash_user.id)


@pytest.mark.asyncio
async def test_outsider_cannot_move_entry_out(vfs_instance):
    namespace, _reader, trash_user, trash_path = await _displace_secret_with_readers(vfs_instance)

    with pytest.raises(NotFoundError):
        await vfs_instance.move(namespace.id, trash_path, "/out/plan.md", principal_id=trash_user.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["stat", "read", "versions", "move"])
async def test_hidden_trash_entry_is_indistinguishable_from_a_missing_one(vfs_instance, operation):
    """InvisiblePruning: a principal cannot tell a trash entry it may not read from one that
    does not exist, because both raise the same error with the same message shape."""
    namespace, _reader, trash_user, hidden_path = await _displace_secret_with_readers(vfs_instance)
    missing_path = "/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/plan.md"

    async def attempt(path):
        with pytest.raises(Exception) as raised:
            if operation == "move":
                await vfs_instance.move(namespace.id, path, "/out/plan.md", principal_id=trash_user.id)
            else:
                await getattr(vfs_instance, operation)(namespace.id, path, principal_id=trash_user.id)
        return type(raised.value), str(raised.value).replace(path, "<path>")

    assert await attempt(hidden_path) == await attempt(missing_path)


@pytest.mark.asyncio
async def test_trash_search_and_child_listing_follow_former_path(vfs_instance):
    """TrashVisibilityFollowsFormerPath through search and the shell's child listing."""
    namespace, reader, trash_user, trash_path = await _displace_secret_with_readers(vfs_instance)
    trash_directory = trash_path.rsplit("/", 1)[0] + "/"

    reader_found = (
        await vfs_instance.search(
            namespace.id, "**/*.md", scope="/.trash/", search_type=SearchType.GLOB, principal_id=reader.id
        )
    ).items
    trash_user_found = (
        await vfs_instance.search(
            namespace.id, "**/*.md", scope="/.trash/", search_type=SearchType.GLOB, principal_id=trash_user.id
        )
    ).items
    reader_children = await vfs_instance.list_children(namespace.id, "/.trash/", principal_id=reader.id)
    trash_user_children = await vfs_instance.list_children(namespace.id, "/.trash/", principal_id=trash_user.id)

    assert [result.path for result in reader_found] == [trash_path]
    assert trash_user_found == []
    assert [child.path for child in reader_children.items] == [trash_directory]
    assert trash_user_children.items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False], ids=["with-native-search", "without-native-search"])
async def test_trash_search_visibility_follows_former_path(vfs_instance, monkeypatch, native):
    """TrashSearchVisibilityFollowsFormerPath, with and without the store's native text search."""
    search_types = [SearchType.GLOB, SearchType.REGEX]
    if native:
        search_types.append(SearchType.FULLTEXT)
    else:
        monkeypatch.setattr(vfs_instance._meta, "native_text_search", lambda: None)

    await access_search_contract.check_trash_search_follows_former_path(vfs_instance, search_types)


@pytest.mark.asyncio
async def test_former_path_reader_can_stat_and_read_trash_entry(vfs_instance):
    namespace, reader, _trash_user, trash_path = await _displace_secret_with_readers(vfs_instance)

    meta = await vfs_instance.stat(namespace.id, trash_path, principal_id=reader.id)
    content = await vfs_instance.read(namespace.id, trash_path, principal_id=reader.id)

    assert meta.former_path == "/secret/plan.md"
    assert content == b"secret"


@pytest.mark.asyncio
async def test_former_path_reader_can_cd_into_trash(vfs_instance):
    """A principal who may read a trash entry can make its trash directory, and the trash root, the cwd."""
    namespace, reader, _trash_user, trash_path = await _displace_secret_with_readers(vfs_instance)
    entry_dir = posixpath.dirname(trash_path) + "/"
    session = Session(vfs_instance, namespace.id, reader.id)

    await session.cd(entry_dir)
    assert session.pwd() == entry_dir
    await session.cd("/.trash/")
    assert session.pwd() == "/.trash/"


@pytest.mark.asyncio
async def test_cd_into_hidden_trash_directory_is_indistinguishable_from_a_missing_one(vfs_instance):
    """InvisiblePruning: cd into a trash directory whose entries the principal may not read fails
    exactly as cd into one that does not exist, and the cwd is unchanged."""
    namespace, _reader, trash_user, trash_path = await _displace_secret_with_readers(vfs_instance)
    hidden_dir = posixpath.dirname(trash_path) + "/"
    missing_dir = "/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/"
    session = Session(vfs_instance, namespace.id, trash_user.id)

    async def attempt(path):
        with pytest.raises(Exception) as raised:
            await session.cd(path)
        return type(raised.value), str(raised.value).replace(path, "<path>")

    hidden, missing = await attempt(hidden_dir), await attempt(missing_dir)

    assert hidden == missing
    assert hidden[0] is NotFoundError
    assert session.pwd() == "/"
    await session.cd("/.trash/")
    assert session.pwd() == "/.trash/"


_WRITE_REFUSAL = (
    "The trash holds only deleted files and cannot be written to. To edit a deleted file, restore it "
    "by moving it out of the trash, then edit it at the path you restored it to."
)
_GRANT_REFUSAL = (
    "Access cannot be granted on the trash: a deleted file keeps the access of the place it came from. "
    "Restore it by moving it out of the trash, then grant access on the path you restored it to."
)
_ENTRY_GRANT_REFUSAL = "plan.md is in the trash. Restore it by moving it out of the trash, then grant access on the path you restored it to."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path_prefix", "message"),
    [
        ("/.trash", _GRANT_REFUSAL),
        ("/.trash/", _GRANT_REFUSAL),
        ("/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/", _GRANT_REFUSAL),
        ("/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/plan.md", _ENTRY_GRANT_REFUSAL),
    ],
    ids=["trash-unslashed", "trash", "entry-directory", "entry"],
)
@pytest.mark.parametrize("granter", ["admin", "stranger"])
async def test_grant_on_trash_refused_before_any_check(vfs_instance, monkeypatch, path_prefix, message, granter):
    """TrashGrantRefused: a grant in the trash prefix fails before the admin check, whoever asks."""
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    stranger = await vfs_instance.create_principal("stranger")
    calls = record_store_calls(vfs_instance, monkeypatch)

    with pytest.raises(ValueError) as raised:
        await vfs_instance.grant(
            granter_id=admin.id if granter == "admin" else stranger.id,
            target_principal_id=stranger.id,
            namespace_id=namespace.id,
            path_prefix=path_prefix,
            operations={"read"},
        )

    assert str(raised.value) == message
    assert calls == []
    assert await vfs_instance._meta.get_permissions(stranger.id, namespace.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path_prefix", ["/.trashy/", "/x/.trash/", "/.Trash/"])
async def test_grant_beside_trash_accepted(vfs_instance, path_prefix):
    """GrantBesideTrashAccepted: only the trash prefix is refused, not paths that merely look like it."""
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    reader = await vfs_instance.create_principal("reader")

    await vfs_instance.grant(
        granter_id=admin.id,
        target_principal_id=reader.id,
        namespace_id=namespace.id,
        path_prefix=path_prefix,
        operations={"read"},
    )

    assert [rule.path_prefix for rule in await vfs_instance._meta.get_permissions(reader.id, namespace.id)] == [
        path_prefix
    ]


@pytest.mark.asyncio
async def test_trash_root_exists_for_every_principal(vfs_instance):
    """TrashRootExistsForEveryPrincipal: a principal with no grants can enter and list an empty trash."""
    namespace, _admin = await _admin_with_admin_read_write_delete(vfs_instance)
    stranger = await vfs_instance.create_principal("stranger")
    session = Session(vfs_instance, namespace.id, stranger.id)

    await session.cd("/.trash/")
    for path in ("/.trash/", "/.trash"):
        assert (
            await vfs_instance.require_permission(namespace.id, path, principal_id=stranger.id, operation="read")
            is None
        )
    children = await vfs_instance.list_children(namespace.id, "/.trash/", principal_id=stranger.id)

    assert session.pwd() == "/.trash/"
    assert children.items == []


@pytest.mark.asyncio
async def test_subtree_move_ignores_rules_in_trash(vfs_instance):
    """TrashRuleIgnoredByDirectoryMove: a rule stored on the trash prefix does not refuse a move to the root."""
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write(namespace.id, "/a/f.md", b"f", principal_id=admin.id)
    await vfs_instance._meta.set_permission(
        Permission(
            id="trash-rule",
            principal_id=admin.id,
            namespace_id=namespace.id,
            path_prefix="/.trash/",
            operations={"read"},
            created_at=datetime.now(timezone.utc),
        )
    )

    await vfs_instance.move(namespace.id, "/a/", "/", principal_id=admin.id)

    assert await vfs_instance.read(namespace.id, "/f.md", principal_id=admin.id) == b"f"


_EXECUTE_REFUSAL = (
    "Code cannot run with the working directory in the trash. Change to a directory outside the trash "
    "first; deleted files can still be read by their trash paths."
)


@pytest.mark.asyncio
async def test_rollback_in_trash_refused(vfs_instance, monkeypatch):
    """RollbackInTrashRejected: a trash entry's content cannot change, so rollback fails before any store call."""
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write(namespace.id, "/b.md", b"v1", principal_id=admin.id)
    _occupant, trash_path = await _displace(vfs_instance, namespace.id, admin.id)
    before = await vfs_instance.read(namespace.id, trash_path, principal_id=admin.id)
    calls = record_store_calls(vfs_instance, monkeypatch)

    with pytest.raises(ValueError) as raised:
        await vfs_instance.rollback(namespace.id, trash_path, 1, principal_id=admin.id)

    assert str(raised.value) == _WRITE_REFUSAL
    assert calls == []
    assert await vfs_instance.read(namespace.id, trash_path, principal_id=admin.id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("cwd", ["/.trash", "/.trash/", "/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/"])
async def test_execute_in_trash_refused(vfs_instance, monkeypatch, cwd):
    """ExecuteInTrashRejected: code cannot run with its working directory in the trash."""
    namespace, admin = await self_admin(
        vfs_instance, {"read", "execute"}, admin_name="runner", namespace_name="execute-trash"
    )
    calls = record_store_calls(vfs_instance, monkeypatch)

    with pytest.raises(ValueError) as raised:
        await vfs_instance.execute("1", namespace.id, principal_id=admin.id, provider_name="monty", cwd=cwd)

    assert str(raised.value) == _EXECUTE_REFUSAL
    assert calls == []


@pytest.mark.asyncio
async def test_session_execute_after_cd_into_trash_refused(vfs_instance):
    """ExecuteInTrashRejected through a session whose cwd is the trash root."""
    namespace, admin = await self_admin(
        vfs_instance, {"read", "execute"}, admin_name="runner", namespace_name="session-trash"
    )
    session = Session(vfs_instance, namespace.id, admin.id)
    await session.cd("/.trash/")

    with pytest.raises(ValueError) as raised:
        await session.execute("1", provider_name="monty")

    assert str(raised.value) == _EXECUTE_REFUSAL


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read", "write", "delete", "execute", "admin"])
async def test_trash_root_spellings_decide_alike(vfs_instance, operation):
    """TrashRootSpellingsDecideAlike: ``/.trash`` and ``/.trash/`` get the same decision, whatever rule the store holds on either."""
    namespace, _admin = await _admin_with_admin_read_write_delete(vfs_instance)
    stranger = await vfs_instance.create_principal("stranger")
    for prefix in ("/.trash", "/.trash/"):
        await vfs_instance._meta.set_permission(
            Permission(
                id=f"rule{prefix}",
                principal_id=stranger.id,
                namespace_id=namespace.id,
                path_prefix=prefix,
                operations={"read", "write", "delete", "execute", "admin"},
                created_at=datetime.now(timezone.utc),
            )
        )

    async def decision(path):
        try:
            await vfs_instance.require_permission(namespace.id, path, principal_id=stranger.id, operation=operation)
        except Exception as exc:  # noqa: BLE001
            return type(exc), str(exc).replace(path, "<path>")
        return None

    unslashed = await decision("/.trash")
    assert unslashed == await decision("/.trash/")
    assert (unslashed is None) == (operation == "read")
