"""Tests for NativeTextSearch capability routing and find_predicates matching.

Covers:
  SearchDispatchByCapability/NativeCapabilityServesRegex
  SearchDispatchByCapability/GlobFindAlwaysAvailable
  SearchDispatchByCapability/MongoRegexDeferred
  FindSearchPredicates/FindByNamePatternUnchanged
  FindSearchPredicates/FindBySizeRange
  FindSearchPredicates/FindByModifiedTime
  FindSearchPredicates/FindByType
  FindSearchPredicates/FindConjunctivePredicates

Dispatch tests (NativeCapabilityServesRegex, GlobFindAlwaysAvailable,
MongoRegexDeferred) go through the full VFS backed by a SQLite file in tmp_path.
Find-predicates tests exercise the built-in search directly.

Dispatch rule: absent a native capability (``native_text_search()`` returns None, as
for MongoDB), fulltext raises SearchTypeUnsupportedError and regex falls back to the
built-in brute-force search (guarded reader, succeeds within budget).
"""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest
from tests import paging_properties
from tests.bulk_seed import seed_files
from tests.store_builders import utc_now
from tests.store_probes import count_blob_reads
from tests.vfs_world import admin_and_agent, admin_and_reader, self_admin

from vfs.errors import SearchTypeUnsupportedError
from vfs.models import FullTextMatchMode, SearchType
from vfs.paging import DEFAULT_PAGE_SIZE
from vfs.protocols.search import FindPredicates, NativeTextSearch
from vfs.search._builtin import BuiltinSearch
from vfs.search._types import SearchMetaEntry, SearchRequest
from vfs.search.reader import ContentReader
from vfs.vfs import VFS

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _stub_nts(real_nts=None) -> MagicMock:
    """Create a stub NTS with the required async methods; mirrors real_nts if given.

    With ``real_nts``, the occurrence query and the straggler count run on it, so a test
    stubs only the candidate query it checks.
    """
    stub = MagicMock()
    stub.provider_key = real_nts.provider_key if real_nts is not None else "test"
    stub.params_hash = real_nts.params_hash if real_nts is not None else "test"
    stub.accepted_params_hashes = AsyncMock(return_value={stub.params_hash})
    if real_nts is not None:
        stub.visible_occurrences = real_nts.visible_occurrences
        stub.count_search_stragglers = real_nts.count_search_stragglers
    return stub


def _call_arguments(method, stub_method: AsyncMock) -> dict:
    """Return the stub's last call bound to ``method``'s signature, keyed by parameter name."""
    call = stub_method.call_args
    return inspect.signature(method).bind(None, *call.args, **call.kwargs).arguments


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
        updated_at=updated_at or utc_now(),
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
                updated_at=utc_now(),
                version_number=1,
            )
        )
    reader = ContentReader(entries=entries, blob=_MockBlob(blobs), max_reads=max_reads)
    return entries, reader


# ---------------------------------------------------------------------------
# VFS fixture for dispatch tests
# ---------------------------------------------------------------------------


async def _agent_with_read_write(vfs: VFS) -> tuple:
    """Return ``(namespace, admin, agent)``; the agent may read and write ``/``."""
    return await admin_and_agent(vfs, {"read", "write"})


# ---------------------------------------------------------------------------
# SearchDispatchByCapability/NativeCapabilityServesRegex
# ---------------------------------------------------------------------------


class TestNativeCapabilityServesRegex:
    @pytest.mark.asyncio
    async def test_regex_routed_to_native_capability(self, vfs_no_audit):
        """NativeCapabilityServesRegex: regex dispatches to the capability's candidate query."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        version = await vfs_no_audit.write(ns.id, "/src/a.py", b"hello world", principal_id=p.id)

        # Mirror the real provider key and params hash, so the written version's artifact is
        # identity-current and the per-page freshness check passes.
        stub_nts = _stub_nts(vfs_no_audit._meta.native_text_search())
        stub_nts.regex_candidates = AsyncMock(return_value=[(version.content_hash, "hello world")])
        vfs_no_audit._meta.native_text_search = lambda: stub_nts

        results = (
            await vfs_no_audit.search(ns.id, "hello", scope="/", search_type=SearchType.REGEX, principal_id=p.id)
        ).items

        stub_nts.regex_candidates.assert_called_once()
        assert _call_arguments(NativeTextSearch.regex_candidates, stub_nts.regex_candidates)["literal"] == "hello"
        assert [(r.path, r.line_number) for r in results] == [("/src/a.py", 1)]

    @pytest.mark.asyncio
    async def test_fulltext_routed_to_native_capability(self, vfs_no_audit):
        """Fulltext routes to the capability's candidate query when the capability is present."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write(ns.id, "/doc.txt", b"content", principal_id=p.id)

        stub_nts = _stub_nts(vfs_no_audit._meta.native_text_search())
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_no_audit._meta.native_text_search = lambda: stub_nts

        await vfs_no_audit.search(ns.id, "content", scope="/", search_type=SearchType.FULLTEXT, principal_id=p.id)

        stub_nts.fulltext_candidates.assert_called_once()
        assert (
            _call_arguments(NativeTextSearch.fulltext_candidates, stub_nts.fulltext_candidates)["query"] == "content"
        )

    @pytest.mark.asyncio
    async def test_match_mode_any_reaches_the_candidate_query(self, vfs_no_audit):
        """vfs.search(FULLTEXT, match_mode=ANY) threads ANY through to fulltext_candidates."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write(ns.id, "/doc.txt", b"hello s3", principal_id=p.id)

        stub_nts = _stub_nts(vfs_no_audit._meta.native_text_search())
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_no_audit._meta.native_text_search = lambda: stub_nts

        await vfs_no_audit.search(
            ns.id,
            "hello s3",
            scope="/",
            search_type=SearchType.FULLTEXT,
            principal_id=p.id,
            match_mode=FullTextMatchMode.ANY,
        )

        assert (
            _call_arguments(NativeTextSearch.fulltext_candidates, stub_nts.fulltext_candidates)["mode"]
            == FullTextMatchMode.ANY
        )

    @pytest.mark.asyncio
    async def test_match_mode_defaults_to_all_in_the_candidate_query(self, vfs_no_audit):
        """FulltextMatchModeDefaultIsAll (threading): vfs.search without match_mode sends ALL."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write(ns.id, "/doc.txt", b"hello s3", principal_id=p.id)

        stub_nts = _stub_nts(vfs_no_audit._meta.native_text_search())
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_no_audit._meta.native_text_search = lambda: stub_nts

        await vfs_no_audit.search(ns.id, "hello s3", scope="/", search_type=SearchType.FULLTEXT, principal_id=p.id)

        assert (
            _call_arguments(NativeTextSearch.fulltext_candidates, stub_nts.fulltext_candidates)["mode"]
            == FullTextMatchMode.ALL
        )

    @pytest.mark.asyncio
    async def test_candidate_query_receives_scope_and_read_rules(self, vfs_no_audit):
        """The candidate query is scoped and pruned in the store: it receives the scope, the
        principal's read rules, and the non-recursive parent path."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write(ns.id, "/src/a.py", b"x", principal_id=p.id)

        stub_nts = _stub_nts(vfs_no_audit._meta.native_text_search())
        stub_nts.regex_candidates = AsyncMock(return_value=[])
        vfs_no_audit._meta.native_text_search = lambda: stub_nts

        await vfs_no_audit.search(
            ns.id, "xyz", scope="/src/", search_type=SearchType.REGEX, principal_id=p.id, recursive=False
        )

        arguments = _call_arguments(NativeTextSearch.regex_candidates, stub_nts.regex_candidates)
        assert (arguments["namespace_id"], arguments["scope"]) == (ns.id, "/src/")
        assert [rule.path_prefix for rule in arguments["read_rules"]] == ["/"]
        assert arguments["parent_path"] == "/src/"


# ---------------------------------------------------------------------------
# SearchDispatchByCapability/GlobFindAlwaysAvailable
# ---------------------------------------------------------------------------


class TestGlobFindAlwaysAvailable:
    @pytest.mark.asyncio
    async def test_glob_available_without_native_capability(self, vfs_no_audit):
        """GlobFindAlwaysAvailable: glob works regardless of the native capability."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write(ns.id, "/src/a.py", b"x", principal_id=p.id)
        await vfs_no_audit.write(ns.id, "/src/b.txt", b"x", principal_id=p.id)

        results = (
            await vfs_no_audit.search(ns.id, "*.py", scope="/src/", search_type=SearchType.GLOB, principal_id=p.id)
        ).items
        assert {r.path for r in results} == {"/src/a.py"}

    @pytest.mark.asyncio
    async def test_find_available_without_native_capability(self, vfs_no_audit):
        """GlobFindAlwaysAvailable: find works when native_text_search() returns None."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write(ns.id, "/a.txt", b"x", principal_id=p.id)
        await vfs_no_audit.write(ns.id, "/b.py", b"x", principal_id=p.id)

        results = (
            await vfs_no_audit.search(ns.id, "*.txt", scope="/", search_type=SearchType.FIND, principal_id=p.id)
        ).items
        assert {r.path for r in results} == {"/a.txt"}

    @pytest.mark.asyncio
    async def test_glob_not_routed_to_native_capability(self, vfs_no_audit):
        """GlobFindAlwaysAvailable: glob never queries native candidates even when the capability is present."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write(ns.id, "/a.py", b"x", principal_id=p.id)

        stub_nts = MagicMock()
        stub_nts.regex_candidates = AsyncMock(return_value=[])
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_no_audit._meta.native_text_search = lambda: stub_nts

        await vfs_no_audit.search(ns.id, "*.py", scope="/", search_type=SearchType.GLOB, principal_id=p.id)

        stub_nts.regex_candidates.assert_not_called()
        stub_nts.fulltext_candidates.assert_not_called()

    @pytest.mark.asyncio
    async def test_find_not_routed_to_native_capability(self, vfs_no_audit):
        """GlobFindAlwaysAvailable: find never queries native candidates even when the capability is present."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write(ns.id, "/a.py", b"x", principal_id=p.id)

        stub_nts = MagicMock()
        stub_nts.regex_candidates = AsyncMock(return_value=[])
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_no_audit._meta.native_text_search = lambda: stub_nts

        await vfs_no_audit.search(ns.id, "*.py", scope="/", search_type=SearchType.FIND, principal_id=p.id)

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
    neither the built-in GLOB/FIND/REGEX search nor the native regex path reads the field.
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
    async def test_match_mode_ignored_for_non_fulltext(self, vfs_no_audit, search_type, query, scope):
        """match_mode=ANY yields the same result set as no match_mode for GLOB/FIND/REGEX."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write(ns.id, "/src/a.py", b"hello world\n", principal_id=p.id)
        await vfs_no_audit.write(ns.id, "/src/b.txt", b"hello there\n", principal_id=p.id)

        default_results = (
            await vfs_no_audit.search(ns.id, query, scope=scope, search_type=search_type, principal_id=p.id)
        ).items
        any_results = (
            await vfs_no_audit.search(
                ns.id, query, scope=scope, search_type=search_type, principal_id=p.id, match_mode=FullTextMatchMode.ANY
            )
        ).items

        # Guard against a vacuous pass: each parametrization must match a real file, so the
        # equality below compares non-empty sets rather than {} == {}.
        assert default_results, f"{search_type.value} fixture should match at least one file"
        assert {r.path for r in any_results} == {r.path for r in default_results}


# ---------------------------------------------------------------------------
# SearchDispatchByCapability/MongoRegexDeferred
# ---------------------------------------------------------------------------


class TestMongoRegexDeferred:
    """Tests encoding the dispatch rule as implemented for a store with no native capability.

    Dispatch rule: absent native capability, fulltext → SearchTypeUnsupportedError;
    regex → the built-in brute-force search (guarded reader).
    """

    @pytest.mark.asyncio
    async def test_fulltext_without_capability_raises_unsupported(self, vfs_no_audit):
        """MongoRegexDeferred: fulltext raises SearchTypeUnsupportedError when no capability.

        Simulates a no-capability backend (e.g. MongoDB) by patching native_text_search()
        to return None on an otherwise-live VFS instance.
        """
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write(ns.id, "/doc.txt", b"hello world", principal_id=p.id)

        # Simulate a no-NativeTextSearch backend (e.g. MongoDB).
        vfs_no_audit._meta.native_text_search = lambda: None

        with pytest.raises(SearchTypeUnsupportedError, match="fulltext") as raised:
            await vfs_no_audit.search(ns.id, "hello", scope="/", search_type=SearchType.FULLTEXT, principal_id=p.id)

        # FulltextUnsupportedWithoutNativeCapability: the message names the capability, not a backend.
        assert "NativeTextSearch" in str(raised.value)
        assert not [
            name
            for name in (
                "MongoMetadataStore",
                "SQLiteMetadataStore",
                "PostgresMetadataStore",
                "SQLite",
                "PostgreSQL",
                "MongoDB",
            )
            if name in str(raised.value)
        ]

    @pytest.mark.asyncio
    async def test_regex_without_capability_uses_brute_force(self, vfs_no_audit):
        """MongoRegexDeferred: regex falls back to brute-force when no native capability.

        Simulates a no-capability backend by patching native_text_search() to return None.
        """
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write(ns.id, "/src/a.py", b"hello world\n", principal_id=p.id)
        await vfs_no_audit.write(ns.id, "/src/b.py", b"goodbye world\n", principal_id=p.id)

        # Simulate a no-NativeTextSearch backend (e.g. MongoDB).
        vfs_no_audit._meta.native_text_search = lambda: None

        results = (
            await vfs_no_audit.search(ns.id, "hello", scope="/", search_type=SearchType.REGEX, principal_id=p.id)
        ).items
        assert {r.path for r in results} == {"/src/a.py"}

    @pytest.mark.asyncio
    async def test_semantic_always_rejected(self, vfs_no_audit):
        """SEMANTIC search is rejected regardless of native capability."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        with pytest.raises(ValueError, match="semantic") as raised:
            await vfs_no_audit.search(ns.id, "meaning", scope="/", search_type=SearchType.SEMANTIC, principal_id=p.id)

        # UnknownCapabilityRejected: the message names the search types the VFS serves.
        assert all(name in str(raised.value) for name in ("find", "fulltext", "glob", "regex"))


# ---------------------------------------------------------------------------
# FindSearchPredicates tests — the built-in search level
# ---------------------------------------------------------------------------


class TestFindByNamePatternUnchanged:
    @pytest.mark.asyncio
    async def test_name_query_unchanged(self):
        """FindByNamePatternUnchanged: name-pattern find behaves as a plain name match."""
        provider = BuiltinSearch()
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
        provider = BuiltinSearch()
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
        provider = BuiltinSearch()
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
        provider = BuiltinSearch()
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
        provider = BuiltinSearch()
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
    async def test_size_min_boundary_is_inclusive(self):
        """Entries at the exact size_min boundary: ≥ is inclusive (min ≤ size ≤ max)."""
        provider = BuiltinSearch()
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
        now = utc_now()
        provider = BuiltinSearch()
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
        now = utc_now()
        provider = BuiltinSearch()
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
        provider = BuiltinSearch()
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
        provider = BuiltinSearch()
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
        provider = BuiltinSearch()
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
        provider = BuiltinSearch()
        now = utc_now()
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
        provider = BuiltinSearch()
        now = utc_now()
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
        """find_predicates=None is a name query only."""
        provider = BuiltinSearch()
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


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False], ids=["with-native-search", "without-native-search"])
@pytest.mark.parametrize("search_type", [SearchType.GLOB, SearchType.FIND], ids=["glob", "find"])
async def test_glob_and_find_page_in_path_order(vfs_no_audit, monkeypatch, native, search_type):
    """GlobAndFindPageInPathOrder: 250 selected files page as 100, 100, 50 in path order, each once."""
    if not native:
        monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    paths = [f"/data/f{i:03}.py" for i in range(250)]
    await seed_files(vfs_no_audit._meta, ns.id, dict.fromkeys(paths, "h"), indexed=False)
    await seed_files(vfs_no_audit._meta, ns.id, {"/data/other.txt": "h"}, indexed=False)

    pages, _ = await paging_properties.page_all(
        lambda **kw: vfs_no_audit.search(
            ns.id, "*.py", scope="/data/", search_type=search_type, principal_id=p.id, **kw
        ),
        100,
    )

    assert [len(page.items) for page in pages] == [100, 100, 50]
    assert [result.path for page in pages for result in page.items] == paths


@pytest.mark.asyncio
async def test_glob_page_work_bounded(vfs_no_audit, monkeypatch):
    """GlobPageWorkBounded: a 10-result page reads a bounded batch of files from the store."""
    monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await seed_files(vfs_no_audit._meta, ns.id, {f"/data/f{i:05}.py": "h" for i in range(10_000)}, indexed=False)
    batch_sizes = []
    list_search_files = vfs_no_audit._meta.list_search_files

    async def record_batch(*args, **kwargs):
        rows, has_more = await list_search_files(*args, **kwargs)
        batch_sizes.append(len(rows))
        return rows, has_more

    monkeypatch.setattr(vfs_no_audit._meta, "list_search_files", record_batch)
    blob_reads = count_blob_reads(vfs_no_audit, monkeypatch)

    page = await vfs_no_audit.search(
        ns.id, "*.py", scope="/data/", search_type=SearchType.GLOB, principal_id=p.id, limit=10
    )

    assert len(page.items) == 10
    assert page.next_cursor is not None
    assert len(blob_reads) == 0
    assert sum(batch_sizes) <= DEFAULT_PAGE_SIZE


@pytest.mark.asyncio
async def test_sparse_glob_last_page_scans_rest(vfs_no_audit, monkeypatch):
    """SparseGlobLastPageScansRest: when only the first 10 files match, the page proves it is the last."""
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await seed_files(vfs_no_audit._meta, ns.id, {f"/data/a{i}.py": "h" for i in range(10)}, indexed=False)
    await seed_files(vfs_no_audit._meta, ns.id, {f"/data/b{i:05}.txt": "h" for i in range(9_990)}, indexed=False)
    blob_reads = count_blob_reads(vfs_no_audit, monkeypatch)

    page = await vfs_no_audit.search(
        ns.id, "a*.py", scope="/data/", search_type=SearchType.GLOB, principal_id=p.id, limit=10
    )

    assert len(page.items) == 10
    assert page.next_cursor is None
    assert len(blob_reads) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("native", "search_type", "query"),
    [
        (native, search_type, query)
        for native in (True, False)
        for search_type, query in [
            (SearchType.GLOB, "**/*.py"),
            (SearchType.FIND, "*.py"),
            (SearchType.REGEX, "needle"),
            (SearchType.FULLTEXT, "needle"),
        ]
        # FULLTEXT has no brute-force path (FulltextUnsupportedWithoutNativeCapability).
        if native or search_type != SearchType.FULLTEXT
    ],
)
async def test_non_recursive_search_limited_to_direct_files(vfs_no_audit, monkeypatch, native, search_type, query):
    """NonRecursiveSearchLimitedToDirectFiles: recursive=False searches only the scope's direct files."""
    if not native:
        monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await vfs_no_audit.write(ns.id, "/src/a.py", b"needle\n", principal_id=p.id)
    await vfs_no_audit.write(ns.id, "/src/sub/b.py", b"needle\n", principal_id=p.id)

    page = await vfs_no_audit.search(
        ns.id, query, scope="/src/", search_type=search_type, principal_id=p.id, recursive=False
    )

    assert [result.path for result in page.items] == ["/src/a.py"]


#: Every search type with a query that matches ``needle`` files named ``*.py``, with and
#: without the store's native text search; FULLTEXT has no brute-force path.
_SCOPE_CASES = [
    (native, search_type, query)
    for native in (True, False)
    for search_type, query in [
        (SearchType.GLOB, "*.py"),
        (SearchType.GLOB, "**/*.py"),
        (SearchType.FIND, "*.py"),
        (SearchType.REGEX, "needle"),
        (SearchType.FULLTEXT, "needle"),
    ]
    if native or search_type != SearchType.FULLTEXT
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("native", "search_type", "query"), _SCOPE_CASES)
async def test_unslashed_scope_searches_the_directory(vfs_no_audit, monkeypatch, native, search_type, query):
    """UnslashedScopeIsADirectory: scope "/src" searches the directory /src/, never the sibling /srcfoo/."""
    if not native:
        monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await vfs_no_audit.write(ns.id, "/src/a.py", b"needle\n", principal_id=p.id)
    await vfs_no_audit.write(ns.id, "/srcfoo/b.py", b"needle\n", principal_id=p.id)

    unslashed = await vfs_no_audit.search(ns.id, query, scope="/src", search_type=search_type, principal_id=p.id)
    slashed = await vfs_no_audit.search(ns.id, query, scope="/src/", search_type=search_type, principal_id=p.id)

    assert [result.path for result in unslashed.items] == ["/src/a.py"]
    assert unslashed.items == slashed.items


@pytest.mark.asyncio
@pytest.mark.parametrize(("native", "search_type", "query"), _SCOPE_CASES)
async def test_scope_naming_a_readable_file_is_refused(vfs_no_audit, monkeypatch, native, search_type, query):
    """ScopeNamingReadableFileRefused: a scope that names a file the caller may read raises ValueError.

    It raises even when files also exist under the same path as a directory.
    """
    if not native:
        monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await vfs_no_audit.write(ns.id, "/src/a.py", b"needle\n", principal_id=p.id)
    await vfs_no_audit.write(ns.id, "/lib", b"needle\n", principal_id=p.id)
    await vfs_no_audit.write(ns.id, "/lib/c.py", b"needle\n", principal_id=p.id)

    for scope, directory in (("/src/a.py", "/src/"), ("/lib", "/")):
        with pytest.raises(ValueError, match=f"names the file {scope!r}.*{directory!r}"):
            await vfs_no_audit.search(ns.id, query, scope=scope, search_type=search_type, principal_id=p.id)


@pytest.mark.asyncio
async def test_slashed_scope_naming_a_file_is_an_empty_directory(vfs_no_audit):
    """A scope with a trailing slash never names a file: "/src/a.py/" is a directory that holds nothing."""
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await vfs_no_audit.write(ns.id, "/src/a.py", b"needle\n", principal_id=p.id)

    page = await vfs_no_audit.search(
        ns.id, "needle", scope="/src/a.py/", search_type=SearchType.REGEX, principal_id=p.id
    )

    assert (page.items, page.next_cursor) == ([], None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("native", "search_type", "query"), _SCOPE_CASES)
async def test_scope_naming_a_hidden_file_looks_missing(vfs_no_audit, monkeypatch, native, search_type, query):
    """ScopeNamingHiddenFileLooksMissing: a scope naming a file the caller may not read answers as a missing path does."""
    if not native:
        monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    ns, admin, reader = await admin_and_reader(
        vfs_no_audit,
        {"/": {"read"}, "/secret/": set()},
        namespace_name="scope-hidden",
        admin_name="scope-hidden-admin",
        reader_name="scope-hidden-reader",
    )
    await vfs_no_audit.write(ns.id, "/secret/plan.py", b"needle\n", principal_id=admin.id)

    hidden = await vfs_no_audit.search(
        ns.id, query, scope="/secret/plan.py", search_type=search_type, principal_id=reader.id
    )
    missing = await vfs_no_audit.search(
        ns.id, query, scope="/secret/nothing.py", search_type=search_type, principal_id=reader.id
    )

    assert (hidden.items, hidden.next_cursor) == (missing.items, missing.next_cursor) == ([], None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("native", "search_type", "query"), _SCOPE_CASES)
async def test_hidden_file_scope_searches_the_readable_directory_beneath(
    vfs_no_audit, monkeypatch, native, search_type, query
):
    """ScopeNamingHiddenFileLooksMissing: a hidden file at /src does not stop a search of the readable /src/.

    A grant on /src/ does not cover the file /src, so the reader sees /src/a.py but not /src.
    """
    if not native:
        monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    ns, admin, reader = await admin_and_reader(
        vfs_no_audit,
        {"/src/": {"read"}},
        namespace_name="scope-hidden-parent",
        admin_name="scope-hidden-parent-admin",
        reader_name="scope-hidden-parent-reader",
    )
    await vfs_no_audit.write(ns.id, "/src", b"needle\n", principal_id=admin.id)
    await vfs_no_audit.write(ns.id, "/src/a.py", b"needle\n", principal_id=admin.id)

    page = await vfs_no_audit.search(ns.id, query, scope="/src", search_type=search_type, principal_id=reader.id)

    assert [result.path for result in page.items] == ["/src/a.py"]


@pytest.mark.asyncio
async def test_deleted_file_scope_searches_the_directory(vfs_no_audit):
    """A deleted file is not a file: scope /old searches /old/ without refusal."""
    ns, admin = await self_admin(
        vfs_no_audit, {"admin", "read", "write", "delete"}, admin_name="old-admin", namespace_name="scope-deleted"
    )
    await vfs_no_audit.write(ns.id, "/old", b"needle\n", principal_id=admin.id)
    await vfs_no_audit.write(ns.id, "/old/a.py", b"needle\n", principal_id=admin.id)
    await vfs_no_audit.delete(ns.id, "/old", principal_id=admin.id)

    page = await vfs_no_audit.search(ns.id, "*.py", scope="/old", search_type=SearchType.GLOB, principal_id=admin.id)

    assert [result.path for result in page.items] == ["/old/a.py"]


@pytest.mark.asyncio
async def test_trash_entry_scope_follows_trash_visibility(vfs_no_audit):
    """A trash entry as the scope is refused for a reader of its former path and looks missing to anyone else."""
    ns, admin = await self_admin(
        vfs_no_audit, {"admin", "read", "write", "delete"}, admin_name="trash-admin", namespace_name="scope-trash"
    )
    await vfs_no_audit.write(ns.id, "/source.md", b"source\n", principal_id=admin.id)
    await vfs_no_audit.write(ns.id, "/secret/plan.md", b"needle\n", principal_id=admin.id)
    occupant = await vfs_no_audit.stat(ns.id, "/secret/plan.md", principal_id=admin.id)
    await vfs_no_audit.move(ns.id, "/source.md", "/secret/plan.md", principal_id=admin.id, replace=True)
    trash_path = f"/.trash/{occupant.id}/plan.md"
    former_path_reader = await vfs_no_audit.create_principal("former-path-reader")
    trash_prefix_reader = await vfs_no_audit.create_principal("trash-prefix-reader")
    for principal, prefix in ((former_path_reader, "/secret/"), (trash_prefix_reader, "/.trash/")):
        await vfs_no_audit.grant(
            granter_id=admin.id,
            target_principal_id=principal.id,
            namespace_id=ns.id,
            path_prefix=prefix,
            operations={"read"},
        )

    with pytest.raises(ValueError, match="names the file"):
        await vfs_no_audit.search(
            ns.id, "*", scope=trash_path, search_type=SearchType.GLOB, principal_id=former_path_reader.id
        )
    hidden = await vfs_no_audit.search(
        ns.id, "*", scope=trash_path, search_type=SearchType.GLOB, principal_id=trash_prefix_reader.id
    )
    missing = await vfs_no_audit.search(
        ns.id,
        "*",
        scope="/.trash/no-such-entry/plan.md",
        search_type=SearchType.GLOB,
        principal_id=trash_prefix_reader.id,
    )

    assert (hidden.items, hidden.next_cursor) == (missing.items, missing.next_cursor) == ([], None)


@pytest.mark.asyncio
async def test_scope_naming_a_readable_file_is_refused_on_a_cursor_page(vfs_no_audit):
    """ScopeNamingReadableFileRefused holds on every page: a file created at the scope between pages is refused."""
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    for path in ("/src/a.py", "/src/b.py"):
        await vfs_no_audit.write(ns.id, path, b"needle\n", principal_id=p.id)
    first = await vfs_no_audit.search(
        ns.id, "*.py", scope="/src", search_type=SearchType.GLOB, principal_id=p.id, limit=1
    )
    await vfs_no_audit.write(ns.id, "/src", b"needle\n", principal_id=p.id)

    with pytest.raises(ValueError, match="names the file"):
        await vfs_no_audit.search(
            ns.id, "*.py", scope="/src", search_type=SearchType.GLOB, principal_id=p.id, cursor=first.next_cursor
        )


@pytest.mark.asyncio
async def test_argument_errors_precede_the_file_scope_refusal(vfs_no_audit, monkeypatch):
    """A bad limit, a malformed cursor, or an unservable search type is reported before the scope is checked for a file."""
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await vfs_no_audit.write(ns.id, "/src/a.py", b"needle\n", principal_id=p.id)

    with pytest.raises(ValueError, match="limit must be"):
        await vfs_no_audit.search(
            ns.id, "*", scope="/src/a.py", search_type=SearchType.GLOB, principal_id=p.id, limit=0
        )
    with pytest.raises(ValueError, match="invalid cursor"):
        await vfs_no_audit.search(
            ns.id, "*", scope="/src/a.py", search_type=SearchType.GLOB, principal_id=p.id, cursor="not-a-cursor"
        )
    monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    with pytest.raises(SearchTypeUnsupportedError):
        await vfs_no_audit.search(ns.id, "x", scope="/src/a.py", search_type=SearchType.FULLTEXT, principal_id=p.id)


def test_builtin_search_is_not_a_public_seam():
    """SearchDispatchByCapability: the built-in search is internal; no setting or argument selects one."""
    import importlib

    from vfs.config import VFSConfig
    import vfs.protocols.search as search_protocols

    assert not hasattr(search_protocols, "SearchProvider")
    with pytest.raises(ImportError):
        importlib.import_module("vfs.search.default")
    assert not [name for name in inspect.signature(VFS.search).parameters if "provider" in name]
    assert "search_providers" not in VFSConfig.model_fields


@pytest.mark.asyncio
async def test_store_without_capability_needs_no_native_operations(tmp_path, monkeypatch):
    """StoreWithoutCapabilityNeedsNoNativeOperations: GLOB, FIND, and REGEX page to the end over a protocol-only store."""
    import blake3
    from tests.protocol_only_stores import ProtocolOnlyBlobStore, ProtocolOnlyMetadataStore

    from vfs.config import VFSConfig

    vfs = VFS(
        VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path / 'unused.db'}",
            blob_store_uri=f"file:///{tmp_path / 'unused'}/",
            blob_cache_enabled=False,
            otel_enabled=False,
            page_size=2,
        )
    )
    vfs._meta = ProtocolOnlyMetadataStore(tmp_path / "meta.db")
    vfs._blob = ProtocolOnlyBlobStore(tmp_path / "blobs")
    await vfs.initialize()
    try:
        ns, _, p = await _agent_with_read_write(vfs)
        contents = {f"/src/f{i}.py": f"needle {i}\n".encode() for i in range(5)}
        for path, content in contents.items():
            await vfs.write(ns.id, path, content, principal_id=p.id)
        blob_reads = count_blob_reads(vfs, monkeypatch)

        for search_type, query in ((SearchType.GLOB, "*.py"), (SearchType.FIND, "*.py"), (SearchType.REGEX, "needle")):
            found, pages, cursor = [], 0, None
            while True:
                page = await vfs.search(
                    ns.id, query, scope="/src/", search_type=search_type, principal_id=p.id, cursor=cursor
                )
                found += [result.path for result in page.items]
                pages += 1
                cursor = page.next_cursor
                if cursor is None:
                    break
            assert (sorted(found), pages > 1) == (sorted(contents), True), search_type

        hashes = {blake3.blake3(content).hexdigest() for content in contents.values()}
        assert set(blob_reads) == hashes, "the REGEX search read every file through the guarded reader"
    finally:
        await vfs.close()
