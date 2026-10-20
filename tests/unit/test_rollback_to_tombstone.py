"""Versioning ``RollbackCreatesNewVersion``: a rollback to a tombstone deletes the file as ``delete`` does."""

from __future__ import annotations

from pyleak import no_task_leaks
import pytest
import pytest_asyncio
from tests.armed_race_store import PATH, racing_world
from tests.store_probes import record_audit_events

from vfs.errors import ConflictError, NotFoundError, PermissionDeniedError
from vfs.vfs import VFS


@pytest_asyncio.fixture
async def world(tmp_path):
    """A VFS over an armed race store, a namespace, a principal with read, write, and delete, and its admin."""
    async with racing_world(tmp_path) as world:
        yield world


async def _history(vfs: VFS, *, ns: str, principal: str, steps: list[str]) -> None:
    """Build ``PATH``'s history: ``"delete"`` adds a tombstone; any other step writes that text."""
    for step in steps:
        if step == "delete":
            await vfs.delete(PATH, namespace_id=ns, principal_id=principal)
        else:
            await vfs.write(PATH, namespace_id=ns, principal_id=principal, data=step.encode())


async def _numbers(vfs: VFS, *, ns: str, principal: str) -> list[tuple[int, bool]]:
    page = await vfs.versions(PATH, namespace_id=ns, principal_id=principal)
    return [(v.version_number, v.is_tombstone) for v in reversed(page.items)]


@pytest.mark.asyncio
async def test_rollback_to_tombstone_deletes(world):
    """RollbackToTombstoneDeletes: the new version is a tombstone whose parent is the target."""
    vfs, ns, agent, _admin = world
    await _history(vfs, ns=ns, principal=agent, steps=["one", "delete", "three"])
    target = (await vfs.versions(PATH, namespace_id=ns, principal_id=agent)).items[1]

    restored = await vfs.rollback(PATH, namespace_id=ns, principal_id=agent, target_version=2)

    assert (restored.version_number, restored.is_tombstone) == (4, True)
    assert restored.parent_version_id == target.id
    assert (restored.content_hash, restored.size, restored.search_meta) == ("", 0, {})
    with pytest.raises(NotFoundError):
        await vfs.read(PATH, namespace_id=ns, principal_id=agent)
    assert await _numbers(vfs, ns=ns, principal=agent) == [(1, False), (2, True), (3, False), (4, True)]


@pytest.mark.asyncio
async def test_rollback_to_tombstone_needs_delete(world):
    """RollbackToTombstoneNeedsDelete: write alone does not let a rollback delete the file."""
    vfs, ns, agent, admin = world
    await _history(vfs, ns=ns, principal=agent, steps=["one", "delete", "three"])
    writer = await vfs.create_principal("writer")
    await vfs.grant(
        grantor_id=admin, grantee_id=writer.id, namespace_id=ns, path_prefix="/", operations={"read", "write"}
    )

    with pytest.raises(PermissionDeniedError):
        await vfs.rollback(PATH, namespace_id=ns, principal_id=writer.id, target_version=2)

    assert await vfs.read(PATH, namespace_id=ns, principal_id=agent) == b"three"
    assert await _numbers(vfs, ns=ns, principal=agent) == [(1, False), (2, True), (3, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("target_version", [2, 4], ids=["earlier tombstone", "current tombstone"])
async def test_rollback_to_tombstone_of_deleted_file_refused(world, target_version):
    """RollbackToTombstoneOfDeletedFileRefused: an earlier tombstone and the current one alike."""
    vfs, ns, agent, _admin = world
    await _history(vfs, ns=ns, principal=agent, steps=["one", "delete", "three", "delete"])
    versions_before = await _numbers(vfs, ns=ns, principal=agent)

    with pytest.raises(NotFoundError):
        await vfs.rollback(PATH, namespace_id=ns, principal_id=agent, target_version=target_version)

    assert await _numbers(vfs, ns=ns, principal=agent) == versions_before


@pytest.mark.asyncio
async def test_rollback_revives_deleted_file(world):
    """RollbackRevivesDeletedFile: a rollback to content after a delete makes the file readable."""
    vfs, ns, agent, _admin = world
    await _history(vfs, ns=ns, principal=agent, steps=["one", "delete"])
    first = (await vfs.versions(PATH, namespace_id=ns, principal_id=agent)).items[-1]

    restored = await vfs.rollback(PATH, namespace_id=ns, principal_id=agent, target_version=1)

    assert restored.version_number == 3
    assert restored.content_hash == first.content_hash
    assert restored.parent_version_id == first.id
    assert await vfs.read(PATH, namespace_id=ns, principal_id=agent) == b"one"


@pytest.mark.asyncio
async def test_rollback_to_tombstone_retries_a_lost_publish(world, monkeypatch):
    """A tombstone rollback that loses its version number to another writer publishes one tombstone after it.

    RollbackToTombstoneAuditedAsDeletion holds across the retry: the rollback records one event.
    """
    vfs, ns, agent, _admin = world
    await _history(vfs, ns=ns, principal=agent, steps=["one", "delete", "three"])
    vfs._meta.competitor_is_tombstone = False
    events = record_audit_events(vfs, monkeypatch=monkeypatch)

    async with no_task_leaks(action="raise"):
        restored = await vfs.rollback(PATH, namespace_id=ns, principal_id=agent, target_version=2)

    assert vfs._meta.lost_publishes == 1
    assert (restored.version_number, restored.is_tombstone) == (5, True)
    assert await _numbers(vfs, ns=ns, principal=agent) == [(1, False), (2, True), (3, False), (4, False), (5, True)]
    assert [(event.operation, event.version_id) for event in events] == [("rollback", restored.id)]
    assert events[0].detail["deletion"] is True


@pytest.mark.asyncio
async def test_rollback_to_tombstone_refused_when_a_concurrent_delete_wins(world):
    """When another delete publishes first, the tombstone rollback raises NotFoundError and adds nothing."""
    vfs, ns, agent, _admin = world
    await _history(vfs, ns=ns, principal=agent, steps=["one", "delete", "three"])
    vfs._meta.competitor_is_tombstone = True

    with pytest.raises(NotFoundError):
        await vfs.rollback(PATH, namespace_id=ns, principal_id=agent, target_version=2)

    assert vfs._meta.lost_publishes == 1
    assert await _numbers(vfs, ns=ns, principal=agent) == [(1, False), (2, True), (3, False), (4, True)]


@pytest.mark.asyncio
async def test_rollback_to_tombstone_refused_when_the_path_holds_another_file_on_retry(world):
    """A retry that finds another file at the path raises ConflictError and publishes nothing more."""
    vfs, ns, agent, _admin = world
    await _history(vfs, ns=ns, principal=agent, steps=["one", "delete", "three"])
    vfs._meta.competitor_is_tombstone = False
    vfs._meta.replaced_after_race = True

    with pytest.raises(ConflictError):
        await vfs.rollback(PATH, namespace_id=ns, principal_id=agent, target_version=2)

    vfs._meta.replaced_after_race = False
    assert await _numbers(vfs, ns=ns, principal=agent) == [(1, False), (2, True), (3, False), (4, False)]


@pytest.mark.asyncio
async def test_deleted_file_checked_before_the_delete_grant(world):
    """A principal without ``delete`` gets NotFoundError for a deleted file: the check order the design sets."""
    vfs, ns, agent, admin = world
    await _history(vfs, ns=ns, principal=agent, steps=["one", "delete", "three", "delete"])
    writer = await vfs.create_principal("writer")
    await vfs.grant(
        grantor_id=admin, grantee_id=writer.id, namespace_id=ns, path_prefix="/", operations={"read", "write"}
    )

    with pytest.raises(NotFoundError):
        await vfs.rollback(PATH, namespace_id=ns, principal_id=writer.id, target_version=2)


@pytest.mark.asyncio
async def test_rollback_to_tombstone_audited_as_deletion(world, monkeypatch):
    """RollbackToTombstoneAuditedAsDeletion: one rollback event, naming the target, marked as a deletion."""
    vfs, ns, agent, _admin = world
    await _history(vfs, ns=ns, principal=agent, steps=["one", "delete", "three"])
    target = (await vfs.versions(PATH, namespace_id=ns, principal_id=agent)).items[1]
    events = record_audit_events(vfs, monkeypatch=monkeypatch)

    restored = await vfs.rollback(PATH, namespace_id=ns, principal_id=agent, target_version=2)

    assert [(event.operation, event.version_id) for event in events] == [("rollback", restored.id)]
    assert events[0].detail == {"target_version_id": target.id, "deletion": True}


@pytest.mark.asyncio
async def test_rollback_to_content_not_marked_as_deletion(world, monkeypatch):
    """RollbackToContentNotMarkedAsDeletion: a rollback that restores content is not marked as a deletion."""
    vfs, ns, agent, _admin = world
    await _history(vfs, ns=ns, principal=agent, steps=["one", "two"])
    target = (await vfs.versions(PATH, namespace_id=ns, principal_id=agent)).items[-1]
    events = record_audit_events(vfs, monkeypatch=monkeypatch)

    await vfs.rollback(PATH, namespace_id=ns, principal_id=agent, target_version=1)

    assert [event.operation for event in events] == ["rollback"]
    assert events[0].detail == {"target_version_id": target.id, "deletion": False}


@pytest.mark.asyncio
async def test_rollback_to_tombstone_registers_no_blob(world):
    """A tombstone has no content, so its rollback adds no blob-registry row for the empty hash."""
    vfs, ns, agent, _admin = world
    await _history(vfs, ns=ns, principal=agent, steps=["one", "delete", "three"])

    await vfs.rollback(PATH, namespace_id=ns, principal_id=agent, target_version=2)

    assert "" not in await vfs._meta.list_registered_blob_hashes()
