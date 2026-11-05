"""Tests for NativeTextSearch capability routing and find_predicates matching.

Covers:
  SearchDispatchByCapability/NativeCapabilityServesRegex
  SearchDispatchByCapability/GlobFindAlwaysAvailable
  SearchDispatchByCapability/RegexFallbackToBruteForce
  SearchDispatchByCapability/FulltextUnsupportedWithoutNativeCapability
  FindSearchPredicates/FindByNamePattern
  FindSearchPredicates/FindBySizeRange
  FindSearchPredicates/FindByModifiedTime
  FindSearchPredicates/FindByType
  FindSearchPredicates/FindConjunctivePredicates

Dispatch tests (NativeCapabilityServesRegex, GlobFindAlwaysAvailable,
RegexFallbackToBruteForce, FulltextUnsupportedWithoutNativeCapability) go through the full VFS backed by a SQLite file in tmp_path.
Find-predicates tests exercise the built-in search directly.

Dispatch rule: absent a native capability (``native_text_search()`` returns None, as
for MongoDB), fulltext raises SearchTypeUnsupportedError and regex falls back to the
built-in brute-force search (succeeds within its read budget).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import functools
import hashlib
import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest
from tests import paging_properties
from tests.access_search_contract import assert_names_capability_only
from tests.bulk_seed import seed_files
from tests.store_builders import utc_now
from tests.store_probes import count_blob_reads
from tests.vfs_world import (
    admin_and_agent,
    admin_and_reader,
    displace_secret,
    secret_reader_and_outsider,
    self_admin,
)

from vfs.errors import PathRefusedError, SearchTypeUnsupportedError
from vfs.models import FullTextMatchMode, SearchType
from vfs.paging import DEFAULT_PAGE_SIZE
from vfs.protocols.search import FindPredicates, NativeTextSearch
from vfs.search._builtin import find_search
from vfs.search._types import SearchMetaEntry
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


def _call_arguments(method, *, stub_method: AsyncMock) -> dict:
    """Return the stub's last call bound to ``method``'s signature, keyed by parameter name."""
    call = stub_method.call_args
    return inspect.signature(method).bind(None, *call.args, **call.kwargs).arguments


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
        path=path,
        content_hash=ch,
        size=size if size is not None else len(content),
        updated_at=updated_at or utc_now(),
        version_number=1,
        is_deleted=is_deleted,
    )


# ---------------------------------------------------------------------------
# VFS fixture for dispatch tests
# ---------------------------------------------------------------------------


async def _agent_with_read_write(vfs: VFS) -> tuple:
    """Return ``(namespace, admin, agent)``; the agent may read and write ``/``."""
    return await admin_and_agent(vfs, operations={"read", "write"})


# ---------------------------------------------------------------------------
# SearchDispatchByCapability/NativeCapabilityServesRegex
# ---------------------------------------------------------------------------


class TestNativeCapabilityServesRegex:
    @pytest.mark.asyncio
    async def test_regex_over_fresh_artifacts_is_served_without_blob_reads(self, vfs_nts, monkeypatch):
        """NativeCapabilityServesRegex: regex over fresh artifacts returns the match and reads no blob."""
        ns, _, p = await _agent_with_read_write(vfs_nts)
        await vfs_nts.write("/src/a.py", namespace_id=ns.id, data=b"hello world", principal_id=p.id)
        await vfs_nts.write("/src/b.py", namespace_id=ns.id, data=b"goodbye", principal_id=p.id)
        blob_reads = count_blob_reads(vfs_nts, monkeypatch=monkeypatch)

        results = (
            await vfs_nts.search(
                "hello", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=p.id
            )
        ).items

        assert [(r.path, r.line_number, r.match_context) for r in results] == [("/src/a.py", 1, "hello world")]
        assert blob_reads == []

    @pytest.mark.asyncio
    async def test_fulltext_routed_to_native_capability(self, vfs_no_audit):
        """Fulltext routes to the capability's candidate query when the capability is present."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write("/doc.txt", namespace_id=ns.id, data=b"content", principal_id=p.id)

        stub_nts = _stub_nts(vfs_no_audit._meta.native_text_search())
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_no_audit._meta.native_text_search = lambda: stub_nts

        await vfs_no_audit.search(
            "content", namespace_id=ns.id, scope="/", search_type=SearchType.FULLTEXT, principal_id=p.id
        )

        stub_nts.fulltext_candidates.assert_called_once()
        assert (
            _call_arguments(NativeTextSearch.fulltext_candidates, stub_method=stub_nts.fulltext_candidates)["query"]
            == "content"
        )

    @pytest.mark.asyncio
    async def test_match_mode_any_reaches_the_candidate_query(self, vfs_no_audit):
        """vfs.search(FULLTEXT, match_mode=ANY) threads ANY through to fulltext_candidates."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write("/doc.txt", namespace_id=ns.id, data=b"hello s3", principal_id=p.id)

        stub_nts = _stub_nts(vfs_no_audit._meta.native_text_search())
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_no_audit._meta.native_text_search = lambda: stub_nts

        await vfs_no_audit.search(
            "hello s3",
            namespace_id=ns.id,
            scope="/",
            search_type=SearchType.FULLTEXT,
            principal_id=p.id,
            match_mode=FullTextMatchMode.ANY,
        )

        assert (
            _call_arguments(NativeTextSearch.fulltext_candidates, stub_method=stub_nts.fulltext_candidates)[
                "match_mode"
            ]
            == FullTextMatchMode.ANY
        )

    @pytest.mark.asyncio
    async def test_match_mode_defaults_to_all_in_the_candidate_query(self, vfs_no_audit):
        """FulltextMatchModeDefaultIsAll (threading): vfs.search without match_mode sends ALL."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write("/doc.txt", namespace_id=ns.id, data=b"hello s3", principal_id=p.id)

        stub_nts = _stub_nts(vfs_no_audit._meta.native_text_search())
        stub_nts.fulltext_candidates = AsyncMock(return_value=[])
        vfs_no_audit._meta.native_text_search = lambda: stub_nts

        await vfs_no_audit.search(
            "hello s3", namespace_id=ns.id, scope="/", search_type=SearchType.FULLTEXT, principal_id=p.id
        )

        assert (
            _call_arguments(NativeTextSearch.fulltext_candidates, stub_method=stub_nts.fulltext_candidates)[
                "match_mode"
            ]
            == FullTextMatchMode.ALL
        )

    @pytest.mark.asyncio
    async def test_candidate_query_receives_scope_and_read_rules(self, vfs_no_audit):
        """The candidate query is scoped and pruned in the store: it receives the scope, the
        principal's read rules, and the non-recursive parent path."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write("/src/a.py", namespace_id=ns.id, data=b"x", principal_id=p.id)

        stub_nts = _stub_nts(vfs_no_audit._meta.native_text_search())
        stub_nts.regex_candidates = AsyncMock(return_value=[])
        vfs_no_audit._meta.native_text_search = lambda: stub_nts

        await vfs_no_audit.search(
            "xyz", namespace_id=ns.id, scope="/src/", search_type=SearchType.REGEX, principal_id=p.id, recursive=False
        )

        arguments = _call_arguments(NativeTextSearch.regex_candidates, stub_method=stub_nts.regex_candidates)
        assert (arguments["namespace_id"], arguments["scope"]) == (ns.id, "/src/")
        assert [rule.path_prefix for rule in arguments["read_rules"]] == ["/"]
        assert arguments["parent_dir"] == "/src/"


# ---------------------------------------------------------------------------
# SearchDispatchByCapability/GlobFindAlwaysAvailable
# ---------------------------------------------------------------------------


class TestGlobFindAlwaysAvailable:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("native", [True, False], ids=["with-native-search", "without-native-search"])
    @pytest.mark.parametrize(
        ("search_type", "expected"),
        [(SearchType.GLOB, ["/src/a.py"]), (SearchType.FIND, ["/src/a.py", "/src/sub/c.py"])],
        ids=["glob", "find"],
    )
    async def test_glob_and_find_served_from_metadata_without_blob_reads(
        self, vfs_no_audit, monkeypatch, native, search_type, expected
    ):
        """GlobFindAlwaysAvailable: with or without the native capability, glob and find return the matching paths and read no blob."""
        if not native:
            monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        for path in ("/src/a.py", "/src/b.txt", "/src/sub/c.py"):
            await vfs_no_audit.write(path, namespace_id=ns.id, data=b"x", principal_id=p.id)
        blob_reads = count_blob_reads(vfs_no_audit, monkeypatch=monkeypatch)

        page = await vfs_no_audit.search(
            "*.py", namespace_id=ns.id, scope="/src/", search_type=search_type, principal_id=p.id
        )

        assert [r.path for r in page.items] == expected
        assert blob_reads == []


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
        await vfs_no_audit.write("/src/a.py", namespace_id=ns.id, data=b"hello world\n", principal_id=p.id)
        await vfs_no_audit.write("/src/b.txt", namespace_id=ns.id, data=b"hello there\n", principal_id=p.id)

        default_results = (
            await vfs_no_audit.search(
                query, namespace_id=ns.id, scope=scope, search_type=search_type, principal_id=p.id
            )
        ).items
        any_results = (
            await vfs_no_audit.search(
                query,
                namespace_id=ns.id,
                scope=scope,
                search_type=search_type,
                principal_id=p.id,
                match_mode=FullTextMatchMode.ANY,
            )
        ).items

        # Guard against a vacuous pass: each parametrization must match a real file, so the
        # equality below compares non-empty sets rather than {} == {}.
        assert default_results, f"{search_type.value} fixture should match at least one file"
        assert {r.path for r in any_results} == {r.path for r in default_results}


# ---------------------------------------------------------------------------
# SearchDispatchByCapability/MongoRegexDeferred
# ---------------------------------------------------------------------------


class TestDispatchWithoutNativeCapability:
    """Tests encoding the dispatch rule as implemented for a store with no native capability.

    Dispatch rule: absent native capability, fulltext → SearchTypeUnsupportedError;
    regex → the built-in brute-force search.
    """

    @pytest.mark.asyncio
    async def test_fulltext_without_capability_raises_unsupported(self, vfs_no_audit):
        """FulltextUnsupportedWithoutNativeCapability: fulltext raises SearchTypeUnsupportedError when no capability.

        Simulates a no-capability backend (e.g. MongoDB) by patching native_text_search()
        to return None on an otherwise-live VFS instance.
        """
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write("/doc.txt", namespace_id=ns.id, data=b"hello world", principal_id=p.id)

        # Simulate a no-NativeTextSearch backend (e.g. MongoDB).
        vfs_no_audit._meta.native_text_search = lambda: None

        with pytest.raises(SearchTypeUnsupportedError, match="fulltext") as raised:
            await vfs_no_audit.search(
                "hello", namespace_id=ns.id, scope="/", search_type=SearchType.FULLTEXT, principal_id=p.id
            )

        # FulltextUnsupportedWithoutNativeCapability: the message names the capability, not a backend.
        assert_names_capability_only(str(raised.value))

    @pytest.mark.asyncio
    async def test_regex_without_capability_uses_brute_force(self, vfs_no_audit):
        """RegexFallbackToBruteForce: without the native capability, a regex search returns its matches by brute force.

        Simulates a no-capability backend by patching native_text_search() to return None.
        """
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        await vfs_no_audit.write("/src/a.py", namespace_id=ns.id, data=b"hello world\n", principal_id=p.id)
        await vfs_no_audit.write("/src/b.py", namespace_id=ns.id, data=b"goodbye world\n", principal_id=p.id)

        # Simulate a no-NativeTextSearch backend (e.g. MongoDB).
        vfs_no_audit._meta.native_text_search = lambda: None

        results = (
            await vfs_no_audit.search(
                "hello", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=p.id
            )
        ).items
        assert {r.path for r in results} == {"/src/a.py"}

    @pytest.mark.asyncio
    async def test_semantic_always_rejected(self, vfs_no_audit):
        """SEMANTIC search is rejected regardless of native capability."""
        ns, _, p = await _agent_with_read_write(vfs_no_audit)
        with pytest.raises(ValueError, match="semantic") as raised:
            await vfs_no_audit.search(
                "meaning", namespace_id=ns.id, scope="/", search_type=SearchType.SEMANTIC, principal_id=p.id
            )

        # UnknownCapabilityRejected: the message names the search types the VFS serves.
        assert all(name in str(raised.value) for name in ("find", "fulltext", "glob", "regex"))


# ---------------------------------------------------------------------------
# FindSearchPredicates tests — the built-in search level
# ---------------------------------------------------------------------------


class TestFindByNamePattern:
    def test_name_query_unchanged(self):
        """FindByNamePattern: name-pattern find behaves as a plain name match."""
        entries = [
            _entry("/a.py"),
            _entry("/b.txt"),
            _entry("/sub/c.py"),
        ]
        results = find_search(entries, query="*.py", find_predicates=None)
        assert {r.path for r in results} == {"/a.py", "/sub/c.py"}

    def test_find_predicates_name_matches_same_as_query(self):
        """FindByNamePattern: find_predicates.name gives same results as query."""
        entries = [
            _entry("/a.py"),
            _entry("/b.txt"),
            _entry("/sub/c.py"),
        ]
        # Use query="*" (match all) and filter by find_predicates.name
        results = find_search(entries, query="*", find_predicates=FindPredicates(name="*.py"))
        assert {r.path for r in results} == {"/a.py", "/sub/c.py"}


class TestFindBySizeRange:
    def test_size_range_filters_entries(self):
        """FindBySizeRange: only entries within [size_min, size_max] are returned."""
        entries = [
            _entry("/small.txt", size=100),
            _entry("/medium.txt", size=5_000),
            _entry("/large.txt", size=50_000),
        ]
        results = find_search(entries, query="*", find_predicates=FindPredicates(size_min=1_000, size_max=10_000))
        assert {r.path for r in results} == {"/medium.txt"}

    def test_size_min_alone_excludes_smaller_files(self):
        """FindBySizeRange: size_min alone excludes the files smaller than it."""
        entries = [_entry("/a.txt", size=100), _entry("/b.txt", size=10_000)]
        results = find_search(entries, query="*", find_predicates=FindPredicates(size_min=500))
        assert {r.path for r in results} == {"/b.txt"}

    def test_size_max_alone_excludes_larger_files(self):
        """FindBySizeRange: size_max alone excludes the files larger than it."""
        entries = [_entry("/a.txt", size=100), _entry("/b.txt", size=10_000)]
        results = find_search(entries, query="*", find_predicates=FindPredicates(size_max=500))
        assert {r.path for r in results} == {"/a.txt"}

    def test_file_of_exactly_size_min_is_included(self):
        """FindBySizeRange: a file whose size equals size_min is included (min ≤ size ≤ max)."""
        entries = [_entry("/a.txt", size=1_000), _entry("/b.txt", size=999)]
        results = find_search(entries, query="*", find_predicates=FindPredicates(size_min=1_000))
        # a.txt has size == size_min: should be included (not < size_min)
        assert {r.path for r in results} == {"/a.txt"}


NAIVE_BOUND = datetime(2026, 10, 17, 10, 0)


class TestFindByModifiedTime:
    @pytest.mark.parametrize(
        "build",
        [
            pytest.param(lambda: FindPredicates(mtime_after=NAIVE_BOUND), id="mtime_after"),
            pytest.param(lambda: FindPredicates(mtime_before=NAIVE_BOUND), id="mtime_before"),
        ],
    )
    def test_naive_time_bound_refused(self, build):
        """NaiveTimeBoundRefused: a bound with no timezone raises ValueError before any search runs."""
        with pytest.raises(ValueError, match="timezone"):
            build()

    @pytest.mark.asyncio
    async def test_offset_time_bound_compared(self, vfs_no_audit):
        """OffsetTimeBoundCompared: a bound at +02:00 is the same instant in UTC."""
        ns, _admin, agent = await admin_and_agent(vfs_no_audit, operations={"read", "write"})
        await vfs_no_audit.write("/src/a.txt", namespace_id=ns.id, data=b"a", principal_id=agent.id)
        written = (await vfs_no_audit.stat("/src/a.txt", namespace_id=ns.id, principal_id=agent.id)).updated_at
        bound = (written - timedelta(minutes=30)).astimezone(timezone(timedelta(hours=2)))

        predicates = FindPredicates(mtime_after=bound)
        page = await vfs_no_audit.search(
            "*",
            namespace_id=ns.id,
            scope="/src/",
            search_type=SearchType.FIND,
            find_predicates=predicates,
            principal_id=agent.id,
        )

        assert predicates.mtime_after is not None
        assert predicates.mtime_after.utcoffset() == timedelta(0)
        assert [hit.path for hit in page.items] == ["/src/a.txt"]

    def test_mtime_after_filters_old_entries(self):
        """FindByModifiedTime: mtime_after returns only entries modified after the threshold."""
        now = utc_now()
        entries = [
            _entry("/recent.txt", updated_at=now - timedelta(hours=2)),
            _entry("/yesterday.txt", updated_at=now - timedelta(days=1)),
            _entry("/old.txt", updated_at=now - timedelta(days=30)),
        ]
        threshold = now - timedelta(hours=24)
        results = find_search(entries, query="*", find_predicates=FindPredicates(mtime_after=threshold))
        # Only /recent.txt is strictly after now-24h (yesterday is at exactly the threshold)
        assert {r.path for r in results} == {"/recent.txt"}

    def test_mtime_before_filters_recent_entries(self):
        """FindByModifiedTime: mtime_before returns only entries modified before the threshold."""
        now = utc_now()
        entries = [
            _entry("/recent.txt", updated_at=now - timedelta(hours=2)),
            _entry("/old.txt", updated_at=now - timedelta(days=7)),
        ]
        threshold = now - timedelta(hours=12)
        results = find_search(entries, query="*", find_predicates=FindPredicates(mtime_before=threshold))
        assert {r.path for r in results} == {"/old.txt"}


class TestFindByType:
    def test_type_file_excludes_tombstones(self):
        """FindByType: type='file' returns only non-deleted entries."""
        entries = [
            _entry("/live.py", is_deleted=False),
            _entry("/dead.py", is_deleted=True),
        ]
        results = find_search(entries, query="*", find_predicates=FindPredicates(type="file"))
        assert {r.path for r in results} == {"/live.py"}

    def test_type_tombstone_excludes_live_entries(self):
        """FindByType: type='tombstone' returns only deleted entries."""
        entries = [
            _entry("/live.py", is_deleted=False),
            _entry("/dead.py", is_deleted=True),
        ]
        results = find_search(entries, query="*", find_predicates=FindPredicates(type="tombstone"))
        assert {r.path for r in results} == {"/dead.py"}

    def test_type_none_returns_all(self):
        """FindByType: type=None (default) includes both live and deleted entries."""
        entries = [
            _entry("/live.py", is_deleted=False),
            _entry("/dead.py", is_deleted=True),
        ]
        results = find_search(entries, query="*", find_predicates=FindPredicates(type=None))
        assert {r.path for r in results} == {"/live.py", "/dead.py"}


class TestFindConjunctivePredicates:
    def test_name_and_size_max_both_apply(self):
        """FindConjunctivePredicates: name pattern AND size_max applied conjunctively."""
        now = utc_now()
        entries = [
            _entry("/src/a.py", size=500, updated_at=now - timedelta(minutes=10)),
            _entry("/src/b.py", size=50_000, updated_at=now - timedelta(days=30)),
            _entry("/data/c.txt", size=500, updated_at=now - timedelta(minutes=10)),
        ]
        results = find_search(entries, query="*", find_predicates=FindPredicates(name="*.py", size_max=10_000))
        # /src/a.py: *.py ✓, size 500 ≤ 10_000 ✓ → included
        # /src/b.py: *.py ✓, size 50_000 > 10_000 ✗ → excluded
        # /data/c.txt: *.py ✗ → excluded
        assert {r.path for r in results} == {"/src/a.py"}

    def test_one_failing_predicate_excludes_the_file(self):
        """FindConjunctivePredicates: every set predicate must match; one failing predicate excludes the file."""
        now = utc_now()
        entries = [
            # matches name and size but not mtime
            _entry("/a.py", size=100, updated_at=now - timedelta(days=5)),
            # matches name and mtime but not size
            _entry("/b.py", size=10_000, updated_at=now - timedelta(hours=1)),
            # matches all
            _entry("/c.py", size=100, updated_at=now - timedelta(hours=1)),
        ]
        results = find_search(
            entries,
            query="*",
            find_predicates=FindPredicates(name="*.py", size_max=500, mtime_after=now - timedelta(hours=12)),
        )
        assert {r.path for r in results} == {"/c.py"}

    def test_no_predicates_matches_on_name_alone(self):
        """find_predicates=None is a name query only."""
        entries = [
            _entry("/a.py"),
            _entry("/b.txt"),
        ]
        results = find_search(entries, query="*", find_predicates=None)
        assert {r.path for r in results} == {"/a.py", "/b.txt"}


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
    await seed_files(vfs_no_audit._meta, namespace_id=ns.id, paths_to_hashes=dict.fromkeys(paths, "h"), indexed=False)
    await seed_files(vfs_no_audit._meta, namespace_id=ns.id, paths_to_hashes={"/data/other.txt": "h"}, indexed=False)

    pages, _ = await paging_properties.page_all(
        lambda **kw: vfs_no_audit.search(
            "*.py", namespace_id=ns.id, scope="/data/", search_type=search_type, principal_id=p.id, **kw
        ),
        page_size=100,
    )

    assert [len(page.items) for page in pages] == [100, 100, 50]
    assert [result.path for page in pages for result in page.items] == paths


@pytest.mark.asyncio
async def test_glob_page_work_bounded(vfs_no_audit, monkeypatch):
    """GlobPageWorkBounded: a 10-result page reads a bounded batch of files from the store."""
    monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await seed_files(
        vfs_no_audit._meta,
        namespace_id=ns.id,
        paths_to_hashes={f"/data/f{i:05}.py": "h" for i in range(10_000)},
        indexed=False,
    )
    batch_sizes = []
    list_search_files = vfs_no_audit._meta.list_search_files

    async def record_batch(*args, **kwargs):
        rows, has_more = await list_search_files(*args, **kwargs)
        batch_sizes.append(len(rows))
        return rows, has_more

    monkeypatch.setattr(vfs_no_audit._meta, "list_search_files", record_batch)
    blob_reads = count_blob_reads(vfs_no_audit, monkeypatch=monkeypatch)

    page = await vfs_no_audit.search(
        "*.py", namespace_id=ns.id, scope="/data/", search_type=SearchType.GLOB, principal_id=p.id, limit=10
    )

    assert len(page.items) == 10
    assert page.next_cursor is not None
    assert len(blob_reads) == 0
    assert batch_sizes, "the page enumerated files through the store"
    assert sum(batch_sizes) <= DEFAULT_PAGE_SIZE


@pytest.mark.asyncio
async def test_sparse_glob_last_page_scans_rest(vfs_no_audit, monkeypatch):
    """SparseGlobLastPageScansRest: when only the first 10 files match, the page proves it is the last."""
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await seed_files(
        vfs_no_audit._meta,
        namespace_id=ns.id,
        paths_to_hashes={f"/data/a{i}.py": "h" for i in range(10)},
        indexed=False,
    )
    await seed_files(
        vfs_no_audit._meta,
        namespace_id=ns.id,
        paths_to_hashes={f"/data/b{i:05}.txt": "h" for i in range(9_990)},
        indexed=False,
    )
    blob_reads = count_blob_reads(vfs_no_audit, monkeypatch=monkeypatch)

    page = await vfs_no_audit.search(
        "a*.py", namespace_id=ns.id, scope="/data/", search_type=SearchType.GLOB, principal_id=p.id, limit=10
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
    await vfs_no_audit.write("/src/a.py", namespace_id=ns.id, data=b"needle\n", principal_id=p.id)
    await vfs_no_audit.write("/src/sub/b.py", namespace_id=ns.id, data=b"needle\n", principal_id=p.id)

    page = await vfs_no_audit.search(
        query, namespace_id=ns.id, scope="/src/", search_type=search_type, principal_id=p.id, recursive=False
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
    await vfs_no_audit.write("/src/a.py", namespace_id=ns.id, data=b"needle\n", principal_id=p.id)
    await vfs_no_audit.write("/srcfoo/b.py", namespace_id=ns.id, data=b"needle\n", principal_id=p.id)

    unslashed = await vfs_no_audit.search(
        query, namespace_id=ns.id, scope="/src", search_type=search_type, principal_id=p.id
    )
    slashed = await vfs_no_audit.search(
        query, namespace_id=ns.id, scope="/src/", search_type=search_type, principal_id=p.id
    )

    assert [result.path for result in unslashed.items] == ["/src/a.py"]
    assert unslashed.items == slashed.items


@pytest.mark.asyncio
@pytest.mark.parametrize(("native", "search_type", "query"), _SCOPE_CASES)
async def test_scope_naming_a_readable_file_is_refused(vfs_no_audit, monkeypatch, native, search_type, query):
    """ScopeNamingReadableFileRefused: a scope that names a file the caller may read raises PathRefusedError.

    It raises even when files also exist under the same path as a directory.
    """
    if not native:
        monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await vfs_no_audit.write("/src/a.py", namespace_id=ns.id, data=b"needle\n", principal_id=p.id)
    await vfs_no_audit.write("/lib", namespace_id=ns.id, data=b"needle\n", principal_id=p.id)
    await vfs_no_audit.write("/lib/c.py", namespace_id=ns.id, data=b"needle\n", principal_id=p.id)

    for scope, directory in (("/src/a.py", "/src/"), ("/lib", "/")):
        with pytest.raises(PathRefusedError, match=f"names the file {scope!r}.*{directory!r}"):
            await vfs_no_audit.search(
                query, namespace_id=ns.id, scope=scope, search_type=search_type, principal_id=p.id
            )


@pytest.mark.asyncio
async def test_slashed_scope_naming_a_file_is_an_empty_directory(vfs_no_audit):
    """A scope with a trailing slash never names a file: "/src/a.py/" is a directory that holds nothing."""
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await vfs_no_audit.write("/src/a.py", namespace_id=ns.id, data=b"needle\n", principal_id=p.id)

    page = await vfs_no_audit.search(
        "needle", namespace_id=ns.id, scope="/src/a.py/", search_type=SearchType.REGEX, principal_id=p.id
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
        grants={"/": {"read"}, "/secret/": set()},
        namespace_name="scope-hidden",
        admin_name="scope-hidden-admin",
        reader_name="scope-hidden-reader",
    )
    await vfs_no_audit.write("/secret/plan.py", namespace_id=ns.id, data=b"needle\n", principal_id=admin.id)

    hidden = await vfs_no_audit.search(
        query, namespace_id=ns.id, scope="/secret/plan.py", search_type=search_type, principal_id=reader.id
    )
    missing = await vfs_no_audit.search(
        query, namespace_id=ns.id, scope="/secret/nothing.py", search_type=search_type, principal_id=reader.id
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
        grants={"/src/": {"read"}},
        namespace_name="scope-hidden-parent",
        admin_name="scope-hidden-parent-admin",
        reader_name="scope-hidden-parent-reader",
    )
    await vfs_no_audit.write("/src", namespace_id=ns.id, data=b"needle\n", principal_id=admin.id)
    await vfs_no_audit.write("/src/a.py", namespace_id=ns.id, data=b"needle\n", principal_id=admin.id)

    page = await vfs_no_audit.search(
        query, namespace_id=ns.id, scope="/src", search_type=search_type, principal_id=reader.id
    )

    assert [result.path for result in page.items] == ["/src/a.py"]


@pytest.mark.asyncio
async def test_deleted_file_scope_searches_the_directory(vfs_no_audit):
    """A deleted file is not a file: scope /old searches /old/ without refusal."""
    ns, admin = await self_admin(
        vfs_no_audit,
        operations={"admin", "read", "write", "delete"},
        admin_name="old-admin",
        namespace_name="scope-deleted",
    )
    await vfs_no_audit.write("/old", namespace_id=ns.id, data=b"needle\n", principal_id=admin.id)
    await vfs_no_audit.write("/old/a.py", namespace_id=ns.id, data=b"needle\n", principal_id=admin.id)
    await vfs_no_audit.delete("/old", namespace_id=ns.id, principal_id=admin.id)

    page = await vfs_no_audit.search(
        "*.py", namespace_id=ns.id, scope="/old", search_type=SearchType.GLOB, principal_id=admin.id
    )

    assert [result.path for result in page.items] == ["/old/a.py"]


@pytest.mark.asyncio
async def test_trash_entry_scope_follows_trash_visibility(vfs_no_audit):
    """A trash entry as the scope is refused for a reader of its former path and looks missing to anyone else."""
    ns, admin = await self_admin(
        vfs_no_audit,
        operations={"admin", "read", "write", "delete"},
        admin_name="trash-admin",
        namespace_name="scope-trash",
    )
    trash_path = await displace_secret(vfs_no_audit, namespace=ns, admin=admin, content=b"needle\n")
    former_path_reader, outsider = await secret_reader_and_outsider(vfs_no_audit, namespace=ns, admin=admin)

    with pytest.raises(PathRefusedError, match="names the file"):
        await vfs_no_audit.search(
            "*", namespace_id=ns.id, scope=trash_path, search_type=SearchType.GLOB, principal_id=former_path_reader.id
        )
    hidden = await vfs_no_audit.search(
        "*", namespace_id=ns.id, scope=trash_path, search_type=SearchType.GLOB, principal_id=outsider.id
    )
    missing = await vfs_no_audit.search(
        "*",
        namespace_id=ns.id,
        scope="/.trash/no-such-entry/plan.md",
        search_type=SearchType.GLOB,
        principal_id=outsider.id,
    )

    assert (hidden.items, hidden.next_cursor) == (missing.items, missing.next_cursor) == ([], None)


@pytest.mark.asyncio
async def test_scope_naming_a_readable_file_is_refused_on_a_cursor_page(vfs_no_audit):
    """ScopeNamingReadableFileRefused holds on every page: a file created at the scope between pages is refused."""
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    for path in ("/src/a.py", "/src/b.py"):
        await vfs_no_audit.write(path, namespace_id=ns.id, data=b"needle\n", principal_id=p.id)
    first = await vfs_no_audit.search(
        "*.py", namespace_id=ns.id, scope="/src", search_type=SearchType.GLOB, principal_id=p.id, limit=1
    )
    await vfs_no_audit.write("/src", namespace_id=ns.id, data=b"needle\n", principal_id=p.id)

    with pytest.raises(PathRefusedError, match="names the file"):
        await vfs_no_audit.search(
            "*.py",
            namespace_id=ns.id,
            scope="/src",
            search_type=SearchType.GLOB,
            principal_id=p.id,
            cursor=first.next_cursor,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("search_type", "arguments", "error", "message"),
    [
        (SearchType.GLOB, {"limit": 0}, ValueError, "limit must be"),
        (SearchType.GLOB, {"cursor": "not-a-cursor"}, ValueError, "invalid cursor"),
        (SearchType.FULLTEXT, {}, SearchTypeUnsupportedError, None),
    ],
    ids=["bad-limit", "malformed-cursor", "unservable-search-type"],
)
async def test_argument_errors_precede_the_file_scope_refusal(
    vfs_no_audit, monkeypatch, search_type, arguments, error, message
):
    """A bad limit, a malformed cursor, or an unservable search type is reported before the scope is checked for a file."""
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await vfs_no_audit.write("/src/a.py", namespace_id=ns.id, data=b"needle\n", principal_id=p.id)
    if search_type is SearchType.FULLTEXT:
        monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)

    with pytest.raises(error, match=message):
        await vfs_no_audit.search(
            "x", namespace_id=ns.id, scope="/src/a.py", search_type=search_type, principal_id=p.id, **arguments
        )


def test_builtin_search_is_not_a_public_seam():
    """SearchDispatchByCapability: the built-in search is internal; no setting or argument selects one."""
    import importlib

    from vfs.config import VFSConfig
    import vfs.protocols.search as search_protocols

    assert not hasattr(search_protocols, "SearchProvider")
    with pytest.raises(ImportError):
        importlib.import_module("vfs.search.default")
    assert not [name for name in inspect.signature(VFS.search).parameters if "provider" in name]
    assert not [name for name in inspect.signature(VFS.reindex).parameters if "provider" in name]
    assert "search_providers" not in VFSConfig.model_fields


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("search_type", "query"),
    [(SearchType.GLOB, "*.py"), (SearchType.FIND, "*.py"), (SearchType.REGEX, "needle")],
    ids=["glob", "find", "regex"],
)
async def test_store_without_capability_needs_no_native_operations(tmp_path, monkeypatch, search_type, query):
    """StoreWithoutCapabilityNeedsNoNativeOperations: GLOB, FIND, and REGEX page to the end over a protocol-only store.

    REGEX, served by brute force, reads every file's blob.
    """
    import blake3
    from tests.protocol_only_stores import protocol_only_vfs

    vfs = await protocol_only_vfs(tmp_path)
    try:
        ns, _, p = await _agent_with_read_write(vfs)
        contents = {f"/src/f{i}.py": f"needle {i}\n".encode() for i in range(5)}
        for path, content in contents.items():
            await vfs.write(path, namespace_id=ns.id, data=content, principal_id=p.id)
        blob_reads = count_blob_reads(vfs, monkeypatch=monkeypatch)

        pages, _ = await paging_properties.page_all(
            functools.partial(
                vfs.search, query, namespace_id=ns.id, scope="/src/", search_type=search_type, principal_id=p.id
            ),
            page_size=2,
        )

        found = [result.path for page in pages for result in page.items]
        assert (sorted(found), len(pages) > 1) == (sorted(contents), True)
        if search_type is SearchType.REGEX:
            assert set(blob_reads) == {blake3.blake3(content).hexdigest() for content in contents.values()}
    finally:
        await vfs.close()


@pytest.mark.asyncio
async def test_brute_force_regex_never_reads_an_unreadable_file(vfs_no_audit, monkeypatch):
    """OutOfScopePathRefused: a brute-force search reads no content of a file the principal may not read."""
    monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    ns, admin, reader = await admin_and_reader(
        vfs_no_audit, grants={"/": {"read"}, "/hidden/": set()}, namespace_name="brute-force-scope"
    )
    await vfs_no_audit.write("/hidden/x.txt", namespace_id=ns.id, data=b"needle hidden", principal_id=admin.id)
    await vfs_no_audit.write("/open/y.txt", namespace_id=ns.id, data=b"needle open", principal_id=admin.id)
    hidden = (
        (await vfs_no_audit.versions("/hidden/x.txt", namespace_id=ns.id, principal_id=admin.id)).items[0].content_hash
    )
    blob_reads = count_blob_reads(vfs_no_audit, monkeypatch=monkeypatch)

    page = await vfs_no_audit.search(
        "needle", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=reader.id
    )

    assert {hit.path for hit in page.items} == {"/open/y.txt"}
    assert hidden not in blob_reads


@pytest.mark.asyncio
async def test_brute_force_regex_reads_the_enumerated_version_not_a_later_one(vfs_no_audit, monkeypatch):
    """ReadsEnumeratedVersionNotLatest: a write after enumeration does not change what the search reads."""
    monkeypatch.setattr(vfs_no_audit._meta, "native_text_search", lambda: None)
    ns, _, p = await _agent_with_read_write(vfs_no_audit)
    await vfs_no_audit.write("/f.txt", namespace_id=ns.id, data=b"needle old\n", principal_id=p.id)
    original = vfs_no_audit._meta.list_search_files
    wrote_after_enumeration = False

    async def enumerate_then_write(*args, **kwargs):
        nonlocal wrote_after_enumeration
        rows = await original(*args, **kwargs)
        if not wrote_after_enumeration:
            wrote_after_enumeration = True
            await vfs_no_audit.write("/f.txt", namespace_id=ns.id, data=b"needle new\n", principal_id=p.id)
        return rows

    monkeypatch.setattr(vfs_no_audit._meta, "list_search_files", enumerate_then_write)

    page = await vfs_no_audit.search(
        "needle", namespace_id=ns.id, scope="/", search_type=SearchType.REGEX, principal_id=p.id
    )

    assert wrote_after_enumeration
    assert [(hit.path, hit.version_number, hit.match_context) for hit in page.items] == [("/f.txt", 1, "needle old")]
