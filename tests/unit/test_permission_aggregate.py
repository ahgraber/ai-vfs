"""Aggregate access-control evaluation matches point checks."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from unittest.mock import AsyncMock

from hypothesis import HealthCheck, example, given, settings, strategies as st
import pytest
from sqlalchemy import select
from tests import access_search_contract
from tests.access_search_contract import COMPILER_CORPUS, COMPILER_RULE_SETS, permission, rules_from
from tests.vfs_world import admin_and_reader, self_admin

from vfs.access.evaluate import allowed, visible
from vfs.access.predicate import mongo_visible_predicate, sql_visible_predicate
from vfs.models import DirectoryEntry, FileMeta, SearchType
from vfs.stores.schema import files
from vfs.stores.sqlite_metadata import SQLiteMetadataStore


def _reference_readable(rule_values: dict[str, set[str]], *, path: str) -> bool:
    """Most-specific-prefix read check written independently of ``vfs.access.evaluate``.

    Walks the rules from longest prefix to shortest and lets the first one that covers
    ``path`` at a segment boundary decide; no rule covering the path means no access.
    """
    for prefix in sorted(rule_values, key=len, reverse=True):
        segment_prefix = prefix.rstrip("/") + "/"
        if path == prefix or path.startswith(segment_prefix):
            return "read" in rule_values[prefix]
    return False


@given(
    rule_values=st.dictionaries(
        st.sampled_from(["/", "/a", "/a/b", "/private", "/private/public", "/z/"]),
        st.sets(st.sampled_from(["read", "write", "delete"])),
    ),
    paths=st.lists(
        st.sampled_from(
            [
                "/a",
                "/a/file",
                "/ab/file",
                "/a/b/file",
                "/a/bc",
                "/private/x",
                "/privateer/x",
                "/private/public/x",
                "/z",
                "/z/file",
                "/other",
            ]
        ),
        unique=True,
    ),
)
@example(rule_values={"/": {"read"}, "/a": set()}, paths=["/a/file", "/ab/file"])
@example(rule_values={"/private": {"read"}}, paths=["/private/x", "/privateer/x"])
def test_visible_matches_per_path_check_property(rule_values, paths):
    """AggregatePruningMatchesPerPathCheck: one aggregate evaluation equals a per-path check.

    The per-path check is an independent reference implementation, so the property fails if
    the shared evaluator gets the most-specific rule or the segment boundary wrong.
    """
    rules = [permission(prefix, operations=operations) for prefix, operations in rule_values.items()]

    expected = {path for path in paths if _reference_readable(rule_values, path=path)}
    assert visible(rules, paths=paths) == expected
    assert {path for path in paths if allowed(rules, path=path, operation="read")} == expected


@pytest.mark.asyncio
async def test_predicate_compiler_matches_evaluator_on_sqlite(sqlite_store):
    rules = [
        permission("/", operations={"read"}),
        permission("/private", operations={"write"}),
        permission("/private/public", operations={"read"}),
    ]
    paths = ["/a.txt", "/private/hidden.txt", "/private/public/readable.txt", "/z/file.txt"]
    for path in paths:
        await sqlite_store.put_file(
            file=FileMeta(
                namespace_id="namespace",
                path=path,
                current_version_id="version",
                current_version_number=1,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
        )

    async with sqlite_store._operation():
        rows = (
            await sqlite_store._db.execute(
                select(files.c.path).where(
                    files.c.namespace_id == "namespace",
                    sql_visible_predicate(rules, path_column=files.c.path),
                )
            )
        ).fetchall()

    assert {row.path for row in rows} == visible(rules, paths=paths)


@pytest.mark.asyncio
async def test_sql_predicate_matches_evaluator_on_metacharacter_paths(sqlite_store):
    """AggregatePruningMatchesPerPathCheck: the compiled SQL predicate is the evaluator.

    The evaluator is the independent oracle; the compiled predicate runs in the database
    over the same corpus.  A grant on ``/a_b/`` must not make ``/axb/secret.txt`` visible.
    """
    for path in COMPILER_CORPUS:
        await sqlite_store.put_file(
            file=FileMeta(
                namespace_id="namespace",
                path=path,
                current_version_id="version",
                current_version_number=1,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
        )

    for rule_values in COMPILER_RULE_SETS:
        rules = rules_from(rule_values)
        async with sqlite_store._operation():
            rows = (
                await sqlite_store._db.execute(
                    select(files.c.path).where(
                        files.c.namespace_id == "namespace",
                        sql_visible_predicate(rules, path_column=files.c.path),
                    )
                )
            ).fetchall()

        assert {row.path for row in rows} == visible(rules, paths=COMPILER_CORPUS), (
            f"SQL predicate diverged from the evaluator for rules {rule_values}"
        )


def _mongo_clause_matches(clause: dict, *, path: str, field: str) -> bool:
    """Evaluate a compiled Mongo visibility clause against one path.

    Mirrors how the server applies the document so the compiler's regex logic is testable
    without a running MongoDB.  Only the operators ``mongo_visible_predicate`` emits are
    handled; anything else is a compiler change the test must be updated for.
    """
    if "$or" in clause:
        return any(_mongo_clause_matches(inner, path=path, field=field) for inner in clause["$or"])
    if "$and" in clause:
        return all(_mongo_clause_matches(inner, path=path, field=field) for inner in clause["$and"])
    if field in clause:
        condition = clause[field]
        if "$regex" in condition:
            return re.search(condition["$regex"], path) is not None
        if "$not" in condition:
            return re.search(condition["$not"]["$regex"], path) is None
    if "_id" in clause:
        return False
    raise AssertionError(f"unhandled compiled clause: {clause}")


# Segments cover case variants, SQL ``LIKE`` wildcards, SQLite ``GLOB`` metacharacters and
# regex metacharacters, so any compiler that folds case or fails to escape shows up.
_PREDICATE_SEGMENTS = st.sampled_from(["a", "A", "ab", "a_", "_", "%", "*", "?", "[", "]", ".", "\\"])
_PREDICATE_PATHS = st.lists(_PREDICATE_SEGMENTS, min_size=1, max_size=3).map(lambda parts: "/" + "/".join(parts))
_PREDICATE_PREFIXES = st.one_of(
    st.just("/"),
    st.builds(lambda path, slash: path + ("/" if slash else ""), _PREDICATE_PATHS, st.booleans()),
)
_PREDICATE_RULES = st.dictionaries(
    _PREDICATE_PREFIXES,
    st.sets(st.sampled_from(["read", "write"])),
    max_size=4,
)


@settings(max_examples=150, deadline=None)
@given(rule_values=_PREDICATE_RULES, paths=st.sets(_PREDICATE_PATHS, min_size=1, max_size=15))
@example(rule_values={"/a/": {"read"}}, paths={"/a/x", "/A/x"})
@pytest.mark.asyncio
async def test_sql_predicate_equals_evaluator_for_arbitrary_rules_and_paths(rule_values, paths):
    """AggregatePruningMatchesPerPathCheck: SQL-compiled visibility equals the evaluator."""
    rules = rules_from(rule_values)
    store = SQLiteMetadataStore(":memory:")
    await store.initialize()
    try:
        for path in paths:
            await store.put_file(
                file=FileMeta(
                    namespace_id="namespace",
                    path=path,
                    current_version_id="version",
                    current_version_number=1,
                    created_at=datetime.now(timezone.utc),
                    updated_at=datetime.now(timezone.utc),
                )
            )
        async with store._operation():
            rows = (
                await store._db.execute(
                    select(files.c.path).where(
                        files.c.namespace_id == "namespace",
                        sql_visible_predicate(rules, path_column=files.c.path),
                    )
                )
            ).fetchall()
    finally:
        await store.close()

    assert {row.path for row in rows} == visible(rules, paths=paths)


@settings(max_examples=300)
@given(rule_values=_PREDICATE_RULES, paths=st.sets(_PREDICATE_PATHS, min_size=1, max_size=15))
def test_mongo_predicate_equals_evaluator_for_arbitrary_rules_and_paths(rule_values, paths):
    """AggregatePruningMatchesPerPathCheck on the document family's compiled predicate."""
    rules = rules_from(rule_values)

    compiled = mongo_visible_predicate(rules)

    assert {path for path in paths if _mongo_clause_matches(compiled, path=path, field="path")} == visible(
        rules, paths=paths
    )


def test_mongo_predicate_matches_evaluator_on_metacharacter_paths():
    """AggregatePruningMatchesPerPathCheck on the document family's compiled predicate."""
    for rule_values in COMPILER_RULE_SETS:
        rules = rules_from(rule_values)
        compiled = mongo_visible_predicate(rules)
        matched = {path for path in COMPILER_CORPUS if _mongo_clause_matches(compiled, path=path, field="path")}

        assert matched == visible(rules, paths=COMPILER_CORPUS), (
            f"Mongo predicate diverged from the evaluator for rules {rule_values}"
        )


@pytest.mark.asyncio
async def test_child_prefix_listing_uses_visible_descendants(sqlite_store):
    rules = [
        permission("/", operations={"read"}),
        permission("/private", operations={"write"}),
        permission("/private/public", operations={"read"}),
    ]
    for path in ("/a.txt", "/private/hidden.txt", "/private/public/readable.txt"):
        await sqlite_store.put_file(
            file=FileMeta(
                namespace_id="namespace",
                path=path,
                current_version_id="version",
                current_version_number=1,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
        )

    children, _ = await sqlite_store.list_children(
        namespace_id="namespace", directory="/", limit=100, read_rules=rules
    )

    assert [child.path for child in children] == ["/a.txt", "/private/"]
    assert isinstance(children[1], DirectoryEntry)


@pytest.mark.asyncio
async def test_list_and_search_fetch_rules_once(vfs_instance, monkeypatch):
    namespace, principal = await self_admin(
        vfs_instance,
        operations={"read", "write"},
        admin_name="permission-admin",
        namespace_name="permission-namespace",
    )
    await vfs_instance.write("/file.txt", namespace_id=namespace.id, data=b"content", principal_id=principal.id)
    get_permissions = AsyncMock(wraps=vfs_instance._meta.get_permissions)
    monkeypatch.setattr(vfs_instance._meta, "get_permissions", get_permissions)

    await vfs_instance.list("/", namespace_id=namespace.id, principal_id=principal.id, recursive=True)
    assert get_permissions.await_count == 1

    await vfs_instance.search(
        "*.txt",
        namespace_id=namespace.id,
        scope="/",
        search_type=SearchType.GLOB,
        principal_id=principal.id,
    )
    assert get_permissions.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("native", "search_types"),
    [
        (True, [SearchType.GLOB, SearchType.REGEX, SearchType.FULLTEXT]),
        (False, [SearchType.GLOB, SearchType.REGEX]),
    ],
    ids=["with-native-search", "without-native-search"],
)
async def test_store_pruned_search_matches_per_path_check(vfs_instance, monkeypatch, native, search_types):
    """StorePrunedSearchMatchesPerPathCheck on SQLite, with and without ``NativeTextSearch``."""
    if not native:
        monkeypatch.setattr(vfs_instance._meta, "native_text_search", lambda: None)
    elif vfs_instance._meta.native_text_search() is None:
        pytest.skip("FTS5 trigram tokenizer not available (SQLite < 3.34)")

    await access_search_contract.check_store_pruned_search_matches_per_path_check(
        vfs_instance, search_types=search_types
    )


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(data=st.data(), directories=access_search_contract.VISIBILITY_DIRECTORIES)
@pytest.mark.asyncio
async def test_visibility_filter_matches_evaluator(vfs_instance, data, directories):
    """InvisiblePruning on SQLite: list and search show exactly the files the evaluator allows, trash entries included."""
    search_types = [SearchType.GLOB, SearchType.REGEX]
    if vfs_instance._meta.native_text_search() is not None:
        search_types.append(SearchType.FULLTEXT)

    await access_search_contract.check_visibility_filter_matches_evaluator(
        vfs_instance,
        directories=directories,
        displaced=data.draw(st.sets(st.sampled_from(directories))),
        rule_values=data.draw(access_search_contract.visibility_rules(directories)),
        search_types=search_types,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("native", "search_types"),
    [
        (True, [SearchType.GLOB, SearchType.REGEX, SearchType.FULLTEXT]),
        (False, [SearchType.GLOB, SearchType.REGEX]),
    ],
    ids=["with-native-search", "without-native-search"],
)
async def test_scope_is_a_directory(vfs_instance, monkeypatch, native, search_types):
    """UnslashedScopeIsADirectory and ScopeNamingReadableFileRefused on SQLite, with and without ``NativeTextSearch``."""
    if not native:
        monkeypatch.setattr(vfs_instance._meta, "native_text_search", lambda: None)
    elif vfs_instance._meta.native_text_search() is None:
        pytest.skip("FTS5 trigram tokenizer not available (SQLite < 3.34)")

    await access_search_contract.check_scope_is_a_directory(vfs_instance, search_types=search_types)


@pytest.mark.asyncio
async def test_child_prefixes_follow_visibility(vfs_instance):
    """ChildPrefixesFollowVisibility: a child directory lists only when it holds a visible descendant."""
    namespace, admin, reader = await admin_and_reader(
        vfs_instance,
        grants={"/": {"read"}, "/private/": set(), "/private/public/": {"read"}, "/sealed/": set()},
        namespace_name="children-namespace",
        admin_name="children-admin",
        reader_name="children-reader",
    )
    for path in ("/a.txt", "/private/hidden.txt", "/private/public/readable.txt", "/sealed/inner/x.txt"):
        await vfs_instance.write(path, namespace_id=namespace.id, data=b"x", principal_id=admin.id)

    root = await vfs_instance.list_children("/", namespace_id=namespace.id, principal_id=reader.id)
    private = await vfs_instance.list_children("/private/", namespace_id=namespace.id, principal_id=reader.id)

    assert [child.path for child in root.items] == ["/a.txt", "/private/"]
    assert all(isinstance(child, DirectoryEntry) for child in root.items[1:])
    assert [child.path for child in private.items] == ["/private/public/"]
