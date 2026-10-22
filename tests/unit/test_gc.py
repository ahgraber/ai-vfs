"""Tests for GarbageCollector."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

from pyleak import no_task_leaks
import pytest
import pytest_asyncio
from tests.store_builders import create_file, make_version
from tests.vfs_world import admin_and_agent

from vfs.config import VFSConfig
from vfs.gc import GarbageCollector, evaluate_tier_retention
from vfs.models import VersionMeta
from vfs.stores.local_blob import LocalFSBlobStore
from vfs.stores.sqlite_metadata import SQLiteMetadataStore


@pytest_asyncio.fixture
async def make_stores(tmp_path):
    """Factory yielding (meta, blob) stores, closing each metadata store on teardown."""
    created: list[SQLiteMetadataStore] = []

    async def _make():
        meta = SQLiteMetadataStore(":memory:")
        await meta.initialize()
        blob = LocalFSBlobStore(tmp_path / "blobs")
        created.append(meta)
        return meta, blob

    yield _make
    for meta in created:
        await meta.close()


class TestGarbageCollector:
    @pytest.mark.asyncio
    async def test_repair_finds_unregistered_blob_and_deletes_nothing(self, vfs_instance):
        unregistered = "unregistered-hash"
        missing = "missing-hash"
        await vfs_instance._blob.put(content_hash=unregistered, data=b"orphan")
        await vfs_instance._meta.touch_blob(content_hash=missing)

        report = await vfs_instance.repair_blob_registry()

        assert report == {
            "unregistered_blobs": [unregistered],
            "missing_blobs": [missing],
        }
        assert await vfs_instance._blob.exists(content_hash=unregistered)
        assert missing in await vfs_instance._meta.list_registered_blob_hashes()

    @pytest.mark.asyncio
    async def test_version_gc_respects_max_recent(self, make_stores):
        meta, blob = await make_stores()
        config = VFSConfig(retention_max_recent=2, audit_log_enabled=False)
        file_meta = await create_file(meta, ns="ns1", path="/a.py")
        for i in range(1, 6):
            v = make_version("ns1", file_id=file_meta.id, num=i, content_hash=f"h{i}")
            ev = None if i == 1 else i - 1
            await meta.put_version(version=v, expected_version=ev)
        gc = GarbageCollector(meta, blob_store=blob, config=config)
        result = await gc.run("ns1")
        # Keep v1 (first), v4, v5 (2 most recent) → reclaim v2, v3
        assert result.versions_reclaimed == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tiered", [False, True], ids=["simple", "tiered"])
    async def test_version_sweep_stops_when_lease_renewal_fails(self, make_stores, monkeypatch, tiered):
        """GCLeaseAndCheckpoints: the lease is renewed per version batch, and a sweep that lost
        its lease stops instead of deleting the next batch under another replica's lease."""
        meta, blob = await make_stores()
        config = VFSConfig(
            retention_max_recent=1,
            # A one-microsecond band holds no version by the time GC runs, so every version but
            # the first and current is reclaimable, as under ``retention_max_recent=1``.
            retention_tiers=[{"max_age": timedelta(microseconds=1), "keep_every": None}] if tiered else None,
            gc_batch_size=1,
            audit_log_enabled=False,
        )
        files = []
        for index in range(3):
            file_meta = await create_file(meta, ns="ns1", path=f"/{index}.py")
            for number in range(1, 4):
                await meta.put_version(
                    version=make_version("ns1", file_id=file_meta.id, num=number, content_hash=f"h{index}-{number}"),
                    expected_version=None if number == 1 else number - 1,
                )
            files.append(file_meta)
        monkeypatch.setattr(meta, "renew_gc_lease", AsyncMock(return_value=False))

        with pytest.raises(RuntimeError, match="lease"):
            await GarbageCollector(meta, blob_store=blob, config=config).run("ns1")

        remaining = [len((await meta.list_versions(file_id=file_meta.id, limit=10))[0]) for file_meta in files]
        assert sum(3 - count for count in remaining) <= 1

    @pytest.mark.asyncio
    async def test_version_gc_keeps_first_version(self, make_stores):
        meta, blob = await make_stores()
        config = VFSConfig(retention_max_recent=1, audit_log_enabled=False)
        file_meta = await create_file(meta, ns="ns1", path="/a.py")
        for i in range(1, 4):
            v = make_version("ns1", file_id=file_meta.id, num=i, content_hash=f"h{i}")
            ev = None if i == 1 else i - 1
            await meta.put_version(version=v, expected_version=ev)
        gc = GarbageCollector(meta, blob_store=blob, config=config)
        await gc.run("ns1")
        versions = (await meta.list_versions(file_id=file_meta.id, limit=10_000))[0]
        nums = {v.version_number for v in versions}
        assert 1 in nums  # first version kept

    @pytest.mark.asyncio
    async def test_version_gc_keeps_current(self, make_stores):
        meta, blob = await make_stores()
        config = VFSConfig(retention_max_recent=1, audit_log_enabled=False)
        file_meta = await create_file(meta, ns="ns1", path="/a.py")
        for i in range(1, 4):
            v = make_version("ns1", file_id=file_meta.id, num=i, content_hash=f"h{i}")
            ev = None if i == 1 else i - 1
            await meta.put_version(version=v, expected_version=ev)
        gc = GarbageCollector(meta, blob_store=blob, config=config)
        await gc.run("ns1")
        versions = (await meta.list_versions(file_id=file_meta.id, limit=10_000))[0]
        nums = {v.version_number for v in versions}
        assert 3 in nums  # current version kept

    @pytest.mark.asyncio
    async def test_blob_gc_removes_orphaned_blobs(self, make_stores):
        meta, blob = await make_stores()
        config = VFSConfig(retention_max_recent=50, gc_blob_grace_seconds=-1, audit_log_enabled=False)
        content_hash = "orphaned_hash_0000000000000000"
        await meta.touch_blob(content_hash=content_hash)
        await blob.put(content_hash=content_hash, data=b"orphan data")
        gc = GarbageCollector(meta, blob_store=blob, config=config)
        async with no_task_leaks(action="raise"):
            result = await gc.run()
        assert result.blobs_reclaimed == 1
        assert not await blob.exists(content_hash=content_hash)

    @pytest.mark.asyncio
    async def test_blob_gc_keeps_referenced_blobs(self, make_stores):
        meta, blob = await make_stores()
        config = VFSConfig(retention_max_recent=50, audit_log_enabled=False)
        content_hash = "referenced_hash_00000000000000"
        await meta.touch_blob(content_hash=content_hash)
        await blob.put(content_hash=content_hash, data=b"data")
        file_meta = await create_file(meta, ns="ns1", path="/a.py")
        v = make_version("ns1", file_id=file_meta.id, num=1, content_hash=content_hash)
        await meta.put_version(version=v, expected_version=None)
        gc = GarbageCollector(meta, blob_store=blob, config=config)
        result = await gc.run()
        assert result.blobs_reclaimed == 0
        assert await blob.exists(content_hash=content_hash)

    @pytest.mark.asyncio
    async def test_gc_skips_when_lease_held(self, make_stores):
        meta, blob = await make_stores()
        await meta.acquire_gc_lease(key="gc:*", owner="other-worker", ttl=timedelta(minutes=5))
        gc = GarbageCollector(meta, blob_store=blob, config=VFSConfig(audit_log_enabled=False))

        async with no_task_leaks(action="raise"):
            result = await gc.run()

        assert result.skipped is True
        assert result.reason == "lease held"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("running_scope", "second_scope"), [("ns1", None), (None, "ns1"), ("ns1", "ns2")])
    async def test_second_sweep_refused_while_any_sweep_runs(
        self, make_stores, monkeypatch, running_scope, second_scope
    ):
        """OnlyOneSweepAtATime: the lease is global, whatever namespace each sweep targets."""
        meta, blob = await make_stores()
        config = VFSConfig(audit_log_enabled=False)
        running = GarbageCollector(meta, blob_store=blob, config=config)
        second = GarbageCollector(meta, blob_store=blob, config=config)
        second_results = []

        async def version_gc_that_starts_a_second_sweep(namespace_id):
            second_results.append(await second.run(second_scope))
            return 0

        monkeypatch.setattr(running, "_version_gc", version_gc_that_starts_a_second_sweep)

        first_result = await running.run(running_scope)

        assert first_result.skipped is False
        assert [(result.skipped, result.reason) for result in second_results] == [(True, "lease held")]

    @pytest.mark.asyncio
    async def test_blob_gc_skips_hash_when_claim_cas_fails(self, make_stores, monkeypatch):
        meta, blob = await make_stores()
        content_hash = "claim-race"
        await meta.touch_blob(content_hash=content_hash)
        await blob.put(content_hash=content_hash, data=b"data")
        claim = AsyncMock(return_value=False)
        monkeypatch.setattr(meta, "claim_blob_for_reclaim", claim)
        gc = GarbageCollector(
            meta,
            blob_store=blob,
            config=VFSConfig(gc_blob_grace_seconds=-1, audit_log_enabled=False),
        )

        async with no_task_leaks(action="raise"):
            result = await gc.run()

        assert result.blobs_reclaimed == 0
        assert await blob.exists(content_hash=content_hash)
        claim.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_blob_gc_releases_a_hash_that_gained_a_reference_after_the_claim(self, make_stores, monkeypatch):
        """BlobClaimFence: a reference found after the claim releases the fence, so the
        content survives and a writer can touch the hash at once instead of waiting it out."""
        meta, blob = await make_stores()
        content_hash = "referenced-after-claim"
        await meta.touch_blob(content_hash=content_hash)
        await blob.put(content_hash=content_hash, data=b"data")
        monkeypatch.setattr(meta, "has_version_references", AsyncMock(return_value=True))
        gc = GarbageCollector(
            meta,
            blob_store=blob,
            config=VFSConfig(gc_blob_grace_seconds=-1, audit_log_enabled=False),
        )

        async with no_task_leaks(action="raise"):
            result = await gc.run()

        assert result.blobs_reclaimed == 0
        assert await blob.exists(content_hash=content_hash)
        assert await meta.touch_blob(content_hash=content_hash) is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("abandoned_by", ["fence-lost", "blob-delete-timeout"])
    async def test_blob_gc_keeps_text_while_the_bytes_may_remain(self, make_stores, monkeypatch, abandoned_by):
        """A hash GC abandons keeps its text: text is deleted only after the bytes, so a
        later copy or rollback that finds the bytes also finds the text."""
        meta, blob = await make_stores()
        nts = meta.native_text_search()
        if nts is None:
            pytest.skip("FTS5 trigram tokenizer not available")
        content_hash = "abandoned-hash"
        await meta.touch_blob(content_hash=content_hash)
        await blob.put(content_hash=content_hash, data=b"data")
        await nts.index_text(
            version_id="v-gone", content_hash=content_hash, params_hash=nts.params_hash, text="indexed text"
        )
        if abandoned_by == "fence-lost":
            monkeypatch.setattr(meta, "verify_and_renew_reclaim", AsyncMock(return_value=False))
        else:

            async def hang(*, content_hash):
                await asyncio.sleep(3600)

            monkeypatch.setattr(blob, "delete", hang)
        gc = GarbageCollector(
            meta,
            blob_store=blob,
            config=VFSConfig(gc_blob_grace_seconds=-1, gc_blob_delete_timeout_seconds=1, audit_log_enabled=False),
        )

        async with no_task_leaks(action="raise"):
            await gc.run()

        rows = await meta._execute_fetchall(
            "SELECT COUNT(*) FROM search_text_artifacts WHERE content_hash = ?", params=(content_hash,)
        )
        assert await blob.exists(content_hash=content_hash)
        assert rows[0][0] == 1

    @pytest.mark.asyncio
    async def test_sweep_keeps_its_lease_through_a_page_longer_than_the_lease(self, make_stores, monkeypatch):
        """GCLeaseAndCheckpoints: the lease is renewed every third of its lifetime, not only
        between pages, so a slow page never lets a second replica start sweeping."""
        meta, blob = await make_stores()
        for index in range(4):
            await meta.touch_blob(content_hash=f"slow-{index}")
            await blob.put(content_hash=f"slow-{index}", data=b"data")
        original_delete = blob.delete

        async def slow_delete(*, content_hash):
            await asyncio.sleep(0.4)
            await original_delete(content_hash=content_hash)

        monkeypatch.setattr(blob, "delete", slow_delete)
        gc = GarbageCollector(
            meta,
            blob_store=blob,
            config=VFSConfig(
                gc_blob_grace_seconds=-1, gc_claim_ttl_seconds=1, gc_batch_size=10, audit_log_enabled=False
            ),
        )

        async def second_replica_after_the_ttl():
            await asyncio.sleep(1.3)
            return await meta.acquire_gc_lease(key="gc:*", owner="second-replica", ttl=timedelta(seconds=1))

        async with no_task_leaks(action="raise"):
            result, second_acquired = await asyncio.gather(gc.run(), second_replica_after_the_ttl())

        assert result.blobs_reclaimed == 4
        assert second_acquired is False

    @pytest.mark.asyncio
    async def test_blob_gc_text_delete_is_atomic_with_its_fence_check(self, make_stores, monkeypatch):
        """BlobClaimFence: GC checks its fence and deletes the text in one transaction, so a
        GC stalled past the fence ttl cannot let a writer take the hash between the check and
        the delete and then remove the text that writer publishes."""
        meta, blob = await make_stores()
        nts = meta.native_text_search()
        if nts is None:
            pytest.skip("FTS5 trigram tokenizer not available")
        content_hash = "stalled-text-delete"
        await meta.touch_blob(content_hash=content_hash)
        await blob.put(content_hash=content_hash, data=b"data")
        await nts.index_text(
            version_id="v-gone", content_hash=content_hash, params_hash=nts.params_hash, text="indexed text"
        )
        events: list[str] = []
        writer: list[asyncio.Task] = []
        original_delete = nts.delete_text_artifacts

        async def writer_touch():
            await asyncio.sleep(1.2)  # past the 1 s fence ttl, while GC is still stalled
            took_over = await meta.touch_blob(content_hash=content_hash)
            events.append(f"writer touched: {took_over}")

        async def stall_past_fence_ttl(*, content_hashes, retired_params_hashes):
            writer.append(asyncio.create_task(writer_touch()))
            await asyncio.sleep(2)
            await original_delete(content_hashes=content_hashes, retired_params_hashes=retired_params_hashes)
            events.append("text deleted")

        monkeypatch.setattr(nts, "delete_text_artifacts", stall_past_fence_ttl)
        gc = GarbageCollector(
            meta,
            blob_store=blob,
            config=VFSConfig(gc_blob_grace_seconds=-1, gc_claim_ttl_seconds=1, audit_log_enabled=False),
        )

        async with no_task_leaks(action="raise"):
            # The stall outlives the sweep lease too, so the sweep stops once the page ends.
            with pytest.raises(RuntimeError, match="lease"):
                await gc.run()
            await writer[0]

        assert events[0] == "text deleted"

    @pytest.mark.asyncio
    async def test_blob_gc_does_not_delete_blob_after_fence_expired(self, make_stores, monkeypatch):
        meta, blob = await make_stores()
        content_hash = "expired-fence"
        await meta.touch_blob(content_hash=content_hash)
        await blob.put(content_hash=content_hash, data=b"data")
        monkeypatch.setattr(meta, "verify_and_renew_reclaim", AsyncMock(return_value=False))
        gc = GarbageCollector(
            meta,
            blob_store=blob,
            config=VFSConfig(gc_blob_grace_seconds=-1, audit_log_enabled=False),
        )

        async with no_task_leaks(action="raise"):
            result = await gc.run()

        assert result.blobs_reclaimed == 0
        assert await blob.exists(content_hash=content_hash)

    @pytest.mark.asyncio
    async def test_blob_gc_row_delete_is_owner_conditional(self, make_stores, monkeypatch):
        meta, blob = await make_stores()
        content_hash = "owner-changed"
        await meta.touch_blob(content_hash=content_hash)
        await blob.put(content_hash=content_hash, data=b"data")
        conditional_delete = AsyncMock(return_value=False)
        monkeypatch.setattr(meta, "delete_blob_row_if_owner", conditional_delete)
        gc = GarbageCollector(
            meta,
            blob_store=blob,
            config=VFSConfig(gc_blob_grace_seconds=-1, audit_log_enabled=False),
        )

        async with no_task_leaks(action="raise"):
            result = await gc.run()

        assert result.blobs_reclaimed == 0
        conditional_delete.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_blob_gc_respects_grace_window(self, make_stores):
        meta, blob = await make_stores()
        content_hash = "recent-orphan"
        await meta.touch_blob(content_hash=content_hash)
        await blob.put(content_hash=content_hash, data=b"data")
        gc = GarbageCollector(
            meta, blob_store=blob, config=VFSConfig(gc_blob_grace_seconds=86400, audit_log_enabled=False)
        )

        async with no_task_leaks(action="raise"):
            result = await gc.run()

        assert result.blobs_reclaimed == 0
        assert await blob.exists(content_hash=content_hash)

    @pytest.mark.asyncio
    async def test_blob_gc_deletes_blob_before_row_and_commit(self, make_stores, monkeypatch):
        meta, blob = await make_stores()
        content_hash = "ordered-delete"
        await meta.touch_blob(content_hash=content_hash)
        await blob.put(content_hash=content_hash, data=b"data")
        calls = []
        original_blob_delete = blob.delete
        original_row_delete = meta.delete_blob_row_if_owner

        async def blob_delete(*, content_hash):
            calls.append("blob")
            await original_blob_delete(content_hash=content_hash)

        async def row_delete(*, content_hash, owner):
            calls.append("row")
            return await original_row_delete(content_hash=content_hash, owner=owner)

        monkeypatch.setattr(blob, "delete", blob_delete)
        monkeypatch.setattr(meta, "delete_blob_row_if_owner", row_delete)
        gc = GarbageCollector(
            meta,
            blob_store=blob,
            config=VFSConfig(gc_blob_grace_seconds=-1, audit_log_enabled=False),
        )

        async with no_task_leaks(action="raise"):
            result = await gc.run()

        assert result.blobs_reclaimed == 1
        assert calls == ["blob", "row"]

    @pytest.mark.asyncio
    async def test_interrupted_sweep_resumes_from_cursor(self, make_stores, monkeypatch):
        meta, blob = await make_stores()
        hashes = ["hash-a", "hash-b", "hash-c"]
        for content_hash in hashes:
            await meta.touch_blob(content_hash=content_hash)
            await blob.put(content_hash=content_hash, data=content_hash.encode())
        config = VFSConfig(
            gc_blob_grace_seconds=-1,
            gc_batch_size=2,
            audit_log_enabled=False,
        )
        original_claim = meta.claim_blob_for_reclaim

        async def interrupt_last(*, content_hash, owner, ttl, grace):
            if content_hash == "hash-c":
                raise RuntimeError("interrupted")
            return await original_claim(content_hash=content_hash, owner=owner, ttl=ttl, grace=grace)

        monkeypatch.setattr(meta, "claim_blob_for_reclaim", interrupt_last)
        gc = GarbageCollector(meta, blob_store=blob, config=config)
        with pytest.raises(RuntimeError, match="interrupted"):
            async with no_task_leaks(action="raise"):
                await gc.run()

        assert await meta.get_gc_cursor(key="gc:*:blobs") == "hash-b"
        monkeypatch.setattr(meta, "claim_blob_for_reclaim", original_claim)

        async with no_task_leaks(action="raise"):
            result = await gc.run()

        assert result.blobs_reclaimed == 1
        assert await meta.get_gc_cursor(key="gc:*:blobs") is None
        assert all([not await blob.exists(content_hash=content_hash) for content_hash in hashes])

    @pytest.mark.asyncio
    async def test_interrupted_version_sweep_resumes_from_cursor(self, make_stores, monkeypatch):
        meta, blob = await make_stores()
        file_metas = {}
        for path in ("/a.py", "/b.py", "/c.py"):
            file_meta = await create_file(meta, ns="ns1", path=path)
            file_metas[path] = file_meta
            for version_number in range(1, 4):
                await meta.put_version(
                    version=make_version(
                        "ns1", file_id=file_meta.id, num=version_number, content_hash=f"{path}-{version_number}"
                    ),
                    expected_version=None if version_number == 1 else version_number - 1,
                )
        gc = GarbageCollector(
            meta,
            blob_store=blob,
            config=VFSConfig(retention_max_recent=1, gc_batch_size=1, audit_log_enabled=False),
        )
        original_delete = meta.delete_versions
        delete_calls = 0

        async def interrupt_second_page(*, version_ids):
            nonlocal delete_calls
            delete_calls += 1
            if delete_calls == 2:
                raise RuntimeError("interrupted")
            return await original_delete(version_ids=version_ids)

        monkeypatch.setattr(meta, "delete_versions", interrupt_second_page)
        with pytest.raises(RuntimeError, match="interrupted"):
            async with no_task_leaks(action="raise"):
                await gc.run("ns1")

        assert await meta.get_gc_cursor(key="gc:ns1:versions") is not None
        monkeypatch.setattr(meta, "delete_versions", original_delete)

        async with no_task_leaks(action="raise"):
            resumed = await gc.run("ns1")

        assert resumed.versions_reclaimed == 2
        assert await meta.get_gc_cursor(key="gc:ns1:versions") is None
        for path in ("/a.py", "/b.py", "/c.py"):
            assert [
                version.version_number
                for version in (await meta.list_versions(file_id=file_metas[path].id, limit=10_000))[0]
            ] == [3, 1]

    @pytest.mark.asyncio
    async def test_delete_versions_batched_under_bind_limit(self):
        versions = [
            make_version("ns", file_id=f"/file-{index}", num=1, content_hash=f"hash-{index}") for index in range(5000)
        ]

        class FakeMetadata:
            def __init__(self):
                self.batch_sizes = []

            async def list_reclaimable_versions(self, *, policy, namespace_id, after, limit):
                if after is not None:
                    return [], None
                return versions, None

            async def delete_versions(self, *, version_ids):
                self.batch_sizes.append(len(version_ids))
                return len(version_ids)

            async def get_gc_cursor(self, *, key):
                return None

            async def set_gc_cursor(self, *, key, cursor):
                return None

        metadata = FakeMetadata()
        gc = GarbageCollector(metadata, blob_store=None, config=VFSConfig(gc_batch_size=1000))

        async with no_task_leaks(action="raise"):
            reclaimed = await gc._version_gc(None)

        assert reclaimed == 5000
        assert metadata.batch_sizes == [1000, 1000, 1000, 1000, 1000]

    @pytest.mark.asyncio
    async def test_gc_creates_audit_event(self, make_stores):
        meta, blob = await make_stores()
        config = VFSConfig(retention_max_recent=50, audit_log_enabled=True)
        gc = GarbageCollector(meta, blob_store=blob, config=config)
        await gc.run()
        rows = await meta._execute_fetchall("SELECT operation FROM audit_events")
        ops = [r[0] for r in rows]
        assert "gc_run" in ops

    @pytest.mark.asyncio
    async def test_gc_run_sets_process_title(self, make_stores, monkeypatch):
        """ProcessIdentification: GarbageCollector.run sets the process title."""
        import setproctitle

        captured: list[str] = []
        monkeypatch.setattr(setproctitle, "setproctitle", lambda t: captured.append(t))
        meta, blob = await make_stores()
        config = VFSConfig(retention_max_recent=50, audit_log_enabled=False)
        gc = GarbageCollector(meta, blob_store=blob, config=config)
        await gc.run()
        assert "ai-vfs: gc" in captured

    @pytest.mark.asyncio
    async def test_audit_log_survives_gc(self, make_stores):
        """AuditLogAppendOnly: GC reclaims versions/blobs but MUST NOT touch audit_events."""
        from datetime import datetime, timezone

        from ulid import ULID

        from vfs.models import AuditEvent

        meta, blob = await make_stores()
        config = VFSConfig(retention_max_recent=1, audit_log_enabled=False)
        seeded = AuditEvent(
            event_id=str(ULID()),
            timestamp=datetime.now(timezone.utc),
            namespace_id="ns1",
            principal_id="p1",
            operation="write",
            path="/a.py",
        )
        await meta.append_audit_event(event=seeded)
        file_meta = await create_file(meta, ns="ns1", path="/a.py")
        for i in range(1, 5):
            v = make_version("ns1", file_id=file_meta.id, num=i, content_hash=f"h{i}")
            ev = None if i == 1 else i - 1
            await meta.put_version(version=v, expected_version=ev)
        await blob.put(content_hash="orphan_hash_xxxxxxxxxxxxxxxxxxxxx", data=b"orphan")

        before = await meta._execute_fetchall("SELECT event_id FROM audit_events")
        before_ids = sorted(r[0] for r in before)
        assert seeded.event_id in before_ids

        gc = GarbageCollector(meta, blob_store=blob, config=config)
        await gc.run("ns1")

        after = await meta._execute_fetchall("SELECT event_id FROM audit_events")
        after_ids = sorted(r[0] for r in after)
        assert seeded.event_id in after_ids
        assert after_ids == before_ids

    @pytest.mark.asyncio
    async def test_gc_run_uses_tier_path_when_retention_tiers_configured(self, make_stores):
        """TierGCWiredToRun: GarbageCollector.run() routes to _tier_version_gc when
        config.retention_tiers is non-empty, and tier reclamation produces the expected count.

        Policy: single tier, max_age=10 years, keep_every=10 years.  All versions created
        "just now" land in window 0 (age≈0 / huge_window = 0).  Window survivor = v1
        (min created_at / version_number tie-breaker).  keep_first_version keeps v1,
        the current version v4 is always kept.  v2 and v3 are reclaimable → 2 reclaimed.
        """
        # 10 years in seconds — all freshly-created versions share window 0.
        _10yr_secs = 86400 * 365 * 10
        meta, blob = await make_stores()
        config = VFSConfig(
            retention_max_recent=50,
            retention_tiers=[{"max_age": _10yr_secs, "keep_every": _10yr_secs}],
            audit_log_enabled=False,
        )
        file_meta = await create_file(meta, ns="ns1", path="/a.py")
        for i in range(1, 5):
            v = make_version("ns1", file_id=file_meta.id, num=i, content_hash=f"h{i}")
            ev = None if i == 1 else i - 1
            await meta.put_version(version=v, expected_version=ev)
        gc = GarbageCollector(meta, blob_store=blob, config=config)
        result = await gc.run("ns1")
        # v1 kept (first + window survivor), v4 kept (current), v2+v3 reclaimed.
        assert result.versions_reclaimed == 2

    @pytest.mark.asyncio
    async def test_version_published_during_tier_sweep_kept(self, make_stores, monkeypatch):
        """VersionGarbageCollection / VersionPublishedDuringSweepKept.

        The sweep reads the file's current version (v1), then a writer publishes v2 in the same
        ``keep_every`` window before the sweep reads the history.  The window's survivor is v1, so
        the tier rule selects v2, which is now current.
        """
        meta, blob = await make_stores()
        config = VFSConfig(
            retention_tiers=[{"max_age": timedelta(hours=1), "keep_every": timedelta(minutes=10)}],
            audit_log_enabled=False,
        )
        file_meta = await create_file(meta, ns="ns1", path="/a.md")
        first = make_version("ns1", file_id=file_meta.id, num=1, content_hash="h1")
        await meta.put_version(
            version=first.model_copy(update={"created_at": first.created_at - timedelta(minutes=5)}),
            expected_version=0,
        )
        published = make_version("ns1", file_id=file_meta.id, num=2, content_hash="h2")
        read_history = meta.iter_versions_for_gc

        async def publish_then_read_history(**kwargs):
            if await meta.get_version(file_id=file_meta.id, version_number=2) is None:
                await meta.put_version(version=published, expected_version=1)
            async for version in read_history(**kwargs):
                yield version

        monkeypatch.setattr(meta, "iter_versions_for_gc", publish_then_read_history)

        result = await GarbageCollector(meta, blob_store=blob, config=config).run("ns1")

        assert result.versions_reclaimed == 0
        assert (await meta.get_file_by_id(file_id=file_meta.id)).current_version_id == published.id
        assert (await meta.get_version(file_id=file_meta.id, version_number=2)).id == published.id

    @pytest.mark.asyncio
    async def test_gc_cross_namespace_blob_preservation(self, make_stores):
        """VersionGarbageCollection / GCPreservesSharedBlobs:
        a content_hash referenced by a version in ns2 SHALL NOT be deleted when GC runs on ns1.
        """
        meta, blob = await make_stores()
        config = VFSConfig(retention_max_recent=1, audit_log_enabled=False)
        shared_hash = "shared_hash_xxxxxxxxxxxxxxxxxxxxxxxx"
        await blob.put(content_hash=shared_hash, data=b"shared content")
        # ns1: 3 versions of /a.py with the shared content; older ones become reclaimable.
        file_a = await create_file(meta, ns="ns1", path="/a.py")
        for i in range(1, 4):
            v = make_version("ns1", file_id=file_a.id, num=i, content_hash=shared_hash)
            ev = None if i == 1 else i - 1
            await meta.put_version(version=v, expected_version=ev)
        # ns2: a single version pointing at the same hash — this reference must keep the blob alive.
        file_b = await create_file(meta, ns="ns2", path="/b.py")
        v_other = make_version("ns2", file_id=file_b.id, num=1, content_hash=shared_hash)
        await meta.put_version(version=v_other, expected_version=None)

        gc = GarbageCollector(meta, blob_store=blob, config=config)
        result = await gc.run("ns1")
        # Some ns1 versions reclaimed, but blob retained because ns2 still references it.
        assert result.versions_reclaimed >= 1
        assert await blob.exists(content_hash=shared_hash), "shared blob deleted despite cross-namespace ref"


# ---------------------------------------------------------------------------
# TierBasedRetention — pure evaluate_tier_retention unit tests
# ---------------------------------------------------------------------------


def _tier_version(
    ns: str,
    *,
    file_id: str,
    num: int,
    created_at: datetime,
    content_hash: str = "h",
) -> VersionMeta:
    """Build a VersionMeta with a specific created_at for tier tests."""
    from ulid import ULID

    return VersionMeta(
        id=str(ULID()),
        file_id=file_id,
        namespace_id=ns,
        version_number=num,
        content_hash=f"{content_hash}{num}",
        size=4,
        created_at=created_at,
        created_by="p1",
    )


class TestTierEvaluator:
    """Unit tests for evaluate_tier_retention — no store required."""

    def test_hourly_tier_keeps_one_per_hour(self):
        """HourlyTierKeepsOnePerHour: 60 versions over 6 hours with (24h, 1h) tier.

        Expected retained: 6 hourly window survivors (the oldest per window) + the
        current version (newest in its window, not a survivor) = 7 total.
        """
        from datetime import timedelta, timezone

        from vfs.gc import evaluate_tier_retention
        from vfs.models import RetentionPolicy, RetentionTier

        now = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        # 10 versions per hourly window, with version_number 1 being oldest.
        # Constructed so all 10 versions in each window have ages strictly within
        # [window*3600, (window+1)*3600) seconds — avoiding the boundary edge case
        # where age == N*3600 would push a version into the next window.
        #
        # Window 5 (age 5h–5h59m): versions 1–10  (v1 = oldest overall = keep_first)
        # Window 4 (age 4h–4h59m): versions 11–20
        # ...
        # Window 0 (age 0–59m):    versions 51–60  (v60 = newest = current)
        versions = []
        version_num = 1
        for window_idx in range(5, -1, -1):  # oldest windows first so v1 is in window 5
            for k in range(9, -1, -1):  # oldest-within-window first so v1 is the window-5 survivor
                # Age is strictly inside the window: window*3600 + k*300 + 60 seconds.
                age_secs = window_idx * 3600 + k * 300 + 60
                created = now - timedelta(seconds=age_secs)
                versions.append(_tier_version("ns", file_id="/f", num=version_num, created_at=created))
                version_num += 1

        policy = RetentionPolicy(
            max_recent_versions=0,
            tiers=[RetentionTier(max_age=timedelta(hours=24), keep_every=timedelta(hours=1))],
            keep_first_version=True,
        )
        current_version_id = max(versions, key=lambda v: v.version_number).id

        reclaimable = evaluate_tier_retention(versions, policy=policy, now=now, current_version_id=current_version_id)
        retained = {v.id for v in versions} - reclaimable

        assert len(retained) == 7, f"expected 7 retained, got {len(retained)}"
        assert current_version_id in retained
        first_id = min(versions, key=lambda v: (v.created_at, v.version_number)).id
        assert first_id in retained

    def test_tiers_cascade_newest_first(self):
        """TiersCascadeNewestFirst: each band keeps exactly its rule's survivors.

        Each sampled band holds two versions in one window (the older survives) and one
        version alone in another window; two versions lie past the last tier, where only
        the first version survives.
        """
        from datetime import timedelta, timezone

        from vfs.gc import evaluate_tier_retention
        from vfs.models import RetentionPolicy, RetentionTier

        now = datetime(2026, 3, 1, 0, 0, 0, tzinfo=timezone.utc)
        policy = RetentionPolicy(
            max_recent_versions=0,
            tiers=[
                RetentionTier(max_age=timedelta(hours=24), keep_every=None),
                RetentionTier(max_age=timedelta(days=7), keep_every=timedelta(hours=1)),
                RetentionTier(max_age=timedelta(days=30), keep_every=timedelta(days=1)),
                RetentionTier(max_age=timedelta(days=365), keep_every=timedelta(weeks=1)),
            ],
            keep_first_version=True,
        )
        ages = {
            "past-last-tier-first": timedelta(days=500),
            "past-last-tier": timedelta(days=400),
            "weekly-alone": timedelta(weeks=40, days=2),
            "weekly-older": timedelta(weeks=6, days=5),
            "weekly-newer": timedelta(weeks=6, days=1),
            "daily-alone": timedelta(days=20, hours=5),
            "daily-older": timedelta(days=10, hours=20),
            "daily-newer": timedelta(days=10, hours=2),
            "hourly-alone": timedelta(hours=50, minutes=30),
            "hourly-older": timedelta(hours=30, minutes=40),
            "hourly-newer": timedelta(hours=30, minutes=10),
            "recent-older": timedelta(hours=2),
            "recent-current": timedelta(hours=1),
        }
        versions = {
            label: _tier_version("ns", file_id="/f", num=number, created_at=now - age)
            for number, (label, age) in enumerate(ages.items(), start=1)
        }
        current_version_id = versions["recent-current"].id

        reclaimable = evaluate_tier_retention(
            list(versions.values()), policy=policy, now=now, current_version_id=current_version_id
        )

        assert {label for label, version in versions.items() if version.id in reclaimable} == {
            "past-last-tier",
            "weekly-newer",
            "daily-newer",
            "hourly-newer",
        }

    def test_first_within_window_is_deterministic(self):
        """FirstWithinWindowIsDeterministic: survivor is min(created_at) regardless of input order."""
        from datetime import timedelta, timezone

        from vfs.gc import evaluate_tier_retention
        from vfs.models import RetentionPolicy, RetentionTier

        now = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        # Three versions in the same hourly window (ages 2h10m, 2h20m, 2h30m).
        v12 = _tier_version("ns", file_id="/f", num=12, created_at=now - timedelta(hours=2, minutes=30))
        v13 = _tier_version("ns", file_id="/f", num=13, created_at=now - timedelta(hours=2, minutes=20))
        v14 = _tier_version("ns", file_id="/f", num=14, created_at=now - timedelta(hours=2, minutes=10))

        policy = RetentionPolicy(
            max_recent_versions=0,
            tiers=[RetentionTier(max_age=timedelta(hours=24), keep_every=timedelta(hours=1))],
            keep_first_version=False,
        )

        # In canonical order (oldest first):
        reclaimable_fwd = evaluate_tier_retention([v12, v13, v14], policy=policy, now=now, current_version_id=None)
        # In reverse order:
        reclaimable_rev = evaluate_tier_retention([v14, v13, v12], policy=policy, now=now, current_version_id=None)
        # In shuffled order:
        reclaimable_shuf = evaluate_tier_retention([v13, v14, v12], policy=policy, now=now, current_version_id=None)

        assert v12.id not in reclaimable_fwd
        assert v12.id not in reclaimable_rev
        assert v12.id not in reclaimable_shuf
        assert v13.id in reclaimable_fwd and v14.id in reclaimable_fwd
        assert reclaimable_fwd == reclaimable_rev == reclaimable_shuf

    @pytest.mark.asyncio
    async def test_iter_versions_for_gc_sqlite(self, tmp_path):
        """TierBasedRetention: SQLite iter_versions_for_gc takes every argument by name and returns non-tombstone versions
        ordered by created_at, version_number."""
        from datetime import timedelta, timezone

        from vfs.stores.sqlite_metadata import SQLiteMetadataStore

        store = SQLiteMetadataStore(":memory:")
        await store.initialize()
        file_meta = await create_file(store, ns="ns", path="/f.py")

        now = datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        # Insert 3 versions with explicit created_at values (out of sequence to prove ordering).
        v2 = _tier_version("ns", file_id=file_meta.id, num=2, created_at=now - timedelta(hours=1))
        v1 = _tier_version("ns", file_id=file_meta.id, num=1, created_at=now - timedelta(hours=2))
        v3 = _tier_version("ns", file_id=file_meta.id, num=3, created_at=now - timedelta(minutes=30))

        await store.put_version(version=v1, expected_version=None)
        await store.put_version(version=v2, expected_version=1)
        await store.put_version(version=v3, expected_version=2)

        with pytest.raises(TypeError):
            store.iter_versions_for_gc("ns", file_id=file_meta.id)
        collected = [v async for v in store.iter_versions_for_gc(namespace_id="ns", file_id=file_meta.id)]
        assert [v.version_number for v in collected] == [1, 2, 3]

        await store.close()

    @pytest.mark.asyncio
    async def test_iter_versions_for_gc_skips_tombstones(self, vfs_instance):
        """TierBasedRetention: the GC enumerator yields a deleted file's content versions, not its tombstone."""
        ns, _, agent = await admin_and_agent(
            vfs_instance,
            operations={"read", "write", "delete"},
            namespace_name="gc-tombstone",
            admin_name="gc-tombstone-admin",
            agent_name="gc-tombstone-agent",
        )
        await vfs_instance.write("/f.py", namespace_id=ns.id, data=b"v1", principal_id=agent.id)
        await vfs_instance.write("/f.py", namespace_id=ns.id, data=b"v2", principal_id=agent.id)
        await vfs_instance.delete("/f.py", namespace_id=ns.id, principal_id=agent.id)
        file_meta = await vfs_instance._meta.get_file(namespace_id=ns.id, path="/f.py")

        collected = [
            v async for v in vfs_instance._meta.iter_versions_for_gc(namespace_id=ns.id, file_id=file_meta.id)
        ]

        assert [(v.version_number, v.is_tombstone) for v in collected] == [(1, False), (2, False)]

    @pytest.mark.asyncio
    async def test_iter_versions_for_gc_reads_history_in_bounded_pages(self, make_stores, monkeypatch):
        """Each statement reads at most one page, and the pages together yield the ordered history.

        Two versions share a ``created_at`` so the keyset must break ties on ``version_number``.
        """
        from datetime import timezone

        import sqlalchemy as sa

        from vfs.stores import sql_metadata

        meta, _blob = await make_stores()
        file_meta = await create_file(meta, ns="ns", path="/f.py")
        base = datetime(2024, 1, 1, tzinfo=timezone.utc)
        created = [base + timedelta(hours=hour) for hour in (0, 1, 1, 2, 3)]
        for number, created_at in enumerate(created, start=1):
            await meta.put_version(
                version=_tier_version("ns", file_id=file_meta.id, num=number, created_at=created_at),
                expected_version=None if number == 1 else number - 1,
            )
        monkeypatch.setattr(sql_metadata, "DEFAULT_PAGE_SIZE", 2)
        statements: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT") and "FROM versions" in statement:
                statements.append(statement)

        sa.event.listen(meta._engine.sync_engine, "before_cursor_execute", record)
        collected = [
            version.version_number
            async for version in meta.iter_versions_for_gc(namespace_id="ns", file_id=file_meta.id)
        ]
        sa.event.remove(meta._engine.sync_engine, "before_cursor_execute", record)

        assert collected == [1, 2, 3, 4, 5]
        assert len(statements) == 3
        assert all("LIMIT" in statement for statement in statements)

    @pytest.mark.asyncio
    async def test_tier_gc_sqlite_reclamation(self, make_stores):
        """SQLite _tier_version_gc deletes the expected versions for a fixed policy (SQLite leg of ReclamationIdenticalAcrossAdapters)."""
        from datetime import timedelta, timezone

        from vfs.gc import GarbageCollector, evaluate_tier_retention
        from vfs.models import RetentionPolicy, RetentionTier

        meta, blob = await make_stores()
        config = VFSConfig(retention_max_recent=50, audit_log_enabled=False)
        gc = GarbageCollector(meta, blob_store=blob, config=config)
        file_meta = await create_file(meta, ns="ns", path="/f.py")

        now = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        # 10 versions: 2 per hour over 5 hours.
        versions = []
        for hour in range(4, -1, -1):
            for minute in (0, 30):
                version_num = (4 - hour) * 2 + (1 if minute == 0 else 2)
                created = now - timedelta(hours=hour + 1) + timedelta(minutes=minute)
                versions.append(_tier_version("ns", file_id=file_meta.id, num=version_num, created_at=created))

        for i, v in enumerate(sorted(versions, key=lambda v: v.version_number)):
            ev = None if i == 0 else i
            await meta.put_version(version=v, expected_version=ev)

        policy = RetentionPolicy(
            max_recent_versions=0,
            tiers=[RetentionTier(max_age=timedelta(hours=24), keep_every=timedelta(hours=1))],
            keep_first_version=True,
        )

        all_versions = sorted(versions, key=lambda v: (v.created_at, v.version_number))
        current_version_id = max(versions, key=lambda v: v.version_number).id
        expected_reclaimable = evaluate_tier_retention(
            all_versions, policy=policy, now=now, current_version_id=current_version_id
        )

        reclaimed_count = await gc._tier_version_gc("ns", policy=policy, now=now)

        assert reclaimed_count == len(expected_reclaimable)
        remaining = (await meta.list_versions(file_id=file_meta.id, limit=50))[0]
        remaining_ids = {v.id for v in remaining}
        expected_retained = {v.id for v in versions} - expected_reclaimable
        assert remaining_ids == expected_retained

    @staticmethod
    async def _hourly_history(meta, *, now):
        """One file with 10 versions, two per hour over five hours, and its tier policy."""
        from vfs.models import RetentionPolicy, RetentionTier

        file_meta = await create_file(meta, ns="ns", path="/f.py")
        versions = []
        for hour in range(4, -1, -1):
            for minute in (0, 30):
                number = (4 - hour) * 2 + (1 if minute == 0 else 2)
                versions.append(
                    _tier_version(
                        "ns",
                        file_id=file_meta.id,
                        num=number,
                        created_at=now - timedelta(hours=hour + 1, minutes=-minute),
                    )
                )
        for index, version in enumerate(sorted(versions, key=lambda v: v.version_number)):
            await meta.put_version(version=version, expected_version=None if index == 0 else index)
        policy = RetentionPolicy(
            max_recent_versions=0,
            tiers=[RetentionTier(max_age=timedelta(hours=24), keep_every=timedelta(hours=1))],
        )
        return file_meta, versions, policy

    @pytest.mark.asyncio
    async def test_tier_gc_checkpoints_every_batch_of_versions_read_within_one_file(self, make_stores, monkeypatch):
        """VersionGarbageCollection: a unit reads at most ``gc_batch_size`` versions of one
        file's history before it deletes and records its position, whatever the history length."""
        from datetime import timezone

        meta, blob = await make_stores()
        now = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        file_meta, versions, policy = await self._hourly_history(meta, now=now)
        read_since_checkpoint = 0
        largest_unit = 0
        original_iter = meta.iter_versions_for_gc
        original_set_cursor = meta.set_gc_cursor

        async def counting_iter(*args, **kwargs):
            nonlocal read_since_checkpoint
            async for version in original_iter(*args, **kwargs):
                read_since_checkpoint += 1
                yield version

        async def recording_set_cursor(*, key, cursor):
            nonlocal read_since_checkpoint, largest_unit
            largest_unit = max(largest_unit, read_since_checkpoint)
            read_since_checkpoint = 0
            await original_set_cursor(key=key, cursor=cursor)

        monkeypatch.setattr(meta, "iter_versions_for_gc", counting_iter)
        monkeypatch.setattr(meta, "set_gc_cursor", recording_set_cursor)
        gc = GarbageCollector(meta, blob_store=blob, config=VFSConfig(gc_batch_size=3, audit_log_enabled=False))

        reclaimed = await gc._tier_version_gc("ns", policy=policy, now=now)

        assert largest_unit <= 3
        current_id = max(versions, key=lambda v: v.version_number).id
        expected = {v.id for v in versions} - evaluate_tier_retention(
            versions, policy=policy, now=now, current_version_id=current_id
        )
        assert {v.id for v in (await meta.list_versions(file_id=file_meta.id, limit=50))[0]} == expected
        assert reclaimed == len(versions) - len(expected)

    @pytest.mark.asyncio
    async def test_interrupted_tier_gc_resumes_inside_the_file_and_never_over_reclaims(self, make_stores, monkeypatch):
        from datetime import timezone

        meta, blob = await make_stores()
        now = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        file_meta, versions, policy = await self._hourly_history(meta, now=now)
        original_delete = meta.delete_versions
        deletes = 0

        async def fail_second_delete(*, version_ids):
            nonlocal deletes
            deletes += 1
            if deletes == 2:
                raise RuntimeError("interrupted")
            return await original_delete(version_ids=version_ids)

        monkeypatch.setattr(meta, "delete_versions", fail_second_delete)
        config = VFSConfig(gc_batch_size=3, audit_log_enabled=False)
        with pytest.raises(RuntimeError, match="interrupted"):
            await GarbageCollector(meta, blob_store=blob, config=config)._tier_version_gc("ns", policy=policy, now=now)
        monkeypatch.setattr(meta, "delete_versions", original_delete)
        read_on_resume = 0
        original_iter = meta.iter_versions_for_gc

        async def counting_iter(*args, **kwargs):
            nonlocal read_on_resume
            async for version in original_iter(*args, **kwargs):
                read_on_resume += 1
                yield version

        monkeypatch.setattr(meta, "iter_versions_for_gc", counting_iter)

        await GarbageCollector(meta, blob_store=blob, config=config)._tier_version_gc("ns", policy=policy, now=now)

        current_id = max(versions, key=lambda v: v.version_number).id
        expected = {v.id for v in versions} - evaluate_tier_retention(
            versions, policy=policy, now=now, current_version_id=current_id
        )
        remaining = {v.id for v in (await meta.list_versions(file_id=file_meta.id, limit=50))[0]}
        assert expected <= remaining
        # The first unit (3 versions) completed before the failed delete; the resume reads only what follows it.
        assert read_on_resume == len(versions) - 3


@pytest.mark.asyncio
async def test_hash_registered_and_held_before_bytes_stored(vfs_no_audit, monkeypatch):
    """HashRegisteredBeforeBytesStored: when the blob store receives new bytes, the hash is already registered
    and held by the write, so GC would not reclaim it although no version references it yet."""
    vfs = vfs_no_audit
    ns, _, agent = await admin_and_agent(vfs, operations={"read", "write"}, namespace_name="registry-order")
    grace = timedelta(seconds=vfs._config.gc_blob_grace_seconds)
    seen: list[tuple[bool, bool]] = []
    original_put = vfs._blob.put

    async def put(*, content_hash, data):
        registered = content_hash in await vfs._meta.list_registered_blob_hashes()
        reclaimable = await vfs._meta.list_reclaimable_blobs(grace=grace, after=None, limit=1000)
        seen.append((registered, content_hash not in reclaimable))
        return await original_put(content_hash=content_hash, data=data)

    monkeypatch.setattr(vfs._blob, "put", put)
    await vfs.write("/new.txt", namespace_id=ns.id, data=b"new content", principal_id=agent.id)

    assert seen == [(True, True)]
