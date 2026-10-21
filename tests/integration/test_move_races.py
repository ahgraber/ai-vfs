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

    MongoDB has no row lock, so only the conditional displacement catches the change.
    """
    mover, other = replicas_on_mongo
    scope = await _admin(mover)
    moving = await mover.write("/notes/b.md", data=b"F", **scope)
    occupant = await mover.write("/archive/notes/b.md", data=b"G1", **scope)
    await mover.delete("/archive/notes/b.md", **scope)

    error = await _move_with_interleaved(
        mover,
        move=lambda: mover.move(src="/notes/", dst="/archive/notes/", **scope),
        interleave=lambda: other.write("/archive/notes/b.md", data=b"G2", **scope),
        after_lock=True,
    )

    assert isinstance(error, ConflictError), error
    revived = await mover._meta.get_file_by_id(file_id=occupant.file_id)
    assert (revived.path, revived.is_deleted) == ("/archive/notes/b.md", False)
    assert await mover.read("/archive/notes/b.md", **scope) == b"G2"
    assert (await mover._meta.get_file_by_id(file_id=moving.file_id)).path == "/notes/b.md"


@pytest.mark.asyncio
async def test_occupant_that_left_is_not_displaced(replicas_on_postgres):
    """OccupantThatLeftIsNotDisplaced."""
    mover, other = replicas_on_postgres
    scope = await _admin(mover)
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
