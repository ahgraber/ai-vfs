"""Model-based paging properties shared by the SQLite suite and the server-backend suites.

Each ``check_*`` coroutine takes an initialized VFS and one drawn case, creates a fresh
namespace for the case, pages through the operation, and compares the result with an
in-memory model: the per-path permission evaluator decides visibility, and byte order
decides sequence.  A fresh namespace per case lets one VFS serve every Hypothesis example.

The module also holds the cursor and paging helpers the paging suites share.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import posixpath
from typing import Any

from hypothesis import strategies as st
from ulid import ULID

from vfs.access.evaluate import allowed
from vfs.models import Permission
from vfs.vfs import VFS

#: Path segments whose byte order differs from case-folded, locale, and path order:
#: ``A`` < ``_`` < ``a`` in bytes, ``a`` prefixes ``a.txt``, ``-`` sorts before ``.``
#: and ``/``, and ``é`` is two bytes in UTF-8.  ``a_`` and ``a%`` hold SQL ``LIKE``
#: wildcards, so an unescaped prefix match puts a path in the wrong visibility class.
_NAMES = st.sampled_from(["a", "a.txt", "A", "_", "é", "x", "-", "a_", "a%"])
_PATHS = st.lists(_NAMES, min_size=1, max_size=3).map(lambda names: "/" + "/".join(names))
_RULE_PREFIXES = st.sampled_from(["/", "/a", "/a/", "/A/", "/a.txt", "/_/", "/é/", "/x/a", "/-", "/a_/", "/a%"])
_RULE_OPERATIONS = st.sets(st.sampled_from(["read", "write"]))
_SCOPES = st.sampled_from(["/", "/a/", "/A/", "/x/", "/a.txt/", "/é/", "/a_/"])


@dataclass(frozen=True)
class ListingCase:
    """A tree, the reader's grants, and how to list it."""

    paths: frozenset[str]
    rules: dict[str, frozenset[str]]
    scope: str
    recursive: bool
    page_size: int


LISTING_CASES = st.builds(
    ListingCase,
    paths=st.frozensets(_PATHS, min_size=1, max_size=12),
    rules=st.dictionaries(_RULE_PREFIXES, _RULE_OPERATIONS.map(frozenset), max_size=4),
    scope=_SCOPES,
    recursive=st.booleans(),
    page_size=st.integers(min_value=1, max_value=5),
)


@dataclass(frozen=True)
class VersionsCase:
    """A history length and one versions query over it."""

    count: int
    version_before: int | None
    page_size: int


VERSIONS_CASES = st.builds(
    VersionsCase,
    count=st.integers(min_value=1, max_value=8),
    version_before=st.none() | st.integers(min_value=1, max_value=10),
    page_size=st.integers(min_value=1, max_value=4),
)


def cursor_key(cursor: str) -> list[Any]:
    """Return the keyset position a cursor holds, read from its encoded JSON."""
    return json.loads(base64.urlsafe_b64decode(cursor.encode()))["key"]


def with_key(cursor: str, key: list[Any]) -> str:
    """Return ``cursor`` re-encoded with ``key`` as its keyset position and its bind unchanged."""
    payload = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    payload["key"] = key
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()


async def page_all(fetch: Any, page_size: int) -> tuple[list[Any], list[list[Any]]]:
    """Follow ``fetch(limit=, cursor=)`` to its last page; return the pages and each cursor's key.

    Asserts the paging invariants every collection shares: a page holds at most
    ``page_size`` items, a page before the last is not empty, the last page is empty only
    when it is the only page, and no cursor repeats a position.
    """
    pages: list[Any] = []
    keys: list[list[Any]] = []
    cursor = None
    while True:
        page = await fetch(limit=page_size, cursor=cursor)
        assert len(page.items) <= page_size
        pages.append(page)
        if page.next_cursor is None:
            assert page.items or not keys, "a cursor was handed out before an empty final page"
            return pages, keys
        assert page.items, "a page before the last holds at least one item"
        key = cursor_key(page.next_cursor)
        assert key not in keys, "paging made no progress"
        keys.append(key)
        cursor = page.next_cursor


def _items(pages: list[Any]) -> list[Any]:
    return [item for page in pages for item in page.items]


async def _namespace_with_reader(vfs: VFS, rules: dict[str, frozenset[str]]) -> tuple[Any, Any, Any]:
    """Create a namespace, its admin, and a reader holding ``rules``."""
    admin = await vfs.create_principal(f"paging-admin-{ULID()}")
    namespace = await vfs.create_namespace(f"paging-{ULID()}", admin.id)
    await vfs.bootstrap_admin(admin.id, namespace.id)
    await vfs.grant(admin.id, admin.id, namespace.id, "/", {"admin", "read", "write"})
    reader = await vfs.create_principal(f"paging-reader-{ULID()}")
    for prefix, operations in rules.items():
        await vfs.grant(admin.id, reader.id, namespace.id, prefix, set(operations))
    return namespace, admin, reader


def _visible(case: ListingCase, reader_id: str, namespace_id: str) -> list[str]:
    """Return the in-scope paths the reader may read, in byte order."""
    rules = [
        Permission(
            id=prefix,
            principal_id=reader_id,
            namespace_id=namespace_id,
            path_prefix=prefix,
            operations=set(operations),
            created_at=datetime.now(timezone.utc),
        )
        for prefix, operations in case.rules.items()
    ]
    return sorted(
        (path for path in case.paths if path.startswith(case.scope) and allowed(rules, path, "read")),
        key=str.encode,
    )


def _expected_children(scope: str, visible: list[str]) -> list[tuple[str, str]]:
    """Return ``(entry type, path)`` of the scope's children, ordered as ``LC_ALL=C ls`` orders names."""
    children: dict[tuple[str, bool], tuple[str, str]] = {}
    for path in visible:
        name, separator, _ = path[len(scope) :].partition("/")
        if separator:
            children[(name, True)] = ("DirectoryEntry", f"{scope}{name}/")
        else:
            children[(name, False)] = ("FileMeta", path)
    return [children[key] for key in sorted(children, key=lambda key: (key[0].encode(), key[1]))]


async def check_listings_match_model(vfs: VFS, case: ListingCase) -> None:
    """ListDirectoryContents, ListDirectoryChildren, InvisiblePruning, CollectionPaging over one case.

    ``list`` returns the visible in-scope files (only the direct ones when not recursive)
    in byte order; ``list_children`` returns the visible direct files and the child
    prefixes holding a visible file, by name with a file before a same-named directory.
    Each cursor names only a position the reader was already shown.
    """
    namespace, admin, reader = await _namespace_with_reader(vfs, case.rules)
    for path in sorted(case.paths):
        await vfs.write(namespace.id, path, b"x", principal_id=admin.id)
    visible = _visible(case, reader.id, namespace.id)
    direct_parent = case.scope.rstrip("/") or "/"

    list_pages, list_keys = await page_all(
        lambda **kw: vfs.list(namespace.id, case.scope, principal_id=reader.id, recursive=case.recursive, **kw),
        case.page_size,
    )
    child_pages, child_keys = await page_all(
        lambda **kw: vfs.list_children(namespace.id, case.scope, principal_id=reader.id, **kw),
        case.page_size,
    )

    listed_paths = [entry.path for entry in _items(list_pages)]
    assert listed_paths == [path for path in visible if case.recursive or posixpath.dirname(path) == direct_parent]
    assert all(key[0] in listed_paths for key in list_keys), "a list cursor names an unlisted path"
    child_entries = [(type(entry).__name__, entry.path) for entry in _items(child_pages)]
    assert child_entries == _expected_children(case.scope, visible)
    shown = {(posixpath.basename(path.rstrip("/")), kind == "DirectoryEntry") for kind, path in child_entries}
    assert all(tuple(key) in shown for key in child_keys), "a list_children cursor names an unlisted child"


async def check_versions_match_model(vfs: VFS, case: VersionsCase) -> None:
    """ListVersionsNewestFirst, CollectionPaging: pages concatenate to ``count..1`` below ``version_before``."""
    namespace, admin, _ = await _namespace_with_reader(vfs, {})
    for number in range(1, case.count + 1):
        await vfs.write(namespace.id, "/history.txt", f"v{number}".encode(), principal_id=admin.id)

    version_pages, _ = await page_all(
        lambda **kw: vfs.versions(
            namespace.id, "/history.txt", principal_id=admin.id, version_before=case.version_before, **kw
        ),
        case.page_size,
    )

    below = case.count + 1 if case.version_before is None else case.version_before
    assert [version.version_number for version in _items(version_pages)] == [
        n for n in range(case.count, 0, -1) if n < below
    ]
