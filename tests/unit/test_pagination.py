"""Public list and search pagination contracts."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile

from hypothesis import HealthCheck, example, given, settings, strategies as st
import pytest

from vfs.access.evaluate import allowed
from vfs.config import VFSConfig
from vfs.models import FullTextMatchMode, Permission, SearchType
from vfs.vfs import VFS, _decode_list_cursor


async def _bootstrap(vfs):
    principal = await vfs.create_principal("pagination-admin")
    namespace = await vfs.create_namespace("pagination-namespace", principal.id)
    await vfs.bootstrap_admin(principal.id, namespace.id)
    await vfs.grant(principal.id, principal.id, namespace.id, "/", {"read", "write"})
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
        entries, cursor = await vfs_instance.list(
            namespace.id,
            "/data/",
            principal_id=principal.id,
            recursive=True,
            limit=100,
            cursor=cursor,
        )
        pages.append([entry.path for entry in entries])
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

    entries, cursor = await vfs_instance.list(
        namespace.id,
        "/data/",
        principal_id=principal.id,
        recursive=True,
        limit=2,
    )

    assert [entry.path for entry in entries] == ["/data/file-0.txt", "/data/file-1.txt"]
    assert cursor is not None
    assert not cursor.startswith("/")
    assert cursor != "/data/file-1.txt"

    remaining, next_cursor = await vfs_instance.list(
        namespace.id,
        "/data/",
        principal_id=principal.id,
        recursive=True,
        limit=2,
        cursor=cursor,
    )

    assert [entry.path for entry in remaining] == ["/data/file-2.txt"]
    assert next_cursor is None

    with pytest.raises(ValueError, match="invalid list cursor"):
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
                entries, cursor = await vfs.list(
                    namespace.id,
                    scope,
                    principal_id=reader.id,
                    recursive=True,
                    limit=page_size,
                    cursor=cursor,
                )
                listed.extend(entry.path for entry in entries)
                if cursor is None:
                    break
                assert _decode_list_cursor(cursor) in listed
        finally:
            await vfs.close()

    expected = sorted(path for path in paths if path.startswith(scope) and allowed(rules, path, "read"))
    assert listed == expected
