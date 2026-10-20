"""Versioning ``SearchMetaReindex``: whole-segment scopes, shared progress across slash forms, and artifact status."""

from __future__ import annotations

import pytest
from tests.store_probes import count_blob_reads, set_search_meta
from tests.vfs_world import admin_and_agent

from vfs.models import SearchArtifact, SearchType
from vfs.paging import DEFAULT_PAGE_SIZE
from vfs.vfs import VFS


async def _current(vfs: VFS, *, namespace_id: str, path: str):
    file = await vfs._meta.get_file(namespace_id=namespace_id, path=path)
    return await vfs._meta.get_version(file_id=file.id)


async def _clear(vfs: VFS, *, namespace_id: str, path: str) -> None:
    version = await _current(vfs, namespace_id=namespace_id, path=path)
    await set_search_meta(vfs._meta, version_id=version.id, search_meta={})


@pytest.mark.asyncio
async def test_reindex_scope_matches_whole_segments(vfs_nts):
    """ReindexScopeMatchesWholeSegments: scope ``/src`` indexes ``/src/a.py`` and leaves ``/src2/b.py``."""
    ns, _, agent = await admin_and_agent(vfs_nts, operations={"read", "write"})
    for path in ("/src/a.py", "/src2/b.py"):
        await vfs_nts.write(path, namespace_id=ns.id, data=b"text", principal_id=agent.id)
        await _clear(vfs_nts, namespace_id=ns.id, path=path)
    provider_key = vfs_nts._meta.native_text_search().provider_key

    assert await vfs_nts.reindex(ns.id, scope="/src") == 1

    assert provider_key in (await _current(vfs_nts, namespace_id=ns.id, path="/src/a.py")).search_meta
    assert provider_key not in (await _current(vfs_nts, namespace_id=ns.id, path="/src2/b.py")).search_meta


@pytest.mark.asyncio
async def test_reindex_scope_slash_forms_share_progress(vfs_nts, monkeypatch):
    """ReindexScopeSlashFormsShareProgress: a run interrupted under ``/files/`` resumes under ``/files``."""
    ns, _, agent = await admin_and_agent(vfs_nts, operations={"read", "write"})
    for index in range(DEFAULT_PAGE_SIZE + 1):
        path = f"/files/{index:03}.txt"
        await vfs_nts.write(path, namespace_id=ns.id, data=f"content-{index}".encode(), principal_id=agent.id)
        await _clear(vfs_nts, namespace_id=ns.id, path=path)
    blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)
    original_list = vfs_nts._meta.list_files_for_reindex
    calls = 0

    finished_page: list[str] = []

    async def interrupt_second_page(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("interrupted")
        files = await original_list(**kwargs)
        finished_page.append(files[-1].id)
        return files

    monkeypatch.setattr(vfs_nts._meta, "list_files_for_reindex", interrupt_second_page)
    with pytest.raises(RuntimeError, match="interrupted"):
        await vfs_nts.reindex(ns.id, scope="/files/")
    resumed_from: list[str | None] = []

    async def record_position(**kwargs):
        resumed_from.append(kwargs["after"])
        return await original_list(**kwargs)

    monkeypatch.setattr(vfs_nts._meta, "list_files_for_reindex", record_position)

    assert await vfs_nts.reindex(ns.id, scope="/files") == 1
    assert resumed_from[0] == finished_page[0], "the run under /files did not resume after the finished page"
    assert len(blob_reads) == DEFAULT_PAGE_SIZE + 1


@pytest.mark.asyncio
async def test_reindex_skips_unsupported_content(vfs_nts, monkeypatch):
    """ReindexSkipsUnsupportedContent: content already recorded as undecodable is not read or rewritten."""
    ns, _, agent = await admin_and_agent(vfs_nts, operations={"read", "write"})
    await vfs_nts.write("/binary.bin", namespace_id=ns.id, data=b"\xff\xfe\x00binary", principal_id=agent.id)
    before = await _current(vfs_nts, namespace_id=ns.id, path="/binary.bin")
    provider_key = vfs_nts._meta.native_text_search().provider_key
    assert before.search_meta[provider_key]["status"] == "unsupported"
    blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)

    assert await vfs_nts.reindex(ns.id) == 0

    assert blob_reads == []
    assert (await _current(vfs_nts, namespace_id=ns.id, path="/binary.bin")).search_meta == before.search_meta


@pytest.mark.asyncio
async def test_reindex_rewrites_unsupported_artifact_under_an_older_profile(vfs_nts):
    """An ``unsupported`` entry under a profile being migrated away from is rewritten, so that profile can retire."""
    ns, _, agent = await admin_and_agent(vfs_nts, operations={"read", "write"})
    await vfs_nts.write("/binary.bin", namespace_id=ns.id, data=b"\xff\xfe\x00binary", principal_id=agent.id)
    nts = vfs_nts._meta.native_text_search()
    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")

    assert await vfs_nts.reindex(ns.id) == 1

    stored = (await _current(vfs_nts, namespace_id=ns.id, path="/binary.bin")).search_meta[nts.provider_key]
    artifact = SearchArtifact.from_dict(stored)
    assert (artifact.status, artifact.params_hash) == ("unsupported", "profile-v2")


@pytest.mark.asyncio
async def test_reindex_retries_failed_artifact(vfs_nts):
    """ReindexRetriesFailedArtifact: an artifact whose derivation failed is derived again and becomes ready."""
    ns, _, agent = await admin_and_agent(vfs_nts, operations={"read", "write"})
    await vfs_nts.write("/doc.txt", namespace_id=ns.id, data=b"hello", principal_id=agent.id)
    version = await _current(vfs_nts, namespace_id=ns.id, path="/doc.txt")
    provider_key = vfs_nts._meta.native_text_search().provider_key
    failed = version.search_meta[provider_key] | {"status": "failed", "error_code": "index_error"}
    await set_search_meta(vfs_nts._meta, version_id=version.id, search_meta={provider_key: failed})

    assert await vfs_nts.reindex(ns.id) == 1

    stored = (await _current(vfs_nts, namespace_id=ns.id, path="/doc.txt")).search_meta[provider_key]
    assert SearchArtifact.from_dict(stored).status == "ready"


@pytest.mark.asyncio
async def test_rollback_to_tombstone_leaves_nothing_to_reindex(vfs_nts):
    """A rollback to a tombstone carries no artifact, and a later search over its scope raises no ReindexRequiredError."""
    ns, _, agent = await admin_and_agent(vfs_nts, operations={"read", "write", "delete"})
    await vfs_nts.write("/d/a.txt", namespace_id=ns.id, data=b"alpha", principal_id=agent.id)
    await vfs_nts.delete("/d/a.txt", namespace_id=ns.id, principal_id=agent.id)
    await vfs_nts.write("/d/a.txt", namespace_id=ns.id, data=b"beta", principal_id=agent.id)
    await vfs_nts.write("/d/b.txt", namespace_id=ns.id, data=b"alpha", principal_id=agent.id)

    restored = await vfs_nts.rollback("/d/a.txt", namespace_id=ns.id, principal_id=agent.id, target_version=2)

    assert restored.search_meta == {}
    page = await vfs_nts.search(
        "alpha", namespace_id=ns.id, scope="/d/", search_type=SearchType.REGEX, principal_id=agent.id
    )
    assert [hit.path for hit in page.items] == ["/d/b.txt"]


@pytest.mark.asyncio
async def test_reindex_skips_a_file_deleted_after_it_was_listed(vfs_nts, monkeypatch):
    """A file the listing returned while live, then deleted before reindex reads it, gains no artifact."""
    ns, _, agent = await admin_and_agent(vfs_nts, operations={"read", "write", "delete"})
    await vfs_nts.write("/d/a.txt", namespace_id=ns.id, data=b"text", principal_id=agent.id)
    file = await vfs_nts._meta.get_file(namespace_id=ns.id, path="/d/a.txt")
    await vfs_nts.delete("/d/a.txt", namespace_id=ns.id, principal_id=agent.id)

    async def list_the_deleted_file(*, after, **_kwargs):
        return [] if after else [file]

    monkeypatch.setattr(vfs_nts._meta, "list_files_for_reindex", list_the_deleted_file)

    assert await vfs_nts.reindex(ns.id, scope="/d/") == 0
    tombstone = await vfs_nts._meta.get_version(file_id=file.id)
    assert tombstone.is_tombstone
    assert tombstone.search_meta == {}
