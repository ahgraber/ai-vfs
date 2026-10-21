"""Tests for cold-index failure/straggler handling and the reindex lifecycle.

All tests require SQLite with the FTS5 trigram tokenizer; they are skipped (not
failed) when that tokenizer is unavailable.

Covers:
    ColdIndexFailsLoud/FreshIndexCompleteNoBlobReads
    ColdIndexFailsLoud/AnyStragglerFailsLoud
    ColdIndexFailsLoud/DecidedNonMatchExcluded
    ColdIndexFailsLoud/IndexUnavailableFailsLoud
    ColdIndexFailsLoud/UndecodableContentIsUnsupported
    SearchMetaReindex/BatchReindex
    SearchMetaReindex/ReindexTakesNoProviderArgument
    SearchMetaReindex/ReindexWithoutCapabilityChangesNothing
    SearchMetaReindex/SearchPerformsNoLazyBackfill
    SearchMetaReindex/RollbackCopiesSearchMeta
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from tests import native_candidate_contract
from tests.store_probes import count_blob_reads, set_search_meta
from tests.vfs_world import admin_and_agent

from vfs.errors import IndexUnavailableError, ReindexRequiredError
from vfs.models import SearchArtifact, SearchType
from vfs.paging import DEFAULT_PAGE_SIZE
from vfs.search._pipeline import MAX_CONTENT_READS
from vfs.vfs import VFS

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


async def _setup_vfs(vfs: VFS):
    """Bootstrap namespace + agent; returns (namespace, agent_principal)."""
    ns, _, agent = await admin_and_agent(vfs, operations={"read", "write"})
    return ns, agent


async def _get_version(vfs: VFS, *, namespace_id: str, path: str):
    """Look up a version by path via the file's stable identity."""
    file = await vfs._meta.get_file(namespace_id=namespace_id, path=path)
    return await vfs._meta.get_version(file_id=file.id) if file else None


async def _clear_search_meta(vfs: VFS, *, namespace_id: str, path: str) -> None:
    """Remove all search artifacts from a version's search_meta (simulates un-indexed state)."""
    ver = await _get_version(vfs, namespace_id=namespace_id, path=path)
    if ver:
        await set_search_meta(vfs._meta, version_id=ver.id, search_meta={})


@pytest.mark.asyncio
async def test_migration_in_progress_serves_both_profiles(vfs_nts):
    ns, agent = await _setup_vfs(vfs_nts)
    nts = vfs_nts._meta.native_text_search()
    await vfs_nts.write("/old.txt", namespace_id=ns.id, data=b"migration old", principal_id=agent.id)
    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")
    await vfs_nts.write("/new.txt", namespace_id=ns.id, data=b"migration new", principal_id=agent.id)

    results = (
        await vfs_nts.search(
            "migration",
            namespace_id=ns.id,
            scope="/",
            search_type=SearchType.REGEX,
            principal_id=agent.id,
        )
    ).items

    assert {result.path for result in results} == {"/old.txt", "/new.txt"}


@pytest.mark.asyncio
async def test_reindex_resumes_from_cursor_without_rereading(vfs_nts, monkeypatch):
    ns, agent = await _setup_vfs(vfs_nts)
    nts = vfs_nts._meta.native_text_search()
    for index in range(DEFAULT_PAGE_SIZE + 1):
        await vfs_nts.write(
            f"/files/{index:03}.txt",
            namespace_id=ns.id,
            data=f"content-{index}".encode(),
            principal_id=agent.id,
        )
    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")
    await vfs_nts.index_profile_retire(nts.provider_key, params_hash=nts.params_hash)
    blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)
    original_list = vfs_nts._meta.list_files_for_reindex
    calls = 0

    async def interrupt_second_batch(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("interrupted")
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(vfs_nts._meta, "list_files_for_reindex", interrupt_second_batch)
    with pytest.raises(RuntimeError, match="interrupted"):
        await vfs_nts.reindex(ns.id, scope="/files/")
    assert len(blob_reads) == DEFAULT_PAGE_SIZE

    monkeypatch.setattr(vfs_nts._meta, "list_files_for_reindex", original_list)
    assert await vfs_nts.reindex(ns.id, scope="/files/") == 1
    assert len(blob_reads) == DEFAULT_PAGE_SIZE + 1


@pytest.mark.asyncio
async def test_accepted_set_holds_only_previous_profiles(vfs_nts):
    """ServingAndAcceptedPersisted + RetireRemovesFromAccepted: the accepted set lists the
    previously serving profiles still honored, never the serving one, so an empty set means
    no migration is in progress."""
    nts = vfs_nts._meta.native_text_search()
    original = nts.params_hash

    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")
    after_migrate = await vfs_nts._meta.get_index_profile(provider_key=nts.provider_key)
    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v3")
    after_second_migrate = await vfs_nts._meta.get_index_profile(provider_key=nts.provider_key)
    await vfs_nts.index_profile_retire(nts.provider_key, params_hash=original)
    await vfs_nts.index_profile_retire(nts.provider_key, params_hash="profile-v2")
    after_retire = await vfs_nts._meta.get_index_profile(provider_key=nts.provider_key)

    assert after_migrate == ("profile-v2", {original})
    assert after_second_migrate == ("profile-v3", {original, "profile-v2"})
    assert after_retire == ("profile-v3", set())
    assert await nts.accepted_params_hashes() == {"profile-v3"}


@pytest.mark.asyncio
async def test_migrate_reindex_retire_runbook_keeps_search_up(vfs_nts):
    """SearchMetaReindex: during a migration, reindex moves accepted-profile artifacts to the
    serving profile, so retiring the old profile afterwards leaves no straggler."""
    ns, agent = await _setup_vfs(vfs_nts)
    nts = vfs_nts._meta.native_text_search()
    old_profile = nts.params_hash
    await vfs_nts.write("/old.txt", namespace_id=ns.id, data=b"runbook content", principal_id=agent.id)
    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")

    reindexed = await vfs_nts.reindex(ns.id, scope="/")
    await vfs_nts.index_profile_retire(nts.provider_key, params_hash=old_profile)
    results = (
        await vfs_nts.search(
            "runbook", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
        )
    ).items

    assert reindexed == 1
    assert [result.path for result in results] == ["/old.txt"]
    version = await _get_version(vfs_nts, namespace_id=ns.id, path="/old.txt")
    assert SearchArtifact.from_dict(version.search_meta[nts.provider_key]).params_hash == "profile-v2"


@pytest.mark.asyncio
async def test_trash_scoped_reindex_clears_trash_stragglers(vfs_nts):
    """A search scoped to the trash counts trash entries as stragglers, so a reindex over the
    same scope must repair them."""
    ns, agent = await _setup_vfs(vfs_nts)
    await vfs_nts.write("/b.txt", namespace_id=ns.id, data=b"displaced content", principal_id=agent.id)
    occupant = await vfs_nts.stat("/b.txt", namespace_id=ns.id, principal_id=agent.id)
    await vfs_nts._meta.displace_to_trash(file_id=occupant.id, src=occupant.path, is_deleted=occupant.is_deleted)
    trash_path = f"/.trash/{occupant.id}/b.txt"
    await _clear_search_meta(vfs_nts, namespace_id=ns.id, path=trash_path)

    await vfs_nts.reindex(ns.id, scope="/.trash/")
    results = (
        await vfs_nts.search(
            "displaced", namespace_id=ns.id, scope="/.trash/", search_type=SearchType.REGEX, principal_id=agent.id
        )
    ).items

    assert [result.path for result in results] == [trash_path]


@pytest.mark.asyncio
async def test_reindex_under_a_new_serving_profile_ignores_the_old_profiles_cursor(vfs_nts, monkeypatch):
    """ResumableReindex: a saved position belongs to the profile it was indexing for.

    A reindex under P2 is interrupted after one batch; P3 then serves and P2 is retired, so
    every file is stale again.  The next reindex must start over, not skip the files the
    interrupted run had reached.
    """
    ns, agent = await _setup_vfs(vfs_nts)
    nts = vfs_nts._meta.native_text_search()
    for index in range(DEFAULT_PAGE_SIZE + 1):
        await vfs_nts.write(
            f"/files/{index:03}.txt", namespace_id=ns.id, data=f"content-{index}".encode(), principal_id=agent.id
        )
    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")
    await vfs_nts.index_profile_retire(nts.provider_key, params_hash=nts.params_hash)
    original_list = vfs_nts._meta.list_files_for_reindex
    calls = 0

    async def interrupt_second_batch(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("interrupted")
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(vfs_nts._meta, "list_files_for_reindex", interrupt_second_batch)
    with pytest.raises(RuntimeError, match="interrupted"):
        await vfs_nts.reindex(ns.id, scope="/files/")
    monkeypatch.setattr(vfs_nts._meta, "list_files_for_reindex", original_list)
    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v3")
    await vfs_nts.index_profile_retire(nts.provider_key, params_hash="profile-v2")

    assert await vfs_nts.reindex(ns.id, scope="/files/") == DEFAULT_PAGE_SIZE + 1


@pytest.mark.asyncio
async def test_rollback_to_stale_profile_version_derives_fresh_artifact(vfs_nts, monkeypatch):
    ns, agent = await _setup_vfs(vfs_nts)
    nts = vfs_nts._meta.native_text_search()
    await vfs_nts.write("/file.txt", namespace_id=ns.id, data=b"old content", principal_id=agent.id)
    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")
    await vfs_nts.write("/file.txt", namespace_id=ns.id, data=b"new content", principal_id=agent.id)
    await vfs_nts.index_profile_retire(nts.provider_key, params_hash=nts.params_hash)
    blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)

    rolled_back = await vfs_nts.rollback("/file.txt", namespace_id=ns.id, target_version=1, principal_id=agent.id)
    results = (
        await vfs_nts.search("old", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id)
    ).items

    artifact = SearchArtifact.from_dict(rolled_back.search_meta[nts.provider_key])
    assert artifact.params_hash == "profile-v2"
    assert len(blob_reads) == 1
    assert [result.path for result in results] == ["/file.txt"]


@pytest.mark.asyncio
async def test_copy_from_stale_profile_version_derives_fresh_artifact(vfs_nts, monkeypatch):
    ns, agent = await _setup_vfs(vfs_nts)
    nts = vfs_nts._meta.native_text_search()
    await vfs_nts.write("/source.txt", namespace_id=ns.id, data=b"old content", principal_id=agent.id)
    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")
    await vfs_nts.index_profile_retire(nts.provider_key, params_hash=nts.params_hash)
    blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)

    copied = await vfs_nts.copy(
        namespace_id=ns.id,
        src="/source.txt",
        dst="/copied.txt",
        principal_id=agent.id,
    )

    artifact = SearchArtifact.from_dict(copied.search_meta[nts.provider_key])
    assert artifact.params_hash == "profile-v2"
    assert len(blob_reads) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["copy", "rollback"])
async def test_binary_version_from_a_retired_profile_derives_an_unsupported_artifact(vfs_nts, operation):
    """Copy and rollback of non-UTF-8 content whose artifact is under a retired profile record an
    ``unsupported`` artifact under the serving profile."""
    ns, agent = await _setup_vfs(vfs_nts)
    nts = vfs_nts._meta.native_text_search()
    source = await vfs_nts.write("/file.bin", namespace_id=ns.id, data=b"\xff\xfe binary", principal_id=agent.id)
    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")
    if operation == "rollback":
        await vfs_nts.write("/file.bin", namespace_id=ns.id, data=b"text content", principal_id=agent.id)
    await vfs_nts.index_profile_retire(nts.provider_key, params_hash=nts.params_hash)

    if operation == "copy":
        derived = await vfs_nts.copy(namespace_id=ns.id, src="/file.bin", dst="/copied.bin", principal_id=agent.id)
    else:
        derived = await vfs_nts.rollback("/file.bin", namespace_id=ns.id, target_version=1, principal_id=agent.id)

    artifact = SearchArtifact.from_dict(derived.search_meta[nts.provider_key])
    assert (artifact.status, artifact.error_code) == ("unsupported", "decode_error")
    assert (artifact.params_hash, artifact.content_hash) == ("profile-v2", source.content_hash)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["copy", "rollback", "reindex"])
async def test_malformed_stored_artifact_is_derived_again(vfs_nts, operation):
    """A stored native artifact that does not parse is treated as missing: copy, rollback, and
    reindex derive a ready artifact under the serving profile."""
    ns, agent = await _setup_vfs(vfs_nts)
    nts = vfs_nts._meta.native_text_search()
    source = await vfs_nts.write(
        "/file.txt", namespace_id=ns.id, data=b"malformed artifact content", principal_id=agent.id
    )
    if operation == "rollback":
        await vfs_nts.write("/file.txt", namespace_id=ns.id, data=b"other content", principal_id=agent.id)
    await set_search_meta(vfs_nts._meta, version_id=source.id, search_meta={nts.provider_key: {"unexpected": "shape"}})

    if operation == "copy":
        derived = await vfs_nts.copy(namespace_id=ns.id, src="/file.txt", dst="/copied.txt", principal_id=agent.id)
    elif operation == "rollback":
        derived = await vfs_nts.rollback("/file.txt", namespace_id=ns.id, target_version=1, principal_id=agent.id)
    else:
        assert await vfs_nts.reindex(ns.id) == 1
        derived = await _get_version(vfs_nts, namespace_id=ns.id, path="/file.txt")

    artifact = SearchArtifact.from_dict(derived.search_meta[nts.provider_key])
    assert artifact.status == "ready"
    assert (artifact.params_hash, artifact.content_hash) == (nts.params_hash, source.content_hash)


@pytest.mark.asyncio
async def test_retiring_the_serving_profile_is_refused(vfs_nts):
    """RetireRemovesFromAccepted: only a non-serving profile can retire; the profile is unchanged."""
    nts = vfs_nts._meta.native_text_search()
    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")

    with pytest.raises(ValueError, match="serving"):
        await vfs_nts.index_profile_retire(nts.provider_key, params_hash="profile-v2")

    assert await vfs_nts._meta.get_index_profile(provider_key=nts.provider_key) == ("profile-v2", {nts.params_hash})


# ---------------------------------------------------------------------------
# ColdIndexFailsLoud/FreshIndexCompleteNoBlobReads
# ---------------------------------------------------------------------------


class TestFreshIndexCompleteNoBlobReads:
    @pytest.mark.asyncio
    async def test_fresh_index_zero_blob_reads(self, vfs_nts, monkeypatch):
        """FreshIndexCompleteNoBlobReads: all fresh artifacts → results complete, zero blob reads."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/a.txt", namespace_id=ns.id, data=b"unique phrase alpha", principal_id=agent.id)
        await vfs_nts.write("/b.txt", namespace_id=ns.id, data=b"unique phrase beta", principal_id=agent.id)
        await vfs_nts.write("/c.txt", namespace_id=ns.id, data=b"something else entirely", principal_id=agent.id)

        blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)

        results = (
            await vfs_nts.search(
                "unique phrase", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )
        ).items

        assert len(blob_reads) == 0, "fresh index must serve regex with zero blob reads"
        assert {r.path for r in results} == {"/a.txt", "/b.txt"}

    @pytest.mark.asyncio
    async def test_fresh_index_fulltext_zero_blob_reads(self, vfs_nts, monkeypatch):
        """FreshIndexCompleteNoBlobReads: fulltext search over fresh index uses zero blob reads."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/a.txt", namespace_id=ns.id, data=b"galaxy clusters", principal_id=agent.id)
        await vfs_nts.write("/b.txt", namespace_id=ns.id, data=b"stellar winds", principal_id=agent.id)

        blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)

        results = (
            await vfs_nts.search(
                "galaxy", namespace_id=ns.id, scope="/", search_type=SearchType.FULLTEXT, principal_id=agent.id
            )
        ).items

        assert len(blob_reads) == 0, "fresh index must serve fulltext with zero blob reads"
        assert {r.path for r in results} == {"/a.txt"}


# ---------------------------------------------------------------------------
# ColdIndexFailsLoud/AnyStragglerFailsLoud
# ---------------------------------------------------------------------------


class TestAnyStragglerFailsLoud:
    """AnyStragglerFailsLoud: any in-scope straggler fails the search loud — no verify, no reads."""

    @pytest.mark.asyncio
    async def test_single_straggler_fails_loud_regex(self, vfs_nts, monkeypatch):
        """A single missing-artifact straggler raises ReindexRequiredError with zero blob reads."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/indexed.txt", namespace_id=ns.id, data=b"indexed phrase here", principal_id=agent.id)
        await vfs_nts.write("/straggler.txt", namespace_id=ns.id, data=b"straggler phrase here", principal_id=agent.id)
        await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/straggler.txt")

        blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)

        with pytest.raises(ReindexRequiredError, match="reindex"):
            await vfs_nts.search(
                "phrase", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )
        assert len(blob_reads) == 0, "fail-loud must not read blobs"

    @pytest.mark.asyncio
    async def test_single_straggler_fails_loud_fulltext(self, vfs_nts, monkeypatch):
        """A FULLTEXT search with any straggler fails loud — no inline approximation."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/indexed.txt", namespace_id=ns.id, data=b"galaxy clusters", principal_id=agent.id)
        await vfs_nts.write("/straggler.txt", namespace_id=ns.id, data=b"galaxy winds", principal_id=agent.id)
        await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/straggler.txt")

        blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)

        with pytest.raises(ReindexRequiredError, match="reindex"):
            await vfs_nts.search(
                "galaxy", namespace_id=ns.id, scope="/", search_type=SearchType.FULLTEXT, principal_id=agent.id
            )
        assert len(blob_reads) == 0, "fail-loud must not read blobs"

    @pytest.mark.asyncio
    async def test_stale_content_hash_is_straggler(self, vfs_nts):
        """A ready artifact with a drifted content_hash is a straggler → fail loud."""
        ns, agent = await _setup_vfs(vfs_nts)
        ver = await vfs_nts.write("/stale.txt", namespace_id=ns.id, data=b"fresh content here", principal_id=agent.id)

        nts = vfs_nts._meta.native_text_search()
        stale_artifact = SearchArtifact(
            status="ready",
            schema_version=1,
            provider_key=nts.provider_key,
            provider_version="1",
            params_hash=nts.params_hash,
            content_hash="stale_hash_that_does_not_match",
            created_at=ver.created_at,
            storage="external",
            artifact_ref=f"{nts.provider_key}:{nts.params_hash}:stale_hash_that_does_not_match",
        )
        await vfs_nts._meta.update_search_artifact(
            version_id=ver.id, provider_key=nts.provider_key, artifact=stale_artifact
        )

        with pytest.raises(ReindexRequiredError, match="reindex"):
            await vfs_nts.search(
                "fresh content", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )


class TestDecidedNonMatchExcluded:
    """DecidedNonMatchExcluded: identity-current unsupported/failed artifacts are excluded, not stragglers."""

    @pytest.mark.asyncio
    async def test_identity_current_failed_excluded_not_failloud(self, vfs_nts, monkeypatch):
        """An identity-current `failed` artifact is a decided non-match — excluded, no fail-loud, no reads."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/match.txt", namespace_id=ns.id, data=b"target word inside", principal_id=agent.id)
        ver = await vfs_nts.write(
            "/failed.txt", namespace_id=ns.id, data=b"target word also here", principal_id=agent.id
        )

        # Mark /failed.txt with an identity-current 'failed' artifact (e.g. oversized at index time).
        nts = vfs_nts._meta.native_text_search()
        failed_artifact = SearchArtifact(
            status="failed",
            schema_version=1,
            provider_key=nts.provider_key,
            provider_version="1",
            params_hash=nts.params_hash,
            content_hash=ver.content_hash,
            created_at=ver.created_at,
            storage="inline",
            error_code="too_large",
            error_message="content exceeds index size limit",
        )
        await vfs_nts._meta.update_search_artifact(
            version_id=ver.id, provider_key=nts.provider_key, artifact=failed_artifact
        )

        blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)

        results = (
            await vfs_nts.search(
                "target", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )
        ).items

        assert len(blob_reads) == 0, "decided non-match must not read blobs and must not fail loud"
        assert {r.path for r in results} == {"/match.txt"}, "failed-artifact file is excluded, not a straggler"


# ---------------------------------------------------------------------------
# ColdIndexFailsLoud/ColdIndexFailsLoud
# ---------------------------------------------------------------------------


class TestColdIndexFailsLoud:
    @pytest.mark.asyncio
    async def test_index_store_error_raises_index_unavailable(self, vfs_nts, monkeypatch):
        """ColdIndexFailsLoud: index store error during search raises IndexUnavailableError."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/a.txt", namespace_id=ns.id, data=b"test content", principal_id=agent.id)

        # Make the REGEX candidate query raise an infrastructure error.
        nts = vfs_nts._meta.native_text_search()
        monkeypatch.setattr(nts, "regex_candidates", AsyncMock(side_effect=RuntimeError("DB connection lost")))

        with pytest.raises(IndexUnavailableError, match="reindex"):
            await vfs_nts.search(
                "test", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )

    @pytest.mark.asyncio
    async def test_fulltext_index_store_error_raises_index_unavailable(self, vfs_nts, monkeypatch):
        """ColdIndexFailsLoud: a FULLTEXT candidate query failure raises IndexUnavailableError."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/a.txt", namespace_id=ns.id, data=b"test content", principal_id=agent.id)
        nts = vfs_nts._meta.native_text_search()
        monkeypatch.setattr(nts, "fulltext_candidates", AsyncMock(side_effect=RuntimeError("DB connection lost")))

        with pytest.raises(IndexUnavailableError, match="reindex"):
            await vfs_nts.search(
                "test", namespace_id=ns.id, scope="/", search_type=SearchType.FULLTEXT, principal_id=agent.id
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("search_type", [SearchType.REGEX, SearchType.FULLTEXT])
    async def test_metadata_store_error_is_not_an_index_outage(self, vfs_nts, search_type, monkeypatch):
        """A failure of the occurrence query, which reads file metadata, propagates unchanged."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/a.txt", namespace_id=ns.id, data=b"test content", principal_id=agent.id)
        monkeypatch.setattr(
            vfs_nts._meta.native_text_search(),
            "visible_occurrences",
            AsyncMock(side_effect=RuntimeError("metadata down")),
        )

        with pytest.raises(RuntimeError, match="metadata down"):
            await vfs_nts.search("test", namespace_id=ns.id, scope="/", search_type=search_type, principal_id=agent.id)

    @pytest.mark.asyncio
    async def test_metadata_store_error_while_resuming_a_file_is_not_an_index_outage(self, vfs_nts, monkeypatch):
        """A metadata failure fetching the cursor's file to resume inside it propagates unchanged."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/a.txt", namespace_id=ns.id, data=b"test one\ntest two\n", principal_id=agent.id)
        first = await vfs_nts.search(
            "test", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id, limit=1
        )
        monkeypatch.setattr(vfs_nts._meta, "list_search_files", AsyncMock(side_effect=RuntimeError("metadata down")))

        with pytest.raises(RuntimeError, match="metadata down"):
            await vfs_nts.search(
                "test",
                namespace_id=ns.id,
                scope="/",
                search_type=SearchType.REGEX,
                principal_id=agent.id,
                limit=1,
                cursor=first.next_cursor,
            )

    @pytest.mark.asyncio
    async def test_native_regex_invalid_pattern_returns_empty_page(self, vfs_nts, monkeypatch):
        """A pattern RE2 cannot compile matches nothing, without querying the index for candidates."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/a.txt", namespace_id=ns.id, data=b"needle(", principal_id=agent.id)
        nts = vfs_nts._meta.native_text_search()
        monkeypatch.setattr(
            nts, "regex_candidates", AsyncMock(side_effect=AssertionError("no candidate query expected"))
        )

        page = await vfs_nts.search(
            "needle(", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
        )

        assert page.items == []
        assert page.next_cursor is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("search_type", [SearchType.REGEX, SearchType.FULLTEXT])
    async def test_candidate_query_value_error_propagates_unwrapped(self, vfs_nts, search_type, monkeypatch):
        """A ValueError from the candidate query is the caller's error, not an index outage."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/a.txt", namespace_id=ns.id, data=b"test content", principal_id=agent.id)
        nts = vfs_nts._meta.native_text_search()
        failure = ValueError("bad query")
        monkeypatch.setattr(nts, "regex_candidates", AsyncMock(side_effect=failure))
        monkeypatch.setattr(nts, "fulltext_candidates", AsyncMock(side_effect=failure))

        with pytest.raises(ValueError, match="bad query") as exc_info:
            await vfs_nts.search("test", namespace_id=ns.id, scope="/", search_type=search_type, principal_id=agent.id)

        assert exc_info.value is failure

    @pytest.mark.asyncio
    async def test_any_straggler_raises_reindex_required(self, vfs_nts):
        """ColdIndexFailsLoud: a single straggler (not a budget overflow) raises ReindexRequiredError."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/a.txt", namespace_id=ns.id, data=b"content here", principal_id=agent.id)
        await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/a.txt")

        with pytest.raises(ReindexRequiredError, match="reindex"):
            await vfs_nts.search(
                "content", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )

    @pytest.mark.asyncio
    async def test_reindex_required_message_names_scope(self, vfs_nts):
        """ColdIndexFailsLoud: the error names a path-scoped reindex over the search scope, with a count."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/sub/a.txt", namespace_id=ns.id, data=b"x", principal_id=agent.id)
        await vfs_nts.write("/sub/b.txt", namespace_id=ns.id, data=b"x", principal_id=agent.id)
        await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/sub/a.txt")
        await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/sub/b.txt")

        with pytest.raises(ReindexRequiredError) as exc_info:
            await vfs_nts.search(
                "x", namespace_id=ns.id, scope="/sub/", search_type=SearchType.REGEX, principal_id=agent.id
            )

        msg = str(exc_info.value)
        assert "/sub/" in msg, "message must name the search scope for a path-scoped reindex"
        assert "2 file" in msg, "message includes the straggler count"
        assert "reindex" in msg


# ---------------------------------------------------------------------------
# Unsupported artifacts do not consume straggler budget
# ---------------------------------------------------------------------------


class TestBinaryUnsupportedSkipsBudget:
    """Identity-matched 'unsupported' artifacts do not consume straggler budget."""

    @pytest.mark.asyncio
    async def test_binary_files_beyond_budget_do_not_raise_after_reindex(self, vfs_nts):
        """Identity-matched 'unsupported' artifacts (binary files) are not stragglers.

        With more binary files than ``max_content_reads`` in scope, a regex search still
        succeeds after reindex.
        """
        ns, agent = await _setup_vfs(vfs_nts)

        budget = MAX_CONTENT_READS
        # Write budget+1 binary files (each will have an 'unsupported' artifact after reindex).
        for i in range(budget + 1):
            await vfs_nts.write(
                f"/binary{i:02d}.bin", namespace_id=ns.id, data=b"\xff\xfe\x00binary", principal_id=agent.id
            )
        # Write one text file that should appear in results.
        await vfs_nts.write("/text.txt", namespace_id=ns.id, data=b"findable text here", principal_id=agent.id)

        # After write, binary files already have 'unsupported' artifacts; reindex refreshes them.
        await vfs_nts.reindex(ns.id)

        # Search must succeed — binary files are confirmed non-matches, not stragglers.
        results = (
            await vfs_nts.search(
                "findable", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )
        ).items
        assert {r.path for r in results} == {"/text.txt"}

    @pytest.mark.asyncio
    async def test_binary_straggler_with_no_artifact_fails_loud(self, vfs_nts):
        """A binary file whose artifact was cleared is a straggler (absent artifact) → fail loud.

        An absent artifact is indistinguishable from any other straggler; the search fails loud
        rather than reading and self-healing. ``reindex`` then records the identity-current
        ``unsupported`` artifact that makes the file a decided non-match thereafter.
        """
        ns, agent = await _setup_vfs(vfs_nts)

        await vfs_nts.write("/binary.bin", namespace_id=ns.id, data=b"\xff\xfe\x00binary", principal_id=agent.id)
        await vfs_nts.write("/text.txt", namespace_id=ns.id, data=b"hello world", principal_id=agent.id)
        await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/binary.bin")

        with pytest.raises(ReindexRequiredError, match="reindex"):
            await vfs_nts.search(
                "hello", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )

        # reindex records the unsupported artifact; the binary file is then a decided non-match.
        await vfs_nts.reindex(ns.id)
        results = (
            await vfs_nts.search(
                "hello", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )
        ).items
        assert {r.path for r in results} == {"/text.txt"}


# ---------------------------------------------------------------------------
# ColdIndexFailsLoud/UndecodableContentIsUnsupported
# ---------------------------------------------------------------------------


class TestUndecodableContentIsUnsupported:
    @pytest.mark.asyncio
    async def test_binary_content_produces_unsupported_artifact(self, vfs_nts):
        """UndecodableContentIsUnsupported: non-UTF-8 write succeeds with 'unsupported' artifact."""
        ns, agent = await _setup_vfs(vfs_nts)

        # Write binary (non-UTF-8) content.
        binary_content = b"\xff\xfe\x00\x01\x80\x81\x82"
        ver = await vfs_nts.write("/binary.bin", namespace_id=ns.id, data=binary_content, principal_id=agent.id)

        # Write must succeed and return a VersionMeta.
        assert ver is not None
        assert ver.content_hash != ""

        # search_meta must contain an 'unsupported' artifact for the NTS provider.
        nts = vfs_nts._meta.native_text_search()
        assert nts.provider_key in ver.search_meta, "NTS provider key absent from search_meta"
        artifact = SearchArtifact.from_dict(ver.search_meta[nts.provider_key])
        assert artifact.status == "unsupported"
        assert artifact.error_code == "decode_error"

    @pytest.mark.asyncio
    async def test_binary_file_is_decided_non_match(self, vfs_nts):
        """A freshly-written binary file is a decided non-match (identity-current 'unsupported').

        Its artifact is excluded from results without a blob read and does NOT trigger fail-loud —
        binary content cannot satisfy a text predicate.
        """
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/text.txt", namespace_id=ns.id, data=b"searchable text", principal_id=agent.id)
        await vfs_nts.write("/binary.bin", namespace_id=ns.id, data=b"\xff\xfe\x00binary", principal_id=agent.id)

        results = (
            await vfs_nts.search(
                "searchable", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )
        ).items

        # Only the text file matches; the binary file is a decided non-match, excluded (not errored).
        assert {r.path for r in results} == {"/text.txt"}


# ---------------------------------------------------------------------------
# SearchMetaReindex/BatchReindex
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reindex_takes_no_provider_argument(vfs_nts):
    """ReindexTakesNoProviderArgument: a provider argument is refused with ``TypeError``.

    The refusal happens while Python binds the arguments, before ``reindex`` runs, so
    "no version changes" holds by construction.
    """
    ns, _ = await _setup_vfs(vfs_nts)

    with pytest.raises(TypeError):
        await vfs_nts.reindex(ns.id, provider_name="default", scope="/")


@pytest.mark.asyncio
async def test_reindex_without_capability_changes_nothing(vfs_nts, monkeypatch):
    """ReindexWithoutCapabilityChangesNothing: without NativeTextSearch, reindex returns 0 and leaves every manifest."""
    ns, agent = await _setup_vfs(vfs_nts)
    monkeypatch.setattr(vfs_nts._meta, "native_text_search", lambda: None)
    for path in ("/a.txt", "/b.txt"):
        await vfs_nts.write(path, namespace_id=ns.id, data=path.encode(), principal_id=agent.id)
    seeded = await _get_version(vfs_nts, namespace_id=ns.id, path="/a.txt")
    await set_search_meta(vfs_nts._meta, version_id=seeded.id, search_meta={"vfs.sqlite_fts5": {"status": "ready"}})
    before = {
        path: (await _get_version(vfs_nts, namespace_id=ns.id, path=path)).search_meta for path in ("/a.txt", "/b.txt")
    }

    assert await vfs_nts.reindex(ns.id) == 0

    after = {
        path: (await _get_version(vfs_nts, namespace_id=ns.id, path=path)).search_meta for path in ("/a.txt", "/b.txt")
    }
    assert after == before
    assert before["/a.txt"] == {"vfs.sqlite_fts5": {"status": "ready"}}


class TestBatchReindex:
    @pytest.mark.asyncio
    async def test_reindex_produces_ready_artifacts(self, vfs_nts):
        """BatchReindex: reindex writes ready external artifacts for all in-scope files."""
        ns, agent = await _setup_vfs(vfs_nts)
        paths = ["/a.txt", "/b.txt", "/c.txt"]
        for path in paths:
            await vfs_nts.write(path, namespace_id=ns.id, data=f"content for {path}".encode(), principal_id=agent.id)
            await _clear_search_meta(vfs_nts, namespace_id=ns.id, path=path)  # simulate un-indexed state

        count = await vfs_nts.reindex(ns.id)

        assert count == len(paths), f"expected {len(paths)} updated, got {count}"

        nts = vfs_nts._meta.native_text_search()
        for path in paths:
            ver = await _get_version(vfs_nts, namespace_id=ns.id, path=path)
            assert nts.provider_key in ver.search_meta, f"{path}: NTS key absent after reindex"
            artifact = SearchArtifact.from_dict(ver.search_meta[nts.provider_key])
            assert artifact.status == "ready", f"{path}: expected ready artifact, got {artifact.status}"
            assert artifact.storage == "external"

    @pytest.mark.asyncio
    async def test_reindex_is_searchable_after(self, vfs_nts, monkeypatch):
        """BatchReindex: after reindex, search returns matches with zero blob reads."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/doc.txt", namespace_id=ns.id, data=b"reindexed content here", principal_id=agent.id)
        await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/doc.txt")

        await vfs_nts.reindex(ns.id)

        blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)

        results = (
            await vfs_nts.search(
                "reindexed", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )
        ).items

        assert len(blob_reads) == 0, "after reindex, search must use zero blob reads"
        assert {r.path for r in results} == {"/doc.txt"}

    @pytest.mark.asyncio
    async def test_reindex_binary_file_produces_unsupported_artifact(self, vfs_nts):
        """BatchReindex: binary files receive an 'unsupported' artifact (not an error)."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/binary.bin", namespace_id=ns.id, data=b"\xff\xfe\x00binary", principal_id=agent.id)
        await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/binary.bin")

        count = await vfs_nts.reindex(ns.id)

        assert count == 1
        nts = vfs_nts._meta.native_text_search()
        ver = await _get_version(vfs_nts, namespace_id=ns.id, path="/binary.bin")
        artifact = SearchArtifact.from_dict(ver.search_meta[nts.provider_key])
        assert artifact.status == "unsupported"

    @pytest.mark.asyncio
    async def test_reindex_scope_limits_backfill(self, vfs_nts):
        """BatchReindex: scope parameter limits which files are reindexed."""
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/src/a.txt", namespace_id=ns.id, data=b"in scope", principal_id=agent.id)
        await vfs_nts.write("/other/b.txt", namespace_id=ns.id, data=b"out of scope", principal_id=agent.id)
        await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/src/a.txt")
        await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/other/b.txt")

        count = await vfs_nts.reindex(ns.id, scope="/src/")

        assert count == 1

        nts = vfs_nts._meta.native_text_search()
        ver_in = await _get_version(vfs_nts, namespace_id=ns.id, path="/src/a.txt")
        ver_out = await _get_version(vfs_nts, namespace_id=ns.id, path="/other/b.txt")
        assert nts.provider_key in ver_in.search_meta, "/src/a.txt should be reindexed"
        assert nts.provider_key not in ver_out.search_meta, "/other/b.txt must not be reindexed"


# ---------------------------------------------------------------------------
# SearchMetaReindex/SearchPerformsNoLazyBackfill
# ---------------------------------------------------------------------------


class TestSearchPerformsNoLazyBackfill:
    """SearchPerformsNoLazyBackfill: a fail-loud search writes nothing; reindex is the sole remedy."""

    @pytest.mark.asyncio
    async def test_failloud_writes_nothing_and_reindex_is_the_remedy(self, vfs_nts, monkeypatch):
        ns, agent = await _setup_vfs(vfs_nts)
        await vfs_nts.write("/doc.txt", namespace_id=ns.id, data=b"recoverable content", principal_id=agent.id)
        await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/doc.txt")

        # First search fails loud and must NOT write an artifact (no lazy backfill).
        with pytest.raises(ReindexRequiredError):
            await vfs_nts.search(
                "recoverable", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )

        nts = vfs_nts._meta.native_text_search()
        ver = await _get_version(vfs_nts, namespace_id=ns.id, path="/doc.txt")
        assert nts.provider_key not in ver.search_meta, "fail-loud search must not backfill an artifact"

        # A second search before reindex still fails loud (no self-healing happened).
        with pytest.raises(ReindexRequiredError):
            await vfs_nts.search(
                "recoverable", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )

        # reindex is the remedy — afterward the search succeeds with zero blob reads.
        await vfs_nts.reindex(ns.id)
        blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)
        results = (
            await vfs_nts.search(
                "recoverable", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id
            )
        ).items
        assert len(blob_reads) == 0
        assert {r.path for r in results} == {"/doc.txt"}


# ---------------------------------------------------------------------------
# SearchMetaReindex/RollbackCopiesSearchMeta
# ---------------------------------------------------------------------------


class TestRollbackCopiesSearchMeta:
    @pytest.mark.asyncio
    async def test_rollback_copies_search_meta(self, vfs_nts):
        """RollbackCopiesSearchMeta: rollback version inherits search_meta from target version."""
        ns, agent = await _setup_vfs(vfs_nts)

        v1 = await vfs_nts.write("/file.txt", namespace_id=ns.id, data=b"original content", principal_id=agent.id)
        # v2: different content so v1 is superseded.
        await vfs_nts.write("/file.txt", namespace_id=ns.id, data=b"different content", principal_id=agent.id)
        # v3: rollback to v1.
        v3 = await vfs_nts.rollback("/file.txt", namespace_id=ns.id, target_version=1, principal_id=agent.id)

        # v3 must carry v1's search_meta (same content_hash → same artifact).
        assert v3.search_meta == v1.search_meta, "rollback must copy search_meta from target version"

        nts = vfs_nts._meta.native_text_search()
        assert nts.provider_key in v3.search_meta

    @pytest.mark.asyncio
    async def test_rollback_artifact_resolves_without_reindex(self, vfs_nts, monkeypatch):
        """RollbackCopiesSearchMeta: rolled-back version's artifact resolves; search uses zero reads."""
        ns, agent = await _setup_vfs(vfs_nts)

        await vfs_nts.write(
            "/file.txt", namespace_id=ns.id, data=b"searchable rollback content", principal_id=agent.id
        )
        await vfs_nts.write("/file.txt", namespace_id=ns.id, data=b"interim content", principal_id=agent.id)
        await vfs_nts.rollback("/file.txt", namespace_id=ns.id, target_version=1, principal_id=agent.id)

        blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)

        results = (
            await vfs_nts.search(
                "searchable rollback",
                namespace_id=ns.id,
                scope="/",
                search_type=SearchType.REGEX,
                principal_id=agent.id,
            )
        ).items

        assert len(blob_reads) == 0, "rollback reuses content-addressed artifact; no blob read needed"
        assert {r.path for r in results} == {"/file.txt"}

    @pytest.mark.asyncio
    async def test_rollback_to_binary_version_keeps_unsupported_artifact(self, vfs_nts):
        """RollbackCopiesSearchMeta: rolling back to a binary version copies its unsupported artifact."""
        ns, agent = await _setup_vfs(vfs_nts)

        # v1: binary content → unsupported artifact.
        v1 = await vfs_nts.write("/file.bin", namespace_id=ns.id, data=b"\xff\xfe binary", principal_id=agent.id)
        # v2: text content → ready artifact.
        await vfs_nts.write("/file.bin", namespace_id=ns.id, data=b"text content", principal_id=agent.id)
        # v3: rollback to v1 (binary).
        v3 = await vfs_nts.rollback("/file.bin", namespace_id=ns.id, target_version=1, principal_id=agent.id)

        nts = vfs_nts._meta.native_text_search()
        assert v3.search_meta == v1.search_meta
        artifact = SearchArtifact.from_dict(v3.search_meta[nts.provider_key])
        assert artifact.status == "unsupported"


# ---------------------------------------------------------------------------
# Freshness per page and ranked-cursor binding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_recursive_freshness_ignores_descendants(vfs_nts):
    """NonRecursiveFreshnessIgnoresDescendants: a straggler below the scope's direct files
    fails only the recursive search."""
    ns, agent = await _setup_vfs(vfs_nts)
    await vfs_nts.write("/src/a.py", namespace_id=ns.id, data=b"needle\n", principal_id=agent.id)
    await vfs_nts.write("/src/sub/b.py", namespace_id=ns.id, data=b"needle\n", principal_id=agent.id)
    await _clear_search_meta(vfs_nts, namespace_id=ns.id, path="/src/sub/b.py")

    direct = await vfs_nts.search(
        "needle",
        namespace_id=ns.id,
        scope="/src/",
        search_type=SearchType.REGEX,
        principal_id=agent.id,
        recursive=False,
    )

    assert [result.path for result in direct.items] == ["/src/a.py"]
    with pytest.raises(ReindexRequiredError):
        await vfs_nts.search(
            "needle",
            namespace_id=ns.id,
            scope="/src/",
            search_type=SearchType.REGEX,
            principal_id=agent.id,
            recursive=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("search_type", [SearchType.REGEX, SearchType.FULLTEXT])
async def test_straggler_between_pages_fails_loud(vfs_nts, search_type):
    await native_candidate_contract.check_straggler_between_pages_fails_loud(vfs_nts, search_type=search_type)


@pytest.mark.asyncio
async def test_ranked_cursor_refused_after_profile_change(vfs_nts):
    """RankedCursorRefusedAfterProfileChange: a FULLTEXT cursor is refused once another profile serves."""
    ns, agent = await _setup_vfs(vfs_nts)
    for index in range(3):
        await vfs_nts.write(f"/doc-{index}.txt", namespace_id=ns.id, data=b"quokka sighting", principal_id=agent.id)
    first = await vfs_nts.search(
        "quokka", namespace_id=ns.id, scope="/", search_type=SearchType.FULLTEXT, principal_id=agent.id, limit=1
    )
    nts = vfs_nts._meta.native_text_search()

    await vfs_nts.index_profile_migrate(nts.provider_key, new_params_hash="profile-v2")

    with pytest.raises(ValueError, match="minted for search"):
        await vfs_nts.search(
            "quokka",
            namespace_id=ns.id,
            scope="/",
            search_type=SearchType.FULLTEXT,
            principal_id=agent.id,
            limit=1,
            cursor=first.next_cursor,
        )


@pytest.mark.asyncio
async def test_resumed_path_with_decided_non_match_is_excluded(vfs_nts):
    """A page that resumes inside a path excludes it once its artifact is a decided non-match.

    ``/a.py`` and ``/b.py`` share content with two matching lines; the first page ends after
    ``/b.py`` line 1.  When ``/b.py``'s artifact becomes ``failed``, the next page must not
    return its line 3.
    """
    ns, agent = await _setup_vfs(vfs_nts)
    content = b"needle one\nplain\nneedle two\n"
    await vfs_nts.write("/a.py", namespace_id=ns.id, data=content, principal_id=agent.id)
    version = await vfs_nts.write("/b.py", namespace_id=ns.id, data=content, principal_id=agent.id)
    first = await vfs_nts.search(
        "needle", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=agent.id, limit=3
    )
    assert [(r.path, r.line_number) for r in first.items] == [("/a.py", 1), ("/a.py", 3), ("/b.py", 1)]
    nts = vfs_nts._meta.native_text_search()
    await vfs_nts._meta.update_search_artifact(
        version_id=version.id,
        provider_key=nts.provider_key,
        artifact=SearchArtifact(
            status="failed",
            schema_version=1,
            provider_key=nts.provider_key,
            provider_version="2",
            params_hash=nts.params_hash,
            content_hash=version.content_hash,
            created_at=version.created_at,
            storage="inline",
            error_code="too_large",
            error_message="content exceeds index size limit",
        ),
    )

    rest = await vfs_nts.search(
        "needle",
        namespace_id=ns.id,
        scope="/",
        search_type=SearchType.REGEX,
        principal_id=agent.id,
        limit=3,
        cursor=first.next_cursor,
    )

    assert rest.items == []
    assert rest.next_cursor is None
