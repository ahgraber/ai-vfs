"""``stat`` reports the current size, and ``stat_many`` batches it (file-operations ``StatReportsCurrentSize``, ``BatchedStat``)."""

from __future__ import annotations

import pytest
import pytest_asyncio
from tests.store_probes import count_blob_reads, record_store_calls
from tests.vfs_world import admin_and_reader, displace_secret, secret_reader_and_outsider, self_admin

from vfs.config import VFSConfig
from vfs.models import FileMeta
from vfs.vfs import VFS


async def _owner(vfs: VFS):
    return await self_admin(
        vfs, operations={"read", "write", "delete"}, admin_name="stat-admin", namespace_name="stat-ns"
    )


@pytest.mark.asyncio
async def test_stat_reports_live_file_size(vfs_no_audit, monkeypatch):
    """StatReportsLiveFileSize: ``size`` is the current version's byte count; the rest is the file record."""
    namespace, principal = await _owner(vfs_no_audit)
    await vfs_no_audit.write("/a.md", namespace_id=namespace.id, data=b"x" * 1234, principal_id=principal.id)
    record = await vfs_no_audit._meta.get_file(namespace_id=namespace.id, path="/a.md")
    blob_reads = count_blob_reads(vfs_no_audit, monkeypatch=monkeypatch)

    result = await vfs_no_audit.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)

    assert result.size == 1234
    assert result.model_dump(exclude={"size"}) == record.model_dump()
    assert blob_reads == []


@pytest.mark.asyncio
async def test_stat_size_follows_current_version(vfs_no_audit):
    """StatSizeFollowsCurrentVersion: ``size`` follows a new version and a rollback."""
    namespace, principal = await _owner(vfs_no_audit)
    await vfs_no_audit.write("/a.md", namespace_id=namespace.id, data=b"x" * 1234, principal_id=principal.id)
    await vfs_no_audit.write("/a.md", namespace_id=namespace.id, data=b"y" * 10, principal_id=principal.id)
    after_write = await vfs_no_audit.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)
    await vfs_no_audit.rollback("/a.md", namespace_id=namespace.id, target_version=1, principal_id=principal.id)
    after_rollback = await vfs_no_audit.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)

    assert (after_write.size, after_rollback.size) == (10, 1234)


@pytest.mark.asyncio
async def test_stat_size_unchanged_by_move(vfs_no_audit):
    """StatSizeUnchangedByMove: a move keeps the current version, so ``size`` stays."""
    namespace, principal = await _owner(vfs_no_audit)
    await vfs_no_audit.write("/a.md", namespace_id=namespace.id, data=b"x" * 1234, principal_id=principal.id)
    await vfs_no_audit.move(namespace_id=namespace.id, src="/a.md", dst="/b.md", principal_id=principal.id)

    assert (await vfs_no_audit.stat("/b.md", namespace_id=namespace.id, principal_id=principal.id)).size == 1234


@pytest.mark.asyncio
async def test_stat_tombstoned_file_size_zero(vfs_no_audit):
    """StatTombstonedFileSizeZero: a deleted file's current version is its tombstone, of size 0."""
    namespace, principal = await _owner(vfs_no_audit)
    await vfs_no_audit.write("/a.md", namespace_id=namespace.id, data=b"x" * 1234, principal_id=principal.id)
    await vfs_no_audit.delete("/a.md", namespace_id=namespace.id, principal_id=principal.id)

    result = await vfs_no_audit.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)

    assert (result.is_deleted, result.size) == (True, 0)


@pytest.mark.asyncio
async def test_stat_result_is_a_file_record(vfs_no_audit):
    """StatResultIsAFileRecord: a caller typed for ``FileMeta`` accepts the result unchanged."""
    namespace, principal = await _owner(vfs_no_audit)
    await vfs_no_audit.write("/a.md", namespace_id=namespace.id, data=b"abc", principal_id=principal.id)

    def path_of(record: FileMeta) -> str:
        return record.path

    result = await vfs_no_audit.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)

    assert isinstance(result, FileMeta)
    assert path_of(result) == "/a.md"


@pytest.mark.asyncio
async def test_batched_stat_matches_stat(vfs_no_audit, monkeypatch):
    """BatchedStatMatchesStat: each entry equals ``stat`` for its path, with no blob read."""
    namespace, principal = await _owner(vfs_no_audit)
    paths = ["/a.md", "/b.md", "/sub/c.md"]
    for index, path in enumerate(paths):
        await vfs_no_audit.write(path, namespace_id=namespace.id, data=b"x" * (index + 1), principal_id=principal.id)
    expected = {
        path: await vfs_no_audit.stat(path, namespace_id=namespace.id, principal_id=principal.id) for path in paths
    }
    blob_reads = count_blob_reads(vfs_no_audit, monkeypatch=monkeypatch)

    result = await vfs_no_audit.stat_many(paths, namespace_id=namespace.id, principal_id=principal.id)

    assert result == expected
    assert blob_reads == []


async def _reader_with_secret(vfs: VFS, *, secret_exists: bool):
    namespace, admin, reader = await admin_and_reader(
        vfs,
        grants={"/": {"read"}, "/secret/": set()},
        namespace_name=f"omit-{secret_exists}",
        admin_name=f"admin-{secret_exists}",
        reader_name=f"reader-{secret_exists}",
    )
    await vfs.write("/a.md", namespace_id=namespace.id, data=b"visible", principal_id=admin.id)
    if secret_exists:
        await vfs.write("/secret/b.md", namespace_id=namespace.id, data=b"hidden", principal_id=admin.id)
    return namespace, reader


@pytest.mark.asyncio
async def test_batched_stat_omits_hidden_and_missing(vfs_no_audit):
    """BatchedStatOmitsHiddenAndMissing: a hidden path and a missing one are absent alike; the call succeeds."""
    requested = ["/a.md", "/secret/b.md", "/missing.md"]
    results = {}
    for secret_exists in (True, False):
        namespace, reader = await _reader_with_secret(vfs_no_audit, secret_exists=secret_exists)
        mapping = await vfs_no_audit.stat_many(requested, namespace_id=namespace.id, principal_id=reader.id)
        results[secret_exists] = {path: stat.size for path, stat in mapping.items()}

    assert results[True] == {"/a.md": 7}
    assert results[True] == results[False]


@pytest.mark.asyncio
async def test_batched_stat_includes_tombstoned_file(vfs_no_audit):
    """BatchedStatIncludesTombstonedFile: a deleted file appears as ``stat`` reports it."""
    namespace, principal = await _owner(vfs_no_audit)
    await vfs_no_audit.write("/a.md", namespace_id=namespace.id, data=b"live", principal_id=principal.id)
    await vfs_no_audit.write("/gone.md", namespace_id=namespace.id, data=b"soon gone", principal_id=principal.id)
    await vfs_no_audit.delete("/gone.md", namespace_id=namespace.id, principal_id=principal.id)

    result = await vfs_no_audit.stat_many(["/a.md", "/gone.md"], namespace_id=namespace.id, principal_id=principal.id)

    assert set(result) == {"/a.md", "/gone.md"}
    assert (result["/gone.md"].is_deleted, result["/gone.md"].size) == (True, 0)
    assert result["/gone.md"] == await vfs_no_audit.stat(
        "/gone.md", namespace_id=namespace.id, principal_id=principal.id
    )


@pytest.mark.asyncio
async def test_batched_stat_decides_trash_entries_by_former_path(vfs_no_audit):
    """BatchedStat: a trash entry is governed by its former path, exactly as ``stat`` decides it."""
    namespace, admin = await self_admin(
        vfs_no_audit,
        operations={"admin", "read", "write", "delete"},
        admin_name="trash-admin",
        namespace_name="trash-ns",
    )
    trash_path = await displace_secret(vfs_no_audit, namespace=namespace, admin=admin)
    former_path_reader, outsider = await secret_reader_and_outsider(vfs_no_audit, namespace=namespace, admin=admin)

    readable = await vfs_no_audit.stat_many(
        [trash_path], namespace_id=namespace.id, principal_id=former_path_reader.id
    )
    hidden = await vfs_no_audit.stat_many([trash_path], namespace_id=namespace.id, principal_id=outsider.id)

    assert readable == {
        trash_path: await vfs_no_audit.stat(trash_path, namespace_id=namespace.id, principal_id=former_path_reader.id)
    }
    assert hidden == {}


@pytest_asyncio.fixture
async def page_max_100_vfs(tmp_path):
    """A SQLite VFS whose ``page_max`` is 100."""
    vfs = VFS(
        VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path / 'meta.db'}",
            blob_store_uri=f"file:///{tmp_path / 'blobs'}/",
            otel_enabled=False,
            page_max=100,
        )
    )
    await vfs.initialize()
    yield vfs
    await vfs.close()


@pytest.mark.asyncio
async def test_batched_stat_too_many_paths_refused(page_max_100_vfs, monkeypatch):
    """BatchedStatTooManyPathsRefused: more than ``page_max`` paths fail before any store call."""
    namespace, principal = await _owner(page_max_100_vfs)
    calls = record_store_calls(page_max_100_vfs, monkeypatch=monkeypatch)

    with pytest.raises(ValueError, match="100"):
        await page_max_100_vfs.stat_many(
            [f"/f{i}.md" for i in range(101)], namespace_id=namespace.id, principal_id=principal.id
        )

    assert calls == []


@pytest.mark.asyncio
async def test_batched_stat_accepts_page_max_paths(page_max_100_vfs):
    """BatchedStat: exactly ``page_max`` paths are accepted; none exists, so the mapping is empty."""
    namespace, principal = await _owner(page_max_100_vfs)

    result = await page_max_100_vfs.stat_many(
        [f"/f{i}.md" for i in range(100)], namespace_id=namespace.id, principal_id=principal.id
    )

    assert result == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("batched", [False, True], ids=["stat", "stat_many"])
async def test_stat_pairs_the_record_with_its_own_current_version(vfs_no_audit, monkeypatch, batched):
    """StatReportsCurrentSize: a write between reading the record and its version does not mix the two."""
    namespace, principal = await _owner(vfs_no_audit)
    await vfs_no_audit.write("/a.md", namespace_id=namespace.id, data=b"x" * 1234, principal_id=principal.id)
    original = vfs_no_audit._meta.get_current_versions
    raced = False

    async def write_first(*args, **kwargs):
        nonlocal raced
        if not raced:
            raced = True
            await vfs_no_audit.write("/a.md", namespace_id=namespace.id, data=b"y" * 10, principal_id=principal.id)
        return await original(*args, **kwargs)

    monkeypatch.setattr(vfs_no_audit._meta, "get_current_versions", write_first)

    if batched:
        result = (await vfs_no_audit.stat_many(["/a.md"], namespace_id=namespace.id, principal_id=principal.id))[
            "/a.md"
        ]
    else:
        result = await vfs_no_audit.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)

    assert raced
    assert (result.current_version_number, result.size) == (2, 10)


@pytest.mark.asyncio
async def test_batched_stat_adds_at_most_one_store_call_per_path(vfs_no_audit, monkeypatch):
    """BatchedStat: each added path costs at most one store call, and no path gets its own permission check."""
    namespace, principal = await _owner(vfs_no_audit)
    paths = [f"/f{i:02}.md" for i in range(30)]
    for path in paths:
        await vfs_no_audit.write(path, namespace_id=namespace.id, data=b"x", principal_id=principal.id)
    calls = record_store_calls(vfs_no_audit, monkeypatch=monkeypatch)

    await vfs_no_audit.stat_many(paths[:3], namespace_id=namespace.id, principal_id=principal.id)
    few = [name for name, _inside in calls]
    calls.clear()
    await vfs_no_audit.stat_many(paths, namespace_id=namespace.id, principal_id=principal.id)
    many = [name for name, _inside in calls]

    assert len(many) - len(few) <= len(paths) - 3
    assert "metadata.check_permission" not in few + many


@pytest.mark.asyncio
async def test_batched_stat_refuses_a_non_canonical_path(vfs_no_audit, monkeypatch):
    """BatchedStat: a non-canonical path raises ``ValueError`` before any store call."""
    namespace, principal = await _owner(vfs_no_audit)
    calls = record_store_calls(vfs_no_audit, monkeypatch=monkeypatch)

    with pytest.raises(ValueError, match="canonical"):
        await vfs_no_audit.stat_many(["/a.md", "/a/../b.md"], namespace_id=namespace.id, principal_id=principal.id)

    assert calls == []


@pytest.mark.asyncio
async def test_batched_stat_collapses_duplicate_paths(vfs_no_audit):
    """BatchedStat: a path requested twice is one entry, equal to ``stat``."""
    namespace, principal = await _owner(vfs_no_audit)
    await vfs_no_audit.write("/a.md", namespace_id=namespace.id, data=b"abc", principal_id=principal.id)

    result = await vfs_no_audit.stat_many(["/a.md", "/a.md"], namespace_id=namespace.id, principal_id=principal.id)

    assert result == {"/a.md": await vfs_no_audit.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)}


@pytest.mark.asyncio
async def test_stat_of_a_file_that_keeps_changing_raises_conflict(vfs_no_audit, monkeypatch):
    """StatReportsCurrentSize: a file rewritten between every record read and version read raises
    ``ConflictError`` after more than one attempt, rather than mixing a record with another version."""
    from vfs.errors import ConflictError

    namespace, principal = await _owner(vfs_no_audit)
    await vfs_no_audit.write("/a.md", namespace_id=namespace.id, data=b"0", principal_id=principal.id)
    original = vfs_no_audit._meta.get_current_versions
    reads = 0

    async def write_every_time(*args, **kwargs):
        nonlocal reads
        reads += 1
        await vfs_no_audit.write(
            "/a.md", namespace_id=namespace.id, data=str(reads).encode(), principal_id=principal.id
        )
        return await original(*args, **kwargs)

    monkeypatch.setattr(vfs_no_audit._meta, "get_current_versions", write_every_time)

    with pytest.raises(ConflictError, match="/a.md"):
        await vfs_no_audit.stat("/a.md", namespace_id=namespace.id, principal_id=principal.id)

    assert reads > 1
