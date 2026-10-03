"""Tests for DefaultSearchProvider over the SearchRequest API."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib

from hypothesis import given, settings, strategies as st
import pytest
import pytest_asyncio
from tests import paging_properties
from tests.store_probes import count_blob_reads
from tests.vfs_world import self_admin

from vfs.errors import ReadBudgetExceededError
from vfs.models import FileMeta, SearchResult, SearchType
from vfs.protocols.search import (
    SearchMetaEntry,
    SearchProvider,
    SearchRequest,
)
from vfs.search.default import DefaultSearchProvider
from vfs.search.reader import ContentReader


@pytest.fixture
def provider():
    return DefaultSearchProvider()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _file_meta(path: str) -> FileMeta:
    """FileMeta for index() tests."""
    now = datetime.now(timezone.utc)
    return FileMeta(
        namespace_id="ns1",
        path=path,
        current_version_id="v1",
        current_version_number=1,
        created_at=now,
        updated_at=now,
    )


class _MockBlob:
    """In-memory blob store keyed by content_hash."""

    def __init__(self, data: dict[str, bytes]) -> None:
        self._data = data

    async def get(self, ch: str) -> bytes:
        return self._data.get(ch, b"")


def _entries_only(paths: list[str]) -> list[SearchMetaEntry]:
    """Build SearchMetaEntry list with no real content (for metadata-only glob/find tests)."""
    now = datetime.now(timezone.utc)
    return [
        SearchMetaEntry(version_id=f"v_{p}", path=p, content_hash="00", size=0, updated_at=now, version_number=1)
        for p in paths
    ]


def _reader_for(
    path_content: dict[str, bytes],
    max_reads: int = 100,
) -> tuple[list[SearchMetaEntry], ContentReader]:
    """Build (entries, reader) from a path→bytes mapping.

    Each entry's content_hash is the SHA-256 of its content so the guarded
    reader resolves the path to the correct immutable blob.
    """
    now = datetime.now(timezone.utc)
    entries: list[SearchMetaEntry] = []
    blobs: dict[str, bytes] = {}
    for path, content in path_content.items():
        ch = hashlib.sha256(content).hexdigest()
        blobs[ch] = content
        entries.append(
            SearchMetaEntry(
                version_id=f"v_{path}",
                path=path,
                content_hash=ch,
                size=len(content),
                updated_at=now,
                version_number=1,
            )
        )
    reader = ContentReader(entries=entries, blob=_MockBlob(blobs), max_reads=max_reads)
    return entries, reader


def _noop_reader(entries: list[SearchMetaEntry]) -> ContentReader:
    """Reader that raises immediately on any read attempt (safe for metadata-only tests)."""
    return ContentReader(entries=entries, blob=_MockBlob({}), max_reads=0)


# ---------------------------------------------------------------------------
# Protocol conformance
# ---------------------------------------------------------------------------


class TestProtocol:
    def test_conforms_to_protocol(self, provider):
        assert isinstance(provider, SearchProvider)

    def test_capabilities(self, provider):
        assert provider.capabilities() == {SearchType.GLOB, SearchType.FIND, SearchType.REGEX}


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------


class TestIndex:
    @pytest.mark.asyncio
    async def test_index_returns_none(self, provider):
        """DefaultSearchProvider.index() returns None — it produces no search artifacts."""
        result = await provider.index("/a.py", b"content", _file_meta("/a.py"))
        assert result is None


# ---------------------------------------------------------------------------
# Glob search
# ---------------------------------------------------------------------------


class TestGlobSearch:
    @pytest.mark.asyncio
    async def test_non_recursive(self, provider):
        entries = _entries_only(["/src/a.py", "/src/b.txt", "/src/sub/c.py"])
        req = SearchRequest(
            query="*.py",
            scope="/src/",
            search_type=SearchType.GLOB,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/src/a.py"}

    @pytest.mark.asyncio
    async def test_recursive_star_star(self, provider):
        entries = _entries_only(["/src/a.py", "/src/b.txt", "/src/sub/c.py"])
        req = SearchRequest(
            query="**/*.py",
            scope="/src/",
            search_type=SearchType.GLOB,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/src/a.py", "/src/sub/c.py"}

    @pytest.mark.asyncio
    async def test_recursive_deeply_nested(self, provider):
        entries = _entries_only(["/src/a.py", "/src/pkg/b.py", "/src/pkg/sub/deep/c.py"])
        req = SearchRequest(
            query="**/*.py",
            scope="/src/",
            search_type=SearchType.GLOB,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/src/a.py", "/src/pkg/b.py", "/src/pkg/sub/deep/c.py"}

    @pytest.mark.asyncio
    async def test_directory_qualified_recursive(self, provider):
        """pkg/**/*.py must only match .py files under pkg/, not sibling dirs."""
        entries = _entries_only(["/src/a.py", "/src/pkg/b.py", "/src/pkg/sub/c.py", "/src/other/d.py"])
        req = SearchRequest(
            query="pkg/**/*.py",
            scope="/src/",
            search_type=SearchType.GLOB,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/src/pkg/b.py", "/src/pkg/sub/c.py"}

    @pytest.mark.asyncio
    async def test_non_recursive_excludes_nested(self, provider):
        """*.txt must not match files in subdirectories."""
        entries = _entries_only(["/a.txt", "/sub/b.txt"])
        req = SearchRequest(
            query="*.txt",
            scope="/",
            search_type=SearchType.GLOB,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/a.txt"}

    @pytest.mark.asyncio
    async def test_scope_filtering(self, provider):
        """Glob only matches within the given scope."""
        entries = _entries_only(["/src/a.py", "/other/b.py"])
        req = SearchRequest(
            query="*.py",
            scope="/src/",
            search_type=SearchType.GLOB,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/src/a.py"}

    @pytest.mark.asyncio
    async def test_empty_candidates(self, provider):
        req = SearchRequest(
            query="*.py",
            scope="/",
            search_type=SearchType.GLOB,
            search_metas=[],
            read_content=_noop_reader([]),
        )
        resp = await provider.search(req)
        assert resp.results == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("tests/*.py", {"/src/tests/test_main.py"}),
        ("*/test_*.py", {"/src/tests/test_main.py"}),
        ("tests/**/*.py", {"/src/tests/test_main.py", "/src/tests/unit/test_deep.py"}),
        ("**/test_*.py", {"/src/tests/test_main.py", "/src/tests/unit/test_deep.py"}),
        ("**/unit/*.py", {"/src/tests/unit/test_deep.py"}),
        ("*.py", {"/src/main.py"}),
        ("tests/*.PY", set()),
        ("tests", set()),
    ],
)
async def test_directory_qualified_glob(provider, pattern, expected):
    """DirectoryQualifiedGlob: a pattern matches the whole relative path, one segment per segment."""
    entries = _entries_only(["/src/tests/test_main.py", "/src/tests/unit/test_deep.py", "/src/main.py"])
    request = SearchRequest(
        query=pattern,
        scope="/src/",
        search_type=SearchType.GLOB,
        search_metas=entries,
        read_content=_noop_reader(entries),
    )

    response = await provider.search(request)

    assert {result.path for result in response.results} == expected


@pytest.mark.asyncio
async def test_glob_with_many_double_stars_stays_polynomial(provider, monkeypatch):
    """A pattern of many `**` segments against a deep path is decided without exponential backtracking.

    Each (path segment, pattern segment) pair is compared at most once, so the segment
    comparisons stay within the product of the two lengths; a search that passes that
    bound fails at once instead of running on.
    """
    import fnmatch

    deep = "/" + "/".join(f"d{index}" for index in range(30)) + "/a.py"
    entries = _entries_only([deep])
    comparisons, bound = 0, 0
    original_fnmatchcase = fnmatch.fnmatchcase

    def count_comparison(name, pattern):
        nonlocal comparisons
        comparisons += 1
        if comparisons > bound:
            raise AssertionError(f"more than {bound} segment comparisons")
        return original_fnmatchcase(name, pattern)

    monkeypatch.setattr(fnmatch, "fnmatchcase", count_comparison)
    results = {}
    for name, pattern in {"no-match": "**/" * 12 + "nomatch", "match": "**/d3/**/a.py"}.items():
        request = SearchRequest(
            query=pattern,
            scope="/",
            search_type=SearchType.GLOB,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        comparisons, bound = 0, len(deep.strip("/").split("/")) * len(pattern.split("/"))
        results[name] = [result.path for result in (await provider.search(request)).results]

    assert results == {"no-match": [], "match": [deep]}


# ---------------------------------------------------------------------------
# Find search
# ---------------------------------------------------------------------------


class TestFindSearch:
    @pytest.mark.asyncio
    async def test_find_by_name(self, provider):
        entries = _entries_only(["/a.py", "/b.txt", "/sub/c.py"])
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
    async def test_find_respects_scope(self, provider):
        entries = _entries_only(["/src/a.py", "/other/b.py", "/src/sub/c.py"])
        req = SearchRequest(
            query="*.py",
            scope="/src/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/src/a.py", "/src/sub/c.py"}

    @pytest.mark.asyncio
    async def test_find_matches_across_depths(self, provider):
        """Find searches all depths within scope (unlike non-recursive glob)."""
        entries = _entries_only(["/a.txt", "/d1/b.txt", "/d1/d2/c.txt"])
        req = SearchRequest(
            query="*.txt",
            scope="/",
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        assert {r.path for r in resp.results} == {"/a.txt", "/d1/b.txt", "/d1/d2/c.txt"}


# ---------------------------------------------------------------------------
# Regex search
# ---------------------------------------------------------------------------


class TestRegexSearch:
    @pytest.mark.asyncio
    async def test_single_match(self, provider):
        """Exactly one match returned with correct line number and context."""
        entries, reader = _reader_for({"/src/main.py": b"line 1\nline 2\n# TODO: fix this\nline 4\n"})
        req = SearchRequest(
            query="TODO",
            scope="/src/",
            search_type=SearchType.REGEX,
            search_metas=entries,
            read_content=reader,
        )
        resp = await provider.search(req)
        assert len(resp.results) == 1
        assert resp.results[0] == SearchResult(
            path="/src/main.py",
            version_number=1,
            line_number=3,
            match_context="# TODO: fix this",
        )

    @pytest.mark.asyncio
    async def test_multiple_matches_same_file(self, provider):
        entries, reader = _reader_for({"/a.py": b"TODO first\nclean\nTODO second\n"})
        req = SearchRequest(
            query="TODO",
            scope="/",
            search_type=SearchType.REGEX,
            search_metas=entries,
            read_content=reader,
        )
        resp = await provider.search(req)
        assert len(resp.results) == 2
        assert resp.results[0].line_number == 1
        assert resp.results[1].line_number == 3

    @pytest.mark.asyncio
    async def test_multiple_files(self, provider):
        entries, reader = _reader_for({"/a.py": b"match HERE\n", "/b.py": b"nothing\n"})
        req = SearchRequest(
            query="HERE",
            scope="/",
            search_type=SearchType.REGEX,
            search_metas=entries,
            read_content=reader,
        )
        resp = await provider.search(req)
        assert len(resp.results) == 1
        assert resp.results[0].path == "/a.py"

    @pytest.mark.asyncio
    async def test_no_match(self, provider):
        entries, reader = _reader_for({"/src/main.py": b"nothing here\n"})
        req = SearchRequest(
            query="NOTFOUND",
            scope="/src/",
            search_type=SearchType.REGEX,
            search_metas=entries,
            read_content=reader,
        )
        resp = await provider.search(req)
        assert resp.results == []

    @pytest.mark.asyncio
    async def test_scope_filtering(self, provider):
        """Regex only searches files within scope."""
        entries, reader = _reader_for({"/src/a.py": b"match\n", "/other/b.py": b"match\n"})
        req = SearchRequest(
            query="match",
            scope="/src/",
            search_type=SearchType.REGEX,
            search_metas=entries,
            read_content=reader,
        )
        resp = await provider.search(req)
        assert len(resp.results) == 1
        assert resp.results[0].path == "/src/a.py"

    @pytest.mark.asyncio
    async def test_zero_budget_raises(self, provider):
        """max_reads=0 raises ReadBudgetExceededError on the first in-scope file.

        Budget exhaustion fails loud; there is no graceful-degradation path.
        """
        entries, reader = _reader_for({"/src/main.py": b"TODO\n"}, max_reads=0)
        req = SearchRequest(
            query="TODO",
            scope="/src/",
            search_type=SearchType.REGEX,
            search_metas=entries,
            read_content=reader,
        )
        with pytest.raises(ReadBudgetExceededError):
            await provider.search(req)

    @pytest.mark.asyncio
    async def test_empty_file(self, provider):
        entries, reader = _reader_for({"/a.py": b""})
        req = SearchRequest(
            query="anything",
            scope="/",
            search_type=SearchType.REGEX,
            search_metas=entries,
            read_content=reader,
        )
        resp = await provider.search(req)
        assert resp.results == []

    @pytest.mark.asyncio
    async def test_binary_content_handled(self, provider):
        """Non-UTF-8 bytes don't crash; replacement characters are used."""
        entries, reader = _reader_for({"/bin": b"\x80\x81\xff\n"})
        req = SearchRequest(
            query=r"�",
            scope="/",
            search_type=SearchType.REGEX,
            search_metas=entries,
            read_content=reader,
        )
        resp = await provider.search(req)
        assert isinstance(resp.results, list)


# ---------------------------------------------------------------------------
# Hypothesis property tests
# ---------------------------------------------------------------------------

# Strategy: generate valid POSIX path segments (no slashes, no empty, no null)
_segment = st.text(
    alphabet=st.sampled_from("abcdefghijklmnopqrstuvwxyz0123456789_-."),
    min_size=1,
    max_size=12,
)
# Strategy: generate a path with 1-4 segments
_rel_path = st.lists(_segment, min_size=1, max_size=4).map(lambda parts: "/" + "/".join(parts))


class TestGlobProperties:
    @settings(max_examples=50)
    @given(paths=st.lists(_rel_path, min_size=0, max_size=10))
    @pytest.mark.asyncio
    async def test_non_recursive_never_returns_nested(self, paths: list[str]):
        """Non-recursive glob *.X must never return files with / in the relative path."""
        provider = DefaultSearchProvider()
        entries = _entries_only(paths)
        req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.GLOB,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        for r in resp.results:
            relative = r.path[1:]  # strip leading /
            assert "/" not in relative, f"Non-recursive glob returned nested path {r.path}"

    @settings(max_examples=50)
    @given(paths=st.lists(_rel_path, min_size=0, max_size=10))
    @pytest.mark.asyncio
    async def test_recursive_is_superset_of_non_recursive(self, paths: list[str]):
        """**/* must return at least everything * returns for the same scope."""
        provider = DefaultSearchProvider()
        entries = _entries_only(paths)
        reader = _noop_reader(entries)
        non_rec_req = SearchRequest(
            query="*",
            scope="/",
            search_type=SearchType.GLOB,
            search_metas=entries,
            read_content=reader,
        )
        rec_req = SearchRequest(
            query="**/*",
            scope="/",
            search_type=SearchType.GLOB,
            search_metas=entries,
            read_content=reader,
        )
        non_rec = await provider.search(non_rec_req)
        rec = await provider.search(rec_req)
        non_rec_paths = {r.path for r in non_rec.results}
        rec_paths = {r.path for r in rec.results}
        assert non_rec_paths <= rec_paths, f"Non-recursive results not a subset: {non_rec_paths - rec_paths}"

    @settings(max_examples=50)
    @given(paths=st.lists(_rel_path, min_size=0, max_size=10))
    @pytest.mark.asyncio
    async def test_scope_containment(self, paths: list[str]):
        """All results must start with the scope prefix."""
        provider = DefaultSearchProvider()
        entries = _entries_only(paths)
        scope = "/src/"
        req = SearchRequest(
            query="**/*",
            scope=scope,
            search_type=SearchType.GLOB,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        for r in resp.results:
            assert r.path.startswith(scope), f"{r.path} is outside scope {scope}"


class TestFindProperties:
    @settings(max_examples=50)
    @given(paths=st.lists(_rel_path, min_size=0, max_size=10))
    @pytest.mark.asyncio
    async def test_scope_containment(self, paths: list[str]):
        """Find results must be within scope."""
        provider = DefaultSearchProvider()
        entries = _entries_only(paths)
        scope = "/src/"
        req = SearchRequest(
            query="*",
            scope=scope,
            search_type=SearchType.FIND,
            search_metas=entries,
            read_content=_noop_reader(entries),
        )
        resp = await provider.search(req)
        for r in resp.results:
            assert r.path.startswith(scope), f"{r.path} is outside scope {scope}"


class TestRegexProperties:
    @settings(max_examples=30)
    @given(
        lines=st.lists(
            st.text(alphabet=st.characters(categories=("L", "N", "P", "Z")), min_size=0, max_size=40),
            min_size=1,
            max_size=20,
        ),
    )
    @pytest.mark.asyncio
    async def test_line_numbers_are_valid(self, lines: list[str]):
        """Every returned line_number must be in [1, num_lines]."""
        provider = DefaultSearchProvider()
        content = "\n".join(lines).encode()
        entries, reader = _reader_for({"/f.txt": content})
        req = SearchRequest(
            query="a",
            scope="/",
            search_type=SearchType.REGEX,
            search_metas=entries,
            read_content=reader,
        )
        resp = await provider.search(req)
        num_lines = len(content.decode("utf-8", errors="replace").splitlines())
        for r in resp.results:
            assert r.line_number is not None, "regex result must have line_number"
            assert 1 <= r.line_number <= num_lines, f"line_number {r.line_number} out of range [1, {num_lines}]"

    @settings(max_examples=30)
    @given(
        lines=st.lists(
            st.text(alphabet=st.characters(categories=("L", "N", "P", "Z")), min_size=0, max_size=40),
            min_size=1,
            max_size=20,
        ),
    )
    @pytest.mark.asyncio
    async def test_match_context_contains_pattern(self, lines: list[str]):
        """Every match_context must actually contain the searched literal."""
        provider = DefaultSearchProvider()
        content = "\n".join(lines).encode()
        entries, reader = _reader_for({"/f.txt": content})
        req = SearchRequest(
            query="abc",
            scope="/",
            search_type=SearchType.REGEX,
            search_metas=entries,
            read_content=reader,
        )
        resp = await provider.search(req)
        for r in resp.results:
            assert r.match_context is not None, "regex result must have match_context"
            assert "abc" in r.match_context, f"match_context {r.match_context!r} doesn't contain 'abc'"


# ---------------------------------------------------------------------------
# Brute-force REGEX paging through VFS.search (a store without NativeTextSearch)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def brute_force_vfs(tmp_path, monkeypatch):
    """A VFS whose store exposes no NativeTextSearch, with a blob store that records reads."""
    from vfs.config import VFSConfig
    from vfs.vfs import VFS

    vfs = VFS(
        VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path / 'meta.db'}",
            blob_store_uri=f"file:///{tmp_path / 'blobs'}/",
            otel_enabled=False,
            blob_cache_enabled=False,
        )
    )
    await vfs.initialize()
    monkeypatch.setattr(vfs._meta, "native_text_search", lambda: None)
    vfs.blob_reads = count_blob_reads(vfs, monkeypatch)
    ns, admin = await self_admin(
        vfs, {"admin", "read", "write"}, admin_name="brute-admin", namespace_name="brute-namespace"
    )
    yield vfs, ns.id, admin.id
    await vfs.close()


async def _write_numbered(vfs, ns_id, principal_id, contents: list[bytes]) -> list[str]:
    """Write ``contents`` to ``/f00.txt``, ``/f01.txt``, … and return the paths in path order."""
    paths = []
    for index, content in enumerate(contents):
        path = f"/f{index:02}.txt"
        await vfs.write(ns_id, path, content, principal_id=principal_id)
        paths.append(path)
    return paths


@pytest.mark.asyncio
async def test_brute_force_page_within_budget(brute_force_vfs):
    """BruteForceRegexPageWithinBudget: 5 matches in the first of 12 files, limit=5, budget 10."""
    vfs, ns_id, principal_id = brute_force_vfs
    first = b"needle 1\nneedle 2\nneedle 3\nneedle 4\nneedle 5\n"
    await _write_numbered(vfs, ns_id, principal_id, [first] + [f"plain {i}".encode() for i in range(11)])
    vfs.blob_reads.clear()

    page = await vfs.search(
        ns_id, "needle", scope="/", search_type=SearchType.REGEX, principal_id=principal_id, limit=5
    )
    first_page_reads = len(vfs.blob_reads)
    rest = await vfs.search(
        ns_id,
        "needle",
        scope="/",
        search_type=SearchType.REGEX,
        principal_id=principal_id,
        limit=5,
        cursor=page.next_cursor,
    )

    assert [(r.path, r.line_number) for r in page.items] == [("/f00.txt", n) for n in range(1, 6)]
    assert page.next_cursor is not None
    assert first_page_reads <= 10
    assert rest.items == []
    assert rest.next_cursor is None


@pytest.mark.asyncio
async def test_brute_force_look_ahead_finds_next_result(brute_force_vfs):
    """BruteForceLookAheadFindsNextResult: 8 files, the first and third match, limit=1."""
    vfs, ns_id, principal_id = brute_force_vfs
    contents = [b"plain"] * 8
    contents[0], contents[2] = b"needle a", b"needle b"
    await _write_numbered(vfs, ns_id, principal_id, contents)

    pages, _ = await paging_properties.page_all(
        lambda **kw: vfs.search(
            ns_id, "needle", scope="/", search_type=SearchType.REGEX, principal_id=principal_id, **kw
        ),
        1,
    )

    assert [[r.path for r in page.items] for page in pages] == [["/f00.txt"], ["/f02.txt"]]


@pytest.mark.asyncio
async def test_brute_force_budget_exceeded(brute_force_vfs):
    """BruteForceRegexBudgetExceeded, RegexFallbackToBruteForce: 11 non-matching files exceed the budget."""
    vfs, ns_id, principal_id = brute_force_vfs
    await _write_numbered(vfs, ns_id, principal_id, [f"plain {i}".encode() for i in range(11)])

    with pytest.raises(ReadBudgetExceededError):
        await vfs.search(ns_id, "needle", scope="/", search_type=SearchType.REGEX, principal_id=principal_id)


@pytest.mark.asyncio
async def test_brute_force_cursor_does_not_reread_files(brute_force_vfs):
    """A budget-stop cursor resumes after the last file read: the next page reads none of them."""
    vfs, ns_id, principal_id = brute_force_vfs
    first = b"needle 1\nneedle 2\n"
    await _write_numbered(vfs, ns_id, principal_id, [first] + [f"plain {i}".encode() for i in range(14)])
    vfs.blob_reads.clear()

    page = await vfs.search(
        ns_id, "needle", scope="/", search_type=SearchType.REGEX, principal_id=principal_id, limit=5
    )
    first_reads = set(vfs.blob_reads)
    vfs.blob_reads.clear()
    await vfs.search(
        ns_id,
        "needle",
        scope="/",
        search_type=SearchType.REGEX,
        principal_id=principal_id,
        limit=5,
        cursor=page.next_cursor,
    )

    assert len(page.items) == 2
    assert page.next_cursor is not None
    assert vfs.blob_reads
    assert first_reads.isdisjoint(vfs.blob_reads)


@pytest.mark.asyncio
async def test_brute_force_cursor_after_a_finished_file_does_not_reread_it(brute_force_vfs):
    """A page whose look-ahead result lies in a later file resumes after the last page file."""
    vfs, ns_id, principal_id = brute_force_vfs
    await _write_numbered(vfs, ns_id, principal_id, [b"needle 1\nneedle 2\n", b"needle 3\n"])
    first_hash = (await vfs.versions(ns_id, "/f00.txt", principal_id=principal_id)).items[0].content_hash

    page = await vfs.search(
        ns_id, "needle", scope="/", search_type=SearchType.REGEX, principal_id=principal_id, limit=2
    )
    vfs.blob_reads.clear()
    rest = await vfs.search(
        ns_id,
        "needle",
        scope="/",
        search_type=SearchType.REGEX,
        principal_id=principal_id,
        limit=2,
        cursor=page.next_cursor,
    )

    assert [(r.path, r.line_number) for r in page.items] == [("/f00.txt", 1), ("/f00.txt", 2)]
    assert [(r.path, r.line_number) for r in rest.items] == [("/f01.txt", 1)]
    assert first_hash not in vfs.blob_reads


@pytest.mark.asyncio
async def test_brute_force_cursor_skips_files_read_before_the_look_ahead(brute_force_vfs):
    """Non-matching files read between the last result and the look-ahead are not read again."""
    vfs, ns_id, principal_id = brute_force_vfs
    await _write_numbered(vfs, ns_id, principal_id, [b"needle 1", b"plain 1", b"plain 2", b"needle 2"])
    plain_hashes = {
        (await vfs.versions(ns_id, path, principal_id=principal_id)).items[0].content_hash
        for path in ("/f01.txt", "/f02.txt")
    }

    page = await vfs.search(
        ns_id, "needle", scope="/", search_type=SearchType.REGEX, principal_id=principal_id, limit=1
    )
    vfs.blob_reads.clear()
    rest = await vfs.search(
        ns_id,
        "needle",
        scope="/",
        search_type=SearchType.REGEX,
        principal_id=principal_id,
        limit=1,
        cursor=page.next_cursor,
    )

    assert [r.path for r in page.items + rest.items] == ["/f00.txt", "/f03.txt"]
    assert plain_hashes.isdisjoint(vfs.blob_reads)


@pytest.mark.asyncio
async def test_brute_force_resume_inside_a_path_of_a_non_recursive_search(brute_force_vfs):
    """A page boundary inside a direct file resumes it and never reaches a nested file."""
    vfs, ns_id, principal_id = brute_force_vfs
    for path, content in {
        "/t/a.txt": b"needle\nneedle\nneedle\n",
        "/t/sub/b.txt": b"needle\n",
        "/t/c.txt": b"needle\n",
    }.items():
        await vfs.write(ns_id, path, content, principal_id=principal_id)

    pages, _ = await paging_properties.page_all(
        lambda **kw: vfs.search(
            ns_id,
            "needle",
            scope="/t/",
            search_type=SearchType.REGEX,
            principal_id=principal_id,
            recursive=False,
            **kw,
        ),
        2,
    )

    assert [[(r.path, r.line_number) for r in page.items] for page in pages] == [
        [("/t/a.txt", 1), ("/t/a.txt", 2)],
        [("/t/a.txt", 3), ("/t/c.txt", 1)],
    ]


@pytest.mark.asyncio
async def test_brute_force_invalid_pattern_selects_and_reads_no_files(brute_force_vfs, monkeypatch):
    """A pattern RE2 cannot compile matches nothing, without selecting or reading any file."""
    vfs, ns_id, principal_id = brute_force_vfs
    await _write_numbered(vfs, ns_id, principal_id, [b"needle"] * 3)
    vfs.blob_reads.clear()
    selections = []
    original = vfs._meta.list_search_files

    async def spy(*args, **kwargs):
        selections.append(args)
        return await original(*args, **kwargs)

    monkeypatch.setattr(vfs._meta, "list_search_files", spy)

    page = await vfs.search(ns_id, "needle(", scope="/", search_type=SearchType.REGEX, principal_id=principal_id)

    assert page.items == []
    assert page.next_cursor is None
    assert selections == []
    assert vfs.blob_reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key",
    [["hash", "/f00.txt", 1], ["/f00.txt"], ["/f00.txt", "1"], ["/f00.txt", 0], [7, None], ["/elsewhere/x.txt", 1]],
)
async def test_brute_force_cursor_with_malformed_key_refused(brute_force_vfs, key):
    """A brute-force REGEX cursor key is ``(path, line)`` inside the scope, or an invalid cursor."""
    vfs, ns_id, principal_id = brute_force_vfs
    for index in range(3):
        await vfs.write(ns_id, f"/t/f{index:02}.txt", b"needle", principal_id=principal_id)
    await vfs.write(ns_id, "/elsewhere/x.txt", b"needle\nneedle\n", principal_id=principal_id)
    cursor = (
        await vfs.search(
            ns_id, "needle", scope="/t/", search_type=SearchType.REGEX, principal_id=principal_id, limit=1
        )
    ).next_cursor

    with pytest.raises(ValueError, match="invalid cursor"):
        await vfs.search(
            ns_id,
            "needle",
            scope="/t/",
            search_type=SearchType.REGEX,
            principal_id=principal_id,
            limit=1,
            cursor=paging_properties.with_key(cursor, key),
        )
