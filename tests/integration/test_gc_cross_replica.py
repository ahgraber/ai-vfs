"""Cross-replica garbage-collection guarantees on the shared metadata stores.

Two ``VFS`` instances share one metadata database and one blob directory, the way two app
replicas share production storage.  Each interleaving is forced by pausing one replica at a
checkpoint with an ``asyncio.Event`` while the other acts, so the test is deterministic
without multiple processes.

Scenarios: ``PublishDuringSweepNeverLoses``, ``ReviveDuringSweepNeverLoses``,
``TextArtifactGcFollowsContentOrphan``, ``LiveReferencedContentNeverSwept`` and
``SecondSweepRefusedWhileLeaseHeld``, each on SQLite, PostgreSQL, and MongoDB (the
document-family claim path).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import blake3
from pyleak import no_task_leaks
import pytest
import pytest_asyncio
from tests.integration._mongo import mongo_database
from tests.integration._postgres import migrated_database
from tests.vfs_world import self_admin

from vfs.config import VFSConfig
from vfs.models import SearchType
from vfs.vfs import VFS

#: Upper bound on each act phase, so an interleaving that never happens fails instead of
#: hanging on its checkpoint event.
_ACT_TIMEOUT_SECONDS = 30


@pytest_asyncio.fixture(params=["sqlite", "postgres", "mongo"])
async def metadata_uri(request, tmp_path) -> AsyncIterator[str]:
    """A metadata store two replicas can share: one SQLite file, or a server database."""
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'shared.db'}"
        return
    provision = migrated_database if request.param == "postgres" else mongo_database
    async with provision("gc_replica") as uri:
        yield uri


@pytest_asyncio.fixture
async def replicas(metadata_uri, tmp_path) -> AsyncIterator[tuple[VFS, VFS]]:
    """A writer replica and a GC replica over the same metadata store and blob directory.

    The GC replica runs with a negative grace window so any unreferenced hash is
    reclaimable immediately; the interleavings, not the clock, decide the outcome.
    """
    blob_uri = f"file://{tmp_path / 'blobs'}/"
    writer = VFS(VFSConfig(metadata_store_uri=metadata_uri, blob_store_uri=blob_uri, otel_enabled=False))
    collector = VFS(
        VFSConfig(
            metadata_store_uri=metadata_uri,
            blob_store_uri=blob_uri,
            otel_enabled=False,
            gc_blob_grace_seconds=-1,
        )
    )
    await writer.initialize()
    await collector.initialize()
    try:
        yield writer, collector
    finally:
        await writer.close()
        await collector.close()


async def _admin_with_admin_read_write_delete(vfs: VFS) -> tuple[str, str]:
    namespace, principal = await self_admin(
        vfs,
        operations={"admin", "read", "write", "delete"},
        admin_name="replica-admin",
        namespace_name="replica-namespace",
    )
    return namespace.id, principal.id


async def _seed_orphan(vfs: VFS, *, data: bytes) -> str:
    """Register and store ``data`` with no version referencing it."""
    content_hash = blake3.blake3(data).hexdigest()
    assert await vfs._meta.touch_blob(content_hash=content_hash)
    await vfs._blob.put(content_hash=content_hash, data=data)
    return content_hash


@pytest.mark.asyncio
async def test_publish_during_sweep_never_loses(replicas, monkeypatch):
    """PublishDuringSweepNeverLoses + TextArtifactGcFollowsContentOrphan.

    GC claims an orphan and pauses before deleting it; the writer publishes the same
    content meanwhile.  The writer waits on the fence, then re-registers and re-stores the
    bytes after GC deletes them, so the published version is readable and searchable.
    """
    writer, collector = replicas
    namespace_id, principal_id = await _admin_with_admin_read_write_delete(writer)
    content = b"shared content that GC is reclaiming"
    await _seed_orphan(collector, data=content)

    gc_paused, release_gc = asyncio.Event(), asyncio.Event()
    original_has_refs = collector._meta.has_version_references

    async def pause_after_claim(*, content_hash):
        gc_paused.set()
        await release_gc.wait()
        return await original_has_refs(content_hash=content_hash)

    writer_fenced = asyncio.Event()
    original_touch = writer._meta.touch_blob

    async def observe_fence(*, content_hash):
        touched = await original_touch(content_hash=content_hash)
        if not touched:
            writer_fenced.set()
        return touched

    monkeypatch.setattr(collector._meta, "has_version_references", pause_after_claim)
    monkeypatch.setattr(writer._meta, "touch_blob", observe_fence)

    async with no_task_leaks(action="raise"), asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        gc_task = asyncio.create_task(collector.run_gc())
        await gc_paused.wait()
        write_task = asyncio.create_task(
            writer.write("/shared.txt", namespace_id=namespace_id, data=content, principal_id=principal_id)
        )
        await writer_fenced.wait()
        release_gc.set()
        gc_result = await gc_task
        await write_task

    assert gc_result.blobs_reclaimed == 1
    assert await writer.read("/shared.txt", namespace_id=namespace_id, principal_id=principal_id) == content
    found = (
        await writer.search(
            "reclaiming", namespace_id=namespace_id, scope="/", search_type=SearchType.REGEX, principal_id=principal_id
        )
    ).items
    assert [result.path for result in found] == ["/shared.txt"]


@pytest.mark.asyncio
async def test_revive_during_sweep_never_loses(replicas, monkeypatch):
    """ReviveDuringSweepNeverLoses: GC reclaims between the writer's put and its publish.

    The writer pauses before it opens its publish transaction: on SQLite that transaction holds
    the write lock from its start, so GC could not run while the writer paused inside it.
    The writer's in-transaction re-touch then fails, so it restarts from registration and
    re-stores the bytes instead of publishing a version over deleted content.
    """
    writer, collector = replicas
    namespace_id, principal_id = await _admin_with_admin_read_write_delete(writer)
    content = b"content revived while GC sweeps it"

    writer_paused, release_writer = asyncio.Event(), asyncio.Event()
    original_transaction = writer._meta.transaction
    original_retouch = writer._meta.retouch_blob_in_txn
    transactions_opened = 0
    retouch_calls = 0

    @asynccontextmanager
    async def pause_before_first_transaction():
        nonlocal transactions_opened
        transactions_opened += 1
        if transactions_opened == 1:
            writer_paused.set()
            await release_writer.wait()
        async with original_transaction():
            yield

    async def count_retouch(*, content_hash):
        nonlocal retouch_calls
        retouch_calls += 1
        return await original_retouch(content_hash=content_hash)

    monkeypatch.setattr(writer._meta, "transaction", pause_before_first_transaction)
    monkeypatch.setattr(writer._meta, "retouch_blob_in_txn", count_retouch)

    async with no_task_leaks(action="raise"), asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        write_task = asyncio.create_task(
            writer.write("/revived.txt", namespace_id=namespace_id, data=content, principal_id=principal_id)
        )
        await writer_paused.wait()
        gc_result = await collector.run_gc()
        release_writer.set()
        await write_task

    assert gc_result.blobs_reclaimed == 1
    assert retouch_calls == 2
    assert await writer.read("/revived.txt", namespace_id=namespace_id, principal_id=principal_id) == content


@pytest.mark.asyncio
async def test_live_referenced_content_never_swept(replicas):
    """LiveReferencedContentNeverSwept: with a negative grace window, referenced content stays."""
    writer, collector = replicas
    namespace_id, principal_id = await _admin_with_admin_read_write_delete(writer)
    await writer.write("/live.txt", namespace_id=namespace_id, data=b"referenced content", principal_id=principal_id)
    orphan_hash = await _seed_orphan(collector, data=b"unreferenced content")

    async with no_task_leaks(action="raise"), asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        result = await collector.run_gc()

    assert result.blobs_reclaimed == 1
    assert not await collector._blob.exists(content_hash=orphan_hash)
    assert (
        await writer.read("/live.txt", namespace_id=namespace_id, principal_id=principal_id) == b"referenced content"
    )


@pytest.mark.asyncio
async def test_second_replica_sweep_refused(replicas, monkeypatch):
    """SecondSweepRefusedWhileLeaseHeld: a sweep on one replica excludes one on another."""
    writer, collector = replicas
    first_running, release_first = asyncio.Event(), asyncio.Event()
    original_list = collector._meta.list_reclaimable_blobs

    async def pause_inside_sweep(*args, **kwargs):
        first_running.set()
        await release_first.wait()
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(collector._meta, "list_reclaimable_blobs", pause_inside_sweep)

    async with no_task_leaks(action="raise"), asyncio.timeout(_ACT_TIMEOUT_SECONDS):
        first = asyncio.create_task(collector.run_gc())
        await first_running.wait()
        second = await writer.run_gc(namespace_id="any-namespace")
        release_first.set()
        first_result = await first

    assert (second.skipped, second.reason) == (True, "lease held")
    assert first_result.skipped is False
