"""Public list and search pagination contracts."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile

from hypothesis import HealthCheck, example, given, settings, strategies as st
import pytest

from vfs.access.evaluate import allowed
from vfs.config import VFSConfig
from vfs.models import FullTextMatchMode, Permission, SearchType
from vfs.vfs import VFS


def _cursor_key(cursor: str) -> list:
    """Return the keyset position a cursor holds, read from its encoded JSON."""
    return json.loads(base64.urlsafe_b64decode(cursor.encode()))["key"]


async def _bootstrap(vfs):
    principal = await vfs.create_principal("pagination-admin")
    namespace = await vfs.create_namespace("pagination-namespace", principal.id)
    await vfs.bootstrap_admin(principal.id, namespace.id)
    await vfs.grant(principal.id, principal.id, namespace.id, "/", {"admin", "read", "write", "delete"})
    return namespace, principal


@pytest.mark.asyncio
async def test_list_paged_exactly_once(vfs_instance):
    namespace, principal = await _bootstrap(vfs_instance)
    for index in range(250):
        await vfs_instance.write(
            namespace.id,
            f"/data/file-{index:03}.txt",
            str(index).encode(),
            principal_id=principal.id,
        )

    pages = []
    cursor = None
    while True:
        page = await vfs_instance.list(
            namespace.id,
            "/data/",
            principal_id=principal.id,
            recursive=True,
            limit=100,
            cursor=cursor,
        )
        pages.append([entry.path for entry in page.items])
        cursor = page.next_cursor
        if cursor is None:
            break

    assert [len(page) for page in pages] == [100, 100, 50]
    paths = [path for page in pages for path in page]
    assert paths == sorted(paths)
    assert len(paths) == len(set(paths)) == 250


@pytest.mark.asyncio
async def test_list_cursor_is_opaque(vfs_instance):
    """ListDirectoryContents: the cursor is opaque, so it never hands back a raw path.

    The keyset key is the last row the store examined, which is not necessarily a row the
    principal may read; returning it verbatim would disclose that path.
    """
    namespace, principal = await _bootstrap(vfs_instance)
    for index in range(3):
        await vfs_instance.write(
            namespace.id,
            f"/data/file-{index}.txt",
            b"x",
            principal_id=principal.id,
        )

    first = await vfs_instance.list(
        namespace.id,
        "/data/",
        principal_id=principal.id,
        recursive=True,
        limit=2,
    )
    cursor = first.next_cursor

    assert [entry.path for entry in first.items] == ["/data/file-0.txt", "/data/file-1.txt"]
    assert cursor is not None
    assert not cursor.startswith("/")
    assert cursor != "/data/file-1.txt"

    remaining = await vfs_instance.list(
        namespace.id,
        "/data/",
        principal_id=principal.id,
        recursive=True,
        limit=2,
        cursor=cursor,
    )

    assert [entry.path for entry in remaining.items] == ["/data/file-2.txt"]
    assert remaining.next_cursor is None

    with pytest.raises(ValueError, match="invalid cursor"):
        await vfs_instance.list(
            namespace.id,
            "/data/",
            principal_id=principal.id,
            recursive=True,
            limit=2,
            cursor="not-a-valid-cursor!!",
        )


@pytest.mark.asyncio
async def test_regex_results_paged_exactly_once(vfs_instance):
    namespace, principal = await _bootstrap(vfs_instance)
    for index in range(25):
        await vfs_instance.write(
            namespace.id,
            f"/text/file-{index:03}.txt",
            f"needle {index}".encode(),
            principal_id=principal.id,
        )

    paths = []
    cursor = None
    while True:
        results, cursor = await vfs_instance.search(
            namespace.id,
            "needle",
            "/text/",
            SearchType.REGEX,
            principal_id=principal.id,
            limit=10,
            cursor=cursor,
        )
        paths.extend(result.path for result in results)
        if cursor is None:
            break

    assert paths == sorted(paths)
    assert len(paths) == len(set(paths)) == 25


async def _remaining_paths(vfs, namespace_id, principal_id, cursor, query, search_type, **kwargs):
    paths = []
    while cursor is not None:
        page, cursor = await vfs.search(
            namespace_id, query, "/text/", search_type, principal_id=principal_id, limit=1, cursor=cursor, **kwargs
        )
        paths.extend(result.path for result in page)
    return paths


@pytest.mark.asyncio
async def test_regex_paging_continues_after_the_cursor_row_stops_matching(vfs_instance):
    """The cursor is a position in the result order, not a row that must still exist, so a
    page never ends early with no cursor while results remain."""
    namespace, principal = await _bootstrap(vfs_instance)
    for name in ["a", "b", "c", "d"]:
        await vfs_instance.write(namespace.id, f"/text/{name}.txt", b"needle", principal_id=principal.id)
    first, cursor = await vfs_instance.search(
        namespace.id, "needle", "/text/", SearchType.REGEX, principal_id=principal.id, limit=2
    )
    await vfs_instance.write(namespace.id, "/text/b.txt", b"no match now", principal_id=principal.id)

    rest = await _remaining_paths(vfs_instance, namespace.id, principal.id, cursor, "needle", SearchType.REGEX)

    assert [result.path for result in first] == ["/text/a.txt", "/text/b.txt"]
    assert rest == ["/text/c.txt", "/text/d.txt"]


@pytest.mark.asyncio
async def test_fulltext_paging_continues_after_the_cursor_rows_score_changes(vfs_instance):
    namespace, principal = await _bootstrap(vfs_instance)
    contents = {
        "/text/a.txt": b"alpha beta alpha beta",
        "/text/b.txt": b"alpha beta",
        "/text/c.txt": b"alpha",
    }
    for path, content in contents.items():
        await vfs_instance.write(namespace.id, path, content, principal_id=principal.id)
    first, cursor = await vfs_instance.search(
        namespace.id,
        "alpha beta",
        "/text/",
        SearchType.FULLTEXT,
        principal_id=principal.id,
        match_mode=FullTextMatchMode.ANY,
        limit=1,
    )
    await vfs_instance.write(namespace.id, first[0].path, b"alpha", principal_id=principal.id)

    rest = await _remaining_paths(
        vfs_instance,
        namespace.id,
        principal.id,
        cursor,
        "alpha beta",
        SearchType.FULLTEXT,
        match_mode=FullTextMatchMode.ANY,
    )

    assert set(contents) - {first[0].path} <= set(rest)


@pytest.mark.asyncio
async def test_fulltext_any_pages_in_rank_order(vfs_instance):
    namespace, principal = await _bootstrap(vfs_instance)
    contents = {
        "/text/a.txt": b"alpha beta alpha beta",
        "/text/b.txt": b"alpha beta",
        "/text/c.txt": b"alpha",
    }
    for path, content in contents.items():
        await vfs_instance.write(namespace.id, path, content, principal_id=principal.id)

    results = []
    cursor = None
    while True:
        page, cursor = await vfs_instance.search(
            namespace.id,
            "alpha beta",
            "/text/",
            SearchType.FULLTEXT,
            principal_id=principal.id,
            match_mode=FullTextMatchMode.ANY,
            limit=1,
            cursor=cursor,
        )
        results.extend(page)
        if cursor is None:
            break

    assert [result.score for result in results] == sorted(
        [result.score for result in results],
        reverse=True,
    )
    assert {result.path for result in results} == set(contents)


@pytest.mark.asyncio
async def test_session_search_passes_paging_through(vfs_instance):
    """SearchResultPaging via Session: relative scope, limit and cursor reach vfs.search."""
    from vfs.session import Session

    namespace, principal = await _bootstrap(vfs_instance)
    for index in range(3):
        await vfs_instance.write(namespace.id, f"/text/{index}.txt", b"needle", principal_id=principal.id)
    session = Session(vfs_instance, namespace.id, principal.id)
    await session.cd("/text")

    first, cursor = await session.search("needle", ".", SearchType.REGEX, limit=2)
    rest, last_cursor = await session.search("needle", ".", SearchType.REGEX, limit=2, cursor=cursor)

    assert [result.path for result in first + rest] == ["/text/0.txt", "/text/1.txt", "/text/2.txt"]
    assert last_cursor is None


# Segments mix case variants and SQL ``LIKE`` wildcards so a case-folding or unescaped
# prefix match in the store shows up as a path in the wrong visibility class.
_SEGMENTS = st.sampled_from(["a", "A", "b", "a_", "a%", "ab"])
_FILE_PATHS = st.lists(_SEGMENTS, min_size=1, max_size=3).map(lambda segments: "/" + "/".join(segments) + ".md")
_RULE_PREFIXES = st.sampled_from(["/", "/a", "/a/", "/A/", "/a_/", "/b/", "/a/b/", "/ab"])
_RULE_OPERATIONS = st.sets(st.sampled_from(["read", "write"]), min_size=1)


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    paths=st.sets(_FILE_PATHS, min_size=1, max_size=12),
    rule_values=st.dictionaries(_RULE_PREFIXES, _RULE_OPERATIONS, max_size=4),
    scope=st.sampled_from(["/", "/a/", "/A/", "/a_/"]),
    page_size=st.integers(min_value=1, max_value=5),
)
@example(paths={"/a.md", "/A.md"}, rule_values={}, scope="/", page_size=1)
@example(paths={"/a/a.md"}, rule_values={"/": {"read"}}, scope="/A/", page_size=1)
@pytest.mark.asyncio
async def test_list_pages_yield_visible_entries_exactly_once_and_cursor_names_only_visible_paths(
    paths, rule_values, scope, page_size
):
    """ListDirectoryContents + InvisiblePruning over arbitrary trees and rule sets.

    The oracle is the per-path evaluator: the concatenated pages equal the in-scope paths
    the principal may read, in path order, each once; and every cursor decodes to a path
    the principal was already shown, so it discloses nothing hidden.
    """
    with tempfile.TemporaryDirectory() as tmp:
        vfs = VFS(
            VFSConfig(
                metadata_store_uri=f"sqlite:///{Path(tmp) / 'meta.db'}",
                blob_store_uri=f"file:///{Path(tmp) / 'blobs'}/",
                otel_enabled=False,
            )
        )
        await vfs.initialize()
        try:
            admin = await vfs.create_principal("admin")
            namespace = await vfs.create_namespace("paging-property", admin.id)
            await vfs.bootstrap_admin(admin.id, namespace.id)
            await vfs.grant(admin.id, admin.id, namespace.id, "/", {"admin", "read", "write"})
            reader = await vfs.create_principal("reader")
            for prefix, operations in rule_values.items():
                await vfs.grant(admin.id, reader.id, namespace.id, prefix, operations)
            for path in paths:
                await vfs.write(namespace.id, path, b"x", principal_id=admin.id)
            rules = [
                Permission(
                    id=prefix,
                    principal_id=reader.id,
                    namespace_id=namespace.id,
                    path_prefix=prefix,
                    operations=operations,
                    created_at=datetime.now(timezone.utc),
                )
                for prefix, operations in rule_values.items()
            ]

            listed: list[str] = []
            cursor = None
            while True:
                page = await vfs.list(
                    namespace.id,
                    scope,
                    principal_id=reader.id,
                    recursive=True,
                    limit=page_size,
                    cursor=cursor,
                )
                listed.extend(entry.path for entry in page.items)
                cursor = page.next_cursor
                if cursor is None:
                    break
                assert _cursor_key(cursor)[0] in listed
        finally:
            await vfs.close()

    expected = sorted(path for path in paths if path.startswith(scope) and allowed(rules, path, "read"))
    assert listed == expected


# --- CollectionPaging: list and list_children ---


async def _write_files(vfs, namespace, principal, paths):
    for path in paths:
        await vfs.write(namespace.id, path, b"x", principal_id=principal.id)


async def _list_page(vfs, namespace, principal, path="/data/", **kwargs):
    return await vfs.list(
        namespace.id, path, principal_id=principal.id, recursive=kwargs.pop("recursive", True), **kwargs
    )


async def _children_page(vfs, namespace, principal, path="/data/", **kwargs):
    return await vfs.list_children(namespace.id, path, principal_id=principal.id, **kwargs)


#: Every operation that pages a directory-shaped collection, keyed by name.
_COLLECTION_OPERATIONS = {"list": _list_page, "list_children": _children_page}

#: The file whose history the ``versions`` rows page through; ``_write_history`` creates it.
_HISTORY_PATH = "/data/history.txt"


async def _versions_page(vfs, namespace, principal, path=_HISTORY_PATH, **kwargs):
    return await vfs.versions(namespace.id, path, principal_id=principal.id, **kwargs)


async def _write_history(vfs, namespace, principal, count, path=_HISTORY_PATH):
    for number in range(1, count + 1):
        await vfs.write(namespace.id, path, f"v{number}".encode(), principal_id=principal.id)


#: Every paged operation whose limit and cursor binding the shared tests check.
_PAGED_OPERATIONS = {**_COLLECTION_OPERATIONS, "versions": _versions_page}


async def _page_all(fetch, limit):
    """Follow ``fetch`` to its last page; return the pages and every cursor it handed out."""
    pages, cursors, cursor = [], [], None
    while True:
        page = await fetch(limit=limit, cursor=cursor)
        pages.append(page)
        if page.next_cursor is None:
            return pages, cursors
        assert page.items, "a page that is not the last holds at least one item"
        cursor = page.next_cursor
        cursors.append(cursor)


@pytest.mark.asyncio
async def test_limit_is_a_maximum(vfs_instance):
    """LimitIsAMaximum: 7 files and limit=10 give one page of 7 with no cursor."""
    namespace, principal = await _bootstrap(vfs_instance)
    await _write_files(vfs_instance, namespace, principal, [f"/data/f{i}.txt" for i in range(7)])

    page = await _list_page(vfs_instance, namespace, principal, limit=10)

    assert len(page.items) == 7
    assert page.next_cursor is None
    assert page.truncated_by is None


@pytest.mark.asyncio
async def test_default_page_size_applies(tmp_path):
    """DefaultPageSizeApplies: without limit, a page holds the configured default size."""
    vfs = VFS(
        VFSConfig(
            metadata_store_uri=f"sqlite:///{tmp_path / 'meta.db'}",
            blob_store_uri=f"file:///{tmp_path / 'blobs'}/",
            otel_enabled=False,
            page_size=5,
        )
    )
    await vfs.initialize()
    try:
        namespace, principal = await _bootstrap(vfs)
        await _write_files(vfs, namespace, principal, [f"/data/f{i}.txt" for i in range(8)])

        for operation in _COLLECTION_OPERATIONS.values():
            page = await operation(vfs, namespace, principal)
            assert len(page.items) == 5
            assert page.next_cursor is not None
    finally:
        await vfs.close()


@pytest.mark.asyncio
async def test_exact_multiple_has_no_empty_final_page(vfs_instance):
    """ExactMultipleHasNoEmptyFinalPage: 200 files at limit=100 give exactly two pages."""
    namespace, principal = await _bootstrap(vfs_instance)
    await _write_files(vfs_instance, namespace, principal, [f"/data/f{i:03}.txt" for i in range(200)])

    pages, _ = await _page_all(lambda **kw: _list_page(vfs_instance, namespace, principal, **kw), 100)

    assert [len(page.items) for page in pages] == [100, 100]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", sorted(_PAGED_OPERATIONS))
@pytest.mark.parametrize("limit", [0, 10_001])
async def test_limit_out_of_range_refused(vfs_instance, operation, limit):
    """LimitOutOfRangeRefused: a limit below 1 or above page_max raises ValueError."""
    namespace, principal = await _bootstrap(vfs_instance)

    with pytest.raises(ValueError, match="limit"):
        await _PAGED_OPERATIONS[operation](vfs_instance, namespace, principal, limit=limit)


@pytest.mark.asyncio
async def test_cursor_refused_for_other_arguments(vfs_instance):
    """CursorRefusedForOtherArguments: a list cursor names what it was minted for."""
    namespace, principal = await _bootstrap(vfs_instance)
    other_namespace = await vfs_instance.create_namespace("pagination-other", principal.id)
    await vfs_instance.bootstrap_admin(principal.id, other_namespace.id)
    await _write_files(vfs_instance, namespace, principal, [f"/data/f{i}.txt" for i in range(3)])
    cursor = (await _list_page(vfs_instance, namespace, principal, limit=1)).next_cursor

    misuses = [
        lambda: _list_page(vfs_instance, namespace, principal, path="/other/", cursor=cursor),
        lambda: _list_page(vfs_instance, namespace, principal, recursive=False, cursor=cursor),
        lambda: _list_page(vfs_instance, other_namespace, principal, cursor=cursor),
        lambda: _children_page(vfs_instance, namespace, principal, cursor=cursor),
    ]
    for misuse in misuses:
        with pytest.raises(ValueError, match=r"minted for list\(.*'/data/'"):
            await misuse()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", sorted(_PAGED_OPERATIONS))
async def test_cursor_refused_for_other_principal(vfs_instance, operation):
    """CursorRefusedForOtherPrincipal: another principal cannot resume a cursor."""
    namespace, principal = await _bootstrap(vfs_instance)
    other = await vfs_instance.create_principal("pagination-other-reader")
    await vfs_instance.grant(principal.id, other.id, namespace.id, "/", {"read"})
    await _write_files(vfs_instance, namespace, principal, [f"/data/f{i}.txt" for i in range(3)])
    await _write_history(vfs_instance, namespace, principal, 3)
    fetch = _PAGED_OPERATIONS[operation]
    cursor = (await fetch(vfs_instance, namespace, principal, limit=1)).next_cursor

    with pytest.raises(ValueError, match=f"minted for {operation}"):
        await fetch(vfs_instance, namespace, other, limit=1, cursor=cursor)


@pytest.mark.asyncio
async def test_cursor_survives_writes(vfs_instance):
    """CursorSurvivesWrites: a later write and an unrelated delete do not invalidate a cursor."""
    namespace, principal = await _bootstrap(vfs_instance)
    stable = [f"/data/f{i}.txt" for i in range(4)]
    await _write_files(vfs_instance, namespace, principal, [*stable, "/elsewhere.txt"])
    first = await _list_page(vfs_instance, namespace, principal, limit=2)

    await vfs_instance.write(namespace.id, "/data/g-later.txt", b"x", principal_id=principal.id)
    await vfs_instance.delete(namespace.id, "/elsewhere.txt", principal_id=principal.id)
    listed = [entry.path for entry in first.items]
    cursor = first.next_cursor
    while cursor is not None:
        page = await _list_page(vfs_instance, namespace, principal, limit=2, cursor=cursor)
        listed.extend(entry.path for entry in page.items)
        cursor = page.next_cursor

    assert listed == [*stable, "/data/g-later.txt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", sorted(_COLLECTION_OPERATIONS))
async def test_cursor_does_not_disclose_hidden_path(vfs_instance, operation):
    """CursorDoesNotDiscloseHiddenPath: no cursor names a path under a hidden prefix."""
    namespace, principal = await _bootstrap(vfs_instance)
    reader = await vfs_instance.create_principal("pagination-limited-reader")
    await vfs_instance.grant(principal.id, reader.id, namespace.id, "/", {"read"})
    await vfs_instance.grant(principal.id, reader.id, namespace.id, "/data/secret/", set())
    await _write_files(
        vfs_instance,
        namespace,
        principal,
        [f"/data/a{i}.txt" for i in range(3)] + [f"/data/secret/s{i}.txt" for i in range(3)] + ["/data/z.txt"],
    )
    fetch = _COLLECTION_OPERATIONS[operation]

    pages, cursors = await _page_all(lambda **kw: fetch(vfs_instance, namespace, reader, **kw), 1)

    assert cursors
    assert not any("secret" in str(_cursor_key(cursor)) for cursor in cursors)
    assert not any("secret" in item.path for page in pages for item in page.items)


@pytest.mark.asyncio
async def test_list_children_paged(vfs_instance, monkeypatch):
    """ChildrenPaged, ChildListingDoesNotScanSubtree: 250 children in pages of 100, one store query each."""
    namespace, principal = await _bootstrap(vfs_instance)
    await _write_files(
        vfs_instance,
        namespace,
        principal,
        [f"/p/f{i:03}.txt" for i in range(150)] + [f"/p/d{i:03}/deep/x.txt" for i in range(100)],
    )
    calls = []
    original = vfs_instance._meta.list_children

    async def spy(*args, **kwargs):
        calls.append(kwargs.get("limit"))
        return await original(*args, **kwargs)

    monkeypatch.setattr(vfs_instance._meta, "list_children", spy)

    pages, _ = await _page_all(lambda **kw: _children_page(vfs_instance, namespace, principal, path="/p/", **kw), 100)

    assert [len(page.items) for page in pages] == [100, 100, 50]
    assert [item.path for page in pages for item in page.items] == (
        [f"/p/d{i:03}/" for i in range(100)] + [f"/p/f{i:03}.txt" for i in range(150)]
    )
    assert len(calls) == len(pages)


@pytest.mark.asyncio
async def test_children_interleave_by_name(vfs_instance):
    """ChildrenInterleaveByName: files and directories share one name order."""
    namespace, principal = await _bootstrap(vfs_instance)
    await _write_files(vfs_instance, namespace, principal, ["/p/b.txt", "/p/a/x.txt", "/p/c/y.txt", "/p/d.txt"])

    page = await _children_page(vfs_instance, namespace, principal, path="/p/")

    assert [(type(item).__name__, item.path) for item in page.items] == [
        ("DirectoryEntry", "/p/a/"),
        ("FileMeta", "/p/b.txt"),
        ("DirectoryEntry", "/p/c/"),
        ("FileMeta", "/p/d.txt"),
    ]


@pytest.mark.asyncio
async def test_children_name_tie_file_first(vfs_instance):
    """ChildrenNameTieFileFirst: a file and a directory of the same name list file first, across a page boundary."""
    namespace, principal = await _bootstrap(vfs_instance)
    await _write_files(vfs_instance, namespace, principal, ["/p/x", "/p/x/inner.txt"])

    pages, _ = await _page_all(lambda **kw: _children_page(vfs_instance, namespace, principal, path="/p/", **kw), 1)

    assert [(type(item).__name__, item.path) for page in pages for item in page.items] == [
        ("FileMeta", "/p/x"),
        ("DirectoryEntry", "/p/x/"),
    ]


# --- CollectionPaging: versions ---


@pytest.mark.asyncio
async def test_history_paged_to_end(vfs_instance):
    """HistoryPagedToEnd, ListVersionsNewestFirst: 5 versions at limit=3 give 5, 4, 3 then 2, 1."""
    namespace, principal = await _bootstrap(vfs_instance)
    await _write_history(vfs_instance, namespace, principal, 5)

    pages, _ = await _page_all(lambda **kw: _versions_page(vfs_instance, namespace, principal, **kw), 3)

    assert [[version.version_number for version in page.items] for page in pages] == [[5, 4, 3], [2, 1]]


@pytest.mark.asyncio
async def test_version_before_filters(vfs_instance):
    """VersionBeforeFilters: version_before=4 over 10 versions gives 3, 2, 1 and no cursor."""
    namespace, principal = await _bootstrap(vfs_instance)
    await _write_history(vfs_instance, namespace, principal, 10)

    page = await _versions_page(vfs_instance, namespace, principal, version_before=4)

    assert [version.version_number for version in page.items] == [3, 2, 1]
    assert page.next_cursor is None


@pytest.mark.asyncio
async def test_versions_cursor_bound_to_version_before(vfs_instance):
    """CursorBoundToVersionBefore: a cursor minted with version_before=8 is refused with 6."""
    namespace, principal = await _bootstrap(vfs_instance)
    await _write_history(vfs_instance, namespace, principal, 10)
    cursor = (await _versions_page(vfs_instance, namespace, principal, version_before=8, limit=2)).next_cursor

    resumed = await _versions_page(vfs_instance, namespace, principal, version_before=8, limit=2, cursor=cursor)
    assert [version.version_number for version in resumed.items] == [5, 4]
    with pytest.raises(ValueError, match="minted for versions"):
        await _versions_page(vfs_instance, namespace, principal, version_before=6, limit=2, cursor=cursor)
