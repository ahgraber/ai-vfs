"""Tests for the built-in search functions: glob, find, and regex-line matching."""

from __future__ import annotations

from datetime import datetime, timezone

from hypothesis import given, settings, strategies as st
import pytest
import pytest_asyncio
from tests import paging_properties
from tests.store_probes import count_blob_reads
from tests.vfs_world import self_admin

from vfs.errors import ReadBudgetExceededError
from vfs.models import SearchResult, SearchType
from vfs.search._builtin import find_search, glob_search, regex_line_results
from vfs.search._regex import compile_line_regex
from vfs.search._types import SearchMetaEntry

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _entries_only(paths: list[str]) -> list[SearchMetaEntry]:
    """Build SearchMetaEntry list with no real content (for metadata-only glob/find tests)."""
    now = datetime.now(timezone.utc)
    return [SearchMetaEntry(path=p, content_hash="00", size=0, updated_at=now, version_number=1) for p in paths]


def _regex(pattern: str, *, path_text: dict[str, str]) -> list[SearchResult]:
    """Return the regex-line results of ``pattern`` over each path's text, in path-mapping order."""
    compiled = compile_line_regex(pattern)
    results: list[SearchResult] = []
    for entry, text in zip(_entries_only(list(path_text)), path_text.values()):
        results.extend(regex_line_results(entry, text=text, compiled=compiled))
    return results


def _paths(results: list[SearchResult]) -> set[str]:
    return {result.path for result in results}


# ---------------------------------------------------------------------------
# Glob search
# ---------------------------------------------------------------------------


class TestGlobSearch:
    def test_non_recursive_glob_matches_only_the_scope_level(self):
        """NonRecursiveGlob: `*.py` returns the scope's direct `.py` file, not a nested one."""
        entries = _entries_only(["/src/a.py", "/src/b.txt", "/src/sub/c.py"])
        assert _paths(glob_search(entries, pattern="*.py", scope="/src/")) == {"/src/a.py"}

    def test_double_star_glob_matches_every_depth(self):
        """RecursiveGlob: `**/*.py` returns the `.py` files at every depth under the scope."""
        entries = _entries_only(["/src/a.py", "/src/b.txt", "/src/sub/c.py"])
        assert _paths(glob_search(entries, pattern="**/*.py", scope="/src/")) == {"/src/a.py", "/src/sub/c.py"}

    def test_recursive_deeply_nested(self):
        entries = _entries_only(["/src/a.py", "/src/pkg/b.py", "/src/pkg/sub/deep/c.py"])
        assert _paths(glob_search(entries, pattern="**/*.py", scope="/src/")) == {
            "/src/a.py",
            "/src/pkg/b.py",
            "/src/pkg/sub/deep/c.py",
        }

    def test_directory_qualified_recursive(self):
        """pkg/**/*.py must only match .py files under pkg/, not sibling dirs."""
        entries = _entries_only(["/src/a.py", "/src/pkg/b.py", "/src/pkg/sub/c.py", "/src/other/d.py"])
        assert _paths(glob_search(entries, pattern="pkg/**/*.py", scope="/src/")) == {
            "/src/pkg/b.py",
            "/src/pkg/sub/c.py",
        }

    def test_non_recursive_excludes_nested(self):
        """*.txt must not match files in subdirectories."""
        entries = _entries_only(["/a.txt", "/sub/b.txt"])
        assert _paths(glob_search(entries, pattern="*.txt", scope="/")) == {"/a.txt"}

    def test_glob_over_no_files_returns_nothing(self):
        """A glob over an empty file list returns no results."""
        assert glob_search([], pattern="*.py", scope="/") == []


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
def test_directory_qualified_glob(pattern, expected):
    """DirectoryQualifiedGlob: a pattern matches the whole relative path, one segment per segment."""
    entries = _entries_only(["/src/tests/test_main.py", "/src/tests/unit/test_deep.py", "/src/main.py"])

    assert _paths(glob_search(entries, pattern=pattern, scope="/src/")) == expected


def test_glob_with_many_double_stars_stays_polynomial(monkeypatch):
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
    results, counted = {}, {}
    for name, pattern in {"no-match": "**/" * 12 + "nomatch", "match": "**/d3/**/a.py"}.items():
        comparisons, bound = 0, len(deep.strip("/").split("/")) * len(pattern.split("/"))
        results[name] = [result.path for result in glob_search(entries, pattern=pattern, scope="/")]
        counted[name] = comparisons

    assert results == {"no-match": [], "match": [deep]}
    # The bound guards only while matching goes through the counted comparison.
    assert counted["match"] > 0


# ---------------------------------------------------------------------------
# Find search
# ---------------------------------------------------------------------------


class TestFindSearch:
    def test_find_returns_files_whose_name_matches(self):
        """FindByNamePattern: only the files whose name matches `*.py` are returned, at any depth."""
        entries = _entries_only(["/a.py", "/b.txt", "/sub/c.py"])
        assert _paths(find_search(entries, query="*.py", find_predicates=None)) == {"/a.py", "/sub/c.py"}

    def test_find_matches_across_depths(self):
        """Find searches all depths within scope (unlike non-recursive glob)."""
        entries = _entries_only(["/a.txt", "/d1/b.txt", "/d1/d2/c.txt"])
        assert _paths(find_search(entries, query="*.txt", find_predicates=None)) == {
            "/a.txt",
            "/d1/b.txt",
            "/d1/d2/c.txt",
        }


# ---------------------------------------------------------------------------
# Regex search
# ---------------------------------------------------------------------------


class TestRegexSearch:
    def test_single_match(self):
        """Exactly one match returned with correct line number and context."""
        results = _regex("TODO", path_text={"/src/main.py": "line 1\nline 2\n# TODO: fix this\nline 4\n"})
        assert results == [
            SearchResult(
                path="/src/main.py",
                version_number=1,
                line_number=3,
                match_context="# TODO: fix this",
            )
        ]

    def test_multiple_matches_same_file(self):
        results = _regex("TODO", path_text={"/a.py": "TODO first\nclean\nTODO second\n"})
        assert [r.line_number for r in results] == [1, 3]

    def test_regex_returns_only_the_matching_file(self):
        """GrepMatchesContent: of two files, only the one containing the pattern is returned."""
        results = _regex("HERE", path_text={"/a.py": "match HERE\n", "/b.py": "nothing\n"})
        assert [r.path for r in results] == ["/a.py"]

    def test_regex_without_a_match_returns_nothing(self):
        """GrepNoMatch: a pattern no line contains returns no results."""
        assert _regex("NOTFOUND", path_text={"/src/main.py": "nothing here\n"}) == []

    def test_regex_over_an_empty_file_returns_nothing(self):
        """GrepNoMatch: an empty file has no line to match."""
        assert _regex("anything", path_text={"/a.py": ""}) == []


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
    def test_non_recursive_never_returns_nested(self, paths: list[str]):
        """Non-recursive glob *.X must never return files with / in the relative path."""
        for r in glob_search(_entries_only(paths), pattern="*", scope="/"):
            relative = r.path[1:]  # strip leading /
            assert "/" not in relative, f"Non-recursive glob returned nested path {r.path}"

    @settings(max_examples=50)
    @given(paths=st.lists(_rel_path, min_size=0, max_size=10))
    def test_recursive_is_superset_of_non_recursive(self, paths: list[str]):
        """**/* must return at least everything * returns for the same scope."""
        entries = _entries_only(paths)
        non_rec_paths = _paths(glob_search(entries, pattern="*", scope="/"))
        rec_paths = _paths(glob_search(entries, pattern="**/*", scope="/"))
        assert non_rec_paths <= rec_paths, f"Non-recursive results not a subset: {non_rec_paths - rec_paths}"


# Strategy: line text that can never contain the literal "abc" by chance (no "c", and no
# character that `str.splitlines` treats as a line break).
_filler = st.text(alphabet=st.characters(categories=("L", "N", "P", "Zs"), exclude_characters="c"), max_size=20)
# Strategy: lines, each with a flag saying whether "abc" is inserted into it; at least one is.
_lines_with_literal = st.lists(
    st.tuples(_filler, st.booleans(), _filler).map(
        lambda parts: (parts[0] + ("abc" if parts[1] else "") + parts[2], parts[1])
    ),
    min_size=1,
    max_size=20,
).filter(lambda lines: any(has_literal for _, has_literal in lines))


class TestRegexProperties:
    @settings(max_examples=30)
    @given(lines=_lines_with_literal)
    def test_line_numbers_are_the_lines_containing_the_literal(self, lines: list[tuple[str, bool]]):
        """GrepMatchesContent: the results are exactly the lines containing the literal, by line number."""
        results = _regex("abc", path_text={"/f.txt": "\n".join(line for line, _ in lines)})

        expected = [number for number, (_, has_literal) in enumerate(lines, start=1) if has_literal]
        assert [r.line_number for r in results] == expected

    @settings(max_examples=30)
    @given(lines=_lines_with_literal)
    def test_match_context_is_the_matching_line(self, lines: list[tuple[str, bool]]):
        """GrepMatchesContent: each result's match_context is its stripped line, which contains the literal."""
        results = _regex("abc", path_text={"/f.txt": "\n".join(line for line, _ in lines)})

        assert results, "every drawn example has a line containing the literal"
        for r in results:
            assert r.match_context == lines[r.line_number - 1][0].strip()
            assert "abc" in r.match_context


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
    vfs.blob_reads = count_blob_reads(vfs, monkeypatch=monkeypatch)
    ns, admin = await self_admin(
        vfs, operations={"admin", "read", "write"}, admin_name="brute-admin", namespace_name="brute-namespace"
    )
    yield vfs, ns.id, admin.id
    await vfs.close()


async def _write_numbered(vfs, *, namespace_id, principal_id, data_items: list[bytes]) -> list[str]:
    """Write ``data_items`` to ``/f00.txt``, ``/f01.txt``, … and return the paths in path order."""
    paths = []
    for index, data in enumerate(data_items):
        path = f"/f{index:02}.txt"
        await vfs.write(path, namespace_id=namespace_id, data=data, principal_id=principal_id)
        paths.append(path)
    return paths


@pytest.mark.asyncio
async def test_brute_force_page_within_budget(brute_force_vfs):
    """BruteForceRegexPageWithinBudget: 5 matches in the first of 12 files, limit=5, budget 10."""
    vfs, ns_id, principal_id = brute_force_vfs
    first = b"needle 1\nneedle 2\nneedle 3\nneedle 4\nneedle 5\n"
    await _write_numbered(
        vfs,
        namespace_id=ns_id,
        principal_id=principal_id,
        data_items=[first] + [f"plain {i}".encode() for i in range(11)],
    )
    vfs.blob_reads.clear()

    page = await vfs.search(
        "needle", namespace_id=ns_id, scope="/", search_type=SearchType.REGEX, principal_id=principal_id, limit=5
    )
    first_page_reads = len(vfs.blob_reads)
    rest = await vfs.search(
        "needle",
        namespace_id=ns_id,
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
    await _write_numbered(vfs, namespace_id=ns_id, principal_id=principal_id, data_items=contents)

    pages, _ = await paging_properties.page_all(
        lambda **kw: vfs.search(
            "needle", namespace_id=ns_id, scope="/", search_type=SearchType.REGEX, principal_id=principal_id, **kw
        ),
        page_size=1,
    )

    assert [[r.path for r in page.items] for page in pages] == [["/f00.txt"], ["/f02.txt"]]


@pytest.mark.asyncio
async def test_brute_force_budget_exceeded(brute_force_vfs):
    """BruteForceRegexBudgetExceeded, BudgetCeilingEnforced, RegexFallbackToBruteForce: 11 non-matching files exceed the budget after 10 reads."""
    vfs, ns_id, principal_id = brute_force_vfs
    await _write_numbered(
        vfs, namespace_id=ns_id, principal_id=principal_id, data_items=[f"plain {i}".encode() for i in range(11)]
    )
    vfs.blob_reads.clear()

    with pytest.raises(ReadBudgetExceededError):
        await vfs.search(
            "needle", namespace_id=ns_id, scope="/", search_type=SearchType.REGEX, principal_id=principal_id
        )

    assert len(vfs.blob_reads) == 10


@pytest.mark.asyncio
async def test_brute_force_matches_non_utf8_content_as_replacement_characters(brute_force_vfs):
    """Bytes that are not UTF-8 are read as replacement characters, not an error."""
    vfs, ns_id, principal_id = brute_force_vfs
    await vfs.write("/bin", namespace_id=ns_id, data=b"\x80\x81\xff\n", principal_id=principal_id)

    page = await vfs.search(
        "�", namespace_id=ns_id, scope="/", search_type=SearchType.REGEX, principal_id=principal_id
    )

    assert [(r.path, r.line_number) for r in page.items] == [("/bin", 1)]


@pytest.mark.asyncio
async def test_brute_force_cursor_does_not_reread_files(brute_force_vfs):
    """A budget-stop cursor resumes after the last file read: the next page reads none of them."""
    vfs, ns_id, principal_id = brute_force_vfs
    first = b"needle 1\nneedle 2\n"
    await _write_numbered(
        vfs,
        namespace_id=ns_id,
        principal_id=principal_id,
        data_items=[first] + [f"plain {i}".encode() for i in range(14)],
    )
    vfs.blob_reads.clear()

    page = await vfs.search(
        "needle", namespace_id=ns_id, scope="/", search_type=SearchType.REGEX, principal_id=principal_id, limit=5
    )
    first_reads = set(vfs.blob_reads)
    vfs.blob_reads.clear()
    await vfs.search(
        "needle",
        namespace_id=ns_id,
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
    await _write_numbered(
        vfs, namespace_id=ns_id, principal_id=principal_id, data_items=[b"needle 1\nneedle 2\n", b"needle 3\n"]
    )
    first_hash = (await vfs.versions("/f00.txt", namespace_id=ns_id, principal_id=principal_id)).items[0].content_hash

    page = await vfs.search(
        "needle", namespace_id=ns_id, scope="/", search_type=SearchType.REGEX, principal_id=principal_id, limit=2
    )
    vfs.blob_reads.clear()
    rest = await vfs.search(
        "needle",
        namespace_id=ns_id,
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
    await _write_numbered(
        vfs,
        namespace_id=ns_id,
        principal_id=principal_id,
        data_items=[b"needle 1", b"plain 1", b"plain 2", b"needle 2"],
    )
    plain_hashes = {
        (await vfs.versions(path, namespace_id=ns_id, principal_id=principal_id)).items[0].content_hash
        for path in ("/f01.txt", "/f02.txt")
    }

    page = await vfs.search(
        "needle", namespace_id=ns_id, scope="/", search_type=SearchType.REGEX, principal_id=principal_id, limit=1
    )
    vfs.blob_reads.clear()
    rest = await vfs.search(
        "needle",
        namespace_id=ns_id,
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
        await vfs.write(path, namespace_id=ns_id, data=content, principal_id=principal_id)

    pages, _ = await paging_properties.page_all(
        lambda **kw: vfs.search(
            "needle",
            namespace_id=ns_id,
            scope="/t/",
            search_type=SearchType.REGEX,
            principal_id=principal_id,
            recursive=False,
            **kw,
        ),
        page_size=2,
    )

    assert [[(r.path, r.line_number) for r in page.items] for page in pages] == [
        [("/t/a.txt", 1), ("/t/a.txt", 2)],
        [("/t/a.txt", 3), ("/t/c.txt", 1)],
    ]


@pytest.mark.asyncio
async def test_brute_force_invalid_pattern_matches_nothing_and_reads_no_file(brute_force_vfs):
    """RegexContentSearch: a pattern RE2 cannot compile matches nothing, in one final page, reading no file."""
    vfs, ns_id, principal_id = brute_force_vfs
    await _write_numbered(vfs, namespace_id=ns_id, principal_id=principal_id, data_items=[b"needle"] * 3)
    vfs.blob_reads.clear()

    page = await vfs.search(
        "needle(", namespace_id=ns_id, scope="/", search_type=SearchType.REGEX, principal_id=principal_id
    )

    assert page.items == []
    assert page.next_cursor is None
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
        await vfs.write(f"/t/f{index:02}.txt", namespace_id=ns_id, data=b"needle", principal_id=principal_id)
    await vfs.write("/elsewhere/x.txt", namespace_id=ns_id, data=b"needle\nneedle\n", principal_id=principal_id)
    cursor = (
        await vfs.search(
            "needle", namespace_id=ns_id, scope="/t/", search_type=SearchType.REGEX, principal_id=principal_id, limit=1
        )
    ).next_cursor

    with pytest.raises(ValueError, match="invalid cursor"):
        await vfs.search(
            "needle",
            namespace_id=ns_id,
            scope="/t/",
            search_type=SearchType.REGEX,
            principal_id=principal_id,
            limit=1,
            cursor=paging_properties.with_key(cursor, key=key),
        )
