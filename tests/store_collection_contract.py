"""Collection-query contract checks shared by the SQLite, Postgres, and MongoDB store suites.

Each ``check_*`` coroutine takes an initialized, empty metadata store and asserts one
scenario of storage ``MetadataStoreProtocol`` or file-operations ``ListDirectoryChildren``.
The per-store suites call them from thin test wrappers, so every family runs the same
assertions.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ulid import ULID

from vfs.models import DirectoryEntry, FileMeta, Permission, VersionMeta

NS = "ns1"


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def put_file(
    store: Any, path: str, *, content_hash: str = "h0", tombstone: bool = False, ns: str = NS
) -> FileMeta:
    """Create a file at ``path`` whose current version holds ``content_hash``."""
    now = _now()
    file_meta = FileMeta(
        namespace_id=ns,
        path=path,
        current_version_id="",
        current_version_number=0,
        created_at=now,
        updated_at=now,
    )
    await store.put_file(file_meta)
    version = VersionMeta(
        id=str(ULID()),
        file_id=file_meta.id,
        namespace_id=ns,
        version_number=1,
        content_hash=content_hash,
        size=1,
        created_at=now,
        created_by="p1",
        is_tombstone=tombstone,
    )
    await store.put_version(version)
    return file_meta


def read_rules(*, granted: str = "/", denied: tuple[str, ...] = ()) -> list[Permission]:
    """Return rules granting read on ``granted`` and nothing on each ``denied`` prefix."""
    now = _now()
    rules = [
        Permission(
            id=str(ULID()),
            principal_id="p1",
            namespace_id=NS,
            path_prefix=granted,
            operations={"read"},
            created_at=now,
        )
    ]
    rules += [
        Permission(
            id=str(ULID()), principal_id="p1", namespace_id=NS, path_prefix=prefix, operations=set(), created_at=now
        )
        for prefix in denied
    ]
    return rules


async def _pages(fetch: Any, key: Any, limit: int) -> list[list[Any]]:
    """Follow a store query to its last page; ``key`` maps the last item to the next position."""
    pages: list[list[Any]] = []
    positions: set[Any] = set()
    after = None
    while True:
        items, has_more = await fetch(after=after, limit=limit)
        pages.append(items)
        if not has_more:
            assert items or len(pages) == 1, "has_more was set before an empty final page"
            return pages
        assert items, "a non-final page is never empty"
        after = key(items[-1])
        assert after not in positions, f"paging returned position {after!r} twice"
        positions.add(after)


async def check_list_dir_paged(store: Any) -> None:
    """ListDirPaged: 250 files, bound 100 -> 100, 100, 50 in path order, exactly once."""
    paths = [f"/data/f{i:03}.txt" for i in range(250)]
    for path in reversed(paths):
        await put_file(store, path)

    pages = await _pages(lambda **kw: store.list_dir(NS, "/data/", recursive=True, **kw), lambda item: item.path, 100)

    assert [len(page) for page in pages] == [100, 100, 50]
    assert [item.path for page in pages for item in page] == paths


async def check_list_versions_paged(store: Any) -> None:
    """ListVersionsPaged: 120 versions, bound 50 -> 120-71, 70-21, 20-1."""
    file_meta = await put_file(store, "/v.txt")
    for number in range(2, 121):
        await store.put_version(
            VersionMeta(
                id=str(ULID()),
                file_id=file_meta.id,
                namespace_id=NS,
                version_number=number,
                content_hash=f"h{number}",
                size=1,
                created_at=_now(),
                created_by="p1",
            )
        )

    pages = await _pages(lambda **kw: store.list_versions(file_meta.id, **kw), lambda item: item.version_number, 50)

    assert [[item.version_number for item in page] for page in pages] == [
        list(range(120, 70, -1)),
        list(range(70, 20, -1)),
        list(range(20, 0, -1)),
    ]

    before_page, has_more = await store.list_versions(file_meta.id, version_before=5, limit=50)
    assert [item.version_number for item in before_page] == [4, 3, 2, 1]
    assert has_more is False


async def check_page_bound_counts_visible_entries(store: Any) -> None:
    """PageBoundCountsVisibleEntries: half of 300 files hidden; non-final pages hold 100 visible."""
    for i in range(150):
        await put_file(store, f"/data/g{i:03}.txt")
        await put_file(store, f"/data/h/{i:03}.txt")
    rules = read_rules(denied=("/data/h/",))

    for fetch, key in (
        (lambda **kw: store.list_dir(NS, "/data/", recursive=True, read_rules=rules, **kw), lambda item: item.path),
        (lambda **kw: store.list_search_files(NS, "/data/", read_rules=rules, **kw), lambda item: item[0].path),
    ):
        pages = await _pages(fetch, key, 100)
        paths = [(item[0] if isinstance(item, tuple) else item).path for page in pages for item in page]
        assert [len(page) for page in pages] == [100, 50]
        assert not any(path.startswith("/data/h/") for path in paths)


async def check_search_selection_paged(store: Any) -> None:
    """SearchSelectionPagedOnEveryFamily: 250 files -> 100, 100, 50 with their current versions."""
    paths = [f"/s/f{i:03}.py" for i in range(250)]
    for path in paths:
        await put_file(store, path, content_hash=f"c{path}")
    await put_file(store, "/.trash/x/f.py")
    await put_file(store, "/elsewhere.py")

    pages = await _pages(lambda **kw: store.list_search_files(NS, "/s/", **kw), lambda item: item[0].path, 100)

    assert [len(page) for page in pages] == [100, 100, 50]
    assert [meta.path for page in pages for meta, _ in page] == paths
    assert all(version.content_hash == f"c{meta.path}" for page in pages for meta, version in page)
    assert all(version.id == meta.current_version_id for page in pages for meta, version in page)


async def check_list_search_files_excludes_tombstoned_current_version(store: Any) -> None:
    """A file whose current version is a tombstone is not a search candidate."""
    await put_file(store, "/s/live.py")
    await put_file(store, "/s/gone.py", tombstone=True)

    items, has_more = await store.list_search_files(NS, "/s/", limit=10)

    assert [meta.path for meta, _ in items] == ["/s/live.py"]
    assert has_more is False


async def check_search_files_respect_parent_path(store: Any) -> None:
    """A non-recursive selection returns only direct files; ``/src/`` and ``/src`` agree."""
    await put_file(store, "/src/a.py")
    await put_file(store, "/src/deep/b.py")

    for parent in ("/src/", "/src"):
        items, _ = await store.list_search_files(NS, "/src/", parent_path=parent, limit=10)
        assert [meta.path for meta, _ in items] == ["/src/a.py"]


async def check_visible_occurrences_paged(store: Any) -> None:
    """3 hashes x 40 occurrences, bound 50: (content_hash, path) order, once each, none hidden."""
    hashes = ["ha", "hb", "hc"]
    expected = []
    for content_hash in hashes:
        for i in range(40):
            path = f"/o/{content_hash}/{i:02}.txt"
            await put_file(store, path, content_hash=content_hash)
            expected.append((content_hash, path))
        await put_file(store, f"/o/hidden/{content_hash}.txt", content_hash=content_hash)
    await put_file(store, "/o/other.txt", content_hash="hz")
    rules = read_rules(denied=("/o/hidden/",))

    pages = await _pages(
        lambda **kw: store.visible_occurrences(NS, "/o/", hashes, read_rules=rules, **kw),
        lambda item: (item[1].content_hash, item[0].path),
        50,
    )

    assert [len(page) for page in pages] == [50, 50, 20]
    assert [(version.content_hash, meta.path) for page in pages for meta, version in page] == expected


def _child_key(item: FileMeta | DirectoryEntry) -> tuple[str, bool]:
    """Return the ``(name, is_dir)`` position of a ``list_children`` entry."""
    if isinstance(item, DirectoryEntry):
        return item.name, True
    return item.path.rsplit("/", 1)[-1], False


async def check_list_children_order(store: Any) -> None:
    """ChildrenInterleaveByName, ChildrenNameTieFileFirst, ChildrenUnicodeByteOrder.

    The order is checked in one page and one entry per page, so the file ``x`` and the
    directory ``x/`` also fall on either side of a page boundary.
    """
    for path in (
        "/p/é.txt",
        "/p/z.txt",
        "/p/Z.txt",
        "/p/x",
        "/p/x/inner.txt",
        "/p/a.txt",
        "/p/a/1.txt",
        "/p/a/2.txt",
        "/p/m.txt",
    ):
        await put_file(store, path)
    expected = [
        ("FileMeta", "/p/Z.txt"),
        ("DirectoryEntry", "/p/a/"),
        ("FileMeta", "/p/a.txt"),
        ("FileMeta", "/p/m.txt"),
        ("FileMeta", "/p/x"),
        ("DirectoryEntry", "/p/x/"),
        ("FileMeta", "/p/z.txt"),
        ("FileMeta", "/p/é.txt"),
    ]

    for limit in (100, 1):
        pages = await _pages(lambda **kw: store.list_children(NS, "/p/", **kw), _child_key, limit)
        assert [(type(item).__name__, item.path) for page in pages for item in page] == expected


async def check_search_files_byte_order(store: Any) -> None:
    """PathOrderIsByteOrder for the search selection, one entry per page."""
    for path in ("/d/a.txt", "/d/B.txt", "/d/_x.txt", "/d/é.txt"):
        await put_file(store, path)

    pages = await _pages(lambda **kw: store.list_search_files(NS, "/d/", **kw), lambda item: item[0].path, 1)

    assert [meta.path for page in pages for meta, _ in page] == ["/d/B.txt", "/d/_x.txt", "/d/a.txt", "/d/é.txt"]


async def check_list_children_paged_and_ordered(store: Any) -> None:
    """ChildrenPaged, plus the child order checks of :func:`check_list_children_order`."""
    await check_list_children_order(store)

    for i in range(150):
        await put_file(store, f"/q/f{i:03}.txt")
    for i in range(100):
        await put_file(store, f"/q/d{i:03}/deep/x.txt")

    pages = await _pages(lambda **kw: store.list_children(NS, "/q/", **kw), _child_key, 100)

    assert [len(page) for page in pages] == [100, 100, 50]
    listed = [item.path for page in pages for item in page]
    assert listed == [f"/q/d{i:03}/" for i in range(100)] + [f"/q/f{i:03}.txt" for i in range(150)]


async def check_get_current_versions(store: Any) -> None:
    """get_current_versions: each requested file's current version, keyed by file id.

    501 files cross the store's 500-id chunk; a file with a newer version returns that
    version, and ids of another namespace or of no file are absent from the result.
    """
    metas = [await put_file(store, f"/cv/{i:03}.txt", content_hash=f"h{i}") for i in range(501)]
    replaced = metas[0]
    await store.put_version(
        VersionMeta(
            id=str(ULID()),
            file_id=replaced.id,
            namespace_id=NS,
            version_number=2,
            content_hash="h-new",
            size=1,
            created_at=_now(),
            created_by="p1",
        )
    )
    elsewhere = await put_file(store, "/cv/elsewhere.txt", ns="ns2")

    current = await store.get_current_versions(NS, [meta.id for meta in metas] + [elsewhere.id, "no-such-file"])

    assert set(current) == {meta.id for meta in metas}
    assert (current[replaced.id].version_number, current[replaced.id].content_hash) == (2, "h-new")
    assert all(current[meta.id].content_hash == f"h{i}" for i, meta in enumerate(metas) if i)
    assert await store.get_current_versions(NS, []) == {}


async def check_count_stragglers_respects_parent_path(store: Any) -> None:
    """A stale descendant is counted only when ``parent_path`` is absent."""
    await put_file(store, "/src/deep/stale.py")
    rules = read_rules()

    recursive = await store.count_search_stragglers(NS, "/src/", rules, "default", {"p1"})
    direct = await store.count_search_stragglers(NS, "/src/", rules, "default", {"p1"}, parent_path="/src/")

    assert recursive == 1
    assert direct == 0
