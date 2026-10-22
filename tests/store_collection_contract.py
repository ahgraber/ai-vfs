"""Collection-query contract checks shared by the SQLite, Postgres, and MongoDB store suites.

Each ``check_*`` coroutine takes an initialized, empty metadata store and asserts one
scenario of storage ``MetadataStoreProtocol`` or file-operations ``ListDirectoryChildren``.
The per-store suites call them from thin test wrappers, so every family runs the same
assertions.  ``check_sql_*`` checks apply to the SQLite and Postgres families only.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from unittest.mock import AsyncMock

from pyleak import no_task_leaks
import pytest
from tests.store_builders import create_file, make_version, utc_now
from tests.store_probes import stored_audit_timestamps, write_stored_timestamp_text
from tests.vfs_world import self_admin
from ulid import ULID

from vfs.errors import ConflictError, DestinationExistsError, VersionCollisionError
from vfs.models import DirectoryEntry, FileMeta, Permission, RetentionPolicy, SearchArtifact, VersionMeta

NS = "ns1"


async def put_file(
    store: Any,
    *,
    path: str,
    content_hash: str = "h0",
    tombstone: bool = False,
    ns: str = NS,
    search_meta: dict | None = None,
) -> FileMeta:
    """Create a file at ``path`` whose current version holds ``content_hash`` and ``search_meta``."""
    file_meta = await create_file(store, ns=ns, path=path)
    await store.put_version(
        version=make_version(
            ns,
            file_id=file_meta.id,
            num=1,
            content_hash=content_hash,
            is_tombstone=tombstone,
            size=1,
            search_meta=search_meta,
        )
    )
    return file_meta


def read_rules(*, granted: str = "/", denied: tuple[str, ...] = ()) -> list[Permission]:
    """Return rules granting read on ``granted`` and nothing on each ``denied`` prefix."""
    now = utc_now()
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


async def walk_pages(fetch: Any, *, key: Any, limit: int) -> list[list[Any]]:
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
        await put_file(store, path=path)

    pages = await walk_pages(
        lambda **kw: store.list_dir(namespace_id=NS, directory="/data/", recursive=True, **kw),
        key=lambda item: item.path,
        limit=100,
    )

    assert [len(page) for page in pages] == [100, 100, 50]
    assert [item.path for page in pages for item in page] == paths


async def _file_with_120_versions(store: Any) -> FileMeta:
    """Create ``/v.txt`` with versions 1 to 120."""
    file_meta = await put_file(store, path="/v.txt")
    for number in range(2, 121):
        await store.put_version(
            version=VersionMeta(
                id=str(ULID()),
                file_id=file_meta.id,
                namespace_id=NS,
                version_number=number,
                content_hash=f"h{number}",
                size=1,
                created_at=utc_now(),
                created_by="p1",
            )
        )
    return file_meta


async def check_list_versions_paged(store: Any) -> None:
    """ListVersionsPaged: 120 versions, bound 50 -> 120-71, 70-21, 20-1."""
    file_meta = await _file_with_120_versions(store)

    pages = await walk_pages(
        lambda **kw: store.list_versions(file_id=file_meta.id, **kw), key=lambda item: item.version_number, limit=50
    )

    assert [[item.version_number for item in page] for page in pages] == [
        list(range(120, 70, -1)),
        list(range(70, 20, -1)),
        list(range(20, 0, -1)),
    ]


async def check_list_versions_resumes_after_position(store: Any) -> None:
    """ListVersionsPaged: a page after version 5 holds the older versions 4 to 1 and is the last."""
    file_meta = await _file_with_120_versions(store)

    older_page, has_more = await store.list_versions(file_id=file_meta.id, after=5, limit=50)

    assert [item.version_number for item in older_page] == [4, 3, 2, 1]
    assert has_more is False


async def check_page_bound_counts_visible_entries(store: Any) -> None:
    """PageBoundCountsVisibleEntries: half of 300 files hidden; non-final pages hold 100 visible."""
    for i in range(150):
        await put_file(store, path=f"/data/g{i:03}.txt")
        await put_file(store, path=f"/data/h/{i:03}.txt")
    rules = read_rules(denied=("/data/h/",))

    for query, fetch, key in (
        (
            "list_dir",
            lambda **kw: store.list_dir(namespace_id=NS, directory="/data/", recursive=True, read_rules=rules, **kw),
            lambda item: item.path,
        ),
        (
            "list_search_files",
            lambda **kw: store.list_search_files(namespace_id=NS, scope="/data/", read_rules=rules, **kw),
            lambda item: item[0].path,
        ),
    ):
        pages = await walk_pages(fetch, key=key, limit=100)
        paths = [(item[0] if isinstance(item, tuple) else item).path for page in pages for item in page]
        assert [len(page) for page in pages] == [100, 50], query
        assert not any(path.startswith("/data/h/") for path in paths), query


async def check_children_page_bound_counts_visible_entries(store: Any) -> None:
    """PageBoundCountsVisibleEntries for ``list_children``: hidden child prefixes do not shorten a page.

    15 visible files sort around 15 child prefixes that hold only hidden files, so the first
    page (bound 10) must skip every hidden prefix and still fill to 10 visible entries.
    """
    visible = [f"/c/a{i:02}.txt" for i in range(8)] + [f"/c/z{i:02}.txt" for i in range(7)]
    for path in visible:
        await put_file(store, path=path)
    for i in range(15):
        await put_file(store, path=f"/c/h{i:02}/x.txt")
    rules = read_rules(denied=tuple(f"/c/h{i:02}/" for i in range(15)))

    pages = await walk_pages(
        lambda **kw: store.list_children(namespace_id=NS, directory="/c/", read_rules=rules, **kw),
        key=_child_key,
        limit=10,
    )

    assert [len(page) for page in pages] == [10, 5]
    assert [item.path for page in pages for item in page] == visible


async def check_search_selection_paged(store: Any) -> None:
    """SearchSelectionPagedOnEveryFamily: 250 files -> 100, 100, 50 with their current versions."""
    paths = [f"/s/f{i:03}.py" for i in range(250)]
    for path in paths:
        await put_file(store, path=path, content_hash=f"c{path}")
    await put_file(store, path="/.trash/x/f.py")
    await put_file(store, path="/elsewhere.py")

    pages = await walk_pages(
        lambda **kw: store.list_search_files(namespace_id=NS, scope="/s/", **kw),
        key=lambda item: item[0].path,
        limit=100,
    )

    assert [len(page) for page in pages] == [100, 100, 50]
    assert [meta.path for page in pages for meta, _ in page] == paths
    assert all(version.content_hash == f"c{meta.path}" for page in pages for meta, version in page)
    assert all(version.id == meta.current_version_id for page in pages for meta, version in page)


async def check_list_search_files_excludes_tombstoned_current_version(store: Any) -> None:
    """A file whose current version is a tombstone is not a search candidate."""
    await put_file(store, path="/s/live.py")
    await put_file(store, path="/s/gone.py", tombstone=True)

    items, has_more = await store.list_search_files(namespace_id=NS, scope="/s/", limit=10)

    assert [meta.path for meta, _ in items] == ["/s/live.py"]
    assert has_more is False


async def check_search_files_respect_parent_dir(store: Any) -> None:
    """A non-recursive selection returns only direct files; ``/src/`` and ``/src`` agree."""
    await put_file(store, path="/src/a.py")
    await put_file(store, path="/src/deep/b.py")

    for parent in ("/src/", "/src"):
        items, _ = await store.list_search_files(namespace_id=NS, scope="/src/", parent_dir=parent, limit=10)
        assert [meta.path for meta, _ in items] == ["/src/a.py"]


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
        await put_file(store, path=path)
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
        pages = await walk_pages(
            lambda **kw: store.list_children(namespace_id=NS, directory="/p/", **kw), key=_child_key, limit=limit
        )
        assert [(type(item).__name__, item.path) for page in pages for item in page] == expected


async def check_search_files_byte_order(store: Any) -> None:
    """PathOrderIsByteOrder for the search selection, one entry per page."""
    for path in ("/d/a.txt", "/d/B.txt", "/d/_x.txt", "/d/é.txt"):
        await put_file(store, path=path)

    pages = await walk_pages(
        lambda **kw: store.list_search_files(namespace_id=NS, scope="/d/", **kw),
        key=lambda item: item[0].path,
        limit=1,
    )

    assert [meta.path for page in pages for meta, _ in page] == ["/d/B.txt", "/d/_x.txt", "/d/a.txt", "/d/é.txt"]


async def check_list_children_paged(store: Any) -> None:
    """ChildrenPaged: 150 files and 100 child prefixes, bound 100 -> 100, 100, 50, prefixes first."""
    for i in range(150):
        await put_file(store, path=f"/q/f{i:03}.txt")
    for i in range(100):
        await put_file(store, path=f"/q/d{i:03}/deep/x.txt")

    pages = await walk_pages(
        lambda **kw: store.list_children(namespace_id=NS, directory="/q/", **kw), key=_child_key, limit=100
    )

    assert [len(page) for page in pages] == [100, 100, 50]
    listed = [item.path for page in pages for item in page]
    assert listed == [f"/q/d{i:03}/" for i in range(100)] + [f"/q/f{i:03}.txt" for i in range(150)]


async def check_vfs_close_closes_metadata_store(vfs: Any, *, released: Callable[[Any], bool]) -> None:
    """StoreClosedWithVfs: ``VFS.close`` runs the metadata store's ``close()`` once, which releases its handle.

    ``released(store)`` tells whether the backend's connection handle is released.
    """
    store = vfs._meta
    store.close = AsyncMock(wraps=store.close)

    await vfs.close()

    assert store.close.await_count == 1
    assert released(store)


async def check_artifact_update_keeps_other_provider_keys(store: Any) -> None:
    """ArtifactUpdateKeepsOtherProviderKeys: updating key A leaves the artifact under key B unchanged."""
    file_meta = await create_file(store, ns=NS, path="/art.txt")
    artifact_b = {"status": "ready", "content_hash": "h-art", "params_hash": "pb"}
    version = make_version(
        NS,
        file_id=file_meta.id,
        num=1,
        content_hash="h-art",
        size=1,
        search_meta={"A": {"status": "failed"}, "B": artifact_b},
    )
    await store.put_version(version=version)
    new_a = SearchArtifact(
        status="ready",
        schema_version=1,
        provider_key="A",
        provider_version="1",
        params_hash="pa",
        content_hash="h-art",
        created_at=utc_now(),
        storage="external",
    )

    await store.update_search_artifact(version_id=version.id, provider_key="A", artifact=new_a)

    stored = await store.get_version(file_id=file_meta.id)
    assert stored.search_meta == {"A": new_a.to_dict(), "B": artifact_b}


async def check_artifact_key_kept_exactly(store: Any) -> None:
    """ArtifactKeyKeptExactly: a provider key holding a quote, a backslash, a dot, or a leading ``$`` keeps that key.

    A quote and a backslash have a meaning in a SQLite JSON path, and a dot and a leading ``$``
    in a MongoDB field path.  The keys reach the store both through a version write and through
    an artifact update.
    """
    file_meta = await create_file(store, ns=NS, path="/art-keys.txt")
    written = {"vfs.written": {"status": "failed"}, "$written": {"status": "failed"}}
    version = make_version(NS, file_id=file_meta.id, num=1, content_hash="h-keys", size=1, search_meta=written)
    await store.put_version(version=version)
    keys = ['a"b', "a\\b", "vfs.a.b", "$a"]
    artifacts = {
        key: SearchArtifact(
            status="ready",
            schema_version=1,
            provider_key=key,
            provider_version="1",
            params_hash="p",
            content_hash="h-keys",
            created_at=utc_now(),
            storage="external",
        )
        for key in keys
    }

    for key, artifact in artifacts.items():
        await store.update_search_artifact(version_id=version.id, provider_key=key, artifact=artifact)

    stored = await store.get_version(file_id=file_meta.id)
    assert stored.search_meta == written | {key: artifact.to_dict() for key, artifact in artifacts.items()}


async def check_concurrent_artifact_updates_keep_every_key(store: Any) -> None:
    """ConcurrentArtifactUpdatesKeepBothKeys: updates for different provider keys at the same time all land.

    Twenty keys widen the window in which two read-modify-write updates would overlap.  Only
    Postgres runs the updates on separate connections: SQLite's single connection and MongoDB's
    one-document update serialize them, so there the check passes on any implementation.
    """
    file_meta = await create_file(store, ns=NS, path="/art-race.txt")
    keys = [f"k{i:02}" for i in range(20)]
    version = make_version(
        NS,
        file_id=file_meta.id,
        num=1,
        content_hash="h-race",
        size=1,
        search_meta={key: {"status": "failed"} for key in keys},
    )
    await store.put_version(version=version)

    def artifact(key: str) -> SearchArtifact:
        return SearchArtifact(
            status="ready",
            schema_version=1,
            provider_key=key,
            provider_version="1",
            params_hash=f"p-{key}",
            content_hash="h-race",
            created_at=utc_now(),
            storage="external",
        )

    updates = {key: artifact(key) for key in keys}
    async with no_task_leaks(action="raise"):
        await asyncio.gather(
            *(
                store.update_search_artifact(version_id=version.id, provider_key=key, artifact=a)
                for key, a in updates.items()
            )
        )

    stored = await store.get_version(file_id=file_meta.id)
    assert stored.search_meta == {key: a.to_dict() for key, a in updates.items()}


def _new_file(path: str) -> FileMeta:
    now = utc_now()
    return FileMeta(
        namespace_id=NS, path=path, current_version_id="", current_version_number=0, created_at=now, updated_at=now
    )


async def check_path_owned_by_one_file(store: Any) -> None:
    """PathOwnedByOneFile: a second file record at a tombstoned owner's path raises DestinationExistsError."""
    owner = await put_file(store, path="/x.md", tombstone=True)
    intruder = _new_file("/x.md")

    with pytest.raises(DestinationExistsError):
        await store.put_file(file=intruder)

    assert (await store.get_file(namespace_id=NS, path="/x.md")).id == owner.id
    assert await store.get_file_by_id(file_id=intruder.id) is None


async def check_concurrent_creates_of_one_path_refused(store: Any) -> None:
    """ConcurrentCreatesOfOnePathRefused: of ten creators of one path, one wins and every other gets DestinationExistsError.

    SQLite's single connection runs the creators one after another, so only Postgres and MongoDB
    exercise a race.
    """
    creators = [_new_file("/x.md") for _ in range(10)]

    async with no_task_leaks(action="raise"):
        outcomes = await asyncio.gather(*(store.put_file(file=f) for f in creators), return_exceptions=True)

    assert sorted(type(outcome).__name__ for outcome in outcomes) == ["DestinationExistsError"] * 9 + ["NoneType"]
    winner = creators[outcomes.index(None)]
    assert (await store.get_file(namespace_id=NS, path="/x.md")).id == winner.id


async def check_file_record_cannot_change_path(store: Any) -> None:
    """FileRecordCannotChangePath: a file record with an existing identity and a new path raises ConflictError."""
    file_meta = await put_file(store, path="/a.md")
    moved = file_meta.model_copy(update={"path": "/b.md"})

    with pytest.raises(ConflictError):
        await store.put_file(file=moved)

    assert (await store.get_file_by_id(file_id=file_meta.id)).path == "/a.md"
    assert await store.get_file(namespace_id=NS, path="/b.md") is None


async def check_file_record_cannot_take_another_files_path(store: Any) -> None:
    """FileRecordCannotTakeAnotherFilesPath: giving file F the path of file G raises ConflictError and moves neither."""
    first = await put_file(store, path="/a.md")
    second = await put_file(store, path="/b.md")

    with pytest.raises(ConflictError):
        await store.put_file(file=first.model_copy(update={"path": "/b.md"}))

    assert (await store.get_file_by_id(file_id=first.id)).path == "/a.md"
    assert (await store.get_file(namespace_id=NS, path="/b.md")).id == second.id


def _grant(*, grant_id: str, prefix: str, operations: set[str]) -> Permission:
    return Permission(
        id=grant_id,
        principal_id="p1",
        namespace_id=NS,
        path_prefix=prefix,
        operations=operations,
        created_at=utc_now(),
    )


async def check_grant_identity_not_reused(store: Any) -> None:
    """GrantIdentityNotReused: a grant write that reuses another grant's identity raises ConflictError."""
    stored = _grant(grant_id="g1", prefix="/a/", operations={"read"})
    await store.set_permission(permission=stored)

    with pytest.raises(ConflictError):
        await store.set_permission(permission=_grant(grant_id="g1", prefix="/b/", operations={"read"}))

    grants = await store.get_permissions(principal_id="p1", namespace_id=NS)
    assert [(g.id, g.path_prefix, g.operations) for g in grants] == [("g1", "/a/", {"read"})]


async def check_regrant_replaces_grant(store: Any) -> None:
    """RegrantReplacesGrant: a grant with a new identity on the same key replaces the stored grant."""
    await store.set_permission(permission=_grant(grant_id="g1", prefix="/a/", operations={"read"}))

    await store.set_permission(permission=_grant(grant_id="g2", prefix="/a/", operations={"read", "write"}))

    grants = await store.get_permissions(principal_id="p1", namespace_id=NS)
    assert [(g.id, g.path_prefix, g.operations) for g in grants] == [("g2", "/a/", {"read", "write"})]


async def check_get_current_versions(store: Any) -> None:
    """get_current_versions: each requested file's current version, keyed by file id.

    501 files cross the store's 500-id chunk; a file with a newer version returns that
    version, and ids of another namespace or of no file are absent from the result.
    """
    metas = [await put_file(store, path=f"/cv/{i:03}.txt", content_hash=f"h{i}") for i in range(501)]
    replaced = metas[0]
    await store.put_version(
        version=VersionMeta(
            id=str(ULID()),
            file_id=replaced.id,
            namespace_id=NS,
            version_number=2,
            content_hash="h-new",
            size=1,
            created_at=utc_now(),
            created_by="p1",
        )
    )
    elsewhere = await put_file(store, path="/cv/elsewhere.txt", ns="ns2")

    current = await store.get_current_versions(
        namespace_id=NS, file_ids=[meta.id for meta in metas] + [elsewhere.id, "no-such-file"]
    )

    assert set(current) == {meta.id for meta in metas}
    assert (current[replaced.id].version_number, current[replaced.id].content_hash) == (2, "h-new")
    assert all(current[meta.id].content_hash == f"h{i}" for i, meta in enumerate(metas) if i)
    assert await store.get_current_versions(namespace_id=NS, file_ids=[]) == {}


async def check_path_order_is_byte_order(store: Any) -> None:
    """ListDirectoryContents/PathOrderIsByteOrder: paths page in byte (code-point) order.

    ``list_dir`` is followed one entry per page, so every page after the first uses the keyset.
    """
    for path in ("/l/a.txt", "/l/B.txt", "/l/_x.txt", "/u/é.txt", "/u/z.txt", "/u/Z.txt"):
        await create_file(store, ns=NS, path=path)

    async def paths_one_per_page(prefix: str) -> list[str]:
        pages = await walk_pages(
            lambda **kw: store.list_dir(namespace_id=NS, directory=prefix, **kw), key=lambda item: item.path, limit=1
        )
        return [item.path for page in pages for item in page]

    assert await paths_one_per_page("/l/") == ["/l/B.txt", "/l/_x.txt", "/l/a.txt"]
    assert await paths_one_per_page("/u/") == ["/u/Z.txt", "/u/z.txt", "/u/é.txt"]


# --- Store scenarios that every family runs unchanged ---


async def check_list_dir_excludes_deleted(store: Any) -> None:
    """list_dir must not return files with is_deleted=True."""
    now = utc_now()
    await store.put_file(
        file=FileMeta(
            namespace_id=NS,
            path="/src/live.py",
            current_version_id="v1",
            current_version_number=1,
            created_at=now,
            updated_at=now,
        )
    )
    await store.put_file(
        file=FileMeta(
            namespace_id=NS,
            path="/src/gone.py",
            current_version_id="v2",
            current_version_number=2,
            created_at=now,
            updated_at=now,
            is_deleted=True,
        )
    )

    results, _ = await store.list_dir(namespace_id=NS, directory="/src/", limit=10_000)

    assert {r.path for r in results} == {"/src/live.py"}


async def check_get_version_latest(store: Any) -> None:
    """get_version without a version number returns the newest version."""
    file_meta = await create_file(store, ns=NS, path="/a.py")
    await store.put_version(
        version=make_version(NS, file_id=file_meta.id, num=1, content_hash="h1"), expected_version=None
    )
    await store.put_version(
        version=make_version(NS, file_id=file_meta.id, num=2, content_hash="h2"), expected_version=1
    )

    latest = await store.get_version(file_id=file_meta.id)

    assert latest is not None
    assert latest.version_number == 2
    assert latest.content_hash == "h2"


async def check_set_name_duplicate_raises_conflict_and_store_stays_usable(store: Any) -> None:
    """A different entity claiming an existing display name raises ConflictError, the store
    stays usable after the rejected write, and same-entity rename still works."""
    await store.set_name(entity_type="namespace", entity_id="id_A", display_name="shared")

    with pytest.raises(ConflictError):
        await store.set_name(entity_type="namespace", entity_id="id_B", display_name="shared")

    # The original mapping holds, and a fresh, non-conflicting write succeeds.
    assert await store.resolve_name(entity_type="namespace", display_name="shared") == "id_A"
    await store.set_name(entity_type="namespace", entity_id="id_C", display_name="other")
    assert await store.resolve_name(entity_type="namespace", display_name="other") == "id_C"

    # The legitimate same-entity rename still works.
    await store.set_name(entity_type="namespace", entity_id="id_A", display_name="renamed")
    assert await store.resolve_name(entity_type="namespace", display_name="renamed") == "id_A"


async def check_list_reclaimable_versions_bounds_a_page_within_one_long_history(store: Any) -> None:
    """VersionGarbageCollection: a page holds at most ``limit`` versions even when one
    file's history alone exceeds it, and the pages together hold exactly the excess."""
    file_meta = await create_file(store, ns=NS, path="/log.txt")
    for number in range(1, 10):
        await store.put_version(
            version=make_version(NS, file_id=file_meta.id, num=number, content_hash=f"log-{number}"),
            expected_version=None if number == 1 else number - 1,
        )
    policy = RetentionPolicy(max_recent_versions=2)

    pages = []
    cursor = None
    while True:
        page, cursor = await store.list_reclaimable_versions(policy=policy, namespace_id=NS, after=cursor, limit=3)
        pages.append([version.version_number for version in page])
        if cursor is None:
            break

    assert all(len(page) <= 3 for page in pages)
    assert sorted(number for page in pages for number in page) == [2, 3, 4, 5, 6, 7]


async def _publish_versions(store: Any, *, path: str, count: int, tombstone_last: bool = False) -> list[VersionMeta]:
    """Publish ``count`` versions of a new file at ``path``, the last one a tombstone when ``tombstone_last``."""
    file_meta = await create_file(store, ns=NS, path=path)
    published = []
    for number in range(1, count + 1):
        version = make_version(
            NS,
            file_id=file_meta.id,
            num=number,
            content_hash=f"{path}-{number}",
            is_tombstone=tombstone_last and number == count,
        )
        await store.put_version(version=version, expected_version=number - 1)
        published.append(version)
    return published


async def _stored_numbers(store: Any, *, file_id: str) -> list[int]:
    page, _ = await store.list_versions(file_id=file_id, limit=20)
    return sorted(version.version_number for version in page)


async def check_delete_versions_keeps_current_and_newest_content(store: Any) -> None:
    """VersionGarbageCollection: ``delete_versions`` never removes a file's current version or its newest content version.

    The check covers a live file, a deleted file (current version a tombstone), and a file whose
    pointer names an older version than the newest one stored, the state of a publish whose
    pointer move has not happened yet.
    """
    live = await _publish_versions(store, path="/live.md", count=3)
    assert await store.delete_versions(version_ids=[version.id for version in live]) == 2
    assert await _stored_numbers(store, file_id=live[0].file_id) == [3]

    deleted = await _publish_versions(store, path="/deleted.md", count=3, tombstone_last=True)
    assert await store.delete_versions(version_ids=[version.id for version in deleted[:2]]) == 1
    assert await _stored_numbers(store, file_id=deleted[0].file_id) == [2, 3]

    behind = await _publish_versions(store, path="/behind.md", count=4)
    file_meta = await store.get_file_by_id(file_id=behind[0].file_id)
    await store.put_file(
        file=file_meta.model_copy(update={"current_version_id": behind[2].id, "current_version_number": 3})
    )
    assert await store.delete_versions(version_ids=[version.id for version in behind]) == 2
    assert await _stored_numbers(store, file_id=behind[0].file_id) == [3, 4]
    assert await store.delete_versions(version_ids=[]) == 0


async def check_rename_dir_refuses_an_occupied_destination_and_moves_nothing(store: Any) -> None:
    """The occupancy check runs before any rename, so a free destination that sorts first
    is not taken before the occupied one fails."""
    free = await create_file(store, ns=NS, path="/a/w.md")
    moving = await create_file(store, ns=NS, path="/a/x.md")
    occupant = await create_file(store, ns=NS, path="/b/x.md")

    with pytest.raises(DestinationExistsError):
        await store.rename_dir(namespace_id=NS, src="/a/", dst="/b/")

    assert (await store.get_file_by_id(file_id=free.id)).path == "/a/w.md"
    assert (await store.get_file_by_id(file_id=moving.id)).path == "/a/x.md"
    assert (await store.get_file_by_id(file_id=occupant.id)).path == "/b/x.md"


async def check_restore_from_trash_refuses_a_source_moved_concurrently(store: Any) -> None:
    """The restore compares against the trash path the caller observed, so a move that ran
    in between raises ConflictError instead of being overridden."""
    occupant = await create_file(store, ns=NS, path="/b.md")
    trashed = await store.displace_to_trash(file_id=occupant.id, src=occupant.path, is_deleted=occupant.is_deleted)
    await store.rename_file(file_id=occupant.id, src=trashed.path, dst="/elsewhere/b.md")

    with pytest.raises(ConflictError):
        await store.restore_from_trash(file_id=occupant.id, src=trashed.path, dst="/restored/b.md")

    current = await store.get_file_by_id(file_id=occupant.id)
    assert (current.path, current.former_path) == ("/elsewhere/b.md", "/b.md")


async def check_publish_conditioned_on_path_ownership(store: Any) -> None:
    """PathMismatchRejectsPublish: a publish for a path the file no longer owns raises VersionCollisionError.

    The file keeps its version and no version record remains for the attempt, with and without
    an expected version.
    """
    published = await _publish_versions(store, path="/a.md", count=2)
    file_id = published[0].file_id
    await store.rename_file(file_id=file_id, src="/a.md", dst="/b.md")

    for expected_version in (2, None):
        attempt = make_version(NS, file_id=file_id, num=3, content_hash=f"stale-{expected_version}")
        with pytest.raises(VersionCollisionError):
            await store.put_version(version=attempt, expected_version=expected_version, expected_path="/a.md")
        assert (await store.get_file_by_id(file_id=file_id)).current_version_number == 2
        assert await _stored_numbers(store, file_id=file_id) == [1, 2]

    await store.put_version(
        version=make_version(NS, file_id=file_id, num=3, content_hash="owned"),
        expected_version=2,
        expected_path="/b.md",
    )
    assert (await store.get_file_by_id(file_id=file_id)).current_version_number == 3


async def check_displacement_cas_on_path_and_state(store: Any) -> None:
    """DisplacementCASOnPathAndState, DisplacementCASOnMovedOccupant: a displacement applies only to
    the occupant the caller observed, so a revived or moved occupant raises ConflictError and stays put."""
    revived = (await _publish_versions(store, path="/revived.md", count=2, tombstone_last=True))[0]
    await store.put_version(
        version=make_version(NS, file_id=revived.file_id, num=3, content_hash="revived-3"), expected_version=2
    )
    with pytest.raises(ConflictError):
        await store.displace_to_trash(file_id=revived.file_id, src="/revived.md", is_deleted=True)
    current = await store.get_file_by_id(file_id=revived.file_id)
    assert (current.path, current.is_deleted) == ("/revived.md", False)

    moved = await create_file(store, ns=NS, path="/moved.md")
    await store.rename_file(file_id=moved.id, src="/moved.md", dst="/elsewhere/moved.md")
    with pytest.raises(ConflictError):
        await store.displace_to_trash(file_id=moved.id, src="/moved.md", is_deleted=False)
    assert (await store.get_file_by_id(file_id=moved.id)).path == "/elsewhere/moved.md"

    kept = await create_file(store, ns=NS, path="/kept.md")
    trashed = await store.displace_to_trash(file_id=kept.id, src="/kept.md", is_deleted=False)
    assert (trashed.path, trashed.former_path) == (f"/.trash/{kept.id}/kept.md", "/kept.md")


async def check_rename_refuses_a_deleted_file(store: Any) -> None:
    """RenameRefusesDeletedFile: a rename applies only to a live file, so a deleted file raises ConflictError and stays put."""
    deleted = (await _publish_versions(store, path="/deleted.md", count=2, tombstone_last=True))[0]

    with pytest.raises(ConflictError):
        await store.rename_file(file_id=deleted.file_id, src="/deleted.md", dst="/elsewhere.md")

    current = await store.get_file_by_id(file_id=deleted.file_id)
    assert (current.path, current.is_deleted) == ("/deleted.md", True)
    assert await store.get_file(namespace_id=NS, path="/elsewhere.md") is None


async def check_rename_dir_into_an_ancestor_with_a_shadowed_name(store: Any) -> None:
    """MoveFile: a directory moved into its parent takes the path of a file it also moves.

    Moving ``/a/b/`` to ``/a/`` sends ``/a/b/b/c`` to ``/a/b/c``, the path ``/a/b/c`` leaves for ``/a/c``.
    """
    outer = await create_file(store, ns=NS, path="/a/b/c")
    inner = await create_file(store, ns=NS, path="/a/b/b/c")

    moved = await store.rename_dir(namespace_id=NS, src="/a/b/", dst="/a/")

    assert sorted(moved) == sorted([(outer.id, "/a/b/c", "/a/c"), (inner.id, "/a/b/b/c", "/a/b/c")])
    assert (await store.get_file_by_id(file_id=outer.id)).path == "/a/c"
    assert (await store.get_file_by_id(file_id=inner.id)).path == "/a/b/c"


async def check_every_argument_by_name(store: Any) -> None:
    """EveryArgumentByName: a namespace passed by position is refused, and both key parts by name are accepted."""
    file_meta = await put_file(store, path="/a.md")

    with pytest.raises(TypeError):
        await store.get_file(NS, path="/a.md")
    found = await store.get_file(namespace_id=NS, path="/a.md")

    assert found is not None and found.id == file_meta.id


async def check_optional_argument_is_keyword_only(store: Any) -> None:
    """OptionalArgumentIsKeywordOnly: a version number is refused by position and accepted by name."""
    file_meta = await create_file(store, ns=NS, path="/a.md")
    for number in (1, 2, 3):
        await store.put_version(
            version=make_version(NS, file_id=file_meta.id, num=number, content_hash=f"h{number}"),
            expected_version=None if number == 1 else number - 1,
        )

    with pytest.raises(TypeError):
        await store.get_version(file_meta.id, 2)
    version = await store.get_version(file_id=file_meta.id, version_number=2)

    assert (version.version_number, version.content_hash) == (2, "h2")


async def check_set_permission_rejects_a_non_canonical_prefix(store: Any) -> None:
    """Each store checks the prefix itself, so a caller that bypasses the VFS cannot store
    a grant whose prefix no canonical path matches."""
    for prefix in ("/a/../b", "relative", "/a//b", "/a/."):
        permission = Permission(
            id=str(ULID()),
            principal_id="p1",
            namespace_id=NS,
            path_prefix=prefix,
            operations={"read"},
            created_at=utc_now(),
        )
        with pytest.raises(ValueError, match="path_prefix"):
            await store.set_permission(permission=permission)


# --- SQL families only ---


async def check_sql_read_leaves_no_open_transaction(store: Any) -> None:
    """A read commits inside ``_operation()``, so the connection is not idle-in-transaction afterward.

    SQLite and Postgres only: the check reads the SQLAlchemy connection's transaction state.
    """
    await store.put_file(
        file=FileMeta(
            namespace_id=NS,
            path="/a.py",
            current_version_id="v1",
            current_version_number=1,
            created_at=utc_now(),
            updated_at=utc_now(),
        )
    )

    assert await store.get_file(namespace_id=NS, path="/a.py") is not None
    assert store._db.in_transaction() is False


async def check_child_listing_issues_one_statement_per_page(vfs: Any, *, monkeypatch: pytest.MonkeyPatch) -> None:
    """ChildrenPaged, ChildListingDoesNotScanSubtree: 250 children in pages of 100, one SQL statement each.

    Takes an initialized ``VFS`` over a SQL metadata store; counts the statements other than ``BEGIN``
    that each ``list_children`` store call sends to the engine.
    """
    import sqlalchemy as sa
    from tests.bulk_seed import seed_files
    from tests.paging_properties import page_all
    from tests.vfs_world import self_admin

    namespace, principal = await self_admin(
        vfs,
        operations={"admin", "read", "write", "delete"},
        admin_name="children-admin",
        namespace_name="children-paged",
    )
    paths = [f"/p/f{i:03}.txt" for i in range(150)] + [f"/p/d{i:03}/deep/x.txt" for i in range(100)]
    await seed_files(vfs._meta, namespace_id=namespace.id, paths_to_hashes=dict.fromkeys(paths, "h"), indexed=False)
    statements_per_call: list[int] = []
    inside_call = False
    original = vfs._meta.list_children

    def record(_conn, _cursor, statement, *_args):
        # A store may open its transaction with a SQL ``BEGIN`` (SQLite does); that reads no metadata.
        if inside_call and not statement.lstrip().upper().startswith("BEGIN"):
            statements_per_call[-1] += 1

    async def spy(*args, **kwargs):
        nonlocal inside_call
        statements_per_call.append(0)
        inside_call = True
        try:
            return await original(*args, **kwargs)
        finally:
            inside_call = False

    monkeypatch.setattr(vfs._meta, "list_children", spy)
    engine = vfs._meta._engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        pages, _ = await page_all(
            lambda **kw: vfs.list_children("/p/", namespace_id=namespace.id, principal_id=principal.id, **kw),
            page_size=100,
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)

    assert [len(page.items) for page in pages] == [100, 100, 50]
    assert [item.path for page in pages for item in page.items] == (
        [f"/p/d{i:03}/" for i in range(100)] + [f"/p/f{i:03}.txt" for i in range(150)]
    )
    assert statements_per_call == [1] * len(pages)


async def check_rename_conflict_in_transaction_not_retryable(store: Any) -> None:
    """OtherFailureNotRetryable: a rename onto an owned path inside a transaction is a destination conflict."""
    moving = await put_file(store, path="/r/a.md")
    await put_file(store, path="/r/b.md")

    with pytest.raises(DestinationExistsError):
        async with store.transaction():
            await store.rename_file(file_id=moving.id, src="/r/a.md", dst="/r/b.md")

    assert (await store.get_file_by_id(file_id=moving.id)).path == "/r/a.md"


def _assert_utc(value: datetime) -> None:
    assert value.tzinfo is not None
    assert value.utcoffset() == timedelta(0)


async def check_offset_timestamp_stored_as_utc(store: Any) -> None:
    """OffsetTimestampStoredAsUtc: a version created at 12:00 +02:00 reads back as 10:00 UTC."""
    file_meta = await create_file(store, ns=NS, path="/tz.txt")
    version = VersionMeta(
        id=str(ULID()),
        file_id=file_meta.id,
        namespace_id=NS,
        version_number=1,
        content_hash="h-tz",
        size=1,
        created_at=datetime(2026, 10, 17, 12, 0, tzinfo=timezone(timedelta(hours=2))),
        created_by="p1",
    )
    await store.put_version(version=version)

    stored = await store.get_version(file_id=file_meta.id)

    assert stored.created_at == datetime(2026, 10, 17, 10, 0, tzinfo=timezone.utc)
    _assert_utc(stored.created_at)


async def check_returned_timestamps_are_utc(vfs: Any) -> None:
    """ReturnedTimestampsAreUtc: metadata, versions, grants, and audit events of a written file are UTC."""
    principal = await vfs.create_principal("tz-admin")
    namespace = await vfs.create_namespace("tz-ns", principal_id=principal.id)
    await vfs.bootstrap_admin(principal_id=principal.id, namespace_id=namespace.id)
    await vfs.grant(
        grantor_id=principal.id,
        grantee_id=principal.id,
        namespace_id=namespace.id,
        path_prefix="/",
        operations={"read", "write", "admin"},
    )
    ids = {"namespace_id": namespace.id, "principal_id": principal.id}
    await vfs.write("/tz.md", data=b"one", **ids)
    await vfs.write("/tz.md", data=b"two", **ids)

    stat = await vfs.stat("/tz.md", **ids)
    history = (await vfs.versions("/tz.md", **ids)).items
    grants = await vfs._meta.get_permissions(principal_id=principal.id, namespace_id=namespace.id)
    audit_text = await stored_audit_timestamps(vfs._meta)

    assert len(history) == 2
    assert grants
    assert audit_text
    timestamps = [stat.created_at, stat.updated_at]
    timestamps += [version.created_at for version in history]
    timestamps += [grant.created_at for grant in grants]
    timestamps += [datetime.fromisoformat(text) for text in audit_text]
    for value in timestamps:
        _assert_utc(value)


async def check_stored_timestamp_without_offset_reads_as_utc(store: Any) -> None:
    """A file, version, and grant whose stored datetime text has no offset, as another tool may write it, read as UTC."""
    file_meta = await create_file(store, ns=NS, path="/naive.txt")
    version = make_version(NS, file_id=file_meta.id, num=1)
    await store.put_version(version=version)
    grant = Permission(
        id=str(ULID()), principal_id="p1", namespace_id=NS, path_prefix="/", operations={"read"}, created_at=utc_now()
    )
    await store.set_permission(permission=grant)
    text = "2026-10-17T10:00:00"
    await write_stored_timestamp_text(store, table="files", record_id=file_meta.id, column="updated_at", text=text)
    await write_stored_timestamp_text(store, table="versions", record_id=version.id, column="created_at", text=text)
    await write_stored_timestamp_text(store, table="permissions", record_id=grant.id, column="created_at", text=text)

    stored_file = await store.get_file_by_id(file_id=file_meta.id)
    stored_version = await store.get_version(file_id=file_meta.id)
    (stored_grant,) = await store.get_permissions(principal_id="p1", namespace_id=NS)

    expected = datetime(2026, 10, 17, 10, 0, tzinfo=timezone.utc)
    assert stored_file.updated_at == expected
    assert stored_version.created_at == expected
    assert stored_grant.created_at == expected
    for value in (stored_file.updated_at, stored_version.created_at, stored_grant.created_at):
        _assert_utc(value)


async def check_gc_position_timestamp_held_to_utc(store: Any) -> None:
    """A GC resume position with no timezone raises ValueError; one at +02:00 resumes at the same instant."""
    file_meta = await create_file(store, ns=NS, path="/gc-tz.txt")
    first = make_version(NS, file_id=file_meta.id, num=1)
    second = make_version(NS, file_id=file_meta.id, num=2)
    for version in (first, second):
        await store.put_version(version=version)

    def resume(after: tuple[datetime, int]) -> Any:
        return store.iter_versions_for_gc(namespace_id=NS, file_id=file_meta.id, after=after)

    with pytest.raises(ValueError, match="timezone"):
        [version async for version in resume((first.created_at.replace(tzinfo=None), 1))]
    plus_two = first.created_at.astimezone(timezone(timedelta(hours=2)))
    assert [version.id async for version in resume((plus_two, 1))] == [second.id]


async def _listing_world(vfs: Any, *, paths: tuple[str, ...]) -> tuple[str, str]:
    """Write ``paths`` in a new namespace whose admin may read, write, and delete everything."""
    namespace, admin = await self_admin(
        vfs, operations={"admin", "read", "write", "delete"}, admin_name="lister", namespace_name="listing"
    )
    for path in paths:
        await vfs.write(path, namespace_id=namespace.id, data=b"x", principal_id=admin.id)
    return namespace.id, admin.id


async def _listed(vfs: Any, directory: str, *, ns: str, principal: str, recursive: bool) -> list[str]:
    page = await vfs.list(directory, namespace_id=ns, principal_id=principal, recursive=recursive)
    return [meta.path for meta in page.items]


async def check_recursive_list_matches_whole_segments(vfs: Any) -> None:
    """RecursiveListMatchesWholeSegments: ``/src`` and ``/src/`` list the same files, never ``/src2/``."""
    ns, principal = await _listing_world(vfs, paths=("/src/a.py", "/src/sub/b.py", "/src2/c.py"))

    for directory in ("/src", "/src/"):
        listed = await _listed(vfs, directory, ns=ns, principal=principal, recursive=True)
        assert listed == ["/src/a.py", "/src/sub/b.py"], directory


async def check_non_recursive_list_slash_forms_equal(vfs: Any) -> None:
    """NonRecursiveListSlashFormsEqual: both slash forms list only the directory's own files."""
    ns, principal = await _listing_world(vfs, paths=("/src/a.py", "/src2/c.py"))

    for directory in ("/src", "/src/"):
        assert await _listed(vfs, directory, ns=ns, principal=principal, recursive=False) == ["/src/a.py"], directory


async def check_recursive_trash_list_excludes_lookalike_directory(vfs: Any) -> None:
    """RecursiveTrashListExcludesLookalikeDirectory: listing ``/.trash`` never lists ``/.trashed/``."""
    ns, principal = await _listing_world(vfs, paths=("/a.md", "/b.md", "/.trashed/x.md"))
    occupant = await vfs.stat("/b.md", namespace_id=ns, principal_id=principal)
    await vfs.move(namespace_id=ns, src="/a.md", dst="/b.md", principal_id=principal, replace=True)

    listed = await _listed(vfs, "/.trash", ns=ns, principal=principal, recursive=True)

    assert listed == [f"/.trash/{occupant.id}/b.md"]
