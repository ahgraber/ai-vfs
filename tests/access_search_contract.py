"""Search visibility checks shared by the per-backend access-control suites.

The checks run a search to its last page through the public ``VFS.search`` API and compare
the result paths with a per-path ``check_permission`` decision, so the equivalence holds
whether pruning happens in process or inside a store query.
"""

from __future__ import annotations

from typing import Any

from vfs.models import SearchType
from vfs.vfs import VFS

#: One distinct content at every path, so a content-matching search matches every path.
_CONTENT = b"shared token\n"

#: Result-page size used when paging a search to its end.
_PAGE = 100


async def search_all(vfs: VFS, namespace_id: str, query: str, scope: str, search_type: SearchType, **kwargs: Any):
    """Return every result of a search, following its cursor to the last page."""
    results = []
    cursor = None
    while True:
        page = await vfs.search(namespace_id, query, scope, search_type, limit=_PAGE, cursor=cursor, **kwargs)
        results.extend(page.items)
        cursor = page.next_cursor
        if cursor is None:
            return results


async def check_store_pruned_search_matches_per_path_check(vfs: VFS, search_types: list[SearchType]) -> None:
    """StorePrunedSearchMatchesPerPathCheck: paged search results equal the per-path read decision.

    Grants: read on ``/``, no operations on ``/secret/``, read on ``/secret/shared/``, and
    two prefixes without a trailing slash (no operations on ``/pub/deep``, read on
    ``/secret/open``), over 1000 paths spread across those prefixes and their string-prefix
    siblings ``/secretive/``, ``/pub/deeper/``, and ``/secret/openly/``.
    """
    admin = await vfs.create_principal("visibility-admin")
    namespace = await vfs.create_namespace("visibility-namespace", admin.id)
    await vfs.bootstrap_admin(admin.id, namespace.id)
    await vfs.grant(admin.id, admin.id, namespace.id, "/", {"admin", "read", "write"})
    reader = await vfs.create_principal("visibility-reader")
    await vfs.grant(admin.id, reader.id, namespace.id, "/", {"read"})
    await vfs.grant(admin.id, reader.id, namespace.id, "/secret/", set())
    await vfs.grant(admin.id, reader.id, namespace.id, "/secret/shared/", {"read"})
    await vfs.grant(admin.id, reader.id, namespace.id, "/pub/deep", set())
    await vfs.grant(admin.id, reader.id, namespace.id, "/secret/open", {"read"})

    prefixes = (
        "/pub/",
        "/secret/",
        "/secret/shared/",
        "/secretive/",
        "/pub/deep/",
        "/pub/deeper/",
        "/secret/open/",
        "/secret/openly/",
    )
    paths = [f"{prefixes[i % len(prefixes)]}f{i:04}.md" for i in range(1000)]
    for path in paths:
        await vfs.write(namespace.id, path, _CONTENT, principal_id=admin.id)
    expected = {path for path in paths if await vfs._meta.check_permission(reader.id, namespace.id, path, "read")}
    assert any(path.startswith("/secret/shared/") for path in expected)
    assert not any(path.startswith("/secret/f") for path in expected)
    assert any(path.startswith("/pub/deeper/") for path in expected)
    assert not any(path.startswith("/pub/deep/") for path in expected)
    assert any(path.startswith("/secret/open/") for path in expected)
    assert not any(path.startswith("/secret/openly/") for path in expected)

    queries = {SearchType.GLOB: "**/*.md", SearchType.REGEX: "token", SearchType.FULLTEXT: "token"}
    for search_type in search_types:
        results = await search_all(vfs, namespace.id, queries[search_type], "/", search_type, principal_id=reader.id)
        found = [result.path for result in results]
        assert len(found) == len(set(found)), f"{search_type.value}: a path repeats across pages"
        assert set(found) == expected, f"{search_type.value}: results differ from the per-path read decision"
