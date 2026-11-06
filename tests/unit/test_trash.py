"""Reserved trash-prefix behavior for displaced files."""

from __future__ import annotations

import posixpath
import re

import pytest
from tests import access_search_contract
from tests.store_probes import record_store_calls
from tests.vfs_world import (
    TRASH_WRITE_REFUSAL,
    displace_secret,
    secret_reader_and_outsider,
    self_admin,
    store_rule,
)

import vfs
from vfs.errors import NotFoundError
from vfs.models import SearchType
from vfs.session import Session


async def _admin_with_admin_read_write_delete(vfs):
    return await self_admin(
        vfs,
        operations={"admin", "read", "write", "delete"},
        admin_name="trash-admin",
        namespace_name="trash-namespace",
    )


async def _displace(vfs, *, namespace_id: str, principal_id: str):
    await vfs.write("/a.md", namespace_id=namespace_id, data=b"source", principal_id=principal_id)
    await vfs.write("/b.md", namespace_id=namespace_id, data=b"occupant", principal_id=principal_id)
    occupant = await vfs.stat("/b.md", namespace_id=namespace_id, principal_id=principal_id)
    await vfs.move(namespace_id=namespace_id, src="/a.md", dst="/b.md", principal_id=principal_id, replace=True)
    return occupant, f"/.trash/{occupant.id}/b.md"


@pytest.mark.asyncio
async def test_direct_write_and_move_into_trash_rejected(vfs_instance, monkeypatch):
    """TrashPrefix: a write, move, or copy into the trash is refused before any store call."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write("/a.md", namespace_id=namespace.id, data=b"source", principal_id=principal.id)
    calls = record_store_calls(vfs_instance, monkeypatch=monkeypatch)

    with pytest.raises(ValueError, match=re.escape(TRASH_WRITE_REFUSAL)):
        await vfs_instance.write(
            "/.trash/direct.md",
            namespace_id=namespace.id,
            data=b"forbidden",
            principal_id=principal.id,
        )
    with pytest.raises(ValueError, match=re.escape(TRASH_WRITE_REFUSAL)):
        await vfs_instance.move(
            namespace_id=namespace.id,
            src="/a.md",
            dst="/.trash/x/a.md",
            principal_id=principal.id,
        )
    with pytest.raises(ValueError, match=re.escape(TRASH_WRITE_REFUSAL)):
        await vfs_instance.copy(
            namespace_id=namespace.id,
            src="/a.md",
            dst="/.trash/x/copy.md",
            principal_id=principal.id,
        )

    assert calls == []
    assert await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/.trash/direct.md") is None
    assert await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/.trash/x/a.md") is None


@pytest.mark.asyncio
async def test_refusal_is_vfs_error_and_value_error(vfs_instance):
    """RefusalIsVfsErrorAndValueError: a write into the trash raises the exported refusal, a VFSError and a ValueError."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)

    with pytest.raises(vfs.PathRefusedError) as raised:
        await vfs_instance.write("/.trash/a.md", namespace_id=namespace.id, data=b"x", principal_id=principal.id)

    assert isinstance(raised.value, vfs.VFSError)
    assert isinstance(raised.value, ValueError)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        lambda v, ids: v.read("/a/../b.md", **ids),
        lambda v, ids: v.write("/a/./b.md", data=b"x", **ids),
        lambda v, ids: v.move(src="/a//b.md", dst="/c.md", **ids),
        lambda v, ids: v.search("*", scope="/a/../", search_type=SearchType.GLOB, **ids),
    ],
    ids=["read", "write", "move", "search-scope"],
)
async def test_malformed_path_is_not_refusal(vfs_instance, call):
    """MalformedPathIsNotRefusal: a non-canonical path raises a ValueError outside the VFSError hierarchy."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)

    with pytest.raises(ValueError, match="canonical") as raised:
        await call(vfs_instance, {"namespace_id": namespace.id, "principal_id": principal.id})

    assert not isinstance(raised.value, vfs.VFSError)


@pytest.mark.asyncio
async def test_subtree_move_that_would_land_a_member_in_trash_rejected(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write("/x/.trash/f.md", namespace_id=namespace.id, data=b"nested", principal_id=principal.id)
    await vfs_instance.write("/x/keep.md", namespace_id=namespace.id, data=b"keep", principal_id=principal.id)

    with pytest.raises(ValueError, match=re.escape(TRASH_WRITE_REFUSAL)):
        await vfs_instance.move(namespace_id=namespace.id, src="/x/", dst="/", principal_id=principal.id)

    assert await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/.trash/f.md") is None
    assert (await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/x/.trash/f.md")) is not None
    assert (await vfs_instance._meta.get_file(namespace_id=namespace.id, path="/x/keep.md")) is not None


@pytest.mark.asyncio
async def test_trash_excluded_from_root_listing_and_search(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    _occupant, trash_path = await _displace(vfs_instance, namespace_id=namespace.id, principal_id=principal.id)
    await vfs_instance.write("/c.md", namespace_id=namespace.id, data=b"live", principal_id=principal.id)

    listed = (await vfs_instance.list("/", namespace_id=namespace.id, principal_id=principal.id, recursive=True)).items
    searched = (
        await vfs_instance.search(
            "*.md",
            namespace_id=namespace.id,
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
    occupant, trash_path = await _displace(vfs_instance, namespace_id=namespace.id, principal_id=principal.id)

    listed = (
        await vfs_instance.list("/.trash/", namespace_id=namespace.id, principal_id=principal.id, recursive=True)
    ).items

    assert [(file.id, file.path, file.former_path) for file in listed] == [(occupant.id, trash_path, "/b.md")]


@pytest.mark.asyncio
async def test_trash_entry_readable_and_versions_queryable(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write("/a.md", namespace_id=namespace.id, data=b"source", principal_id=principal.id)
    for index in range(1, 4):
        await vfs_instance.write(
            "/b.md",
            namespace_id=namespace.id,
            data=f"occupant-{index}".encode(),
            principal_id=principal.id,
        )
    occupant = await vfs_instance.stat("/b.md", namespace_id=namespace.id, principal_id=principal.id)
    await vfs_instance.move(
        namespace_id=namespace.id, src="/a.md", dst="/b.md", principal_id=principal.id, replace=True
    )
    trash_path = f"/.trash/{occupant.id}/b.md"

    assert await vfs_instance.read(trash_path, namespace_id=namespace.id, principal_id=principal.id) == b"occupant-3"
    versions = (await vfs_instance.versions(trash_path, namespace_id=namespace.id, principal_id=principal.id)).items
    assert [version.version_number for version in versions] == [3, 2, 1]


@pytest.mark.asyncio
async def test_restore_from_trash_clears_former_path(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    occupant, trash_path = await _displace(vfs_instance, namespace_id=namespace.id, principal_id=principal.id)

    await vfs_instance.move(
        namespace_id=namespace.id,
        src=trash_path,
        dst="/restored/b.md",
        principal_id=principal.id,
    )

    restored = await vfs_instance.stat("/restored/b.md", namespace_id=namespace.id, principal_id=principal.id)
    assert restored.id == occupant.id
    assert restored.former_path is None
    with pytest.raises(NotFoundError):
        await vfs_instance.stat(trash_path, namespace_id=namespace.id, principal_id=principal.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["entry-directory", "trash-root"])
async def test_directory_form_move_out_of_trash_rejected(vfs_instance, monkeypatch, source):
    """TrashPrefix: entries are restored one file at a time. A directory-form source would
    be authorized against its trash path, not each entry's former path."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    occupant, trash_path = await _displace(vfs_instance, namespace_id=namespace.id, principal_id=principal.id)
    src = trash_path.rsplit("/", 1)[0] + "/" if source == "entry-directory" else "/.trash/"
    calls = record_store_calls(vfs_instance, monkeypatch=monkeypatch)

    with pytest.raises(vfs.PathRefusedError, match="one file at a time"):
        await vfs_instance.move(namespace_id=namespace.id, src=src, dst="/restored/", principal_id=principal.id)

    assert calls == []
    entry = await vfs_instance._meta.get_file_by_id(file_id=occupant.id)
    assert (entry.path, entry.former_path) == (trash_path, "/b.md")


@pytest.mark.asyncio
async def test_tombstoned_trash_entry_moves_out_and_revives_with_history(vfs_instance):
    """TrashPrefix: every trash entry is movable out, including a displaced tombstone."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write("/a.md", namespace_id=namespace.id, data=b"source", principal_id=principal.id)
    await vfs_instance.write("/b.md", namespace_id=namespace.id, data=b"old-1", principal_id=principal.id)
    await vfs_instance.write("/b.md", namespace_id=namespace.id, data=b"old-2", principal_id=principal.id)
    occupant = await vfs_instance.stat("/b.md", namespace_id=namespace.id, principal_id=principal.id)
    await vfs_instance.delete("/b.md", namespace_id=namespace.id, principal_id=principal.id)
    await vfs_instance.move(namespace_id=namespace.id, src="/a.md", dst="/b.md", principal_id=principal.id)
    trash_path = f"/.trash/{occupant.id}/b.md"

    await vfs_instance.move(namespace_id=namespace.id, src=trash_path, dst="/restored/b.md", principal_id=principal.id)
    await vfs_instance.write("/restored/b.md", namespace_id=namespace.id, data=b"revived", principal_id=principal.id)

    restored = await vfs_instance.stat("/restored/b.md", namespace_id=namespace.id, principal_id=principal.id)
    history = (
        await vfs_instance.versions("/restored/b.md", namespace_id=namespace.id, principal_id=principal.id)
    ).items
    assert restored.id == occupant.id
    assert restored.former_path is None
    assert await vfs_instance._meta.get_file(namespace_id=namespace.id, path=trash_path) is None
    assert [version.version_number for version in history] == [4, 3, 2, 1]
    assert (
        await vfs_instance.read("/restored/b.md", namespace_id=namespace.id, principal_id=principal.id) == b"revived"
    )


@pytest.mark.asyncio
async def test_trash_visibility_follows_former_path(vfs_instance):
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write("/source.md", namespace_id=namespace.id, data=b"source", principal_id=admin.id)
    await vfs_instance.write("/secret/b.md", namespace_id=namespace.id, data=b"secret", principal_id=admin.id)
    await vfs_instance.move(
        namespace_id=namespace.id,
        src="/source.md",
        dst="/secret/b.md",
        principal_id=admin.id,
        replace=True,
    )
    former_path_reader, outsider = await secret_reader_and_outsider(vfs_instance, namespace=namespace, admin=admin)
    await _store_trash_rule(vfs_instance, namespace_id=namespace.id, principal_id=outsider.id)

    visible = (
        await vfs_instance.list(
            "/.trash/",
            namespace_id=namespace.id,
            principal_id=former_path_reader.id,
            recursive=True,
        )
    ).items
    invisible = (
        await vfs_instance.list(
            "/.trash/",
            namespace_id=namespace.id,
            principal_id=outsider.id,
            recursive=True,
        )
    ).items

    assert len(visible) == 1
    assert visible[0].former_path == "/secret/b.md"
    assert invisible == []


async def _store_trash_rule(vfs, *, namespace_id: str, principal_id: str) -> None:
    """Store a rule on ``/.trash/`` for the principal, which the VFS would refuse to grant (StoredTrashRuleExposesNothing)."""
    await store_rule(
        vfs,
        principal_id=principal_id,
        namespace_id=namespace_id,
        prefix="/.trash/",
        operations={"read", "write", "delete"},
    )


async def _displace_secret_with_readers(vfs):
    """Displace ``/secret/plan.md``; return the namespace, a former-path reader, an outsider, and the trash path.

    The outsider holds read, write, and delete on ``/``, nothing on ``/secret/``, and a stored rule on
    ``/.trash/``, so every test that uses it also shows a trash rule exposes nothing.
    """
    namespace, admin = await _admin_with_admin_read_write_delete(vfs)
    trash_path = await displace_secret(vfs, namespace=namespace, admin=admin)
    former_path_reader, outsider = await secret_reader_and_outsider(
        vfs, namespace=namespace, admin=admin, outsider_operations={"read", "write", "delete"}
    )
    await _store_trash_rule(vfs, namespace_id=namespace.id, principal_id=outsider.id)
    return namespace, former_path_reader, outsider, trash_path


@pytest.mark.asyncio
async def test_outsider_cannot_stat_read_or_list_versions_of_entry(vfs_instance):
    namespace, _reader, outsider, trash_path = await _displace_secret_with_readers(vfs_instance)

    with pytest.raises(NotFoundError):
        await vfs_instance.stat(trash_path, namespace_id=namespace.id, principal_id=outsider.id)
    with pytest.raises(NotFoundError):
        await vfs_instance.read(trash_path, namespace_id=namespace.id, principal_id=outsider.id)
    with pytest.raises(NotFoundError):
        await vfs_instance.versions(trash_path, namespace_id=namespace.id, principal_id=outsider.id)


@pytest.mark.asyncio
async def test_outsider_cannot_move_entry_out(vfs_instance):
    namespace, _reader, outsider, trash_path = await _displace_secret_with_readers(vfs_instance)

    with pytest.raises(NotFoundError):
        await vfs_instance.move(
            namespace_id=namespace.id, src=trash_path, dst="/out/plan.md", principal_id=outsider.id
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["stat", "read", "versions", "move"])
async def test_hidden_trash_entry_is_indistinguishable_from_a_missing_one(vfs_instance, operation):
    """InvisiblePruning: a principal cannot tell a trash entry it may not read from one that
    does not exist, because both raise the same error with the same message shape."""
    namespace, _reader, outsider, hidden_path = await _displace_secret_with_readers(vfs_instance)
    missing_path = "/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/plan.md"

    async def attempt(path):
        with pytest.raises(Exception) as raised:
            if operation == "move":
                await vfs_instance.move(
                    namespace_id=namespace.id, src=path, dst="/out/plan.md", principal_id=outsider.id
                )
            else:
                await getattr(vfs_instance, operation)(path, namespace_id=namespace.id, principal_id=outsider.id)
        assert raised.type is not TypeError, raised.value
        return type(raised.value), str(raised.value).replace(path, "<path>")

    assert await attempt(hidden_path) == await attempt(missing_path)


@pytest.mark.asyncio
async def test_trash_search_and_child_listing_follow_former_path(vfs_instance):
    """TrashVisibilityFollowsFormerPath through search and the shell's child listing."""
    namespace, reader, outsider, trash_path = await _displace_secret_with_readers(vfs_instance)
    trash_directory = trash_path.rsplit("/", 1)[0] + "/"

    reader_found = (
        await vfs_instance.search(
            "**/*.md", namespace_id=namespace.id, scope="/.trash/", search_type=SearchType.GLOB, principal_id=reader.id
        )
    ).items
    outsider_found = (
        await vfs_instance.search(
            "**/*.md",
            namespace_id=namespace.id,
            scope="/.trash/",
            search_type=SearchType.GLOB,
            principal_id=outsider.id,
        )
    ).items
    reader_children = await vfs_instance.list_children("/.trash/", namespace_id=namespace.id, principal_id=reader.id)
    outsider_children = await vfs_instance.list_children(
        "/.trash/", namespace_id=namespace.id, principal_id=outsider.id
    )

    assert [result.path for result in reader_found] == [trash_path]
    assert outsider_found == []
    assert [child.path for child in reader_children.items] == [trash_directory]
    assert outsider_children.items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False], ids=["with-native-search", "without-native-search"])
async def test_trash_search_visibility_follows_former_path(vfs_instance, monkeypatch, native):
    """TrashSearchVisibilityFollowsFormerPath, with and without the store's native text search."""
    search_types = [SearchType.GLOB, SearchType.REGEX]
    if native:
        search_types.append(SearchType.FULLTEXT)
    else:
        monkeypatch.setattr(vfs_instance._meta, "native_text_search", lambda: None)

    await access_search_contract.check_trash_search_follows_former_path(vfs_instance, search_types=search_types)


@pytest.mark.asyncio
async def test_stored_trash_rule_hides_nothing_from_stat(vfs_instance):
    """StoredTrashRuleExposesNothing for ``stat``."""
    await access_search_contract.check_stored_trash_rule_hides_nothing_from_stat(vfs_instance)


@pytest.mark.asyncio
async def test_former_path_reader_can_stat_and_read_trash_entry(vfs_instance):
    namespace, reader, _outsider, trash_path = await _displace_secret_with_readers(vfs_instance)

    meta = await vfs_instance.stat(trash_path, namespace_id=namespace.id, principal_id=reader.id)
    content = await vfs_instance.read(trash_path, namespace_id=namespace.id, principal_id=reader.id)

    assert meta.former_path == "/secret/plan.md"
    assert content == b"secret"


@pytest.mark.asyncio
async def test_former_path_reader_can_cd_into_trash(vfs_instance):
    """A principal who may read a trash entry can make its trash directory, and the trash root, the cwd."""
    namespace, reader, _outsider, trash_path = await _displace_secret_with_readers(vfs_instance)
    entry_dir = posixpath.dirname(trash_path) + "/"
    session = Session(vfs_instance, namespace_id=namespace.id, principal_id=reader.id)

    await session.cd(entry_dir)
    assert session.pwd() == entry_dir
    await session.cd("/.trash/")
    assert session.pwd() == "/.trash/"


@pytest.mark.asyncio
async def test_cd_into_hidden_trash_directory_is_indistinguishable_from_a_missing_one(vfs_instance):
    """InvisiblePruning: cd into a trash directory whose entries the principal may not read fails
    exactly as cd into one that does not exist, and the cwd is unchanged."""
    namespace, _reader, outsider, trash_path = await _displace_secret_with_readers(vfs_instance)
    hidden_dir = posixpath.dirname(trash_path) + "/"
    missing_dir = "/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/"
    session = Session(vfs_instance, namespace_id=namespace.id, principal_id=outsider.id)

    async def attempt(path):
        with pytest.raises(Exception) as raised:
            await session.cd(path)
        assert raised.type is not TypeError, raised.value
        return type(raised.value), str(raised.value).replace(path, "<path>")

    hidden, missing = await attempt(hidden_dir), await attempt(missing_dir)

    assert hidden == missing
    assert hidden[0] is NotFoundError
    assert session.pwd() == "/"


@pytest.mark.asyncio
async def test_outsider_can_cd_into_trash_root(vfs_instance):
    """TrashPrefix: the trash root is a directory for a principal who may read none of its entries."""
    namespace, _reader, outsider, _trash_path = await _displace_secret_with_readers(vfs_instance)
    session = Session(vfs_instance, namespace_id=namespace.id, principal_id=outsider.id)

    await session.cd("/.trash/")

    assert session.pwd() == "/.trash/"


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
@pytest.mark.parametrize("grantor", ["admin", "stranger"])
async def test_grant_on_trash_refused_before_any_check(vfs_instance, monkeypatch, path_prefix, message, grantor):
    """TrashGrantRefused: a grant in the trash prefix fails before the admin check, whoever asks."""
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    stranger = await vfs_instance.create_principal("stranger")
    calls = record_store_calls(vfs_instance, monkeypatch=monkeypatch)

    with pytest.raises(vfs.PathRefusedError) as raised:
        await vfs_instance.grant(
            grantor_id=admin.id if grantor == "admin" else stranger.id,
            grantee_id=stranger.id,
            namespace_id=namespace.id,
            path_prefix=path_prefix,
            operations={"read"},
        )

    assert str(raised.value) == message
    assert calls == []
    assert await vfs_instance._meta.get_permissions(principal_id=stranger.id, namespace_id=namespace.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path_prefix", ["/.trashy/", "/x/.trash/", "/.Trash/"])
async def test_grant_beside_trash_accepted(vfs_instance, path_prefix):
    """GrantBesideTrashAccepted: only the trash prefix is refused, not paths that merely look like it."""
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    reader = await vfs_instance.create_principal("reader")

    await vfs_instance.grant(
        grantor_id=admin.id,
        grantee_id=reader.id,
        namespace_id=namespace.id,
        path_prefix=path_prefix,
        operations={"read"},
    )

    assert [
        rule.path_prefix
        for rule in await vfs_instance._meta.get_permissions(principal_id=reader.id, namespace_id=namespace.id)
    ] == [path_prefix]


@pytest.mark.asyncio
async def test_trash_root_exists_for_every_principal(vfs_instance):
    """TrashRootExistsForEveryPrincipal: a principal with no grants can enter and list an empty trash."""
    namespace, _admin = await _admin_with_admin_read_write_delete(vfs_instance)
    stranger = await vfs_instance.create_principal("stranger")
    session = Session(vfs_instance, namespace_id=namespace.id, principal_id=stranger.id)

    await session.cd("/.trash/")
    for path in ("/.trash/", "/.trash"):
        assert (
            await vfs_instance.require_permission(
                path, namespace_id=namespace.id, principal_id=stranger.id, operation="read"
            )
            is None
        )
    children = await vfs_instance.list_children("/.trash/", namespace_id=namespace.id, principal_id=stranger.id)

    assert session.pwd() == "/.trash/"
    assert children.items == []


@pytest.mark.asyncio
async def test_subtree_move_ignores_rules_in_trash(vfs_instance):
    """TrashRuleIgnoredByDirectoryMove: a rule stored on the trash prefix does not refuse a move to the root."""
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write("/a/f.md", namespace_id=namespace.id, data=b"f", principal_id=admin.id)
    await store_rule(
        vfs_instance, principal_id=admin.id, namespace_id=namespace.id, prefix="/.trash/", operations={"read"}
    )

    await vfs_instance.move(namespace_id=namespace.id, src="/a/", dst="/", principal_id=admin.id)

    assert await vfs_instance.read("/f.md", namespace_id=namespace.id, principal_id=admin.id) == b"f"


_EXECUTE_REFUSAL = (
    "Code cannot run with the working directory in the trash. Change to a directory outside the trash "
    "first; deleted files can still be read by their trash paths."
)


@pytest.mark.asyncio
async def test_rollback_in_trash_refused(vfs_instance, monkeypatch):
    """RollbackInTrashRejected: a trash entry's content cannot change, so rollback fails before any store call."""
    namespace, admin = await _admin_with_admin_read_write_delete(vfs_instance)
    await vfs_instance.write("/b.md", namespace_id=namespace.id, data=b"v1", principal_id=admin.id)
    _occupant, trash_path = await _displace(vfs_instance, namespace_id=namespace.id, principal_id=admin.id)
    before = await vfs_instance.read(trash_path, namespace_id=namespace.id, principal_id=admin.id)
    calls = record_store_calls(vfs_instance, monkeypatch=monkeypatch)

    with pytest.raises(ValueError) as raised:
        await vfs_instance.rollback(trash_path, namespace_id=namespace.id, target_version=1, principal_id=admin.id)

    assert str(raised.value) == TRASH_WRITE_REFUSAL
    assert calls == []
    assert await vfs_instance.read(trash_path, namespace_id=namespace.id, principal_id=admin.id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("cwd", ["/.trash", "/.trash/", "/.trash/01ZZZZZZZZZZZZZZZZZZZZZZZZ/"])
async def test_execute_in_trash_refused(vfs_instance, monkeypatch, cwd):
    """ExecuteInTrashRejected: code cannot run with its working directory in the trash."""
    namespace, admin = await self_admin(
        vfs_instance, operations={"read", "execute"}, admin_name="runner", namespace_name="execute-trash"
    )
    calls = record_store_calls(vfs_instance, monkeypatch=monkeypatch)

    with pytest.raises(vfs.PathRefusedError) as raised:
        await vfs_instance.execute(
            "1", namespace_id=namespace.id, principal_id=admin.id, provider_name="monty", cwd=cwd
        )

    assert str(raised.value) == _EXECUTE_REFUSAL
    assert calls == []


@pytest.mark.asyncio
async def test_session_execute_after_cd_into_trash_refused(vfs_instance):
    """ExecuteInTrashRejected through a session whose cwd is the trash root."""
    namespace, admin = await self_admin(
        vfs_instance, operations={"read", "execute"}, admin_name="runner", namespace_name="session-trash"
    )
    session = Session(vfs_instance, namespace_id=namespace.id, principal_id=admin.id)
    await session.cd("/.trash/")

    with pytest.raises(vfs.PathRefusedError) as raised:
        await session.execute("1", provider_name="monty")

    assert str(raised.value) == _EXECUTE_REFUSAL


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read", "write", "delete", "execute", "admin"])
async def test_trash_root_spellings_decide_alike(vfs_instance, operation):
    """TrashRootSpellingsDecideAlike: ``/.trash`` and ``/.trash/`` get the same decision when the store holds a rule on both."""
    namespace, _admin = await _admin_with_admin_read_write_delete(vfs_instance)
    stranger = await vfs_instance.create_principal("stranger")
    for prefix in ("/.trash", "/.trash/"):
        await store_rule(
            vfs_instance,
            principal_id=stranger.id,
            namespace_id=namespace.id,
            prefix=prefix,
            operations={"read", "write", "delete", "execute", "admin"},
        )

    async def decision(path):
        try:
            await vfs_instance.require_permission(
                path, namespace_id=namespace.id, principal_id=stranger.id, operation=operation
            )
        except TypeError:
            raise
        except Exception as exc:  # noqa: BLE001
            return type(exc), str(exc).replace(path, "<path>")
        return None

    unslashed = await decision("/.trash")
    assert unslashed == await decision("/.trash/")
    assert (unslashed is None) == (operation == "read")
