"""Tests for NativeTextSearch capability routing and find_predicates matching.

Covers:
  PluggableSearchProviders/NativeCapabilityServesRegex
  PluggableSearchProviders/GlobFindAlwaysAvailable
  PluggableSearchProviders/MongoRegexDeferred
  FindSearchPredicates/FindByNamePatternUnchanged
  FindSearchPredicates/FindBySizeRange
  FindSearchPredicates/FindByModifiedTime
  FindSearchPredicates/FindByType
  FindSearchPredicates/FindConjunctivePredicates

Dispatch tests (NativeCapabilityServesRegex, GlobFindAlwaysAvailable,
MongoRegexDeferred) go through the full VFS backed by in-memory SQLite.
Find-predicates tests exercise DefaultSearchProvider directly.

Tension note
------------
The delta spec ``MongoRegexDeferred`` scenario states that *both* regex and fulltext
are rejected when the store has no NativeTextSearch capability (i.e. MongoDB).  The
dispatch rule implemented here is more permissive for regex: absent a native capability
(``native_text_search()`` returns None), regex falls back to the DefaultSearchProvider
brute-force path for *any* backend — the VFS cannot distinguish MongoDB from SQLite at
dispatch time, since both currently return None.  The MongoRegexDeferred test below
encodes the rule as implemented: fulltext → SearchTypeUnsupportedError; regex →
brute-force (guarded reader, succeeds within budget).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from tests.bulk_seed import seed_files

from vfs.config import VFSConfig
from vfs.errors import SearchTypeUnsupportedError
from vfs.models import FullTextMatchMode, SearchResult, SearchType
from vfs.protocols.search import (
    FindPredicates,
    SearchMetaEntry,
    SearchRequest,
    SearchResponse,
)
from vfs.search.default import DefaultSearchProvider
from vfs.search.reader import ContentReader
from vfs.vfs import VFS

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _stub_nts(real_nts=None) -> MagicMock:
    """Create a stub NTS with the required async methods; mirrors real_nts key/hash if given."""
    stub = MagicMock()
    stub.provider_key = real_nts.provider_key if real_nts is not None else "test"
    stub.params_hash = real_nts.params_hash if real_nts is not None else "test"
    stub.accepted_params_hashes = AsyncMock(return_value={stub.params_hash})
    return stub


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _MockBlob:
    """In-memory blob store keyed by content_hash."""

    def __init__(self, data: dict[str, bytes]) -> None:
        self._data = data

    async def get(self, ch: str) -> bytes:
        return self._data.get(ch, b"")


def _entry(
    path: str,
    *,
    content: bytes = b"",
    size: int | None = None,
    updated_at: datetime | None = None,
    is_deleted: bool = False,
) -> SearchMetaEntry:
    ch = hashlib.sha256(content).hexdigest()
    return SearchMetaEntry(
        version_id=f"ver-{path}",
        path=path,
        content_hash=ch,
        size=size if size is not None else len(content),
        updated_at=updated_at or _now(),
        version_number=1,
        is_deleted=is_deleted,
    )


def _noop_reader(entries: list[SearchMetaEntry]) -> ContentReader:
    """Reader that raises immediately on any read attempt (for metadata-only tests)."""
    return ContentReader(entries=entries, blob=_MockBlob({}), max_reads=0)


def _reader_for(path_content: dict[str, bytes], max_reads: int = 100) -> tuple[list[SearchMetaEntry], ContentReader]:
    entries: list[SearchMetaEntry] = []
    blobs: dict[str, bytes] = {}
    for path, content in path_content.items():
        ch = hashlib.sha256(content).hexdigest()
        blobs[ch] = content
        entries.append(
            SearchMetaEntry(
                version_id=f"ver-{path}",
                path=path,
                content_hash=ch,
                size=len(content),
                updated_at=_now(),
                version_number=1,
            )
        )
    reader = ContentReader(entries=entries, blob=_MockBlob(blobs), max_reads=max_reads)
    return entries, reader


# ---------------------------------------------------------------------------
# VFS fixture for dispatch tests
# ---------------------------------------------------------------------------


async def _setup_vfs(vfs: VFS) -> tuple:
    """Bootstrap admin + agent; returns (namespace, principal, admin)."""
    ns = await vfs.create_namespace("ns", "admin")
    admin = await vfs.create_principal("admin")
    await vfs.bootstrap_admin(admin.id, ns.id)
    p = await vfs.create_principal("agent")
    await vfs.grant(admin.id, p.id, ns.id, "/", {"read", "write"})
    return ns, p, admin


@pytest_asyncio.fixture
async def vfs_instance(tmp_path):
    db_path = str(tmp_path / "test.db")
    blob_path = str(tmp_path / "blobs")
    config = VFSConfig(
        metadata_store_uri=f"sqlite:///{db_path}",
        blob_store_uri=f"file:///{blob_path}/",
        otel_enabled=False,
        audit_log_enabled=False,
    )
    vfs = VFS(config)
    await vfs.initialize()
    yield vfs
    await vfs.close()


# ---------------------------------------------------------------------------
# PluggableSearchProviders/NativeCapabilityServesRegex
# ---------------------------------------------------------------------------


class TestNativeCapabilityServesRegex:
    @pytest.mark.asyncio
    async def test_regex_routed_to_native_capability(self, vfs_instance):
        """NativeCapabilityServesRegex: regex dispatches to the capability's candidate query."""
        ns, p, _ = await _setup_vfs(vfs_instance)
        version = await vfs_instance.write(ns.id, "/src/a.py", b"hello world", principal_id=p.id)

        # Mirror the real provider key and params hash, so the written version's artifact is
        # identity-current and the per-page freshness check passes.
        stub_nts = _stub_nts(vfs_instance._meta.native_text_search())
        stub_nts.regex_candidates = AsyncMock(return_value=[(version.content_hash, "hello world")])
        vfs_instance._meta.native_text_search = lambda: stub_nts

        results = (await vfs_instance.search(ns.id, "hello", "/", SearchType.REGEX, principal_id=p.id)).items

        stub_nts.regex_candidates.assert_called_once()
        assert stub_nts.regex_candidates.call_args.args[2] == "hello"  # the mandatory literal
        assert [(r.path, r.line_number) for r in results] == [("/src/a.py", 1)]

    @pytest.mark.asyncio
    async def test_fulltext_routed_to_native_capability(self, vfs_instance):
        """Fulltext routes to the capability's candidate query when the capability is present."""
        ns, p, _ = await _setup_vfs(vfs_instance)
        await vfs_instance.write(ns.id, "/doc.txt", b"content", principal_id=p.id)

        stub_nts = _stub_nts(vfs_instance._meta.native_text_search())
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_instance._meta.native_text_search = lambda: stub_nts

        await vfs_instance.search(ns.id, "content", "/", SearchType.FULLTEXT, principal_id=p.id)

        stub_nts.fulltext_candidates.assert_called_once()
        assert stub_nts.fulltext_candidates.call_args.args[2] == "content"

    @pytest.mark.asyncio
    async def test_match_mode_any_reaches_the_candidate_query(self, vfs_instance):
        """vfs.search(FULLTEXT, match_mode=ANY) threads ANY through to fulltext_candidates."""
        ns, p, _ = await _setup_vfs(vfs_instance)
        await vfs_instance.write(ns.id, "/doc.txt", b"hello s3", principal_id=p.id)

        stub_nts = _stub_nts(vfs_instance._meta.native_text_search())
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_instance._meta.native_text_search = lambda: stub_nts

        await vfs_instance.search(
            ns.id, "hello s3", "/", SearchType.FULLTEXT, principal_id=p.id, match_mode=FullTextMatchMode.ANY
        )

        assert stub_nts.fulltext_candidates.call_args.args[3] == FullTextMatchMode.ANY

    @pytest.mark.asyncio
    async def test_match_mode_defaults_to_all_in_the_candidate_query(self, vfs_instance):
        """FulltextMatchModeDefaultIsAll (threading): vfs.search without match_mode sends ALL."""
        ns, p, _ = await _setup_vfs(vfs_instance)
        await vfs_instance.write(ns.id, "/doc.txt", b"hello s3", principal_id=p.id)

        stub_nts = _stub_nts(vfs_instance._meta.native_text_search())
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_instance._meta.native_text_search = lambda: stub_nts

        await vfs_instance.search(ns.id, "hello s3", "/", SearchType.FULLTEXT, principal_id=p.id)

        assert stub_nts.fulltext_candidates.call_args.args[3] == FullTextMatchMode.ALL

    @pytest.mark.asyncio
    async def test_candidate_query_receives_scope_and_read_rules(self, vfs_instance):
        """The candidate query is scoped and pruned in the store: it receives the scope, the
        principal's read rules, and the non-recursive parent path."""
        ns, p, _ = await _setup_vfs(vfs_instance)
        await vfs_instance.write(ns.id, "/src/a.py", b"x", principal_id=p.id)

        stub_nts = _stub_nts(vfs_instance._meta.native_text_search())
        stub_nts.regex_candidates = AsyncMock(return_value=[])
        vfs_instance._meta.native_text_search = lambda: stub_nts

        await vfs_instance.search(ns.id, "xyz", "/src/", SearchType.REGEX, principal_id=p.id, recursive=False)

        call = stub_nts.regex_candidates.call_args
        assert call.args[:2] == (ns.id, "/src/")
        assert [rule.path_prefix for rule in call.kwargs["read_rules"]] == ["/"]
        assert call.kwargs["parent_path"] == "/src/"


# ---------------------------------------------------------------------------
# PluggableSearchProviders/GlobFindAlwaysAvailable
# ---------------------------------------------------------------------------


class TestGlobFindAlwaysAvailable:
    @pytest.mark.asyncio
    async def test_glob_available_without_native_capability(self, vfs_instance):
        """GlobFindAlwaysAvailable: glob works regardless of the native capability."""
        ns, p, _ = await _setup_vfs(vfs_instance)
        await vfs_instance.write(ns.id, "/src/a.py", b"x", principal_id=p.id)
        await vfs_instance.write(ns.id, "/src/b.txt", b"x", principal_id=p.id)

        results = (await vfs_instance.search(ns.id, "*.py", "/src/", SearchType.GLOB, principal_id=p.id)).items
        assert {r.path for r in results} == {"/src/a.py"}

    @pytest.mark.asyncio
    async def test_find_available_without_native_capability(self, vfs_instance):
        """GlobFindAlwaysAvailable: find works when native_text_search() returns None."""
        ns, p, _ = await _setup_vfs(vfs_instance)
        await vfs_instance.write(ns.id, "/a.txt", b"x", principal_id=p.id)
        await vfs_instance.write(ns.id, "/b.py", b"x", principal_id=p.id)

        results = (await vfs_instance.search(ns.id, "*.txt", "/", SearchType.FIND, principal_id=p.id)).items
        assert {r.path for r in results} == {"/a.txt"}

    @pytest.mark.asyncio
    async def test_glob_not_routed_to_native_capability(self, vfs_instance):
        """GlobFindAlwaysAvailable: glob never queries native candidates even when the capability is present."""
        ns, p, _ = await _setup_vfs(vfs_instance)
        await vfs_instance.write(ns.id, "/a.py", b"x", principal_id=p.id)

        stub_nts = MagicMock()
        stub_nts.regex_candidates = AsyncMock(return_value=[])
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_instance._meta.native_text_search = lambda: stub_nts

        await vfs_instance.search(ns.id, "*.py", "/", SearchType.GLOB, principal_id=p.id)

        stub_nts.regex_candidates.assert_not_called()
        stub_nts.fulltext_candidates.assert_not_called()

    @pytest.mark.asyncio
    async def test_find_not_routed_to_native_capability(self, vfs_instance):
        """GlobFindAlwaysAvailable: find never queries native candidates even when the capability is present."""
        ns, p, _ = await _setup_vfs(vfs_instance)
        await vfs_instance.write(ns.id, "/a.py", b"x", principal_id=p.id)

        stub_nts = MagicMock()
        stub_nts.regex_candidates = AsyncMock(return_value=[])
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_instance._meta.native_text_search = lambda: stub_nts

        await vfs_instance.search(ns.id, "*.py", "/", SearchType.FIND, principal_id=p.id)

        stub_nts.regex_candidates.assert_not_called()
        stub_nts.fulltext_candidates.assert_not_called()


# ---------------------------------------------------------------------------
# FulltextMatchMode/MatchModeIgnoredForNonFulltext
# ---------------------------------------------------------------------------


class TestMatchModeIgnoredForNonFulltext:
    """MatchModeIgnoredForNonFulltext: match_mode is acted on only by the FULLTEXT path.

    For GLOB, FIND, and REGEX, passing ``match_mode=ANY`` must raise no error and return
    exactly the same results as the same search with no ``match_mode`` argument (the
    default ``ALL``).  This covers the non-FULLTEXT ignore path of the dispatch contract:
    neither the DefaultSearchProvider GLOB/FIND/REGEX paths nor the native regex path read
    the field.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("search_type", "query", "scope"),
        [
            (SearchType.GLOB, "*.py", "/src/"),
            (SearchType.FIND, "*.py", "/"),
            (SearchType.REGEX, "hello", "/"),
        ],
    )
    async def test_match_mode_ignored_for_non_fulltext(self, vfs_instance, search_type, query, scope):
        """match_mode=ANY yields the same result set as no match_mode for GLOB/FIND/REGEX."""
        ns, p, _ = await _setup_vfs(vfs_instance)
        await vfs_instance.write(ns.id, "/src/a.py", b"hello world\n", principal_id=p.id)
        await vfs_instance.write(ns.id, "/src/b.txt", b"hello there\n", principal_id=p.id)

        default_results = (await vfs_instance.search(ns.id, query, scope, search_type, principal_id=p.id)).items
        any_results = (
            await vfs_instance.search(
                ns.id, query, scope, search_type, principal_id=p.id, match_mode=FullTextMatchMode.ANY
            )
        ).items

        # Guard against a vacuous pass: each parametrization must match a real file, so the
        # equality below compares non-empty sets rather than {} == {}.
        assert default_results, f"{search_type.value} fixture should match at least one file"
        assert {r.path for r in any_results} == {r.path for r in default_results}


# ---------------------------------------------------------------------------
# PluggableSearchProviders/MongoRegexDeferred
# ---------------------------------------------------------------------------


class TestMongoRegexDeferred:
    """Tests encoding the dispatch rule as implemented for a store with no native capability.

    Dispatch rule: absent native capability, fulltext → SearchTypeUnsupportedError;
    regex → DefaultSearchProvider brute-force (guarded reader).

    Note: the delta spec MongoRegexDeferred scenario states both regex AND fulltext are
    rejected for MongoDB.  The implementation cannot distinguish MongoDB from SQLite at the
    VFS dispatch level (both return None from native_text_search()), so regex falls back to
    brute-force for any no-capability backend.  This test encodes the rule as implemented.
    """

    @pytest.mark.asyncio
    async def test_fulltext_without_capability_raises_unsupported(self, vfs_instance):
        """MongoRegexDeferred: fulltext raises SearchTypeUnsupportedError when no capability.

        Simulates a no-capability backend (e.g. MongoDB) by patching native_text_search()
        to return None on an otherwise-live VFS instance.
        """
        ns, p, _ = await _setup_vfs(vfs_instance)
        await vfs_instance.write(ns.id, "/doc.txt", b"hello world", principal_id=p.id)

        # Simulate a no-NativeTextSearch backend (e.g. MongoDB).
        vfs_instance._meta.native_text_search = lambda: None

        with pytest.raises(SearchTypeUnsupportedError, match="fulltext"):
            await vfs_instance.search(ns.id, "hello", "/", SearchType.FULLTEXT, principal_id=p.id)

    @pytest.mark.asyncio
    async def test_regex_without_capability_uses_brute_force(self, vfs_instance):
        """MongoRegexDeferred: regex falls back to brute-force when no native capability.

        Simulates a no-capability backend by patching native_text_search() to return None.
        """
        ns, p, _ = await _setup_vfs(vfs_instance)
        await vfs_instance.write(ns.id, "/src/a.py", b"hello world\n", principal_id=p.id)
        await vfs_instance.write(ns.id, "/src/b.py", b"goodbye world\n", principal_id=p.id)

        # Simulate a no-NativeTextSearch backend (e.g. MongoDB).
        vfs_instance._meta.native_text_search = lambda: None

        results = (await vfs_instance.search(ns.id, "hello", "/", SearchType.REGEX, principal_id=p.id)).items
        assert {r.path for r in results} == {"/src/a.py"}

    @pytest.mark.asyncio
    async def test_semantic_always_rejected(self, vfs_instance):
        """SEMANTIC search is rejected regardless of native capability (pre-existing contract)."""
        ns, p, _ = await _setup_vfs(vfs_instance)
        with pytest.raises(ValueError, match="semantic"):
            await vfs_instance.search(ns.id, "meaning", "/", SearchType.SEMANTIC, principal_id=p.id)


# ---------------------------------------------------------------------------
# FindSearchPredicates tests — DefaultSearchProvider level
# ---------------------------------------------------------------------------


class TestFindByNamePatternUnchanged:
    @pytest.mark.asyncio
    async def test_name_query_unchanged(self):
        """FindByNamePatternUnchanged: Phase 1 name-pattern behavior preserved."""
        provider = DefaultSearchProvider()
        entries = [
            _entry("/a.py"),
            _entry("/b.txt"),
            _entry("/sub/c.py"),
        ]
        req = SearchRequest(
            query="*.py",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/a.py", "/sub/c.py"}

    @pytest.mark.asyncio
    async def test_find_predicates_name_matches_same_as_query(self):
        """FindByNamePatternUnchanged: find_predicates.name gives same results as query."""
        provider = DefaultSearchProvider()
        entries = [
            _entry("/a.py"),
            _entry("/b.txt"),
            _entry("/sub/c.py"),
        ]
        # Use query="*" (match all) and filter by find_predicates.name
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(name="*.py"),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/a.py", "/sub/c.py"}


class TestFindBySizeRange:
    @pytest.mark.asyncio
    async def test_size_range_filters_entries(self):
        """FindBySizeRange: only entries within [size_min, size_max] are returned."""
        provider = DefaultSearchProvider()
        entries = [
            _entry("/small.txt", size=100),
            _entry("/medium.txt", size=5_000),
            _entry("/large.txt", size=50_000),
        ]
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(size_min=1_000, size_max=10_000),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/medium.txt"}

    @pytest.mark.asyncio
    async def test_size_min_only(self):
        """size_min alone excludes entries below the threshold."""
        provider = DefaultSearchProvider()
        entries = [_entry("/a.txt", size=100), _entry("/b.txt", size=10_000)]
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(size_min=500),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/b.txt"}

    @pytest.mark.asyncio
    async def test_size_max_only(self):
        """size_max alone excludes entries above the threshold."""
        provider = DefaultSearchProvider()
        entries = [_entry("/a.txt", size=100), _entry("/b.txt", size=10_000)]
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(size_max=500),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/a.txt"}

    @pytest.mark.asyncio
    async def test_exact_boundary_excluded(self):
        """Entries at the exact size_min boundary: ≥ is inclusive (min ≤ size ≤ max)."""
        provider = DefaultSearchProvider()
        entries = [_entry("/a.txt", size=1_000), _entry("/b.txt", size=999)]
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(size_min=1_000),
        )
        resp = await provider.search(req)
        # a.txt has size == size_min: should be included (not < size_min)
        assert {r.path for r in resp.results} == {"/a.txt"}


class TestFindByModifiedTime:
    @pytest.mark.asyncio
    async def test_mtime_after_filters_old_entries(self):
        """FindByModifiedTime: mtime_after returns only entries modified after the threshold."""
        now = _now()
        provider = DefaultSearchProvider()
        entries = [
            _entry("/recent.txt", updated_at=now - timedelta(hours=2)),
            _entry("/yesterday.txt", updated_at=now - timedelta(days=1)),
            _entry("/old.txt", updated_at=now - timedelta(days=30)),
        ]
        threshold = now - timedelta(hours=24)
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(mtime_after=threshold),
        )
        resp = await provider.search(req)
        # Only /recent.txt is strictly after now-24h (yesterday is at exactly the threshold)
        assert {r.path for r in resp.results} == {"/recent.txt"}

    @pytest.mark.asyncio
    async def test_mtime_before_filters_recent_entries(self):
        """mtime_before returns only entries modified before the threshold."""
        now = _now()
        provider = DefaultSearchProvider()
        entries = [
            _entry("/recent.txt", updated_at=now - timedelta(hours=2)),
            _entry("/old.txt", updated_at=now - timedelta(days=7)),
        ]
        threshold = now - timedelta(hours=12)
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(mtime_before=threshold),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/old.txt"}


class TestFindByType:
    @pytest.mark.asyncio
    async def test_type_file_excludes_tombstones(self):
        """FindByType: type='file' returns only non-deleted entries."""
        provider = DefaultSearchProvider()
        entries = [
            _entry("/live.py", is_deleted=False),
            _entry("/dead.py", is_deleted=True),
        ]
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(type="file"),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/live.py"}

    @pytest.mark.asyncio
    async def test_type_tombstone_excludes_live_entries(self):
        """FindByType: type='tombstone' returns only deleted entries."""
        provider = DefaultSearchProvider()
        entries = [
            _entry("/live.py", is_deleted=False),
            _entry("/dead.py", is_deleted=True),
        ]
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(type="tombstone"),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/dead.py"}

    @pytest.mark.asyncio
    async def test_type_none_returns_all(self):
        """FindByType: type=None (default) includes both live and deleted entries."""
        provider = DefaultSearchProvider()
        entries = [
            _entry("/live.py", is_deleted=False),
            _entry("/dead.py", is_deleted=True),
        ]
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(type=None),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/live.py", "/dead.py"}


class TestFindConjunctivePredicates:
    @pytest.mark.asyncio
    async def test_name_and_size_max(self):
        """FindConjunctivePredicates: name pattern AND size_max applied conjunctively."""
        provider = DefaultSearchProvider()
        now = _now()
        entries = [
            _entry("/src/a.py", size=500, updated_at=now - timedelta(minutes=10)),
            _entry("/src/b.py", size=50_000, updated_at=now - timedelta(days=30)),
            _entry("/data/c.txt", size=500, updated_at=now - timedelta(minutes=10)),
        ]
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(name="*.py", size_max=10_000),
        )
        resp = await provider.search(req)
        # /src/a.py: *.py ✓, size 500 ≤ 10_000 ✓ → included
        # /src/b.py: *.py ✓, size 50_000 > 10_000 ✗ → excluded
        # /data/c.txt: *.py ✗ → excluded
        assert {r.path for r in resp.results} == {"/src/a.py"}

    @pytest.mark.asyncio
    async def test_all_predicates_must_match(self):
        """All set predicates must match; one failing predicate excludes the entry."""
        provider = DefaultSearchProvider()
        now = _now()
        entries = [
            # matches name and size but not mtime
            _entry("/a.py", size=100, updated_at=now - timedelta(days=5)),
            # matches name and mtime but not size
            _entry("/b.py", size=10_000, updated_at=now - timedelta(hours=1)),
            # matches all
            _entry("/c.py", size=100, updated_at=now - timedelta(hours=1)),
        ]
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=FindPredicates(name="*.py", size_max=500, mtime_after=now - timedelta(hours=12)),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/c.py"}

    @pytest.mark.asyncio
    async def test_no_predicates_returns_all(self):
        """find_predicates=None behaves as Phase 1 (name query only)."""
        provider = DefaultSearchProvider()
        entries = [
            _entry("/a.py"),
            _entry("/b.txt"),
        ]
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
            find_predicates=None,
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/a.py", "/b.txt"}


# ---------------------------------------------------------------------------
# SearchResultPaging: GLOB/FIND order and work bound, non-recursive search
# ---------------------------------------------------------------------------


class _BlobReadCounter:
    """Blob store wrapper that counts ``get`` calls."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.reads = 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def get(self, content_hash: str) -> bytes:
        self.reads += 1
        return await self._inner.get(content_hash)


async def _page_search(vfs, namespace_id, principal_id, query, scope, search_type, limit, **kwargs):
    """Follow a search to its last page and return the pages."""
    pages, cursor = [], None
    while True:
        page = await vfs.search(
            namespace_id, query, scope, search_type, principal_id=principal_id, limit=limit, cursor=cursor, **kwargs
        )
        pages.append(page)
        cursor = page.next_cursor
        if cursor is None:
            return pages


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False], ids=["with-native-search", "without-native-search"])
async def test_glob_and_find_page_in_path_order(vfs_instance, monkeypatch, native):
    """GlobAndFindPageInPathOrder: 250 selected files page as 100, 100, 50 in path order, each once."""
    if not native:
        monkeypatch.setattr(vfs_instance._meta, "native_text_search", lambda: None)
    ns, p, _ = await _setup_vfs(vfs_instance)
    paths = [f"/data/f{i:03}.py" for i in range(250)]
    await seed_files(vfs_instance._meta, ns.id, dict.fromkeys(paths, "h"), indexed=False)
    await seed_files(vfs_instance._meta, ns.id, {"/data/other.txt": "h"}, indexed=False)

    for search_type in (SearchType.GLOB, SearchType.FIND):
        pages = await _page_search(vfs_instance, ns.id, p.id, "*.py", "/data/", search_type, 100)
        assert [len(page.items) for page in pages] == [100, 100, 50], search_type
        assert [result.path for page in pages for result in page.items] == paths, search_type


@pytest.mark.asyncio
async def test_glob_page_work_bounded(vfs_instance, monkeypatch):
    """GlobPageWorkBounded, ProviderNeverReceivesWholeScope: a 10-result page examines a bounded batch."""
    monkeypatch.setattr(vfs_instance._meta, "native_text_search", lambda: None)
    ns, p, _ = await _setup_vfs(vfs_instance)
    await seed_files(vfs_instance._meta, ns.id, {f"/data/f{i:05}.py": "h" for i in range(10_000)}, indexed=False)
    batch_sizes = []
    provider_search = vfs_instance._search.search

    async def record_batch(request):
        batch_sizes.append(len(request.search_metas))
        return await provider_search(request)

    monkeypatch.setattr(vfs_instance._search, "search", record_batch)
    counter = _BlobReadCounter(vfs_instance._blob)
    vfs_instance._blob = counter

    page = await vfs_instance.search(ns.id, "*.py", "/data/", SearchType.GLOB, principal_id=p.id, limit=10)

    assert len(page.items) == 10
    assert page.next_cursor is not None
    assert counter.reads == 0
    assert sum(batch_sizes) <= 256
    assert max(batch_sizes) <= 256


@pytest.mark.asyncio
async def test_sparse_glob_last_page_scans_rest(vfs_instance):
    """SparseGlobLastPageScansRest: when only the first 10 files match, the page proves it is the last."""
    ns, p, _ = await _setup_vfs(vfs_instance)
    await seed_files(vfs_instance._meta, ns.id, {f"/data/a{i}.py": "h" for i in range(10)}, indexed=False)
    await seed_files(vfs_instance._meta, ns.id, {f"/data/b{i:05}.txt": "h" for i in range(9_990)}, indexed=False)
    counter = _BlobReadCounter(vfs_instance._blob)
    vfs_instance._blob = counter

    page = await vfs_instance.search(ns.id, "a*.py", "/data/", SearchType.GLOB, principal_id=p.id, limit=10)

    assert len(page.items) == 10
    assert page.next_cursor is None
    assert counter.reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False], ids=["with-native-search", "without-native-search"])
@pytest.mark.parametrize(("search_type", "query"), [(SearchType.GLOB, "**/*.py"), (SearchType.REGEX, "needle")])
async def test_non_recursive_search_limited_to_direct_files(vfs_instance, monkeypatch, native, search_type, query):
    """NonRecursiveSearchLimitedToDirectFiles: recursive=False searches only the scope's direct files."""
    if not native:
        monkeypatch.setattr(vfs_instance._meta, "native_text_search", lambda: None)
    ns, p, _ = await _setup_vfs(vfs_instance)
    await vfs_instance.write(ns.id, "/src/a.py", b"needle\n", principal_id=p.id)
    await vfs_instance.write(ns.id, "/src/sub/b.py", b"needle\n", principal_id=p.id)

    page = await vfs_instance.search(ns.id, query, "/src/", search_type, principal_id=p.id, recursive=False)

    assert [result.path for result in page.items] == ["/src/a.py"]
