"""File-operations ``ListDirectoryContents``: an argument read as a directory matches whole path segments.

Wherever an operation reads its argument as a directory, ``/src`` and ``/src/`` select the same
files, and neither selects ``/src2/``.  ``lookup`` and the sandbox ``grep`` and ``find`` read an
unslashed path as a file when a file holds it; no file holds ``/src`` in this world, so both forms
read as the directory.  Where a file does hold ``/src``, the slash chooses between the file and the
directory, as the move tests at the end show.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest
import pytest_asyncio
from tests.store_probes import set_search_meta
from tests.vfs_world import admin_and_agent, admin_and_reader

from vfs.errors import PermissionDeniedError
from vfs.execution.fs_ops import fs_operations_for
from vfs.models import DirectoryEntry, SearchType
from vfs.protocols.execution import ResourceLimits
from vfs.session import Session
from vfs.vfs import VFS

FILES = ("/src/a.py", "/src/sub/b.py", "/src2/c.py")


@dataclass
class World:
    vfs: VFS
    ns: str
    agent: str

    @property
    def session(self) -> Session:
        return Session(self.vfs, namespace_id=self.ns, principal_id=self.agent)


@pytest_asyncio.fixture
async def world(vfs_nts):
    ns, _admin, agent = await admin_and_agent(vfs_nts, operations={"read", "write", "delete"})
    for path in FILES:
        await vfs_nts.write(path, namespace_id=ns.id, data=b"needle", principal_id=agent.id)
    return World(vfs=vfs_nts, ns=ns.id, agent=agent.id)


def _paths(items) -> set[str]:
    return {item["path"] if isinstance(item, dict) else item.path for item in items}


async def _list(world: World, directory: str, *, recursive: bool) -> set[str]:
    page = await world.vfs.list(directory, namespace_id=world.ns, principal_id=world.agent, recursive=recursive)
    return _paths(page.items)


async def _list_children(world: World, directory: str) -> set[str]:
    page = await world.vfs.list_children(directory, namespace_id=world.ns, principal_id=world.agent)
    return _paths(page.items)


async def _lookup(world: World, directory: str) -> set[str]:
    entry = await world.vfs.lookup(directory, namespace_id=world.ns, principal_id=world.agent)
    assert isinstance(entry, DirectoryEntry)
    return {entry.path}


async def _search(world: World, directory: str, *, recursive: bool) -> set[str]:
    page = await world.vfs.search(
        "*",
        namespace_id=world.ns,
        principal_id=world.agent,
        scope=directory,
        search_type=SearchType.FIND,
        recursive=recursive,
    )
    return _paths(page.items)


async def _reindex(world: World, directory: str) -> set[str]:
    provider_key = world.vfs._meta.native_text_search().provider_key
    for path in FILES:
        file = await world.vfs._meta.get_file(namespace_id=world.ns, path=path)
        version = await world.vfs._meta.get_version(file_id=file.id)
        await set_search_meta(world.vfs._meta, version_id=version.id, search_meta={})
    await world.vfs.reindex(world.ns, scope=directory)
    indexed = set()
    for path in FILES:
        file = await world.vfs._meta.get_file(namespace_id=world.ns, path=path)
        if provider_key in (await world.vfs._meta.get_version(file_id=file.id)).search_meta:
            indexed.add(path)
    return indexed


async def _cd_then_ls(world: World, directory: str) -> set[str]:
    session = world.session
    await session.cd(directory)
    return _paths((await fs_operations_for(session, resource_limits=ResourceLimits()).ls("."))["items"])


def _sandbox(verb: str) -> Callable[[World, str], Awaitable[set[str]]]:
    async def run(world: World, directory: str) -> set[str]:
        fs = fs_operations_for(world.session, resource_limits=ResourceLimits())
        calls = {
            "ls": lambda: fs.ls(directory),
            "grep": lambda: fs.grep("needle", directory),
            "find": lambda: fs.find(directory),
            "glob": lambda: fs.glob("**/*.py", path=directory),
        }
        return _paths((await calls[verb]())["items"])

    return run


RECURSIVE = {"/src/a.py", "/src/sub/b.py"}
CHILDREN = {"/src/a.py", "/src/sub/"}

OPERATIONS: dict[str, tuple[Callable[[World, str], Awaitable[set[str]]], set[str]]] = {
    "list recursive": (lambda w, d: _list(w, d, recursive=True), RECURSIVE),
    "list": (lambda w, d: _list(w, d, recursive=False), {"/src/a.py"}),
    "list_children": (_list_children, CHILDREN),
    "lookup": (_lookup, {"/src/"}),
    "search scope": (lambda w, d: _search(w, d, recursive=True), RECURSIVE),
    "search parent_dir": (lambda w, d: _search(w, d, recursive=False), {"/src/a.py"}),
    "reindex": (_reindex, RECURSIVE),
    "Session.cd": (_cd_then_ls, CHILDREN),
    "sandbox ls": (_sandbox("ls"), CHILDREN),
    "sandbox grep": (_sandbox("grep"), RECURSIVE),
    "sandbox find": (_sandbox("find"), RECURSIVE),
    "sandbox glob": (_sandbox("glob"), RECURSIVE),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("directory", ["/src", "/src/"])
@pytest.mark.parametrize("operation", OPERATIONS)
async def test_directory_argument_selects_whole_segments(world, operation, directory):
    """Both slash forms select the same files, and never a file under ``/src2/``."""
    run, expected = OPERATIONS[operation]
    assert await run(world, directory) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["list", "list_children"])
async def test_cursor_carries_across_slash_forms(world, method):
    """A cursor from a listing of ``/src`` continues a listing of ``/src/``: both name one directory."""
    call = getattr(world.vfs, method)
    ids = {"namespace_id": world.ns, "principal_id": world.agent}
    extra = {"recursive": True} if method == "list" else {}
    first = await call("/src", limit=1, **ids, **extra)

    rest = await call("/src/", limit=10, cursor=first.next_cursor, **ids, **extra)

    assert _paths(first.items) | _paths(rest.items) == (RECURSIVE if method == "list" else CHILDREN)


@pytest.mark.asyncio
async def test_directory_move_matches_whole_segments(world):
    """A directory move of ``/src/`` carries ``/src/`` and leaves ``/src2/`` in place."""
    await world.vfs.move(namespace_id=world.ns, src="/src/", dst="/moved/", principal_id=world.agent)

    assert await _list(world, "/", recursive=True) == {"/moved/a.py", "/moved/sub/b.py", "/src2/c.py"}


@pytest.mark.asyncio
async def test_unslashed_move_takes_the_file_not_the_directory(world):
    """SlashStillSelectsFileOrDirectory: with a file at ``/src``, moving ``/src`` moves only that file."""
    await world.vfs.write("/src", namespace_id=world.ns, data=b"file", principal_id=world.agent)

    await world.vfs.move(namespace_id=world.ns, src="/src", dst="/moved", principal_id=world.agent)

    assert await _list(world, "/", recursive=True) == {"/moved", "/src/a.py", "/src/sub/b.py", "/src2/c.py"}


@pytest.mark.asyncio
async def test_slashed_move_takes_the_directory_not_the_file(world):
    """DirectorySlashLeavesSameNamedFile: with a file at ``/src``, moving ``/src/`` leaves that file in place."""
    await world.vfs.write("/src", namespace_id=world.ns, data=b"file", principal_id=world.agent)

    await world.vfs.move(namespace_id=world.ns, src="/src/", dst="/moved/", principal_id=world.agent)

    assert await _list(world, "/", recursive=True) == {"/src", "/moved/a.py", "/moved/sub/b.py", "/src2/c.py"}


@pytest.mark.asyncio
@pytest.mark.parametrize("directory", ["/src", "/src/"])
async def test_require_permission_matches_whole_segments(vfs_nts, directory):
    """An ``execute`` check takes a directory: a grant on ``/src/`` covers both slash forms and not ``/src2``.

    A ``read`` check reads ``/src`` as a file and ``/src/`` as a directory; ``write`` and ``delete``
    take a file path.
    """
    ns, _admin, reader = await admin_and_reader(vfs_nts, grants={"/src/": {"read", "execute"}}, namespace_name="perm")
    ids = {"namespace_id": ns.id, "principal_id": reader.id, "operation": "execute"}

    await vfs_nts.require_permission(directory, **ids)
    with pytest.raises(PermissionDeniedError):
        await vfs_nts.require_permission(directory.replace("/src", "/src2"), **ids)
