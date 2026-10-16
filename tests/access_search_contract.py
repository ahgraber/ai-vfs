"""Search visibility checks shared by the per-backend access-control suites.

The checks run a search to its last page through the public ``VFS.search`` API and compare
the result paths with the per-path ``VFS.require_permission`` read decision, so the equivalence holds
whether pruning happens in process or inside a store query.

``COMPILER_CORPUS`` and ``COMPILER_RULE_SETS`` are the inputs every visibility-predicate
compiler test compares against the evaluator, whichever store runs the compiled predicate.
"""

from __future__ import annotations

import pytest
from tests.store_builders import utc_now
from tests.vfs_world import admin_and_reader, displace_secret, secret_reader_and_outsider, self_admin, store_rule

from vfs.errors import NotFoundError, PermissionDeniedError
from vfs.models import Permission, SearchType
from vfs.vfs import VFS

#: The same content at every path, so a content-matching search matches every path.
_CONTENT = b"shared token\n"

# Prefixes and paths carry SQL ``LIKE`` wildcards (``_``, ``%``) and a regex metacharacter
# (``.``) so an unescaped pattern in either compiler matches a path the evaluator denies.
# ``/z`` and ``/z/file.txt`` sit under a ``/z/`` grant so a compiler that strips the trailing
# slash is caught making the bare prefix path visible.
COMPILER_CORPUS = [
    "/a_b",
    "/a_b/secret.txt",
    "/axb/secret.txt",
    "/a%b/secret.txt",
    "/aZZb/secret.txt",
    "/a.b/secret.txt",
    "/axb",
    "/z",
    "/z/file.txt",
    "/private/hidden.txt",
    "/private/public/readable.txt",
    "/plain/file.txt",
]

COMPILER_RULE_SETS = [
    {"/a_b/": {"read"}},
    {"/a%b/": {"read"}},
    {"/a.b/": {"read"}},
    {"/z/": {"read"}},
    {"/a_b": {"read"}},
    {"/": {"read"}, "/a_b/": {"write"}},
    {"/": {"read"}, "/a%b/": set()},
    {"/": {"read"}, "/private": {"write"}, "/private/public": {"read"}},
    {"/": set()},
]


def permission(prefix: str, *, operations: set[str]) -> Permission:
    """Build one rule of the compiler tests' principal on ``prefix``."""
    return Permission(
        id=f"permission:{prefix}",
        principal_id="principal",
        namespace_id="namespace",
        path_prefix=prefix,
        operations=operations,
        created_at=utc_now(),
    )


def rules_from(rule_values: dict[str, set[str]]) -> list[Permission]:
    """Build the rules of one ``{path_prefix: operations}`` entry of ``COMPILER_RULE_SETS``."""
    return [permission(prefix, operations=operations) for prefix, operations in rule_values.items()]


async def _may_read(vfs: VFS, *, namespace_id: str, path: str, principal_id: str) -> bool:
    """Return the public per-path read decision (access-control ``PermissionCheck``)."""
    try:
        await vfs.require_permission(path, namespace_id=namespace_id, principal_id=principal_id, operation="read")
    except PermissionDeniedError:
        return False
    return True


async def check_store_pruned_search_matches_per_path_check(vfs: VFS, *, search_types: list[SearchType]) -> None:
    """StorePrunedSearchMatchesPerPathCheck: paged search results equal the per-path read decision.

    Grants: read on ``/``, no operations on ``/secret/``, read on ``/secret/shared/``, and
    two prefixes without a trailing slash (no operations on ``/pub/deep``, read on
    ``/secret/open``), over 1000 paths spread across those prefixes and their string-prefix
    siblings ``/secretive/``, ``/pub/deeper/``, and ``/secret/openly/``.
    """
    namespace, admin, reader = await admin_and_reader(
        vfs,
        grants={
            "/": {"read"},
            "/secret/": set(),
            "/secret/shared/": {"read"},
            "/pub/deep": set(),
            "/secret/open": {"read"},
        },
        namespace_name="visibility-namespace",
        admin_name="visibility-admin",
        reader_name="visibility-reader",
    )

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
        await vfs.write(path, namespace_id=namespace.id, data=_CONTENT, principal_id=admin.id)
    expected = {
        path for path in paths if await _may_read(vfs, namespace_id=namespace.id, path=path, principal_id=reader.id)
    }
    assert any(path.startswith("/secret/shared/") for path in expected)
    assert not any(path.startswith("/secret/f") for path in expected)
    assert any(path.startswith("/pub/deeper/") for path in expected)
    assert not any(path.startswith("/pub/deep/") for path in expected)
    assert any(path.startswith("/secret/open/") for path in expected)
    assert not any(path.startswith("/secret/openly/") for path in expected)

    queries = {SearchType.GLOB: "**/*.md", SearchType.REGEX: "token", SearchType.FULLTEXT: "token"}
    for search_type in search_types:
        found = [
            result.path
            async for result in vfs.iter_search(
                queries[search_type],
                namespace_id=namespace.id,
                scope="/",
                search_type=search_type,
                principal_id=reader.id,
            )
        ]
        assert len(found) == len(set(found)), f"{search_type.value}: a path repeats across pages"
        assert set(found) == expected, f"{search_type.value}: results differ from the per-path read decision"


def assert_names_capability_only(message: str) -> None:
    """Assert that ``message`` names the ``NativeTextSearch`` capability and no store class or backend."""
    assert "NativeTextSearch" in message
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
        if name in message
    ]


async def check_trash_search_follows_former_path(vfs: VFS, *, search_types: list[SearchType]) -> None:
    """TrashSearchVisibilityFollowsFormerPath: a search of the trash returns an entry to a reader of its former path only.

    A principal who may read every path except the former path finds nothing, even with a read
    rule on the trash prefix written to the store directly.
    """
    namespace, admin = await self_admin(
        vfs,
        operations={"admin", "read", "write", "delete"},
        admin_name="trash-search-admin",
        namespace_name="trash-search",
    )
    trash_path = await displace_secret(vfs, namespace=namespace, admin=admin, content=_CONTENT)
    former_path_reader, outsider = await secret_reader_and_outsider(vfs, namespace=namespace, admin=admin)
    await store_rule(vfs, principal_id=outsider.id, namespace_id=namespace.id, prefix="/.trash/", operations={"read"})

    queries = {SearchType.GLOB: "**/*.md", SearchType.REGEX: "token", SearchType.FULLTEXT: "token"}
    for search_type in search_types:
        found = {
            principal.id: [
                result.path
                async for result in vfs.iter_search(
                    queries[search_type],
                    namespace_id=namespace.id,
                    scope="/.trash/",
                    search_type=search_type,
                    principal_id=principal.id,
                )
            ]
            for principal in (former_path_reader, outsider)
        }

        assert found == {former_path_reader.id: [trash_path], outsider.id: []}, search_type.value


async def check_stored_trash_rule_hides_nothing_from_stat(vfs: VFS) -> None:
    """StoredTrashRuleExposesNothing: a read rule on the trash prefix in the store does not let ``stat`` reach an entry.

    The entry's former path decides; the outsider may not read it, so the entry looks missing.
    """
    namespace, admin = await self_admin(
        vfs,
        operations={"admin", "read", "write", "delete"},
        admin_name="trash-stat-admin",
        namespace_name="trash-stat",
    )
    trash_path = await displace_secret(vfs, namespace=namespace, admin=admin, content=_CONTENT)
    _former_path_reader, outsider = await secret_reader_and_outsider(vfs, namespace=namespace, admin=admin)
    await store_rule(vfs, principal_id=outsider.id, namespace_id=namespace.id, prefix="/.trash/", operations={"read"})

    with pytest.raises(NotFoundError):
        await vfs.stat(trash_path, namespace_id=namespace.id, principal_id=outsider.id)


async def check_scope_is_a_directory(vfs: VFS, *, search_types: list[SearchType]) -> None:
    """UnslashedScopeIsADirectory and ScopeNamingReadableFileRefused through ``VFS.search``.

    Scope ``/src`` returns ``/src/a.md`` and never the sibling ``/srcfoo/b.md``; a scope that
    names a readable file raises ``ValueError``.
    """
    namespace, admin = await self_admin(
        vfs, operations={"admin", "read", "write"}, admin_name="scope-admin", namespace_name="scope-directory"
    )
    for path in ("/src/a.md", "/srcfoo/b.md"):
        await vfs.write(path, namespace_id=namespace.id, data=_CONTENT, principal_id=admin.id)

    queries = {SearchType.GLOB: "*.md", SearchType.REGEX: "token", SearchType.FULLTEXT: "token"}
    for search_type in search_types:
        page = await vfs.search(
            queries[search_type],
            namespace_id=namespace.id,
            scope="/src",
            search_type=search_type,
            principal_id=admin.id,
        )
        assert [result.path for result in page.items] == ["/src/a.md"], search_type.value
        with pytest.raises(ValueError, match="names the file"):
            await vfs.search(
                queries[search_type],
                namespace_id=namespace.id,
                scope="/src/a.md",
                search_type=search_type,
                principal_id=admin.id,
            )
