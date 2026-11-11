"""Search visibility checks shared by the per-backend access-control suites.

The checks run a search to its last page through the public ``VFS.search`` API and compare
the result paths with the per-path ``VFS.require_permission`` read decision, so the equivalence holds
whether pruning happens in process or inside a store query.

``COMPILER_CORPUS`` and ``COMPILER_RULE_SETS`` are the inputs every visibility-predicate
compiler test compares against the evaluator, whichever store runs the compiled predicate.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TypeVar
import uuid

from hypothesis import strategies as st
import pytest
from tests.store_builders import utc_now
from tests.vfs_world import admin_and_reader, displace_secret, secret_reader_and_outsider, self_admin, store_rule

from vfs._paths import TRASH_PREFIX, in_trash
from vfs.access.evaluate import allowed
from vfs.errors import NotFoundError, PermissionDeniedError
from vfs.models import Permission, SearchType
from vfs.vfs import VFS

_T = TypeVar("_T")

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


#: Directory segments with SQL ``LIKE`` wildcards and a regex metacharacter, as in ``COMPILER_CORPUS``.
_VISIBILITY_SEGMENT = st.sampled_from(["a_b", "axb", "a%b", "a.b", "z"])

#: Directories one or two levels deep; each holds the file ``f.md``.
VISIBILITY_DIRECTORIES = st.lists(
    st.lists(_VISIBILITY_SEGMENT, min_size=1, max_size=2).map(lambda segments: "/" + "/".join(segments) + "/"),
    min_size=1,
    max_size=4,
    unique=True,
)


def visibility_rules(directories: list[str]) -> st.SearchStrategy[dict[str, set[str]]]:
    """Rule sets over ``/``, the trash prefix, each directory with and without its trailing slash, each
    directory's file, and string prefixes that stop inside a segment (``/a`` before ``/a_b``)."""
    prefixes = [
        "/",
        TRASH_PREFIX,
        "/a",
        "/a_",
        *directories,
        *(directory.rstrip("/") for directory in directories),
        *(f"{directory}f.md" for directory in directories),
    ]
    return st.dictionaries(st.sampled_from(prefixes), st.sets(st.sampled_from(["read", "write"])), max_size=4)


async def check_visibility_filter_matches_evaluator(
    vfs: VFS,
    *,
    directories: list[str],
    displaced: set[str],
    rule_values: dict[str, set[str]],
    search_types: list[SearchType],
) -> None:
    """InvisiblePruning: listing and search show exactly the files the evaluator lets the principal read.

    Each directory holds ``f.md``; the file in each directory of ``displaced`` is first displaced
    into the trash by a replacing move, so its trash entry is governed by its former path.  The
    principal holds ``rule_values``; a rule on the trash prefix is written to the store directly,
    since ``grant`` refuses it.  The expected set comes from ``vfs.access.evaluate.allowed`` for
    ``read`` on each file's governing path, not from the store.
    """
    namespace, admin = await self_admin(
        vfs,
        operations={"admin", "read", "write", "delete"},
        admin_name=f"visibility-admin-{uuid.uuid4()}",
        namespace_name=f"visibility-{uuid.uuid4()}",
    )
    governing = await _write_and_displace(
        vfs, namespace_id=namespace.id, admin_id=admin.id, directories=directories, displaced=displaced
    )
    principal = await vfs.create_principal(f"visibility-principal-{uuid.uuid4()}")
    await _give_rules(
        vfs, namespace_id=namespace.id, admin_id=admin.id, principal_id=principal.id, rule_values=rule_values
    )

    rules = rules_from(rule_values)
    readable = {path for path, governed_by in governing.items() if allowed(rules, path=governed_by, operation="read")}
    # A listing or search outside the trash returns no trash entry, and one inside returns only entries.
    for root in ("/", TRASH_PREFIX):
        await _assert_root_shows(
            vfs,
            root=root,
            paths={path for path in readable if in_trash(path) == (root == TRASH_PREFIX)},
            namespace_id=namespace.id,
            principal_id=principal.id,
            search_types=search_types,
            rule_values=rule_values,
        )


async def _give_rules(
    vfs: VFS, *, namespace_id: str, admin_id: str, principal_id: str, rule_values: dict[str, set[str]]
) -> None:
    """Give the principal ``rule_values``; a rule on the trash prefix goes to the store, since ``grant`` refuses it."""
    for prefix, operations in rule_values.items():
        if prefix == TRASH_PREFIX:
            await store_rule(
                vfs, principal_id=principal_id, namespace_id=namespace_id, prefix=prefix, operations=operations
            )
        else:
            await vfs.grant(
                grantor_id=admin_id,
                grantee_id=principal_id,
                namespace_id=namespace_id,
                path_prefix=prefix,
                operations=set(operations),
            )


async def _assert_root_shows(
    vfs: VFS,
    *,
    root: str,
    paths: set[str],
    namespace_id: str,
    principal_id: str,
    search_types: list[SearchType],
    rule_values: dict[str, set[str]],
) -> None:
    """Assert that a recursive listing of ``root`` and each search scoped to it return exactly ``paths``."""
    listed = await _collect(vfs.iter_list(root, namespace_id=namespace_id, principal_id=principal_id, recursive=True))
    assert {meta.path for meta in listed} == paths, f"list of {root} diverged from the evaluator for {rule_values}"
    queries = {SearchType.GLOB: "**/*.md", SearchType.REGEX: "token", SearchType.FULLTEXT: "token"}
    for search_type in search_types:
        found = await _collect(
            vfs.iter_search(
                queries[search_type],
                namespace_id=namespace_id,
                scope=root,
                search_type=search_type,
                principal_id=principal_id,
            )
        )
        assert {result.path for result in found} == paths, (
            f"{search_type.value} search of {root} diverged from the evaluator for {rule_values}"
        )


async def _write_and_displace(
    vfs: VFS, *, namespace_id: str, admin_id: str, directories: list[str], displaced: set[str]
) -> dict[str, str]:
    """Write ``f.md`` in each directory, displace those in ``displaced``, and return each file's governing path."""
    governing: dict[str, str] = {}
    for directory in directories:
        path = f"{directory}f.md"
        await vfs.write(path, namespace_id=namespace_id, data=_CONTENT, principal_id=admin_id)
        governing[path] = path
        if directory in displaced:
            occupant = await vfs.stat(path, namespace_id=namespace_id, principal_id=admin_id)
            await vfs.write("/source.md", namespace_id=namespace_id, data=_CONTENT, principal_id=admin_id)
            await vfs.move(namespace_id=namespace_id, src="/source.md", dst=path, principal_id=admin_id, replace=True)
            governing[f"{TRASH_PREFIX}{occupant.id}/f.md"] = path
    return governing


async def _collect(items: AsyncIterator[_T]) -> list[_T]:
    return [item async for item in items]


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
