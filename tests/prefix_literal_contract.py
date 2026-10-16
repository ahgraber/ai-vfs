"""Literal path-prefix checks shared by the per-backend suites (storage ``PrefixQueryLiteralMatching``).

Each check writes files into a new namespace, then compares what a prefix query returns
with ``str.startswith``, the literal meaning of a prefix.  The paths draw their characters
from the ones that are special to a SQL ``LIKE`` pattern (``%``, ``_``, ``\\``), to a
SQLite ``GLOB`` pattern (``*``, ``?``, ``[``, ``]``), and to a regex (those and ``.``), so a
store that passes a prefix through as a pattern returns a sibling it should not.

The reindex listing has no public read, so the check calls the protocol member
``list_files_for_reindex`` on the store directly.
"""

from __future__ import annotations

import uuid

from hypothesis import strategies as st
from tests.vfs_world import self_admin

from vfs.models import DirectoryEntry, SearchType
from vfs.vfs import VFS

#: Characters that are special to LIKE, GLOB, or a regex, plus one plain letter.
_SEGMENT = st.text(alphabet="a.%_\\*?[]", min_size=1, max_size=3).filter(lambda segment: segment not in {".", ".."})

#: Directories one or two levels deep, each holding one file.
DIRECTORIES = st.lists(
    st.lists(_SEGMENT, min_size=1, max_size=2).map(lambda segments: "/" + "/".join(segments) + "/"),
    min_size=1,
    max_size=6,
    unique=True,
)


async def check_prefix_queries_match_literally(vfs: VFS, *, directories: list[str], prefix: str) -> None:
    """Assert that listing, child listing, FIND search, the reindex listing, and a subtree move
    treat ``prefix`` as a literal string."""
    namespace, admin = await self_admin(
        vfs,
        operations={"read", "write", "delete"},
        admin_name=f"prefix-{uuid.uuid4()}",
        namespace_name=f"prefix-{uuid.uuid4()}",
    )
    paths = sorted({f"{directory}f.txt" for directory in directories} | {f"{prefix}f.txt"})
    for path in paths:
        await vfs.write(path, namespace_id=namespace.id, data=b"x", principal_id=admin.id)
    expected = {path for path in paths if path.startswith(prefix)}

    listed = await vfs.list(prefix, namespace_id=namespace.id, principal_id=admin.id, recursive=True, limit=100)
    assert {item.path for item in listed.items} == expected

    children = await vfs.list_children(prefix, namespace_id=namespace.id, principal_id=admin.id, limit=100)
    rests = [path[len(prefix) :] for path in expected]
    assert {item.path for item in children.items} == {
        prefix + rest.split("/")[0] + ("/" if "/" in rest else "") for rest in rests
    }
    assert all(isinstance(item, DirectoryEntry) == item.path.endswith("/") for item in children.items)

    found = await vfs.search(
        "*", namespace_id=namespace.id, scope=prefix, search_type=SearchType.FIND, principal_id=admin.id, limit=100
    )
    assert {item.path for item in found.items} == expected

    reindex_listing = await vfs._meta.list_files_for_reindex(
        namespace_id=namespace.id, scope=prefix, after=None, limit=100
    )
    assert {item.path for item in reindex_listing} == expected

    destination = f"/moved-{uuid.uuid4().hex}/"
    await vfs.move(namespace_id=namespace.id, src=prefix, dst=destination, principal_id=admin.id)
    moved = await vfs.list(destination, namespace_id=namespace.id, principal_id=admin.id, recursive=True, limit=100)
    assert {item.path for item in moved.items} == {destination + path[len(prefix) :] for path in expected}
    for path in set(paths) - expected:
        assert (await vfs.stat(path, namespace_id=namespace.id, principal_id=admin.id)).path == path


async def check_spec_examples(vfs: VFS) -> None:
    """UnderscoreInPrefixMatchesLiterally, PercentInPrefixMatchesLiterally, and a backslash prefix."""
    await check_prefix_queries_match_literally(vfs, directories=["/my_dir/", "/myXdir/"], prefix="/my_dir/")
    await check_prefix_queries_match_literally(
        vfs, directories=["/data%2F/", "/data%2Fextra/", "/dataX2F/"], prefix="/data%2F/"
    )
    await check_prefix_queries_match_literally(vfs, directories=["/a\\b/", "/ab/", "/a\\\\b/"], prefix="/a\\b/")
