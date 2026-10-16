"""Public list and search pagination contracts."""

from __future__ import annotations

from hypothesis import HealthCheck, example, given, settings, strategies as st
import pytest
from tests import paging_properties, store_collection_contract
from tests.bulk_seed import seed_files
from tests.paging_properties import cursor_key
from tests.vfs_world import admin_and_reader, self_admin
from ulid import ULID

from vfs.config import VFSConfig
from vfs.errors import NotFoundError
from vfs.models import FullTextMatchMode, SearchType
from vfs.protocols.search import FindPredicates


async def _admin_with_admin_read_write_delete(vfs):
    return await self_admin(
        vfs,
        operations={"admin", "read", "write", "delete"},
        admin_name="pagination-admin",
        namespace_name="pagination-namespace",
    )


@pytest.mark.asyncio
async def test_list_paged_exactly_once(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await _seed_files(vfs_instance, namespace=namespace, paths=[f"/data/file-{index:03}.txt" for index in range(250)])

    pages, _ = await paging_properties.page_all(
        lambda **kw: vfs_instance.list(
            "/data/", namespace_id=namespace.id, principal_id=principal.id, recursive=True, **kw
        ),
        page_size=100,
    )

    assert [len(page.items) for page in pages] == [100, 100, 50]
    paths = [entry.path for page in pages for entry in page.items]
    assert paths == sorted(paths)
    assert len(paths) == len(set(paths)) == 250


async def _three_data_files(vfs):
    """Return ``(namespace, principal)`` with ``/data/file-0.txt`` to ``/data/file-2.txt`` written."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs)
    for index in range(3):
        await vfs.write(f"/data/file-{index}.txt", namespace_id=namespace.id, data=b"x", principal_id=principal.id)
    return namespace, principal


@pytest.mark.asyncio
async def test_list_cursor_is_opaque(vfs_instance):
    """ListDirectoryContents: the cursor is an opaque token, not the raw path of the last item returned."""
    namespace, principal = await _three_data_files(vfs_instance)

    first = await vfs_instance.list(
        "/data/", namespace_id=namespace.id, principal_id=principal.id, recursive=True, limit=2
    )
    cursor = first.next_cursor

    assert [entry.path for entry in first.items] == ["/data/file-0.txt", "/data/file-1.txt"]
    assert cursor is not None
    assert not cursor.startswith("/")
    assert cursor != "/data/file-1.txt"


@pytest.mark.asyncio
async def test_list_cursor_resumes_after_the_first_page(vfs_instance):
    namespace, principal = await _three_data_files(vfs_instance)
    first = await vfs_instance.list(
        "/data/", namespace_id=namespace.id, principal_id=principal.id, recursive=True, limit=2
    )

    remaining = await vfs_instance.list(
        "/data/",
        namespace_id=namespace.id,
        principal_id=principal.id,
        recursive=True,
        limit=2,
        cursor=first.next_cursor,
    )

    assert [entry.path for entry in remaining.items] == ["/data/file-2.txt"]
    assert remaining.next_cursor is None


@pytest.mark.asyncio
async def test_list_refuses_an_invalid_cursor(vfs_instance):
    namespace, principal = await _three_data_files(vfs_instance)

    with pytest.raises(ValueError, match="invalid cursor"):
        await vfs_instance.list(
            "/data/",
            namespace_id=namespace.id,
            principal_id=principal.id,
            recursive=True,
            limit=2,
            cursor="not-a-valid-cursor!!",
        )


@pytest.mark.asyncio
async def test_regex_results_paged(vfs_instance):
    """RegexResultsPaged: 250 matches in pages of 100, 100, 50, each once, in ``grep -r`` order.

    83 files hold three matching lines and one holds one, so a page boundary falls inside a
    file: a path's matches must stay contiguous and in line order across it.
    """
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    for index in range(83):
        content = f"needle a {index}\nplain\nneedle b\nneedle c\n".encode()
        await vfs_instance.write(
            f"/text/file-{index:03}.txt", namespace_id=namespace.id, data=content, principal_id=principal.id
        )
    await vfs_instance.write(
        "/text/single.txt", namespace_id=namespace.id, data=b"needle only\n", principal_id=principal.id
    )

    pages, _ = await paging_properties.page_all(
        lambda **kw: vfs_instance.search(
            "needle",
            namespace_id=namespace.id,
            scope="/text/",
            search_type=SearchType.REGEX,
            principal_id=principal.id,
            **kw,
        ),
        page_size=100,
    )

    assert [len(page.items) for page in pages] == [100, 100, 50]
    matches = [(result.path, result.line_number) for page in pages for result in page.items]
    assert len(matches) == len(set(matches)) == 250
    seen_paths: list[str] = []
    for path, _line in matches:
        if not seen_paths or seen_paths[-1] != path:
            assert path not in seen_paths, f"matches for {path} are not contiguous"
            seen_paths.append(path)
    for path in seen_paths:
        lines = [line for match_path, line in matches if match_path == path]
        assert lines == sorted(lines)


async def _pages_after(first_cursor, *, fetch, page_size):
    """Follow ``fetch(limit=, cursor=)`` from ``first_cursor`` to its last page through ``page_all``."""

    async def resume(*, limit, cursor):
        return await fetch(limit=limit, cursor=cursor or first_cursor)

    pages, _ = await paging_properties.page_all(resume, page_size=page_size)
    return pages


async def _remaining_paths(vfs, *, namespace_id, principal_id, cursor, query, search_type, **kwargs):
    pages = await _pages_after(
        cursor,
        fetch=lambda **kw: vfs.search(
            query,
            namespace_id=namespace_id,
            scope="/text/",
            search_type=search_type,
            principal_id=principal_id,
            **kw,
            **kwargs,
        ),
        page_size=1,
    )
    return [result.path for page in pages for result in page.items]


@pytest.mark.asyncio
async def test_regex_paging_continues_after_the_cursor_row_stops_matching(vfs_instance):
    """The cursor is a position in the result order, not a row that must still exist, so a
    page never ends early with no cursor while results remain."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    for name in ["a", "b", "c", "d"]:
        await vfs_instance.write(
            f"/text/{name}.txt", namespace_id=namespace.id, data=b"needle", principal_id=principal.id
        )
    result_page = await vfs_instance.search(
        "needle",
        namespace_id=namespace.id,
        scope="/text/",
        search_type=SearchType.REGEX,
        principal_id=principal.id,
        limit=2,
    )
    first, cursor = result_page.items, result_page.next_cursor
    await vfs_instance.write("/text/b.txt", namespace_id=namespace.id, data=b"no match now", principal_id=principal.id)

    rest = await _remaining_paths(
        vfs_instance,
        namespace_id=namespace.id,
        principal_id=principal.id,
        cursor=cursor,
        query="needle",
        search_type=SearchType.REGEX,
    )

    assert [result.path for result in first] == ["/text/a.txt", "/text/b.txt"]
    assert rest == ["/text/c.txt", "/text/d.txt"]


@pytest.mark.asyncio
async def test_fulltext_paging_continues_after_the_cursor_rows_score_changes(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    contents = {
        "/text/a.txt": b"alpha beta alpha beta",
        "/text/b.txt": b"alpha beta",
        "/text/c.txt": b"alpha",
    }
    for path, content in contents.items():
        await vfs_instance.write(path, namespace_id=namespace.id, data=content, principal_id=principal.id)
    result_page = await vfs_instance.search(
        "alpha beta",
        namespace_id=namespace.id,
        scope="/text/",
        search_type=SearchType.FULLTEXT,
        principal_id=principal.id,
        match_mode=FullTextMatchMode.ANY,
        limit=1,
    )
    first, cursor = result_page.items, result_page.next_cursor
    await vfs_instance.write(first[0].path, namespace_id=namespace.id, data=b"alpha", principal_id=principal.id)

    rest = await _remaining_paths(
        vfs_instance,
        namespace_id=namespace.id,
        principal_id=principal.id,
        cursor=cursor,
        query="alpha beta",
        search_type=SearchType.FULLTEXT,
        match_mode=FullTextMatchMode.ANY,
    )

    assert set(contents) - {first[0].path} <= set(rest)


@pytest.mark.asyncio
async def test_fulltext_any_pages_in_rank_order(vfs_instance):
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    contents = {
        "/text/a.txt": b"alpha beta alpha beta",
        "/text/b.txt": b"alpha beta",
        "/text/c.txt": b"alpha",
    }
    for path, content in contents.items():
        await vfs_instance.write(path, namespace_id=namespace.id, data=content, principal_id=principal.id)

    pages, _ = await paging_properties.page_all(
        lambda **kw: vfs_instance.search(
            "alpha beta",
            namespace_id=namespace.id,
            scope="/text/",
            search_type=SearchType.FULLTEXT,
            principal_id=principal.id,
            match_mode=FullTextMatchMode.ANY,
            **kw,
        ),
        page_size=1,
    )
    results = [result for page in pages for result in page.items]

    assert [result.score for result in results] == sorted(
        [result.score for result in results],
        reverse=True,
    )
    assert {result.path for result in results} == set(contents)


@pytest.mark.asyncio
async def test_session_search_passes_paging_through(vfs_instance):
    """SearchResultPaging via Session: relative scope, limit and cursor reach vfs.search."""
    from vfs.session import Session

    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    for index in range(3):
        await vfs_instance.write(
            f"/text/{index}.txt", namespace_id=namespace.id, data=b"needle", principal_id=principal.id
        )
    session = Session(vfs_instance, namespace_id=namespace.id, principal_id=principal.id)
    await session.cd("/text")

    result_page = await session.search("needle", scope=".", search_type=SearchType.REGEX, limit=2)
    first, cursor = result_page.items, result_page.next_cursor
    result_page = await session.search("needle", scope=".", search_type=SearchType.REGEX, limit=2, cursor=cursor)
    rest, last_cursor = result_page.items, result_page.next_cursor

    assert [result.path for result in first + rest] == ["/text/0.txt", "/text/1.txt", "/text/2.txt"]
    assert last_cursor is None


#: One VFS serves every example: each case creates its own namespace.
_MODEL_SETTINGS = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)


@_MODEL_SETTINGS
@given(case=paging_properties.LISTING_CASES)
@example(
    case=paging_properties.ListingCase(
        paths=frozenset({"/a", "/a/x", "/a.txt", "/A", "/_", "/é", "/-"}),
        rules={"/": frozenset({"read"})},
        scope="/",
        recursive=True,
        page_size=1,
    )
)
@example(
    case=paging_properties.ListingCase(
        paths=frozenset({"/a/x", "/a.txt/x", "/x/a/a"}),
        rules={"/": frozenset({"read"}), "/a": frozenset(), "/x/a": frozenset({"read"})},
        scope="/",
        recursive=True,
        page_size=1,
    )
)
@example(case=paging_properties.ListingCase(frozenset({"/a", "/A"}), {}, "/", True, 1))
@example(case=paging_properties.ListingCase(frozenset({"/a/a"}), {"/": frozenset({"read"})}, "/A/", True, 1))
@pytest.mark.asyncio
async def test_listings_match_model(vfs_instance, case):
    """list and list_children page to the model's entries, in byte order, over arbitrary trees and grants."""
    await paging_properties.check_listings_match_model(vfs_instance, case=case)


@_MODEL_SETTINGS
@given(case=paging_properties.VERSIONS_CASES)
@pytest.mark.asyncio
async def test_versions_match_model(vfs_instance, case):
    """versions pages to the model's version numbers for any history length and limit."""
    await paging_properties.check_versions_match_model(vfs_instance, case=case)


# --- CollectionPaging: list and list_children ---


async def _write_files(vfs, *, namespace, principal, paths):
    for path in paths:
        await vfs.write(path, namespace_id=namespace.id, data=b"x", principal_id=principal.id)


async def _seed_files(vfs, *, namespace, paths):
    """Insert live, unindexed files at ``paths`` directly into the store, for listing tests that read no content."""
    await seed_files(vfs._meta, namespace_id=namespace.id, paths_to_hashes=dict.fromkeys(paths, "h"), indexed=False)


async def _list_page(vfs, *, namespace, principal, path="/data/", **kwargs):
    return await vfs.list(
        path, namespace_id=namespace.id, principal_id=principal.id, recursive=kwargs.pop("recursive", True), **kwargs
    )


async def _children_page(vfs, *, namespace, principal, path="/data/", **kwargs):
    return await vfs.list_children(path, namespace_id=namespace.id, principal_id=principal.id, **kwargs)


#: Every operation that pages a directory-shaped collection, keyed by name.
_COLLECTION_OPERATIONS = {"list": _list_page, "list_children": _children_page}

#: The file whose history the ``versions`` rows page through; ``_write_history`` creates it.
_HISTORY_PATH = "/data/history.txt"


async def _versions_page(vfs, *, namespace, principal, path=_HISTORY_PATH, **kwargs):
    return await vfs.versions(path, namespace_id=namespace.id, principal_id=principal.id, **kwargs)


async def _write_history(vfs, *, namespace, principal, count, path=_HISTORY_PATH):
    for number in range(1, count + 1):
        await vfs.write(path, namespace_id=namespace.id, data=f"v{number}".encode(), principal_id=principal.id)


def _search_operation(search_type: SearchType, *, query: str):
    """Return a paged-operation callable that runs ``search_type`` over ``/data/``."""

    async def search_page(vfs, *, namespace, principal, path="/data/", **kwargs):
        return await vfs.search(
            query, namespace_id=namespace.id, scope=path, search_type=search_type, principal_id=principal.id, **kwargs
        )

    return search_page


#: Search types over files whose content is ``x``: each type matches every file.
_SEARCH_OPERATIONS = {
    "search-glob": _search_operation(SearchType.GLOB, query="**/*"),
    "search-find": _search_operation(SearchType.FIND, query="*"),
    "search-regex": _search_operation(SearchType.REGEX, query="x"),
    "search-fulltext": _search_operation(SearchType.FULLTEXT, query="x"),
}

#: Every paged operation whose limit and cursor binding the shared tests check.
_PAGED_OPERATIONS = {**_COLLECTION_OPERATIONS, "versions": _versions_page, **_SEARCH_OPERATIONS}


@pytest.mark.asyncio
async def test_limit_is_a_maximum(vfs_instance):
    """LimitIsAMaximum: 7 files and limit=10 give one page of 7 with no cursor."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await _write_files(
        vfs_instance, namespace=namespace, principal=principal, paths=[f"/data/f{i}.txt" for i in range(7)]
    )

    page = await _list_page(vfs_instance, namespace=namespace, principal=principal, limit=10)

    assert len(page.items) == 7
    assert page.next_cursor is None
    assert page.truncated_by is None


@pytest.mark.asyncio
@pytest.mark.parametrize("small_page_vfs", [{"page_size": 5}], indirect=True)
@pytest.mark.parametrize("operation", sorted(_COLLECTION_OPERATIONS))
async def test_default_page_size_applies(small_page_vfs, operation):
    """DefaultPageSizeApplies: without limit, a page holds the configured default size."""
    namespace, principal = await _admin_with_admin_read_write_delete(small_page_vfs)
    await _write_files(
        small_page_vfs, namespace=namespace, principal=principal, paths=[f"/data/f{i}.txt" for i in range(8)]
    )

    page = await _COLLECTION_OPERATIONS[operation](small_page_vfs, namespace=namespace, principal=principal)

    assert len(page.items) == 5
    assert page.next_cursor is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", sorted(_PAGED_OPERATIONS))
async def test_exact_multiple_has_no_empty_final_page(vfs_instance, operation):
    """ExactMultipleHasNoEmptyFinalPage: 200 items at limit=100 give exactly two pages."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    if operation == "versions":
        await _write_history(vfs_instance, namespace=namespace, principal=principal, count=200)
    elif operation in _COLLECTION_OPERATIONS:
        await _seed_files(vfs_instance, namespace=namespace, paths=[f"/data/f{i:03}.txt" for i in range(200)])
    else:
        await _write_files(
            vfs_instance, namespace=namespace, principal=principal, paths=[f"/data/f{i:03}.txt" for i in range(200)]
        )
    fetch = _PAGED_OPERATIONS[operation]

    pages, _ = await paging_properties.page_all(
        lambda **kw: fetch(vfs_instance, namespace=namespace, principal=principal, **kw), page_size=100
    )

    assert [len(page.items) for page in pages] == [100, 100]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", sorted(_PAGED_OPERATIONS))
@pytest.mark.parametrize("limit", [0, VFSConfig().page_max + 1])
async def test_limit_out_of_range_refused(vfs_instance, operation, limit):
    """LimitOutOfRangeRefused: a limit below 1 or above page_max raises ValueError."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)

    with pytest.raises(ValueError, match="limit"):
        await _PAGED_OPERATIONS[operation](vfs_instance, namespace=namespace, principal=principal, limit=limit)


#: Calls that must refuse a cursor minted for a recursive ``list`` of ``/data/`` in the first namespace.
_LIST_CURSOR_MISUSES = {
    "other-path": lambda vfs, *, ns, other_ns, who, cursor: _list_page(
        vfs, namespace=ns, principal=who, path="/other/", cursor=cursor
    ),
    "non-recursive": lambda vfs, *, ns, other_ns, who, cursor: _list_page(
        vfs, namespace=ns, principal=who, recursive=False, cursor=cursor
    ),
    "other-namespace": lambda vfs, *, ns, other_ns, who, cursor: _list_page(
        vfs, namespace=other_ns, principal=who, cursor=cursor
    ),
    "search": lambda vfs, *, ns, other_ns, who, cursor: _SEARCH_OPERATIONS["search-glob"](
        vfs, namespace=ns, principal=who, cursor=cursor
    ),
    "list_children": lambda vfs, *, ns, other_ns, who, cursor: _children_page(
        vfs, namespace=ns, principal=who, cursor=cursor
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("misuse", list(_LIST_CURSOR_MISUSES))
async def test_cursor_refused_for_other_arguments(vfs_instance, misuse):
    """CursorRefusedForOtherArguments: a list cursor names what it was minted for."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    other_namespace = await vfs_instance.create_namespace("pagination-other", principal_id=principal.id)
    await vfs_instance.bootstrap_admin(principal_id=principal.id, namespace_id=other_namespace.id)
    await _write_files(
        vfs_instance, namespace=namespace, principal=principal, paths=[f"/data/f{i}.txt" for i in range(3)]
    )
    cursor = (await _list_page(vfs_instance, namespace=namespace, principal=principal, limit=1)).next_cursor

    with pytest.raises(ValueError, match=r"minted for list\(.*'/data/'"):
        await _LIST_CURSOR_MISUSES[misuse](
            vfs_instance, ns=namespace, other_ns=other_namespace, who=principal, cursor=cursor
        )


#: Calls that must refuse a ``list_children`` cursor for ``/data/`` or a ``versions`` cursor for
#: ``_HISTORY_PATH``, both minted in the first namespace: (cursor kind, call).
_CHILDREN_AND_VERSIONS_CURSOR_MISUSES = {
    "children-other-path": (
        "list_children",
        lambda vfs, *, ns, other_ns, who, cursor: _children_page(
            vfs, namespace=ns, principal=who, path="/other/", cursor=cursor
        ),
    ),
    "children-other-namespace": (
        "list_children",
        lambda vfs, *, ns, other_ns, who, cursor: _children_page(
            vfs, namespace=other_ns, principal=who, cursor=cursor
        ),
    ),
    "children-as-non-recursive-list": (
        "list_children",
        lambda vfs, *, ns, other_ns, who, cursor: _list_page(
            vfs, namespace=ns, principal=who, recursive=False, cursor=cursor
        ),
    ),
    "versions-other-path": (
        "versions",
        lambda vfs, *, ns, other_ns, who, cursor: _versions_page(
            vfs, namespace=ns, principal=who, path="/data/other-history.txt", cursor=cursor
        ),
    ),
    "versions-other-namespace": (
        "versions",
        lambda vfs, *, ns, other_ns, who, cursor: _versions_page(
            vfs, namespace=other_ns, principal=who, cursor=cursor
        ),
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("misuse", list(_CHILDREN_AND_VERSIONS_CURSOR_MISUSES))
async def test_children_and_versions_cursors_refused_for_other_arguments(vfs_instance, misuse):
    """CursorRefusedForOtherArguments: list_children and versions cursors are bound to their path and namespace."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    other_namespace = await vfs_instance.create_namespace("pagination-other", principal_id=principal.id)
    await vfs_instance.bootstrap_admin(principal_id=principal.id, namespace_id=other_namespace.id)
    await vfs_instance.grant(
        grantor_id=principal.id,
        grantee_id=principal.id,
        namespace_id=other_namespace.id,
        path_prefix="/",
        operations={"read", "write"},
    )
    for space in (namespace, other_namespace):
        await _write_files(
            vfs_instance,
            namespace=space,
            principal=principal,
            paths=[f"/{d}/f{i}.txt" for d in ("data", "other") for i in range(3)],
        )
        for path in (_HISTORY_PATH, "/data/other-history.txt"):
            await _write_history(vfs_instance, namespace=space, principal=principal, count=3, path=path)
    kind, call = _CHILDREN_AND_VERSIONS_CURSOR_MISUSES[misuse]
    if kind == "list_children":
        cursor = (await _children_page(vfs_instance, namespace=namespace, principal=principal, limit=1)).next_cursor
        minted_for = r"minted for list_children\(.*'/data/'"
    else:
        cursor = (await _versions_page(vfs_instance, namespace=namespace, principal=principal, limit=1)).next_cursor
        minted_for = rf"minted for versions\(.*'{_HISTORY_PATH}'"

    with pytest.raises(ValueError, match=minted_for):
        await call(vfs_instance, ns=namespace, other_ns=other_namespace, who=principal, cursor=cursor)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", sorted(_PAGED_OPERATIONS))
async def test_cursor_refused_for_other_principal(vfs_instance, operation):
    """CursorRefusedForOtherPrincipal: another principal cannot resume a cursor."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    other = await vfs_instance.create_principal("pagination-other-reader")
    await vfs_instance.grant(
        grantor_id=principal.id,
        grantee_id=other.id,
        namespace_id=namespace.id,
        path_prefix="/",
        operations={"read"},
    )
    await _write_files(
        vfs_instance, namespace=namespace, principal=principal, paths=[f"/data/f{i}.txt" for i in range(3)]
    )
    await _write_history(vfs_instance, namespace=namespace, principal=principal, count=3)
    fetch = _PAGED_OPERATIONS[operation]
    cursor = (await fetch(vfs_instance, namespace=namespace, principal=principal, limit=1)).next_cursor

    with pytest.raises(ValueError, match=f"minted for {operation.split('-')[0]}\\("):
        await fetch(vfs_instance, namespace=namespace, principal=other, limit=1, cursor=cursor)


#: A search that mints a cursor, and the same search with exactly one argument other than
#: ``limit`` changed: (minting arguments, changed arguments).
_SEARCH_ARGUMENT_CHANGES = {
    "query": ({"query": "x", "search_type": SearchType.REGEX}, {"query": "[x]"}),
    "search_type": ({"query": "**/*", "search_type": SearchType.GLOB}, {"search_type": SearchType.FIND}),
    "scope": ({"query": "x", "search_type": SearchType.REGEX}, {"scope": "/"}),
    "recursive": ({"query": "x", "search_type": SearchType.REGEX}, {"recursive": False}),
    "match_mode": (
        {"query": "x", "search_type": SearchType.FULLTEXT, "match_mode": FullTextMatchMode.ALL},
        {"match_mode": FullTextMatchMode.ANY},
    ),
    "find_predicates": (
        {"query": "*", "search_type": SearchType.FIND},
        {"find_predicates": FindPredicates(type="file")},
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("argument", list(_SEARCH_ARGUMENT_CHANGES))
async def test_search_cursor_refused_for_other_arguments(vfs_instance, argument):
    """CursorRefusedForOtherArguments: a search cursor is accepted only with the arguments that minted it."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await _write_files(
        vfs_instance, namespace=namespace, principal=principal, paths=[f"/data/f{i}.txt" for i in range(3)]
    )
    minted_with, changed = _SEARCH_ARGUMENT_CHANGES[argument]

    async def search(*, query, search_type, scope="/data/", **kwargs):
        return await vfs_instance.search(
            query,
            namespace_id=namespace.id,
            scope=scope,
            search_type=search_type,
            principal_id=principal.id,
            limit=1,
            **kwargs,
        )

    cursor = (await search(**minted_with)).next_cursor
    assert cursor is not None

    with pytest.raises(ValueError, match=r"minted for search\("):
        await search(**{**minted_with, **changed}, cursor=cursor)


@pytest.mark.asyncio
async def test_cursor_survives_writes(vfs_instance):
    """CursorSurvivesWrites: a later write and an unrelated delete do not invalidate a cursor."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    stable = [f"/data/f{i}.txt" for i in range(4)]
    await _write_files(vfs_instance, namespace=namespace, principal=principal, paths=[*stable, "/elsewhere.txt"])
    first = await _list_page(vfs_instance, namespace=namespace, principal=principal, limit=2)

    await vfs_instance.write("/data/g-later.txt", namespace_id=namespace.id, data=b"x", principal_id=principal.id)
    await vfs_instance.delete("/elsewhere.txt", namespace_id=namespace.id, principal_id=principal.id)
    rest = await _pages_after(
        first.next_cursor,
        fetch=lambda **kw: _list_page(vfs_instance, namespace=namespace, principal=principal, **kw),
        page_size=2,
    )
    listed = [entry.path for page in [first, *rest] for entry in page.items]

    assert listed == [*stable, "/data/g-later.txt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", sorted({**_COLLECTION_OPERATIONS, **_SEARCH_OPERATIONS}))
async def test_cursor_survives_writes_on_every_paged_collection(vfs_instance, operation):
    """CursorSurvivesWrites: a write and an unrelated delete between pages leave the cursor valid,
    and every file that stayed visible appears exactly once.
    """
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    stable = [f"/data/f{i}.txt" for i in range(4)]
    await _write_files(vfs_instance, namespace=namespace, principal=principal, paths=[*stable, "/elsewhere.txt"])
    fetch = _PAGED_OPERATIONS[operation]
    first = await fetch(vfs_instance, namespace=namespace, principal=principal, limit=2)

    await vfs_instance.write("/data/g-later.txt", namespace_id=namespace.id, data=b"x", principal_id=principal.id)
    await vfs_instance.delete("/elsewhere.txt", namespace_id=namespace.id, principal_id=principal.id)
    rest = await _pages_after(
        first.next_cursor,
        fetch=lambda **kw: fetch(vfs_instance, namespace=namespace, principal=principal, **kw),
        page_size=2,
    )
    paths = [item.path for page in [first, *rest] for item in page.items]

    assert [paths.count(path) for path in stable] == [1, 1, 1, 1]


@pytest.mark.asyncio
async def test_versions_of_a_path_with_no_file_raises_not_found(vfs_instance):
    """VersionsOfMissingPathNotFound: history of a path no file owns raises NotFoundError, as stat and read do."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)

    with pytest.raises(NotFoundError):
        await vfs_instance.versions("/data/never.txt", namespace_id=namespace.id, principal_id=principal.id)
    with pytest.raises(NotFoundError):
        [
            v
            async for v in vfs_instance.iter_versions(
                "/data/never.txt", namespace_id=namespace.id, principal_id=principal.id
            )
        ]


@pytest.mark.asyncio
async def test_versions_cursor_after_move_raises_not_found(vfs_instance):
    """VersionsCursorAfterMoveNotFound: a history cursor replayed after its file moved away raises NotFoundError."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await _write_history(vfs_instance, namespace=namespace, principal=principal, count=5)
    first = await _versions_page(vfs_instance, namespace=namespace, principal=principal, limit=2)
    await vfs_instance.move(
        namespace_id=namespace.id, src=_HISTORY_PATH, dst="/data/moved.txt", principal_id=principal.id
    )

    with pytest.raises(NotFoundError):
        await _versions_page(vfs_instance, namespace=namespace, principal=principal, limit=2, cursor=first.next_cursor)
    moved = [
        v
        async for v in vfs_instance.iter_versions(
            "/data/moved.txt", namespace_id=namespace.id, principal_id=principal.id
        )
    ]

    assert [v.version_number for v in moved] == [5, 4, 3, 2, 1]


@pytest.mark.asyncio
async def test_versions_cursor_survives_a_newer_version(vfs_instance):
    """CursorSurvivesWrites for history: a version written between pages leaves the cursor valid,
    and every version that existed when paging began appears exactly once.
    """
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await _write_history(vfs_instance, namespace=namespace, principal=principal, count=5)
    first = await _versions_page(vfs_instance, namespace=namespace, principal=principal, limit=2)

    await vfs_instance.write(_HISTORY_PATH, namespace_id=namespace.id, data=b"v6", principal_id=principal.id)
    rest = await _pages_after(
        first.next_cursor,
        fetch=lambda **kw: _versions_page(vfs_instance, namespace=namespace, principal=principal, **kw),
        page_size=2,
    )

    assert [v.version_number for page in [first, *rest] for v in page.items] == [5, 4, 3, 2, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", [*sorted({**_COLLECTION_OPERATIONS, **_SEARCH_OPERATIONS}), "search-regex-brute-force"]
)
async def test_cursor_does_not_disclose_hidden_path(vfs_instance, monkeypatch, operation):
    """CursorDoesNotDiscloseHiddenPath: no cursor names a path under a hidden prefix.

    ``search-regex-brute-force`` runs REGEX without the store's native text search, whose
    cursor key is the last file the scan read rather than a returned match.
    """
    if operation == "search-regex-brute-force":
        monkeypatch.setattr(vfs_instance._meta, "native_text_search", lambda: None)
        operation = "search-regex"
    namespace, principal, reader = await admin_and_reader(
        vfs_instance,
        grants={"/": {"read"}, "/data/secret/": set()},
        namespace_name="pagination-namespace",
        admin_name="pagination-admin",
        reader_name="pagination-limited-reader",
    )
    await _write_files(
        vfs_instance,
        namespace=namespace,
        principal=principal,
        paths=[f"/data/a{i}.txt" for i in range(3)] + [f"/data/secret/s{i}.txt" for i in range(3)] + ["/data/z.txt"],
    )
    fetch = {**_COLLECTION_OPERATIONS, **_SEARCH_OPERATIONS}[operation]

    pages, keys = await paging_properties.page_all(
        lambda **kw: fetch(vfs_instance, namespace=namespace, principal=reader, **kw), page_size=1
    )

    assert keys
    assert not any("secret" in str(key) for key in keys)
    assert not any("secret" in item.path for page in pages for item in page.items)


@pytest.mark.asyncio
async def test_list_children_paged(vfs_instance, monkeypatch):
    """ChildrenPaged, ChildListingDoesNotScanSubtree on SQLite."""
    await store_collection_contract.check_child_listing_issues_one_statement_per_page(
        vfs_instance, monkeypatch=monkeypatch
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 100])
async def test_children_interleave_by_name(vfs_instance, limit):
    """ChildrenInterleaveByName: files and directories share one name order, across page boundaries.

    The name ``a`` sorts before ``a.txt``, although the path ``/p/a/`` sorts after
    ``/p/a.txt`` (``/`` is 0x2F, ``.`` is 0x2E).
    """
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await _write_files(
        vfs_instance,
        namespace=namespace,
        principal=principal,
        paths=["/p/b.txt", "/p/a.txt", "/p/a/x.txt", "/p/c/y.txt"],
    )

    pages, _ = await paging_properties.page_all(
        lambda **kw: _children_page(vfs_instance, namespace=namespace, principal=principal, path="/p/", **kw),
        page_size=limit,
    )

    assert [(type(item).__name__, item.path) for page in pages for item in page.items] == [
        ("DirectoryEntry", "/p/a/"),
        ("FileMeta", "/p/a.txt"),
        ("FileMeta", "/p/b.txt"),
        ("DirectoryEntry", "/p/c/"),
    ]


@pytest.mark.asyncio
async def test_children_name_tie_file_first(vfs_instance):
    """ChildrenNameTieFileFirst: a file and a directory of the same name list file first, across a page boundary."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await _write_files(vfs_instance, namespace=namespace, principal=principal, paths=["/p/x", "/p/x/inner.txt"])

    pages, _ = await paging_properties.page_all(
        lambda **kw: _children_page(vfs_instance, namespace=namespace, principal=principal, path="/p/", **kw),
        page_size=1,
    )

    assert [(type(item).__name__, item.path) for page in pages for item in page.items] == [
        ("FileMeta", "/p/x"),
        ("DirectoryEntry", "/p/x/"),
    ]


# --- CollectionPaging: versions ---


@pytest.mark.asyncio
async def test_history_paged_to_end(vfs_instance):
    """HistoryPagedToEnd, ListVersionsNewestFirst: 5 versions at limit=3 give 5, 4, 3 then 2, 1."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await _write_history(vfs_instance, namespace=namespace, principal=principal, count=5)

    pages, _ = await paging_properties.page_all(
        lambda **kw: _versions_page(vfs_instance, namespace=namespace, principal=principal, **kw), page_size=3
    )

    assert [[version.version_number for version in page.items] for page in pages] == [[5, 4, 3], [2, 1]]


# --- Search cursors ---


#: The index of the path in each search type's cursor key over a native store.
#: Keys of the wrong shape for each search type over a native store.
_MALFORMED_SEARCH_KEYS = [
    ("search-glob", []),
    ("search-glob", [5]),
    ("search-glob", ["/data/f0.txt", 1]),
    ("search-find", [None]),
    ("search-regex", ["/data/f0.txt", 1]),
    ("search-regex", [1, 2, 3]),
    ("search-regex", ["hash", "/data/f0.txt", True]),
    ("search-regex", ["hash", "/data/f0.txt", "1"]),
    ("search-regex", ["hash", "/data/f0.txt", -1]),
    ("search-fulltext", ["1.0", "hash", "/data/f0.txt"]),
    ("search-fulltext", [True, "hash", "/data/f0.txt"]),
    ("search-fulltext", [1.0, "hash"]),
    ("search-fulltext", [float("inf"), "hash", "/data/f0.txt"]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "key"), _MALFORMED_SEARCH_KEYS)
async def test_search_cursor_with_malformed_key_refused(vfs_instance, operation, key):
    """A search cursor whose key has the wrong shape for its search type is an invalid cursor."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await _write_files(
        vfs_instance, namespace=namespace, principal=principal, paths=[f"/data/f{i}.txt" for i in range(3)]
    )
    fetch = _SEARCH_OPERATIONS[operation]
    cursor = (await fetch(vfs_instance, namespace=namespace, principal=principal, limit=1)).next_cursor

    with pytest.raises(ValueError, match="invalid cursor"):
        await fetch(
            vfs_instance,
            namespace=namespace,
            principal=principal,
            limit=1,
            cursor=paging_properties.with_key(cursor, key=key),
        )


#: Any JSON value a tampered cursor key could hold, including paths and hashes of the scope.
_JSON_KEY_PART = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats()
    | st.text(max_size=12)
    | st.sampled_from(["/data/a0.txt", "/data/secret/s0.txt", "/data/z.txt", "/data/", "/"]),
    lambda children: st.lists(children, max_size=3),
    max_leaves=6,
)


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(
    operation=st.sampled_from([*sorted(_SEARCH_OPERATIONS), "search-regex-brute-force"]),
    key=st.lists(_JSON_KEY_PART, max_size=4),
)
@pytest.mark.asyncio
async def test_tampered_search_cursor_stays_inside_the_callers_results(vfs_instance, operation, key):
    """PageAndCursor: a cursor whose key is replaced by any JSON value is refused, or it pages
    only results the caller's own query returns; it never reveals a path the caller cannot read.
    """
    native_text_search = vfs_instance._meta.native_text_search
    if operation == "search-regex-brute-force":
        vfs_instance._meta.native_text_search = lambda: None
        operation = "search-regex"
    try:
        suffix = str(ULID())
        namespace, admin, reader = await admin_and_reader(
            vfs_instance,
            grants={"/": {"read"}, "/data/secret/": set()},
            namespace_name=f"tamper-{suffix}",
            admin_name=f"tamper-admin-{suffix}",
            reader_name=f"tamper-reader-{suffix}",
        )
        await _write_files(
            vfs_instance,
            namespace=namespace,
            principal=admin,
            paths=[f"/data/a{i}.txt" for i in range(3)] + ["/data/secret/s0.txt", "/data/z.txt"],
        )
        fetch = _SEARCH_OPERATIONS[operation]
        visible = {
            item.path for item in (await fetch(vfs_instance, namespace=namespace, principal=reader, limit=1000)).items
        }
        cursor = (await fetch(vfs_instance, namespace=namespace, principal=reader, limit=1)).next_cursor

        try:
            page = await fetch(
                vfs_instance,
                namespace=namespace,
                principal=reader,
                limit=2,
                cursor=paging_properties.with_key(cursor, key=key),
            )
        except ValueError:
            return

        assert {item.path for item in page.items} <= visible
        if page.next_cursor is not None:
            assert "secret" not in str(cursor_key(page.next_cursor))
    finally:
        vfs_instance._meta.native_text_search = native_text_search


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False], ids=["native-regex", "brute-force-regex"])
async def test_regex_cursor_resuming_inside_a_hidden_file_reveals_nothing(vfs_instance, monkeypatch, native):
    """InvisiblePruning: a REGEX cursor that resumes inside a file the caller cannot read returns none of its lines.

    The hidden file holds the same content as the visible ones, so a native cursor naming it
    is an occurrence of the cursor's content hash, and the resumed read starts before its
    second matching line.  No visible file sorts after the hidden one, so that line is the
    only result the page could hold.
    """
    if not native:
        monkeypatch.setattr(vfs_instance._meta, "native_text_search", lambda: None)
    namespace, admin, reader = await admin_and_reader(
        vfs_instance,
        grants={"/": {"read"}, "/data/secret/": set()},
        namespace_name="hidden-resume-namespace",
        admin_name="hidden-resume-admin",
        reader_name="hidden-resume-reader",
    )
    hidden = "/data/secret/s.txt"
    for path in ["/data/a.txt", "/data/b.txt", hidden]:
        await vfs_instance.write(path, namespace_id=namespace.id, data=b"x\nx\n", principal_id=admin.id)
    fetch = _SEARCH_OPERATIONS["search-regex"]
    cursor = (await fetch(vfs_instance, namespace=namespace, principal=reader, limit=1)).next_cursor
    forged = [cursor_key(cursor)[0], hidden, 1] if native else [hidden, 1]

    page = await fetch(
        vfs_instance,
        namespace=namespace,
        principal=reader,
        limit=10,
        cursor=paging_properties.with_key(cursor, key=forged),
    )

    assert (page.items, page.next_cursor) == ([], None)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", sorted(_SEARCH_OPERATIONS))
@pytest.mark.parametrize(
    ("scope", "recursive", "forged_path"),
    [
        ("/data/", True, "/other/c.txt"),
        ("/data/", False, "/data/sub/b.txt"),
        ("/", True, "trashed"),
    ],
    ids=["outside-scope", "below-non-recursive-scope", "trash"],
)
async def test_search_cursor_outside_the_query_refused(vfs_instance, operation, scope, recursive, forged_path):
    """A cursor key naming a path the minting query never selects is an invalid cursor.

    Every file holds the same content, so the forged path is an occurrence of the cursor's
    content hash that a native search would otherwise resume.
    """
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await _write_files(
        vfs_instance,
        namespace=namespace,
        principal=principal,
        paths=["/data/a.txt", "/data/b.txt", "/data/c.txt", "/data/sub/b.txt", "/other/c.txt"],
    )
    occupant = await vfs_instance.stat("/data/b.txt", namespace_id=namespace.id, principal_id=principal.id)
    await vfs_instance.move(
        namespace_id=namespace.id, src="/data/a.txt", dst="/data/b.txt", principal_id=principal.id, replace=True
    )
    if forged_path == "trashed":
        forged_path = f"/.trash/{occupant.id}/b.txt"
    fetch = _SEARCH_OPERATIONS[operation]
    cursor = (
        await fetch(vfs_instance, namespace=namespace, principal=principal, path=scope, recursive=recursive, limit=1)
    ).next_cursor
    key = [forged_path if isinstance(part, str) and part.startswith("/") else part for part in cursor_key(cursor)]

    with pytest.raises(ValueError, match="invalid cursor"):
        await fetch(
            vfs_instance,
            namespace=namespace,
            principal=principal,
            path=scope,
            recursive=recursive,
            limit=1,
            cursor=paging_properties.with_key(cursor, key=key),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", sorted(_SEARCH_OPERATIONS))
@pytest.mark.parametrize(
    ("scope", "recursive"),
    [("/", True), ("/", False), ("/data", True), ("/data", False), ("/.trash/", True)],
)
async def test_search_cursors_accepted_across_scope_shapes(vfs_instance, operation, scope, recursive):
    """Every cursor a search mints is accepted: paging at limit=1 returns the one-page result.

    Covers the root scope, a scope without a trailing slash, and a trash scope, each of
    which the cursor-key check must admit.
    """
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    await _write_files(
        vfs_instance,
        namespace=namespace,
        principal=principal,
        paths=["/a.txt", "/b.txt", "/data/a.txt", "/data/b.txt", "/data/sub/c.txt"],
    )
    for _ in range(2):
        await vfs_instance.write("/data/b.txt", namespace_id=namespace.id, data=b"x", principal_id=principal.id)
        await vfs_instance.move(
            namespace_id=namespace.id, src="/data/a.txt", dst="/data/b.txt", principal_id=principal.id, replace=True
        )
        await vfs_instance.write("/data/a.txt", namespace_id=namespace.id, data=b"x", principal_id=principal.id)
    fetch = _SEARCH_OPERATIONS[operation]

    whole = await fetch(
        vfs_instance, namespace=namespace, principal=principal, path=scope, recursive=recursive, limit=1000
    )
    pages, _ = await paging_properties.page_all(
        lambda **kw: fetch(
            vfs_instance, namespace=namespace, principal=principal, path=scope, recursive=recursive, **kw
        ),
        page_size=1,
    )

    assert len(whole.items) >= 2
    assert [item.path for page in pages for item in page.items] == [item.path for item in whole.items]


@pytest.mark.asyncio
async def test_regex_resume_inside_a_path_of_a_non_recursive_search(vfs_instance):
    """A page boundary inside a file of a non-recursive REGEX search resumes that file and
    never reaches files below the scope's direct children."""
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    for path, content in {
        "/text/a.txt": b"needle\nneedle\nneedle\n",
        "/text/sub/b.txt": b"needle\nneedle\n",
        "/text/c.txt": b"needle\n",
    }.items():
        await vfs_instance.write(path, namespace_id=namespace.id, data=content, principal_id=principal.id)

    pages, _ = await paging_properties.page_all(
        lambda **kw: vfs_instance.search(
            "needle",
            namespace_id=namespace.id,
            scope="/text/",
            search_type=SearchType.REGEX,
            principal_id=principal.id,
            recursive=False,
            **kw,
        ),
        page_size=2,
    )

    matches = [(result.path, result.line_number) for page in pages for result in page.items]
    assert [len(page.items) for page in pages] == [2, 2]
    assert sorted(matches) == [("/text/a.txt", 1), ("/text/a.txt", 2), ("/text/a.txt", 3), ("/text/c.txt", 1)]
    assert [line for path, line in matches if path == "/text/a.txt"] == [1, 2, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_fulltext_pages_equal_scores_across_distinct_contents(vfs_instance, limit):
    """Results of equal score page by content and path: each path once, none skipped.

    Every document is two words long with one query-term occurrence, so all score alike;
    two paths share one content, so a tie spans contents and paths within a content.
    """
    namespace, principal = await _admin_with_admin_read_write_delete(vfs_instance)
    contents = {f"/text/{name}.txt": f"alpha {name}".encode() for name in ["b", "c", "d", "e"]}
    contents["/text/f.txt"] = contents["/text/b.txt"]
    for path, content in contents.items():
        await vfs_instance.write(path, namespace_id=namespace.id, data=content, principal_id=principal.id)

    pages, _ = await paging_properties.page_all(
        lambda **kw: vfs_instance.search(
            "alpha",
            namespace_id=namespace.id,
            scope="/text/",
            search_type=SearchType.FULLTEXT,
            principal_id=principal.id,
            **kw,
        ),
        page_size=limit,
    )

    results = [result for page in pages for result in page.items]
    assert len({result.score for result in results}) == 1
    assert sorted(result.path for result in results) == sorted(contents)
    assert [len(page.items) for page in pages[:-1]] == [limit] * (len(pages) - 1)
