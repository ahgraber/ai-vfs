"""A move acts on the state of its source and occupants when it changes them (file-operations ``MoveFile``).

Two ``VFS`` replicas share one metadata database.  The moving replica pauses after it has read
the source and the destination occupants and before it locks them; the other replica changes
one of them meanwhile.  On SQLite the other replica waits for the move's write lock, so these
interleavings occur only on PostgreSQL and MongoDB.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
from typing import Any

from pyleak import no_task_leaks
import pytest
import pytest_asyncio
from tests.integration._mongo import mongo_database
from tests.integration._postgres import migrated_database
from tests.store_probes import record_audit_events
from tests.vfs_world import self_admin

from vfs.config import VFSConfig
from vfs.errors import ConflictError, DestinationExistsError, NotFoundError
from vfs.vfs import VFS

#: Upper bound on each act phase, so an interleaving that never happens fails instead of hanging.
_ACT_TIMEOUT_SECONDS = 30


async def _replicas(metadata_uri: str, blob_dir: str) -> tuple[VFS, VFS]:
    def make() -> VFS:
        return VFS(
            VFSConfig(
                metadata_store_uri=metadata_uri,
                blob_store_uri=f"file://{blob_dir}/",
                otel_enabled=False,
                blob_cache_enabled=False,
            )
        )

    mover, other = make(), make()
    await mover.initialize()
    await other.initialize()
    return mover, other


@contextlib.asynccontextmanager
async def _replicas_on(family: str, *, blob_dir: str) -> AsyncIterator[tuple[VFS, VFS]]:
    """A moving replica and another replica over one PostgreSQL or MongoDB database."""
    provision = migrated_database if family == "postgres" else mongo_database
    async with provision("move_race") as uri:
        mover, other = await _replicas(uri, blob_dir)
        try:
            yield mover, other
        finally:
            await mover.close()
            await other.close()


@pytest_asyncio.fixture(params=["postgres", "mongo"])
async def replicas_on_any_store(request, tmp_path) -> AsyncIterator[tuple[VFS, VFS]]:
    async with _replicas_on(request.param, blob_dir=str(tmp_path / "blobs")) as replicas:
        yield replicas


@pytest_asyncio.fixture
async def replicas_on_postgres(tmp_path) -> AsyncIterator[tuple[VFS, VFS]]:
    async with _replicas_on("postgres", blob_dir=str(tmp_path / "blobs")) as replicas:
        yield replicas


@pytest_asyncio.fixture
async def replicas_on_mongo(tmp_path) -> AsyncIterator[tuple[VFS, VFS]]:
    async with _replicas_on("mongo", blob_dir=str(tmp_path / "blobs")) as replicas:
        yield replicas


async def _move_with_interleaved(
    mover: VFS,
    *,
    move: Callable[[], Awaitable[Any]],
    interleave: Callable[[], Awaitable[Any]],
    after_lock: bool = False,
) -> BaseException | None:
    """Run ``move`` on ``mover`` with ``interleave`` run to completion at its lock, and return the move's error.

    ``interleave`` runs before the move's first lock, or after it with ``after_lock``, which only a store
    without row locks allows.
    """
    reached_lock = asyncio.Event()
    interleaved = asyncio.Event()
    lock = mover._meta.lock_files_for_update

    async def lock_with_interleave(*, file_ids):
        if reached_lock.is_set():
            return await lock(file_ids=file_ids)
        if after_lock:
            records = await lock(file_ids=file_ids)
        reached_lock.set()
        await interleaved.wait()
        return records if after_lock else await lock(file_ids=file_ids)

    mover._meta.lock_files_for_update = lock_with_interleave
    async with no_task_leaks(action="raise"), asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        move_task = asyncio.create_task(move())
        lock_task = asyncio.create_task(reached_lock.wait())
        await asyncio.wait({move_task, lock_task}, return_when=asyncio.FIRST_COMPLETED)
        lock_task.cancel()
        await asyncio.gather(lock_task, return_exceptions=True)
        if reached_lock.is_set():
            try:
                await interleave()
            finally:
                interleaved.set()
        [outcome] = await asyncio.gather(move_task, return_exceptions=True)
    return outcome if isinstance(outcome, BaseException) else None


async def _admin(vfs: VFS) -> dict[str, str]:
    namespace, principal = await self_admin(
        vfs, operations={"read", "write", "delete", "admin"}, admin_name="mover", namespace_name="moves"
    )
    return {"namespace_id": namespace.id, "principal_id": principal.id}


@pytest.mark.asyncio
async def test_occupant_revived_during_move_refused(replicas_on_any_store):
    """OccupantRevivedDuringMoveRefused."""
    mover, other = replicas_on_any_store
    scope = await _admin(mover)
    moving = await mover.write("/notes/b.md", data=b"F", **scope)
    occupant = await mover.write("/archive/notes/b.md", data=b"G1", **scope)
    await mover.delete("/archive/notes/b.md", **scope)

    error = await _move_with_interleaved(
        mover,
        move=lambda: mover.move(src="/notes/", dst="/archive/notes/", **scope),
        interleave=lambda: other.write("/archive/notes/b.md", data=b"G2", **scope),
    )

    assert isinstance(error, DestinationExistsError), error
    revived = await mover._meta.get_file_by_id(file_id=occupant.file_id)
    assert (revived.path, revived.is_deleted) == ("/archive/notes/b.md", False)
    assert await mover.read("/archive/notes/b.md", **scope) == b"G2"
    assert (await mover._meta.get_file_by_id(file_id=moving.file_id)).path == "/notes/b.md"


@pytest.mark.asyncio
async def test_occupant_revived_after_the_move_read_it_refused_on_mongo(replicas_on_mongo):
    """OccupantRevivedDuringMoveRefused, when the revival lands after the move's last read of the occupant.

    MongoDB has no row lock, so only the conditional displacement catches the change.  The revival
    lands just before the displacement, after the move's last read of the occupant.
    """
    mover, other = replicas_on_mongo
    scope = await _admin(mover)
    moving = await mover.write("/notes/b.md", data=b"F", **scope)
    occupant = await mover.write("/archive/notes/b.md", data=b"G1", **scope)
    await mover.delete("/archive/notes/b.md", **scope)

    displace = mover._meta.displace_to_trash
    revived_first: list[str] = []

    async def revive_then_displace(*, file_id, src, is_deleted):
        await other.write("/archive/notes/b.md", data=b"G2", **scope)
        revived_first.append(src)
        return await displace(file_id=file_id, src=src, is_deleted=is_deleted)

    mover._meta.displace_to_trash = revive_then_displace
    async with asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        with pytest.raises(ConflictError):
            await mover.move(src="/notes/", dst="/archive/notes/", **scope)

    assert revived_first == ["/archive/notes/b.md"]
    revived = await mover._meta.get_file_by_id(file_id=occupant.file_id)
    assert (revived.path, revived.is_deleted) == ("/archive/notes/b.md", False)
    assert await mover.read("/archive/notes/b.md", **scope) == b"G2"
    assert (await mover._meta.get_file_by_id(file_id=moving.file_id)).path == "/notes/b.md"


@pytest.mark.asyncio
async def test_occupant_that_left_is_not_displaced(replicas_on_postgres, monkeypatch):
    """OccupantThatLeftIsNotDisplaced."""
    mover, other = replicas_on_postgres
    scope = await _admin(mover)
    events = record_audit_events(mover, monkeypatch=monkeypatch)
    moving = await mover.write("/a.md", data=b"F", **scope)
    occupant = await mover.write("/b.md", data=b"G", **scope)

    error = await _move_with_interleaved(
        mover,
        move=lambda: mover.move(src="/a.md", dst="/b.md", replace=True, **scope),
        interleave=lambda: other.move(src="/b.md", dst="/c.md", **scope),
    )

    assert error is None, error
    assert (await mover._meta.get_file_by_id(file_id=moving.file_id)).path == "/b.md"
    assert (await mover._meta.get_file_by_id(file_id=occupant.file_id)).path == "/c.md"
    [event] = [event for event in events if event.operation == "move"]
    assert event.detail["displaced"] == [], event.detail


@pytest.mark.asyncio
async def test_source_path_taken_during_move(replicas_on_postgres):
    """SourcePathTakenDuringMove."""
    mover, other = replicas_on_postgres
    scope = await _admin(mover)
    first = await mover.write("/a.md", data=b"F", **scope)
    taker = await mover.write("/h.md", data=b"H", **scope)

    async def replace_the_source() -> None:
        await other.move(src="/a.md", dst="/c.md", **scope)
        await other.move(src="/h.md", dst="/a.md", **scope)

    error = await _move_with_interleaved(
        mover, move=lambda: mover.move(src="/a.md", dst="/b.md", **scope), interleave=replace_the_source
    )

    assert error is None, error
    assert (await mover._meta.get_file_by_id(file_id=taker.file_id)).path == "/b.md"
    assert (await mover._meta.get_file_by_id(file_id=first.file_id)).path == "/c.md"


@pytest.mark.asyncio
async def test_source_deleted_during_move(replicas_on_postgres):
    """SourceDeletedDuringMove."""
    mover, other = replicas_on_postgres
    scope = await _admin(mover)
    moving = await mover.write("/a.md", data=b"F", **scope)

    error = await _move_with_interleaved(
        mover,
        move=lambda: mover.move(src="/a.md", dst="/b.md", **scope),
        interleave=lambda: other.delete("/a.md", **scope),
    )

    assert isinstance(error, NotFoundError), error
    source = await mover._meta.get_file_by_id(file_id=moving.file_id)
    assert (source.path, source.is_deleted) == ("/a.md", True)


@pytest.mark.asyncio
async def test_subtree_source_emptied_during_move(replicas_on_postgres):
    """SubtreeSourceEmptiedDuringMove."""
    mover, other = replicas_on_postgres
    scope = await _admin(mover)
    first = await mover.write("/notes/a.md", data=b"A", **scope)
    second = await mover.write("/notes/b.md", data=b"B", **scope)

    error = await _move_with_interleaved(
        mover,
        move=lambda: mover.move(src="/notes/", dst="/archive/", **scope),
        interleave=lambda: other.move(src="/notes/", dst="/elsewhere/", **scope),
    )

    assert isinstance(error, NotFoundError), error
    assert (await mover._meta.get_file_by_id(file_id=first.file_id)).path == "/elsewhere/a.md"
    assert (await mover._meta.get_file_by_id(file_id=second.file_id)).path == "/elsewhere/b.md"


@pytest.mark.asyncio
async def test_directory_occupant_that_left_is_not_displaced(replicas_on_postgres):
    """MoveFile: a directory move does not displace an occupant that left its destination path."""
    mover, other = replicas_on_postgres
    scope = await _admin(mover)
    moving = await mover.write("/notes/b.md", data=b"F", **scope)
    occupant = await mover.write("/archive/notes/b.md", data=b"G", **scope)

    error = await _move_with_interleaved(
        mover,
        move=lambda: mover.move(src="/notes/", dst="/archive/notes/", replace=True, **scope),
        interleave=lambda: other.move(src="/archive/notes/b.md", dst="/c.md", **scope),
    )

    assert error is None, error
    assert (await mover._meta.get_file_by_id(file_id=moving.file_id)).path == "/archive/notes/b.md"
    assert (await mover._meta.get_file_by_id(file_id=occupant.file_id)).path == "/c.md"


@pytest.mark.asyncio
async def test_deleted_directory_source_does_not_displace_its_occupant(replicas_on_postgres):
    """MoveFile: a file deleted under the source directory during a move is no longer a source."""
    mover, other = replicas_on_postgres
    scope = await _admin(mover)
    kept = await mover.write("/notes/a.md", data=b"A", **scope)
    await mover.write("/notes/b.md", data=b"B", **scope)
    occupant = await mover.write("/archive/notes/b.md", data=b"G", **scope)

    error = await _move_with_interleaved(
        mover,
        move=lambda: mover.move(src="/notes/", dst="/archive/notes/", replace=True, **scope),
        interleave=lambda: other.delete("/notes/b.md", **scope),
    )

    assert error is None, error
    assert (await mover._meta.get_file_by_id(file_id=kept.file_id)).path == "/archive/notes/a.md"
    untouched = await mover._meta.get_file_by_id(file_id=occupant.file_id)
    assert (untouched.path, untouched.is_deleted) == ("/archive/notes/b.md", False)


@pytest.mark.asyncio
async def test_deleted_file_arriving_at_directory_destination_is_displaced(replicas_on_postgres):
    """MoveFile: a deleted file that takes a destination path during a directory move is displaced, as any deleted occupant."""
    mover, other = replicas_on_postgres
    scope = await _admin(mover)
    moving = await mover.write("/notes/b.md", data=b"F", **scope)

    async def arrive_deleted() -> None:
        await other.write("/archive/notes/b.md", data=b"G", **scope)
        await other.delete("/archive/notes/b.md", **scope)

    error = await _move_with_interleaved(
        mover, move=lambda: mover.move(src="/notes/", dst="/archive/notes/", **scope), interleave=arrive_deleted
    )

    assert error is None, error
    assert (await mover._meta.get_file_by_id(file_id=moving.file_id)).path == "/archive/notes/b.md"


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [True, False])
@pytest.mark.parametrize("source_change", ["moved", "deleted"])
async def test_directory_source_lost_before_its_lock_keeps_its_occupant(
    replicas_on_any_store, source_change: str, replace: bool
):
    """DirectoryMoveIgnoresOccupantOfDepartedSource: a source found by the second listing that leaves before its lock does not decide the occupant of its destination.

    B arrives under the source after the move's first lock, and moves away or is deleted after the
    second listing found it and before the move locks it.  G holds B's destination throughout.
    """
    mover, other = replicas_on_any_store
    scope = await _admin(mover)
    kept = await mover.write("/notes/a.md", data=b"A", **scope)
    occupant = await mover.write("/archive/b.md", data=b"G", **scope)

    async def lose_the_source() -> None:
        if source_change == "moved":
            await other.move(src="/notes/b.md", dst="/elsewhere/b.md", **scope)
        else:
            await other.delete("/notes/b.md", **scope)

    lock = mover._meta.lock_files_for_update
    locks = 0

    async def lock_with_interleaves(*, file_ids):
        nonlocal locks
        locks += 1
        if locks == 1:
            records = await lock(file_ids=file_ids)
            await other.write("/notes/b.md", data=b"B", **scope)
            return records
        if locks == 2:
            await lose_the_source()
        return await lock(file_ids=file_ids)

    mover._meta.lock_files_for_update = lock_with_interleaves
    async with asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        await mover.move(src="/notes/", dst="/archive/", replace=replace, **scope)

    assert locks >= 2
    assert (await mover._meta.get_file_by_id(file_id=kept.file_id)).path == "/archive/a.md"
    untouched = await mover._meta.get_file_by_id(file_id=occupant.file_id)
    assert (untouched.path, untouched.is_deleted) == ("/archive/b.md", False)


@pytest.mark.asyncio
async def test_source_deleted_after_the_move_locked_it_on_mongo(replicas_on_mongo):
    """MoveFile: on MongoDB, a source deleted after the move's lock is not moved, and its would-be occupant stays."""
    mover, other = replicas_on_mongo
    scope = await _admin(mover)
    moving = await mover.write("/a.md", data=b"F", **scope)
    occupant = await mover.write("/b.md", data=b"G", **scope)

    error = await _move_with_interleaved(
        mover,
        move=lambda: mover.move(src="/a.md", dst="/b.md", replace=True, **scope),
        interleave=lambda: other.delete("/a.md", **scope),
        after_lock=True,
    )

    assert isinstance(error, NotFoundError), error
    source = await mover._meta.get_file_by_id(file_id=moving.file_id)
    assert (source.path, source.is_deleted) == ("/a.md", True)
    untouched = await mover._meta.get_file_by_id(file_id=occupant.file_id)
    assert (untouched.path, untouched.is_deleted) == ("/b.md", False)


@pytest.mark.asyncio
async def test_occupant_deleted_after_the_move_locked_it_is_displaced_on_mongo(replicas_on_mongo):
    """MoveFile: on MongoDB, an occupant deleted after the move's lock is displaced as a deleted occupant.

    The move's second listing reads the occupant as deleted, so the move locks it again and decides from that
    record instead of the live one its first lock returned.
    """
    mover, other = replicas_on_mongo
    scope = await _admin(mover)
    moving = await mover.write("/notes/b.md", data=b"F", **scope)
    occupant = await mover.write("/archive/notes/b.md", data=b"G", **scope)

    error = await _move_with_interleaved(
        mover,
        move=lambda: mover.move(src="/notes/", dst="/archive/notes/", **scope),
        interleave=lambda: other.delete("/archive/notes/b.md", **scope),
        after_lock=True,
    )

    assert error is None, error
    assert (await mover._meta.get_file_by_id(file_id=moving.file_id)).path == "/archive/notes/b.md"
    displaced = await mover._meta.get_file_by_id(file_id=occupant.file_id)
    assert (displaced.path, displaced.is_deleted) == (f"/.trash/{occupant.file_id}/b.md", True)


@pytest.mark.asyncio
async def test_source_deleted_just_before_the_rename_on_mongo(replicas_on_mongo):
    """SourceDeletedDuringMoveOnMongo, when the deletion lands after the move last read the source.

    The move has displaced G; the rename then refuses the deleted source, and G stays reachable in the trash.
    """
    mover, other = replicas_on_mongo
    scope = await _admin(mover)
    moving = await mover.write("/a.md", data=b"F", **scope)
    occupant = await mover.write("/b.md", data=b"G", **scope)
    rename = mover._meta.rename_file
    deleted: list[str] = []

    async def delete_then_rename(*, file_id, src, dst):
        await other.delete("/a.md", **scope)
        deleted.append(src)
        await rename(file_id=file_id, src=src, dst=dst)

    mover._meta.rename_file = delete_then_rename
    async with asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        with pytest.raises(ConflictError):
            await mover.move(src="/a.md", dst="/b.md", replace=True, **scope)

    assert deleted == ["/a.md"]
    source = await mover._meta.get_file_by_id(file_id=moving.file_id)
    assert (source.path, source.is_deleted) == ("/a.md", True)
    displaced = await mover._meta.get_file_by_id(file_id=occupant.file_id)
    assert (displaced.path, displaced.is_deleted) == (f"/.trash/{occupant.file_id}/b.md", False)


@pytest.mark.asyncio
async def test_directory_source_deleted_just_before_the_renames_on_mongo(replicas_on_mongo):
    """MoveFile: on MongoDB, a source deleted after the move displaced its occupant makes the move raise ConflictError.

    The occupant G is already in the trash, with its history; the move does not report success.
    """
    mover, other = replicas_on_mongo
    scope = await _admin(mover)
    await mover.write("/notes/a.md", data=b"A", **scope)
    lost = await mover.write("/notes/b.md", data=b"B", **scope)
    occupant = await mover.write("/archive/b.md", data=b"G", **scope)
    rename_dir = mover._meta.rename_dir
    deleted: list[str] = []

    async def delete_then_rename(*, namespace_id, src, dst):
        await other.delete("/notes/b.md", **scope)
        deleted.append(src)
        return await rename_dir(namespace_id=namespace_id, src=src, dst=dst)

    mover._meta.rename_dir = delete_then_rename
    async with asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        with pytest.raises(ConflictError):
            await mover.move(src="/notes/", dst="/archive/", replace=True, **scope)

    assert deleted == ["/notes/"]
    source = await mover._meta.get_file_by_id(file_id=lost.file_id)
    assert (source.path, source.is_deleted) == ("/notes/b.md", True)
    displaced = await mover._meta.get_file_by_id(file_id=occupant.file_id)
    assert (displaced.path, displaced.is_deleted) == (f"/.trash/{occupant.file_id}/b.md", False)
    assert await mover.read(displaced.path, **scope) == b"G"


def _newcomer_before_the_rename(
    mover: VFS, other: VFS, *, method: str, path: str, scope: dict, deleted: bool
) -> list[str]:
    """Have ``other`` put a file at ``path`` (deleted when ``deleted``) just before the mover's first ``method`` call.

    Returns a list that gains the source of every ``method`` call the mover makes, after the
    newcomer's file id.
    """
    rename = getattr(mover._meta, method)
    calls: list[str] = []

    async def newcomer_then_rename(**kwargs):
        if not calls:
            calls.append((await other.write(path, data=b"N", **scope)).file_id)
            if deleted:
                await other.delete(path, **scope)
        calls.append(kwargs["src"])
        return await rename(**kwargs)

    setattr(mover._meta, method, newcomer_then_rename)
    return calls


@pytest.mark.asyncio
async def test_deleted_file_arriving_just_before_the_rename_is_displaced(replicas_on_any_store):
    """MoveFile: a deleted file that takes the destination after the move's last read is displaced, as any deleted occupant."""
    mover, other = replicas_on_any_store
    scope = await _admin(mover)
    moving = await mover.write("/a.md", data=b"F", **scope)
    calls = _newcomer_before_the_rename(mover, other, method="rename_file", path="/b.md", scope=scope, deleted=True)

    async with asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        await mover.move(src="/a.md", dst="/b.md", **scope)

    newcomer_id, *sources = calls
    assert sources == ["/a.md", "/a.md"]
    assert (await mover._meta.get_file_by_id(file_id=moving.file_id)).path == "/b.md"
    newcomer = await mover._meta.get_file_by_id(file_id=newcomer_id)
    assert (newcomer.path, newcomer.former_path, newcomer.is_deleted) == (f"/.trash/{newcomer_id}/b.md", "/b.md", True)


@pytest.mark.asyncio
async def test_live_file_arriving_just_before_the_rename_refuses_the_move(replicas_on_any_store):
    """MoveFile: a live file that takes the destination after the move's last read refuses a move without ``replace``."""
    mover, other = replicas_on_any_store
    scope = await _admin(mover)
    moving = await mover.write("/a.md", data=b"F", **scope)
    calls = _newcomer_before_the_rename(mover, other, method="rename_file", path="/b.md", scope=scope, deleted=False)

    async with asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        with pytest.raises(DestinationExistsError):
            await mover.move(src="/a.md", dst="/b.md", **scope)

    assert calls[1:] == ["/a.md"]
    assert (await mover._meta.get_file_by_id(file_id=moving.file_id)).path == "/a.md"
    assert await mover.read("/b.md", **scope) == b"N"


@pytest.mark.asyncio
async def test_deleted_file_arriving_just_before_the_directory_renames_is_displaced(replicas_on_any_store):
    """MoveFile: a directory move displaces a deleted file that takes a destination after the move's last read."""
    mover, other = replicas_on_any_store
    scope = await _admin(mover)
    moving = await mover.write("/notes/b.md", data=b"F", **scope)
    calls = _newcomer_before_the_rename(
        mover, other, method="rename_dir", path="/archive/b.md", scope=scope, deleted=True
    )

    async with asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        await mover.move(src="/notes/", dst="/archive/", **scope)

    assert calls[1:] == ["/notes/", "/notes/"]
    assert (await mover._meta.get_file_by_id(file_id=moving.file_id)).path == "/archive/b.md"
    newcomer = await mover._meta.get_file_by_id(file_id=calls[0])
    assert (newcomer.path, newcomer.is_deleted) == (f"/.trash/{calls[0]}/b.md", True)


@pytest.mark.asyncio
async def test_retried_move_on_mongo_audits_the_first_attempts_displacement(replicas_on_mongo, monkeypatch):
    """AuditLogStateChanges: on MongoDB the first attempt's displacement persists, so an audit event names it."""
    mover, other = replicas_on_mongo
    scope = await _admin(mover)
    await mover.write("/a.md", data=b"F", **scope)
    occupant = await mover.write("/b.md", data=b"G", **scope)
    events = record_audit_events(mover, monkeypatch=monkeypatch)
    calls = _newcomer_before_the_rename(mover, other, method="rename_file", path="/b.md", scope=scope, deleted=True)

    async with asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        await mover.move(src="/a.md", dst="/b.md", replace=True, **scope)

    assert calls[1:] == ["/a.md", "/a.md"]
    displaced = [
        entry["file_id"] for event in events if event.operation == "move" for entry in event.detail["displaced"]
    ]
    assert occupant.file_id in displaced
    assert len(displaced) == 2


@pytest.mark.asyncio
async def test_partly_applied_move_on_mongo_is_not_retried(replicas_on_mongo, monkeypatch):
    """MoveFile: on MongoDB a move whose failed attempt kept a rename is not retried, so no file moves twice.

    Moving ``/a/b/`` into its parent, the first rename takes ``/a/b/b/x`` to ``/a/b/x``, still under the
    source; a newcomer then refuses the next rename.  Another attempt would list ``/a/b/x`` again and move
    it to ``/a/x``.  The destination changed during the move, so the move raises ConflictError.
    """
    mover, other = replicas_on_mongo
    scope = await _admin(mover)
    shallow = await mover.write("/a/b/b/x", data=b"1", **scope)
    blocked = await mover.write("/a/b/zzzz/long", data=b"2", **scope)
    events = record_audit_events(mover, monkeypatch=monkeypatch)
    rename_file = mover._meta.rename_file
    newcomer: list[str] = []

    async def newcomer_before_the_blocked_rename(*, file_id, src, dst):
        if src == "/a/b/zzzz/long" and not newcomer:
            newcomer.append((await other.write("/a/zzzz/long", data=b"N", **scope)).file_id)
            await other.delete("/a/zzzz/long", **scope)
        return await rename_file(file_id=file_id, src=src, dst=dst)

    mover._meta.rename_file = newcomer_before_the_blocked_rename
    async with asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        with pytest.raises(ConflictError):
            await mover.move(src="/a/b/", dst="/a/", **scope)

    assert (await mover._meta.get_file_by_id(file_id=shallow.file_id)).path == "/a/b/x"
    assert (await mover._meta.get_file_by_id(file_id=blocked.file_id)).path == "/a/b/zzzz/long"
    [event] = [event for event in events if event.operation == "move"]
    assert event.detail["partial"] is True


@pytest.mark.asyncio
async def test_move_whose_destination_keeps_changing_raises_conflict_on_mongo(replicas_on_mongo):
    """MoveFile: a move whose destination is taken again before every rename raises ConflictError, not DestinationExistsError.

    Each attempt displaces the deleted file it found, and another deleted file takes the destination before
    the rename, until the attempts run out.  On PostgreSQL the displacement holds the destination's key until
    the attempt commits, so a newcomer waits for it, and a second attempt that displaced the first newcomer succeeds.
    """
    mover, other = replicas_on_mongo
    scope = await _admin(mover)
    moving = await mover.write("/a.md", data=b"F", **scope)
    rename = mover._meta.rename_file
    attempts: list[str] = []

    async def newcomer_before_every_rename(*, file_id, src, dst):
        await other.write("/b.md", data=b"N", **scope)
        await other.delete("/b.md", **scope)
        attempts.append(src)
        return await rename(file_id=file_id, src=src, dst=dst)

    mover._meta.rename_file = newcomer_before_every_rename
    async with asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        with pytest.raises(ConflictError):
            await mover.move(src="/a.md", dst="/b.md", **scope)

    assert len(attempts) == 3
    assert (await mover._meta.get_file_by_id(file_id=moving.file_id)).path == "/a.md"
